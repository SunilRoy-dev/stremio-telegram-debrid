"""
Self-hosted Google Drive support via the user's own `rclone serve http` endpoint.

Connects only to the user's own configured rclone HTTP server (with optional
HTTP Basic Auth), indexes personal video and subtitle files into SQLite with
stale-while-revalidate caching, and streams bytes with HTTP 206 Range support
through the addon so rclone credentials stay private on the server.
"""

import asyncio
import hashlib
import html
import ipaddress
import json
import logging
import mimetypes
import posixpath
import re
import socket
import time
import urllib.parse
import weakref
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple

import httpx

import cache
import config_store
from config import Config
from search_utils import VideoMatcher
from utils import (
    SUBTITLE_EXTENSIONS as _UTILS_SUB_EXTS,
    VIDEO_EXTENSIONS as _UTILS_VID_EXTS,
    format_size,
    normalize_subtitle_lang,
    parse_season_episode,
)

logger = logging.getLogger("gdrive_rclone")

_RES_RE = re.compile(r"\b(2160p|4k|1440p|1080p|720p|576p|480p|360p)\b", re.IGNORECASE)
_HTML_SIZE_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB|B|TiB|GiB|MiB|KiB)(?!\w)", re.IGNORECASE)
_SEASON_DIR_RE = re.compile(r"^(?:season|s|temporada|vol(?:ume)?)\s*0*\d{1,3}$", re.IGNORECASE)
_EPISODE_ONLY_TITLE_RE = re.compile(r"^s\d{1,2}\s*e\d{1,3}$", re.IGNORECASE)
_SIZE_MULTS = {
    "b": 1,
    "kb": 1000,
    "kib": 1024,
    "mb": 1000 ** 2,
    "mib": 1024 ** 2,
    "gb": 1000 ** 3,
    "gib": 1024 ** 3,
    "tb": 1000 ** 4,
    "tib": 1024 ** 4,
}

VIDEO_EXTENSIONS = frozenset(_UTILS_VID_EXTS)
SUBTITLE_EXTENSIONS = frozenset(_UTILS_SUB_EXTS)

_MAX_RECURSION_DEPTH = 6
_MAX_INDEXED_ENTRIES = 5000
_MAX_LISTING_BYTES = 5 * 1024 * 1024
_MAX_SUBTITLE_BYTES = 20 * 1024 * 1024
_MAX_REDIRECTS = 3
_INDEX_TIMEOUT_S = 15.0
_INDEX_TOTAL_BUDGET_S = 25.0
_INDEX_CACHE_NS = "gdrive_idx"
_INDEX_CACHE_KEY = "entries_v1"


def extract_resolution(filename: str) -> str:
    m = _RES_RE.search(filename or "")
    if not m:
        return "Unknown"
    val = m.group(1).lower()
    return "4K" if val in ("2160p", "4k") else val


def detect_language_from_filename(filename: str) -> str:
    stem = posixpath.splitext(filename or "")[0]
    tokens = [t.lower() for t in re.split(r"[\s._\-\[\]\(\)]+", stem) if t]
    for tok in reversed(tokens[-3:]):
        if tok in ("sdh", "forced", "cc", "sub", "subs"):
            continue
        code = normalize_subtitle_lang(tok)
        if code and len(code) == 3 and code.isalpha() and tok not in ("srt", "vtt", "ass", "ssa"):
            # Confirm it maps to a known language code rather than random title words
            from utils import _SUB_LANG_MAP
            if tok in _SUB_LANG_MAP:
                return code
    return "und"


def is_gdrive_enabled() -> bool:
    """Return True when rclone Google Drive integration is enabled and has a valid safe URL."""
    if not bool(getattr(Config, "GDRIVE_RCLONE_ENABLED", False)):
        return False
    url = str(getattr(Config, "GDRIVE_RCLONE_URL", "") or "").strip()
    if not url:
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() in ("http", "https")
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and config_store.is_safe_rclone_host(parsed.hostname, resolve_dns=False)
    )


def make_gdrive_file_id(rel_path: str) -> str:
    """Return a stable, URL-safe ID for a relative path inside the rclone root."""
    norm = _normalize_rel_path(rel_path)
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    return f"gdrive_{digest}"


def _normalize_rel_path(rel_path: str) -> str:
    cleaned = str(rel_path or "").replace("\\", "/").strip()
    cleaned = cleaned.lstrip("/")
    parts = [p for p in cleaned.split("/") if p and p not in (".", "..")]
    return "/".join(parts)


def _normalize_root_path(root_path: str) -> str:
    norm = _normalize_rel_path(root_path)
    return f"/{norm}/" if norm else "/"


def _show_group_dir(dir_path: str) -> str:
    """Collapse 'Shows/Demo/Season 1' -> 'Shows/Demo' so multi-season folders stay grouped."""
    if not dir_path:
        return ""
    parent, leaf = posixpath.split(dir_path)
    if leaf and _SEASON_DIR_RE.match(leaf.strip()):
        return parent
    return dir_path


def _parse_human_size(text: str) -> int:
    m = _HTML_SIZE_RE.search(text or "")
    if not m:
        return 0
    try:
        num = float(m.group(1))
        mult = _SIZE_MULTS.get(m.group(2).lower(), 0)
        return max(0, int(num * mult)) if mult else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _sanitize_upstream_error(exc: Exception) -> str:
    """Map upstream httpx/network errors to safe category strings (never leak URL/host/IP)."""
    if isinstance(exc, httpx.TimeoutException):
        return "rclone server timed out"
    if isinstance(exc, httpx.ConnectError):
        return "rclone server unreachable"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"rclone server returned HTTP {exc.response.status_code}"
    if isinstance(exc, RuntimeError):
        msg = str(exc)
        if msg.startswith("rclone server returned HTTP "):
            return msg
        if "blocked" in msg.lower() or "redirect" in msg.lower() or "size limit" in msg.lower():
            return msg
    return "rclone server error"


class _RcloneHtmlIndexParser(HTMLParser):
    """Parse directory href entries (and trailing row text for file sizes) from `rclone serve http`."""

    def __init__(self):
        super().__init__()
        self._in_a = False
        self._current_href: Optional[str] = None
        self._current_text: List[str] = []
        self._last_entry_idx: Optional[int] = None
        self._after_a_buf: List[str] = []
        self.entries: List[List] = []  # [href, link_text, trailing_text]

    def _flush_trailing(self):
        if self._last_entry_idx is not None and self._after_a_buf:
            self.entries[self._last_entry_idx][2] += " " + "".join(self._after_a_buf)
        self._after_a_buf = []

    def handle_starttag(self, tag: str, attrs):
        t = tag.lower()
        if t in ("tr", "br", "li", "p", "div"):
            self._flush_trailing()
            self._last_entry_idx = None
        if t == "a":
            href = dict(attrs).get("href")
            if href:
                self._flush_trailing()
                self._in_a = True
                self._current_href = href
                self._current_text = []

    def handle_data(self, data: str):
        if self._in_a:
            self._current_text.append(data)
        elif self._last_entry_idx is not None:
            self._after_a_buf.append(data)

    def handle_endtag(self, tag: str):
        t = tag.lower()
        if t == "a" and self._in_a:
            href = self._current_href or ""
            text = html.unescape("".join(self._current_text)).strip()
            self.entries.append([href, text, ""])
            self._last_entry_idx = len(self.entries) - 1
            self._after_a_buf = []
            self._in_a = False
            self._current_href = None
            self._current_text = []
        elif t in ("tr", "td", "li", "p", "div"):
            if t != "td":
                self._flush_trailing()
                self._last_entry_idx = None

    def close(self):
        self._flush_trailing()
        super().close()


def parse_rclone_directory_listing(body: str, content_type: str = "", current_dir: str = "") -> List[Dict]:
    """
    Parse either a JSON array (rclone rc/json listing) or standard HTML
    directory index returned by `rclone serve http`.
    Returns a list of dicts: {"name": str, "is_dir": bool, "size": int}.
    """
    results: List[Dict] = []
    ct = (content_type or "").lower()
    stripped = (body or "").lstrip()

    if "json" in ct or stripped.startswith("[") or stripped.startswith("{"):
        try:
            payload = json.loads(body)
            items = payload.get("list", []) if isinstance(payload, dict) else payload
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    raw_name = str(item.get("Name") or item.get("name") or "").replace("\\", "/").strip()
                    is_dir = bool(item.get("IsDir") or item.get("is_dir") or raw_name.endswith("/"))
                    cleaned = raw_name.rstrip("/")
                    name = posixpath.basename(cleaned) if cleaned else ""
                    if not name or name in (".", ".."):
                        continue
                    size = 0
                    try:
                        size = max(0, int(item.get("Size") or item.get("size") or 0))
                    except (TypeError, ValueError):
                        size = 0
                    results.append({
                        "name": name,
                        "is_dir": is_dir,
                        "size": size,
                    })
                return results
        except Exception:
            pass

    parser = _RcloneHtmlIndexParser()
    try:
        parser.feed(body or "")
        parser.close()
    except Exception:
        return results

    cur_dir_norm = _normalize_rel_path(current_dir)
    seen = set()
    for raw_href, _text, trailing in parser.entries:
        href = raw_href.strip()
        if not href or href.startswith(("?", "#", "mailto:", "javascript:", "//")):
            continue
        if "://" in href:
            continue
        # Strip query string and fragment before basename extraction
        href_path = href.split("#", 1)[0].split("?", 1)[0]
        if not href_path or href_path in ("../", "..", "./", ".", "/"):
            continue
        raw_unquoted = urllib.parse.unquote(href_path)
        if "\\" in raw_unquoted or "\x00" in raw_unquoted:
            continue
        if any(seg in (".", "..") for seg in raw_unquoted.split("/")):
            continue
        # Skip absolute parent/breadcrumb and sibling links (e.g. "/Movies/" or "/Secret/" while inside "Movies")
        if href_path.startswith("/"):
            abs_rel = _normalize_rel_path(raw_unquoted.rstrip("/"))
            if not abs_rel or abs_rel == cur_dir_norm or cur_dir_norm.startswith(abs_rel + "/"):
                continue
            if cur_dir_norm and not abs_rel.startswith(cur_dir_norm + "/"):
                continue
        is_dir = href_path.endswith("/")
        decoded = raw_unquoted.rstrip("/")
        name = posixpath.basename(decoded)
        if not name or name in (".", ".."):
            continue
        key = (name, is_dir)
        if key in seen:
            continue
        seen.add(key)
        size = 0 if is_dir else _parse_human_size(trailing)
        results.append({"name": name, "is_dir": is_dir, "size": size})
    return results


def _guess_mime(filename: str) -> str:
    ext = posixpath.splitext(filename.lower())[1]
    if ext == ".mkv":
        return "video/x-matroska"
    if ext in (".mp4", ".m4v"):
        return "video/mp4"
    if ext == ".webm":
        return "video/webm"
    if ext in (".ts", ".m2ts"):
        return "video/mp2t"
    if ext == ".srt":
        return "application/x-subrip; charset=utf-8"
    if ext == ".vtt":
        return "text/vtt; charset=utf-8"
    if ext in (".ass", ".ssa"):
        return "text/x-ssa; charset=utf-8"
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def _extract_year_simple(name: str) -> Optional[int]:
    matches = list(re.finditer(r"(?<!\d)(19\d{2}|20[0-3]\d)(?!\d)", name or ""))
    if not matches:
        return None
    try:
        yr = int(matches[-1].group(1))
        return yr if 1900 <= yr <= 2039 else None
    except ValueError:
        return None


def _clean_display_title(filename: str) -> str:
    stem = posixpath.splitext(filename)[0]
    cleaned = re.sub(r"[._]+", " ", stem)
    cleaned = re.sub(r"\s*[\[\(].*?[\]\)]\s*", " ", cleaned)
    cleaned = re.sub(
        r"\b(2160p|1440p|1080p|720p|576p|480p|4k|uhd|web[- ]?dl|webrip|bluray|bdrip|hdrip|x264|x265|hevc|h\.?264|h\.?265|aac|ddp?5\.?1|atmos|10bit|hdr10?|remux)\b.*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\bS\d{1,2}\s*E\d{1,3}\b.*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -")
    return cleaned or stem


def _validate_target_url(url: str, resolve_dns: bool = False) -> Tuple[str, str]:
    """Validate URL scheme/userinfo/SSRF and return (scheme, netloc)."""
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        raise RuntimeError("Invalid rclone URL")
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise RuntimeError("Invalid rclone URL scheme")
    if parsed.username is not None or parsed.password is not None:
        raise RuntimeError("Invalid rclone URL credentials")
    if not config_store.is_safe_rclone_host(parsed.hostname, port=port, resolve_dns=resolve_dns):
        raise RuntimeError("rclone target host blocked by SSRF policy")
    return scheme, parsed.netloc.lower()


async def _validate_target_url_async(url: str, resolve_dns: bool = True) -> Tuple[str, str]:
    """Non-blocking wrapper validating URL + DNS against SSRF policy."""
    return await asyncio.to_thread(_validate_target_url, url, resolve_dns)


def _resolve_target_url(url: str) -> Tuple[str, str, str, str]:
    """Validate URL, resolve DNS once against SSRF policy, and return (scheme, netloc, orig_host, pinned_url)."""
    scheme, orig_netloc = _validate_target_url(url, resolve_dns=False)
    parsed = urllib.parse.urlsplit(url)
    port = parsed.port
    orig_host = (parsed.hostname or "").strip().lower().rstrip(".")
    if orig_host.startswith("[") and orig_host.endswith("]"):
        orig_host = orig_host[1:-1]
    if not orig_host:
        raise RuntimeError("Invalid rclone URL scheme")

    pinned_ip: Optional[str] = None
    try:
        ip_obj = ipaddress.ip_address(orig_host)
        if config_store.is_blocked_ssrf_ip(ip_obj):
            raise RuntimeError("rclone target host blocked by SSRF policy")
        pinned_ip = str(ip_obj)
    except ValueError:
        effective_port = port if port is not None else (443 if scheme == "https" else 80)
        try:
            infos = socket.getaddrinfo(orig_host, effective_port, type=socket.SOCK_STREAM)
        except OSError:
            raise RuntimeError("rclone target host blocked by SSRF policy")
        if not infos:
            raise RuntimeError("rclone target host blocked by SSRF policy")
        validated_ips: List[str] = []
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            try:
                ip_obj = ipaddress.ip_address(sockaddr[0])
            except ValueError:
                raise RuntimeError("rclone target host blocked by SSRF policy")
            if config_store.is_blocked_ssrf_ip(ip_obj):
                raise RuntimeError("rclone target host blocked by SSRF policy")
            validated_ips.append(str(ip_obj))
        if not validated_ips:
            raise RuntimeError("rclone target host blocked by SSRF policy")
        pinned_ip = validated_ips[0]

    host_literal = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    pinned_netloc = f"{host_literal}:{port}" if port is not None else host_literal
    pinned_url = urllib.parse.urlunsplit((scheme, pinned_netloc, parsed.path, parsed.query, parsed.fragment))
    return scheme, orig_netloc, orig_host, pinned_url


async def _resolve_target_url_async(url: str) -> Tuple[str, str, str, str]:
    """Non-blocking wrapper resolving DNS once and pinning a validated IP literal."""
    return await asyncio.to_thread(_resolve_target_url, url)


class RcloneGDriveClient:
    """Async client & SQLite-backed index for the user's own rclone HTTP server."""

    def __init__(self):
        self._loop_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
        self._loop_clients: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
        self._videos: List[Dict] = []
        self._subtitles: List[Dict] = []
        self._by_id: Dict[str, Dict] = {}
        self._last_sync: float = 0.0
        self._last_error: str = ""
        self._last_error_ts: float = 0.0
        self._loaded_from_db: bool = False
        self._refresh_task: Optional[asyncio.Task] = None
        self._generation: int = 0

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._loop_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._loop_locks[loop] = lock
        return lock

    def _base_url(self) -> str:
        return str(getattr(Config, "GDRIVE_RCLONE_URL", "") or "").strip().rstrip("/")

    def _root_path(self) -> str:
        return _normalize_root_path(getattr(Config, "GDRIVE_RCLONE_ROOT", "/") or "/")

    def _ttl_seconds(self) -> int:
        try:
            val = int(getattr(Config, "GDRIVE_RCLONE_TTL", 300) or 300)
            return max(30, min(86400, val))
        except (TypeError, ValueError):
            return 300

    def _config_sig(self) -> str:
        raw = f"{self._base_url()}|{self._root_path()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def auth_tuple(self) -> Optional[Tuple[str, str]]:
        user = str(getattr(Config, "GDRIVE_RCLONE_USER", "") or "").strip()
        pw = str(getattr(Config, "GDRIVE_RCLONE_PASS", "") or "")
        if user or pw:
            return (user, pw)
        return None

    def build_upstream_url(self, rel_path: str) -> str:
        base = self._base_url()
        norm = _normalize_rel_path(rel_path)
        encoded = urllib.parse.quote(norm, safe="/")
        return f"{base}/{encoded}" if encoded else f"{base}/"

    def get_http_client(self) -> httpx.AsyncClient:
        """Return a pooled event-loop-scoped AsyncClient with redirects disabled."""
        loop = asyncio.get_running_loop()
        client = self._loop_clients.get(loop)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0),
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            )
            self._loop_clients[loop] = client
        return client

    async def send_safe_stream_request(
        self,
        method: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
    ) -> httpx.Response:
        """Send an HTTP request with SSRF checks and safe same-origin redirect handling."""
        req_headers = dict(headers or {})
        req_headers.setdefault("Accept-Encoding", "identity")
        cur_url = url
        orig_scheme, orig_netloc, cur_host, cur_pinned_url = await _resolve_target_url_async(cur_url)
        cur_scheme, cur_netloc = orig_scheme, orig_netloc
        client = self.get_http_client()
        auth = self.auth_tuple()

        for _ in range(_MAX_REDIRECTS + 1):
            hop_headers = {k: v for k, v in req_headers.items() if k.lower() != "host"}
            hop_headers["Host"] = cur_netloc
            if cur_scheme == "https":
                req = client.build_request(
                    method,
                    cur_pinned_url,
                    headers=hop_headers,
                    extensions={"sni_hostname": cur_host},
                )
            else:
                req = client.build_request(method, cur_pinned_url, headers=hop_headers)
            resp = await client.send(req, auth=auth, stream=True)
            if resp.status_code not in (301, 302, 303, 307, 308):
                return resp
            location = resp.headers.get("location")
            await resp.aclose()
            if not location:
                raise RuntimeError("Invalid redirect from rclone server")
            next_url = urllib.parse.urljoin(cur_url, location)
            n_scheme, n_netloc = _validate_target_url(next_url, resolve_dns=False)
            # Refuse cross-origin redirects and HTTPS -> HTTP downgrades
            if n_netloc != orig_netloc or (orig_scheme == "https" and n_scheme != "https"):
                raise RuntimeError("Cross-origin redirect blocked by SSRF policy")
            n_scheme, n_netloc, n_host, n_pinned_url = await _resolve_target_url_async(next_url)
            cur_url = next_url
            cur_scheme, cur_netloc, cur_host, cur_pinned_url = n_scheme, n_netloc, n_host, n_pinned_url
        raise RuntimeError("Too many redirects from rclone server")

    async def _fetch_text_capped(self, url: str, max_bytes: int = _MAX_LISTING_BYTES) -> Tuple[int, str, str]:
        resp = await self.send_safe_stream_request("GET", url)
        try:
            if resp.status_code != 200:
                return resp.status_code, "", resp.headers.get("content-type", "")
            buf = bytearray()
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise RuntimeError("rclone directory listing exceeded size limit")
            ct = resp.headers.get("content-type", "")
            return resp.status_code, buf.decode("utf-8", errors="replace"), ct
        finally:
            await resp.aclose()

    async def close(self):
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
            try:
                await asyncio.wait_for(self._refresh_task, timeout=2.0)
            except Exception:
                pass
        self._refresh_task = None
        try:
            running = asyncio.get_running_loop()
            client = self._loop_clients.pop(running, None)
            if client is not None and not client.is_closed:
                await client.aclose()
        except Exception:
            pass

    def clear_cache(self, clear_db: bool = True):
        self._generation += 1
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = None
        self._videos = []
        self._subtitles = []
        self._by_id = {}
        self._last_sync = 0.0
        self._last_error = ""
        self._last_error_ts = 0.0
        self._loaded_from_db = False
        if clear_db:
            try:
                cache.cache_delete(_INDEX_CACHE_NS, _INDEX_CACHE_KEY)
            except Exception:
                pass

    def _load_persisted_index(self) -> None:
        if self._loaded_from_db or self._videos or self._subtitles:
            return
        self._loaded_from_db = True
        try:
            stored = cache.cache_get(_INDEX_CACHE_NS, _INDEX_CACHE_KEY)
            if isinstance(stored, dict) and stored.get("sig") == self._config_sig():
                vids = stored.get("videos")
                subs = stored.get("subtitles")
                if isinstance(vids, list) and isinstance(subs, list):
                    self._videos = vids
                    self._subtitles = subs
                    self._by_id = {e["id"]: e for e in (vids + subs) if isinstance(e, dict) and e.get("id")}
                    self._last_sync = float(stored.get("last_sync") or 0.0)
        except Exception:
            pass

    def _persist_index(self) -> None:
        try:
            cache.cache_set(
                _INDEX_CACHE_NS,
                _INDEX_CACHE_KEY,
                {
                    "sig": self._config_sig(),
                    "last_sync": self._last_sync,
                    "videos": self._videos,
                    "subtitles": self._subtitles,
                },
                ttl=max(self._ttl_seconds() * 6, 3600),
            )
        except Exception:
            pass

    def _sort_videos(self, items: List[Dict]) -> List[Dict]:
        return sorted(
            items,
            key=lambda v: (
                (v.get("title") or v.get("name") or "").lower(),
                v.get("season") if v.get("season") is not None else -1,
                v.get("episode") if v.get("episode") is not None else -1,
                (v.get("rel_path") or "").lower(),
            ),
        )

    async def sync_index(self, force: bool = False) -> Dict:
        """Walk the configured rclone HTTP server and refresh the local video/subtitle index."""
        if not is_gdrive_enabled():
            self.clear_cache(clear_db=False)
            return self.get_status()

        self._load_persisted_index()
        now = time.time()
        stale = self._last_sync <= 0 or (now - self._last_sync) >= self._ttl_seconds()
        if not force and not stale:
            return self.get_status()
        if not force and self._last_error_ts > 0 and (now - self._last_error_ts) < 30.0:
            return self.get_status()

        # Stale-while-revalidate: if we already have cached entries, refresh in background
        if not force and (self._videos or self._subtitles):
            if self._refresh_task is None or self._refresh_task.done():
                self._refresh_task = asyncio.create_task(self._do_sync_index(force=True))
            return self.get_status()

        return await self._do_sync_index(force=force)

    async def _do_sync_index(self, force: bool = False) -> Dict:
        async with self._get_lock():
            now = time.time()
            if not force and self._last_sync > 0 and (now - self._last_sync) < self._ttl_seconds():
                return self.get_status()
            if not force and self._last_error_ts > 0 and (now - self._last_error_ts) < 30.0:
                return self.get_status()

            gen = self._generation
            start_sig = self._config_sig()
            videos: List[Dict] = []
            subtitles: List[Dict] = []
            by_id: Dict[str, Dict] = {}
            root_rel = _normalize_rel_path(self._root_path())
            queue: List[Tuple[str, int]] = [(root_rel, 0)]
            visited = set()
            deadline = time.monotonic() + _INDEX_TOTAL_BUDGET_S
            had_partial_error = False

            try:
                hit_limit = False
                while queue and not hit_limit:
                    if not (is_gdrive_enabled() and gen == self._generation and self._config_sig() == start_sig):
                        return self.get_status()
                    if len(videos) + len(subtitles) >= _MAX_INDEXED_ENTRIES:
                        hit_limit = True
                        break
                    if time.monotonic() >= deadline:
                        had_partial_error = True
                        break
                    dir_rel, depth = queue.pop(0)
                    if dir_rel in visited or depth > _MAX_RECURSION_DEPTH:
                        continue
                    visited.add(dir_rel)

                    dir_url = self.build_upstream_url(dir_rel)
                    if not dir_url.endswith("/"):
                        dir_url += "/"
                    status_code, body_text, content_type = await self._fetch_text_capped(dir_url)
                    if not (is_gdrive_enabled() and gen == self._generation and self._config_sig() == start_sig):
                        return self.get_status()
                    if status_code != 200:
                        if depth == 0:
                            raise RuntimeError(f"rclone server returned HTTP {status_code}")
                        had_partial_error = True
                        continue

                    entries = parse_rclone_directory_listing(body_text, content_type, current_dir=dir_rel)
                    for item in entries:
                        if len(videos) + len(subtitles) >= _MAX_INDEXED_ENTRIES:
                            hit_limit = True
                            break
                        name = item["name"]
                        child_rel = f"{dir_rel}/{name}" if dir_rel else name
                        if item["is_dir"]:
                            if depth + 1 <= _MAX_RECURSION_DEPTH:
                                queue.append((child_rel, depth + 1))
                            continue

                        ext = posixpath.splitext(name.lower())[1]
                        file_id = make_gdrive_file_id(child_rel)
                        size = int(item.get("size") or 0)

                        if ext in VIDEO_EXTENSIONS:
                            season, episode = parse_season_episode(name)
                            if season is None and _SEASON_DIR_RE.match(posixpath.basename(dir_rel or "")):
                                m_s = re.search(r"(\d{1,3})", posixpath.basename(dir_rel))
                                m_e = re.search(r"(?<!\d)(\d{1,3})(?!\d)", posixpath.splitext(name)[0])
                                if m_s and m_e:
                                    season = int(m_s.group(1))
                                    episode = int(m_e.group(1))
                            media_type = "series" if (season is not None and episode is not None) else "movie"
                            entry = {
                                "id": file_id,
                                "kind": "video",
                                "name": name,
                                "rel_path": child_rel,
                                "dir_path": dir_rel,
                                "show_dir": _show_group_dir(dir_rel),
                                "size": size,
                                "size_str": format_size(size) if size > 0 else "",
                                "resolution": extract_resolution(name),
                                "ext": ext.lstrip(".").upper(),
                                "mime": _guess_mime(name),
                                "title": _clean_display_title(name),
                                "year": _extract_year_simple(name),
                                "season": season,
                                "episode": episode,
                                "media_type": media_type,
                            }
                            videos.append(entry)
                            by_id[file_id] = entry
                        elif ext in SUBTITLE_EXTENSIONS:
                            entry = {
                                "id": file_id,
                                "kind": "subtitle",
                                "name": name,
                                "rel_path": child_rel,
                                "dir_path": dir_rel,
                                "size": size,
                                "ext": ext.lstrip(".").lower(),
                                "mime": _guess_mime(name),
                                "lang": detect_language_from_filename(name) or "und",
                            }
                            subtitles.append(entry)
                            by_id[file_id] = entry

                if not (is_gdrive_enabled() and gen == self._generation and self._config_sig() == start_sig):
                    return self.get_status()
                videos = self._sort_videos(videos)
                self._videos = videos
                self._subtitles = subtitles
                self._by_id = by_id
                if had_partial_error:
                    self._last_error = "Partial sync completed (budget or subfolder error)"
                    self._last_error_ts = time.time()
                else:
                    self._last_sync = time.time()
                    self._last_error_ts = 0.0
                    if hit_limit:
                        self._last_error = f"Index capped at {_MAX_INDEXED_ENTRIES} entries"
                        logger.warning(f"rclone Google Drive index reached cap of {_MAX_INDEXED_ENTRIES} entries")
                    else:
                        self._last_error = ""
                    self._persist_index()
            except Exception as e:
                if not (is_gdrive_enabled() and gen == self._generation and self._config_sig() == start_sig):
                    return self.get_status()
                safe_err = _sanitize_upstream_error(e)
                self._last_error = safe_err
                self._last_error_ts = time.time()
                logger.warning(f"rclone Google Drive index sync failed: {safe_err}")

            return self.get_status()

    async def test_connection(self) -> Dict:
        """Test reachability of the configured rclone HTTP server without leaking credentials/URL."""
        if not is_gdrive_enabled():
            return {"ok": False, "detail": "Google Drive (rclone) is disabled or URL is invalid."}
        try:
            root_rel = _normalize_rel_path(self._root_path())
            dir_url = self.build_upstream_url(root_rel)
            if not dir_url.endswith("/"):
                dir_url += "/"
            status_code, body_text, content_type = await self._fetch_text_capped(dir_url, max_bytes=1024 * 1024)
            if status_code != 200:
                return {"ok": False, "detail": f"rclone server returned HTTP {status_code}."}
            entries = parse_rclone_directory_listing(body_text, content_type, current_dir=root_rel)
            return {"ok": True, "entries": len(entries)}
        except Exception as e:
            return {"ok": False, "detail": _sanitize_upstream_error(e)}

    async def get_videos(self, media_type: Optional[str] = None, query: str = "") -> List[Dict]:
        await self.sync_index(force=False)
        items = self._videos
        if media_type in ("movie", "series"):
            items = [v for v in items if v.get("media_type") == media_type]
        if query:
            q_tokens = [t for t in re.split(r"[\s._-]+", query.strip().lower()) if t]
            if q_tokens:
                items = [
                    v for v in items
                    if all(
                        tok in (v.get("name", "") + " " + v.get("title", "") + " " + v.get("dir_path", "")).lower()
                        for tok in q_tokens
                    )
                ]
        return self._sort_videos(list(items))

    async def get_file_by_id(self, file_id: str) -> Optional[Dict]:
        await self.sync_index(force=False)
        return self._by_id.get(file_id)

    async def match_title(
        self,
        title: str,
        year: Optional[int] = None,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        media_type: Optional[str] = None,
        alt_titles: Optional[List[str]] = None,
        abs_episode: Optional[int] = None,
    ) -> List[Dict]:
        """Return indexed Google Drive videos matching a Stremio/Nuvio title request."""
        if not is_gdrive_enabled() or not title:
            return []
        await self.sync_index(force=False)
        matcher = VideoMatcher()
        matched: List[Tuple[int, Dict]] = []
        for v in self._videos:
            # Allow folder name context as lightweight caption so "Shows/Demo/01.mkv" or "Shows/Demo/S01E01.mkv" matches "Demo"
            folder_ctx = (v.get("show_dir") or v.get("dir_path") or "").replace("/", " ")
            v_title = v.get("title") or ""
            is_ep_only = bool(_EPISODE_ONLY_TITLE_RE.match(v_title.strip()))
            use_folder_ctx = not v_title or v_title.isdigit() or is_ep_only
            match_name = f"{folder_ctx} {v['name']}" if (is_ep_only and folder_ctx) else v["name"]
            score = matcher.calculate_match_score(
                match_name,
                folder_ctx if use_folder_ctx else "",
                title,
                year=year,
                season=season,
                episode=episode,
                alt_titles=alt_titles,
                abs_episode=abs_episode,
            )
            if score >= matcher.score_threshold:
                matched.append((score, v))
        matched.sort(key=lambda pair: (-pair[0], -int(pair[1].get("size") or 0), pair[1]["name"]))
        return [v for _, v in matched]

    async def find_subtitles_for_video(self, video_entry: Dict) -> List[Dict]:
        """Find companion subtitle files inside the SAME directory matching stem or S/E."""
        if not video_entry:
            return []
        await self.sync_index(force=False)
        v_dir = video_entry.get("dir_path", "")
        v_stem = posixpath.splitext(video_entry.get("name", ""))[0].lower()
        v_season = video_entry.get("season")
        v_episode = video_entry.get("episode")
        found: List[Dict] = []
        for sub in self._subtitles:
            if sub.get("dir_path", "") != v_dir:
                continue
            s_stem = posixpath.splitext(sub.get("name", ""))[0].lower()
            if s_stem == v_stem or s_stem.startswith(v_stem + ".") or s_stem.startswith(v_stem + "_"):
                found.append(sub)
            elif v_season is not None and v_episode is not None:
                s_s, s_e = parse_season_episode(sub.get("name", ""))
                if s_s == v_season and s_e == v_episode:
                    found.append(sub)
        return found

    def get_status(self) -> Dict:
        """Safe status summary exposing zero secrets or raw rclone URLs."""
        return {
            "enabled": is_gdrive_enabled(),
            "indexed_videos": len(self._videos),
            "indexed_subtitles": len(self._subtitles),
            "last_sync": int(self._last_sync) if self._last_sync else 0,
            "error": self._last_error,
        }


gdrive_client = RcloneGDriveClient()

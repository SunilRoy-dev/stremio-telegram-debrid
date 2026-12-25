import re
import logging
import unicodedata
from typing import Optional

logger = logging.getLogger("utils")

VIDEO_EXTENSIONS = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".ts", ".m2ts", ".m4v")
SUBTITLE_EXTENSIONS = (".srt", ".vtt", ".ass", ".ssa", ".sub")
SUBTITLE_EXTS = SUBTITLE_EXTENSIONS
IMDB_ID_RE = re.compile(r"^tt\d{4,12}$", re.IGNORECASE)

_NON_VIDEO_DOC_EXTENSIONS = (
    ".nfo", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg",
    ".txt", ".md", ".pdf", ".doc", ".docx", ".rar", ".7z", ".zip",
    ".tar", ".gz", ".bz2", ".xz", ".iso", ".idx",
) + SUBTITLE_EXTENSIONS

_STRIP_EXT_RE = re.compile(
    r"\.(?:mp4|mkv|avi|mov|wmv|flv|webm|ts|m2ts|m4v|mpg|mpeg|ogv|3gp|"
    r"srt|vtt|ass|ssa|sub|idx|"
    r"zip|rar|7z|tar|gz|bin|iso)(?:\.0\d{2,3})?$",
    re.IGNORECASE,
)

_YEAR_RE = re.compile(r"(?<![A-Za-z0-9])(19\d{2}|20[0-3]\d)(?![A-Za-z0-9])")
_ASPECT_RATIOS = {(4, 3), (16, 9), (16, 10), (21, 9), (3, 2), (5, 4)}

_MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".wmv": "video/x-ms-wmv",
    ".flv": "video/x-flv",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
}


def to_int_chat(val):
    try:
        return int(val)
    except (ValueError, TypeError):
        return val


def is_ascii_digits(s) -> bool:
    return isinstance(s, str) and bool(s) and s.isascii() and s.isdigit()


def res_tag(res_str: str) -> str:
    if not res_str or res_str == "Unknown":
        return ""
    return f" [{res_str}]"


def behavior_hints(filename: str = "", video_size: int = 0, binge_group: str = None) -> dict:
    hints = {"notWebReady": True}
    if filename:
        hints["filename"] = filename
    try:
        sz = int(video_size or 0)
        if sz > 0:
            hints["videoSize"] = sz
    except (TypeError, ValueError):
        pass
    if binge_group:
        hints["bingeGroup"] = binge_group
    return hints


def media_size(msg) -> int:
    media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
    return int(getattr(media, "file_size", 0) or 0) if media else 0


def format_size(bytes_size: int) -> str:
    if not bytes_size:
        return "0 B"
    try:
        size = float(bytes_size)
    except (TypeError, ValueError):
        return "0 B"
    if size <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} TB"


def is_video_file(filename: str) -> bool:
    return bool(filename) and filename.strip().lower().endswith(VIDEO_EXTENSIONS)


def is_subtitle_file(filename: str) -> bool:
    return bool(filename) and filename.strip().lower().endswith(SUBTITLE_EXTENSIONS)


def is_video_media(msg, filename: str = "") -> bool:
    """Return True when a Telegram message represents an actual video (or split video part)."""
    if not msg or getattr(msg, "audio", None):
        return False
    media = getattr(msg, "video", None) or getattr(msg, "document", None)
    if not media:
        return False
    fn = (filename if filename else get_message_filename(msg)).strip().lower()
    fn_no_split = re.sub(r"\.0\d{2,3}$", "", fn)
    if fn_no_split and fn_no_split.endswith(_NON_VIDEO_DOC_EXTENSIONS):
        return False
    if fn_no_split.endswith(VIDEO_EXTENSIONS):
        return True
    mime = (getattr(media, "mime_type", None) or "").strip().lower()
    return bool(getattr(msg, "video", None)) or mime.startswith("video/")


def infer_video_mime(filename: str, telegram_mime: str = None) -> str:
    """Prefer container extension over generic Telegram mime types like application/octet-stream."""
    if filename:
        lower = re.sub(r"\.0\d{2,3}$", "", filename.strip().lower())
        for ext, mime in _MIME_BY_EXT.items():
            if lower.endswith(ext):
                return mime
    if telegram_mime and telegram_mime not in ("application/octet-stream", "application/x-binary"):
        return telegram_mime
    return "video/mp4"


_CONTAINER_BADGE_BY_EXT = {
    ".mkv": "MKV",
    ".mp4": "MP4",
    ".m4v": "MP4",
    ".webm": "WEBM",
    ".avi": "AVI",
    ".mov": "MOV",
    ".wmv": "WMV",
    ".flv": "FLV",
    ".ts": "TS",
    ".m2ts": "TS",
    ".zip": "ZIP",
}

_CONTAINER_BADGE_BY_MIME = {
    "video/x-matroska": "MKV",
    "video/mkv": "MKV",
    "video/mp4": "MP4",
    "video/webm": "WEBM",
    "video/x-msvideo": "AVI",
    "video/quicktime": "MOV",
    "video/mp2t": "TS",
    "application/zip": "ZIP",
}


def get_container_badge(filename: str, telegram_mime: str = "") -> str:
    """Return a short uppercase container label (e.g. MKV, MP4) from filename or MIME type."""
    if filename:
        lower = re.sub(r"\.0\d{2,3}$", "", filename.strip().lower())
        for ext, badge in _CONTAINER_BADGE_BY_EXT.items():
            if lower.endswith(ext):
                return badge
    mime = (telegram_mime or "").strip().lower().split(";", 1)[0]
    if mime in _CONTAINER_BADGE_BY_MIME:
        return _CONTAINER_BADGE_BY_MIME[mime]
    if "matroska" in mime:
        return "MKV"
    if "webm" in mime:
        return "WEBM"
    if "mp4" in mime:
        return "MP4"
    return ""


def get_message_filename(msg) -> str:
    """Extract the most informative filename for a Telegram media message."""
    media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
    if not media:
        return ""
    raw_name = (getattr(media, "file_name", None) or "").strip()
    caption = (getattr(msg, "caption", None) or "").strip()
    first_cap_line = caption.splitlines()[0].strip() if caption else ""

    # Telegram often names forwarded/re-encoded videos "video.mp4" or omits file_name
    if not raw_name or raw_name.lower() in ("video.mp4", "video.mkv", "document", "file"):
        if first_cap_line:
            safe_cap = first_cap_line.replace("/", "-").replace("\\", "-").strip()
            if not safe_cap:
                safe_cap = first_cap_line
            if raw_name and "." in raw_name:
                raw_ext = "." + raw_name.rsplit(".", 1)[1].lower()
                # Preserve non-mp4 container extensions when falling back to caption
                # (plain "video.mp4" keeps the bare caption expected by callers/tests).
                if (
                    raw_ext != ".mp4"
                    and raw_ext in (VIDEO_EXTENSIONS + (".zip", ".rar", ".7z") + SUBTITLE_EXTENSIONS)
                    and not safe_cap.lower().endswith(raw_ext)
                    and not _STRIP_EXT_RE.search(safe_cap)
                ):
                    return f"{safe_cap}{raw_ext}"
            return safe_cap
    return raw_name or first_cap_line or f"Telegram File {getattr(msg, 'id', 'unknown')}"


_NORM_MAP = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
    "uno": "1", "dos": "2", "tres": "3", "cuatro": "4", "cinco": "5",
    "seis": "6", "siete": "7", "ocho": "8", "nueve": "9", "diez": "10",
    "temporada": "season", "temp": "season", "capitulo": "episode",
    "capítulo": "episode", "cap": "episode", "ep": "episode",
}


def _normalize_filename(text: str) -> str:
    if not text:
        return ""
    stripped = _STRIP_EXT_RE.sub("", text.strip().lower())
    stripped = re.sub(r"\.0\d{2,3}$", "", stripped)
    # Preserve ASCII '-' so standalone "Show - 01" episode markers stay intact
    t = re.sub(r"[._]", " ", stripped)
    tokens = [_NORM_MAP.get(w, w) for w in t.split()]
    return " ".join(tokens)


_SEASON_EPISODE_PATTERNS = [
    re.compile(r"(?<![a-z0-9])s\s*(?P<s>\d{1,2})\s*[.\-_ ]?\s*e\s*(?P<e>\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])season\s*(?P<s>\d{1,2})\D{0,10}?episode\s*(?P<e>\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])t\s*(?P<s>\d{1,2})\s*[.\-_ ]?\s*c\s*(?P<e>\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<!\d)(?P<s>\d{1,2})[xX](?P<e>\d{1,3})(?![a-z0-9])"),
]

_EPISODE_SEASON_PATTERNS = [
    re.compile(r"(?<![a-z0-9])e\s*(?P<e>\d{1,3})\s*[.\-_ xX]?\s*s\s*(?P<s>\d{1,2})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])episode\s*(?P<e>\d{1,3})\D{0,10}?season\s*(?P<s>\d{1,2})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])c\s*(?P<e>\d{1,3})\s*[.\-_ ]?\s*t\s*(?P<s>\d{1,2})(?![a-z0-9])", re.IGNORECASE),
]

_STANDALONE_EPISODE_PATTERNS = [
    re.compile(r"(?<![a-z0-9])ep(?:isode)?\s*[.\-_ ]?\s*(?P<e>\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])cap(?:itulo|ítulo)?\s*[.\-_ ]?\s*(?P<e>\d{1,3})(?![a-z0-9])", re.IGNORECASE),
    re.compile(
        r"(?:(?<![a-z0-9])(?:ep|episode|cap)\s*|[-–]\s*)\[(?P<e>\d{2,3})\]"
        r"|\[(?P<e2>\d{2,3})\](?=\s*(?:\[|\(|\b(?:2160|1080|720|480|360)p\b|\b4k\b|\bhevc\b|\b[hx]26[45]\b|\bv\d\b))",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|\s)[-–]\s*(?P<e>\d{2,3})"
        r"(?=\s*(?:$|\.|\[|\(|\b(?:2160|1080|720|480|360)p\b|\b4k\b|\bhevc\b|\b[hx]26[45]\b))",
        re.IGNORECASE,
    ),
]


def _is_false_x_pair(pat, match, fn: str) -> bool:
    if "xX" not in pat.pattern or "s\\s*" in pat.pattern or "e\\s*" in pat.pattern:
        return False
    try:
        s_raw = match.group("s")
        e_raw = match.group("e")
        s_int, e_int = int(s_raw), int(e_raw)
    except (ValueError, IndexError):
        return True
    # Reject aspect ratios like 4x3 or 16x9 when unpadded
    if (s_int, e_int) in _ASPECT_RATIOS and len(e_raw) == 1:
        return True
    # Reject NxN movie titles like 10x10 (2018) when unpadded and a standalone year is present
    if s_int == e_int and _YEAR_RE.search(fn) and not (len(e_raw) >= 2 and e_raw.startswith("0")):
        return True
    return False


def parse_season_episode(filename: str) -> tuple:
    if not filename:
        return None, None

    fn = _normalize_filename(filename)
    for pat in _SEASON_EPISODE_PATTERNS + _EPISODE_SEASON_PATTERNS:
        m = pat.search(fn)
        if m:
            if _is_false_x_pair(pat, m, fn):
                continue
            try:
                return int(m.group("s")), int(m.group("e"))
            except (ValueError, KeyError, IndexError):
                pass

    # Standalone episode tokens (e.g. "Episode 3", "Cap 04", "Show - 01") should not turn
    # movie titles containing a standalone year (e.g. "Demo.Episode.3.2005.mkv") into series.
    if _YEAR_RE.search(fn):
        return None, None

    for pat in _STANDALONE_EPISODE_PATTERNS:
        m = pat.search(fn)
        if m:
            try:
                gd = m.groupdict()
                ep_str = gd.get("e") or gd.get("e2")
                if ep_str is not None:
                    return 1, int(ep_str)
            except (ValueError, KeyError, IndexError):
                pass

    return None, None


def matches_episode(filename: str, season: int, episode: int) -> bool:
    if season is None or episode is None:
        return True

    f_season, f_episode = parse_season_episode(filename)
    if f_season == season and f_episode == episode:
        return True
    if f_season is not None and f_episode is not None:
        return False

    fn = _normalize_filename(filename)
    patterns = [
        rf"\bs\s*{season:02d}\s*[.\-_ ]?\s*e\s*{episode:02d}\b",
        rf"\bs\s*{season}\s*[.\-_ ]?\s*e\s*{episode:02d}\b",
        rf"(?<!\d){season}[xX]{episode:02d}(?!\d)",
        rf"(?<!\d){season}[xX]{episode}(?!\d)",
        rf"\[season\s*0*{season}\].*?\[episode\s*0*{episode}\]",
        rf"season\s*0*{season}\D{{0,20}}?episode\s*0*{episode}(?!\d)",
        rf"\bt\s*{season:02d}\s*c\s*{episode:02d}\b",
        rf"\bt\s*{season}\s*c\s*{episode}\b",
    ]

    # Guard bare numeric form (e.g. 102) against resolutions (720p/1080p/480p) and years
    compact_num = f"{season}{episode:02d}"
    if not (len(compact_num) == 4 and compact_num[:2] in ("19", "20")):
        patterns.append(rf"(?<!\d){season}{episode:02d}(?![0-9pPiI])")

    has_explicit_season = any(
        re.search(p, fn, re.IGNORECASE)
        for p in (r"\bs\d", r"\bseason\s*\d", r"\bt\d", r"\d+[xX]\d")
    )
    if season == 1 and not has_explicit_season and not _YEAR_RE.search(fn):
        patterns.extend([
            rf"\bepisode\s*0*{episode}\b",
            rf"\bcap\s*0*{episode}\b",
            rf"(?:ep|episode|cap|[-–])\s*\[0*{episode}\]",
            rf"(?:^|\s)[-–]\s*0*{episode:02d}(?=\s*(?:$|\.|\[|\())",
        ])

    return any(re.search(pat, fn, re.IGNORECASE) for pat in patterns)


SUBTITLE_TAG_RE = re.compile(
    r"(?:[._\- ]+(?:eng|en|english|spa|es|spanish|fre|fr|french|hin|hi|hindi|"
    r"tam|tel|mal|kan|por|pt|ger|deu|de|ita|rus|jpn|kor|chi|zho|ara|dut|nld|pol|tur|ind|"
    r"sdh|forced|cc|sub|subtitle|srt|vtt|ass|ssa))+$",
    re.IGNORECASE,
)


def matches_subtitle(video_filename: str, sub_filename: str) -> bool:
    if not video_filename or not sub_filename:
        return False

    v_raw = re.sub(r"\.0\d{2,3}$", "", video_filename.strip().lower())
    v_base = _STRIP_EXT_RE.sub("", v_raw).strip(" ._-")
    s_raw = sub_filename.strip().lower()
    s_base = re.sub(r"\.(?:srt|vtt|ass|ssa|sub)$", "", s_raw, flags=re.IGNORECASE)
    s_base_clean = SUBTITLE_TAG_RE.sub("", s_base).strip(" ._-")
    if not s_base_clean or not v_base:
        return False
    if s_base_clean == v_base:
        return True

    v_se = parse_season_episode(v_base)
    s_se = parse_season_episode(s_base_clean)
    if v_se != (None, None) and s_se != (None, None) and v_se != s_se:
        return False

    if len(s_base_clean) < 3:
        return False

    v_norm = re.sub(r"[._\-]+", " ", v_base).strip()
    s_norm = re.sub(r"[._\-]+", " ", s_base_clean).strip()
    if len(s_norm) < 4 or len(v_norm) < 4:
        return False
    min_len = min(len(s_norm), len(v_norm))
    max_len = max(len(s_norm), len(v_norm))
    if max_len > 0 and (min_len / max_len) < 0.4:
        return False
    return (
        f" {s_norm} " in f" {v_norm} "
        or f" {v_norm} " in f" {s_norm} "
    )


def get_search_query_from_filename(filename: str) -> str:
    if not filename:
        return ""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    stripped = _STRIP_EXT_RE.sub("", base.strip().lower())
    name = re.sub(r"[._\-]", " ", stripped)
    terms = r"\b(2160p|1080p|720p|480p|360p|4k|8k|10bit|h264|x264|h265|x265|hevc|hdrip)\b"
    match = re.search(terms, name)
    if match:
        name = name[:match.start()]
    return re.sub(r"\s+", " ", name).strip()


# Matches ".mkv.001", ".mp4.0001", ".zip.001", etc. (zero-prefixed only, avoids years like ".2024")
_SPLIT_EXT_SUFFIX_RE = re.compile(
    r"(\.(?:mp4|mkv|avi|mov|wmv|flv|webm|ts|m2ts|m4v|zip|rar|7z|bin|tar))\.(0\d{2,3})$",
    re.IGNORECASE,
)
# Matches generic ".001" .. ".0999" at end of filename (safe against .1080 / .2024)
_SPLIT_ZERO_SUFFIX_RE = re.compile(r"\.(0\d{2,3})$")
# Matches ".001.mp4" / ".0001.mp4" style zero-padded index directly before extension
_SPLIT_PRE_EXT_ZERO_RE = re.compile(
    r"[._\- ](0\d{2,3})(\.(?:mp4|mkv|avi|mov|wmv|flv|webm|ts|m2ts|m4v|zip|rar))$",
    re.IGNORECASE,
)
# Matches Part / Pt / CD / Disc markers with strict trailing boundary so "Part.1080p" never matches
_SPLIT_MARKER_RE = re.compile(
    r"(?:[\(\[\s._\-]+)(part|pt|cd|dis[ck])[._\- ]*(\d{1,3})"
    r"(?:[._\- ]*(of|/)[._\- ]*\d{1,3})?[\)\]]*(?=$|[\s._\-\)\]])",
    re.IGNORECASE,
)
# Matches standalone "1of2", "1 of 2", "1_of_2" or bracketed "(1/2)" / "[1/2]"
_SPLIT_OF_RE = re.compile(
    r"(?:[\s._\-]+(\d{1,2})[._\- ]*of[._\- ]*(\d{1,2})|[\(\[]\s*(\d{1,2})\s*(?:of|/)\s*(\d{1,2})\s*[\)\]])"
    r"(?=$|[\s._\-\)\]])",
    re.IGNORECASE,
)
_EPISODE_AFTER_PART_RE = re.compile(
    r"^[.\-_ ]*(?:e|ep|episode)\s*\d{1,3}(?![a-z0-9])",
    re.IGNORECASE,
)


def _strip_match_into_base(clean: str, m) -> str:
    before = clean[:m.start()].rstrip(" ._-([")
    after = clean[m.end():].lstrip(" _-)]")

    if after:
        if after.startswith("."):
            base = before + after
        else:
            sep = "." if "." in before and " " not in before else " "
            base = f"{before}{sep}{after}" if before else after
    else:
        base = before

    base = re.sub(r"\.{2,}", ".", base)
    base = re.sub(r"\s+", " ", base).strip(" ._-")
    # Reject empty or extension-only bases like ".mkv"
    if not base or base.startswith("."):
        return ""
    stem = base.rsplit(".", 1)[0].strip() if "." in base else base
    if not stem:
        return ""
    return base


def parse_split_info(filename: str) -> tuple:
    """
    Detect split/multi-part filenames and return (base_name, part_number),
    or (None, None) for regular single files and standalone sequels.
    """
    if not filename:
        return None, None

    # Use only the first line if a multi-line caption was passed
    clean = filename.splitlines()[0].strip()
    if not clean:
        return None, None

    m1 = _SPLIT_EXT_SUFFIX_RE.search(clean)
    if m1:
        part = int(m1.group(2))
        if part > 0:
            base = clean[:m1.start(2) - 1].strip()
            return (base, part) if base else (None, None)

    m_zero = _SPLIT_ZERO_SUFFIX_RE.search(clean)
    if m_zero:
        part = int(m_zero.group(1))
        if part > 0:
            base = clean[:m_zero.start()].strip()
            return (base, part) if base else (None, None)

    m_pre = _SPLIT_PRE_EXT_ZERO_RE.search(clean)
    if m_pre:
        part = int(m_pre.group(1))
        if part > 0:
            base = (clean[:m_pre.start()] + m_pre.group(2)).strip()
            if base and not base.startswith("."):
                return base, part

    # Check part/pt/cd/disc markers (take the last valid match)
    matches = list(_SPLIT_MARKER_RE.finditer(clean))
    for m in reversed(matches):
        marker_word = m.group(1).lower()
        part = int(m.group(2))
        has_total = bool(m.group(3))
        if part <= 0:
            continue
        if marker_word in ("part", "pt") and not has_total:
            before = clean[:m.start()]
            after = clean[m.end():]
            # Reject season split-part markers like "Show.S04.Part.1.E01.mkv"
            if _EPISODE_AFTER_PART_RE.search(after):
                continue
            # Reject standalone sequel titles like "Demo.Part.2.2024.1080p.mkv"
            if _YEAR_RE.search(after) and not _YEAR_RE.search(before):
                continue
        base = _strip_match_into_base(clean, m)
        if base:
            return base, part

    # Check standalone "1of2" / "1 of 2" / "(1/2)" / "[1/2]"
    of_matches = list(_SPLIT_OF_RE.finditer(clean))
    for m in reversed(of_matches):
        p_str = m.group(1) or m.group(3)
        t_str = m.group(2) or m.group(4)
        part, total = int(p_str), int(t_str)
        if 1 <= part <= total <= 99 and total >= 2:
            base = _strip_match_into_base(clean, m)
            if base:
                return base, part

    return None, None


async def get_metadata_from_cinemeta(meta_type: str, imdb_id: str) -> dict:
    """Fetch Cinemeta metadata using the shared, rate-limited, cached HTTP helper."""
    import metadata as meta_enricher

    return await meta_enricher.get_cinemeta_meta(meta_type, imdb_id)


_ROMAN_NUMS = [
    (r"\bx\b", "10"), (r"\bix\b", "9"), (r"\bviii\b", "8"), (r"\bvii\b", "7"),
    (r"\bvi\b", "6"), (r"\bv\b", "5"), (r"\biv\b", "4"), (r"\biii\b", "3"), (r"\bii\b", "2"),
]


def normalize_title(title: str) -> str:
    if not title:
        return ""
    t = "".join(c for c in unicodedata.normalize("NFD", title) if unicodedata.category(c) != "Mn").lower()
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    for pat, rep in _ROMAN_NUMS:
        t = re.sub(pat, rep, t)
    return re.sub(r"\s+", " ", t).strip()


_PREFIX_YEAR_RE = re.compile(r"(?<![A-Za-z0-9])(19\d{2}|20[0-3]\d)(?![A-Za-z0-9])")


def clean_title_prefix(filename: str) -> str:
    if not filename:
        return ""
    fn_lower = filename.lower()
    first_match_idx = len(filename)
    has_year = bool(_PREFIX_YEAR_RE.search(filename))

    for pat in _SEASON_EPISODE_PATTERNS + _EPISODE_SEASON_PATTERNS:
        m = pat.search(fn_lower)
        if m and m.start() > 0 and not _is_false_x_pair(pat, m, fn_lower):
            first_match_idx = min(first_match_idx, m.start())

    if not has_year:
        for pat in _STANDALONE_EPISODE_PATTERNS:
            m = pat.search(fn_lower)
            if m and m.start() > 0:
                first_match_idx = min(first_match_idx, m.start())

    # Skip a leading year token (e.g. "2025 Demo (2026).mkv")
    for ym in _PREFIX_YEAR_RE.finditer(filename):
        if ym.start() > 0:
            first_match_idx = min(first_match_idx, ym.start())
            break

    return filename[:first_match_idx].strip()


def matches_title(filename: str, title: str) -> bool:
    if not title:
        return True

    norm_title = normalize_title(title)
    if not norm_title:
        return True
    prefix = clean_title_prefix(filename)
    norm_prefix = normalize_title(prefix) or normalize_title(filename)

    if f" {norm_title} " in f" {norm_prefix} ":
        return True

    words = [w for w in norm_title.split() if w not in ("a", "an", "the", "and", "or", "of", "in", "to", "for", "with")]
    if not words:
        words = norm_title.split()

    prefix_words = set(norm_prefix.split())
    return all(word in prefix_words for word in words)


_LEADING_FANSUB_RE = re.compile(r"^\[([^\[\]]+)\][\s._\-]*")
_KEEP_LEADING_BRACKET_RE = re.compile(
    r"^(?:"
    r"\d{1,4}(?:v\d{1,2})?"
    r"|\d{1,2}\s*(?:of|/)\s*\d{1,2}"
    r"|s\s*\d{1,2}\s*[.\-_ ]?\s*e\s*\d{1,3}"
    r"|\d{1,2}x\d{1,3}"
    r"|(?:ep|episode|cap|capitulo|capítulo)\s*[.\-_ ]?\s*\d{1,3}(?:v\d{1,2})?"
    r")$",
    re.IGNORECASE,
)
_TRAILING_CRC32_RE = re.compile(r"[\s._\-]*[\[\(][0-9A-Fa-f]{8}[\]\)]$")


def strip_anime_noise(text: str) -> str:
    """
    Strip leading fansub/group brackets and trailing 8-hex CRC32 tags while
    preserving episode brackets (e.g. [01]), split markers ((1/2)/[1/2]), and SxxExx tokens.
    """
    if not text:
        return ""
    raw = text.strip()
    if not raw:
        return ""

    ext_m = _STRIP_EXT_RE.search(raw)
    ext = ext_m.group(0) if ext_m else ""
    stem = (raw[:ext_m.start()] if ext_m else raw).rstrip()

    while True:
        m = _LEADING_FANSUB_RE.match(stem)
        if not m:
            break
        inner = m.group(1).strip()
        if _KEEP_LEADING_BRACKET_RE.match(inner):
            break
        candidate = stem[m.end():].lstrip()
        if not candidate:
            break
        stem = candidate

    while True:
        m = _TRAILING_CRC32_RE.search(stem)
        if not m:
            break
        candidate = stem[:m.start()].rstrip()
        if not candidate:
            break
        stem = candidate

    return f"{stem}{ext}"


_ABS_EXCLUDED_NUMS = frozenset({360, 480, 720, 1080, 2160})
_ABS_SPLIT_MASK_RE = re.compile(
    r"(?:^|[\(\[\s._\-]+)(?:part|pt|cd|dis[ck])[._\- ]*\d{1,3}"
    r"(?:[._\- ]*(?:of|/)[._\- ]*\d{1,3})?(?=$|[\s._\-\)\]])"
    r"|[\(\[]\s*\d{1,2}\s*(?:of|/)\s*\d{1,2}\s*[\)\]]"
    r"|(?<![a-z0-9])\d{1,2}[._\- ]*of[._\- ]*\d{1,2}(?![a-z0-9])",
    re.IGNORECASE,
)
_ABS_SE_MASK_RE = re.compile(
    r"(?<![a-z0-9])s\s*\d{1,2}\s*[.\-_ ]?\s*e\s*\d{1,3}(?![a-z0-9])"
    r"|(?<![a-z0-9])season\s*\d{1,2}(?![a-z0-9])"
    r"|(?<![a-z0-9])\d{1,4}\s*[xX]\s*\d{1,4}(?![a-z0-9])",
    re.IGNORECASE,
)
_ABS_TECH_MASK_RE = re.compile(
    r"(?<![a-z0-9])(?:(?:2160|1080|720|480|360)[pi]|4k|8k|uhd|fhd|hd|sd)(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:[hx]\.?26[45]|hevc|av1|av01|vp9|vp09|xvid|divx)(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:8|10|12)\s*[- ]?\s*bit(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:aac|e\-ac\-3|eac3|ac3|ddp?|flac|mp3|mp4|mkv|avi|opus|dts)\s*\d?(?:\.\d)?(?![a-z0-9])"
    r"|(?<![a-z0-9])\d+\.\d+(?![a-z0-9])"
    r"|(?<![a-z0-9])\d{1,3}fps(?![a-z0-9])"
    r"|(?<![a-z0-9])hdr10\+?(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:19\d{2}|20\d{2})(?![a-z0-9])",
    re.IGNORECASE,
)
_ABS_EP_PATTERNS = (
    re.compile(
        r"(?<![a-z0-9])(?:ep(?:isode)?|cap(?:itulo|ítulo)?)\s*[.\-_# ]?\s*(\d{1,4})(?:v\d{1,2})?(?![a-z0-9])",
        re.IGNORECASE,
    ),
    re.compile(r"(?<![a-z0-9])#(\d{1,4})(?:v\d{1,2})?(?![a-z0-9])"),
    re.compile(r"(?:^|\s)[-–—]\s*\[?(\d{1,4})(?:v\d{1,2})?\]?(?=$|[\s\[\(\-–—])", re.IGNORECASE),
    re.compile(r"\[(\d{1,4})(?:v\d{1,2})?\]", re.IGNORECASE),
)
_ABS_BARE_EP_RE = re.compile(
    r"(?<![a-z0-9\(])(\d{2,4})(?:v\d{1,2})?(?=$|[\s\[\(\-–—])",
    re.IGNORECASE,
)


def _valid_abs_ep(raw_num: str) -> Optional[int]:
    try:
        val = int(raw_num)
    except (TypeError, ValueError):
        return None
    if val <= 0 or val > 9999:
        return None
    if 1900 <= val <= 2099:
        return None
    if val in _ABS_EXCLUDED_NUMS:
        return None
    return val


def parse_absolute_episode(filename: str) -> Optional[int]:
    """
    Extract an absolute episode number from anime-style filenames while rejecting
    years (1900..2099), resolutions (360/480/720/1080/2160), codecs, and split parts.
    """
    if not filename:
        return None
    raw = filename.splitlines()[0].strip()
    if not raw or _SPLIT_ZERO_SUFFIX_RE.search(raw):
        return None

    cleaned = strip_anime_noise(raw)
    cleaned = _STRIP_EXT_RE.sub("", cleaned)
    cleaned = _ABS_SPLIT_MASK_RE.sub(" ", cleaned)
    cleaned = _ABS_SE_MASK_RE.sub(" ", cleaned)
    cleaned = _ABS_TECH_MASK_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[._]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None

    for pat in _ABS_EP_PATTERNS:
        for m in pat.finditer(cleaned):
            val = _valid_abs_ep(m.group(1))
            if val is not None:
                return val

    bare_matches = list(_ABS_BARE_EP_RE.finditer(cleaned))
    for m in reversed(bare_matches):
        val = _valid_abs_ep(m.group(1))
        if val is not None:
            return val

    return None


_SUB_LANG_MAP = {
    "en": "eng", "eng": "eng", "english": "eng",
    "hi": "hin", "hin": "hin", "hindi": "hin",
    "ja": "jpn", "jpn": "jpn", "japanese": "jpn", "jap": "jpn",
    "es": "spa", "spa": "spa", "spanish": "spa", "esp": "spa", "espanol": "spa",
    "fr": "fre", "fre": "fre", "fra": "fre", "french": "fre",
    "de": "ger", "ger": "ger", "deu": "ger", "german": "ger",
    "pt": "por", "por": "por", "portuguese": "por",
    "it": "ita", "ita": "ita", "italian": "ita",
    "ru": "rus", "rus": "rus", "russian": "rus",
    "ko": "kor", "kor": "kor", "korean": "kor",
    "zh": "chi", "chi": "chi", "zho": "chi", "chinese": "chi",
    "ar": "ara", "ara": "ara", "arabic": "ara",
    "nl": "dut", "dut": "dut", "nld": "dut", "dutch": "dut",
    "pl": "pol", "pol": "pol", "polish": "pol",
    "tr": "tur", "tur": "tur", "turkish": "tur",
    "id": "ind", "ind": "ind", "indonesian": "ind",
    "ta": "tam", "tam": "tam", "tamil": "tam",
    "te": "tel", "tel": "tel", "telugu": "tel",
    "ml": "mal", "mal": "mal", "malayalam": "mal",
    "kn": "kan", "kan": "kan", "kannada": "kan",
    "bn": "ben", "ben": "ben", "bengali": "ben",
    "ur": "urd", "urd": "urd", "urdu": "urd",
    "th": "tha", "tha": "tha", "thai": "tha",
    "vi": "vie", "vie": "vie", "vietnamese": "vie",
    "fa": "per", "per": "per", "fas": "per", "persian": "per",
    "uk": "ukr", "ukr": "ukr", "ukrainian": "ukr",
    "sv": "swe", "swe": "swe", "swedish": "swe",
    "no": "nor", "nor": "nor", "norwegian": "nor",
    "da": "dan", "dan": "dan", "danish": "dan",
    "fi": "fin", "fin": "fin", "finnish": "fin",
    "el": "gre", "gre": "gre", "ell": "gre", "greek": "gre",
    "he": "heb", "heb": "heb", "hebrew": "heb",
    "cs": "cze", "cze": "cze", "ces": "cze", "czech": "cze",
    "ro": "rum", "rum": "rum", "ron": "rum", "romanian": "rum",
    "hu": "hun", "hun": "hun", "hungarian": "hun",
    "ms": "may", "may": "may", "msa": "may", "malay": "may",
    "tl": "tgl", "tgl": "tgl", "fil": "fil", "tagalog": "tgl", "filipino": "fil",
    "und": "und", "unknown": "und",
}


def normalize_subtitle_lang(tag: str) -> str:
    """Normalize a subtitle language tag or name to a lowercase code of at most 3 chars."""
    if not tag:
        return ""
    raw = str(tag).strip().lower()
    if not raw:
        return ""
    token = re.split(r"[\s_\-./()\[\]]+", raw, maxsplit=1)[0]
    token = re.sub(r"[^a-z]", "", token)
    if not token:
        return ""
    mapped = _SUB_LANG_MAP.get(token)
    if mapped:
        return mapped
    return token[:3]


_MODERN_VCODEC_RE = re.compile(
    r"(?:hevc|h\.?265|x265|av0?1|vp0?9|dovi|dolby\s*vision|hdr10\+?|(?<![a-z0-9])hdr(?![a-z0-9]))",
    re.IGNORECASE,
)
_DIRECT_VCODEC_RE = re.compile(r"(?:h\.?264|x264|avc1?)", re.IGNORECASE)
_MODERN_ACODEC_RE = re.compile(
    r"(?:truehd|(?<![a-z0-9])dts(?:[\-_ :]?(?:hd|x))?(?![a-z0-9])|(?<![a-z0-9])(?:dca|mlp)(?![a-z0-9]))",
    re.IGNORECASE,
)
_DIRECT_ACODEC_RE = re.compile(
    r"(?<![a-z0-9])(?:aac|mp3|mp4a|libmp3lame)(?![a-z0-9])|(?<![a-z0-9e_\-])ac[\-_ ]?3(?![a-z0-9])",
    re.IGNORECASE,
)


def is_direct_play_friendly(vcodec: str = "", acodec: str = "", hdr: bool = False) -> tuple[bool, str]:
    """
    Classify stream compatibility from probed codecs and HDR state.
    Returns (True, "Direct-Play") for SDR H.264/AVC + AAC/MP3/AC3,
    (False, "Modern Player") for HEVC/HDR/AV1/VP9/TrueHD/DTS, or (True, "") when unknown.
    """
    if hdr:
        return False, "Modern Player"
    v = (vcodec or "").strip().lower()
    a = (acodec or "").strip().lower()
    if (v and _MODERN_VCODEC_RE.search(v)) or (a and _MODERN_ACODEC_RE.search(a)):
        return False, "Modern Player"
    if v and a and _DIRECT_VCODEC_RE.search(v) and _DIRECT_ACODEC_RE.search(a):
        return True, "Direct-Play"
    return True, ""


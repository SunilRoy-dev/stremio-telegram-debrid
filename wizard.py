"""
Web configuration wizard (/configure) for setting up credentials and options
from a browser without editing environment variables.
"""

import asyncio
import hashlib
import logging
import os
import re
import secrets
import time
from typing import Callable, Optional
from urllib.parse import urlparse

import markupsafe
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

import cache
import config_store
from config import Config

logger = logging.getLogger("wizard")

router = APIRouter()

WIZARD_COOKIE = "tg_wizard_session"
SESSION_TTL = 12 * 3600
MAX_SESSIONS = 50
LOGIN_WINDOW_SEC = 300
LOGIN_MAX_PER_IP = 5
LOGIN_MAX_GLOBAL = 25
MAX_FAILED_IPS = 1024
TEST_COOLDOWN_SEC = 5.0
_FORM_CONTENT_TYPES = (
    "application/x-www-form-urlencoded",
    "multipart/form-data",
    "text/plain",
)

# Maps sha256(token) -> expiry epoch seconds (never stores raw session tokens).
_sessions: dict[str, float] = {}
_failed_logins: dict[str, list[float]] = {}
_global_failed_logins: list[float] = []
_on_reconfigure: Optional[Callable] = None
_save_lock = asyncio.Lock()
_test_lock = asyncio.Lock()
_last_test_at = 0.0

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def set_on_reconfigure(cb: Callable):
    global _on_reconfigure
    _on_reconfigure = cb


def _apply_security_headers(resp):
    """Apply safe headers for /configure without blocking HF Spaces iframes."""
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Cache-Control", "no-store")
    return resp


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    if getattr(Config, "TRUST_PROXY_HEADERS", False):
        proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        return proto == "https"
    return False


def _set_wizard_cookie(resp: JSONResponse, request: Request, token: str):
    https = _is_https(request)
    resp.set_cookie(
        WIZARD_COOKIE,
        token,
        httponly=True,
        samesite="none" if https else "lax",
        secure=https,
        max_age=SESSION_TTL,
        path="/configure",
    )


def _client_ip(request: Request) -> str:
    if getattr(Config, "TRUST_PROXY_HEADERS", False):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                try:
                    hops = max(1, int(getattr(Config, "TRUST_PROXY_HOPS", 1)))
                except (TypeError, ValueError):
                    hops = 1
                idx = max(0, len(parts) - hops)
                ip = _CTRL_RE.sub("", parts[idx])[:64]
                if ip:
                    return ip
    if request.client and request.client.host:
        return _CTRL_RE.sub("", request.client.host)[:64]
    return "?"


def _prune_failed_logins(now: float):
    global _global_failed_logins
    cutoff = now - LOGIN_WINDOW_SEC
    _global_failed_logins = [t for t in _global_failed_logins if t > cutoff]
    stale = []
    for ip, attempts in _failed_logins.items():
        kept = [t for t in attempts if t > cutoff]
        if kept:
            _failed_logins[ip] = kept
        else:
            stale.append(ip)
    for ip in stale:
        _failed_logins.pop(ip, None)
    if len(_failed_logins) > MAX_FAILED_IPS:
        overflow = len(_failed_logins) - MAX_FAILED_IPS
        oldest = sorted(_failed_logins.items(), key=lambda kv: kv[1][-1])[:overflow]
        for ip, _ in oldest:
            _failed_logins.pop(ip, None)


def _login_retry_after(ip: str) -> int:
    now = time.time()
    _prune_failed_logins(now)
    ip_attempts = _failed_logins.get(ip, [])
    if len(ip_attempts) >= LOGIN_MAX_PER_IP:
        return max(1, int(ip_attempts[0] + LOGIN_WINDOW_SEC - now) + 1)
    if len(_global_failed_logins) >= LOGIN_MAX_GLOBAL:
        return max(1, int(_global_failed_logins[0] + LOGIN_WINDOW_SEC - now) + 1)
    return 0


def _is_login_throttled(ip: str) -> bool:
    return _login_retry_after(ip) > 0


def _record_failed_login(ip: str):
    now = time.time()
    _prune_failed_logins(now)
    _failed_logins.setdefault(ip, []).append(now)
    _global_failed_logins.append(now)


def _clear_failed_logins(ip: str):
    _failed_logins.pop(ip, None)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _prune_sessions(now: float):
    expired = [h for h, exp in _sessions.items() if exp <= now]
    for h in expired:
        _sessions.pop(h, None)
    if len(_sessions) > MAX_SESSIONS:
        overflow = len(_sessions) - MAX_SESSIONS
        oldest = sorted(_sessions.items(), key=lambda kv: kv[1])[:overflow]
        for h, _ in oldest:
            _sessions.pop(h, None)


def _issue_session() -> str:
    now = time.time()
    _prune_sessions(now)
    token = secrets.token_urlsafe(32)
    tok_hash = _hash_token(token)
    _sessions[tok_hash] = now + SESSION_TTL
    _prune_sessions(now)
    try:
        cache.cache_set("wizard_session", tok_hash, True, ttl=SESSION_TTL)
    except Exception:
        pass
    return token


def _is_valid_token(token: str) -> bool:
    if not token or not isinstance(token, str):
        return False
    tok = token.strip()
    if not tok or len(tok) > 256:
        return False
    now = time.time()
    tok_hash = _hash_token(tok)
    exp = _sessions.get(tok_hash)
    if exp is not None:
        if exp > now:
            return True
        _sessions.pop(tok_hash, None)
        return False
    try:
        if cache.cache_get("wizard_session", tok_hash):
            _prune_sessions(now)
            _sessions[tok_hash] = now + SESSION_TTL
            return True
    except Exception:
        pass
    return False


def _revoke_token(token: str):
    if not token or not isinstance(token, str):
        return
    tok = token.strip()
    if not tok:
        return
    tok_hash = _hash_token(tok)
    _sessions.pop(tok_hash, None)
    try:
        del_fn = getattr(cache, "cache_delete", None)
        if callable(del_fn):
            del_fn("wizard_session", tok_hash)
            del_fn("wizard_session", tok)
        elif getattr(cache, "conn", None) is not None:
            with cache._db_lock:
                cache.conn.execute(
                    "DELETE FROM kv_cache WHERE ns='wizard_session' AND key IN (?, ?)",
                    (tok_hash, tok),
                )
                cache.conn.commit()
    except Exception:
        pass


def _clear_all_sessions():
    _sessions.clear()
    try:
        if getattr(cache, "conn", None) is not None:
            with cache._db_lock:
                cache.conn.execute("DELETE FROM kv_cache WHERE ns='wizard_session'")
                cache.conn.commit()
    except Exception:
        pass


def _extract_header_token(request: Request) -> str:
    header_token = request.headers.get("x-wizard-token", "").strip()
    if header_token:
        return header_token
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _authorized(request: Request) -> bool:
    if _is_valid_token(request.cookies.get(WIZARD_COOKIE, "")):
        return True
    if _is_valid_token(_extract_header_token(request)):
        return True
    return False


def _check_csrf(request: Request) -> Optional[JSONResponse]:
    """Block cross-site cookie-only POSTs (e.g. SameSite=None form submissions)."""
    header_tok = _extract_header_token(request)
    if header_tok and _is_valid_token(header_tok):
        return None
    sec_fetch = request.headers.get("sec-fetch-site", "").strip().lower()
    if sec_fetch == "cross-site":
        return _apply_security_headers(
            JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
        )
    host = request.headers.get("host", "").strip().lower()
    origin = request.headers.get("origin", "").strip()
    if origin:
        if origin.lower() == "null":
            return _apply_security_headers(
                JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
            )
        origin_host = urlparse(origin).netloc.lower()
        if host and origin_host and origin_host != host:
            return _apply_security_headers(
                JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
            )
    else:
        referer = request.headers.get("referer", "").strip()
        if referer:
            ref_host = urlparse(referer).netloc.lower()
            if host and ref_host and ref_host != host:
                return _apply_security_headers(
                    JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
                )
    return None


def _is_form_content_type(request: Request) -> bool:
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    return ctype in _FORM_CONTENT_TYPES


def _sanitize_error(err: Exception, secrets_list: list[str] = ()) -> str:
    msg = str(err) or type(err).__name__
    for s in secrets_list:
        if s and len(s) >= 4:
            msg = msg.replace(s, "[redacted]")
    msg = _CTRL_RE.sub(" ", msg).strip()
    if len(msg) > 220:
        msg = msg[:217] + "..."
    return msg


def _safe_stats() -> dict:
    try:
        stats = cache.get_stats()
        return stats if isinstance(stats, dict) else {}
    except Exception:
        return {}


LANGUAGES = [
    ("en-US", "English (US)"), ("en-GB", "English (UK)"), ("hi-IN", "Hindi"), ("es-ES", "Spanish"),
    ("fr-FR", "French"), ("de-DE", "German"), ("it-IT", "Italian"), ("pt-BR", "Portuguese (Brazil)"),
    ("ru-RU", "Russian"), ("ar-SA", "Arabic"), ("tr-TR", "Turkish"), ("id-ID", "Indonesian"),
    ("ja-JP", "Japanese"), ("ko-KR", "Korean"), ("zh-CN", "Chinese (Simplified)"),
    ("ta-IN", "Tamil"), ("te-IN", "Telugu"), ("ml-IN", "Malayalam"), ("kn-IN", "Kannada"),
    ("bn-IN", "Bengali"), ("mr-IN", "Marathi"), ("pa-IN", "Punjabi"), ("gu-IN", "Gujarati"),
]


async def _current_values() -> dict:
    saved = config_store.load_file_config()
    values = {}
    for key in config_store.WIZARD_KEYS:
        if key == "CONFIG_PASSWORD":
            values[key] = ""
            continue
        if key in saved and saved[key] is not None:
            val = saved[key]
        else:
            env_val = getattr(Config, key, None) if hasattr(Config, key) else os.getenv(key, "")
            val = "" if env_val is None else env_val
        if isinstance(val, bool):
            val = "true" if val else "false"
        values[key] = "" if val is None else str(val)
    return values


def _field(
    key: str,
    label: str,
    values: dict,
    placeholder: str = "",
    secret: bool = False,
    hint: str = "",
    input_id: str = None,
    input_type: str = "text",
    min_val: str = None,
    max_val: str = None,
    step: str = None,
) -> str:
    v = values.get(key, "")
    shown = markupsafe.escape(config_store.mask_value(key, v) if secret else v)
    had_value = "1" if v else "0"
    hint_html = f'<div class="hint">{hint}</div>' if hint else ""
    fid = markupsafe.escape(input_id or key)
    esc_key = markupsafe.escape(key)
    esc_label = markupsafe.escape(label)
    esc_type = markupsafe.escape(input_type)
    extra_attrs = ""
    if min_val is not None:
        extra_attrs += f' min="{markupsafe.escape(min_val)}"'
    if max_val is not None:
        extra_attrs += f' max="{markupsafe.escape(max_val)}"'
    if step is not None:
        extra_attrs += f' step="{markupsafe.escape(step)}"'
    return f"""
    <div class="field" data-key="{esc_key}">
        <label for="f_{fid}">{esc_label}</label>
        <input id="f_{fid}" data-key="{esc_key}" data-had-value="{had_value}" type="{esc_type}" value="{shown}" placeholder="{markupsafe.escape(placeholder)}" autocomplete="off" spellcheck="false"{extra_attrs}>
        {hint_html}
    </div>"""


def _render_password_page(error: str = "", first_run: bool = False) -> str:
    err = f'<div class="alert error">{markupsafe.escape(error)}</div>' if error else ""
    if first_run:
        notice = """
        <div class="alert info">
            <strong>First-run setup:</strong> no owner password is configured yet.
            You can claim this wizard now by setting an owner password below &mdash;
            after that, only the password will unlock this page.
        </div>
        <form id="claimForm" class="login-box">
            <h2>Claim this addon</h2>
            <div class="field"><label for="newPass">Set owner password</label>
            <input id="newPass" type="password" placeholder="Choose a strong password (min 6 chars)" autocomplete="new-password"></div>
            <div class="field"><label for="newPass2">Repeat password</label>
            <input id="newPass2" type="password" placeholder="Repeat the password" autocomplete="new-password"></div>
            <button type="submit" class="btn primary">Claim &amp; open wizard</button>
        </form>"""
        return _wrap_page("Setup", notice, page_mode="claim")

    if not config_store.can_unlock_wizard():
        locked_msg = """
        <div class="login-box">
            <h2>Wizard Locked</h2>
            <div class="alert info" style="margin-top: 14px; text-align: left;">
                This instance has credentials or a config file already present. To access the web wizard,
                please add <code>CONFIG_PASSWORD</code> or <code>API_KEY</code> to your environment variables / secrets
                (or repair a corrupted <code>data/config.json</code>).
            </div>
        </div>"""
        return _wrap_page("Locked", locked_msg, page_mode="locked")

    has_api_key = bool(os.getenv("API_KEY", "").strip()) and config_store._config_file_state() != "error"
    sub_text = (
        "This configuration wizard is protected. Enter your owner password or API key to unlock it."
        if has_api_key
        else "This configuration wizard is protected. Only the owner who deployed this addon can unlock it."
    )
    placeholder = "Enter owner password or API key" if has_api_key else "Enter the owner password"

    return _wrap_page(
        "Locked",
        f"""
    <form id="loginForm" class="login-box">
        <h2>Owner access</h2>
        <p class="sub">{sub_text}</p>
        {err}
        <div class="field"><label for="pass">Password</label>
        <input id="pass" type="password" placeholder="{placeholder}" autocomplete="current-password"></div>
        <button type="submit" class="btn primary">Unlock</button>
    </form>""",
        page_mode="login",
    )


def _render_wizard(
    values: dict,
    stats: dict,
    rate_enabled: bool,
    watch_logs: bool,
    trust_proxy: bool,
) -> str:
    lang_options = "".join(
        f'<option value="{markupsafe.escape(code)}" {"selected" if values.get("TMDB_LANGUAGE", "en-US") == code else ""}>{markupsafe.escape(name)}</option>'
        for code, name in LANGUAGES
    )
    cached_entries = int(stats.get("cached_entries", 0) or 0)
    watch_sessions = int(stats.get("watch_sessions", 0) or 0)
    tracked_shows = int(stats.get("tracked_shows", 0) or 0)

    html = f"""
    <div class="wizard-header">
        <h1>Configuration Wizard</h1>
        <p>Set up your Telegram Stremio addon without touching env files. Changes are validated and applied instantly.</p>
        <div class="stats-row">
            <div class="stat"><span class="stat-num" id="statCache">{cached_entries}</span><span class="stat-label">cached entries</span></div>
            <div class="stat"><span class="stat-num" id="statSessions">{watch_sessions}</span><span class="stat-label">watch sessions</span></div>
            <div class="stat"><span class="stat-num" id="statShows">{tracked_shows}</span><span class="stat-label">tracked shows</span></div>
        </div>
    </div>

    <div id="alerts"></div>

    <details class="sec" open>
        <summary>1. Telegram credentials <span class="tag">required</span></summary>
        <div class="grid">
            {_field("API_ID", "API ID", values, "1234567", input_type="number", min_val="1")}
            {_field("API_HASH", "API Hash", values, "0123456789abcdef0123456789abcdef", secret=True,
                    hint="From my.telegram.org → API development tools")}
        </div>
        <div class="grid">
            {_field("USER_SESSION_STRING", "User Session String (recommended)", values, "", secret=True,
                    hint="Needed for files > 2 GB and public channels. Generate with the session notebook in /deployment/colab")}
            {_field("BOT_TOKEN", "Bot Token (fallback)", values, "123456:ABC-DEF...", secret=True,
                    hint="Bot must be admin in the target channels")}
        </div>
        <div class="grid">
            {_field("TELEGRAM_CHANNEL_ID", "Media Channel IDs", values, "-1001234567890, -1009876543210",
                    hint="Comma-separated. Right-click a channel in Telegram Desktop → Copy ID (needs developer mode)")}
            {_field("LOG_CHANNEL_ID", "Log Channel ID (optional)", values, "-1001122334455",
                    hint="Play/seek/stop logs with your region time, date, year and play counts are posted here")}
        </div>
        <button type="button" class="btn secondary" id="btnTest">Test Telegram connection</button>
        <span id="testResult" class="test-result"></span>
    </details>

    <details class="sec">
        <summary>2. Addon URL &amp; access</summary>
        <div class="grid">
            {_field("ADDON_URL", "Public Addon URL", values, "https://your-app.onrender.com",
                    hint="Where this addon is reachable (used to build stream URLs)")}
            {_field("API_KEY", "Manifest API Key (optional)", values, "", secret=True,
                    hint="If set, the manifest is only served at /&lt;key&gt;/manifest.json")}
        </div>
        <div class="grid">
            {_field("TIMEZONE", "Timezone for logs", values, "Asia/Kolkata",
                    hint="IANA name or UTC+05:30 offset")}
            {_field("CONFIG_PASSWORD", "Wizard password", values, "", secret=True, input_type="password",
                    hint="Leave empty to keep the current password (changing logs out other sessions)")}
        </div>
    </details>

    <details class="sec">
        <summary>3. Posters, genres &amp; language (TMDB)</summary>
        <div class="grid">
            {_field("TMDB_API_KEY", "TMDB API Key (optional)", values, "", secret=True,
                    hint="Free key from themoviedb.org. Enables TMDB posters + localized titles. Without it, Cinemeta (English) is used")}
            <div class="field">
                <label for="f_TMDB_LANGUAGE">Poster / title language</label>
                <select id="f_TMDB_LANGUAGE" data-key="TMDB_LANGUAGE">{lang_options}</select>
                <div class="hint">Applied as the TMDB language= parameter</div>
            </div>
        </div>
    </details>

    <details class="sec">
        <summary>4. Cache &amp; protection</summary>
        <div class="grid">
            {_field("CACHE_TTL", "Search cache TTL (seconds)", values, "1800", input_type="number", min_val="60", max_val="604800",
                    hint="How long catalog/search results are reused before re-querying Telegram (60–604800)")}
            {_field("RATE_LIMIT_REQUESTS", "API requests / window / IP", values, "120", input_type="number", min_val="1")}
        </div>
        <div class="grid">
            {_field("RATE_LIMIT_WINDOW", "Rate limit window (seconds)", values, "60", input_type="number", min_val="1")}
            {_field("RATE_LIMIT_STREAM_REQUESTS", "Stream range requests / window / IP", values, "600", input_type="number", min_val="1",
                    hint="Keep this high - players fire many small range and HLS segment requests")}
        </div>
        <label class="toggle">
            <input type="checkbox" id="f_RATE_LIMIT_ENABLED" data-key="RATE_LIMIT_ENABLED" {"checked" if rate_enabled else ""}>
            <span>Enable per-IP rate limiting (turn on when sharing publicly)</span>
        </label>
    </details>

    <details class="sec">
        <summary>5. Watch history &amp; logs</summary>
        <label class="toggle">
            <input type="checkbox" id="f_WATCH_LOG_EVENTS" data-key="WATCH_LOG_EVENTS" {"checked" if watch_logs else ""}>
            <span>Log start / seek / stop events (builds the Continue Watching feed and Telegram play logs)</span>
        </label>
    </details>

    <details class="sec">
        <summary>6. Advanced &amp; anti-ban safety</summary>
        <div class="grid">
            {_field("TG_MIN_RPC_GAP", "Min gap between Telegram RPCs (seconds)", values, "1.0", input_type="number", min_val="0.25", max_val="30", step="0.05",
                    hint="Minimum pacing delay between Telegram API requests (0.25–30.0)")}
            {_field("TG_MAX_CONCURRENT_MEDIA", "Max concurrent media streams", values, "2", input_type="number", min_val="1", max_val="4",
                    hint="Hard cap on simultaneous Telegram DC media downloads (1–4)")}
        </div>
        <div class="grid">
            {_field("TG_SYNC_COOLDOWN", "Channel sync cooldown (seconds)", values, "120", input_type="number", min_val="30", max_val="86400",
                    hint="Minimum interval between full channel sync scans (30–86400)")}
            {_field("NEGATIVE_CACHE_TTL", "Negative cache TTL (seconds)", values, "300", input_type="number", min_val="15", max_val="86400",
                    hint="How long missing/404 lookups stay cached before retrying (15–86400)")}
        </div>
        <label class="toggle">
            <input type="checkbox" id="f_TRUST_PROXY_HEADERS" data-key="TRUST_PROXY_HEADERS" {"checked" if trust_proxy else ""}>
            <span>Trust reverse-proxy headers (X-Forwarded-For / X-Forwarded-Proto) — enable only behind Traefik, Nginx, Render or Heroku</span>
        </label>
    </details>

    <div class="actions">
        <button type="button" class="btn primary" id="btnSave">Save &amp; apply</button>
        <button type="button" class="btn danger" id="btnClearCache">Clear persistent cache</button>
        <button type="button" class="btn secondary" id="btnLogout">Lock wizard</button>
    </div>
    <p class="foot-note">Saved config lives in <code>data/config.json</code> and survives restarts. Env vars still work as fallback for anything not set here.</p>
    """
    return _wrap_page("Wizard", html, page_mode="wizard")


def _wrap_page(inner_title: str, body: str, page_mode: str = "wizard") -> str:
    # Single static client script handles login/claim/wizard + iframe token auth
    # via sessionStorage + x-wizard-token header (never putting tokens in URLs).
    safe_mode = markupsafe.escape(page_mode)
    safe_title = markupsafe.escape(inner_title)
    script = r"""
    const TOKEN_KEY = 'tg_wizard_token';
    function getTok() {
        try { return sessionStorage.getItem(TOKEN_KEY) || ''; } catch (e) { return ''; }
    }
    function setTok(tok) {
        try {
            if (tok) sessionStorage.setItem(TOKEN_KEY, tok);
            else sessionStorage.removeItem(TOKEN_KEY);
        } catch (e) {}
    }
    function authHeaders() {
        const h = {'Content-Type': 'application/json'};
        const tok = getTok();
        if (tok) h['x-wizard-token'] = tok;
        return h;
    }
    function alertBox(msg, ok) {
        const box = document.getElementById('alerts');
        if (!box) { alert(msg); return; }
        box.innerHTML = '';
        const div = document.createElement('div');
        div.className = 'alert ' + (ok ? 'success' : 'error');
        div.textContent = msg;
        box.appendChild(div);
        setTimeout(() => { if (box.contains(div)) box.innerHTML = ''; }, 6000);
    }
    function collect() {
        const data = {};
        document.querySelectorAll('[data-key]').forEach(el => {
            const k = el.dataset.key;
            if (!k || !el.tagName || (el.tagName !== 'INPUT' && el.tagName !== 'SELECT')) return;
            if (el.type === 'checkbox') { data[k] = el.checked; return; }
            const v = el.value.trim();
            if (v.includes('••••')) return;
            if (v === '') {
                if (k !== 'CONFIG_PASSWORD' && el.dataset.hadValue === '1') {
                    data[k] = '';
                }
                return;
            }
            data[k] = v;
        });
        return data;
    }
    async function loadWizardWithToken(tok) {
        const headers = tok ? {'x-wizard-token': tok} : {};
        const res = await fetch('/configure', {headers, cache: 'no-store'});
        if (!res.ok) return false;
        const html = await res.text();
        const doc = new DOMParser().parseFromString(html, 'text/html');
        if (!doc.getElementById('btnSave')) return false;
        const newWrap = doc.querySelector('.wrap');
        const curWrap = document.querySelector('.wrap');
        if (!newWrap || !curWrap) return false;
        curWrap.innerHTML = newWrap.innerHTML;
        document.title = doc.title;
        bindWizardHandlers();
        return true;
    }
    function bindWizardHandlers() {
        document.getElementById('btnSave')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnSave');
            btn.disabled = true; btn.textContent = 'Validating & applying...';
            try {
                const res = await fetch('/configure/save', {method:'POST', headers: authHeaders(), body: JSON.stringify(collect())});
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    if (j.token) setTok(j.token);
                    alertBox('Saved & applied! ' + (j.note || ''), true);
                    setTimeout(async () => {
                        const ok = await loadWizardWithToken(getTok());
                        if (!ok) window.location.replace('/configure');
                    }, 1500);
                } else {
                    alertBox('Error: ' + (j.errors ? j.errors.join(' | ') : (j.detail || 'unknown')), false);
                }
            } catch (err) { alertBox('Request failed: ' + err, false); }
            if (btn) { btn.disabled = false; btn.textContent = 'Save & apply'; }
        });
        document.getElementById('btnTest')?.addEventListener('click', async () => {
            const el = document.getElementById('testResult');
            const btn = document.getElementById('btnTest');
            if (btn) btn.disabled = true;
            if (el) el.textContent = ' Testing... (may take ~15s)';
            try {
                const res = await fetch('/configure/test', {method:'POST', headers: authHeaders(), body: JSON.stringify(collect())});
                const j = await res.json().catch(() => ({}));
                if (el) el.textContent = j.ok ? ' ✓ Connected as ' + j.user : ' ✗ ' + (j.detail || 'Connection failed');
            } catch (err) { if (el) el.textContent = ' ✗ ' + err; }
            if (btn) btn.disabled = false;
        });
        document.getElementById('btnClearCache')?.addEventListener('click', async () => {
            if (!confirm('Delete all cached search results and watch history?')) return;
            const res = await fetch('/configure/clear-cache', {method:'POST', headers: authHeaders()});
            alertBox(res.ok ? 'Cache cleared.' : 'Failed to clear cache.', res.ok);
            if (res.ok) {
                setTimeout(async () => {
                    const ok = await loadWizardWithToken(getTok());
                    if (!ok) window.location.replace('/configure');
                }, 1000);
            }
        });
        document.getElementById('btnLogout')?.addEventListener('click', async () => {
            try {
                await fetch('/configure/logout', {method:'POST', headers: authHeaders()});
            } catch(e) {}
            setTok('');
            window.location.replace('/configure');
        });
    }
    function bindAuthHandlers() {
        document.getElementById('loginForm')?.addEventListener('submit', async (e) => {
            e.preventDefault();
            const btn = e.target.querySelector('button[type="submit"]');
            if (btn) { btn.disabled = true; btn.textContent = 'Unlocking...'; }
            try {
                const res = await fetch('/configure/login', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({password: document.getElementById('pass').value})
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.token) {
                    setTok(j.token);
                    const ok = await loadWizardWithToken(j.token);
                    if (!ok) window.location.replace('/configure');
                    return;
                }
                alert(j.detail || 'Wrong password');
            } catch (err) {
                alert('Connection error: ' + err);
            }
            if (btn) { btn.disabled = false; btn.textContent = 'Unlock'; }
        });
        document.getElementById('claimForm')?.addEventListener('submit', async (e) => {
            e.preventDefault();
            const p1 = document.getElementById('newPass').value;
            const p2 = document.getElementById('newPass2').value;
            if (!p1.trim() || p1.trim().length < 6 || p1 !== p2) {
                alert('Passwords must match and be at least 6 characters.');
                return;
            }
            const btn = e.target.querySelector('button[type="submit"]');
            if (btn) { btn.disabled = true; btn.textContent = 'Claiming...'; }
            try {
                const res = await fetch('/configure/claim', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({password: p1})
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.token) {
                    setTok(j.token);
                    const ok = await loadWizardWithToken(j.token);
                    if (!ok) window.location.replace('/configure');
                    return;
                }
                alert('Failed to claim: ' + (j.detail || 'Unknown error'));
            } catch (err) {
                alert('Connection error: ' + err);
            }
            if (btn) { btn.disabled = false; btn.textContent = 'Claim & open wizard'; }
        });
    }
    (async () => {
        const mode = document.body.dataset.mode;
        if (mode === 'wizard') {
            bindWizardHandlers();
        } else if (mode === 'login') {
            const saved = getTok();
            if (saved) {
                const ok = await loadWizardWithToken(saved).catch(() => false);
                if (ok) return;
                setTok('');
            }
            bindAuthHandlers();
        } else if (mode === 'claim') {
            bindAuthHandlers();
        }
    })();
    """
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{safe_title} · Telegram Stremio Addon</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@500;600;700;800&family=Inter:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root {{
  --bg:#09090b; --card:#18181b; --border:#27272a; --text:#f4f4f5; --text2:#a1a1aa;
  --primary:#2563eb; --primary-h:#1d4ed8; --accent:#60a5fa; --green:#22c55e; --red:#ef4444; --amber:#f59e0b;
}}
* {{ box-sizing:border-box; margin:0; padding:0; }}
body {{ font-family:'Inter',-apple-system,sans-serif; background:var(--bg); color:var(--text); min-height:100vh; display:flex; justify-content:center; padding:40px 16px; }}
.wrap {{ width:100%; max-width:860px; }}
h1 {{ font-family:'Plus Jakarta Sans',sans-serif; font-size:1.7rem; letter-spacing:-0.02em; }}
.login-box, .sec {{ background:var(--card); border:1px solid var(--border); border-radius:12px; }}
.login-box {{ padding:32px; max-width:460px; margin:10vh auto 0; }}
.login-box h2 {{ font-family:'Plus Jakarta Sans',sans-serif; margin-bottom:6px; }}
.login-box .sub {{ color:var(--text2); font-size:.86rem; line-height:1.5; margin-bottom:16px; }}
.wizard-header {{ margin-bottom:24px; }}
.wizard-header p {{ color:var(--text2); font-size:.92rem; margin-top:6px; }}
.stats-row {{ display:flex; gap:12px; margin-top:16px; flex-wrap:wrap; }}
.stat {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:10px 16px; display:flex; align-items:baseline; gap:8px; }}
.stat-num {{ font-family:'Plus Jakarta Sans',sans-serif; font-weight:700; font-size:1.15rem; color:var(--accent); }}
.stat-label {{ font-size:.76rem; color:var(--text2); }}
.sec {{ padding:20px 24px; margin-bottom:16px; }}
.sec summary {{ font-family:'Plus Jakarta Sans',sans-serif; font-weight:600; cursor:pointer; user-select:none; outline:none; }}
.sec summary .tag {{ font-size:.66rem; background:rgba(239,68,68,.15); color:var(--red); border:1px solid rgba(239,68,68,.4); padding:2px 8px; border-radius:99px; margin-left:8px; vertical-align:middle; }}
.grid {{ display:grid; grid-template-columns:1fr; gap:14px; margin:18px 0 6px; }}
@media(min-width:640px) {{ .grid {{ grid-template-columns:1fr 1fr; }} }}
.field label, .login-box label {{ display:block; font-size:.78rem; font-weight:600; color:var(--text2); margin-bottom:6px; text-transform:uppercase; letter-spacing:.04em; }}
.field input, .login-box input, .field select {{
  width:100%; background:#09090b; border:1px solid var(--border); color:var(--text);
  padding:11px 14px; border-radius:8px; font-size:.88rem; font-family:'Inter',sans-serif; outline:none; transition:border-color .2s;
}}
.field input:focus, .field select:focus, .login-box input:focus {{ border-color:var(--primary); }}
.hint {{ font-size:.72rem; color:var(--text2); margin-top:5px; line-height:1.45; }}
.toggle {{ display:flex; align-items:center; gap:10px; margin-top:14px; font-size:.86rem; color:var(--text); cursor:pointer; }}
.toggle input {{ width:16px; height:16px; accent-color:var(--primary); }}
.actions {{ display:flex; gap:10px; flex-wrap:wrap; margin:8px 0 18px; }}
.btn {{ padding:12px 22px; border-radius:8px; border:1px solid transparent; font-size:.9rem; font-weight:600; cursor:pointer; font-family:'Inter',sans-serif; transition:all .2s; }}
.btn.primary {{ background:var(--primary); color:#fff; }} .btn.primary:hover {{ background:var(--primary-h); }}
.btn.secondary {{ background:#27272a; color:var(--text); border-color:#3f3f46; }} .btn.secondary:hover {{ background:#3f3f46; }}
.btn.danger {{ background:transparent; color:var(--red); border-color:rgba(239,68,68,.5); }} .btn.danger:hover {{ background:rgba(239,68,68,.1); }}
.alert {{ padding:12px 16px; border-radius:8px; margin-bottom:14px; font-size:.86rem; line-height:1.5; }}
.alert.error {{ background:rgba(239,68,68,.12); border:1px solid rgba(239,68,68,.4); color:#fca5a5; }}
.alert.success {{ background:rgba(34,197,94,.12); border:1px solid rgba(34,197,94,.4); color:#86efac; }}
.alert.info {{ background:rgba(96,165,250,.1); border:1px solid rgba(96,165,250,.4); color:#93c5fd; }}
.test-result {{ font-size:.82rem; margin-left:10px; }}
.foot-note {{ color:var(--text2); font-size:.78rem; line-height:1.6; }}
.foot-note code {{ background:#27272a; padding:2px 6px; border-radius:4px; }}
.btn:disabled {{ opacity:.6; cursor:wait; }}
</style>
</head>
<body data-mode="{safe_mode}">
<div class="wrap">
{body}
</div>
<script>{script}</script>
</body>
</html>"""


def _check_wizard_enabled():
    if getattr(Config, "DISABLE_WIZARD", False):
        raise HTTPException(status_code=404, detail="Not Found")


@router.get("/configure", response_class=HTMLResponse)
async def configure_page(request: Request):
    _check_wizard_enabled()
    if config_store.is_first_run():
        if _authorized(request):
            values = await _current_values()
            return _apply_security_headers(
                HTMLResponse(
                    _render_wizard(
                        values,
                        _safe_stats(),
                        rate_enabled=bool(getattr(Config, "RATE_LIMIT_ENABLED", False)),
                        watch_logs=bool(getattr(Config, "WATCH_LOG_EVENTS", True)),
                        trust_proxy=bool(getattr(Config, "TRUST_PROXY_HEADERS", False)),
                    )
                )
            )
        return _apply_security_headers(HTMLResponse(_render_password_page(first_run=True)))
    if not _authorized(request):
        return _apply_security_headers(HTMLResponse(_render_password_page()))
    values = await _current_values()
    return _apply_security_headers(
        HTMLResponse(
            _render_wizard(
                values,
                _safe_stats(),
                rate_enabled=bool(getattr(Config, "RATE_LIMIT_ENABLED", False)),
                watch_logs=bool(getattr(Config, "WATCH_LOG_EVENTS", True)),
                trust_proxy=bool(getattr(Config, "TRUST_PROXY_HEADERS", False)),
            )
        )
    )


@router.post("/configure/login")
async def configure_login(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    client_ip = _client_ip(request)
    retry_after = _login_retry_after(client_ip)
    if retry_after > 0:
        return _apply_security_headers(
            JSONResponse(
                {"detail": "Too many failed attempts. Try again later."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        )
    try:
        body = await request.json()
    except Exception:
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    if not isinstance(body, dict):
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    raw_pw = body.get("password", "")
    if not isinstance(raw_pw, str) or len(raw_pw) > config_store.MAX_PASSWORD_LEN:
        _record_failed_login(client_ip)
        return _apply_security_headers(JSONResponse({"detail": "Wrong password"}, status_code=403))
    if not config_store.verify_wizard_password(raw_pw):
        _record_failed_login(client_ip)
        logger.warning(f"Failed wizard login attempt from {client_ip}")
        return _apply_security_headers(JSONResponse({"detail": "Wrong password"}, status_code=403))
    _clear_failed_logins(client_ip)
    token = _issue_session()
    resp = _apply_security_headers(JSONResponse({"ok": True, "token": token}))
    _set_wizard_cookie(resp, request, token)
    return resp


@router.post("/configure/claim")
async def configure_claim(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    client_ip = _client_ip(request)
    retry_after = _login_retry_after(client_ip)
    if retry_after > 0:
        return _apply_security_headers(
            JSONResponse(
                {"detail": "Too many attempts. Try again later."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        )
    try:
        body = await request.json()
    except Exception:
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    if not isinstance(body, dict):
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    password = body.get("password", "")
    if not isinstance(password, str):
        return _apply_security_headers(JSONResponse({"detail": "Invalid password"}, status_code=400))

    ok, reason = config_store.claim_wizard(password)
    if not ok:
        if reason == "already_claimed":
            _record_failed_login(client_ip)
            return _apply_security_headers(JSONResponse({"detail": "Already claimed"}, status_code=403))
        if reason == "save_failed":
            return _apply_security_headers(JSONResponse({"detail": "Failed to persist config"}, status_code=500))
        return _apply_security_headers(JSONResponse({"detail": reason}, status_code=400))

    Config.apply_file_overrides()
    token = _issue_session()
    resp = _apply_security_headers(JSONResponse({"ok": True, "token": token}))
    _set_wizard_cookie(resp, request, token)
    return resp


@router.post("/configure/logout")
async def configure_logout(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    _revoke_token(request.cookies.get(WIZARD_COOKIE, ""))
    _revoke_token(_extract_header_token(request))
    resp = _apply_security_headers(JSONResponse({"ok": True}))
    https = _is_https(request)
    resp.delete_cookie(WIZARD_COOKIE, path="/configure", samesite="none" if https else "lax", secure=https)
    return resp


@router.post("/configure/save")
async def configure_save(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(
            JSONResponse({"detail": "Unauthorized - unlock the wizard first"}, status_code=403)
        )
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    try:
        body = await request.json()
    except Exception:
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    if not isinstance(body, dict):
        return _apply_security_headers(JSONResponse({"detail": "Invalid payload"}, status_code=400))

    async with _save_lock:
        existing = config_store.load_file_config()
        candidate = dict(existing)
        for k, v in body.items():
            if k in config_store.WIZARD_KEYS:
                if isinstance(v, str) and "••••" in v:
                    continue
                candidate[k] = v

        for k in config_store.WIZARD_KEYS:
            if k == "CONFIG_PASSWORD":
                continue
            if k not in body and candidate.get(k) in (None, ""):
                env_val = getattr(Config, k, None)
                if env_val is None:
                    env_val = os.getenv(k, None)
                if env_val is not None and env_val != "":
                    candidate[k] = env_val

        pw = body.get("CONFIG_PASSWORD", "")
        pw_str = pw.strip() if isinstance(pw, str) else ""
        pw_changed = bool(pw_str) and "••••" not in pw_str
        if not pw_changed:
            candidate["CONFIG_PASSWORD"] = (
                existing.get("CONFIG_PASSWORD", "") or getattr(Config, "CONFIG_PASSWORD", "")
            )
        else:
            candidate["CONFIG_PASSWORD"] = pw

        errors = config_store.validate_config_dict(candidate)
        if errors:
            return _apply_security_headers(JSONResponse({"ok": False, "errors": errors}, status_code=400))

        if not config_store.save_file_config(candidate):
            return _apply_security_headers(
                JSONResponse(
                    {"ok": False, "errors": ["Failed to write config file (check data/ permissions)"]},
                    status_code=500,
                )
            )

        Config.apply_file_overrides()

        secret_vals = [
            str(candidate.get(k) or "") for k in config_store._SECRET_KEYS if candidate.get(k)
        ]
        note = "Config saved."
        try:
            from tg_client import tg_client_manager
            await tg_client_manager.reconfigure()
            if _on_reconfigure:
                _on_reconfigure()
            note += " Telegram client restarted with the new credentials."
        except Exception as e:
            safe_err = _sanitize_error(e, secret_vals)
            note += f" Warning: client restart failed ({safe_err}) - check your credentials."
            logger.error(f"Client reconfigure failed after wizard save: {safe_err}")

        payload = {"ok": True, "note": note}
        resp = JSONResponse(payload)
        if pw_changed:
            _clear_all_sessions()
            new_token = _issue_session()
            payload["token"] = new_token
            resp = JSONResponse(payload)
            _set_wizard_cookie(resp, request, new_token)
        return _apply_security_headers(resp)


@router.post("/configure/test")
async def configure_test(request: Request):
    global _last_test_at
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    if _test_lock.locked():
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": "A connection test is already running. Please wait."},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        )

    now = time.monotonic()
    elapsed = now - _last_test_at
    if _last_test_at > 0 and elapsed < TEST_COOLDOWN_SEC:
        wait_s = max(1, int(TEST_COOLDOWN_SEC - elapsed) + 1)
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": f"Please wait {wait_s}s before testing again."},
                status_code=429,
                headers={"Retry-After": str(wait_s)},
            )
        )

    def _pick(key: str):
        val = body.get(key)
        if isinstance(val, str) and "••••" in val:
            val = None
        return val if val not in (None, "") else getattr(Config, key, "")

    api_id_raw = _pick("API_ID")
    api_hash = str(_pick("API_HASH") or "").strip()
    session = str(_pick("USER_SESSION_STRING") or "").strip()
    bot_token = str(_pick("BOT_TOKEN") or "").strip()
    secrets_list = [api_hash, session, bot_token]

    api_id = config_store._parse_strict_int(api_id_raw)
    if api_id is None or api_id <= 0:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "API_ID must be a positive integer"}))

    if not api_hash or (not session and not bot_token):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "API_ID, API_HASH and (session string or bot token) are required"})
        )

    async with _test_lock:
        _last_test_at = time.monotonic()
        from pyrogram import Client
        try:
            from pyrogram.errors import FloodWait
        except Exception:
            FloodWait = None

        temp = None
        try:
            if session:
                temp = Client(
                    name=f"wizard_test_{secrets.token_hex(4)}",
                    api_id=api_id,
                    api_hash=api_hash,
                    session_string=session,
                    in_memory=True,
                    no_updates=True,
                )
            else:
                temp = Client(
                    name=f"wizard_test_{secrets.token_hex(4)}",
                    api_id=api_id,
                    api_hash=api_hash,
                    bot_token=bot_token,
                    in_memory=True,
                    no_updates=True,
                )
            await asyncio.wait_for(temp.start(), timeout=20)
            me = temp.me
            user = getattr(me, "username", None) or getattr(me, "first_name", None) or "connected"

            channels = str(_pick("TELEGRAM_CHANNEL_ID") or "")
            first = channels.split(",")[0].strip() if channels else ""
            if first:
                if not config_store._validate_channel_token(first):
                    return _apply_security_headers(
                        JSONResponse({"ok": False, "detail": f"Login OK ({user}) but channel ID/username looks invalid."})
                    )
                target = int(first) if (first.startswith("-") or first.isdigit()) else first
                try:
                    chat = await asyncio.wait_for(temp.get_chat(target), timeout=10)
                    user += f" · channel OK ({getattr(chat, 'title', first)})"
                except Exception as ce:
                    if FloodWait is not None and isinstance(ce, FloodWait):
                        wait_s = max(1, int(getattr(ce, "value", 30)))
                        return _apply_security_headers(
                            JSONResponse(
                                {"ok": False, "detail": f"Telegram rate limit (FloodWait): wait {wait_s}s before retrying."},
                                status_code=429,
                                headers={"Retry-After": str(wait_s)},
                            )
                        )
                    return _apply_security_headers(
                        JSONResponse(
                            {"ok": False, "detail": f"Login OK ({user}) but channel not reachable: {_sanitize_error(ce, secrets_list)}"}
                        )
                    )
            return _apply_security_headers(JSONResponse({"ok": True, "user": user}))
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": "Timed out connecting to Telegram (check credentials/internet)"})
            )
        except Exception as e:
            if FloodWait is not None and isinstance(e, FloodWait):
                wait_s = max(1, int(getattr(e, "value", 30)))
                return _apply_security_headers(
                    JSONResponse(
                        {"ok": False, "detail": f"Telegram rate limit (FloodWait): wait {wait_s}s before retrying."},
                        status_code=429,
                        headers={"Retry-After": str(wait_s)},
                    )
                )
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": _sanitize_error(e, secrets_list)})
            )
        finally:
            if temp is not None:
                try:
                    await asyncio.wait_for(temp.stop(), timeout=5)
                except Exception:
                    if getattr(temp, "is_connected", False):
                        try:
                            await asyncio.wait_for(temp.disconnect(), timeout=3)
                        except Exception:
                            pass


@router.post("/configure/clear-cache")
async def configure_clear_cache(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    try:
        if getattr(cache, "conn", None) is not None:
            with cache._db_lock:
                # Preserve active wizard login sessions so clearing cache doesn't desync DB state.
                cache.conn.execute("DELETE FROM kv_cache WHERE ns != 'wizard_session'")
                cache.conn.execute("DELETE FROM watch_sessions")
                cache.conn.execute("DELETE FROM show_map")
                cache.conn.execute("DELETE FROM channel_messages")
                cache.conn.commit()
        from tg_client import tg_client_manager
        clear_fn = getattr(tg_client_manager, "clear_caches", None)
        if callable(clear_fn):
            clear_fn()
        else:
            for attr in ("_search_cache", "_message_cache", "_live_msg_cache"):
                d = getattr(tg_client_manager, attr, None)
                if hasattr(d, "clear"):
                    d.clear()
            if hasattr(tg_client_manager, "_last_sync_at"):
                tg_client_manager._last_sync_at = 0.0
        return _apply_security_headers(JSONResponse({"ok": True}))
    except Exception as e:
        logger.error(f"Failed to clear cache: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to clear cache"}, status_code=500)
        )

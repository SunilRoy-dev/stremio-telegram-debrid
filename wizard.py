"""
Web configuration wizard (/configure) for setting up credentials and options
from a browser without editing environment variables.
"""

import os
import secrets
import asyncio
import logging
import time
from typing import Callable, Optional

import markupsafe
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

import cache
import config_store
from config import Config

logger = logging.getLogger("wizard")

router = APIRouter()

WIZARD_COOKIE = "tg_wizard_session"
_sessions: set = set()
_failed_logins: dict = {}
_on_reconfigure: Optional[Callable] = None


def set_on_reconfigure(cb: Callable):
    global _on_reconfigure
    _on_reconfigure = cb


def _is_https(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _set_wizard_cookie(resp: JSONResponse, request: Request, token: str):
    https = _is_https(request)
    resp.set_cookie(
        WIZARD_COOKIE,
        token,
        httponly=False,
        samesite="none" if https else "lax",
        secure=https,
        max_age=12 * 3600,
    )


def _is_login_throttled(ip: str) -> bool:
    now = time.time()
    attempts = [t for t in _failed_logins.get(ip, []) if now - t < 300]
    _failed_logins[ip] = attempts
    return len(attempts) >= 5


def _record_failed_login(ip: str):
    now = time.time()
    attempts = [t for t in _failed_logins.get(ip, []) if now - t < 300]
    attempts.append(now)
    _failed_logins[ip] = attempts


def _clear_failed_logins(ip: str):
    _failed_logins.pop(ip, None)


LANGUAGES = [
    ("en-US", "English (US)"), ("en-GB", "English (UK)"), ("hi-IN", "Hindi"), ("es-ES", "Spanish"),
    ("fr-FR", "French"), ("de-DE", "German"), ("it-IT", "Italian"), ("pt-BR", "Portuguese (Brazil)"),
    ("ru-RU", "Russian"), ("ar-SA", "Arabic"), ("tr-TR", "Turkish"), ("id-ID", "Indonesian"),
    ("ja-JP", "Japanese"), ("ko-KR", "Korean"), ("zh-CN", "Chinese (Simplified)"),
    ("ta-IN", "Tamil"), ("te-IN", "Telugu"), ("ml-IN", "Malayalam"), ("kn-IN", "Kannada"),
    ("bn-IN", "Bengali"), ("mr-IN", "Marathi"), ("pa-IN", "Punjabi"), ("gu-IN", "Gujarati"),
]


def _is_valid_token(token: str) -> bool:
    if not token or not isinstance(token, str):
        return False
    tok = token.strip()
    if tok in _sessions:
        return True
    try:
        if cache.cache_get("wizard_session", tok):
            _sessions.add(tok)
            return True
    except Exception:
        pass
    return False


def _authorized(request: Request) -> bool:
    cookie_token = request.cookies.get(WIZARD_COOKIE, "")
    if _is_valid_token(cookie_token):
        return True
    query_token = request.query_params.get("token", "")
    if _is_valid_token(query_token):
        return True
    header_token = request.headers.get("x-wizard-token", "") or request.headers.get("authorization", "")
    if header_token.startswith("Bearer "):
        header_token = header_token[7:].strip()
    if _is_valid_token(header_token):
        return True
    return False


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    if request.client:
        return request.client.host or "?"
    return "?"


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
            env_val = getattr(Config, key, "") if hasattr(Config, key) else os.getenv(key, "")
            val = env_val if env_val is not None else ""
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
) -> str:
    v = values.get(key, "")
    shown = markupsafe.escape(config_store.mask_value(key, v) if secret else v)
    had_value = "1" if v else "0"
    hint_html = f'<div class="hint">{hint}</div>' if hint else ""
    fid = input_id or key
    return f"""
    <div class="field" data-key="{key}">
        <label for="f_{fid}">{label}</label>
        <input id="f_{fid}" data-key="{key}" data-had-value="{had_value}" type="{input_type}" value="{shown}" placeholder="{markupsafe.escape(placeholder)}" autocomplete="off" spellcheck="false">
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
            <input id="newPass" type="password" placeholder="Choose a strong password" autocomplete="new-password"></div>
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
                This instance has credentials configured via environment variables. To access the web wizard,
                please add <code>CONFIG_PASSWORD</code> or <code>API_KEY</code> to your environment variables / secrets.
            </div>
        </div>"""
        return _wrap_page("Locked", locked_msg, page_mode="locked")

    has_api_key = bool(os.getenv("API_KEY", "").strip())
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


def _render_wizard(values: dict, stats: dict, rate_enabled: bool, watch_logs: bool) -> str:
    lang_options = "".join(
        f'<option value="{code}" {"selected" if values.get("TMDB_LANGUAGE", "en-US") == code else ""}>{name}</option>'
        for code, name in LANGUAGES
    )

    html = f"""
    <div class="wizard-header">
        <h1>Configuration Wizard</h1>
        <p>Set up your Telegram Stremio addon without touching env files. Changes are validated and applied instantly.</p>
        <div class="stats-row">
            <div class="stat"><span class="stat-num" id="statCache">{stats.get('cached_entries', 0)}</span><span class="stat-label">cached entries</span></div>
            <div class="stat"><span class="stat-num" id="statSessions">{stats.get('watch_sessions', 0)}</span><span class="stat-label">watch sessions</span></div>
            <div class="stat"><span class="stat-num" id="statShows">{stats.get('tracked_shows', 0)}</span><span class="stat-label">tracked shows</span></div>
        </div>
    </div>

    <div id="alerts"></div>

    <details class="sec" open>
        <summary>1. Telegram credentials <span class="tag">required</span></summary>
        <div class="grid">
            {_field("API_ID", "API ID", values, "1234567", input_type="number")}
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
                    hint="Leave empty to keep the current password")}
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
            {_field("CACHE_TTL", "Search cache TTL (seconds)", values, "1800", input_type="number",
                    hint="How long catalog/search results are reused before re-querying Telegram")}
            {_field("RATE_LIMIT_REQUESTS", "API requests / window / IP", values, "120", input_type="number")}
        </div>
        <div class="grid">
            {_field("RATE_LIMIT_WINDOW", "Rate limit window (seconds)", values, "60", input_type="number")}
            {_field("RATE_LIMIT_STREAM_REQUESTS", "Stream range requests / window / IP", values, "600", input_type="number",
                    hint="Keep this high - players fire many small range requests")}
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

    <div class="actions">
        <button type="button" class="btn primary" id="btnSave">Save &amp; apply</button>
        <button type="button" class="btn danger" id="btnClearCache">Clear persistent cache</button>
        <button type="button" class="btn secondary" id="btnLogout">Lock wizard</button>
    </div>
    <p class="foot-note">Saved config lives in <code>data/config.json</code> and survives restarts. Env vars still work as fallback for anything not set here.</p>
    """
    return _wrap_page("Wizard", html, page_mode="wizard")


def _wrap_page(inner_title: str, body: str, page_mode: str = "wizard") -> str:
    if page_mode == "login":
        script = """
        const saved = localStorage.getItem('tg_wizard_token');
        if (saved && !window.location.search.includes('token=')) {
            window.location.replace('/configure?token=' + encodeURIComponent(saved));
        }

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
                    localStorage.setItem('tg_wizard_token', j.token);
                    window.location.replace('/configure?token=' + encodeURIComponent(j.token));
                    return;
                }
                alert(j.detail || 'Wrong password');
            } catch (err) {
                alert('Connection error: ' + err);
            }
            if (btn) { btn.disabled = false; btn.textContent = 'Unlock'; }
        });
        """
    elif page_mode == "claim":
        script = """
        document.getElementById('claimForm')?.addEventListener('submit', async (e) => {
            e.preventDefault();
            const p1 = document.getElementById('newPass').value, p2 = document.getElementById('newPass2').value;
            if (!p1 || p1 !== p2) { alert('Passwords must match and not be empty'); return; }
            const btn = e.target.querySelector('button[type="submit"]');
            if (btn) { btn.disabled = true; btn.textContent = 'Claiming...'; }
            try {
                const res = await fetch('/configure/claim', {
                    method:'POST',
                    headers:{'Content-Type':'application/json'},
                    body: JSON.stringify({password: p1})
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.token) {
                    localStorage.setItem('tg_wizard_token', j.token);
                    window.location.replace('/configure?token=' + encodeURIComponent(j.token));
                    return;
                }
                alert('Failed to claim: ' + (j.detail || 'Unknown error'));
            } catch (err) {
                alert('Connection error: ' + err);
            }
            if (btn) { btn.disabled = false; btn.textContent = 'Claim & open wizard'; }
        });
        """
    elif page_mode == "locked":
        script = ""
    else:
        script = """
        const currentToken = new URLSearchParams(window.location.search).get('token') || localStorage.getItem('tg_wizard_token') || '';
        if (currentToken) {
            localStorage.setItem('tg_wizard_token', currentToken);
        }
        function authHeaders() {
            const h = {'Content-Type': 'application/json'};
            const tok = localStorage.getItem('tg_wizard_token');
            if (tok) h['x-wizard-token'] = tok;
            return h;
        }
        function alertBox(msg, ok) {
            const box = document.getElementById('alerts');
            box.innerHTML = '';
            const div = document.createElement('div');
            div.className = 'alert ' + (ok ? 'success' : 'error');
            div.textContent = msg;
            box.appendChild(div);
            setTimeout(() => { box.innerHTML = ''; }, 6000);
        }
        function collect() {
            const data = {};
            document.querySelectorAll('[data-key]').forEach(el => {
                const k = el.dataset.key;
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
        document.getElementById('btnSave')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnSave');
            btn.disabled = true; btn.textContent = 'Validating & applying...';
            try {
                const tok = localStorage.getItem('tg_wizard_token');
                const url = tok ? '/configure/save?token=' + encodeURIComponent(tok) : '/configure/save';
                const res = await fetch(url, {method:'POST', headers: authHeaders(), body: JSON.stringify(collect())});
                const j = await res.json();
                if (res.ok && j.ok) {
                    alertBox('Saved & applied! ' + (j.note || ''), true);
                    setTimeout(() => location.reload(), 2500);
                } else {
                    alertBox('Error: ' + (j.errors ? j.errors.join(' | ') : (j.detail || 'unknown')), false);
                }
            } catch (err) { alertBox('Request failed: ' + err, false); }
            btn.disabled = false; btn.textContent = 'Save & apply';
        });
        document.getElementById('btnTest')?.addEventListener('click', async () => {
            const el = document.getElementById('testResult');
            el.textContent = ' Testing... (may take ~15s)';
            try {
                const tok = localStorage.getItem('tg_wizard_token');
                const url = tok ? '/configure/test?token=' + encodeURIComponent(tok) : '/configure/test';
                const res = await fetch(url, {method:'POST', headers: authHeaders(), body: JSON.stringify(collect())});
                const j = await res.json();
                el.textContent = j.ok ? ' ✓ Connected as ' + j.user : ' ✗ ' + (j.detail || 'Connection failed');
            } catch (err) { el.textContent = ' ✗ ' + err; }
        });
        document.getElementById('btnClearCache')?.addEventListener('click', async () => {
            if (!confirm('Delete all cached search results and watch history?')) return;
            const tok = localStorage.getItem('tg_wizard_token');
            const url = tok ? '/configure/clear-cache?token=' + encodeURIComponent(tok) : '/configure/clear-cache';
            const res = await fetch(url, {method:'POST', headers: authHeaders()});
            alertBox(res.ok ? 'Cache cleared.' : 'Failed to clear cache.', res.ok);
            setTimeout(() => location.reload(), 1200);
        });
        document.getElementById('btnLogout')?.addEventListener('click', async () => {
            try {
                await fetch('/configure/logout', {method:'POST', headers: authHeaders()});
            } catch(e) {}
            localStorage.removeItem('tg_wizard_token');
            window.location.replace('/configure');
        });
        """
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{inner_title} · Telegram Stremio Addon</title>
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
<body>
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
            stats = cache.get_stats()
            return HTMLResponse(
                _render_wizard(
                    values,
                    stats,
                    rate_enabled=bool(Config.RATE_LIMIT_ENABLED),
                    watch_logs=bool(Config.WATCH_LOG_EVENTS),
                )
            )
        return HTMLResponse(_render_password_page(first_run=True))
    if not _authorized(request):
        return HTMLResponse(_render_password_page())
    values = await _current_values()
    stats = cache.get_stats()
    return HTMLResponse(
        _render_wizard(
            values,
            stats,
            rate_enabled=bool(Config.RATE_LIMIT_ENABLED),
            watch_logs=bool(Config.WATCH_LOG_EVENTS),
        )
    )


@router.post("/configure/login")
async def configure_login(request: Request):
    _check_wizard_enabled()
    client_ip = _client_ip(request)
    if _is_login_throttled(client_ip):
        return JSONResponse({"detail": "Too many failed attempts. Try again in 5 minutes."}, status_code=429)
    try:
        body = await request.json()
        password = str(body.get("password", ""))
    except Exception:
        return JSONResponse({"detail": "Invalid request"}, status_code=400)
    if not config_store.verify_wizard_password(password):
        _record_failed_login(client_ip)
        logger.warning(f"Failed wizard login attempt from {client_ip}")
        return JSONResponse({"detail": "Wrong password"}, status_code=403)
    _clear_failed_logins(client_ip)
    token = secrets.token_urlsafe(32)
    _sessions.add(token)
    try:
        cache.cache_set("wizard_session", token, True, ttl=12 * 3600)
    except Exception:
        pass
    resp = JSONResponse({"ok": True, "token": token})
    _set_wizard_cookie(resp, request, token)
    return resp


@router.post("/configure/claim")
async def configure_claim(request: Request):
    _check_wizard_enabled()
    if config_store.wizard_locked():
        return JSONResponse({"detail": "Already claimed"}, status_code=403)
    try:
        body = await request.json()
        password = str(body.get("password", ""))
    except Exception:
        return JSONResponse({"detail": "Invalid request"}, status_code=400)
    if len(password) < 6:
        return JSONResponse({"detail": "Password must be at least 6 characters"}, status_code=400)
    cfg = config_store.load_file_config()
    cfg["CONFIG_PASSWORD"] = password
    if not config_store.save_file_config(cfg):
        return JSONResponse({"detail": "Failed to persist config"}, status_code=500)
    Config.apply_file_overrides()
    token = secrets.token_urlsafe(32)
    _sessions.add(token)
    try:
        cache.cache_set("wizard_session", token, True, ttl=12 * 3600)
    except Exception:
        pass
    resp = JSONResponse({"ok": True, "token": token})
    _set_wizard_cookie(resp, request, token)
    return resp


@router.post("/configure/logout")
async def configure_logout(request: Request):
    _check_wizard_enabled()
    token = (
        request.cookies.get(WIZARD_COOKIE, "")
        or request.headers.get("x-wizard-token", "")
        or request.query_params.get("token", "")
    )
    _sessions.discard(token)
    try:
        if cache.conn is not None and token:
            with cache._db_lock:
                cache.conn.execute("DELETE FROM kv_cache WHERE ns='wizard_session' AND key=?", (token,))
                cache.conn.commit()
    except Exception:
        pass
    resp = JSONResponse({"ok": True})
    https = _is_https(request)
    resp.delete_cookie(WIZARD_COOKIE, samesite="none" if https else "lax", secure=https)
    return resp


@router.post("/configure/save")
async def configure_save(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return JSONResponse({"detail": "Unauthorized - unlock the wizard first"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "Invalid request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"detail": "Invalid payload"}, status_code=400)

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
            env_val = getattr(Config, k, None) or os.getenv(k, None)
            if env_val is not None and env_val != "":
                candidate[k] = env_val

    pw = str(body.get("CONFIG_PASSWORD", "") or "").strip()
    if not pw or "••••" in pw:
        candidate["CONFIG_PASSWORD"] = existing.get("CONFIG_PASSWORD", "") or getattr(Config, "CONFIG_PASSWORD", "")

    errors = config_store.validate_config_dict(candidate)
    if errors:
        return JSONResponse({"ok": False, "errors": errors}, status_code=400)

    if not config_store.save_file_config(candidate):
        return JSONResponse(
            {"ok": False, "errors": ["Failed to write config file (check data/ permissions)"]},
            status_code=500,
        )

    Config.apply_file_overrides()

    note = "Config saved."
    try:
        from tg_client import tg_client_manager
        await tg_client_manager.reconfigure()
        if _on_reconfigure:
            _on_reconfigure()
        note += " Telegram client restarted with the new credentials."
    except Exception as e:
        note += f" Warning: client restart failed ({e}) - check your credentials."
        logger.error(f"Client reconfigure failed after wizard save: {e}")

    return JSONResponse({"ok": True, "note": note})


@router.post("/configure/test")
async def configure_test(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return JSONResponse({"detail": "Unauthorized"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}

    from pyrogram import Client

    api_id = body.get("API_ID") or Config.API_ID
    api_hash = body.get("API_HASH") or Config.API_HASH
    session = body.get("USER_SESSION_STRING") or Config.USER_SESSION_STRING
    bot_token = body.get("BOT_TOKEN") or Config.BOT_TOKEN

    try:
        api_id = int(api_id)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "detail": "API_ID must be an integer"})

    if not api_id or not api_hash or (not session and not bot_token):
        return JSONResponse({"ok": False, "detail": "API_ID, API_HASH and (session string or bot token) are required"})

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

        channels = str(body.get("TELEGRAM_CHANNEL_ID") or Config.TELEGRAM_CHANNEL_ID or "")
        first = channels.split(",")[0].strip() if channels else ""
        if first:
            target = int(first) if (first.startswith("-") or first.isdigit()) else first
            try:
                chat = await asyncio.wait_for(temp.get_chat(target), timeout=10)
                user += f" · channel OK ({getattr(chat, 'title', first)})"
            except Exception as ce:
                return JSONResponse({"ok": False, "detail": f"Login OK ({user}) but channel not reachable: {ce}"})
        return JSONResponse({"ok": True, "user": user})
    except asyncio.TimeoutError:
        return JSONResponse({"ok": False, "detail": "Timed out connecting to Telegram (check credentials/internet)"})
    except Exception as e:
        return JSONResponse({"ok": False, "detail": str(e)})
    finally:
        if temp is not None:
            try:
                await asyncio.wait_for(temp.stop(), timeout=5)
            except Exception:
                pass


@router.post("/configure/clear-cache")
async def configure_clear_cache(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return JSONResponse({"detail": "Unauthorized"}, status_code=403)
    try:
        if cache.conn is not None:
            with cache._db_lock:
                cache.conn.execute("DELETE FROM kv_cache")
                cache.conn.execute("DELETE FROM watch_sessions")
                cache.conn.execute("DELETE FROM show_map")
                cache.conn.execute("DELETE FROM channel_messages")
                cache.conn.commit()
        from tg_client import tg_client_manager
        tg_client_manager._search_cache.clear()
        tg_client_manager._message_cache.clear()
        tg_client_manager._live_msg_cache.clear()
        tg_client_manager._last_sync_at = 0.0
        return JSONResponse({"ok": True})
    except Exception as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=500)

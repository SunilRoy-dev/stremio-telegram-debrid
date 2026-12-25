"""Security and functional tests for wizard.py and config_store.py."""

import asyncio
import json
import os
import stat

import httpx
import pytest
from fastapi import FastAPI

import config_store
import wizard
from config import Config


@pytest.fixture
def isolated_config(tmp_path, monkeypatch, isolated_cache):
    """Redirect config_store to a temp directory and reset wizard session state."""
    data_dir = tmp_path / "data"
    cfg_file = data_dir / "config.json"
    monkeypatch.setattr(config_store, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(cfg_file))

    for env_key in (
        "CONFIG_PASSWORD",
        "API_ID",
        "API_HASH",
        "API_KEY",
        "BOT_TOKEN",
        "USER_SESSION_STRING",
        "TELEGRAM_CHANNEL_ID",
        "SETUP_TOKEN",
    ):
        monkeypatch.delenv(env_key, raising=False)

    orig_disable = Config.DISABLE_WIZARD
    orig_pw = Config.CONFIG_PASSWORD
    orig_trust = Config.TRUST_PROXY_HEADERS
    orig_hops = Config.TRUST_PROXY_HOPS
    Config.DISABLE_WIZARD = False
    Config.CONFIG_PASSWORD = ""
    Config.TRUST_PROXY_HEADERS = False
    Config.TRUST_PROXY_HOPS = 1

    wizard._sessions.clear()
    if hasattr(wizard, "_failed_logins"):
        wizard._failed_logins.clear()
    if hasattr(wizard, "_global_failed_logins"):
        wizard._global_failed_logins.clear()
    if hasattr(wizard, "_login_attempts"):
        wizard._login_attempts.clear()
    wizard._logged_setup_token_id = None

    yield data_dir, cfg_file

    Config.DISABLE_WIZARD = orig_disable
    Config.CONFIG_PASSWORD = orig_pw
    Config.TRUST_PROXY_HEADERS = orig_trust
    Config.TRUST_PROXY_HOPS = orig_hops
    wizard._sessions.clear()
    wizard._failed_logins.clear()
    wizard._global_failed_logins.clear()
    wizard._logged_setup_token_id = None
    try:
        from tg_client import tg_client_manager
        tg_client_manager._flood_wait_mono = 0.0
        tg_client_manager._flood_wait_until = 0.0
        tg_client_manager._cooldown_reason = ""
        tg_client_manager._consecutive_floods = 0
        tg_client_manager._flood_streak = 0
        tg_client_manager._clean_rpcs_since_flood = 0
    except Exception:
        pass


def test_config_store_atomic_write_and_password_hashing(isolated_config):
    data_dir, cfg_file = isolated_config
    payload = {
        "API_ID": "12345",
        "API_HASH": "abcdef0123456789",
        "BOT_TOKEN": "123456:ABCDEF_token_value",
        "TELEGRAM_CHANNEL_ID": "-1001234567890",
        "CONFIG_PASSWORD": "super-secret-password",
        "UNKNOWN_KEY": "should_be_dropped",
    }
    assert config_store.save_file_config(payload) is True
    assert cfg_file.exists()
    if os.name == "posix":
        assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600

    # No leftover .tmp files
    assert not list(data_dir.glob("*.tmp"))

    loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert "UNKNOWN_KEY" not in loaded
    assert loaded["API_ID"] == 12345
    assert loaded["CONFIG_PASSWORD"] != "super-secret-password"
    assert "$" in loaded["CONFIG_PASSWORD"]
    assert config_store.verify_wizard_password("super-secret-password") is True
    assert config_store.verify_wizard_password("wrong-password") is False


def test_config_store_secret_masking_and_validation():
    assert config_store.mask_value("API_HASH", "1234567890abcdef") != "1234567890abcdef"
    assert "••••" in config_store.mask_value("API_HASH", "1234567890abcdef")
    assert "••••" in config_store.mask_value("BOT_TOKEN", "short")
    assert config_store.mask_value("SETUP_TOKEN", "my-super-secret-setup-token") == "••••••••••"
    assert config_store.mask_value("TIMEZONE", "UTC") == "UTC"
    assert "SETUP_TOKEN" not in config_store.WIZARD_KEYS
    assert "SETUP_TOKEN" not in config_store.EXPORTABLE_KEYS

    errs = config_store.validate_config_dict({
        "API_ID": "notanint",
        "API_HASH": "",
        "BOT_TOKEN": "badformat",
        "TELEGRAM_CHANNEL_ID": "",
        "ADDON_URL": "ftp://invalid.example.com",
    })
    assert len(errs) >= 5

    ok_errs = config_store.validate_config_dict({
        "API_ID": 12345,
        "API_HASH": "abc",
        "BOT_TOKEN": "123:XYZ",
        "TELEGRAM_CHANNEL_ID": "-1001",
        "ADDON_URL": "https://example.com",
    })
    assert ok_errs == []


def test_wizard_claim_lock_login_throttle_and_save_auth(isolated_config, monkeypatch, caplog):
    data_dir, cfg_file = isolated_config
    app = FastAPI()
    app.include_router(wizard.router)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            assert config_store.is_first_run() is True

            # Calling /configure/claim before token exists MUST fail closed (403)
            r_no_tok_yet = await ac.post("/configure/claim", json={"password": "strongpassword1!"})
            assert r_no_tok_yet.status_code == 403
            assert not cfg_file.exists()

            # Visiting GET /configure generates .setup_token (0o600), logs it once, never leaks in HTML
            with caplog.at_level("WARNING", logger="wizard"):
                r_page1 = await ac.get("/configure")
                r_page2 = await ac.get("/configure")
            assert r_page1.status_code == 200
            assert r_page2.status_code == 200

            tok_file = data_dir / ".setup_token"
            assert tok_file.exists()
            assert not list(data_dir.glob("*.tmp"))
            if os.name == "posix":
                assert stat.S_IMODE(tok_file.stat().st_mode) == 0o600
            setup_token = tok_file.read_text(encoding="utf-8").strip()
            assert len(setup_token) >= 16

            assert setup_token not in r_page1.text
            assert 'id="setupToken"' in r_page1.text
            assert 'type="password"' in r_page1.text
            assert "CONFIG_PASSWORD" in r_page1.text
            logged_hits = sum(rec.getMessage().count(setup_token) for rec in caplog.records)
            assert logged_hits == 1

            # Missing or wrong token fails with 403 and does NOT create config.json
            r_missing = await ac.post("/configure/claim", json={"password": "strongpassword1!"})
            assert r_missing.status_code == 403
            assert setup_token not in r_missing.text
            assert "Setup Token" in r_missing.json()["detail"]
            assert not cfg_file.exists()

            r_wrong = await ac.post(
                "/configure/claim",
                json={"password": "strongpassword1!", "setup_token": "wrong-token-value"},
            )
            assert r_wrong.status_code == 403
            assert setup_token not in r_wrong.text
            assert not cfg_file.exists()

            # Valid setup token with short password returns 400 and preserves .setup_token
            r_short = await ac.post(
                "/configure/claim",
                json={"password": "123", "setup_token": setup_token},
            )
            assert r_short.status_code == 400
            assert not cfg_file.exists()
            assert tok_file.exists()

            # Valid setup token claims once and deletes .setup_token
            r_claim = await ac.post(
                "/configure/claim",
                json={"password": "strongpassword1!", "setup_token": setup_token},
            )
            assert r_claim.status_code == 200
            assert setup_token not in r_claim.text
            assert cfg_file.exists()
            assert not tok_file.exists()
            token = r_claim.json()["token"]

            # Second claim (even with old token) MUST be rejected
            r_claim2 = await ac.post(
                "/configure/claim",
                json={"password": "hijackedpassword", "setup_token": setup_token},
            )
            assert r_claim2.status_code == 403

            # Unauthorized save/test/clear-cache rejected (use fresh client without claim cookie)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as unauth:
                assert (await unauth.post("/configure/save", json={})).status_code == 403
                assert (await unauth.post("/configure/test", json={})).status_code == 403
                assert (await unauth.post("/configure/clear-cache", json={})).status_code == 403

            # Saving config with masked placeholder preserves existing secret
            from tg_client import tg_client_manager
            monkeypatch.setattr(tg_client_manager, "reconfigure", lambda: asyncio.sleep(0))

            r_save = await ac.post(
                "/configure/save",
                headers={"x-wizard-token": token},
                json={
                    "API_ID": "99999",
                    "API_HASH": "mysecretapihash123456",
                    "BOT_TOKEN": "99999:MYSECRETBOTTOKEN",
                    "TELEGRAM_CHANNEL_ID": "-100111222333",
                },
            )
            assert r_save.status_code == 200

            r_save_masked = await ac.post(
                "/configure/save",
                headers={"x-wizard-token": token},
                json={
                    "API_HASH": "mys••••••••••456",
                    "BOT_TOKEN": "999••••••••••KEN",
                    "CONFIG_PASSWORD": "••••••••••••",
                },
            )
            assert r_save_masked.status_code == 200
            saved = config_store.load_file_config()
            assert saved["API_HASH"] == "mysecretapihash123456"
            assert saved["BOT_TOKEN"] == "99999:MYSECRETBOTTOKEN"

            # Export excludes SETUP_TOKEN
            rexp = await ac.get("/configure/export", headers={"x-wizard-token": token})
            assert rexp.status_code == 200
            assert "SETUP_TOKEN" not in rexp.json()
            assert setup_token not in rexp.text

            # Logout invalidates session
            await ac.post("/configure/logout", headers={"x-wizard-token": token})
            assert (await ac.post("/configure/clear-cache", headers={"x-wizard-token": token})).status_code == 403

            # Login rate limiting after repeated failures
            codes = []
            for _ in range(8):
                rf = await ac.post("/configure/login", json={"password": "wrong-password"})
                codes.append(rf.status_code)
            assert 429 in codes

            # DISABLE_WIZARD returns 404
            Config.DISABLE_WIZARD = True
            assert (await ac.get("/configure")).status_code == 404
            assert (await ac.post("/configure/login", json={"password": "x"})).status_code == 404

    asyncio.run(_run())


def test_claim_no_localhost_bypass_and_rate_limiting(isolated_config):
    data_dir, cfg_file = isolated_config
    app = FastAPI()
    app.include_router(wizard.router)
    setup_token = config_store.get_or_create_setup_token()
    assert setup_token

    async def _run():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as ac:
            # 127.0.0.1 MUST NOT bypass the setup token check
            resps = []
            for i in range(wizard.LOGIN_MAX_PER_IP + 1):
                r = await ac.post(
                    "/configure/claim",
                    json={"password": "attackerpassword", "setup_token": f"bad-guess-{i}"},
                )
                resps.append(r)

            assert all(r.status_code == 403 for r in resps[:wizard.LOGIN_MAX_PER_IP])
            throttled = resps[-1]
            assert throttled.status_code == 429
            assert int(throttled.headers["retry-after"]) >= 1
            assert setup_token not in throttled.text
            assert not cfg_file.exists()

            # Global throttle across distinct forwarded IPs
            Config.TRUST_PROXY_HEADERS = True
            Config.TRUST_PROXY_HOPS = 1
            wizard._failed_logins.clear()
            wizard._global_failed_logins.clear()
            global_resps = []
            for i in range(wizard.LOGIN_MAX_GLOBAL + 1):
                r = await ac.post(
                    "/configure/claim",
                    headers={"x-forwarded-for": f"203.0.113.{i + 1}"},
                    json={"password": "attackerpassword", "setup_token": "wrong"},
                )
                global_resps.append(r)

            assert global_resps[-1].status_code == 429
            assert int(global_resps[-1].headers["retry-after"]) >= 1
            assert not cfg_file.exists()

    asyncio.run(_run())


def test_claim_env_setup_token_and_short_env_fallback(isolated_config, monkeypatch, caplog):
    data_dir, cfg_file = isolated_config
    tok_file = data_dir / ".setup_token"
    app = FastAPI()
    app.include_router(wizard.router)

    # Short env SETUP_TOKEN is ignored with a warning and falls back to random .setup_token
    monkeypatch.setenv("SETUP_TOKEN", "short7!")
    with caplog.at_level("WARNING", logger="config_store"):
        generated = config_store.get_or_create_setup_token()
    assert generated != "short7!"
    assert len(generated) >= 16
    assert tok_file.exists()
    assert config_store.verify_setup_token("short7!") is False
    assert config_store.verify_setup_token(generated) is True
    assert any("SETUP_TOKEN" in rec.getMessage() for rec in caplog.records)

    # Valid env SETUP_TOKEN overrides file, claims once, and is never exported/leaked
    env_tok = "owner-env-setup-token-1234"
    monkeypatch.setenv("SETUP_TOKEN", env_tok)
    assert config_store.get_or_create_setup_token() == env_tok
    assert config_store.verify_setup_token(env_tok) is True
    assert config_store.verify_setup_token(generated) is False

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r_page = await ac.get("/configure")
            assert r_page.status_code == 200
            assert env_tok not in r_page.text

            r_claim = await ac.post(
                "/configure/claim",
                json={"password": "strongpassword1!", "setup_token": env_tok},
            )
            assert r_claim.status_code == 200
            assert env_tok not in r_claim.text
            assert cfg_file.exists()
            assert not tok_file.exists()

            r_again = await ac.post(
                "/configure/claim",
                json={"password": "otherpassword1!", "setup_token": env_tok},
            )
            assert r_again.status_code == 403

            rexp = await ac.get("/configure/export", headers={"x-wizard-token": r_claim.json()["token"]})
            assert rexp.status_code == 200
            assert "SETUP_TOKEN" not in rexp.json()
            assert env_tok not in rexp.text

    asyncio.run(_run())


def test_setup_token_never_leaks_on_health_status_or_startup(isolated_config, monkeypatch, caplog):
    import addon
    import cache

    data_dir, cfg_file = isolated_config
    env_tok = "env-startup-token-987654"
    monkeypatch.setenv("SETUP_TOKEN", env_tok)
    monkeypatch.setattr(cache, "init", lambda *args, **kwargs: None)
    monkeypatch.setattr(cache, "close", lambda *args, **kwargs: None)
    monkeypatch.setattr(Config, "API_ID", None)
    monkeypatch.setattr(Config, "API_HASH", None)
    monkeypatch.setattr(Config, "BOT_TOKEN", None)
    monkeypatch.setattr(Config, "USER_SESSION_STRING", "")
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", None)
    monkeypatch.setattr(Config, "API_KEY", "")

    async def _run():
        with caplog.at_level("WARNING", logger="wizard"):
            async with addon.lifespan(addon.app):
                transport = httpx.ASGITransport(app=addon.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                    r_cfg = await ac.get("/configure")
                    r_health = await ac.get("/health")
                    r_status = await ac.get("/status")
                    r_bad = await ac.post(
                        "/configure/claim",
                        json={"password": "strongpassword1!", "setup_token": "wrong-token"},
                    )
                    assert r_cfg.status_code == 200
                    assert r_health.status_code == 200
                    assert r_status.status_code == 200
                    assert r_bad.status_code == 403
                    for resp in (r_cfg, r_health, r_status, r_bad):
                        assert env_tok not in resp.text

        assert sum(rec.getMessage().count(env_tok) for rec in caplog.records) == 1
        assert not cfg_file.exists()

    asyncio.run(_run())


def test_corrupt_or_empty_config_disables_setup_token(isolated_config):
    data_dir, cfg_file = isolated_config
    data_dir.mkdir(parents=True, exist_ok=True)
    tok_file = data_dir / ".setup_token"

    for content in ("{not-valid-json", "{}"):
        cfg_file.write_text(content, encoding="utf-8")
        assert config_store.is_first_run() is False
        assert config_store.get_or_create_setup_token() == ""
        assert config_store.verify_setup_token("anything-at-all") is False
        assert not tok_file.exists()


def test_wizard_test_endpoint_handles_floodwait(isolated_config, monkeypatch):
    from pyrogram.errors import FloodWait
    import pyrogram

    app = FastAPI()
    app.include_router(wizard.router)
    setup_token = config_store.get_or_create_setup_token()

    class _FloodClient:
        stopped = False

        def __init__(self, *args, **kwargs):
            self.me = None

        async def start(self):
            raise FloodWait(42)

        async def stop(self):
            _FloodClient.stopped = True

    monkeypatch.setattr(pyrogram, "Client", _FloodClient)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r_claim = await ac.post(
                "/configure/claim",
                json={"password": "strongpassword1!", "setup_token": setup_token},
            )
            assert r_claim.status_code == 200
            token = r_claim.json()["token"]

            resp = await ac.post(
                "/configure/test",
                headers={"x-wizard-token": token},
                json={
                    "API_ID": 12345,
                    "API_HASH": "abc",
                    "BOT_TOKEN": "123:XYZ",
                },
            )
            body = resp.json()
            assert body["ok"] is False
            assert _FloodClient.stopped is True

    asyncio.run(_run())

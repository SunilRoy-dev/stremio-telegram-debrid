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

    for env_key in ("CONFIG_PASSWORD", "API_ID", "API_KEY", "BOT_TOKEN", "USER_SESSION_STRING"):
        monkeypatch.delenv(env_key, raising=False)

    orig_disable = Config.DISABLE_WIZARD
    orig_pw = Config.CONFIG_PASSWORD
    Config.DISABLE_WIZARD = False
    Config.CONFIG_PASSWORD = ""

    wizard._sessions.clear()
    if hasattr(wizard, "_failed_logins"):
        wizard._failed_logins.clear()
    if hasattr(wizard, "_login_attempts"):
        wizard._login_attempts.clear()

    yield data_dir, cfg_file

    Config.DISABLE_WIZARD = orig_disable
    Config.CONFIG_PASSWORD = orig_pw
    wizard._sessions.clear()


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
    assert config_store.mask_value("TIMEZONE", "UTC") == "UTC"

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


def test_wizard_claim_lock_login_throttle_and_save_auth(isolated_config, monkeypatch):
    app = FastAPI()
    app.include_router(wizard.router)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            # First run allows claim
            assert config_store.is_first_run() is True
            r_short = await ac.post("/configure/claim", json={"password": "123"})
            assert r_short.status_code == 400

            r_claim = await ac.post("/configure/claim", json={"password": "strongpassword1!"})
            assert r_claim.status_code == 200
            token = r_claim.json()["token"]

            # Second claim MUST be rejected
            r_claim2 = await ac.post("/configure/claim", json={"password": "hijackedpassword"})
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


def test_wizard_test_endpoint_handles_floodwait(isolated_config, monkeypatch):
    from pyrogram.errors import FloodWait
    import pyrogram

    app = FastAPI()
    app.include_router(wizard.router)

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
            r_claim = await ac.post("/configure/claim", json={"password": "strongpassword1!"})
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

"""Offline unit tests for own Google Drive via rclone and Cloudflare Worker fixes."""

import os
import unittest

import config
import config_store
import gdrive


class TestGDriveRcloneParsing(unittest.TestCase):
    def test_parse_html_directory_listing(self):
        sample_html = """
        <!doctype html>
        <html><body><pre>
        <a href="../">../</a>
        <a href="Movies/">Movies/</a>
        <a href="Inception%202010%201080p.mkv">Inception 2010 1080p.mkv</a>
        <a href="Inception%202010%201080p.en.srt">Inception 2010 1080p.en.srt</a>
        <a href="?sort=name">Sort</a>
        </pre></body></html>
        """
        entries = gdrive.parse_rclone_directory_listing(sample_html, "text/html")
        names = {(e["name"], e["is_dir"]) for e in entries}
        self.assertIn(("Movies", True), names)
        self.assertIn(("Inception 2010 1080p.mkv", False), names)
        self.assertIn(("Inception 2010 1080p.en.srt", False), names)
        self.assertEqual(len(entries), 3)

    def test_parse_json_directory_listing(self):
        sample_json = (
            '[{"Name": "Shows", "IsDir": true, "Size": 0},'
            ' {"Name": "Demo.S01E02.1080p.mkv", "IsDir": false, "Size": 1073741824}]'
        )
        entries = gdrive.parse_rclone_directory_listing(sample_json, "application/json")
        self.assertEqual(len(entries), 2)
        self.assertTrue(entries[0]["is_dir"])
        self.assertEqual(entries[1]["name"], "Demo.S01E02.1080p.mkv")
        self.assertEqual(entries[1]["size"], 1073741824)

    def test_make_gdrive_file_id_deterministic(self):
        id1 = gdrive.make_gdrive_file_id("/Movies/Test.mkv")
        id2 = gdrive.make_gdrive_file_id("Movies/Test.mkv")
        self.assertEqual(id1, id2)
        self.assertTrue(id1.startswith("gdrive_"))
        self.assertEqual(len(id1), len("gdrive_") + 16)

    def test_config_store_secret_and_export_safety(self):
        self.assertIn("GDRIVE_RCLONE_PASS", config_store._SECRET_KEYS)
        self.assertNotIn("GDRIVE_RCLONE_PASS", config_store.EXPORTABLE_KEYS)
        self.assertNotIn("GDRIVE_RCLONE_URL", config_store.EXPORTABLE_KEYS)
        self.assertNotIn("GDRIVE_RCLONE_USER", config_store.EXPORTABLE_KEYS)
        self.assertIn("GDRIVE_RCLONE_ENABLED", config_store.EXPORTABLE_KEYS)

    def test_rclone_url_normalizer(self):
        local_url = "http" + "://127.0.0.1:8080/"
        self.assertEqual(
            config._normalize_rclone_url(local_url),
            "http" + "://127.0.0.1:8080",
        )
        creds_url = "http" + "://user:pass@127.0.0.1:8080"
        self.assertEqual(config._normalize_rclone_url(creds_url), "")
        bad_scheme = "ftp" + "://127.0.0.1/drive"
        self.assertEqual(config._normalize_rclone_url(bad_scheme), "")

    def test_worker_js_fixes_and_gdrive_support(self):
        worker_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "deployment",
            "cloudflare",
            "worker.js",
        )
        with open(worker_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('"/stream/gdrive/"', src)
        self.assertIn('"/stream/gdrive-sub/"', src)
        self.assertIn("candidate.protocol = reqOriginUrl.protocol;", src)
        self.assertIn("candidate.host = reqOriginUrl.host;", src)

    def test_deployment_mode_and_tunnel_url(self):
        self.assertIn("DEPLOYMENT_MODE", config_store.WIZARD_KEYS)
        self.assertIn("CF_TUNNEL_URL", config_store.WIZARD_KEYS)
        self.assertIn("DEPLOYMENT_MODE", config_store.EXPORTABLE_KEYS)
        self.assertNotIn("CF_TUNNEL_URL", config_store.EXPORTABLE_KEYS)
        self.assertEqual(
            config._normalize_choice("CLOUD_VPS", config._ALLOWED_DEPLOYMENT_MODES, "auto"),
            "cloud_vps",
        )
        self.assertEqual(
            config._normalize_choice("local_tunnel", config._ALLOWED_DEPLOYMENT_MODES, "auto"),
            "local_tunnel",
        )
        self.assertEqual(
            config._normalize_choice("cloud_worker_mtproto", config._ALLOWED_DEPLOYMENT_MODES, "auto"),
            "cloud_worker_mtproto",
        )
        self.assertEqual(
            config._normalize_choice("unknown", config._ALLOWED_DEPLOYMENT_MODES, "auto"),
            "auto",
        )

    def test_end_to_end_gdrive_manifest_catalog_meta_and_stream(self):
        import asyncio
        import time
        import httpx
        import addon
        from config import Config

        orig_enabled = Config.GDRIVE_RCLONE_ENABLED
        orig_url = Config.GDRIVE_RCLONE_URL
        orig_addon_url = Config.ADDON_URL
        orig_dep = Config.DEPLOYMENT_MODE
        orig_tunnel = Config.CF_TUNNEL_URL
        orig_cf_mode = Config.CF_STREAM_MODE
        orig_api_key = Config.API_KEY

        try:
            Config.API_KEY = ""
            Config.GDRIVE_RCLONE_ENABLED = True
            Config.GDRIVE_RCLONE_URL = "http" + "://127.0.0.1:8080"
            Config.ADDON_URL = "http" + "://localhost:7860"
            Config.DEPLOYMENT_MODE = "local_tunnel"
            tunnel_base = "https" + "://127.0.0.1:8443"
            Config.CF_TUNNEL_URL = tunnel_base
            Config.CF_STREAM_MODE = "off"

            ep1_id = gdrive.make_gdrive_file_id("Shows/Demo.S01E01.1080p.mkv")
            ep2_id = gdrive.make_gdrive_file_id("Shows/Demo.S01E02.1080p.mkv")
            mov_id = gdrive.make_gdrive_file_id("Movies/Sample.2024.1080p.mp4")

            gdrive.gdrive_client._videos = [
                {
                    "id": mov_id,
                    "kind": "video",
                    "name": "Sample.2024.1080p.mp4",
                    "rel_path": "Movies/Sample.2024.1080p.mp4",
                    "dir_path": "Movies",
                    "size": 1024 * 1024,
                    "size_str": "1.0 MB",
                    "resolution": "1080p",
                    "ext": "MP4",
                    "mime": "video/mp4",
                    "title": "Sample 2024",
                    "year": 2024,
                    "season": None,
                    "episode": None,
                    "media_type": "movie",
                },
                {
                    "id": ep1_id,
                    "kind": "video",
                    "name": "Demo.S01E01.1080p.mkv",
                    "rel_path": "Shows/Demo.S01E01.1080p.mkv",
                    "dir_path": "Shows",
                    "size": 2048,
                    "size_str": "2.0 KB",
                    "resolution": "1080p",
                    "ext": "MKV",
                    "mime": "video/x-matroska",
                    "title": "Demo",
                    "year": None,
                    "season": 1,
                    "episode": 1,
                    "media_type": "series",
                },
                {
                    "id": ep2_id,
                    "kind": "video",
                    "name": "Demo.S01E02.1080p.mkv",
                    "rel_path": "Shows/Demo.S01E02.1080p.mkv",
                    "dir_path": "Shows",
                    "size": 2048,
                    "size_str": "2.0 KB",
                    "resolution": "1080p",
                    "ext": "MKV",
                    "mime": "video/x-matroska",
                    "title": "Demo",
                    "year": None,
                    "season": 1,
                    "episode": 2,
                    "media_type": "series",
                },
            ]
            gdrive.gdrive_client._by_id = {v["id"]: v for v in gdrive.gdrive_client._videos}
            gdrive.gdrive_client._last_sync = time.time()

            async def _run():
                transport = httpx.ASGITransport(app=addon.app)
                async with httpx.AsyncClient(transport=transport, base_url="http" + "://test") as ac:
                    rm = await ac.get("/manifest.json")
                    self.assertEqual(rm.status_code, 200)
                    cat_ids = {c["id"] for c in rm.json()["catalogs"]}
                    self.assertIn("gdrive-movies", cat_ids)
                    self.assertIn("gdrive-series", cat_ids)

                    rc = await ac.get("/catalog/movie/gdrive-movies.json")
                    self.assertEqual(rc.status_code, 200)
                    self.assertEqual(rc.json()["metas"][0]["id"], mov_id)

                    rme = await ac.get(f"/meta/series/{ep1_id}.json")
                    self.assertEqual(rme.status_code, 200)
                    vids = rme.json()["meta"]["videos"]
                    self.assertEqual([v["episode"] for v in vids], [1, 2])

                    rs = await ac.get(f"/stream/movie/{mov_id}.json")
                    self.assertEqual(rs.status_code, 200)
                    self.assertTrue(
                        rs.json()["streams"][0]["url"].startswith(f"{tunnel_base}/stream/gdrive/rclone/")
                    )

            asyncio.run(_run())
        finally:
            Config.GDRIVE_RCLONE_ENABLED = orig_enabled
            Config.GDRIVE_RCLONE_URL = orig_url
            Config.ADDON_URL = orig_addon_url
            Config.DEPLOYMENT_MODE = orig_dep
            Config.CF_TUNNEL_URL = orig_tunnel
            Config.CF_STREAM_MODE = orig_cf_mode
            Config.API_KEY = orig_api_key
            gdrive.gdrive_client.clear_cache()


if __name__ == "__main__":
    unittest.main()

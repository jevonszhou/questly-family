import json
from pathlib import Path
import re
import struct
import unittest

from app import create_app


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({"TESTING": True, "SECRET_KEY": "test", "PWA_ENABLED": True})
        self.addCleanup(self.app.extensions["mongo_client"].close)
        self.client = self.app.test_client()

    def test_guest_status_is_locked(self):
        result = self.client.get("/session/status")
        self.assertEqual(result.status_code, 401)
        self.assertEqual(result.json, {"locked": True})

    def test_public_worker_assets_and_manifest(self):
        static = Path(self.app.static_folder)
        manifest = json.loads((static / "manifest.webmanifest").read_text(encoding="utf8"))
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["id"], "/")
        for icon in manifest["icons"]:
            image = (static / icon["src"].removeprefix("/static/")).read_bytes()
            width, height = struct.unpack(">II", image[16:24])
            self.assertEqual(icon["sizes"], f"{width}x{height}")
        with self.client.get("/service-worker.js") as response:
            self.assertEqual(response.headers["Service-Worker-Allowed"], "/")
            self.assertIn("no-store", response.headers["Cache-Control"])
            source = response.get_data(as_text=True)
        assets = re.findall(r'"(/static/[^"]+)"', source)
        self.assertIn("/static/offline.html", assets)
        for asset in assets:
            with self.client.get(asset) as result:
                self.assertEqual(result.status_code, 200, asset)
                self.assertNotIn("Set-Cookie", result.headers)
        self.app.config["PWA_ENABLED"] = False
        with self.client.get("/service-worker.js") as retired:
            self.assertIn("registration.unregister()", retired.get_data(as_text=True))

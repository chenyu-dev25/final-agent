"""Exercise the composer's upload and preview URLs over loopback HTTP."""
import base64
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote

import server


class UploadPreviewTests(unittest.TestCase):
    def setUp(self):
        uploads = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(server, "UPLOADS_DIR", uploads))
        http = self.enterContext(server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler))
        threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(http.shutdown)
        self.client = HTTPConnection("127.0.0.1", http.server_port, timeout=3)
        self.addCleanup(self.client.close)

    def upload(self, name):
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"
        body = {"name": name, "mimeType": "image/png", "dataBase64": "data:image/png;base64," + png}
        self.client.request("POST", "/api/uploads", json.dumps(body), {"Content-Type": "application/json"})
        response = self.client.getresponse()
        self.assertEqual(response.status, 200)
        uploaded = json.load(response)
        self.assertTrue(uploaded["isImage"])
        return quote(uploaded["url"]), base64.b64decode(png)

    def test_browser_preview_preserves_uploaded_bytes(self):
        for name in ("sample.png", "现场 截图.png"):
            with self.subTest(name=name):
                path, png = self.upload(name)
                self.client.request("GET", path)
                response = self.client.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("Content-Type"), "image/png")
                self.assertEqual(response.read(), png)

    def test_nested_names_cannot_alias_an_upload(self):
        path, _ = self.upload("sample.png")
        for prefix in ("other/", "..%2F", "%5C"):
            with self.subTest(prefix=prefix):
                self.client.request("GET", path.replace("/api/uploads/", "/api/uploads/" + prefix))
                response = self.client.getresponse()
                response.read()
                self.assertEqual(response.status, 404)

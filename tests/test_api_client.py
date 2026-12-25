import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

from gphotos_backup.api import AuthError, PhotosApiError, PhotosClient, RateLimitError


class FakeGoogleHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, content_type, body, extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        server = self.server
        server.get_paths.append(self.path)
        if self.path == "/":
            if server.login_page:
                self._send(200, "text/html", "<html><body>Sign in to Google</body></html>")
                return
            data = {
                "SNlM0e": "csrf-token",
                "FdrFJe": "-123",
                "cfb2h": "boq_test",
                "Im6cmf": "/_/PhotosUi",
                "oPEP7c": "me@example.com",
            }
            html = (
                '<html><head><script data-id="_gd">window.WIZ_global_data = '
                + json.dumps(data)
                + ";</script></head><body>Photos</body></html>"
            )
            self._send(200, "text/html; charset=utf-8", html)
        elif self.path == "/media/photo":
            self._send(
                200, "image/jpeg", b"photo-original-bytes", {"Content-Disposition": 'attachment; filename="IMG_1.jpg"'}
            )
        elif self.path == "/media/html":
            self._send(200, "text/html", "<html>Sign in</html>")
        elif self.path == "/media/json":
            self._send(200, "application/json", '{"error": "quota"}')
        elif self.path == "/media/503":
            self._send(503, "text/plain", "unavailable")
        else:
            self._send(404, "text/plain", "not found")

    def do_POST(self):
        server = self.server
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        form = parse_qs(body)
        query = parse_qs(urlparse(self.path).query)
        server.posts.append({"path": self.path, "query": query, "form": form})
        if server.fail_rpc_once:
            server.fail_rpc_once -= 1
            self._send(503, "text/plain", "try again")
            return
        if server.rpc_html:
            self._send(200, "text/html", "<html>Sign in - Google Accounts</html>")
            return
        rpcid = (query.get("rpcids") or [""])[0]
        if rpcid not in server.rpc_payloads:
            self._send(200, "application/json", ')]}\'\n\n[["wrb.fr","%s",null,null,null,null,"generic"]]\n' % rpcid)
            return
        envelope = [["wrb.fr", rpcid, json.dumps(server.rpc_payloads[rpcid]), None, None, None, "generic"]]
        response_body = ")]}'\n\n42\n" + json.dumps(envelope) + "\n"
        self._send(200, "application/json; charset=utf-8", response_body)


class PhotosClientTransportTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGoogleHandler)
        self.server.get_paths = []
        self.server.posts = []
        self.server.login_page = False
        self.server.rpc_html = False
        self.server.fail_rpc_once = 0
        self.server.rpc_payloads = {}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def _client(self, **kwargs):
        options = dict(delay=0, jitter=0, retry_base=0, max_retries=1, timeout=5, base_url=self.base_url)
        options.update(kwargs)
        return PhotosClient([], **options)

    def test_bootstrap_rpc_envelope_pagination_and_retry(self):
        item = [
            "KEY1",
            ["https://thumb", 4000, 3000],
            1700000000000,
            "dedup",
            0,
            1700000005000,
            None,
            None,
            None,
            {"76647426": [5000]},
        ]
        self.server.rpc_payloads["lcxiM"] = [[item], "PAGE-2", 1700000000000]
        self.server.fail_rpc_once = 1
        client = self._client()
        self.assertEqual(client.whoami(), "me@example.com")
        pages = list(client.iter_library(source=3, max_pages=1))
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0].items[0].media_key, "KEY1")
        self.assertTrue(pages[0].items[0].is_video)
        self.assertEqual(pages[0].next_page_id, "PAGE-2")

        # One failed POST (503) was retried.
        self.assertEqual(len(self.server.posts), 2)
        last = self.server.posts[-1]
        self.assertEqual(urlparse(last["path"]).path, "/_/PhotosUi/data/batchexecute")
        self.assertEqual(last["query"]["rpcids"], ["lcxiM"])
        self.assertEqual(last["query"]["source-path"], ["/"])
        self.assertEqual(last["query"]["f.sid"], ["-123"])
        self.assertEqual(last["query"]["bl"], ["boq_test"])
        self.assertEqual(last["query"]["rt"], ["c"])
        self.assertEqual(last["form"]["at"], ["csrf-token"])
        outer = json.loads(last["form"]["f.req"][0])
        self.assertEqual(outer[0][0][0], "lcxiM")
        self.assertIsNone(outer[0][0][2])
        inner = json.loads(outer[0][0][1])
        self.assertEqual(inner, [None, None, 500, None, 1, 3])

    def test_album_and_batch_rpc_shapes(self):
        album_meta = [None, "Trip: 2024", [None, None, None, None, 111, 222, 333, None, None, 999], 5, True, "AUTH"]
        album_row = [
            "ALB1",
            ["https://cover"],
            None,
            None,
            None,
            None,
            ["ACTOR"],
            None,
            None,
            None,
            None,
            {"72930366": album_meta},
        ]
        self.server.rpc_payloads["Z5xsfc"] = [[album_row], None]
        rows = [["K1", [None, None, "desc", "IMG_1.JPG", None, None, 1700000000000, 0, 1700000001000, 123]]]
        self.server.rpc_payloads["EWgK9e"] = [[None, rows]]
        client = self._client()
        albums = list(client.iter_albums())
        self.assertEqual(albums[0].albums[0].title, "Trip: 2024")
        self.assertEqual(albums[0].albums[0].auth_key, "AUTH")
        infos = client.get_batch_media_info(["K1"])
        self.assertEqual(infos[0].filename, "IMG_1.JPG")
        self.assertEqual(infos[0].size_bytes, 123)
        first = self.server.posts[0]
        self.assertEqual(json.loads(first["form"]["f.req"][0])[0][0][0], "Z5xsfc")
        second = self.server.posts[1]
        self.assertEqual(json.loads(second["form"]["f.req"][0])[0][0][0], "EWgK9e")

    def test_login_page_and_html_rpc_raise_auth_error(self):
        self.server.login_page = True
        with self.assertRaises(AuthError):
            self._client()
        self.server.login_page = False
        self.server.rpc_html = True
        client = self._client()
        with self.assertRaises(AuthError):
            client.rpc("Z5xsfc", [None, None, None, None, 1, None, None, 100, [2], 5])

    def test_rpc_error_envelope_raises_api_error(self):
        client = self._client()
        with self.assertRaises(PhotosApiError):
            client.rpc("NOT_IN_FAKE", [])
        self.assertEqual(self.server.posts[-1]["query"]["rpcids"], ["NOT_IN_FAKE"])

    def test_original_download_stream_and_content_type_checks(self):
        client = self._client()
        tmp = Path(self.tmp.name) / "download.part"
        headers = client.fetch_original(self.base_url + "/media/photo", str(tmp))
        self.assertEqual(tmp.read_bytes(), b"photo-original-bytes")
        self.assertIn("IMG_1.jpg", headers["content-disposition"])
        self.assertEqual(headers["content-type"], "image/jpeg")
        tmp.unlink()
        with self.assertRaises(AuthError):
            client.fetch_original(self.base_url + "/media/html", str(tmp))
        self.assertFalse(tmp.exists())
        with self.assertRaises(PhotosApiError) as ctx:
            client.fetch_original(self.base_url + "/media/json", str(tmp))
        self.assertIn("refusing to save", str(ctx.exception))
        self.assertFalse(tmp.exists())
        with self.assertRaises(PhotosApiError):
            client.fetch_original(self.base_url + "/media/503", str(tmp))
        self.assertFalse(tmp.exists())

    def test_rate_limit_raises_rate_limit_error(self):
        # 429 is handled separately from 5xx. Stand up a tiny handler by monkeypatching _request's session.
        client = self._client(max_retries=0)
        calls = []

        class Response:
            status_code = 429
            headers = {"Retry-After": "0"}

            def close(self):
                calls.append("closed")

        old_request = client.session.request
        client.session.request = lambda *a, **k: Response()
        try:
            with self.assertRaises(RateLimitError):
                client.fetch_original("https://example.invalid/x", str(Path(self.tmp.name) / "x.part"))
        finally:
            client.session.request = old_request

    def test_cookies_are_scoped_to_google_domains(self):
        cookies = [
            {"name": "SID", "value": "secret", "domain": ".google.com", "path": "/"},
            {"name": "HOSTONLY", "value": "photos", "domain": "photos.google.com", "path": "/"},
            {"name": "OTHER", "value": "nope", "domain": "example.com", "path": "/"},
        ]
        client = PhotosClient(
            cookies,
            bootstrap=False,
            delay=0,
            jitter=0,
            global_data={"SNlM0e": "x", "FdrFJe": "1", "cfb2h": "b", "Im6cmf": "/_/PhotosUi"},
        )
        photos_req = client.session.prepare_request(requests.Request("GET", "https://photos.google.com/"))
        cookie_header = photos_req.headers.get("Cookie", "")
        self.assertIn("SID=secret", cookie_header)
        self.assertIn("HOSTONLY=photos", cookie_header)
        self.assertNotIn("OTHER", cookie_header)
        other_req = client.session.prepare_request(requests.Request("GET", "https://example.com/"))
        self.assertNotIn("SID", other_req.headers.get("Cookie", ""))
        clone = client.clone()
        clone_req = clone.session.prepare_request(requests.Request("GET", "https://photos.google.com/"))
        self.assertIn("SID=secret", clone_req.headers.get("Cookie", ""))


if __name__ == "__main__":
    unittest.main()

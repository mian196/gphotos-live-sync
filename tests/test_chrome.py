import base64
import hashlib
import json
import os
import socketserver
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from gphotos_backup import chrome
from gphotos_backup.chrome import ChromeCDPError, cdp_call, find_chrome, has_google_session_cookies

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _recv_exact(sock, count):
    chunks = []
    while count > 0:
        chunk = sock.recv(count)
        if not chunk:
            raise EOFError("closed")
        chunks.append(chunk)
        count -= len(chunk)
    return b"".join(chunks)


def _recv_client_frame(sock):
    first, second = _recv_exact(sock, 2)
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
    mask = _recv_exact(sock, 4)
    payload = _recv_exact(sock, length) if length else b""
    payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return first & 0x0F, payload


def _send_text(sock, text):
    payload = text.encode("utf-8")
    header = bytearray([0x81])
    if len(payload) < 126:
        header.append(len(payload))
    elif len(payload) < 65536:
        header.append(126)
        header.extend(struct.pack("!H", len(payload)))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", len(payload)))
    sock.sendall(bytes(header) + payload)


class FakeCDPHandler(socketserver.BaseRequestHandler):
    def handle(self):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            data += chunk
        headers = {}
        for line in data.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        key = headers.get("sec-websocket-key", "")
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        self.request.sendall(response.encode("ascii"))
        opcode, payload = _recv_client_frame(self.request)
        message = json.loads(payload.decode("utf-8"))
        self.server.frames.append((opcode, message))
        if self.server.mode == "error":
            body = {"id": message.get("id"), "error": {"code": -32601, "message": "test failure"}}
        else:
            body = {
                "id": message.get("id"),
                "result": {"cookies": [{"name": "SID", "value": "v" * 300, "domain": ".google.com", "path": "/"}]},
            }
        _send_text(self.request, json.dumps(body))


class CDPWebSocketTests(unittest.TestCase):
    def setUp(self):
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), FakeCDPHandler)
        self.server.daemon_threads = True
        self.server.frames = []
        self.server.mode = "ok"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.ws_url = f"ws://127.0.0.1:{self.server.server_address[1]}/devtools/browser/test"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_cdp_call_sends_masked_command_and_reads_extended_cookie_frame(self):
        result = cdp_call(self.ws_url, "Storage.getCookies")
        self.assertEqual(result["cookies"][0]["value"], "v" * 300)
        self.assertEqual(len(self.server.frames), 1)
        opcode, message = self.server.frames[0]
        self.assertEqual(opcode, 1)
        self.assertEqual(message["method"], "Storage.getCookies")
        self.assertEqual(message["id"], 1)

    def test_cdp_error_raises_clear_error(self):
        self.server.mode = "error"
        with self.assertRaises(ChromeCDPError) as ctx:
            cdp_call(self.ws_url, "Storage.getCookies")
        self.assertIn("test failure", str(ctx.exception))


class ChromeHelperTests(unittest.TestCase):
    def test_session_cookie_detection(self):
        self.assertTrue(has_google_session_cookies([{"name": "SID", "value": "x", "domain": ".google.com"}]))
        self.assertTrue(has_google_session_cookies([{"name": "__Secure-1PSID", "value": "x", "domain": ".google.com"}]))
        self.assertFalse(has_google_session_cookies([{"name": "NID", "value": "x", "domain": ".google.com"}]))
        self.assertFalse(has_google_session_cookies([{"name": "SID", "value": "x", "domain": "example.com"}]))
        self.assertFalse(has_google_session_cookies([{"name": "SID", "value": "", "domain": ".google.com"}]))

    def test_find_chrome_uses_environment_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "chrome.exe"
            exe.write_bytes(b"fake")
            with mock.patch.dict(os.environ, {"GPB_CHROME_PATH": str(exe)}):
                self.assertEqual(find_chrome(), exe)

    def test_launch_waits_for_port_after_launcher_process_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "chrome.exe"
            exe.write_bytes(b"fake")
            profile = Path(tmp) / "profile"
            fake_process = mock.Mock()
            fake_process.poll.return_value = 0
            fake_process.returncode = 0
            reads = {"count": 0}

            def fake_read_port(_profile):
                reads["count"] += 1
                if reads["count"] >= 2:
                    return 9333, "/devtools/browser/test"
                return None

            version = {
                "Browser": "Chrome/159.0.0.0",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/test",
            }
            with (
                mock.patch.object(chrome.subprocess, "Popen", return_value=fake_process),
                mock.patch.object(chrome, "_read_port_file", side_effect=fake_read_port),
                mock.patch.object(chrome, "_http_json", return_value=version),
                mock.patch.object(chrome.time, "sleep"),
            ):
                launched = chrome.NormalChrome.launch(profile, chrome_path=exe)
                running = launched.is_running()
            self.assertEqual(launched.port, 9333)
            self.assertEqual(launched.version, "159.0.0.0")
            self.assertTrue(running)

    def test_find_chrome_returns_none_for_missing_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.dict(os.environ, {"GPB_CHROME_PATH": str(Path(tmp) / "missing")}),
                mock.patch.object(chrome.shutil, "which", return_value=None),
                mock.patch.object(chrome.sys, "platform", "linux"),
            ):
                # On Linux/macOS the fixed candidate paths do not exist in a temp environment.
                self.assertIsNone(find_chrome())


if __name__ == "__main__":
    unittest.main()

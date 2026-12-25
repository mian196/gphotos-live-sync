"""Start installed Google Chrome as a normal process and read cookies through a localhost CDP port.

The user drives the browser window. This module does not automate the sign-in page. Chrome is
started with a dedicated ``--user-data-dir`` and ``--remote-debugging-port=0``; Chrome decrypts
its own cookies (including DPAPI/app-bound cookies on Windows), and we read them with the CDP
``Storage.getCookies`` command. The browser-level WebSocket client below is intentionally small
and uses only the standard library.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import logging
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_FRAME_BYTES = 64 * 1024 * 1024

log = logging.getLogger("gphotos_backup.chrome")


class ChromeUnavailable(RuntimeError):
    """Installed Chrome could not be started or did not open a localhost CDP port."""


class ChromeProfileBusy(ChromeUnavailable):
    """Another browser process already has the backup profile open with a live debug port."""


class ChromeCDPError(RuntimeError):
    """A CDP WebSocket command failed."""


def find_chrome() -> Path | None:
    """Return the installed Google Chrome executable, or None."""
    candidates: list[Path] = []
    override = os.environ.get("GPB_CHROME_PATH", "").strip().strip('"')
    if override:
        candidates.append(Path(os.path.expandvars(override)).expanduser())
    if sys.platform == "win32":
        for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_name)
            if base:
                candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
    elif sys.platform == "darwin":
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ]
        )
    else:
        for name in ("google-chrome", "google-chrome-stable", "chrome"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _http_json(port: int, path: str = "/json/version", timeout: float = 2.0) -> dict | None:
    connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            return None
        data = response.read()
        parsed = json.loads(data.decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        connection.close()


def _read_exact(stream, length: int) -> bytes:
    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise ChromeCDPError("the DevTools WebSocket closed unexpectedly")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _recv_message(stream, sock: socket.socket) -> str:
    fragments: list[bytes] = []
    while True:
        head = _read_exact(stream, 2)
        first, second = head[0], head[1]
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", _read_exact(stream, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _read_exact(stream, 8))[0]
        if length > _MAX_FRAME_BYTES:
            raise ChromeCDPError("DevTools sent an oversized WebSocket frame")
        mask = _read_exact(stream, 4) if masked else b""
        payload = _read_exact(stream, length) if length else b""
        if masked:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        if opcode == 0x8:
            raise ChromeCDPError("the DevTools WebSocket closed")
        if opcode == 0x9:
            _send_frame(sock, 0xA, payload)  # ping -> pong
            continue
        if opcode == 0xA:
            continue
        if opcode in (0x1, 0x2):
            fragments = [payload]
        elif opcode == 0x0:
            fragments.append(payload)
        else:
            raise ChromeCDPError(f"unexpected WebSocket opcode {opcode}")
        if fin:
            return b"".join(fragments).decode("utf-8", errors="replace")


def cdp_call(
    ws_url: str,
    method: str,
    params: dict | None = None,
    *,
    timeout: float = 10.0,
    message_id: int = 1,
    expect_response: bool = True,
) -> dict:
    """Send one CDP command over a fresh localhost WebSocket and return its result."""
    parsed = urllib.parse.urlsplit(ws_url)
    if parsed.scheme != "ws" or not parsed.hostname:
        raise ChromeCDPError(f"unsupported DevTools WebSocket URL: {ws_url}")
    port = parsed.port or 80
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    host_header = parsed.hostname if parsed.port is None else f"{parsed.hostname}:{port}"
    try:
        sock = socket.create_connection((parsed.hostname, port), timeout=timeout)
    except OSError as exc:
        raise ChromeCDPError(f"could not connect to Chrome DevTools on localhost: {exc}") from exc
    sock.settimeout(timeout)
    stream = sock.makefile("rb")
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(request.encode("ascii"))
        status_line = stream.readline()
        if b" 101 " not in status_line:
            raise ChromeCDPError(f"DevTools WebSocket handshake failed ({status_line.decode('latin-1').strip()})")
        expected_accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
        accept = ""
        while True:
            line = stream.readline()
            if not line or line in (b"\r\n", b"\n"):
                break
            name, _, value = line.decode("latin-1").partition(":")
            if name.strip().lower() == "sec-websocket-accept":
                accept = value.strip()
        if accept != expected_accept:
            raise ChromeCDPError("DevTools WebSocket handshake returned an invalid accept key")
        payload = {"id": message_id, "method": method}
        if params:
            payload["params"] = params
        _send_frame(sock, 0x1, json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        if not expect_response:
            return {}
        while True:
            message = json.loads(_recv_message(stream, sock))
            if not isinstance(message, dict):
                continue
            if message.get("id") != message_id:
                # The browser endpoint can send events; ignore them until our reply arrives.
                continue
            if "error" in message:
                error = message.get("error") or {}
                raise ChromeCDPError(str(error.get("message") or error))
            result = message.get("result")
            return result if isinstance(result, dict) else {}
    except ChromeCDPError:
        raise
    except (OSError, ValueError) as exc:
        raise ChromeCDPError(f"DevTools WebSocket error: {exc}") from exc
    finally:
        try:
            stream.close()
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


def _read_port_file(profile_dir: Path) -> tuple[int, str] | None:
    try:
        lines = (profile_dir / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if len(lines) < 2:
        return None
    try:
        port = int(lines[0].strip())
    except ValueError:
        return None
    ws_path = lines[1].strip()
    if not port or not ws_path:
        return None
    return port, ws_path


class NormalChrome:
    """A normal Chrome process using the backup profile, with a localhost DevTools port."""

    def __init__(self, *, process: subprocess.Popen, profile_dir: Path, port: int, ws_url: str, version: str):
        self.process = process
        self.profile_dir = Path(profile_dir)
        self.port = port
        self.ws_url = ws_url
        self.version = version
        self._closed = False

    @classmethod
    def launch(
        cls,
        profile_dir: Path,
        *,
        url: str = "about:blank",
        chrome_path: Path | None = None,
        startup_timeout: float = 30.0,
    ) -> "NormalChrome":
        """Open Chrome as a normal window. Raise ChromeUnavailable if it cannot start or open CDP."""
        profile_dir = Path(profile_dir)
        executable = Path(chrome_path) if chrome_path else find_chrome()
        if executable is None or not executable.is_file():
            raise ChromeUnavailable("Google Chrome was not found")
        profile_dir.mkdir(parents=True, exist_ok=True)
        port_file = profile_dir / "DevToolsActivePort"

        # If a previous run crashed, the port file can be stale. If it is live, another browser
        # owns this profile and we must not launch a second process against it.
        existing = _read_port_file(profile_dir)
        if existing is not None:
            existing_version = _http_json(existing[0])
            if existing_version is not None:
                raise ChromeProfileBusy(
                    "The backup browser profile is already open in another Chrome window with a live "
                    "local debugging port. Close that window first."
                )
        try:
            port_file.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise ChromeUnavailable(f"Could not reset the backup profile's DevTools port file: {exc}") from exc

        args = [
            str(executable),
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--remote-debugging-port=0",
            "--remote-allow-origins=*",
            url,
        ]
        try:
            process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ChromeUnavailable(f"Could not start Google Chrome: {exc}") from exc

        deadline = time.monotonic() + max(1.0, float(startup_timeout))
        last_port: int | None = None
        exited_at: float | None = None
        exit_grace = min(8.0, max(1.0, float(startup_timeout)))
        while time.monotonic() < deadline:
            info = _read_port_file(profile_dir)
            if info is not None:
                port, ws_path = info
                last_port = port
                version_info = _http_json(port)
                if version_info is not None:
                    browser = str(version_info.get("Browser") or "").strip()
                    version = browser.split("/", 1)[1] if "/" in browser else (browser or "unknown")
                    ws_url = str(version_info.get("webSocketDebuggerUrl") or f"ws://127.0.0.1:{port}{ws_path}")
                    return cls(process=process, profile_dir=profile_dir, port=port, ws_url=ws_url, version=version)
            if process.poll() is not None:
                # Chrome can exit at once and keep running in a new process: when it starts from an
                # elevated console it relaunches itself without admin rights, and it hands off to an
                # existing process for the same user-data-dir. The new process still writes the port
                # file, so keep checking for a short time before we report a problem.
                if exited_at is None:
                    exited_at = time.monotonic()
                elif time.monotonic() - exited_at >= exit_grace:
                    break
            time.sleep(0.15)

        _terminate_process(process)
        if exited_at is not None:
            code = process.returncode
            raise ChromeProfileBusy(
                f"Chrome exited before it opened the backup profile (exit code {code}). Another Chrome window "
                "may already use this profile, or Chrome failed to start."
            )
        detail = f" (last port: {last_port})" if last_port else ""
        raise ChromeUnavailable(
            f"Chrome did not open a localhost debugging port within {startup_timeout:.0f} seconds{detail}."
        )

    def is_running(self) -> bool:
        if self._closed:
            return False
        if self.process.poll() is None:
            return True
        # Chrome may have handed off to a new process, for example after an elevated start.
        return _http_json(self.port, timeout=1.0) is not None

    def cookies(self) -> list[dict]:
        """Read decrypted cookies from the live browser with CDP Storage.getCookies."""
        if not self.is_running():
            raise ChromeCDPError("Chrome is no longer running")
        result = cdp_call(self.ws_url, "Storage.getCookies", timeout=15.0)
        cookies = result.get("cookies")
        if not isinstance(cookies, list):
            raise ChromeCDPError("Storage.getCookies returned an unexpected result")
        return [cookie for cookie in cookies if isinstance(cookie, dict)]

    def close(self) -> None:
        """Close Chrome cleanly through CDP Browser.close, with a short forced cleanup fallback."""
        if self._closed:
            return
        self._closed = True
        running = self.process.poll() is None or _http_json(self.port, timeout=1.0) is not None
        if not running:
            return
        try:
            cdp_call(self.ws_url, "Browser.close", timeout=4.0, expect_response=False)
        except Exception as exc:
            log.warning("Could not ask Chrome to close through CDP: %s", exc)
        if self.process.poll() is None:
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                log.warning("Chrome did not close after the CDP close request; terminating it.")
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    try:
                        self.process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                return
        # Chrome may have handed off to a new process that we do not own. Wait for its port to close.
        stop_deadline = time.monotonic() + 10.0
        while time.monotonic() < stop_deadline:
            if _http_json(self.port, timeout=0.5) is None:
                return
            time.sleep(0.2)
        log.warning("Chrome is still running after the CDP close request.")


def _terminate_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def has_google_session_cookies(cookies: list[dict]) -> bool:
    """True if the list contains likely Google sign-in cookies for google.com hosts."""
    session_names = {
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
        "OSID",
        "__Secure-1PSID",
        "__Secure-3PSID",
        "__Secure-OSID",
        "__Secure-1PAPISID",
        "__Secure-3PAPISID",
    }
    for cookie in cookies:
        domain = str(cookie.get("domain") or "").lstrip(".").lower()
        name = str(cookie.get("name") or "")
        value = cookie.get("value")
        if value in (None, "") or not isinstance(value, str):
            continue
        if (domain == "google.com" or domain.endswith(".google.com")) and (name in session_names or "SID" in name):
            return True
    return False

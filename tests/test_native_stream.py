"""Unit & integration tests for OK-WW Native WeLink Protocol Mode (cgm-webrtc sidecar).

Designed to run in bare Python without requiring OpenCV, numpy, Playwright, or ok-script,
while also validating real numpy ndarray decoding whenever numpy is installed.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import socket
import socketserver
import struct
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    CloudPlaytimeExhaustedError,
    EXIT_NO_PLAYTIME,
    EXIT_OK,
    ServerMaintenanceError,
)
from plugins.headless_cloud.config_overlay import (
    PluginSettingsStore,
    build_headless_ok_config,
    encrypt_secret,
)
from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod
from plugins.headless_cloud.hooks import _handle_cloud_dom_disconnect, _is_cloud_web_lobby
from plugins.headless_cloud.native_stream import (
    CGMF_FORMAT_BGR24,
    CGMF_MAGIC,
    CgmSidecarClient,
    DEFAULT_KURO_APP_VERSION,
    DEFAULT_KURO_PLATFORM,
    DEFAULT_WELINK_CLIENT_VER,
    DEFAULT_WELINK_CODEC_H264,
    DEFAULT_WELINK_GAME_ID,
    DEFAULT_WELINK_TENANT_KEY,
    KURO_CODE_QUEUING,
    KuroCloudHttpClient,
    NativeRawFrame,
    NativeStreamCaptureMethod,
    NativeStreamInteraction,
    PROVIDER_TYPE_TENCENT_GAMEMATRIX,
    PROVIDER_TYPE_WELINK,
    UnsupportedNativeVendorError,
    load_persisted_sdk_login_info,
    parse_cgmf_frame,
    parse_kuro_wallet_quota,
)
from plugins.headless_cloud.runtime import HeadlessRuntime

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# ── Local mock cgm-webrtc HTTP + RFC 6455 WebSocket server ──


def _ws_encode_server_frame(opcode: int, payload: bytes) -> bytes:
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


def _ws_read_client_frame(sock: socket.socket) -> tuple[int, bytes] | None:
    def _read_exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    try:
        b1, b2 = _read_exact(2)
    except (EOFError, OSError):
        return None
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(8))[0]
    mask_key = _read_exact(4) if masked else b""
    payload = _read_exact(length) if length else b""
    if masked and mask_key:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return opcode, payload


class _MockSidecarServer:
    """In-process TCP HTTP + WebSocket mock implementing the exact cgm-webrtc contract."""

    def __init__(self, *, token: str = "secret-sidecar-token", width: int = 8, height: int = 4):
        self.token = token
        self.width = width
        self.height = height
        self.frame_seq = 1
        self.frame_bgr = bytes((i % 256) for i in range(width * height * 3))
        self.frame_jpg = b"\xff\xd8\xff\xe0MOCKJPEG\xff\xd9"
        self.protocols = ["welink", "mihoyo"]
        self.created_sessions: list[dict[str, Any]] = []
        self.inputs: list[dict[str, Any]] = []
        self.game_data: list[dict[str, Any]] = []
        self.deleted_sessions: list[str] = []
        self.events_to_push: list[dict[str, Any]] = []
        self.video_ws_enabled = True
        self.video_ws_requests = 0
        self.auth_failures = 0
        self.game_data_event = threading.Event()
        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None
        self.url: str = ""

    def start(self) -> "_MockSidecarServer":
        parent = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                sock: socket.socket = self.request
                sock.settimeout(5.0)
                buf = bytearray()
                while b"\r\n\r\n" not in buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        return
                    buf.extend(chunk)
                head_end = buf.index(b"\r\n\r\n")
                head_text = buf[:head_end].decode("iso-8859-1")
                body = bytearray(buf[head_end + 4 :])
                lines = head_text.split("\r\n")
                method, target, _ver = lines[0].split(" ", 2)
                headers: dict[str, str] = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

                content_len = int(headers.get("content-length") or 0)
                while len(body) < content_len:
                    chunk = sock.recv(content_len - len(body))
                    if not chunk:
                        break
                    body.extend(chunk)

                parsed = urllib.parse.urlsplit(target)
                path = parsed.path
                query = dict(urllib.parse.parse_qsl(parsed.query))

                if headers.get("upgrade", "").lower() == "websocket":
                    self._handle_ws(sock, path, query, headers)
                    return

                self._handle_http(sock, method.upper(), path, query, headers, bytes(body[:content_len]))

            def _check_auth(self, headers: dict[str, str], query: dict[str, str], *, allow_query: bool = False) -> bool:
                if not parent.token:
                    return True
                expected = f"Bearer {parent.token}"
                if headers.get("authorization") == expected:
                    return True
                if allow_query and query.get("token") == parent.token:
                    return True
                parent.auth_failures += 1
                return False

            def _send_http(
                self,
                sock: socket.socket,
                status: int,
                body: bytes = b"",
                *,
                content_type: str = "application/json",
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                reason = {200: "OK", 204: "No Content", 401: "Unauthorized", 404: "Not Found"}.get(status, "OK")
                lines = [
                    f"HTTP/1.1 {status} {reason}",
                    f"Content-Type: {content_type}",
                    f"Content-Length: {len(body)}",
                    "Connection: close",
                ]
                for k, v in (extra_headers or {}).items():
                    lines.append(f"{k}: {v}")
                lines.append("")
                lines.append("")
                sock.sendall("\r\n".join(lines).encode("utf-8") + body)

            def _handle_http(
                self,
                sock: socket.socket,
                method: str,
                path: str,
                query: dict[str, str],
                headers: dict[str, str],
                body: bytes,
            ) -> None:
                if method == "GET" and path == "/health":
                    payload = json.dumps(
                        {
                            "status": "ok",
                            "version": "test",
                            "protocols": parent.protocols,
                            "codecs": {"h264": True, "opus": True},
                        }
                    ).encode("utf-8")
                    self._send_http(sock, 200, payload)
                    return

                if not self._check_auth(headers, query):
                    self._send_http(sock, 401, b'{"error":"unauthorized"}')
                    return

                if method == "POST" and path == "/api/sessions":
                    req_obj = json.loads(body.decode("utf-8"))
                    sid = f"sess-{len(parent.created_sessions) + 1}"
                    parent.created_sessions.append(req_obj)
                    resp = {"session_id": sid, "protocol": req_obj.get("protocol", "welink"), "state": "streaming"}
                    self._send_http(sock, 200, json.dumps(resp).encode("utf-8"))
                    return

                parts = [p for p in path.split("/") if p]
                if len(parts) >= 3 and parts[0] == "api" and parts[1] == "sessions":
                    sid = parts[2]
                    sub = parts[3] if len(parts) > 3 else ""
                    if method == "DELETE" and not sub:
                        parent.deleted_sessions.append(sid)
                        self._send_http(sock, 200, b'{"deleted":true}')
                        return
                    if method == "GET" and sub == "status":
                        resp = {
                            "session_id": sid,
                            "state": "streaming",
                            "width": parent.width,
                            "height": parent.height,
                            "frame_seq": parent.frame_seq,
                        }
                        self._send_http(sock, 200, json.dumps(resp).encode("utf-8"))
                        return
                    if method == "GET" and sub == "frame.bgr":
                        parent.frame_seq += 1
                        self._send_http(
                            sock,
                            200,
                            parent.frame_bgr,
                            content_type="application/octet-stream",
                            extra_headers={
                                "X-Frame-Width": str(parent.width),
                                "X-Frame-Height": str(parent.height),
                                "X-Frame-Seq": str(parent.frame_seq),
                            },
                        )
                        return
                    if method == "GET" and sub == "frame.jpg":
                        self._send_http(sock, 200, parent.frame_jpg, content_type="image/jpeg")
                        return
                    if method == "POST" and sub == "input":
                        parent.inputs.append(json.loads(body.decode("utf-8")))
                        self._send_http(sock, 200, b'{"ok":true}')
                        return
                    if method == "POST" and sub == "game_data":
                        parent.game_data.append(json.loads(body.decode("utf-8")))
                        self._send_http(sock, 200, b'{"ok":true}')
                        parent.game_data_event.set()
                        return

                self._send_http(sock, 404, b'{"error":"not found"}')

            def _handle_ws(
                self,
                sock: socket.socket,
                path: str,
                query: dict[str, str],
                headers: dict[str, str],
            ) -> None:
                if not self._check_auth(headers, query, allow_query=True):
                    self._send_http(sock, 401, b'{"error":"unauthorized"}')
                    return
                if path.endswith("/video") and not parent.video_ws_enabled:
                    self._send_http(sock, 404, b'{"error":"video ws disabled"}')
                    return

                ws_key = headers.get("sec-websocket-key", "")
                accept = base64.b64encode(hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
                handshake = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                )
                sock.sendall(handshake.encode("ascii"))

                if path.endswith("/events"):
                    for evt in list(parent.events_to_push):
                        sock.sendall(_ws_encode_server_frame(0x1, json.dumps(evt).encode("utf-8")))
                    # Keep socket open briefly until client closes
                    sock.settimeout(0.5)
                    end_at = time.monotonic() + 3.0
                    while time.monotonic() < end_at:
                        try:
                            frame = _ws_read_client_frame(sock)
                            if frame is None or frame[0] == 0x8:
                                break
                        except socket.timeout:
                            continue
                    return

                if path.endswith("/video"):
                    sock.settimeout(2.0)
                    while True:
                        try:
                            frame = _ws_read_client_frame(sock)
                        except socket.timeout:
                            break
                        if frame is None or frame[0] == 0x8:
                            break
                        opcode, payload = frame
                        if opcode == 0x1 and b"REQ" in payload:
                            parent.video_ws_requests += 1
                            parent.frame_seq += 1
                            cgmf = (
                                CGMF_MAGIC
                                + struct.pack("<IIII", parent.width, parent.height, parent.frame_seq, CGMF_FORMAT_BGR24)
                                + parent.frame_bgr
                            )
                            sock.sendall(_ws_encode_server_frame(0x2, cgmf))

        class _ReusableServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _ReusableServer(("127.0.0.1", 0), _Handler)
        host, port = self._server.server_address
        self.url = f"http://{host}:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


# ── Helpers for mocking Kuro Cloud HTTP control plane ──


def _make_fake_kuro_transport(routes: dict[tuple[str, str], Any]) -> tuple[Any, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    def _transport(
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urllib.parse.urlsplit(url)
        key = (method.upper(), parsed.path)
        parsed_body: Any = None
        if body:
            try:
                parsed_body = json.loads(body.decode("utf-8"))
            except Exception:
                parsed_body = body.decode("utf-8", errors="replace")
        calls.append(
            {
                "method": method.upper(),
                "url": url,
                "path": parsed.path,
                "query": dict(urllib.parse.parse_qsl(parsed.query)),
                "headers": dict(headers or {}),
                "body": parsed_body,
            }
        )
        handler = routes.get(key)
        if handler is None:
            return 404, {}, b'{"code":404,"msg":"not found"}'
        result = handler(calls[-1]) if callable(handler) else handler
        if isinstance(result, tuple):
            status, payload = result
        else:
            status, payload = 200, result
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return status, {"content-type": "application/json"}, raw

    return _transport, calls


def _snappy_compress_literal_only(raw: bytes) -> bytes:
    """Encode ``raw`` as a valid Snappy stream using literal runs (for LevelDB ``.ldb`` tests)."""
    def _varint(v: int) -> bytes:
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            if v:
                out.append(b | 0x80)
            else:
                out.append(b)
                return bytes(out)

    out = bytearray(_varint(len(raw)))
    pos = 0
    while pos < len(raw):
        chunk = raw[pos : pos + 60]
        out.append(((len(chunk) - 1) << 2) | 0x00)
        out.extend(chunk)
        pos += len(chunk)
    return bytes(out)


def _build_minimal_leveldb_sstable(data_block_raw: bytes, *, snappy: bool = True) -> bytes:
    """Build a minimal valid LevelDB SSTable (``.ldb``) containing one data block."""
    def _varint(v: int) -> bytes:
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            if v:
                out.append(b | 0x80)
            else:
                out.append(b)
                return bytes(out)

    payload = _snappy_compress_literal_only(data_block_raw) if snappy else data_block_raw
    comp_type = b"\x01" if snappy else b"\x00"
    data_off = 0
    data_sz = len(payload)
    buf = bytearray(payload + comp_type + b"\x00\x00\x00\x00")

    # Metaindex block (empty: 1 restart at 0)
    meta_off = len(buf)
    meta_raw = struct.pack("<II", 0, 1)
    buf.extend(meta_raw + b"\x00" + b"\x00\x00\x00\x00")

    # Index block with single entry pointing to data block
    val_handle = _varint(data_off) + _varint(data_sz)
    key_bytes = b"k"
    idx_entry = _varint(0) + _varint(len(key_bytes)) + _varint(len(val_handle)) + key_bytes + val_handle
    idx_raw = idx_entry + struct.pack("<II", 0, 1)
    idx_off = len(buf)
    buf.extend(idx_raw + b"\x00" + b"\x00\x00\x00\x00")

    footer_handles = _varint(meta_off) + _varint(len(meta_raw)) + _varint(idx_off) + _varint(len(idx_raw))
    footer = footer_handles.ljust(40, b"\x00") + b"\x57\xfb\x80\x8b\x24\x75\x47\xdb"
    buf.extend(footer)
    return bytes(buf)


def _write_encrypted_kuro_session(
    configs_dir: Path,
    account_tag: str,
    sdk_login_info: dict[str, Any],
) -> Path:
    sessions_dir = configs_dir / "cloud_sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    key_path = configs_dir / ".headless_cloud.key"
    storage_state = {
        "cookies": [],
        "origins": [
            {
                "origin": "https://mc.kurogames.com",
                "localStorage": [
                    {
                        "name": "useMcCloudGameAppStore",
                        "value": json.dumps({"sdkLoginInfo": sdk_login_info}, ensure_ascii=False),
                    }
                ],
            }
        ],
    }
    out = sessions_dir / f"{account_tag}.enc"
    out.write_text(encrypt_secret(json.dumps(storage_state, ensure_ascii=False), key_path=key_path), encoding="utf-8")
    return out


# ── 1. Config overlay tests ──


def test_config_overlay_transport_mode_defaults_and_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in (
        "OKWW_TRANSPORT_MODE",
        "CGM_TRANSPORT_MODE",
        "OKWW_NATIVE_SIDECAR_URL",
        "CGM_NATIVE_SIDECAR_URL",
        "OKWW_NATIVE_SIDECAR_TOKEN",
        "CGM_NATIVE_SIDECAR_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)

    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    cfg = store.get()
    assert cfg["cloud"]["transport_mode"] == "browser"
    assert cfg["cloud"]["native_sidecar_url"] == ""
    assert cfg["cloud"]["native_sidecar_token"] == ""

    # CGM_* env overrides work
    monkeypatch.setenv("CGM_TRANSPORT_MODE", "native")
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_URL", "http://127.0.0.1:9225")
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_TOKEN", "cgm-tok-123456789")
    store.load()
    cfg = store.get()
    assert cfg["cloud"]["transport_mode"] == "native"
    assert cfg["cloud"]["native_sidecar_url"] == "http://127.0.0.1:9225"
    assert cfg["cloud"]["native_sidecar_token"] == "cgm-tok-123456789"

    # Public settings mask token
    pub = store.get_public()
    assert pub["cloud"]["native_sidecar_token_set"] is True
    assert "****" in pub["cloud"]["native_sidecar_token"]

    # OKWW_TRANSPORT_MODE takes precedence over CGM_TRANSPORT_MODE
    monkeypatch.setenv("OKWW_TRANSPORT_MODE", "browser")
    store.load()
    assert store.get()["cloud"]["transport_mode"] == "browser"

    # Invalid value falls back safely to browser
    monkeypatch.setenv("OKWW_TRANSPORT_MODE", "unsupported-mode")
    store.load()
    assert store.get()["cloud"]["transport_mode"] == "browser"

    # Env-overridden fields are not persisted on update()
    store.update({"cloud": {"transport_mode": "native", "native_sidecar_url": "http://127.0.0.1:9999"}})
    persisted = json.loads((tmp_path / "headless_cloud.json").read_text(encoding="utf-8"))
    assert persisted["cloud"]["transport_mode"] == "browser"
    assert persisted["cloud"]["native_sidecar_url"] == ""

    # build_headless_ok_config forwards native fields cleanly
    monkeypatch.setenv("OKWW_TRANSPORT_MODE", "native")
    store.load()
    ok_cfg = build_headless_ok_config({"browser": {"url": "https://mc.kurogames.com/cloud/#/"}}, store.get())
    assert ok_cfg["browser"]["transport_mode"] == "native"
    assert ok_cfg["browser"]["native_sidecar_url"] == "http://127.0.0.1:9225"
    assert ok_cfg["browser"]["native_sidecar_token"] == "cgm-tok-123456789"


def test_load_persisted_sdk_login_info_enc_and_leveldb(tmp_path: Path):
    configs_dir = tmp_path / "configs"
    expected = {"cuid": "cuid-1001", "token": "sdk-tok-xyz", "username": "rover_user"}
    _write_encrypted_kuro_session(configs_dir, "acc1", expected)

    loaded = load_persisted_sdk_login_info(
        "acc1",
        sessions_dir=configs_dir / "cloud_sessions",
        key_path=configs_dir / ".headless_cloud.key",
    )
    assert loaded is not None
    assert loaded["cuid"] == "cuid-1001"
    assert loaded["token"] == "sdk-tok-xyz"
    assert loaded["username"] == "rover_user"

    # LevelDB fallback when .enc is absent (ASCII WAL .log)
    profile_root = tmp_path / "profiles"
    ldb_dir = profile_root / "acc2" / "Default" / "Local Storage" / "leveldb"
    ldb_dir.mkdir(parents=True, exist_ok=True)
    raw_blob = b'\x00\x01useMcCloudGameAppStore{"sdkLoginInfo":{"cuid":"cuid-2002","token":"tok-2","username":"u2"}}\x00'
    (ldb_dir / "000003.log").write_bytes(raw_blob)

    loaded2 = load_persisted_sdk_login_info(
        "acc2",
        sessions_dir=configs_dir / "cloud_sessions",
        key_path=configs_dir / ".headless_cloud.key",
        profile_root=profile_root,
    )
    assert loaded2 is not None
    assert loaded2["cuid"] == "cuid-2002"
    assert loaded2["token"] == "tok-2"
    assert loaded2["username"] == "u2"

    # Snappy-compressed .ldb SSTable + UTF-16LE value with Chinese username + persisted useMcCloudGameDid
    ldb_dir3 = profile_root / "acc3" / "Default" / "Local Storage" / "leveldb"
    ldb_dir3.mkdir(parents=True, exist_ok=True)
    store_json = json.dumps(
        {"sdkLoginInfo": {"cuid": "cuid-cn-3003", "token": "tok-cn-3", "username": "漂泊者鸣潮"}},
        ensure_ascii=False,
    )
    u16_entry = (
        b"_https://mc.kurogames.com\x00\x01useMcCloudGameAppStore\x00"
        + store_json.encode("utf-16le")
        + b"\x00\x01useMcCloudGameDid\x010193aabb-ccdd-7eee-8fff-112233445566"
    )
    (ldb_dir3 / "000007.ldb").write_bytes(_build_minimal_leveldb_sstable(u16_entry, snappy=True))

    loaded3 = load_persisted_sdk_login_info(
        "acc3",
        sessions_dir=configs_dir / "cloud_sessions",
        key_path=configs_dir / ".headless_cloud.key",
        profile_root=profile_root,
    )
    assert loaded3 is not None
    assert loaded3["cuid"] == "cuid-cn-3003"
    assert loaded3["token"] == "tok-cn-3"
    assert loaded3["username"] == "漂泊者鸣潮"
    assert loaded3["device_id"] == "0193aabb-ccdd-7eee-8fff-112233445566"


def test_export_storage_state_merges_live_page_local_storage(tmp_path: Path):
    """Verify HeadlessBrowserCaptureMethod.export_storage_state() merges live localStorage over CDP."""
    cap = HeadlessBrowserCaptureMethod({"resolution": (1280, 720), "profile_root": str(tmp_path)}, exit_event=None)
    try:
        class _FakeBrowser:
            async def storage_state(self) -> dict[str, Any]:
                # Playwright over CDP commonly omits origins/localStorage
                return {"cookies": [{"name": "sid", "value": "1"}], "origins": []}

        class _FakePage:
            def is_closed(self) -> bool:
                return False

            async def evaluate(self, _script: str) -> dict[str, Any]:
                return {
                    "origin": "https://mc.kurogames.com",
                    "items": {
                        "useMcCloudGameAppStore": json.dumps(
                            {"sdkLoginInfo": {"cuid": "cuid-cdp-1", "token": "tok-cdp-1", "username": "鸣潮玩家"}},
                            ensure_ascii=False,
                        ),
                        "useMcCloudGameDid": "01931111-2222-7333-8444-555566667777",
                    },
                }

        cap.browser = _FakeBrowser()
        cap.page = _FakePage()
        state = cap.export_storage_state()
        assert isinstance(state, dict)
        assert "local_storage" in state
        assert "useMcCloudGameAppStore" in state["local_storage"]
        assert len(state["origins"]) == 1
        assert state["origins"][0]["origin"] == "https://mc.kurogames.com"

        # Round-trip through encrypted session file and load_persisted_sdk_login_info
        configs_dir = tmp_path / "configs"
        s_dir = configs_dir / "cloud_sessions"
        s_dir.mkdir(parents=True, exist_ok=True)
        kp = configs_dir / ".headless_cloud.key"
        (s_dir / "cdp_acc.enc").write_text(
            encrypt_secret(json.dumps(state, ensure_ascii=False), key_path=kp),
            encoding="utf-8",
        )
        loaded = load_persisted_sdk_login_info("cdp_acc", sessions_dir=s_dir, key_path=kp)
        assert loaded is not None
        assert loaded["cuid"] == "cuid-cdp-1"
        assert loaded["token"] == "tok-cdp-1"
        assert loaded["username"] == "鸣潮玩家"
        assert loaded["device_id"] == "01931111-2222-7333-8444-555566667777"
    finally:
        cap.close()


# ── 2. KuroCloudHttpClient tests ──


def test_kuro_http_client_welink_login_wallet_node_queue_flow():
    queue_polls = {"n": 0}
    welink_dispatch = {
        "providerType": PROVIDER_TYPE_WELINK,
        "dispatchResult": {
            "dispatchMsg": json.dumps(
                {
                    "gsIp": json.dumps(
                        [
                            {"type": "CUCC", "lineIp": "10.20.30.41"},
                            {"type": "CTCC", "lineIp": "10.20.30.40"},
                        ]
                    ),
                    "gsVer": "5.2.0",
                    "gsPort": 18888,
                    "webRtcPort": 17777,
                    "packedData": "PACKED_PAYLOAD_ABC",
                    "userId": "wl-uid-777",
                    "gsmToken": "wl-gsm-tok-777",
                    "codecType": 18,
                    "auth": "welink-auth-token",
                    "verify": "welink-verify-sig",
                    "isPreopen": 0,
                }
            )
        },
    }

    def _queue_info(_call: dict[str, Any]) -> dict[str, Any]:
        queue_polls["n"] += 1
        if queue_polls["n"] == 1:
            return {"code": KURO_CODE_QUEUING, "data": {"waitingTime": 120}}
        return {"code": 0, "data": welink_dispatch}

    transport, calls = _make_fake_kuro_transport(
        {
            ("POST", "/Login/Login"): {
                "code": 0,
                "data": {"token": "cloud-session-token", "username": "RoverCN", "regionSelectModel": 0},
            },
            ("POST", "/GamePlay/CommonQueueSetRegionSelectModel"): {"code": 0, "data": {}},
            ("GET", "/Message/WalletInfo"): {
                "code": 0,
                "data": {
                    "freeTimeInfo": {"leftSeconds": 3600},
                    "payTimeInfo": {"leftSeconds": 1800},
                    "timeCardInfo": {"day": 12, "hour": 4, "minute": 0, "second": 0},
                    "experienceCardInfo": {"day": 0, "hour": 0, "minute": 0, "second": 0},
                    "coin": 0,
                },
            },
            ("GET", "/ping/4120124b338103132c4ac2f6b19e8e52.html"): {
                "lines": [
                    {"nodeId": "2001010", "lineH5Addr": "ty-nps-speed.vlinkcloud.cn", "lineH5Port": "443", "status": 1},
                    {"nodeId": "2001021", "lineH5Addr": "jh-nps-speed.vlinkcloud.cn", "lineH5Port": "443", "status": 1},
                ]
            },
            ("POST", "/GamePlay/GetRegionToScore"): {
                "code": 0,
                "data": [
                    {"regionName": "华东", "regionState": 1, "regionDelay": 25, "nodeList": ["2001021"]},
                    {"regionName": "华北", "regionState": 2, "regionDelay": 40, "nodeList": ["2001010"]},
                ],
            },
            ("POST", "/GamePlay/CommonStartGame"): {"code": KURO_CODE_QUEUING, "data": {"waitingTime": 120}},
            ("GET", "/GamePlay/CommonQueueInfo"): _queue_info,
            ("POST", "/sdk_api/web/getIsp"): {"code": 200, "data": {"type": "CTCC"}},
        }
    )

    client = KuroCloudHttpClient(
        {"cuid": "cuid-777", "token": "sdk-tok-777", "username": "rover777"},
        trace_id="trace-fixed-777",
        http_request=transport,
    )

    login_data = client.login()
    assert login_data["token"] == "cloud-session-token"
    assert client.cloud_token == "cloud-session-token"
    assert client.sdk_token == "sdk-tok-777"
    assert client.username == "RoverCN"
    assert client.region_select_model == 0

    # Verify POST /Login/Login exact v3.4.0 request body and NO x-token header
    login_call = calls[0]
    assert "x-token" not in login_call["headers"]
    assert login_call["body"] == {
        "loginType": 1,
        "userId": "cuid-777",
        "userName": "rover777",
        "token": "sdk-tok-777",
        "deviceId": "trace-fixed-777",
        "platform": DEFAULT_KURO_PLATFORM,
        "appVersion": DEFAULT_KURO_APP_VERSION,
    }

    assert client.ensure_region_select_model() is True
    assert client.region_select_model == 2

    quota = client.get_wallet_info(raise_if_exhausted=True)
    assert quota["checked"] is True
    assert quota["has_pass"] is True
    assert quota["pass_name"] == "畅玩卡"
    assert quota["pass_days_left"] == 12
    assert quota["free_minutes"] == 60
    assert quota["paid_minutes"] == 30
    assert quota["remaining_minutes"] == 90
    assert quota["can_play"] is True
    assert quota["exhausted"] is False

    ping_nodes = client.fetch_welink_ping_nodes(measure_tcp=False)
    assert [n["nodeId"] for n in ping_nodes] == ["2001010", "2001021"]
    regions = client.get_region_to_score(ping_nodes)
    assert regions[0]["regionName"] == "华东"

    queue_updates: list[str] = []
    welink = client.start_game_and_wait(
        timeout=5.0,
        poll_interval=0.01,
        on_queue=lambda s, _d: queue_updates.append(s),
    )
    assert welink is not None
    assert welink["ws_url"] == "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy"
    assert welink["gs_ip"] == "10.20.30.40"  # CTCC selected via getIsp
    assert welink["webrtc_port"] == 18888  # gsPort used for gsVer 5.2.0
    assert welink["gs_url"] == "ws://10.20.30.40:18888"
    assert welink["packed_data"] == "PACKED_PAYLOAD_ABC"
    assert welink["sdp_info"]["local"]["v"] == DEFAULT_WELINK_CLIENT_VER
    assert welink["sdp_info"]["local"]["decode"] == DEFAULT_WELINK_CODEC_H264
    assert welink["sdp_info"]["user"]["u"] == "wl-uid-777"
    assert welink["sdp_info"]["user"]["t"] == "wl-gsm-tok-777"
    assert welink["auth"] == "welink-auth-token"
    assert welink["verify"] == "welink-verify-sig"
    assert welink["is_preopen"] == 0
    assert queue_updates and "2 分钟" in queue_updates[0]

    # Verify Kuro Cloud API headers & exact CommonStartGame payload
    kuro_calls = [c for c in calls if "cloud-game-sh.aki-game.com" in c["url"]]
    for c in kuro_calls:
        assert c["headers"]["x-b3-traceid"] == "trace-fixed-777"
        assert c["headers"]["x-os"] == "web"
    for c in kuro_calls[1:]:
        assert c["headers"]["x-token"] == "cloud-session-token"

    start_call = next(c for c in calls if c["path"] == "/GamePlay/CommonStartGame")
    isp_call = next(c for c in calls if c["path"] == "/sdk_api/web/getIsp")
    assert isp_call["headers"]["Origin"] == "https://mc.kurogames.com"
    assert isp_call["headers"]["Referer"] == "https://mc.kurogames.com/cloud/"
    assert start_call["body"]["nodeList"] == ["2001021", "2001010"]
    assert start_call["body"]["payType"] == 2  # Card active -> Pay(2)
    wl_res = start_call["body"]["resourceData"]["wlResourceData"]
    assert wl_res["tenantKey"] == DEFAULT_WELINK_TENANT_KEY
    assert wl_res["gameId"] == DEFAULT_WELINK_GAME_ID
    assert wl_res["resolution"] == "1920x1080"
    assert wl_res["bitRate"] == 10000
    assert wl_res["fps"] == 60
    assert wl_res["codecType"] == 18
    assert wl_res["version"] == "v1.0"
    assert "-IsWeb=1" in wl_res["cmdLine"]
    biz = json.loads(wl_res["bizData"])
    assert biz["clientVer"] == DEFAULT_WELINK_CLIENT_VER
    assert biz["isOneLine"] == 1


def test_kuro_http_client_wallet_zero_playtime_and_live_v340_nested_schema():
    # Live v3.4.0: coin=0 MUST NOT cause false exhausted when freeTimeInfo.leftSeconds > 0
    q_free = parse_kuro_wallet_quota(
        {
            "freeTimeInfo": {"leftSeconds": 36000},
            "payTimeInfo": {"leftSeconds": 0},
            "timeCardInfo": {"day": 0, "hour": 0, "minute": 0, "second": 0},
            "experienceCardInfo": {"day": 0, "hour": 0, "minute": 0, "second": 0},
            "coin": 0,
        }
    )
    assert q_free["checked"] is True
    assert q_free["has_pass"] is False
    assert q_free["free_minutes"] == 600
    assert q_free["paid_minutes"] == 0
    assert q_free["remaining_minutes"] == 600
    assert q_free["can_play"] is True
    assert q_free["exhausted"] is False

    # Live v3.4.0: active experienceCardInfo with 0 free/paid/coin is playable
    q_exp = parse_kuro_wallet_quota(
        {
            "freeTimeInfo": {"leftSeconds": 0},
            "payTimeInfo": {"leftSeconds": 0},
            "timeCardInfo": {"day": 0, "hour": 0, "minute": 0, "second": 0},
            "experienceCardInfo": {"day": 0, "hour": 5, "minute": 10, "second": 0},
            "coin": 0,
        }
    )
    assert q_exp["has_pass"] is True
    assert q_exp["pass_name"] == "体验卡"
    assert q_exp["can_play"] is True
    assert q_exp["exhausted"] is False

    # Live v3.4.0: truly exhausted (all zeros)
    transport, _ = _make_fake_kuro_transport(
        {
            ("GET", "/Message/WalletInfo"): {
                "code": 0,
                "data": {
                    "freeTimeInfo": {"leftSeconds": 0},
                    "payTimeInfo": {"leftSeconds": 0},
                    "timeCardInfo": {"day": 0, "hour": 0, "minute": 0, "second": 0},
                    "experienceCardInfo": {"day": 0, "hour": 0, "minute": 0, "second": 0},
                    "coin": 0,
                },
            },
        }
    )
    client = KuroCloudHttpClient({"cuid": "c1", "token": "t1"}, http_request=transport)
    with pytest.raises(CloudPlaytimeExhaustedError) as exc_info:
        client.get_wallet_info(raise_if_exhausted=True)
    assert exc_info.value.cloud_quota["exhausted"] is True
    assert exc_info.value.cloud_quota["remaining_minutes"] == 0
    assert exc_info.value.cloud_quota["can_play"] is False

    # Legacy flat seconds-based WalletInfo still works
    q_sec = parse_kuro_wallet_quota({"hasPass": False, "freeSeconds": 90, "paidSeconds": 0})
    assert q_sec["remaining_minutes"] == 2
    assert q_sec["exhausted"] is False


def test_kuro_http_client_tencent_provider_type_3_raises_unsupported_vendor():
    transport, calls = _make_fake_kuro_transport(
        {
            ("POST", "/GamePlay/CommonStartGame"): {"code": KURO_CODE_QUEUING, "data": {"waitingTime": 30}},
            ("GET", "/GamePlay/CommonQueueInfo"): {
                "code": 0,
                "data": {
                    "providerType": PROVIDER_TYPE_TENCENT_GAMEMATRIX,
                    "dispatchResult": {"gamematrixSession": "tx-123"},
                },
            },
            ("GET", "/GamePlay/CancelQueue"): {"code": 0, "data": {}},
        }
    )
    client = KuroCloudHttpClient({"cuid": "c1", "token": "t1"}, http_request=transport)
    with pytest.raises(UnsupportedNativeVendorError) as exc_info:
        client.start_game_and_wait(timeout=3.0, poll_interval=0.01)
    assert exc_info.value.provider_type == 3
    assert "Tencent GameMatrix" in exc_info.value.provider_name
    cancel_calls = [c for c in calls if c["path"] == "/GamePlay/CancelQueue"]
    assert cancel_calls and cancel_calls[0]["method"] == "GET"


def test_kuro_http_client_cancel_queue_on_stop_and_auth_or_maintenance_errors():
    stop_evt = threading.Event()

    def _always_queuing(_call: dict[str, Any]) -> dict[str, Any]:
        stop_evt.set()
        return {"code": KURO_CODE_QUEUING, "data": {"waitingTime": 45}}

    transport, calls = _make_fake_kuro_transport(
        {
            ("POST", "/GamePlay/CommonStartGame"): {"code": KURO_CODE_QUEUING, "data": {"waitingTime": 45}},
            ("GET", "/GamePlay/CommonQueueInfo"): _always_queuing,
            ("GET", "/GamePlay/CancelQueue"): {"code": 0, "data": {}},
        }
    )
    client = KuroCloudHttpClient({"cuid": "c1", "token": "t1"}, http_request=transport)
    res = client.start_game_and_wait(timeout=5.0, poll_interval=0.01, stop_event=stop_evt)
    assert res is None
    cancel_calls = [c for c in calls if c["path"] == "/GamePlay/CancelQueue"]
    assert cancel_calls and cancel_calls[0]["method"] == "GET"

    # Kuro 3xx auth error codes (315, 317, 319, 320) -> CloudLoginRequiredError
    for code in (315, 317, 319, 320):
        t_auth, _ = _make_fake_kuro_transport({("POST", "/Login/Login"): {"code": code, "msg": "auth err"}})
        with pytest.raises(CloudLoginRequiredError):
            KuroCloudHttpClient({"cuid": "c1", "token": "expired"}, http_request=t_auth).login()

    # Kuro 304 / 305 maintenance codes -> ServerMaintenanceError
    for code in (304, 305):
        t_maint, _ = _make_fake_kuro_transport({("POST", "/Login/Login"): {"code": code, "msg": "closed"}})
        with pytest.raises(ServerMaintenanceError):
            KuroCloudHttpClient({"cuid": "c1", "token": "t1"}, http_request=t_maint).login()

    # 401 -> CloudLoginRequiredError
    t_401, _ = _make_fake_kuro_transport({("POST", "/Login/Login"): (401, {"code": 401, "msg": "token expired"})})
    with pytest.raises(CloudLoginRequiredError):
        KuroCloudHttpClient({"cuid": "c1", "token": "expired"}, http_request=t_401).login()

    # Keyword maintenance -> ServerMaintenanceError
    t_kw_maint, _ = _make_fake_kuro_transport({("POST", "/Login/Login"): {"code": 5000, "msg": "服务器正在维护中"}})
    with pytest.raises(ServerMaintenanceError):
        KuroCloudHttpClient({"cuid": "c1", "token": "t1"}, http_request=t_kw_maint).login()


def test_extract_welink_dispatch_multi_isp_fallback_and_gsver_port():
    # Multi-ISP fallback to first lineIp when getIsp unavailable + gsVer < 5 uses webRtcPort
    dispatch = KuroCloudHttpClient.extract_welink_dispatch(
        {
            "providerType": 1,
            "dispatchResult": {
                "dispatchMsg": json.dumps(
                    {
                        "gsIp": json.dumps([{"type": "CMCC", "lineIp": "11.22.33.44"}, {"type": "CTCC", "lineIp": "55.66.77.88"}]),
                        "gsVer": "4.9.1",
                        "webRtcPort": 19100,
                        "gsPort": 29100,
                        "packedData": "PD1",
                        "userId": "u1",
                        "gsmToken": "t1",
                        "isPreopen": 1,
                    }
                )
            },
        },
        width=1280,
        height=720,
    )
    assert dispatch["gs_ip"] == "11.22.33.44"
    assert dispatch["webrtc_port"] == 19100
    assert dispatch["gs_url"] == "ws://11.22.33.44:19100"
    assert dispatch["sdp_info"]["local"]["screen_width"] == 1280
    assert dispatch["sdp_info"]["local"]["screen_height"] == 720
    assert dispatch["sdp_info"]["user"]["r"] == ""
    assert dispatch["is_preopen"] == 1

    # getIsp returning non-200 JSON code (e.g. 500) must fall back to first lineIp,
    # while sending required Origin/Referer headers; truthy numeric playerRole -> int user.r
    isp_transport, isp_calls = _make_fake_kuro_transport(
        {
            ("POST", "/sdk_api/web/getIsp"): {
                "code": 500,
                "msg": "非法访问！",
                "data": {"type": "CTCC"},
            }
        }
    )
    dispatch_err_isp = KuroCloudHttpClient.extract_welink_dispatch(
        {
            "providerType": 1,
            "dispatchResult": {
                "dispatchMsg": json.dumps(
                    {
                        "gsIp": json.dumps([{"type": "CMCC", "lineIp": "11.22.33.44"}, {"type": "CTCC", "lineIp": "55.66.77.88"}]),
                        "gsVer": "5.1.0",
                        "gsPort": 29100,
                        "packedData": "PD2",
                        "userId": "u2",
                        "gsmToken": "t2",
                        "playerRole": "2",
                    }
                )
            },
        },
        http_request=isp_transport,
    )
    assert len(isp_calls) == 1
    assert isp_calls[0]["headers"]["Origin"] == "https://mc.kurogames.com"
    assert isp_calls[0]["headers"]["Referer"] == "https://mc.kurogames.com/cloud/"
    assert dispatch_err_isp["gs_ip"] == "11.22.33.44"
    assert dispatch_err_isp["sdp_info"]["user"]["r"] == 2
    assert isinstance(dispatch_err_isp["sdp_info"]["user"]["r"], int)

    # playerRole=0 / "0" coerces to "" matching live WLCG.getSDPInfo()
    sdp_zero = KuroCloudHttpClient._build_client_sdp_info({"userId": "u", "gsmToken": "t", "playerRole": "0"})
    assert sdp_zero["user"]["r"] == ""


# ── 3. NativeStreamCaptureMethod + RequestLogin->OnCloudGameLogin + NativeStreamInteraction ──


def test_native_capture_and_interaction_against_mock_sidecar():
    server = _MockSidecarServer(token="sidecar-secret-42", width=8, height=4).start()
    # Live Kuro sends RequestLogin via UNKEYED onGameData (type="game_data", payload="RequestLogin")
    server.events_to_push = [
        {
            "type": "game_data",
            "payload": "RequestLogin",
        }
    ]
    try:
        sidecar = CgmSidecarClient(server.url, "sidecar-secret-42")
        health = sidecar.health()
        assert health is not None and health["status"] == "ok"
        assert sidecar.is_welink_available() is True

        cap = NativeStreamCaptureMethod(
            {
                "resolution": (8, 4),
                "account_tag": "main_acc",
                "native_sidecar_url": server.url,
                "native_sidecar_token": "sidecar-secret-42",
                "use_video_ws": True,
            }
        )
        welink_params = {
            "ws_url": "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy",
            "gs_url": "ws://10.0.0.1:12345",
            "gs_ip": "10.0.0.1",
            "webrtc_port": 12345,
            "isp_url": "https://paas-sdk.vlinkcloud.cn",
            "packed_data": "PACKED",
            "sdp_info": {"local": {"v": DEFAULT_WELINK_CLIENT_VER}},
            "auth": "a1",
            "verify": "v1",
            "is_preopen": 0,
        }
        sdk_info = {"cuid": "cuid-888", "token": "sdk-token-888", "username": "rover888"}
        created = cap.start_session(
            welink_params,
            sdk_login_info=sdk_info,
            trace_id="rpc-trace-999",
            wait_streaming_timeout=3.0,
        )
        assert created["session_id"] == "sess-1"
        assert cap.connected() is True
        assert cap.has_live_webrtc_video() is True
        assert cap.frame_source == "Native WeLink"

        # Verify POST /api/sessions payload (and is_preopen stripped from WeLinkConfig)
        assert len(server.created_sessions) == 1
        sess_req = server.created_sessions[0]
        assert sess_req["game_id"] == "okww"
        assert sess_req["protocol"] == "welink"
        assert sess_req["enable_audio"] is False
        assert sess_req["welink"]["packed_data"] == "PACKED"
        assert "is_preopen" not in sess_req["welink"]

        # Wait for in-band unkeyed RequestLogin -> OnCloudGameLogin RPC reply via /events -> /game_data
        assert server.game_data_event.wait(timeout=3.0), "Expected OnCloudGameLogin game_data reply"
        deadline = time.monotonic() + 2.0
        while cap.login_replies_sent < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cap.login_replies_sent == 1
        gd = server.game_data[0]
        assert gd["key"] == "OnCloudGameLogin"
        gd_payload = json.loads(gd["payload"])
        assert gd_payload == {
            "LoginCode": 1,
            "Uid": "cuid-888",
            "Token": "sdk-token-888",
            "UserName": "rover888",
            "TraceId": "rpc-trace-999",
        }

        # Pull frame via WS /video CGMF binary stream
        frame1 = cap.do_get_frame()
        assert frame1 is not None
        assert frame1.shape == (4, 8, 3)
        assert server.video_ws_requests >= 1
        if isinstance(frame1, NativeRawFrame):
            assert frame1.data == server.frame_bgr

        # Pull frame via HTTP /frame.bgr fallback
        cap.use_video_ws = False
        frame2 = cap.capture_bgr(timeout_ms=1000)
        assert frame2 is not None
        assert frame2.shape == (4, 8, 3)

        # Pull JPEG preview via /frame.jpg
        jpg = cap.capture_jpeg(quality=75, width=1280)
        assert jpg == server.frame_jpg

        # Exercise NativeStreamInteraction full drop-in interface
        inter = NativeStreamInteraction(cap)
        assert inter.clickable() is True
        inter.send_key("esc")
        inter.send_key("f2", down_time=0.05)
        inter.send_key_down("alt")
        inter.send_key_up("alt")
        inter.click(640, 360, down_time=0.04, key="right")
        inter.mouse_down(100, 200, key="left")
        inter.mouse_up(key="left")
        inter.move(500, 300)
        inter.move_mouse_relative(30, -15)
        inter.scroll(500, 300, 2)
        inter.scroll(500, 300, -3)
        assert cap.remote_wheel(500, 300, delta_y=-240) is True
        assert cap.remote_wheel(500, 300, delta_y=120) is True
        inter.swipe(100, 100, 200, 100, 40)
        inter.input_text("ab")

        ops = [item["op"] for item in server.inputs]
        assert "key_press" in ops
        assert "key_down" in ops
        assert "key_up" in ops
        assert "mouse_click" in ops
        assert "mouse_down" in ops
        assert "mouse_up" in ops
        assert "mouse_move" in ops
        assert "mouse_move_rel" in ops
        assert "mouse_wheel" in ops

        # Verify key mappings and payloads
        key_presses = [item for item in server.inputs if item["op"] == "key_press"]
        assert key_presses[0]["key"] == "Escape"
        assert key_presses[1]["key"] == "F2"
        assert key_presses[1]["hold_ms"] == 50
        right_clicks = [item for item in server.inputs if item["op"] == "mouse_click" and item.get("button") == "right"]
        assert right_clicks and right_clicks[0]["x"] == 640 and right_clicks[0]["y"] == 360
        rel_moves = [item for item in server.inputs if item["op"] == "mouse_move_rel"]
        assert rel_moves == [{"op": "mouse_move_rel", "dx": 30, "dy": -15}]
        wheels = [item for item in server.inputs if item["op"] == "mouse_wheel"]
        assert len(wheels) == 4
        assert wheels[0] == {"op": "mouse_wheel", "delta": 120, "ticks": 2, "x": 500, "y": 300}
        assert wheels[1] == {"op": "mouse_wheel", "delta": -120, "ticks": 3, "x": 500, "y": 300}
        assert wheels[2] == {"op": "mouse_wheel", "delta": 120, "ticks": 2, "x": 500, "y": 300}
        assert wheels[3] == {"op": "mouse_wheel", "delta": -120, "ticks": 1, "x": 500, "y": 300}

        # Verify session_ended falls back to event payload when reason/ended_reason absent
        cap._handle_event_message(json.dumps({"type": "session_ended", "payload": "KickOut"}))
        assert cap.last_state == "ended"
        assert cap.ended_reason == "KickOut"

        # Close sends DELETE /api/sessions/{id}
        cap.close()
        assert cap.connected() is False
        assert server.deleted_sessions == ["sess-1"]
        assert server.auth_failures == 0
    finally:
        server.stop()


def test_native_capture_preopen_mode_responds_with_prelaunch_login():
    server = _MockSidecarServer(token="sidecar-preopen", width=1920, height=1080).start()
    server.events_to_push = [
        {"type": "game_data", "payload": "RequestLogin"},  # ignored when isPreopen == 1
        {"type": "game_data", "payload": "RequestLoginPreLaunch"},
    ]
    try:
        cap = NativeStreamCaptureMethod(
            {
                "resolution": (1920, 1080),
                "account_tag": "pre_acc",
                "native_sidecar_url": server.url,
                "native_sidecar_token": "sidecar-preopen",
            }
        )
        welink_params = {
            "ws_url": "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy",
            "gs_url": "ws://10.0.0.2:12345",
            "gs_ip": "10.0.0.2",
            "webrtc_port": 12345,
            "packed_data": "PACKED_PRE",
            "sdp_info": {},
            "is_preopen": 1,
        }
        sdk_info = {"cuid": "cuid-pre", "token": "tok-pre", "username": "pre_user"}
        cap.start_session(welink_params, sdk_login_info=sdk_info, trace_id="trace-pre", wait_streaming_timeout=3.0)

        deadline = time.monotonic() + 3.0
        while len(server.game_data) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)

        keys = [item["key"] for item in server.game_data]
        assert "OnCloudGameLogin" not in keys
        assert keys == ["SetIsWebPlatform", "OnCloudGameLoginPreLaunch"]
        assert server.game_data[0]["payload"] == "1"
        pre_payload = json.loads(server.game_data[1]["payload"])
        assert pre_payload["TraceId"] == "trace-pre"
        assert pre_payload["Platform"] == "Windows"
        assert pre_payload["DeviceResolution"] == {"Width": 1920, "Height": 1080}
        assert pre_payload["LoginInfo"] == {
            "LoginCode": 1,
            "Uid": "cuid-pre",
            "Token": "tok-pre",
            "UserName": "pre_user",
            "TraceId": "trace-pre",
        }
        cap.close()
    finally:
        server.stop()


def test_parse_cgmf_frame_validation():
    raw_bgr = bytes(range(24))
    blob = CGMF_MAGIC + struct.pack("<IIII", 4, 2, 7, CGMF_FORMAT_BGR24) + raw_bgr
    w, h, seq, fmt, payload = parse_cgmf_frame(blob)
    assert (w, h, seq, fmt) == (4, 2, 7, 1)
    assert payload == raw_bgr

    with pytest.raises(ValueError):
        parse_cgmf_frame(b"BAD!" + b"\x00" * 20)


# ── 4. HeadlessRuntime native mode, Tencent fallback, sidecar fallback, and default browser mode ──


def _make_runtime(tmp_path: Path, *, transport_mode: str = "browser", sidecar_url: str = "", sidecar_token: str = "") -> HeadlessRuntime:
    configs_dir = tmp_path / "configs"
    logs_dir = tmp_path / "logs"
    rt = HeadlessRuntime(
        settings_path=configs_dir / "headless_cloud.json",
        configs_dir=configs_dir,
        logs_dir=logs_dir,
    )
    rt.update_settings(
        {
            "cloud": {
                "transport_mode": transport_mode,
                "native_sidecar_url": sidecar_url,
                "native_sidecar_token": sidecar_token,
                "isolate_task_worker": False,
            },
            "notify": {"enabled": False},
        }
    )
    return rt


def test_runtime_default_browser_mode_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in ("OKWW_TRANSPORT_MODE", "CGM_TRANSPORT_MODE", "OKWW_NATIVE_SIDECAR_URL", "CGM_NATIVE_SIDECAR_URL"):
        monkeypatch.delenv(key, raising=False)

    rt = _make_runtime(tmp_path, transport_mode="browser")
    called = {"native": 0, "browser_start": 0, "enter_game": 0, "ok_exec": 0}

    monkeypatch.setattr(rt, "_try_start_native_session", lambda *a, **kw: (called.__setitem__("native", called["native"] + 1) or (True, "native")))
    monkeypatch.setattr(rt, "ensure_browser_started", lambda *a, **kw: called.__setitem__("browser_start", called["browser_start"] + 1) or {})
    monkeypatch.setattr(rt.cloud, "enter_game", lambda *a, **kw: called.__setitem__("enter_game", called["enter_game"] + 1) or {"ok": True, "state": "in_game"})
    monkeypatch.setattr(rt, "ensure_ok_initialized", lambda: object())
    monkeypatch.setattr(rt, "_execute_single_ok_task", lambda ok_inst, sel: called.__setitem__("ok_exec", called["ok_exec"] + 1))

    code = rt.run_tasks_blocking(["DailyTask"], account_tag="default", exit_browser_after=True, notify=False)
    assert code == EXIT_OK
    assert called == {"native": 0, "browser_start": 1, "enter_game": 1, "ok_exec": 1}


def test_runtime_native_mode_welink_e2e_browserless(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in ("OKWW_TRANSPORT_MODE", "CGM_TRANSPORT_MODE", "OKWW_NATIVE_SIDECAR_URL", "CGM_NATIVE_SIDECAR_URL"):
        monkeypatch.delenv(key, raising=False)

    server = _MockSidecarServer(token="tok-e2e", width=8, height=4).start()
    try:
        rt = _make_runtime(tmp_path, transport_mode="native", sidecar_url=server.url, sidecar_token="tok-e2e")
        _write_encrypted_kuro_session(
            tmp_path / "configs",
            "acc_native",
            {"cuid": "cuid-native", "token": "sdk-native", "username": "native_user"},
        )

        kuro_transport, _ = _make_fake_kuro_transport(
            {
                ("POST", "/Login/Login"): {"code": 0, "data": {"token": "cloud-tok"}},
                ("GET", "/Message/WalletInfo"): {"code": 0, "data": {"hasPass": True, "cardRemainDays": 5}},
                ("GET", "/GamePlay/NodeList"): {"code": 0, "data": [{"nodeId": "n1", "providerType": PROVIDER_TYPE_WELINK}]},
                ("POST", "/GamePlay/CommonStartGame"): {
                    "code": 0,
                    "data": {
                        "status": "ready",
                        "providerType": PROVIDER_TYPE_WELINK,
                        "dispatchResult": {
                            "wsUrl": "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy",
                            "gsIp": "10.1.2.3",
                            "webRtcPort": 19000,
                            "packedData": "WL_DATA",
                            "auth": "wl-auth",
                            "verify": "wl-ver",
                        },
                    },
                },
            }
        )
        monkeypatch.setattr(rt, "_create_kuro_http_client", lambda info: KuroCloudHttpClient(info, http_request=kuro_transport))
        monkeypatch.setattr(rt, "bootstrap", lambda: {})

        browser_called = {"start": 0, "enter": 0}
        monkeypatch.setattr(rt, "ensure_browser_started", lambda *a, **kw: browser_called.__setitem__("start", browser_called["start"] + 1))
        monkeypatch.setattr(rt.cloud, "enter_game", lambda *a, **kw: browser_called.__setitem__("enter", browser_called["enter"] + 1) or {"ok": True})

        observed: dict[str, Any] = {}

        def _fake_ok_init():
            observed["capture"] = rt._browser_capture
            observed["system_info"] = rt.get_system_info()
            observed["cloud_status"] = rt.get_cloud_status(live=True)
            return object()

        monkeypatch.setattr(rt, "ensure_ok_initialized", _fake_ok_init)
        monkeypatch.setattr(rt, "_execute_single_ok_task", lambda ok_inst, sel: observed.__setitem__("task", sel))

        code = rt.run_tasks_blocking(["DailyTask"], account_tag="acc_native", exit_browser_after=True, notify=False)
        assert code == EXIT_OK
        assert browser_called == {"start": 0, "enter": 0}
        assert isinstance(observed["capture"], NativeStreamCaptureMethod)
        assert observed["system_info"]["transport_mode"] == "native"
        assert observed["system_info"]["active_transport"] == "native"
        assert observed["cloud_status"]["frame_source"] == "Native WeLink"
        assert observed["task"] == "DailyTask"
        # Post-task cleanup closed the native session on sidecar
        assert server.deleted_sessions == ["sess-1"]
    finally:
        server.stop()


def test_runtime_native_mode_tencent_provider_3_falls_back_to_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    for key in ("OKWW_TRANSPORT_MODE", "CGM_TRANSPORT_MODE", "OKWW_NATIVE_SIDECAR_URL", "CGM_NATIVE_SIDECAR_URL"):
        monkeypatch.delenv(key, raising=False)

    server = _MockSidecarServer(token="tok-fb", width=8, height=4).start()
    try:
        rt = _make_runtime(tmp_path, transport_mode="native", sidecar_url=server.url, sidecar_token="tok-fb")
        _write_encrypted_kuro_session(
            tmp_path / "configs",
            "acc_tc",
            {"cuid": "cuid-tc", "token": "sdk-tc", "username": "tc_user"},
        )

        kuro_transport, _ = _make_fake_kuro_transport(
            {
                ("POST", "/Login/Login"): {"code": 0, "data": {"token": "cloud-tok"}},
                ("GET", "/Message/WalletInfo"): {"code": 0, "data": {"hasPass": False, "freeMinutes": 120}},
                ("GET", "/GamePlay/NodeList"): {"code": 0, "data": [{"nodeId": "n-tc", "providerType": 3}]},
                ("POST", "/GamePlay/CommonStartGame"): {
                    "code": 0,
                    "data": {
                        "status": "ready",
                        "providerType": PROVIDER_TYPE_TENCENT_GAMEMATRIX,
                        "dispatchResult": {"vendor": "tencent"},
                    },
                },
                ("POST", "/GamePlay/CancelQueue"): {"code": 0, "data": {}},
            }
        )
        monkeypatch.setattr(rt, "_create_kuro_http_client", lambda info: KuroCloudHttpClient(info, http_request=kuro_transport))
        monkeypatch.setattr(rt, "bootstrap", lambda: {})

        fallback = {"browser_start": 0, "enter_game": 0, "ok_exec": 0}
        monkeypatch.setattr(rt, "ensure_browser_started", lambda *a, **kw: fallback.__setitem__("browser_start", fallback["browser_start"] + 1) or {})
        monkeypatch.setattr(rt.cloud, "enter_game", lambda *a, **kw: fallback.__setitem__("enter_game", fallback["enter_game"] + 1) or {"ok": True, "state": "in_game"})
        monkeypatch.setattr(rt, "ensure_ok_initialized", lambda: object())
        monkeypatch.setattr(rt, "_execute_single_ok_task", lambda ok_inst, sel: fallback.__setitem__("ok_exec", fallback["ok_exec"] + 1))

        with caplog.at_level(logging.WARNING, logger="headless_cloud.runtime"):
            code = rt.run_tasks_blocking(["DailyTask"], account_tag="acc_tc", exit_browser_after=True, notify=False)

        assert code == EXIT_OK
        assert fallback == {"browser_start": 1, "enter_game": 1, "ok_exec": 1}
        assert server.created_sessions == []  # Never started a sidecar session for Tencent
        assert any("providerType=3" in rec.message or "unsupported_vendor_3" in rec.message for rec in caplog.records)
    finally:
        server.stop()


def test_runtime_native_mode_unreachable_sidecar_falls_back_to_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    for key in ("OKWW_TRANSPORT_MODE", "CGM_TRANSPORT_MODE", "OKWW_NATIVE_SIDECAR_URL", "CGM_NATIVE_SIDECAR_URL"):
        monkeypatch.delenv(key, raising=False)

    # Pick an unused loopback port so sidecar /health is unreachable
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        unused_port = s.getsockname()[1]

    rt = _make_runtime(tmp_path, transport_mode="native", sidecar_url=f"http://127.0.0.1:{unused_port}")
    monkeypatch.setattr(rt, "bootstrap", lambda: {})
    fallback = {"browser_start": 0, "enter_game": 0, "ok_exec": 0}
    monkeypatch.setattr(rt, "ensure_browser_started", lambda *a, **kw: fallback.__setitem__("browser_start", fallback["browser_start"] + 1) or {})
    monkeypatch.setattr(rt.cloud, "enter_game", lambda *a, **kw: fallback.__setitem__("enter_game", fallback["enter_game"] + 1) or {"ok": True, "state": "in_game"})
    monkeypatch.setattr(rt, "ensure_ok_initialized", lambda: object())
    monkeypatch.setattr(rt, "_execute_single_ok_task", lambda ok_inst, sel: fallback.__setitem__("ok_exec", fallback["ok_exec"] + 1))

    with caplog.at_level(logging.WARNING, logger="headless_cloud.runtime"):
        code = rt.run_tasks_blocking(["DailyTask"], account_tag="default", exit_browser_after=True, notify=False)

    assert code == EXIT_OK
    assert fallback == {"browser_start": 1, "enter_game": 1, "ok_exec": 1}
    assert any("falling back to browser mode" in rec.message or "sidecar_unavailable" in rec.message for rec in caplog.records)


def test_runtime_native_mode_zero_playtime_aborts_without_browser_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    for key in ("OKWW_TRANSPORT_MODE", "CGM_TRANSPORT_MODE", "OKWW_NATIVE_SIDECAR_URL", "CGM_NATIVE_SIDECAR_URL"):
        monkeypatch.delenv(key, raising=False)

    server = _MockSidecarServer(token="tok-np", width=8, height=4).start()
    try:
        rt = _make_runtime(tmp_path, transport_mode="native", sidecar_url=server.url, sidecar_token="tok-np")
        _write_encrypted_kuro_session(
            tmp_path / "configs",
            "acc_np",
            {"cuid": "cuid-np", "token": "sdk-np", "username": "np_user"},
        )
        kuro_transport, _ = _make_fake_kuro_transport(
            {
                ("POST", "/Login/Login"): {"code": 0, "data": {"token": "cloud-tok"}},
                ("GET", "/Message/WalletInfo"): {"code": 0, "data": {"hasPass": False, "freeMinutes": 0, "paidMinutes": 0}},
            }
        )
        monkeypatch.setattr(rt, "_create_kuro_http_client", lambda info: KuroCloudHttpClient(info, http_request=kuro_transport))
        monkeypatch.setattr(rt, "bootstrap", lambda: {})

        browser_started = {"n": 0}
        monkeypatch.setattr(rt, "ensure_browser_started", lambda *a, **kw: browser_started.__setitem__("n", browser_started["n"] + 1))

        code = rt.run_tasks_blocking(["DailyTask"], account_tag="acc_np", exit_browser_after=True, notify=False)
        assert code == EXIT_NO_PLAYTIME
        assert rt.task_status["last_result"] == "no_playtime"
        assert rt.task_status["cloud_quota"]["exhausted"] is True
        assert browser_started["n"] == 0
    finally:
        server.stop()


def test_hooks_skip_dom_checks_for_native_capture():
    cap = NativeStreamCaptureMethod({"resolution": (1920, 1080), "native_sidecar_url": "http://127.0.0.1:9225"})

    class _DummyTask:
        class executor:
            class device_manager:
                capture_method = cap

    task = _DummyTask()
    assert _is_cloud_web_lobby(task) is False
    assert _handle_cloud_dom_disconnect(task) is False


def test_kuro_resolve_native_bitrate_env_and_clamping(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("OKWW_NATIVE_BITRATE", raising=False)
    assert KuroCloudHttpClient._resolve_native_bitrate() == 10000
    assert KuroCloudHttpClient._resolve_native_bitrate(8000) == 8000
    monkeypatch.setenv("OKWW_NATIVE_BITRATE", "6000")
    assert KuroCloudHttpClient._resolve_native_bitrate() == 6000
    # Explicit arg overrides env
    assert KuroCloudHttpClient._resolve_native_bitrate(12000) == 12000
    # Out-of-range values (< 1000 or > 30000) fall back to default 10000
    monkeypatch.setenv("OKWW_NATIVE_BITRATE", "200")
    assert KuroCloudHttpClient._resolve_native_bitrate() == 10000
    monkeypatch.setenv("OKWW_NATIVE_BITRATE", "99999")
    assert KuroCloudHttpClient._resolve_native_bitrate() == 10000
    # Invalid env falls back to default
    monkeypatch.setenv("OKWW_NATIVE_BITRATE", "not-a-number")
    assert KuroCloudHttpClient._resolve_native_bitrate() == 10000


def test_kuro_start_and_wait_dispatch_ignores_early_provider_type_zero_while_queuing():
    """CommonStartGame returning providerType=0 while queuing must poll GetQueueInfo instead of raising UnsupportedNativeVendorError(0)."""
    calls: list[tuple[str, str]] = []
    queue_polls = {"n": 0}

    def transport(method: str, url: str, *, headers=None, body=None, timeout=15.0):
        _ = headers, body, timeout
        from urllib.parse import urlparse

        path = urlparse(url).path
        calls.append((method, path))
        if path.endswith("/GamePlay/CommonStartGame"):
            return 200, {}, json.dumps({"code": 0, "data": {"providerType": 0, "queueStatus": 1, "rank": 3}}).encode("utf-8")
        if path.endswith("/GamePlay/CommonQueueInfo"):
            queue_polls["n"] += 1
            if queue_polls["n"] == 1:
                return 200, {}, json.dumps({"code": 0, "data": {"providerType": 0, "queueStatus": 1, "rank": 1}}).encode("utf-8")
            return 200, {}, json.dumps({
                "code": 0,
                "data": {
                    "providerType": 0,
                    "dispatchResult": {
                        "providerType": PROVIDER_TYPE_WELINK,
                        "gsIp": "10.0.0.1",
                        "gsPort": 23456,
                        "gsVer": "5.15.2",
                        "packedData": "packed-ok",
                        "wsUrl": "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy",
                    },
                },
            }).encode("utf-8")
        if path.endswith("/GamePlay/CancelQueue"):
            raise AssertionError("CancelQueue must NOT be called when providerType=0 while queuing")
        return 404, {}, b"{}"

    client = KuroCloudHttpClient(
        {"cuid": "u1", "token": "sdk-tok"},
        http_request=transport,
    )
    client.cloud_token = "cloud-tok"
    welink = client.start_game_and_wait(node="n1", poll_interval=0.01, timeout=5.0)
    assert welink is not None
    assert welink["gs_url"] == "ws://10.0.0.1:23456"
    assert welink["packed_data"] == "packed-ok"
    assert queue_polls["n"] == 2


def test_runtime_native_browser_fallback_launches_standalone_when_cdp_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """When native mode falls back to browser and shared CDP :9222 is not running, fall back to standalone Chromium."""
    import plugins.headless_cloud.runtime as rt_mod

    rt = _make_runtime(tmp_path, transport_mode="native", sidecar_url="http://127.0.0.1:9225")
    rt.update_settings({"cloud": {"cdp_url": "http://127.0.0.1:9222"}})
    monkeypatch.setattr(rt, "bootstrap", lambda: {})
    monkeypatch.setattr(rt.cloud, "inspect_state", lambda: {"state": "login_required"})

    seen_cdp_urls: list[str] = []

    class _FakeBrowserCapture:
        def __init__(self, cfg: dict[str, Any], _exit_event: Any) -> None:
            self.cdp_url = str(cfg.get("cdp_url") or "")
            self.account_tag = str(cfg.get("account_tag") or "default")
            self._connected = False

        def start_browser(self) -> None:
            seen_cdp_urls.append(self.cdp_url)
            if self.cdp_url:
                raise RuntimeError("Failed to attach external Chromium via CDP: ECONNREFUSED 127.0.0.1:9222")
            self._connected = True

        def connected(self) -> bool:
            return self._connected

        def close(self) -> None:
            self._connected = False

    monkeypatch.setattr(rt_mod, "HeadlessBrowserCaptureMethod", _FakeBrowserCapture)

    st = rt.ensure_browser_started(account_tag="acc1", persist_tag=False, allow_standalone_fallback=True)
    assert st["state"] == "login_required"
    assert seen_cdp_urls == ["http://127.0.0.1:9222", ""]
    assert rt._browser_capture is not None
    assert rt._browser_capture.cdp_url == ""


def test_native_interaction_enforces_min_hold_and_pre_move():
    """NativeStreamInteraction enforces >=50ms hold for clicks/keys and pre-moves on first/repeated coords."""
    sent: list[dict[str, Any]] = []

    class _StubCapture:
        width = 1920
        height = 1080

        def connected(self) -> bool:
            return True

        def remote_click(self, x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
            sent.append({"op": "mouse_click", "x": x, "y": y, "button": button, "hold_ms": delay_ms})
            return True

        def remote_pointer(self, action: str, x: float, y: float, button: str = "left") -> bool:
            sent.append({"op": f"mouse_{action}", "x": x, "y": y, "button": button})
            return True

        def remote_key(self, key: str, action: str = "press", delay_ms: int = 30) -> bool:
            sent.append({"op": f"key_{action}", "key": key, "hold_ms": delay_ms})
            return True

    inter = NativeStreamInteraction(_StubCapture())  # type: ignore[arg-type]

    # Default click (down_time=0.01) must clamp to >=50ms and pre-move on first click
    inter.click(460, 896)
    assert sent[0] == {"op": "mouse_move", "x": 458, "y": 894, "button": "left"}
    assert sent[1] == {"op": "mouse_click", "x": 460, "y": 896, "button": "left", "hold_ms": 50}

    # Repeated click at identical coords must also pre-move to re-trigger hover/click in UE5
    sent.clear()
    inter.click(460, 896, down_time=0.08)
    assert sent[0] == {"op": "mouse_move", "x": 458, "y": 894, "button": "left"}
    assert sent[1] == {"op": "mouse_click", "x": 460, "y": 896, "button": "left", "hold_ms": 80}

    # Click at a new position skips redundant pre-move
    sent.clear()
    inter.click(1729, 511, down_time=0.01)
    assert sent == [{"op": "mouse_click", "x": 1729, "y": 511, "button": "left", "hold_ms": 50}]

    # Key press default (down_time=0.02) clamps to >=50ms; longer holds preserved
    sent.clear()
    inter.send_key("b")
    inter.send_key("f2", down_time=0.12)
    assert sent == [
        {"op": "key_press", "key": "b", "hold_ms": 50},
        {"op": "key_press", "key": "F2", "hold_ms": 120},
    ]


def test_garden_status_hook_tolerates_low_confidence_decorative_ocr_noise():
    """GardenTask._garden_status hook accepts [score_1.0, 游历值_1.0] even with low-conf UI art noise."""
    import re
    import sys
    import types
    from dataclasses import dataclass
    from plugins.headless_cloud import garden_enhance as ge, hooks

    @dataclass
    class _OcrBox:
        name: str
        x: int
        y: int
        width: int
        height: int
        confidence: float = 1.0

    # Mirror upstream src/task/GardenTask.py _garden_pair_matches + _garden_status exactly
    class _StubGardenTask:
        GARDEN_TARGET_POINTS = 6000
        GARDEN_LABEL = re.compile(r"游历值|Journey", re.IGNORECASE)
        GARDEN_CAP = re.compile(r"已满|MAX", re.IGNORECASE)

        @staticmethod
        def _garden_pair_matches(a, b, *, stacked, wide):
            if not hasattr(a, "x") or not hasattr(b, "x"):
                return True
            height = max(a.height, b.height)
            overlap = min(a.y + a.height, b.y + b.height) - max(a.y, b.y)
            if overlap >= min(a.height, b.height) / 2:
                return a.x < b.x and (wide or b.x <= a.x + a.width + height)
            return (
                stacked
                and a.y < b.y <= a.y + a.height + height
                and max(a.x, b.x) < min(a.x + a.width, b.x + b.width)
            )

        @classmethod
        def _garden_status(cls, texts, *, guide=False):
            boxes = list(texts or ())
            parts = [str(getattr(box, "name", box)).strip().replace("／", "/") for box in boxes]
            for i in range(1, len(parts)):
                split = parts[i - 1].endswith("/") or parts[i].startswith("/")
                if guide or split or cls.GARDEN_LABEL.fullmatch(parts[i - 1].rstrip(" :：")):
                    if not cls._garden_pair_matches(
                        boxes[i - 1],
                        boxes[i],
                        stacked=guide and not split,
                        wide=not guide and not split,
                    ):
                        return None
            text = re.sub(r"\s*/\s*", "/", " ".join(parts)).strip()
            fields = cls.GARDEN_LABEL.split(text)
            if len(fields) > 2 or text.count("/") > 1:
                return None
            if len(fields) == 2:
                before, after = (field.strip(" :：") for field in fields)
                if before and after and (
                    guide
                    or "/" in before
                    or cls.GARDEN_CAP.search(before)
                    or re.fullmatch(r"[\d., +\-]+", before)
                ):
                    return None
                text = after or before
                if cls.GARDEN_CAP.fullmatch(text):
                    return True
            suffix = rf"/{cls.GARDEN_TARGET_POINTS}"
            if guide and len(fields) == 2:
                suffix = rf"(?:{suffix})?"
            score = re.fullmatch(rf"(0|[1-9][0-9]{{0,3}}){suffix}", text)
            if not score or int(score[1]) > cls.GARDEN_TARGET_POINTS:
                return None
            return int(score[1]) == cls.GARDEN_TARGET_POINTS

        def open_garden_weekly_page(self):
            pass

        def _choose_first_blessing(self):
            pass

        def run(self):
            pass

    class _StubWWOneTimeTask:
        pass

    garden_mod = types.ModuleType("src.task.GardenTask")
    garden_mod.GardenTask = _StubGardenTask  # type: ignore[attr-defined]
    ww_mod = types.ModuleType("src.task.WWOneTimeTask")
    ww_mod.WWOneTimeTask = _StubWWOneTimeTask  # type: ignore[attr-defined]

    saved_mods = {
        k: sys.modules.get(k)
        for k in ("src.task.GardenTask", "src.task.WWOneTimeTask")
    }
    sys.modules["src.task.GardenTask"] = garden_mod
    sys.modules["src.task.WWOneTimeTask"] = ww_mod
    try:
        # Before hook: exact 2026-12-29 native OCR payloads fail upstream strict check
        noisy_6000 = [
            _OcrBox("4", 412, 875, 10, 14, 0.58),
            _OcrBox("6000", 365, 902, 130, 48, 1.00),
            _OcrBox("游历值", 370, 962, 92, 32, 1.00),
            _OcrBox("W", 470, 965, 22, 18, 0.59),
            _OcrBox("42222 7J4A99", 368, 1005, 140, 18, 0.53),
        ]
        noisy_0 = [
            _OcrBox("0", 390, 902, 42, 48, 1.00),
            _OcrBox("游历值", 370, 962, 92, 32, 1.00),
            _OcrBox("42222 J97", 368, 1005, 120, 18, 0.52),
        ]
        assert _StubGardenTask._garden_status(noisy_6000, guide=True) is None
        assert _StubGardenTask._garden_status(noisy_0, guide=True) is None

        # Install hook cleanly
        ge.install_garden_task_hook(hooks._patch)
        assert _StubGardenTask._garden_status(noisy_6000, guide=True) is True
        assert _StubGardenTask._garden_status(noisy_0, guide=True) is False
        assert _StubGardenTask()._garden_status(noisy_6000, guide=True) is True

        # Safety negative cases must STILL return None
        assert _StubGardenTask._garden_status([], guide=True) is None
        assert _StubGardenTask._garden_status([_OcrBox("6000", 365, 902, 130, 48, 1.00)], guide=True) is None
        assert _StubGardenTask._garden_status(
            [
                _OcrBox("6000", 100, 902, 100, 48, 1.00),
                _OcrBox("游历值", 400, 962, 92, 32, 1.00),  # different column
            ],
            guide=True,
        ) is None
        assert _StubGardenTask._garden_status(
            [
                _OcrBox("9999", 365, 902, 130, 48, 1.00),
                _OcrBox("游历值", 370, 962, 92, 32, 1.00),
            ],
            guide=True,
        ) is None
    finally:
        hooks.uninstall_hooks()
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    # After uninstall, original strict behavior is restored
    assert _StubGardenTask._garden_status(noisy_6000, guide=True) is None


def test_garden_status_handles_stage12_settlement_with_endless_hint_text():
    """Stage 12 clear settlement shows '通关后可以继续挑战无尽模式，阶段目标难度大幅提升'
    below '本周游历值 已达到上限', which breaks upstream GARDEN_CAP.fullmatch(after).
    Hook must isolate the same-row (本周游历值, 已达到上限 / N/6000) pair cleanly.
    """
    import re
    import sys
    import types
    import plugins.headless_cloud.garden_enhance as ge
    from plugins.headless_cloud import hooks

    class _OcrBox:
        def __init__(self, name: str, x: int, y: int, width: int, height: int, confidence: float = 1.0):
            self.name = name
            self.x = x
            self.y = y
            self.width = width
            self.height = height
            self.confidence = confidence

    class _StubGardenTask:
        GARDEN_TARGET_POINTS = 6000
        GARDEN_LABEL = re.compile(r"(?:本[周週])?[游遊][历歷]值|Weekly\s*(?:Points|Progress)", re.I)
        GARDEN_CAP = re.compile(r"已[达達]到?上限|Limit\s*Reached", re.I)

        @staticmethod
        def _garden_pair_matches(a, b, *, stacked, wide):
            if not hasattr(a, "x") or not hasattr(b, "x"):
                return True
            height = max(a.height, b.height)
            overlap = min(a.y + a.height, b.y + b.height) - max(a.y, b.y)
            if overlap >= min(a.height, b.height) / 2:
                return a.x < b.x and (wide or b.x <= a.x + a.width + height)
            return (
                stacked
                and a.y < b.y <= a.y + a.height + height
                and max(a.x, b.x) < min(a.x + a.width, b.x + b.width)
            )

        @classmethod
        def _garden_status(cls, texts, *, guide=False):
            boxes = list(texts or ())
            parts = [str(getattr(box, "name", box)).strip().replace("／", "/") for box in boxes]
            for i in range(1, len(parts)):
                split = parts[i - 1].endswith("/") or parts[i].startswith("/")
                if guide or split or cls.GARDEN_LABEL.fullmatch(parts[i - 1].rstrip(" :：")):
                    if not cls._garden_pair_matches(
                        boxes[i - 1],
                        boxes[i],
                        stacked=guide and not split,
                        wide=not guide and not split,
                    ):
                        return None
            text = re.sub(r"\s*/\s*", "/", " ".join(parts)).strip()
            fields = cls.GARDEN_LABEL.split(text)
            if len(fields) > 2 or text.count("/") > 1:
                return None
            if len(fields) == 2:
                before, after = (field.strip(" :：") for field in fields)
                if before and after and (
                    guide or "/" in before or cls.GARDEN_CAP.search(before) or re.fullmatch(r"[\d., +\-]+", before)
                ):
                    return None
                text = after or before
                if cls.GARDEN_CAP.fullmatch(text):
                    return True
            suffix = rf"/{cls.GARDEN_TARGET_POINTS}"
            if guide and len(fields) == 2:
                suffix = rf"(?:{suffix})?"
            score = re.fullmatch(rf"(0|[1-9][0-9]{{0,3}}){suffix}", text)
            if not score or int(score[1]) > cls.GARDEN_TARGET_POINTS:
                return None
            return int(score[1]) == cls.GARDEN_TARGET_POINTS

        def open_garden_weekly_page(self):
            pass

        def _choose_first_blessing(self):
            pass

        def run(self):
            pass

    # Exact OCR layout observed on 2026-12-29 14:11:36 / 14:14:42 / 14:44:41 Stage 12 victory screen
    stage12_capped = [
        _OcrBox("总天数", 800, 400, 96, 36, 1.00),
        _OcrBox("36", 1554, 400, 50, 36, 1.00),
        _OcrBox("Y", 1620, 402, 20, 28, 0.61),
        _OcrBox("累计达到最高收益", 800, 456, 224, 36, 1.00),
        _OcrBox("31010", 1495, 456, 108, 36, 1.00),
        _OcrBox("空", 1620, 460, 24, 28, 0.76),
        _OcrBox("最大日收益", 800, 512, 146, 36, 1.00),
        _OcrBox("2286", 1515, 512, 88, 36, 1.00),
        _OcrBox("本周游历值", 800, 566, 146, 36, 0.99),
        _OcrBox("已达到上限", 1455, 566, 148, 36, 1.00),
        _OcrBox("通关后可以继续挑战无尽模式，阶段目标难度大幅提升", 768, 632, 700, 34, 1.00),
        _OcrBox("通关阶段12，可获得6000游历值", 768, 672, 420, 34, 1.00),
    ]
    stage12_partial = [
        _OcrBox("总天数", 800, 400, 96, 36, 1.00),
        _OcrBox("36", 1554, 400, 50, 36, 1.00),
        _OcrBox("本周游历值", 800, 566, 146, 36, 1.00),
        _OcrBox("4000/6000", 1455, 566, 148, 36, 1.00),
        _OcrBox("通关后可以继续挑战无尽模式，阶段目标难度大幅提升", 768, 632, 700, 34, 1.00),
    ]

    # Upstream fails on both because of the trailing endless-mode hint line
    assert _StubGardenTask._garden_status(stage12_capped, guide=False) is None
    assert _StubGardenTask._garden_status(stage12_partial, guide=False) is None

    fake_garden_mod = types.ModuleType("src.task.GardenTask")
    fake_garden_mod.GardenTask = _StubGardenTask
    fake_one_mod = types.ModuleType("src.task.WWOneTimeTask")
    fake_one_mod.WWOneTimeTask = type("WWOneTimeTask", (), {"run": staticmethod(lambda self: None)})
    saved_mods = {k: sys.modules.get(k) for k in ("src.task.GardenTask", "src.task.WWOneTimeTask")}
    sys.modules["src.task.GardenTask"] = fake_garden_mod
    sys.modules["src.task.WWOneTimeTask"] = fake_one_mod
    try:
        ge.install_garden_task_hook(hooks._patch)
        assert _StubGardenTask._garden_status(stage12_capped, guide=False) is True
        assert _StubGardenTask._garden_status(stage12_partial, guide=False) is False
        # Text-only settlement fallback also works
        assert _StubGardenTask._garden_status(
            ["总天数", "36", "本周游历值", "已达到上限", "通关后可以继续挑战无尽模式"],
            guide=False,
        ) is True
        # Negative case: no valid value on the 本周游历值 row -> still None
        assert _StubGardenTask._garden_status(
            [
                _OcrBox("本周游历值", 800, 566, 146, 36, 1.00),
                _OcrBox("通关后可以继续挑战无尽模式", 768, 632, 700, 34, 1.00),
            ],
            guide=False,
        ) is None
    finally:
        hooks.uninstall_hooks()
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_kuro_start_game_and_wait_retries_transient_code_1725(monkeypatch):
    """CommonStartGame transient code=1725 should retry with backoff before failing."""
    import plugins.headless_cloud.native_stream as ns

    monkeypatch.setattr(ns, "KURO_START_RETRY_DELAY_SEC", 0.0)
    client = ns.KuroCloudHttpClient({"cuid": "u1", "token": "t1"})
    calls = {"n": 0}

    def _fake_start_game(**_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            err = ns.NativeStreamError("Kuro Cloud API /GamePlay/CommonStartGame 失败 (code=1725): 开始游戏失败，请稍后重试")
            err.api_code = 1725
            raise err
        return {
            "providerType": ns.PROVIDER_TYPE_WELINK,
            "sdkParams": json.dumps({"appId": "a1", "clientId": "c1", "token": "tk", "sign": "sg"}),
        }

    monkeypatch.setattr(client, "start_game", _fake_start_game)
    monkeypatch.setattr(client, "_has_dispatch_ready", lambda data: True)
    monkeypatch.setattr(client, "extract_welink_dispatch", lambda data, **_kw: {"ok": True, "calls": calls["n"]})

    res = client.start_game_and_wait(timeout=5.0)
    assert res == {"ok": True, "calls": 2}
    assert calls["n"] == 2





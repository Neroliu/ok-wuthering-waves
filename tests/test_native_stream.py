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
from plugins.headless_cloud.hooks import _handle_cloud_dom_disconnect, _is_cloud_web_lobby
from plugins.headless_cloud.native_stream import (
    CGMF_FORMAT_BGR24,
    CGMF_MAGIC,
    CgmSidecarClient,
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
        calls.append(
            {
                "method": method.upper(),
                "path": parsed.path,
                "query": dict(urllib.parse.parse_qsl(parsed.query)),
                "headers": dict(headers or {}),
                "body": json.loads(body.decode("utf-8")) if body else None,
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

    # LevelDB fallback when .enc is absent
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


# ── 2. KuroCloudHttpClient tests ──


def test_kuro_http_client_welink_login_wallet_node_queue_flow():
    queue_polls = {"n": 0}
    welink_dispatch = {
        "providerType": PROVIDER_TYPE_WELINK,
        "dispatchResult": json.dumps(
            {
                "wsUrl": "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy",
                "gsIp": "10.20.30.40",
                "webRtcPort": 18888,
                "ispUrl": "https://paas-sdk.vlinkcloud.cn",
                "packedData": "PACKED_PAYLOAD_ABC",
                "sdpInfo": {"iceServers": []},
                "auth": "welink-auth-token",
                "verify": "welink-verify-sig",
            }
        ),
    }

    def _queue_info(_call: dict[str, Any]) -> dict[str, Any]:
        queue_polls["n"] += 1
        if queue_polls["n"] == 1:
            return {"code": 0, "data": {"status": "queuing", "rank": 3, "eta": "30s"}}
        return {"code": 0, "data": {"status": "ready", **welink_dispatch}}

    transport, calls = _make_fake_kuro_transport(
        {
            ("POST", "/Login/Login"): {"code": 0, "data": {"token": "cloud-session-token", "username": "RoverCN"}},
            ("GET", "/Message/WalletInfo"): {
                "code": 0,
                "data": {"hasPass": True, "passName": "畅玩卡", "cardRemainDays": 12, "freeMinutes": 60, "paidMinutes": 30},
            },
            ("GET", "/GamePlay/NodeList"): {
                "code": 0,
                "data": [
                    {"nodeId": "node-tc", "providerType": PROVIDER_TYPE_TENCENT_GAMEMATRIX, "queueCount": 0, "latency": 10},
                    {"nodeId": "node-wl-busy", "providerType": PROVIDER_TYPE_WELINK, "queueCount": 20, "latency": 40},
                    {"nodeId": "node-wl-best", "providerType": PROVIDER_TYPE_WELINK, "queueCount": 2, "latency": 15},
                ],
            },
            ("POST", "/GamePlay/CommonStartGame"): {"code": 0, "data": {"queueId": "q-42", "status": "queuing"}},
            ("GET", "/GamePlay/CommonQueueInfo"): _queue_info,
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

    quota = client.get_wallet_info(raise_if_exhausted=True)
    assert quota["checked"] is True
    assert quota["has_pass"] is True
    assert quota["pass_days_left"] == 12
    assert quota["remaining_minutes"] == 90
    assert quota["can_play"] is True
    assert quota["exhausted"] is False

    nodes = client.get_node_list()
    preferred = client.select_preferred_node(nodes)
    assert preferred is not None
    assert preferred["nodeId"] == "node-wl-best"

    queue_updates: list[str] = []
    welink = client.start_game_and_wait(
        node=preferred,
        timeout=5.0,
        poll_interval=0.01,
        on_queue=lambda s, _d: queue_updates.append(s),
    )
    assert welink is not None
    assert welink["ws_url"] == "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy"
    assert welink["gs_ip"] == "10.20.30.40"
    assert welink["webrtc_port"] == 18888
    assert welink["gs_url"] == "ws://10.20.30.40:18888"
    assert welink["isp_url"] == "https://paas-sdk.vlinkcloud.cn"
    assert welink["packed_data"] == "PACKED_PAYLOAD_ABC"
    assert welink["sdp_info"] == {"iceServers": []}
    assert welink["auth"] == "welink-auth-token"
    assert welink["verify"] == "welink-verify-sig"
    assert queue_updates and "3" in queue_updates[0]

    # Verify required Kuro Cloud headers on every request
    for c in calls:
        assert c["headers"]["x-b3-traceid"] == "trace-fixed-777"
        assert c["headers"]["x-os"] == "web"
    assert calls[0]["headers"]["x-token"] == "sdk-tok-777"
    assert calls[1]["headers"]["x-token"] == "cloud-session-token"
    assert calls[3]["body"]["nodeId"] == "node-wl-best"


def test_kuro_http_client_wallet_zero_playtime_raises():
    transport, _ = _make_fake_kuro_transport(
        {
            ("GET", "/Message/WalletInfo"): {
                "code": 0,
                "data": {"hasPass": False, "freeMinutes": 0, "paidMinutes": 0},
            },
        }
    )
    client = KuroCloudHttpClient({"cuid": "c1", "token": "t1"}, http_request=transport)
    with pytest.raises(CloudPlaytimeExhaustedError) as exc_info:
        client.get_wallet_info(raise_if_exhausted=True)
    assert exc_info.value.cloud_quota["exhausted"] is True
    assert exc_info.value.cloud_quota["remaining_minutes"] == 0
    assert exc_info.value.cloud_quota["can_play"] is False

    # Also test seconds-based WalletInfo
    q_sec = parse_kuro_wallet_quota({"hasPass": False, "freeSeconds": 90, "paidSeconds": 0})
    assert q_sec["remaining_minutes"] == 2
    assert q_sec["exhausted"] is False


def test_kuro_http_client_tencent_provider_type_3_raises_unsupported_vendor():
    transport, calls = _make_fake_kuro_transport(
        {
            ("POST", "/GamePlay/CommonStartGame"): {"code": 0, "data": {"queueId": "q-tc-9"}},
            ("GET", "/GamePlay/CommonQueueInfo"): {
                "code": 0,
                "data": {
                    "status": "ready",
                    "providerType": PROVIDER_TYPE_TENCENT_GAMEMATRIX,
                    "dispatchResult": {"gamematrixSession": "tx-123"},
                },
            },
            ("POST", "/GamePlay/CancelQueue"): {"code": 0, "data": {}},
        }
    )
    client = KuroCloudHttpClient({"cuid": "c1", "token": "t1"}, http_request=transport)
    with pytest.raises(UnsupportedNativeVendorError) as exc_info:
        client.start_game_and_wait(timeout=3.0, poll_interval=0.01)
    assert exc_info.value.provider_type == 3
    assert "Tencent GameMatrix" in exc_info.value.provider_name
    assert any(c["path"] == "/GamePlay/CancelQueue" for c in calls)


def test_kuro_http_client_cancel_queue_on_stop_and_auth_or_maintenance_errors():
    stop_evt = threading.Event()

    def _always_queuing(_call: dict[str, Any]) -> dict[str, Any]:
        stop_evt.set()
        return {"code": 0, "data": {"status": "queuing", "rank": 5}}

    transport, calls = _make_fake_kuro_transport(
        {
            ("POST", "/GamePlay/CommonStartGame"): {"code": 0, "data": {"queueId": "q-stop"}},
            ("GET", "/GamePlay/CommonQueueInfo"): _always_queuing,
            ("POST", "/GamePlay/CancelQueue"): {"code": 0, "data": {}},
        }
    )
    client = KuroCloudHttpClient({"cuid": "c1", "token": "t1"}, http_request=transport)
    res = client.start_game_and_wait(timeout=5.0, poll_interval=0.01, stop_event=stop_evt)
    assert res is None
    assert any(c["path"] == "/GamePlay/CancelQueue" for c in calls)

    # 401 -> CloudLoginRequiredError
    t_auth, _ = _make_fake_kuro_transport({("POST", "/Login/Login"): (401, {"code": 401, "msg": "token expired"})})
    with pytest.raises(CloudLoginRequiredError):
        KuroCloudHttpClient({"cuid": "c1", "token": "expired"}, http_request=t_auth).login()

    # Maintenance -> ServerMaintenanceError
    t_maint, _ = _make_fake_kuro_transport({("POST", "/Login/Login"): {"code": 5000, "msg": "服务器正在维护中"}})
    with pytest.raises(ServerMaintenanceError):
        KuroCloudHttpClient({"cuid": "c1", "token": "t1"}, http_request=t_maint).login()


# ── 3. NativeStreamCaptureMethod + RequestLogin->OnCloudGameLogin + NativeStreamInteraction ──


def test_native_capture_and_interaction_against_mock_sidecar():
    server = _MockSidecarServer(token="sidecar-secret-42", width=8, height=4).start()
    server.events_to_push = [
        {
            "type": "game_data",
            "key": "RequestLogin",
            "payload": json.dumps({"TraceId": "rpc-trace-999"}),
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
            "sdp_info": {},
            "auth": "a1",
            "verify": "v1",
        }
        sdk_info = {"cuid": "cuid-888", "token": "sdk-token-888", "username": "rover888"}
        created = cap.start_session(welink_params, sdk_login_info=sdk_info, wait_streaming_timeout=3.0)
        assert created["session_id"] == "sess-1"
        assert cap.connected() is True
        assert cap.has_live_webrtc_video() is True
        assert cap.frame_source == "Native WeLink"

        # Verify POST /api/sessions payload
        assert len(server.created_sessions) == 1
        sess_req = server.created_sessions[0]
        assert sess_req["game_id"] == "okww"
        assert sess_req["protocol"] == "welink"
        assert sess_req["enable_audio"] is False
        assert sess_req["welink"]["packed_data"] == "PACKED"

        # Wait for in-band RequestLogin -> OnCloudGameLogin RPC reply via /events -> /game_data
        assert server.game_data_event.wait(timeout=3.0), "Expected OnCloudGameLogin game_data reply"
        deadline = time.monotonic() + 2.0
        while cap.login_replies_sent < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cap.login_replies_sent == 1
        gd = server.game_data[0]
        assert gd["key"] == "OnCloudGameLogin"
        gd_payload = json.loads(gd["payload"])
        assert gd_payload == {
            "token": "sdk-token-888",
            "cuid": "cuid-888",
            "username": "rover888",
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

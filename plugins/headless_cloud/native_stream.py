"""Native WeLink streaming adapter for OK-WW communicating with CloudGameManager's cgm-webrtc sidecar.

Implements:
- ``KuroCloudHttpClient``: Pure-HTTP Kuro Cloud Gaming control plane
  (``https://cloud-game-sh.aki-game.com``) using persisted ``sdkLoginInfo``
  (``cuid``, ``token``, ``username``): login, wallet/quota extraction, WeLink-preferred
  node selection, ``CommonStartGame`` + ``CommonQueueInfo`` polling (with
  ``CancelQueue`` on stop), and vendor dispatch inspection (WeLink ``providerType == 1``
  vs unsupported vendors such as Tencent GameMatrix ``providerType == 3``).
- ``CgmSidecarClient``: HTTP + stdlib RFC 6455 WebSocket client for ``cgm-webrtc``
  (``/health``, ``/api/sessions``, ``/status``, ``/frame.bgr``, ``/frame.jpg``,
  ``WS /video`` ``CGMF`` frames, ``/input``, ``WS /events``, ``/game_data``, ``DELETE``).
- ``NativeStreamCaptureMethod`` & ``NativeStreamInteraction``: Drop-in replacements for
  ``HeadlessBrowserCaptureMethod`` and ``ok.device.interaction.BrowserInteraction`` using
  only the Python standard library with lazy ``numpy``/``cv2``/``PIL`` imports.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    CloudPlaytimeExhaustedError,
    HeadlessCloudError,
    ServerMaintenanceError,
)
from plugins.headless_cloud.config_overlay import DEFAULT_MAINTENANCE_KEYWORDS, decrypt_secret
from plugins.headless_cloud.headless_browser import (
    CaptureBusyException,
    _OkBaseCaptureMethod,
    resolve_profile_dir,
    sanitize_account_tag,
)
from plugins.headless_cloud.kuro_cloud import (
    CLOUD_NO_PLAYTIME_MESSAGE,
    _format_minutes_cn,
    default_cloud_quota,
)

logger = logging.getLogger("headless_cloud.native")

DEFAULT_KURO_CLOUD_API_BASE = "https://cloud-game-sh.aki-game.com"
DEFAULT_KURO_APP_VERSION = "3.4.0"
DEFAULT_KURO_PLATFORM = "web-pc"
DEFAULT_WELINK_SIGNALING_URL = "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy"
DEFAULT_WELINK_TENANT_KEY = "1853717215719854081"
DEFAULT_WELINK_GAME_ID = "1853717365355843585600007"
DEFAULT_WELINK_ISP_URL = "https://paas-sdk.vlinkcloud.cn"
DEFAULT_WELINK_PING_CONFIG_URL = (
    "https://paas-sdk-config.vlinkcloud.cn/ping/4120124b338103132c4ac2f6b19e8e52.html"
)
DEFAULT_WELINK_CLIENT_VER = "5.15.2.260605093408-wlweb-release"
DEFAULT_WELINK_CODEC_H264 = 18
DEFAULT_WELINK_FALLBACK_NODE_IDS: tuple[str, ...] = ("2001010", "2001021", "2001027")
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PROVIDER_TYPE_WELINK = 1
PROVIDER_TYPE_HUOSHAN = 2
PROVIDER_TYPE_TENCENT_GAMEMATRIX = 3
PROVIDER_NAMES: dict[int, str] = {
    1: "WeLink",
    2: "Huoshan",
    3: "Tencent GameMatrix",
}

KURO_CODE_SUCCESS = 0
KURO_CODE_QUEUING = 1712
KURO_CODE_START_RETRYABLE = (1725,)
KURO_START_RETRY_MAX = 2
KURO_START_RETRY_DELAY_SEC = 3.0
KURO_MAINTENANCE_CODES = frozenset({304, 305})
KURO_AUTH_ERROR_CODES = frozenset({315, 317, 319, 320, 401, 403, 10001, 10002, 20001})

PAY_TYPE_FREE = 1
PAY_TYPE_PAY = 2
PAY_TYPE_CARD = 3
PAY_TYPE_EXPERIENCE = 4

REGION_SELECT_MODEL_DEFAULT = 0
REGION_SELECT_MODEL_LOW_DELAY = 1
REGION_SELECT_MODEL_FAST_ENTER = 2

_LEVELDB_TABLE_MAGIC = b"\x57\xfb\x80\x8b\x24\x75\x47\xdb"
_SNAPPY_MAX_UNCOMPRESSED_BYTES = 16 * 1024 * 1024
_DID_VALUE_RE = re.compile(r"^[0-9a-fA-F-]{16,64}$")

CGMF_MAGIC = b"CGMF"
CGMF_HEADER_SIZE = 20
CGMF_FORMAT_BGR24 = 1

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_AUTH_ERROR_KEYWORDS = (
    "登录",
    "token",
    "未登录",
    "过期",
    "失效",
    "unauthorized",
    "invalid token",
    "auth",
    "重新登录",
)
_NO_PLAYTIME_KEYWORDS = (
    "时长不足",
    "时长为0",
    "时长已用完",
    "可用时长为0",
    "没有可用时长",
    "余额不足",
    "insufficient",
    "no playtime",
)

try:
    from ok.device.interaction_methods.base import BaseInteraction as _OkBaseInteraction
except ImportError:

    class _OkBaseInteraction:  # type: ignore[no-redef]
        KEY_LOG_INTERVAL = 1.0

        def __init__(self, capture: Any):
            self.capture = capture
            self._last_key_log_times: dict[str, float] = {}

        def should_capture(self) -> bool:
            return True

        def on_run(self) -> None:
            pass

        def on_destroy(self) -> None:
            pass

        def back(self) -> None:
            self.send_key("esc")


# ── Exceptions ──


class NativeStreamError(HeadlessCloudError):
    """Base error for native streaming control-plane or sidecar failures."""


class NativeSidecarUnavailableError(NativeStreamError):
    """Raised when the cgm-webrtc sidecar URL is missing, unreachable, or lacks WeLink support."""


class UnsupportedNativeVendorError(NativeStreamError):
    """Raised when Kuro Cloud dispatches a non-WeLink vendor (e.g., Tencent GameMatrix providerType=3)."""

    def __init__(
        self,
        provider_type: int | str | None,
        *,
        message: str = "",
        dispatch_data: dict[str, Any] | None = None,
    ):
        self.provider_type = provider_type
        try:
            ptype_int = int(provider_type) if provider_type is not None else None
        except (TypeError, ValueError):
            ptype_int = None
        self.provider_name = PROVIDER_NAMES.get(ptype_int, f"providerType={provider_type}") if ptype_int is not None else "unknown"
        self.dispatch_data: dict[str, Any] = dict(dispatch_data) if isinstance(dispatch_data, dict) else {}
        if not message:
            message = (
                f"Kuro Cloud dispatched unsupported native vendor providerType={provider_type} "
                f"({self.provider_name}); falling back to browser mode"
            )
        super().__init__(message)


# ── Low-level HTTP, CGMF, and stdlib RFC 6455 WebSocket helpers ──


@dataclass
class NativeRawFrame:
    """Bare-Python BGR24 frame representation used only when numpy is unavailable."""

    width: int
    height: int
    data: bytes
    seq: int = 0
    format: str = "bgr24"

    @property
    def shape(self) -> tuple[int, int, int]:
        return (self.height, self.width, 3)

    def __len__(self) -> int:
        return len(self.data)

    def __bytes__(self) -> bytes:
        return self.data


def parse_cgmf_frame(data: bytes) -> tuple[int, int, int, int, bytes]:
    """Parse a cgm-webrtc CGMF binary video frame.

    Layout: ``[4B 'CGMF'][4B width LE][4B height LE][4B seq LE][4B fmt LE][BGR24 bytes]``.
    """
    if len(data) < CGMF_HEADER_SIZE:
        raise ValueError(f"CGMF frame too short ({len(data)} bytes)")
    magic = data[:4]
    if magic != CGMF_MAGIC:
        raise ValueError(f"Invalid CGMF magic: {magic!r}")
    width, height, seq, fmt = struct.unpack("<IIII", data[4:CGMF_HEADER_SIZE])
    payload = data[CGMF_HEADER_SIZE:]
    if fmt == CGMF_FORMAT_BGR24:
        expected = width * height * 3
        if expected <= 0 or len(payload) < expected:
            raise ValueError(
                f"CGMF BGR24 payload truncated: got {len(payload)}, expected {expected} ({width}x{height})"
            )
        payload = payload[:expected]
    return width, height, seq, fmt, payload


def bgr_bytes_to_frame(raw: bytes, width: int, height: int, *, seq: int = 0) -> Any:
    """Convert raw BGR24 bytes into a ``(H, W, 3)`` uint8 numpy ndarray (or ``NativeRawFrame`` if numpy is absent)."""
    w = int(width)
    h = int(height)
    expected = w * h * 3
    if w <= 0 or h <= 0 or len(raw) < expected:
        return None
    buf = raw[:expected]
    try:
        import numpy as np

        arr = np.frombuffer(buf, dtype=np.uint8)
        return arr.reshape((h, w, 3)).copy()
    except ImportError:
        return NativeRawFrame(width=w, height=h, data=bytes(buf), seq=int(seq))


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        return False
    return host in _LOOPBACK_HOSTS


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict[str, str], bytes]:
    """Perform a stdlib HTTP request bypassing proxies automatically for loopback URLs."""
    req = urllib.request.Request(url=url, data=body, headers=dict(headers or {}), method=method.upper())
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if _is_loopback_url(url)
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            return status, resp_headers, resp.read()
    except urllib.error.HTTPError as err:
        resp_headers = {str(k).lower(): str(v) for k, v in (err.headers.items() if err.headers else [])}
        try:
            payload = err.read()
        except Exception:
            payload = b""
        return int(err.code), resp_headers, payload


class _SimpleWebSocket:
    """Minimal stdlib-only RFC 6455 WebSocket client (supports ws://, wss://, text, binary, ping/pong)."""

    def __init__(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
    ):
        self.url = url
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self._closed = False
        self._connect(url, headers=headers or {}, timeout=timeout)

    def _connect(self, url: str, *, headers: dict[str, str], timeout: float) -> None:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in ("ws", "wss"):
            raise ValueError(f"Unsupported WebSocket scheme: {scheme!r}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=timeout)
        if scheme == "wss":
            ctx = ssl.create_default_context()
            sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock
        sock.settimeout(timeout)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = f"{host}:{port}" if parsed.port else host
        req_lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
        ]
        for k, v in headers.items():
            req_lines.append(f"{k}: {v}")
        req_lines.append("")
        req_lines.append("")
        sock.sendall("\r\n".join(req_lines).encode("utf-8"))

        header_buf = bytearray()
        while b"\r\n\r\n" not in header_buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise ConnectionError("WebSocket handshake closed before response headers")
            header_buf.extend(chunk)
            if len(header_buf) > 65536:
                sock.close()
                raise ConnectionError("WebSocket handshake headers too large")

        head_end = header_buf.index(b"\r\n\r\n")
        head_bytes = bytes(header_buf[:head_end])
        extra = header_buf[head_end + 4 :]
        if extra:
            self._buf.extend(extra)

        lines = head_bytes.decode("iso-8859-1", errors="replace").split("\r\n")
        if not lines or " 101 " not in lines[0]:
            sock.close()
            raise ConnectionError(f"WebSocket handshake failed: {lines[0] if lines else 'empty'}")

        resp_headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                resp_headers[k.strip().lower()] = v.strip()

        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        actual_accept = resp_headers.get("sec-websocket-accept", "")
        if actual_accept and actual_accept != expected_accept:
            sock.close()
            raise ConnectionError("Invalid Sec-WebSocket-Accept in WebSocket handshake")

        self._sock = sock

    def _recv_exact(self, n: int, timeout: float | None = None) -> bytes:
        sock = self._sock
        if sock is None or self._closed:
            raise ConnectionError("WebSocket is closed")
        if timeout is not None:
            sock.settimeout(timeout)
        while len(self._buf) < n:
            chunk = sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("WebSocket connection closed by peer")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        with self._send_lock:
            sock = self._sock
            if sock is None or self._closed:
                raise ConnectionError("WebSocket is closed")
            mask_key = os.urandom(4)
            length = len(payload)
            header = bytearray([0x80 | (opcode & 0x0F)])
            if length < 126:
                header.append(0x80 | length)
            elif length < 65536:
                header.append(0x80 | 126)
                header.extend(struct.pack("!H", length))
            else:
                header.append(0x80 | 127)
                header.extend(struct.pack("!Q", length))
            header.extend(mask_key)
            masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        self._send_frame(0x2, bytes(data))

    def recv(self, timeout: float | None = 5.0) -> str | bytes | None:
        """Receive one complete WebSocket message (str for text, bytes for binary, None on close)."""
        fragments: list[bytes] = []
        message_opcode: int | None = None
        while True:
            first2 = self._recv_exact(2, timeout=timeout)
            b1, b2 = first2[0], first2[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2, timeout=timeout))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8, timeout=timeout))[0]
            mask_key = self._recv_exact(4, timeout=timeout) if masked else b""
            payload = self._recv_exact(length, timeout=timeout) if length > 0 else b""
            if masked and mask_key:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                try:
                    self._send_frame(0x8, b"")
                except Exception:
                    pass
                self.close()
                return None
            if opcode == 0x9:  # Ping -> Pong
                try:
                    self._send_frame(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # Pong
                continue

            if opcode != 0x0:
                message_opcode = opcode
                fragments = [payload]
            else:
                fragments.append(payload)

            if fin:
                full = b"".join(fragments)
                if message_opcode == 0x1:
                    return full.decode("utf-8", errors="replace")
                return full

    def close(self) -> None:
        self._closed = True
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass


# ── Persisted sdkLoginInfo extraction ──


def _normalize_sdk_login_info(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    if isinstance(raw.get("sdkLoginInfo"), dict):
        raw = raw["sdkLoginInfo"]
    token = str(raw.get("token") or "").strip()
    cuid = str(raw.get("cuid") or "").strip()
    if not token or not cuid:
        return None
    out = dict(raw)
    out["token"] = token
    out["cuid"] = cuid
    username = str(
        raw.get("username")
        or raw.get("userName")
        or raw.get("nickname")
        or raw.get("phone")
        or cuid
    ).strip()
    out["username"] = username
    return out


def _snappy_decompress(src: bytes, *, max_len: int = _SNAPPY_MAX_UNCOMPRESSED_BYTES) -> bytes | None:
    """Minimal stdlib Snappy block decompressor for reading Chromium LevelDB ``.ldb`` data blocks."""
    n = len(src)
    if n == 0:
        return None
    pos = 0
    uncompressed_len = 0
    shift = 0
    while pos < n and shift < 35:
        b = src[pos]
        pos += 1
        uncompressed_len |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    else:
        return None
    if uncompressed_len <= 0 or uncompressed_len > max_len:
        return None

    out = bytearray()
    while pos < n and len(out) < uncompressed_len:
        tag = src[pos]
        pos += 1
        tag_type = tag & 0x03
        if tag_type == 0:
            lit_len = (tag >> 2) + 1
            if lit_len > 60:
                extra = lit_len - 60
                if pos + extra > n:
                    return None
                lit_len = int.from_bytes(src[pos : pos + extra], "little") + 1
                pos += extra
            if pos + lit_len > n or len(out) + lit_len > uncompressed_len:
                return None
            out.extend(src[pos : pos + lit_len])
            pos += lit_len
        else:
            if tag_type == 1:
                length = ((tag >> 2) & 0x07) + 4
                if pos >= n:
                    return None
                offset = ((tag & 0xE0) << 3) | src[pos]
                pos += 1
            elif tag_type == 2:
                length = (tag >> 2) + 1
                if pos + 2 > n:
                    return None
                offset = src[pos] | (src[pos + 1] << 8)
                pos += 2
            else:
                length = (tag >> 2) + 1
                if pos + 4 > n:
                    return None
                offset = int.from_bytes(src[pos : pos + 4], "little")
                pos += 4
            if offset <= 0 or offset > len(out) or len(out) + length > uncompressed_len:
                return None
            if offset >= length:
                start = len(out) - offset
                out.extend(out[start : start + length])
            else:
                for _ in range(length):
                    out.append(out[-offset])
    return bytes(out) if len(out) == uncompressed_len else None


def _decode_leveldb_sstable_blocks(blob: bytes) -> list[bytes]:
    """Extract and decompress LevelDB SSTable data blocks (for Chromium ``.ldb`` files)."""
    if len(blob) < 48 or blob[-8:] != _LEVELDB_TABLE_MAGIC:
        return []
    blocks: list[bytes] = []
    footer = blob[-48:-8]

    def _read_varint(buf: bytes, idx: int) -> tuple[int, int] | None:
        val = 0
        shift = 0
        while idx < len(buf) and shift < 64:
            b = buf[idx]
            idx += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                return val, idx
            shift += 7
        return None

    def _read_handle(buf: bytes, idx: int) -> tuple[int, int, int] | None:
        r1 = _read_varint(buf, idx)
        if r1 is None:
            return None
        off, idx = r1
        r2 = _read_varint(buf, idx)
        if r2 is None:
            return None
        sz, idx = r2
        return off, sz, idx

    def _read_block(off: int, sz: int) -> bytes | None:
        if off < 0 or sz <= 0 or off + sz + 5 > len(blob):
            return None
        raw = blob[off : off + sz]
        comp_type = blob[off + sz]
        if comp_type == 0:
            return raw
        if comp_type == 1:
            return _snappy_decompress(raw)
        return None

    meta_h = _read_handle(footer, 0)
    if meta_h is None:
        return blocks
    idx_h = _read_handle(footer, meta_h[2])
    if idx_h is None:
        return blocks
    index_block = _read_block(idx_h[0], idx_h[1])
    if not index_block or len(index_block) < 4:
        return blocks

    num_restarts = struct.unpack_from("<I", index_block, len(index_block) - 4)[0]
    entries_end = len(index_block) - 4 - num_restarts * 4
    if entries_end <= 0:
        return blocks

    pos = 0
    while pos < entries_end and len(blocks) < 256:
        r_shared = _read_varint(index_block, pos)
        if r_shared is None:
            break
        _, pos = r_shared
        r_non_shared = _read_varint(index_block, pos)
        if r_non_shared is None:
            break
        non_shared, pos = r_non_shared
        r_val_len = _read_varint(index_block, pos)
        if r_val_len is None:
            break
        val_len, pos = r_val_len
        pos += non_shared
        if pos + val_len > entries_end:
            break
        val_slice = index_block[pos : pos + val_len]
        pos += val_len
        bh = _read_handle(val_slice, 0)
        if bh is None:
            continue
        data_block = _read_block(bh[0], bh[1])
        if data_block:
            blocks.append(data_block)
    return blocks


def _extract_json_object_at(text: str, open_brace_idx: int) -> str | None:
    """Extract a balanced JSON object starting at ``open_brace_idx`` (handling escaped strings)."""
    if open_brace_idx < 0 or open_brace_idx >= len(text) or text[open_brace_idx] != "{":
        return None
    depth = 0
    in_str = False
    escaped = False
    limit = min(len(text), open_brace_idx + 16384)
    for idx in range(open_brace_idx, limit):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[open_brace_idx : idx + 1]
    return None


def _extract_sdk_login_info_from_text(text: str) -> dict[str, Any] | None:
    """Scan decoded text (from UTF-8 or UTF-16LE LevelDB payload) for ``sdkLoginInfo`` JSON."""
    if not text or '"sdkLoginInfo"' not in text:
        return None
    key_pattern = re.compile(r'"sdkLoginInfo"\s*:\s*\{')
    matches = list(key_pattern.finditer(text))
    for m in reversed(matches):
        brace_pos = text.find("{", m.start())
        obj_str = _extract_json_object_at(text, brace_pos)
        if not obj_str:
            continue
        try:
            parsed = json.loads(obj_str)
        except Exception:
            continue
        info = _normalize_sdk_login_info(parsed)
        if info is not None:
            return info
    return None


def _extract_did_from_bytes(raw: bytes) -> str:
    """Extract persisted ``useMcCloudGameDid`` UUID from Chromium LevelDB bytes (ASCII or UTF-16LE)."""
    if not raw:
        return ""
    m_ascii = re.search(rb"useMcCloudGameDid[^0-9a-fA-F]{1,8}([0-9a-fA-F-]{16,64})", raw)
    if m_ascii:
        cand = m_ascii.group(1).decode("ascii", errors="ignore").strip()
        if _DID_VALUE_RE.match(cand):
            return cand
    marker_ascii = b"useMcCloudGameDid"
    pos = raw.rfind(marker_ascii)
    if pos >= 0:
        tail = raw[pos + len(marker_ascii) : pos + len(marker_ascii) + 160]
        # Chromium stores UTF-16LE values after a 0x00 prefix byte
        nul_idx = tail.find(b"\x00")
        if nul_idx >= 0 and nul_idx + 3 < len(tail):
            sub = tail[nul_idx + 1 :]
            sub = sub[: len(sub) - (len(sub) % 2)]
            dec = sub.decode("utf-16le", errors="ignore")
            m_u = re.match(r"([0-9a-fA-F-]{16,64})", dec)
            if m_u and _DID_VALUE_RE.match(m_u.group(1)):
                return m_u.group(1)
    return ""


def _extract_sdk_login_info_from_bytes(raw: bytes) -> dict[str, Any] | None:
    """Extract ``sdkLoginInfo`` from raw LevelDB bytes, supporting both ASCII/UTF-8 and UTF-16LE."""
    if not raw:
        return None
    marker_u8 = b'"sdkLoginInfo"'
    marker_u16 = '"sdkLoginInfo"'.encode("utf-16le")

    def _try_u8() -> dict[str, Any] | None:
        if marker_u8 not in raw:
            return None
        return _extract_sdk_login_info_from_text(raw.decode("utf-8", errors="ignore"))

    def _try_u16() -> dict[str, Any] | None:
        search_end = len(raw)
        while search_end > 0:
            idx = raw.rfind(marker_u16, 0, search_end)
            if idx < 0:
                break
            chunk = raw[idx : min(len(raw), idx + 16384)]
            chunk = chunk[: len(chunk) - (len(chunk) % 2)]
            info = _extract_sdk_login_info_from_text(chunk.decode("utf-16le", errors="ignore"))
            if info is not None:
                return info
            search_end = idx
        return None

    pos_u8 = raw.rfind(marker_u8)
    pos_u16 = raw.rfind(marker_u16)
    if pos_u16 > pos_u8:
        return _try_u16() or _try_u8()
    return _try_u8() or _try_u16()


def _extract_sdk_login_info_from_storage_state(state: Any) -> dict[str, Any] | None:
    if not isinstance(state, dict):
        return None
    direct = _normalize_sdk_login_info(state)
    if direct is not None:
        return direct

    found_did = ""
    found_info: dict[str, Any] | None = None

    # Check merged live localStorage map (written by CDP-aware export_storage_state)
    top_ls = state.get("local_storage")
    if isinstance(top_ls, dict):
        raw_did = str(top_ls.get("useMcCloudGameDid") or "").strip()
        if raw_did and _DID_VALUE_RE.match(raw_did):
            found_did = raw_did
        raw_store = top_ls.get("useMcCloudGameAppStore")
        if isinstance(raw_store, str) and raw_store.strip():
            try:
                parsed = json.loads(raw_store)
                info = _normalize_sdk_login_info(parsed)
                if info is not None:
                    found_info = info
            except Exception:
                pass

    # Check Playwright origins[*].localStorage
    for origin in state.get("origins") or []:
        if not isinstance(origin, dict):
            continue
        for item in origin.get("localStorage") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            raw_val = item.get("value")
            if name == "useMcCloudGameDid" and isinstance(raw_val, str) and not found_did:
                cand = raw_val.strip()
                if _DID_VALUE_RE.match(cand):
                    found_did = cand
                continue
            if name != "useMcCloudGameAppStore" or found_info is not None:
                continue
            if not isinstance(raw_val, str) or not raw_val.strip():
                continue
            try:
                parsed = json.loads(raw_val)
            except Exception:
                continue
            info = _normalize_sdk_login_info(parsed)
            if info is not None:
                found_info = info

    if found_info is not None:
        if found_did and not found_info.get("device_id"):
            found_info["device_id"] = found_did
        return found_info
    return None


def _scan_leveldb_for_sdk_login_info(profile_dir: Path) -> dict[str, Any] | None:
    leveldb_dirs = (
        profile_dir / "Default" / "Local Storage" / "leveldb",
        profile_dir / "Local Storage" / "leveldb",
    )
    leveldb_dir = next((d for d in leveldb_dirs if d.is_dir()), None)
    if leveldb_dir is None:
        return None
    candidates = sorted(
        (p for p in leveldb_dir.iterdir() if p.is_file() and p.suffix.lower() in (".log", ".ldb")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    found_info: dict[str, Any] | None = None
    found_did = ""
    for path in candidates[:16]:
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        blobs: list[bytes] = []
        if path.suffix.lower() == ".ldb":
            blocks = _decode_leveldb_sstable_blocks(raw)
            if blocks:
                blobs.extend(reversed(blocks))
            else:
                blobs.append(raw)
        else:
            blobs.append(raw)
        for blk in blobs:
            if not found_did:
                found_did = _extract_did_from_bytes(blk)
            if found_info is None:
                found_info = _extract_sdk_login_info_from_bytes(blk)
            if found_info is not None and found_did:
                break
        if found_info is not None and found_did:
            break
    if found_info is not None:
        if found_did and not found_info.get("device_id"):
            found_info["device_id"] = found_did
        return found_info
    return None


def load_persisted_sdk_login_info(
    account_tag: str = "default",
    *,
    sessions_dir: str | Path = "configs/cloud_sessions",
    key_path: str | Path | None = None,
    profile_root: str | Path | None = None,
) -> dict[str, Any] | None:
    """Load persisted Kuro ``sdkLoginInfo`` (``cuid``, ``token``, ``username``) for ``account_tag``.

    Search order:
    1. Encrypted Playwright session backup ``<sessions_dir>/<tag>.enc``
    2. Plain JSON session file ``<sessions_dir>/<tag>.json``
    3. Uncompressed Chromium LevelDB WAL/SSTable scan under ``<profile_root>/<tag>``
    """
    safe_tag = sanitize_account_tag(account_tag)
    s_dir = Path(sessions_dir)
    k_path = Path(key_path) if key_path is not None else s_dir.parent / ".headless_cloud.key"

    enc_file = s_dir / f"{safe_tag}.enc"
    if enc_file.is_file():
        try:
            decrypted = decrypt_secret(enc_file.read_text(encoding="utf-8").strip(), key_path=k_path)
            if decrypted:
                info = _extract_sdk_login_info_from_storage_state(json.loads(decrypted))
                if info is not None:
                    return info
        except Exception as err:
            logger.debug("Failed loading sdkLoginInfo from %s: %s", enc_file, err)

    json_file = s_dir / f"{safe_tag}.json"
    if json_file.is_file():
        try:
            info = _extract_sdk_login_info_from_storage_state(
                json.loads(json_file.read_text(encoding="utf-8"))
            )
            if info is not None:
                return info
        except Exception as err:
            logger.debug("Failed loading sdkLoginInfo from %s: %s", json_file, err)

    if profile_root:
        profile_dir = resolve_profile_dir(profile_root, safe_tag)
        info = _scan_leveldb_for_sdk_login_info(profile_dir)
        if info is not None:
            return info

    return None


# ── Kuro WalletInfo -> unified cloud_quota parser ──


def _to_nonneg_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num < 0:
        return None
    return int(round(num))


def _seconds_to_minutes(sec: int | None) -> int | None:
    if sec is None:
        return None
    return 0 if sec == 0 else (sec + 59) // 60


def _card_info_is_valid(card_obj: Any) -> tuple[bool, int, int, int, int]:
    """Check Kuro ``timeCardInfo`` / ``experienceCardInfo`` ``{day, hour, minute, second}``."""
    if not isinstance(card_obj, dict):
        return False, 0, 0, 0, 0
    day = _to_nonneg_int(card_obj.get("day")) or 0
    hour = _to_nonneg_int(card_obj.get("hour")) or 0
    minute = _to_nonneg_int(card_obj.get("minute")) or 0
    second = _to_nonneg_int(card_obj.get("second")) or 0
    return (day > 0 or hour > 0 or minute > 0 or second > 0), day, hour, minute, second


def parse_kuro_wallet_quota(wallet_data: dict[str, Any] | None) -> dict[str, Any]:
    """Parse Kuro Cloud ``/Message/WalletInfo`` payload into the unified ``cloud_quota`` schema.

    Supports both live Kuro Cloud v3.4.0 nested schema (``freeTimeInfo.leftSeconds``,
    ``payTimeInfo.leftSeconds``, ``timeCardInfo.{day,hour,minute,second}``,
    ``experienceCardInfo.{day,hour,minute,second}``, ``coin``) and legacy flat payloads.
    """
    quota = default_cloud_quota(supported=True)
    if not isinstance(wallet_data, dict) or not wallet_data:
        return quota

    # ── 1. Live Kuro Cloud v3.4.0 nested WalletInfo schema ──
    has_live_nested = any(
        isinstance(wallet_data.get(k), dict)
        for k in ("freeTimeInfo", "payTimeInfo", "timeCardInfo", "experienceCardInfo")
    )
    if has_live_nested:
        has_pass = False
        pass_name = ""
        pass_days_left: int | None = None
        pass_expire_text = ""

        exp_ok, exp_d, exp_h, exp_m, exp_s = _card_info_is_valid(wallet_data.get("experienceCardInfo"))
        card_ok, card_d, card_h, card_m, card_s = _card_info_is_valid(wallet_data.get("timeCardInfo"))
        if exp_ok:
            has_pass = True
            pass_name = "体验卡"
            pass_days_left = exp_d
            if exp_d > 0:
                pass_expire_text = f"剩余{exp_d}天{exp_h}小时" if exp_h > 0 else f"剩余{exp_d}天"
            elif exp_h > 0:
                pass_expire_text = f"剩余{exp_h}小时"
            else:
                pass_expire_text = "剩余<1小时"
        elif card_ok:
            has_pass = True
            pass_name = "畅玩卡"
            pass_days_left = card_d
            if card_d > 0:
                pass_expire_text = f"剩余{card_d}天"
            else:
                pass_expire_text = "剩余<1天"

        free_min: int | None = None
        free_info = wallet_data.get("freeTimeInfo")
        if isinstance(free_info, dict) and "leftSeconds" in free_info:
            raw_free_sec = free_info.get("leftSeconds")
            free_sec = _to_nonneg_int(raw_free_sec)
            free_min = _seconds_to_minutes(free_sec) if free_sec is not None else 0

        paid_min: int | None = None
        pay_debt = False
        pay_info = wallet_data.get("payTimeInfo")
        if isinstance(pay_info, dict) and "leftSeconds" in pay_info:
            raw_pay_sec = pay_info.get("leftSeconds")
            try:
                pay_sec_num = float(raw_pay_sec) if raw_pay_sec is not None and not isinstance(raw_pay_sec, bool) else 0.0
            except (TypeError, ValueError):
                pay_sec_num = 0.0
            if pay_sec_num < 0:
                pay_debt = True
                paid_min = 0
            else:
                paid_min = _seconds_to_minutes(int(round(pay_sec_num)))

        rem_min: int | None = None
        if free_min is not None or paid_min is not None:
            rem_min = (free_min or 0) + (paid_min or 0)

        can_play = (not pay_debt) and (has_pass or (rem_min is not None and rem_min > 0))
        exhausted = (not has_pass) and (pay_debt or (rem_min is not None and rem_min == 0))

        parts: list[str] = []
        if has_pass:
            parts.append(f"{pass_name or '畅玩卡'}({pass_expire_text or '生效中'})")
        else:
            parts.append("无畅玩卡")
        if rem_min is not None:
            parts.append(f"剩余{_format_minutes_cn(rem_min)}")
        if free_min is not None:
            parts.append(f"免费{_format_minutes_cn(free_min)}")
        if paid_min is not None:
            parts.append(f"库洛币/付费{_format_minutes_cn(paid_min)}")

        quota.update(
            {
                "supported": True,
                "checked": True,
                "has_pass": has_pass,
                "pass_name": pass_name,
                "pass_days_left": pass_days_left,
                "pass_expire_text": pass_expire_text,
                "remaining_minutes": rem_min,
                "free_minutes": free_min,
                "paid_minutes": paid_min,
                "remaining_text": _format_minutes_cn(rem_min) if rem_min is not None else "",
                "can_play": can_play,
                "exhausted": exhausted,
                "raw_summary": " | ".join(parts),
            }
        )
        return quota

    # ── 2. Fallback for flat / legacy WalletInfo payloads ──
    flat: dict[str, Any] = {}
    for k, v in wallet_data.items():
        flat[str(k)] = v
        if isinstance(v, dict):
            for nk, nv in v.items():
                flat.setdefault(str(nk), nv)

    lower_map = {k.lower(): v for k, v in flat.items()}

    def _pick(*names: str) -> Any:
        for name in names:
            if name in flat and flat[name] is not None:
                return flat[name]
            low = name.lower()
            if low in lower_map and lower_map[low] is not None:
                return lower_map[low]
        return None

    has_pass_opt: bool | None = None
    pass_name = str(_pick("passName", "cardName", "vipName", "playCardName") or "")
    pass_days_left = None
    pass_expire_text = ""

    raw_has_pass = _pick("hasPass", "has_pass", "isPass", "isUnlimited", "passActive", "hasPlayCard", "hasCard", "vip")
    if isinstance(raw_has_pass, bool):
        has_pass_opt = raw_has_pass
    elif isinstance(raw_has_pass, (int, float)) and raw_has_pass in (0, 1):
        has_pass_opt = bool(raw_has_pass)

    raw_days = _to_nonneg_int(_pick("passDaysLeft", "pass_days_left", "cardRemainDays", "remainDays", "daysLeft"))
    if raw_days is not None:
        pass_days_left = raw_days
        if has_pass_opt is None:
            has_pass_opt = raw_days > 0
        if raw_days > 0:
            pass_expire_text = f"剩余{raw_days}天"

    raw_exp = _pick("passExpireTime", "cardExpireTime", "expireTime", "passEndTime", "cardEndTime", "endTime")
    if raw_exp is not None and not isinstance(raw_exp, bool):
        exp_ts: float | None = None
        if isinstance(raw_exp, (int, float)) and raw_exp > 0:
            exp_ts = float(raw_exp) / 1000.0 if raw_exp > 10_000_000_000 else float(raw_exp)
        elif isinstance(raw_exp, str) and raw_exp.strip():
            s = raw_exp.strip()
            if s.isdigit():
                num = float(s)
                if num > 0:
                    exp_ts = num / 1000.0 if num > 10_000_000_000 else num
            else:
                pass_expire_text = pass_expire_text or s
        if exp_ts is not None:
            now_ts = time.time()
            if exp_ts > now_ts:
                has_pass_opt = True
                days = max(0, int((exp_ts - now_ts + 86399) // 86400))
                if pass_days_left is None:
                    pass_days_left = days
                dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc).date()
                pass_expire_text = pass_expire_text or f"有效期至{dt.isoformat()}"
            elif has_pass_opt is None:
                has_pass_opt = False
                pass_days_left = 0
                pass_expire_text = pass_expire_text or "已过期"

    if has_pass_opt and not pass_name:
        pass_name = "畅玩卡"

    # Extract free / paid / total playtime (respecting explicit *Seconds vs *Minutes fields)
    unit_is_seconds = str(_pick("timeUnit", "unit") or "").strip().lower() in ("s", "sec", "second", "seconds")

    free_sec = _to_nonneg_int(_pick("freeSeconds", "free_seconds", "freeSec", "giftSeconds"))
    paid_sec = _to_nonneg_int(_pick("paidSeconds", "paid_seconds", "coinSeconds", "buySeconds"))
    rem_sec = _to_nonneg_int(_pick("remainSeconds", "remainingSeconds", "remaining_seconds", "totalSeconds"))

    free_min = _seconds_to_minutes(free_sec) if free_sec is not None else None
    paid_min = _seconds_to_minutes(paid_sec) if paid_sec is not None else None
    rem_min = _seconds_to_minutes(rem_sec) if rem_sec is not None else None

    if free_min is None:
        v = _to_nonneg_int(_pick("freeMinutes", "free_minutes", "freeTime", "freeDuration", "giftTime", "giftMinutes"))
        free_min = _seconds_to_minutes(v) if (v is not None and unit_is_seconds) else v
    if paid_min is None:
        v = _to_nonneg_int(
            _pick("paidMinutes", "paid_minutes", "paidTime", "coinTime", "coinMinutes", "buyTime", "kuroCoinTime")
        )
        paid_min = _seconds_to_minutes(v) if (v is not None and unit_is_seconds) else v
    if rem_min is None:
        v = _to_nonneg_int(_pick("remainingMinutes", "remaining_minutes", "remainMinutes", "remainTime", "remainingTime", "totalTime", "totalMinutes", "playTime"))
        rem_min = _seconds_to_minutes(v) if (v is not None and unit_is_seconds) else v

    if rem_min is None and (free_min is not None or paid_min is not None):
        rem_min = (free_min or 0) + (paid_min or 0)

    checked = any(v is not None for v in (has_pass_opt, rem_min, free_min, paid_min))
    if not checked:
        return quota

    if has_pass_opt is None and (rem_min is not None or free_min is not None or paid_min is not None):
        has_pass_opt = False

    can_play_opt: bool | None = None
    exhausted = False
    if has_pass_opt is True:
        can_play_opt = True
        exhausted = False
    elif rem_min is not None:
        can_play_opt = rem_min > 0
        exhausted = (has_pass_opt is False) and (rem_min == 0)

    parts = []
    if has_pass_opt is True:
        parts.append(f"{pass_name or '畅玩卡'}({pass_expire_text or '生效中'})")
    elif has_pass_opt is False:
        parts.append("无畅玩卡")
    if rem_min is not None:
        parts.append(f"剩余{_format_minutes_cn(rem_min)}")
    if free_min is not None:
        parts.append(f"免费{_format_minutes_cn(free_min)}")
    if paid_min is not None:
        parts.append(f"库洛币/付费{_format_minutes_cn(paid_min)}")

    quota.update(
        {
            "supported": True,
            "checked": True,
            "has_pass": has_pass_opt,
            "pass_name": pass_name,
            "pass_days_left": pass_days_left,
            "pass_expire_text": pass_expire_text,
            "remaining_minutes": rem_min,
            "free_minutes": free_min,
            "paid_minutes": paid_min,
            "remaining_text": _format_minutes_cn(rem_min) if rem_min is not None else "",
            "can_play": can_play_opt,
            "exhausted": exhausted,
            "raw_summary": " | ".join(parts),
        }
    )
    return quota


# ── Kuro Cloud Pure-HTTP Control Plane ──


class KuroCloudHttpClient:
    """Pure-HTTP Kuro Cloud control plane client for ``https://cloud-game-sh.aki-game.com``."""

    def __init__(
        self,
        sdk_login_info: dict[str, Any],
        *,
        base_url: str = DEFAULT_KURO_CLOUD_API_BASE,
        timeout: float = 15.0,
        trace_id: str | None = None,
        device_id: str | None = None,
        http_request: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
    ):
        norm = _normalize_sdk_login_info(sdk_login_info)
        if norm is None:
            raise CloudLoginRequiredError("sdkLoginInfo 缺少有效的 cuid 或 token")
        self.sdk_login_info = norm
        self.cuid: str = norm["cuid"]
        self.sdk_token: str = norm["token"]
        self.username: str = norm["username"]
        self.cloud_token: str = ""
        self.unique_id: str = ""
        self.region_select_model: int | None = None
        self.base_url: str = base_url.rstrip("/")
        self.timeout: float = float(timeout)
        persisted_did = str(norm.get("device_id") or "").strip()
        self.device_id: str = (device_id or persisted_did or trace_id or str(uuid.uuid4())).strip()
        self.trace_id: str = (trace_id or self.device_id).strip()
        self._http_request = http_request or _http_request
        self._uses_default_http = http_request is None
        self.last_wallet_raw: dict[str, Any] = {}
        self.cloud_quota: dict[str, Any] = default_cloud_quota()
        self.last_queue_params: dict[str, Any] = {}
        self.last_ping_results: list[dict[str, Any]] = []
        self.last_scored_regions: list[dict[str, Any]] = []

    def _build_headers(self, *, has_body: bool = False, include_token: bool = True) -> dict[str, str]:
        headers = {
            "x-b3-traceid": self.trace_id,
            "x-os": "web",
            "Accept": "application/json",
            "Origin": "https://mc.kurogames.com",
            "Referer": "https://mc.kurogames.com/",
            "User-Agent": DEFAULT_USER_AGENT,
        }
        if include_token and self.cloud_token:
            headers["x-token"] = self.cloud_token
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: Any = None,
        allow_codes: tuple[int, ...] = (),
        include_token: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if query:
            clean_q = {str(k): str(v) for k, v in query.items() if v is not None and str(v) != ""}
            if clean_q:
                url = f"{url}?{urllib.parse.urlencode(clean_q)}"

        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        status, _resp_headers, raw = self._http_request(
            method,
            url,
            headers=self._build_headers(has_body=raw_body is not None, include_token=include_token),
            body=raw_body,
            timeout=self.timeout,
        )

        text = raw.decode("utf-8", errors="replace").strip()
        if status in (401, 403):
            raise CloudLoginRequiredError(f"Kuro Cloud API 鉴权失败 (HTTP {status}): {text[:200]}")
        if status >= 502:
            raise ServerMaintenanceError(f"Kuro Cloud API 返回 HTTP {status}", detail=text[:200])

        try:
            parsed = json.loads(text) if text else {}
        except Exception as err:
            raise NativeStreamError(f"Kuro Cloud API ({path}) 返回非 JSON 响应 (HTTP {status}): {text[:200]}") from err

        if not isinstance(parsed, dict):
            raise NativeStreamError(f"Kuro Cloud API ({path}) 响应格式无效: {type(parsed).__name__}")

        if status >= 400:
            msg = str(parsed.get("msg") or parsed.get("message") or f"HTTP {status}")
            self._raise_for_api_error(path, parsed.get("code", status), msg)

        code = parsed.get("code")
        if code is not None:
            try:
                code_int: int | None = int(code)
            except (TypeError, ValueError):
                code_int = None
            allowed_ints = {KURO_CODE_SUCCESS, 200, *allow_codes}
            if code_int not in allowed_ints:
                msg = str(parsed.get("msg") or parsed.get("message") or f"code={code}")
                self._raise_for_api_error(path, code, msg)

        return parsed

    @staticmethod
    def _raise_for_api_error(path: str, code: Any, message: str) -> None:
        try:
            code_int: int | None = int(code)
        except (TypeError, ValueError):
            code_int = None
        if code_int in KURO_MAINTENANCE_CODES:
            raise ServerMaintenanceError(f"云·鸣潮服务器维护中 ({path}, code={code})", detail=message)
        lowered = message.lower()
        for kw in DEFAULT_MAINTENANCE_KEYWORDS:
            if kw.lower() in lowered or kw in message:
                raise ServerMaintenanceError(f"云·鸣潮服务器维护中 ({path})", detail=message)
        if any(kw in lowered or kw in message for kw in _NO_PLAYTIME_KEYWORDS):
            raise CloudPlaytimeExhaustedError(CLOUD_NO_PLAYTIME_MESSAGE)
        if (
            code_int in KURO_AUTH_ERROR_CODES
            or (code_int is not None and 300 <= code_int <= 399)
            or any(kw in lowered or kw in message for kw in _AUTH_ERROR_KEYWORDS)
        ):
            raise CloudLoginRequiredError(f"云·鸣潮登录态已过期或无效 ({path}, code={code}): {message}")
        err = NativeStreamError(f"Kuro Cloud API {path} 失败 (code={code}): {message}")
        err.api_code = code_int  # type: ignore[attr-defined]
        raise err

    def login(self) -> dict[str, Any]:
        """Authenticate against ``POST /Login/Login`` using persisted ``sdkLoginInfo``."""
        payload = {
            "loginType": 1,
            "userId": self.cuid,
            "userName": self.username,
            "token": self.sdk_token,
            "deviceId": self.device_id,
            "platform": DEFAULT_KURO_PLATFORM,
            "appVersion": DEFAULT_KURO_APP_VERSION,
        }
        resp = self._request_json("POST", "/Login/Login", body=payload, include_token=False)
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        for key in ("token", "xToken", "accessToken", "sessionToken"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                self.cloud_token = val.strip()
                break
        if isinstance(data.get("username"), str) and data["username"].strip():
            self.username = data["username"].strip()
        elif isinstance(data.get("userName"), str) and data["userName"].strip():
            self.username = data["userName"].strip()
        if data.get("uniqueId") is not None:
            self.unique_id = str(data.get("uniqueId") or "").strip()
        if data.get("regionSelectModel") is not None:
            try:
                self.region_select_model = int(data["regionSelectModel"])
            except (TypeError, ValueError):
                pass
        if isinstance(data.get("walletData"), dict):
            self.last_wallet_raw = dict(data["walletData"])
            self.cloud_quota = parse_kuro_wallet_quota(data["walletData"])
        return dict(data)

    def ensure_region_select_model(self, select_model: int = REGION_SELECT_MODEL_FAST_ENTER) -> bool:
        """Set ``regionSelectModel`` (``2=FastEnter``) when Kuro account is still at ``0=Default``."""
        if self.region_select_model in (REGION_SELECT_MODEL_LOW_DELAY, REGION_SELECT_MODEL_FAST_ENTER):
            return True
        if self.region_select_model is None:
            return True
        try:
            self._request_json(
                "POST",
                "/GamePlay/CommonQueueSetRegionSelectModel",
                query={"selectModel": int(select_model)},
                body=None,
            )
            self.region_select_model = int(select_model)
            return True
        except Exception as err:
            logger.debug("CommonQueueSetRegionSelectModel(%s) failed (ignored): %s", select_model, err)
            return False

    def get_wallet_info(self, *, raise_if_exhausted: bool = False) -> dict[str, Any]:
        """Fetch ``GET /Message/WalletInfo`` and return the unified ``cloud_quota`` dict."""
        resp = self._request_json("GET", "/Message/WalletInfo")
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        self.last_wallet_raw = dict(data)
        quota = parse_kuro_wallet_quota(data)
        self.cloud_quota = dict(quota)
        if raise_if_exhausted and quota.get("exhausted") is True:
            raise CloudPlaytimeExhaustedError(CLOUD_NO_PLAYTIME_MESSAGE, cloud_quota=quota)
        return quota

    def get_node_list(self) -> list[dict[str, Any]]:
        """Fetch ``GET /GamePlay/NodeList`` and return available node descriptors."""
        resp = self._request_json("GET", "/GamePlay/NodeList")
        data = resp.get("data")
        if isinstance(data, list):
            return [dict(item) for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("nodeList", "nodes", "list", "items"):
                val = data.get(key)
                if isinstance(val, list):
                    return [dict(item) for item in val if isinstance(item, dict)]
        return []

    @staticmethod
    def _measure_tcp_delay_ms(host: str, port: int, timeout: float = 0.8) -> int:
        started = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=timeout):
                pass
            return max(1, int(round((time.monotonic() - started) * 1000.0)))
        except OSError:
            return 80

    def fetch_welink_ping_nodes(
        self,
        *,
        ping_config_url: str = DEFAULT_WELINK_PING_CONFIG_URL,
        measure_tcp: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch WeLink H5 ping node list and return ``[{"nodeId": ..., "delay": ...}, ...]``."""
        do_tcp = self._uses_default_http if measure_tcp is None else bool(measure_tcp)
        nodes_by_id: dict[str, tuple[str, int]] = {}
        try:
            status, _headers, raw = self._http_request(
                "GET",
                ping_config_url,
                headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"},
                timeout=min(self.timeout, 5.0),
            )
            if status == 200 and raw:
                cfg = json.loads(raw.decode("utf-8", errors="replace"))
                for line in (cfg.get("lines") if isinstance(cfg, dict) else None) or []:
                    if not isinstance(line, dict):
                        continue
                    if line.get("status") not in (None, 1, "1", True):
                        continue
                    nid = str(line.get("nodeId") or "").strip()
                    if not nid or nid in nodes_by_id:
                        continue
                    addr = str(line.get("lineH5Addr") or "").strip()
                    port = _to_nonneg_int(line.get("lineH5Port")) or 443
                    nodes_by_id[nid] = (addr, port)
        except Exception as err:
            logger.debug("Fetching WeLink ping config failed (%s); using fallback nodes: %s", ping_config_url, err)

        if not nodes_by_id:
            for nid in DEFAULT_WELINK_FALLBACK_NODE_IDS:
                nodes_by_id[nid] = ("", 443)

        delays: list[dict[str, Any]] = []
        ping_results: list[dict[str, Any]] = []
        for nid, (addr, port) in nodes_by_id.items():
            delay_ms = self._measure_tcp_delay_ms(addr, port) if (do_tcp and addr) else 35
            delays.append({"nodeId": nid, "delay": int(delay_ms)})
            ping_results.append({"nodeId": nid, "result": int(delay_ms)})
        self.last_ping_results = ping_results
        return delays

    def get_region_to_score(self, node_delays: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Call ``POST /GamePlay/GetRegionToScore`` with WeLink node latencies (omitting Tencent)."""
        body = [
            {"nodeId": str(item["nodeId"]), "delay": int(item.get("delay", 50))}
            for item in (node_delays or [])
            if isinstance(item, dict) and str(item.get("nodeId") or "").strip()
        ]
        resp = self._request_json("POST", "/GamePlay/GetRegionToScore", body=body)
        data = resp.get("data")
        regions: list[dict[str, Any]] = []
        if isinstance(data, list):
            regions = [dict(item) for item in data if isinstance(item, dict)]
        # Match live fh() / ph() ordering: regionState asc, then regionDelay asc
        regions.sort(
            key=lambda r: (
                _to_nonneg_int(r.get("regionState")) if r.get("regionState") is not None else 999,
                _to_nonneg_int(r.get("regionDelay")) if r.get("regionDelay") is not None else 9999,
            )
        )
        self.last_scored_regions = regions
        return regions

    def _resolve_pay_type(self) -> int:
        """Compute Kuro ``CommonStartGame`` ``payType`` matching live ``ka(e)`` (1=Free, 2=Pay/Card/Exp)."""
        wallet = self.last_wallet_raw if isinstance(self.last_wallet_raw, dict) else {}
        if _card_info_is_valid(wallet.get("experienceCardInfo"))[0] or _card_info_is_valid(wallet.get("timeCardInfo"))[0]:
            return PAY_TYPE_PAY
        if self.cloud_quota.get("has_pass") is True:
            return PAY_TYPE_PAY
        free_min = self.cloud_quota.get("free_minutes")
        paid_min = self.cloud_quota.get("paid_minutes")
        if (free_min is not None and free_min <= 0) and (paid_min is not None and paid_min > 0):
            return PAY_TYPE_PAY
        return PAY_TYPE_FREE

    @staticmethod
    def _resolve_native_bitrate(bit_rate: int | None = None) -> int:
        if bit_rate is not None:
            return int(bit_rate)
        raw = str(os.environ.get("OKWW_NATIVE_BITRATE", "") or "").strip()
        if raw:
            try:
                val = int(raw)
                if 1000 <= val <= 30000:
                    return val
            except ValueError:
                pass
        return 10000

    def build_wl_resource_data(
        self,
        *,
        width: int = 1920,
        height: int = 1080,
        fps: int = 60,
        bit_rate: int | None = None,
    ) -> dict[str, Any]:
        """Build exact ``resourceData.wlResourceData`` matching live ``Ap.getStartGameParams()``."""
        w = int(width)
        h = int(height)
        f = int(fps)
        effective_bitrate = self._resolve_native_bitrate(bit_rate)
        cmd_line = (
            f"-CloudGamePlatform=Windows -fps={f} -Dpi=96 "
            f"-DeviceScreenResolution={w}x{h} -Device=Windows -SkipSplash -IsWeb=1"
        )
        biz_obj: dict[str, Any] = {
            "btype": "",
            "os": "WINDOWS",
            "osVer": " Chrome/131.0.0.0 Safari/537.36",
            "clientVer": DEFAULT_WELINK_CLIENT_VER,
            "osCategory": "H5",
            "isOneLine": 1,
            "extSDK": json.dumps({"certHash": True}, separators=(",", ":")),
        }
        if self.last_ping_results:
            biz_obj["ping"] = list(self.last_ping_results)
        return {
            "tenantKey": DEFAULT_WELINK_TENANT_KEY,
            "gameId": DEFAULT_WELINK_GAME_ID,
            "resolution": f"{w}x{h}",
            "bitRate": effective_bitrate,
            "fps": f,
            "codecType": DEFAULT_WELINK_CODEC_H264,
            "version": "v1.0",
            "cmdLine": cmd_line,
            "bizData": json.dumps(biz_obj, ensure_ascii=False, separators=(",", ":")),
        }

    @staticmethod
    def _node_provider_type(node: dict[str, Any]) -> int | None:
        for key in ("providerType", "provider_type", "supplierType", "vendorType", "provider"):
            raw = node.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                return int(raw)
            except (TypeError, ValueError):
                continue
        return None

    @classmethod
    def select_preferred_node(cls, nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Select the best available node, strongly preferring WeLink (``providerType == 1``)."""
        if not nodes:
            return None

        def _is_available(node: dict[str, Any]) -> bool:
            if node.get("available") is False or node.get("enabled") is False:
                return False
            status = node.get("status")
            if isinstance(status, str) and status.strip().lower() in ("offline", "disabled", "maintenance", "full"):
                return False
            if isinstance(status, (int, float)) and int(status) < 0:
                return False
            return True

        def _sort_key(node: dict[str, Any]) -> tuple[int, int, int, int]:
            avail_rank = 0 if _is_available(node) else 1
            ptype = cls._node_provider_type(node)
            welink_rank = 0 if ptype == PROVIDER_TYPE_WELINK else (1 if ptype is None else 2)
            queue_cnt = _to_nonneg_int(node.get("queueCount") or node.get("waitCount") or node.get("queue")) or 0
            latency = _to_nonneg_int(node.get("latency") or node.get("delay") or node.get("ping")) or 0
            return (avail_rank, welink_rank, queue_cnt, latency)

        ranked = sorted(nodes, key=_sort_key)
        return dict(ranked[0])

    def start_game(
        self,
        node: dict[str, Any] | None = None,
        *,
        node_list: list[Any] | None = None,
        pay_type: int | None = None,
        width: int = 1920,
        height: int = 1080,
        fps: int = 60,
    ) -> dict[str, Any]:
        """Request a cloud game session via ``POST /GamePlay/CommonStartGame``."""
        flat_nodes: list[Any] = []
        if node_list is not None:
            flat_nodes = list(node_list)
        elif self.last_scored_regions:
            for reg in self.last_scored_regions:
                nl = reg.get("nodeList")
                if isinstance(nl, list):
                    flat_nodes.extend(nl)
        elif isinstance(node, dict):
            if isinstance(node.get("nodeList"), list):
                flat_nodes = list(node["nodeList"])
            else:
                nid = node.get("nodeId") or node.get("id") or node.get("regionId") or node.get("areaId")
                if nid is not None and str(nid) != "":
                    flat_nodes = [nid]

        effective_pay = int(pay_type) if pay_type is not None else self._resolve_pay_type()
        # Match live ka(e): Free(1) -> 1, anything else -> Pay(2)
        wire_pay_type = PAY_TYPE_FREE if effective_pay == PAY_TYPE_FREE else PAY_TYPE_PAY

        body: dict[str, Any] = {
            "nodeList": flat_nodes,
            "resourceData": {
                "wlResourceData": self.build_wl_resource_data(width=width, height=height, fps=fps),
            },
            "payType": wire_pay_type,
        }
        resp = self._request_json(
            "POST",
            "/GamePlay/CommonStartGame",
            body=body,
            allow_codes=(KURO_CODE_QUEUING,),
        )
        data = dict(resp.get("data")) if isinstance(resp.get("data"), dict) else dict(resp)
        if resp.get("code") is not None:
            data["_code"] = resp.get("code")
        q_params: dict[str, Any] = {}
        for k in ("queueId", "taskId", "orderId", "sessionId", "nodeId", "regionId"):
            if data.get(k) is not None and str(data.get(k)) != "":
                q_params[k] = data[k]
        self.last_queue_params = q_params
        return data

    def get_queue_info(self, queue_params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Poll ``GET /GamePlay/CommonQueueInfo`` (tolerating ``code == 1712`` Queuing)."""
        params = dict(queue_params if queue_params is not None else self.last_queue_params)
        resp = self._request_json(
            "GET",
            "/GamePlay/CommonQueueInfo",
            query=params or None,
            allow_codes=(KURO_CODE_QUEUING,),
        )
        data = dict(resp.get("data")) if isinstance(resp.get("data"), dict) else dict(resp)
        if resp.get("code") is not None:
            data["_code"] = resp.get("code")
        return data

    def cancel_queue(self, queue_params: dict[str, Any] | None = None) -> bool:
        """Best-effort ``GET /GamePlay/CancelQueue`` on stop/timeout/vendor fallback."""
        params = dict(queue_params if queue_params is not None else self.last_queue_params)
        try:
            self._request_json("GET", "/GamePlay/CancelQueue", query=params or None)
            return True
        except Exception as err:
            logger.debug("CancelQueue failed (ignored): %s", err)
            return False

    @staticmethod
    def _parse_json_maybe(value: Any) -> Any:
        if isinstance(value, str):
            s = value.strip()
            if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
                try:
                    return json.loads(s)
                except Exception:
                    return value
        return value

    @classmethod
    def _is_queuing_response(cls, data: dict[str, Any]) -> bool:
        code = data.get("_code", data.get("code"))
        if code is not None:
            try:
                if int(code) == KURO_CODE_QUEUING:
                    return True
            except (TypeError, ValueError):
                pass
        return False

    @classmethod
    def _has_dispatch_ready(cls, data: dict[str, Any]) -> bool:
        if not isinstance(data, dict):
            return False
        if cls._is_queuing_response(data):
            return False
        dispatch = data.get("dispatchResult") or data.get("playInfo") or data.get("streamInfo")
        if dispatch:
            return True
        status_str = str(data.get("status") or data.get("state") or "").strip().lower()
        if status_str in ("ready", "dispatched", "assigned", "success", "allocated", "running"):
            return True
        if data.get("providerType") is not None and any(
            k in data for k in ("packedData", "packed_data", "gsIp", "gs_ip", "wsUrl", "ws_url", "schedule", "dispatchMsg")
        ):
            return True
        return False

    @staticmethod
    def _resolve_multi_isp_ip(
        gs_ip_raw: Any,
        *,
        isp_url: str = DEFAULT_WELINK_ISP_URL,
        http_request: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
    ) -> str:
        """Resolve WeLink multi-ISP ``gsIp`` JSON array ``[{"type":...,"lineIp":...}]`` to a single IP."""
        entries: list[dict[str, Any]] = []
        if isinstance(gs_ip_raw, list):
            entries = [e for e in gs_ip_raw if isinstance(e, dict) and e.get("lineIp")]
        elif isinstance(gs_ip_raw, str):
            s = gs_ip_raw.strip()
            if s.startswith("[") and "type" in s:
                parsed = KuroCloudHttpClient._parse_json_maybe(s)
                if isinstance(parsed, list):
                    entries = [e for e in parsed if isinstance(e, dict) and e.get("lineIp")]
            else:
                return s
        if not entries:
            return str(gs_ip_raw or "").strip()

        matched_type = ""
        if callable(http_request) and isp_url:
            try:
                boundary = f"----OkwwIsp{uuid.uuid4().hex[:12]}"
                req_id = str(uuid.uuid4())
                parts = [
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"requestId\"\r\n\r\n{req_id}\r\n",
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"tenantKey\"\r\n\r\n12346579916134\r\n",
                    f"--{boundary}--\r\n",
                ]
                body = "".join(parts).encode("utf-8")
                status, _hdrs, raw = http_request(
                    "POST",
                    f"{isp_url.rstrip('/')}/sdk_api/web/getIsp",
                    headers={
                        "Content-Type": f"multipart/form-data; boundary={boundary}",
                        "Origin": "https://mc.kurogames.com",
                        "Referer": "https://mc.kurogames.com/cloud/",
                        "User-Agent": DEFAULT_USER_AGENT,
                    },
                    body=body,
                    timeout=2.0,
                )
                if status == 200 and raw:
                    resp = json.loads(raw.decode("utf-8", errors="replace"))
                    if isinstance(resp, dict) and resp.get("code") == 200 and isinstance(resp.get("data"), dict):
                        matched_type = str(resp["data"].get("type") or "").strip()
            except Exception as err:
                logger.debug("WeLink getIsp probe failed (falling back to first lineIp): %s", err)

        if matched_type:
            for item in entries:
                if str(item.get("type") or "").strip() == matched_type:
                    return str(item["lineIp"]).strip()
        return str(entries[0]["lineIp"]).strip()

    @classmethod
    def _build_client_sdp_info(
        cls,
        merged: dict[str, Any],
        *,
        width: int = 1920,
        height: int = 1080,
    ) -> dict[str, Any]:
        """Construct WeLink 5.15.2 client ``sdpInfo`` JSON matching ``WLCG.getSDPInfo()``."""
        codec_raw = merged.get("codecType") or merged.get("codec_type") or DEFAULT_WELINK_CODEC_H264
        codec_int = _to_nonneg_int(codec_raw) or DEFAULT_WELINK_CODEC_H264
        user_id = str(merged.get("userId") or merged.get("user_id") or "").strip()
        gsm_token = str(merged.get("gsmToken") or merged.get("gsm_token") or "").strip()
        player_id = str(merged.get("playerId") or merged.get("player_id") or "").strip()
        player_role_raw = merged.get("playerRole") if "playerRole" in merged else merged.get("player_role")
        player_role: int | str = ""
        if player_role_raw not in (None, "", 0, "0", False):
            try:
                player_role = int(player_role_raw)
            except (TypeError, ValueError):
                player_role = str(player_role_raw).strip()
        return {
            "local": {
                "v": DEFAULT_WELINK_CLIENT_VER,
                "os": "WINDOWS",
                "t": "h5",
                "dpi": 0,
                "decode": int(codec_int),
                "sample_rate": 48000,
                "channel": 2,
                "audio_format": "opus",
                "screen_width": int(width),
                "screen_height": int(height),
            },
            "user": {
                "u": user_id,
                "t": gsm_token,
                "p": player_id,
                "r": player_role,
            },
            "function": {
                "tr_file_pb": 0,
                "tr_json_pb": 0,
                "input_ver": [1, 2, 3],
                "support_cmd_v2": True,
            },
            "net": {
                "t": "connected",
            },
        }

    @classmethod
    def extract_welink_dispatch(
        cls,
        payload: dict[str, Any],
        *,
        width: int = 1920,
        height: int = 1080,
        http_request: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
    ) -> dict[str, Any]:
        """Inspect ``providerType`` and extract WeLink parameters, or raise ``UnsupportedNativeVendorError``."""
        if not isinstance(payload, dict):
            raise NativeStreamError("Dispatch payload must be a dict")

        dispatch_raw = (
            payload.get("dispatchResult")
            if payload.get("dispatchResult") is not None
            else payload.get("playInfo") or payload.get("streamInfo") or payload
        )
        dispatch_obj = cls._parse_json_maybe(dispatch_raw)
        if not isinstance(dispatch_obj, dict):
            dispatch_obj = {}

        # Unwrap live Kuro `dispatchResult.dispatchMsg` (JSON string or dict) AND optional `schedule`
        dispatch_msg_raw = dispatch_obj.get("dispatchMsg") if dispatch_obj.get("dispatchMsg") is not None else payload.get("dispatchMsg")
        dispatch_msg_obj = cls._parse_json_maybe(dispatch_msg_raw)
        schedule_obj = cls._parse_json_maybe(
            (dispatch_msg_obj.get("schedule") if isinstance(dispatch_msg_obj, dict) else None)
            or dispatch_obj.get("schedule")
            or payload.get("schedule")
        )
        merged: dict[str, Any] = {}
        if isinstance(schedule_obj, dict):
            merged.update(schedule_obj)
        merged.update(dispatch_obj)
        if isinstance(dispatch_msg_obj, dict):
            merged.update(dispatch_msg_obj)

        # Determine providerType from top-level payload or nested dispatchResult / dispatchMsg.
        # Prefer positive vendor IDs (> 0) because Kuro may return providerType=0 (unassigned)
        # at the top level while the actual assigned providerType (e.g. 1=WeLink) lives inside
        # dispatchResult/dispatchMsg.
        provider_type: Any = None
        fallback_zero_ptype: Any = None
        for container in (payload, dispatch_obj, merged):
            for key in ("providerType", "provider_type", "supplierType", "vendorType"):
                val = container.get(key)
                if val is not None and not isinstance(val, bool) and str(val) != "":
                    try:
                        val_int = int(val)
                    except (TypeError, ValueError):
                        val_int = None
                    if val_int is not None and val_int > 0:
                        provider_type = val
                        break
                    if fallback_zero_ptype is None:
                        fallback_zero_ptype = val
            if provider_type is not None:
                break
        if provider_type is None:
            provider_type = fallback_zero_ptype

        try:
            ptype_int = int(provider_type) if provider_type is not None else None
        except (TypeError, ValueError):
            ptype_int = None

        has_welink_fields = any(
            (merged.get(k) not in (None, "") or payload.get(k) not in (None, ""))
            for k in ("packedData", "packed_data", "gsIp", "gs_ip", "gsUrl", "gs_url")
        )
        if ptype_int != PROVIDER_TYPE_WELINK and not (ptype_int in (None, 0) and has_welink_fields):
            raise UnsupportedNativeVendorError(provider_type, dispatch_data=payload)

        def _pick(*names: str, default: Any = "") -> Any:
            for name in names:
                if name in merged and merged[name] is not None and merged[name] != "":
                    return merged[name]
                if name in payload and payload[name] is not None and payload[name] != "":
                    return payload[name]
            return default

        isp_url = str(_pick("ispUrl", "isp_url", "paasUrl", default=DEFAULT_WELINK_ISP_URL)).strip()
        raw_gs_ip = _pick("gsIp", "gs_ip", "serverIp", "ip", default="")
        gs_ip = cls._resolve_multi_isp_ip(raw_gs_ip, isp_url=isp_url, http_request=http_request)

        # gsVer >= 5 uses gsPort (matching WelinkCloudGame.min.js startGame)
        gs_ver = str(_pick("gsVer", "gs_ver", default="")).strip()
        gs_major = 0
        if gs_ver:
            try:
                gs_major = int(gs_ver.split(".", 1)[0])
            except (TypeError, ValueError):
                gs_major = 0

        if gs_major >= 5:
            raw_port = _pick("gsPort", "gs_port", "webRtcPort", "webrtcPort", "webrtc_port", "port", default=0)
        else:
            raw_port = _pick("webRtcPort", "webrtcPort", "webrtc_port", "gsPort", "gs_port", "port", default=0)
        try:
            webrtc_port = int(raw_port or 0)
        except (TypeError, ValueError):
            webrtc_port = 0

        gs_url = str(_pick("gsUrl", "gs_url", "gameServerUrl", default="")).strip()
        if not gs_url and gs_ip and webrtc_port > 0:
            gs_url = f"ws://{gs_ip}:{webrtc_port}"

        ws_url = str(
            _pick("wsUrl", "ws_url", "signalingUrl", "signalUrl", default=DEFAULT_WELINK_SIGNALING_URL)
        ).strip()
        packed_data = _pick("packedData", "packed_data", default="")
        if isinstance(packed_data, (dict, list)):
            packed_data = json.dumps(packed_data, ensure_ascii=False)
        else:
            packed_data = str(packed_data or "")

        raw_sdp = _pick("sdpInfo", "sdp_info", default=None)
        sdp_parsed = cls._parse_json_maybe(raw_sdp)
        if isinstance(sdp_parsed, dict) and sdp_parsed:
            sdp_info = sdp_parsed
        else:
            sdp_info = cls._build_client_sdp_info(merged, width=width, height=height)

        auth = str(_pick("auth", "authToken", "sessionAuth", default="")).strip()
        verify = str(_pick("verify", "verifyCode", "sign", default="")).strip()
        raw_preopen = _pick("isPreopen", "is_preopen", default=0)
        try:
            is_preopen = int(raw_preopen or 0)
        except (TypeError, ValueError):
            is_preopen = 0

        return {
            "ws_url": ws_url,
            "gs_url": gs_url,
            "gs_ip": gs_ip,
            "webrtc_port": webrtc_port,
            "isp_url": isp_url,
            "packed_data": packed_data,
            "sdp_info": sdp_info,
            "auth": auth,
            "verify": verify,
            "is_preopen": is_preopen,
        }

    def start_game_and_wait(
        self,
        *,
        node: dict[str, Any] | None = None,
        node_list: list[Any] | None = None,
        pay_type: int | None = None,
        timeout: float = 3600.0,
        poll_interval: float = 5.0,
        stop_event: threading.Event | None = None,
        on_queue: Callable[[str, dict[str, Any]], None] | None = None,
        width: int = 1920,
        height: int = 1080,
        fps: int = 60,
    ) -> dict[str, Any] | None:
        """Start Kuro Cloud game and poll ``CommonQueueInfo`` until WeLink dispatch is ready.

        Returns WeLink parameters dict, returns ``None`` if cancelled via ``stop_event``,
        or raises ``UnsupportedNativeVendorError`` if Kuro dispatches a non-WeLink vendor.
        """
        start_data: dict[str, Any] = {}
        for start_attempt in range(KURO_START_RETRY_MAX + 1):
            try:
                start_data = self.start_game(
                    node=node,
                    node_list=node_list,
                    pay_type=pay_type,
                    width=width,
                    height=height,
                    fps=fps,
                )
                break
            except NativeStreamError as err:
                err_code = getattr(err, "api_code", None)
                err_str = str(err)
                is_retryable = err_code in KURO_CODE_START_RETRYABLE or any(
                    f"code={c}" in err_str for c in KURO_CODE_START_RETRYABLE
                )
                if is_retryable and start_attempt < KURO_START_RETRY_MAX:
                    logger.warning(
                        "Kuro CommonStartGame transient error (%s); retrying (%d/%d) after %.1fs",
                        err_str,
                        start_attempt + 1,
                        KURO_START_RETRY_MAX,
                        KURO_START_RETRY_DELAY_SEC,
                    )
                    if stop_event is not None:
                        if stop_event.wait(KURO_START_RETRY_DELAY_SEC):
                            return None
                    else:
                        time.sleep(KURO_START_RETRY_DELAY_SEC)
                    continue
                raise
        if self._has_dispatch_ready(start_data):
            return self.extract_welink_dispatch(
                start_data,
                width=width,
                height=height,
                http_request=self._http_request,
            )

        # If CommonStartGame already reported a concrete non-WeLink providerType (> 0, e.g.
        # 2=Huoshan or 3=Tencent) before queueing, fail fast. Ignore providerType=0 because
        # Kuro returns 0 when the session is still unassigned/queuing.
        early_ptype = start_data.get("providerType")
        if early_ptype is not None:
            try:
                early_ptype_int = int(early_ptype)
                if early_ptype_int > 0 and early_ptype_int != PROVIDER_TYPE_WELINK:
                    self.cancel_queue()
                    raise UnsupportedNativeVendorError(early_ptype, dispatch_data=start_data)
            except (TypeError, ValueError):
                pass

        deadline = time.monotonic() + max(1.0, float(timeout))
        sleep_step = max(0.05, float(poll_interval))
        last_summary = ""

        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                self.cancel_queue()
                return None

            q_data = self.get_queue_info()
            if self._has_dispatch_ready(q_data):
                try:
                    return self.extract_welink_dispatch(
                        q_data,
                        width=width,
                        height=height,
                        http_request=self._http_request,
                    )
                except UnsupportedNativeVendorError:
                    self.cancel_queue()
                    raise

            pos = q_data.get("rank") or q_data.get("queuePos") or q_data.get("position") or q_data.get("ahead")
            waiting_sec = _to_nonneg_int(q_data.get("waitingTime"))
            eta = q_data.get("eta") or q_data.get("waitTime") or q_data.get("estimatedTime")
            summary_parts: list[str] = []
            if pos is not None:
                summary_parts.append(f"当前排队第 {pos} 位")
            if waiting_sec is not None:
                if waiting_sec >= 60:
                    summary_parts.append(f"预计等待 {waiting_sec // 60} 分钟")
                else:
                    summary_parts.append(f"预计等待 {waiting_sec} 秒")
            elif eta is not None:
                summary_parts.append(f"预计等待 {eta}")
            summary = "，".join(summary_parts) or "正在云游戏队列中等待分配节点"
            if summary != last_summary:
                last_summary = summary
                logger.info("Kuro Cloud native queue: %s", summary)
                if callable(on_queue):
                    try:
                        on_queue(summary, q_data)
                    except Exception:
                        pass

            if stop_event is not None:
                if stop_event.wait(timeout=sleep_step):
                    self.cancel_queue()
                    return None
            else:
                time.sleep(sleep_step)

        self.cancel_queue()
        raise TimeoutError(f"等待库洛云游戏排队超时 ({timeout:.0f}s)")

    def build_on_cloud_game_login_payload(self, trace_id: str | None = None) -> dict[str, Any]:
        """Build the exact ``OnCloudGameLogin`` response payload matching live ``getUserLoginInfo()``."""
        return {
            "LoginCode": 1,
            "Uid": self.cuid,
            "Token": self.sdk_token,
            "UserName": self.username,
            "TraceId": (trace_id or self.trace_id or self.device_id or str(uuid.uuid4())).strip(),
        }

    def build_prelaunch_login_payload(
        self,
        *,
        width: int = 1920,
        height: int = 1080,
        fps: int = 60,
        dpi: int = 96,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """Build ``OnCloudGameLoginPreLaunch`` payload for WeLink pre-open containers (``isPreopen == 1``)."""
        tid = (trace_id or self.trace_id or self.device_id or str(uuid.uuid4())).strip()
        return {
            "TraceId": tid,
            "Platform": "Windows",
            "Fps": int(fps),
            "Dpi": int(dpi),
            "DeviceResolution": {"Width": int(width), "Height": int(height)},
            "ScreenResolution": {"Width": int(width), "Height": int(height)},
            "Device": DEFAULT_USER_AGENT,
            "LoginInfo": self.build_on_cloud_game_login_payload(trace_id=tid),
        }


# ── cgm-webrtc Sidecar Client ──


class CgmSidecarClient:
    """HTTP + WebSocket client speaking the exact ``cgm-webrtc`` Go sidecar API contract."""

    def __init__(
        self,
        base_url: str,
        token: str = "",
        *,
        timeout: float = 10.0,
        http_request: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
    ):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.token = (token or "").strip()
        self.timeout = float(timeout)
        self._http_request = http_request or _http_request

    def _auth_headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def ws_url(self, path: str) -> str:
        """Convert a sidecar path into a ``ws://``/``wss://`` URL with optional ``?token=``."""
        if not self.base_url:
            raise NativeSidecarUnavailableError("CGM_NATIVE_SIDECAR_URL 未配置")
        if self.base_url.startswith("https://"):
            ws_base = "wss://" + self.base_url[len("https://") :]
        elif self.base_url.startswith("http://"):
            ws_base = "ws://" + self.base_url[len("http://") :]
        else:
            ws_base = "ws://" + self.base_url
        full = f"{ws_base}{path}"
        if self.token:
            sep = "&" if "?" in full else "?"
            full = f"{full}{sep}token={urllib.parse.quote(self.token, safe='')}"
        return full

    def connect_ws(self, path: str, *, timeout: float = 5.0) -> _SimpleWebSocket:
        return _SimpleWebSocket(
            self.ws_url(path),
            headers=self._auth_headers(json_body=False),
            timeout=timeout,
        )

    def health(self, *, timeout: float = 2.0) -> dict[str, Any] | None:
        if not self.base_url:
            return None
        try:
            status, _headers, raw = self._http_request(
                "GET",
                f"{self.base_url}/health",
                headers=self._auth_headers(),
                timeout=timeout,
            )
            if status != 200:
                return None
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(data, dict) and data.get("status") == "ok":
                return data
        except Exception as err:
            logger.debug("cgm-webrtc health probe failed (%s): %s", self.base_url, err)
        return None

    def is_welink_available(self, *, timeout: float = 2.0) -> bool:
        info = self.health(timeout=timeout)
        if info is None:
            return False
        protocols = info.get("protocols")
        if isinstance(protocols, list) and protocols:
            return "welink" in [str(p).lower() for p in protocols]
        return True

    def create_session(
        self,
        *,
        welink: dict[str, Any],
        game_id: str = "okww",
        account_tag: str = "default",
        protocol: str = "welink",
        width: int = 1920,
        height: int = 1080,
        enable_audio: bool = False,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise NativeSidecarUnavailableError("CGM_NATIVE_SIDECAR_URL 未配置")
        payload = {
            "game_id": game_id,
            "account_tag": sanitize_account_tag(account_tag),
            "protocol": protocol,
            "width": int(width),
            "height": int(height),
            "enable_audio": bool(enable_audio),
            "welink": dict(welink),
        }
        try:
            status, _headers, raw = self._http_request(
                "POST",
                f"{self.base_url}/api/sessions",
                headers=self._auth_headers(json_body=True),
                body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                timeout=max(self.timeout, 15.0),
            )
        except Exception as err:
            raise NativeSidecarUnavailableError(f"无法连接 cgm-webrtc 侧车 ({self.base_url}): {err}") from err
        if status >= 400:
            msg = raw.decode("utf-8", errors="replace")[:300]
            raise NativeStreamError(f"POST /api/sessions failed (HTTP {status}): {msg}")
        data = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(data, dict) or not data.get("session_id"):
            raise NativeStreamError(f"POST /api/sessions returned invalid response: {data!r}")
        return data

    def get_status(self, session_id: str) -> dict[str, Any]:
        status, _headers, raw = self._http_request(
            "GET",
            f"{self.base_url}/api/sessions/{urllib.parse.quote(session_id, safe='')}/status",
            headers=self._auth_headers(),
            timeout=self.timeout,
        )
        if status >= 400:
            raise NativeStreamError(f"GET /status failed (HTTP {status})")
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}

    def get_frame_bgr(
        self,
        session_id: str,
        *,
        wait_seq: int = 0,
        timeout_ms: int = 2000,
    ) -> tuple[bytes, int, int, int] | None:
        sid = urllib.parse.quote(session_id, safe="")
        url = f"{self.base_url}/api/sessions/{sid}/frame.bgr?wait_seq={int(wait_seq)}&timeout_ms={int(timeout_ms)}"
        req_timeout = max(self.timeout, (timeout_ms / 1000.0) + 3.0)
        status, headers, raw = self._http_request(
            "GET",
            url,
            headers=self._auth_headers(),
            timeout=req_timeout,
        )
        if status == 204 or not raw:
            return None
        if status >= 400:
            raise NativeStreamError(f"GET /frame.bgr failed (HTTP {status})")
        width = int(headers.get("x-frame-width") or 0)
        height = int(headers.get("x-frame-height") or 0)
        seq = int(headers.get("x-frame-seq") or 0)
        return raw, width, height, seq

    def get_frame_jpg(
        self,
        session_id: str,
        *,
        quality: int = 75,
        width: int | None = 1280,
    ) -> bytes | None:
        sid = urllib.parse.quote(session_id, safe="")
        params = [f"quality={max(10, min(95, int(quality)))}"]
        if width and int(width) > 0:
            params.append(f"width={int(width)}")
        url = f"{self.base_url}/api/sessions/{sid}/frame.jpg?{'&'.join(params)}"
        status, _headers, raw = self._http_request(
            "GET",
            url,
            headers=self._auth_headers(),
            timeout=self.timeout,
        )
        if status != 200 or not raw:
            return None
        return raw

    def send_input(self, session_id: str, payload: dict[str, Any]) -> bool:
        sid = urllib.parse.quote(session_id, safe="")
        status, _headers, _raw = self._http_request(
            "POST",
            f"{self.base_url}/api/sessions/{sid}/input",
            headers=self._auth_headers(json_body=True),
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            timeout=self.timeout,
        )
        return 200 <= status < 300

    def send_game_data(self, session_id: str, key: str, payload: str | dict[str, Any]) -> bool:
        sid = urllib.parse.quote(session_id, safe="")
        payload_str = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        body = {"key": str(key), "payload": payload_str}
        status, _headers, _raw = self._http_request(
            "POST",
            f"{self.base_url}/api/sessions/{sid}/game_data",
            headers=self._auth_headers(json_body=True),
            body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            timeout=self.timeout,
        )
        return 200 <= status < 300

    def delete_session(self, session_id: str) -> bool:
        sid = urllib.parse.quote(session_id, safe="")
        try:
            status, _headers, _raw = self._http_request(
                "DELETE",
                f"{self.base_url}/api/sessions/{sid}",
                headers=self._auth_headers(),
                timeout=5.0,
            )
            return 200 <= status < 300 or status == 404
        except Exception as err:
            logger.debug("DELETE /api/sessions/%s failed (ignored): %s", session_id, err)
            return False


# ── NativeStreamCaptureMethod (drop-in replacement for HeadlessBrowserCaptureMethod) ──


class NativeStreamCaptureMethod(_OkBaseCaptureMethod):
    """Drop-in replacement for ``HeadlessBrowserCaptureMethod`` backed by ``cgm-webrtc``."""

    name = "Native WeLink Stream Capture"
    description = "cgm-webrtc native WeLink WebRTC capture (browserless)"
    is_native = True

    def __init__(
        self,
        config: dict[str, Any],
        exit_event: Any = None,
        global_config: Any = None,
        *,
        sidecar_client: CgmSidecarClient | None = None,
        kuro_client: KuroCloudHttpClient | None = None,
    ):
        super().__init__()
        self.config = dict(config or {})
        self.exit_event = exit_event
        self.global_config = global_config

        res = self.config.get("resolution", (1920, 1080))
        self._size = (int(res[0]), int(res[1]))
        self.account_tag = sanitize_account_tag(self.config.get("account_tag", "default"))
        self.sidecar_url = str(
            self.config.get("native_sidecar_url")
            or os.environ.get("OKWW_NATIVE_SIDECAR_URL")
            or os.environ.get("CGM_NATIVE_SIDECAR_URL")
            or ""
        ).strip()
        self.sidecar_token = str(
            self.config.get("native_sidecar_token")
            or os.environ.get("OKWW_NATIVE_SIDECAR_TOKEN")
            or os.environ.get("CGM_NATIVE_SIDECAR_TOKEN")
            or ""
        ).strip()
        self.cdp_url = ""
        self.use_video_ws = bool(self.config.get("use_video_ws", True))

        self.client = sidecar_client or CgmSidecarClient(self.sidecar_url, self.sidecar_token)
        self._kuro_client = kuro_client
        self._sdk_login_info: dict[str, Any] | None = None
        self._trace_id: str = str(uuid.uuid4())
        self._is_preopen: int = 0
        self._prelaunch_replies_sent: int = 0

        self.session_id: str = ""
        self.last_state: str = "stopped"
        self.ended_reason: str = ""
        self.last_frame_seq: int = 0
        self._last_frame: Any = None
        self._closed = False
        self._frame_lock = threading.Lock()
        self._video_ws: _SimpleWebSocket | None = None
        self._video_ws_disabled = False
        self._events_ws: _SimpleWebSocket | None = None
        self._events_stop = threading.Event()
        self._events_thread: threading.Thread | None = None
        self.login_replies_sent: int = 0
        self.received_events: list[dict[str, Any]] = []

        # Win32 / ok-script compatibility attributes
        self.hwnd = 0
        self.x_offset = 0
        self.y_offset = 0
        self.exe_full_path = ""
        self._last_http_error = None

    @property
    def frame_source(self) -> str:
        return "Native WeLink" if self.connected() else "none"

    @property
    def last_http_error(self) -> tuple[int, str, float] | None:
        return self._last_http_error

    def get_abs_cords(self, x: int, y: int) -> tuple[int, int]:
        return int(x), int(y)

    def clickable(self) -> bool:
        return self.connected()

    def connected(self) -> bool:
        return bool(
            self.session_id
            and not self._closed
            and self.last_state not in ("ended", "error", "closed", "stopped")
        )

    def has_live_webrtc_video(self) -> bool:
        if not self.connected():
            return False
        if self.last_state == "streaming":
            return True
        try:
            st = self.client.get_status(self.session_id)
            state = str(st.get("state") or "").lower()
            if state:
                self.last_state = state
            if st.get("ended_reason"):
                self.ended_reason = str(st["ended_reason"])
            return self.last_state == "streaming"
        except Exception:
            return False

    def focus_game_surface(self) -> bool:
        return self.connected()

    def start_session(
        self,
        welink_params: dict[str, Any],
        *,
        sdk_login_info: dict[str, Any] | None = None,
        trace_id: str | None = None,
        wait_streaming_timeout: float = 30.0,
        poll_interval: float = 0.25,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Create a WeLink session on ``cgm-webrtc``, start event RPC listener, and wait for stream."""
        if sdk_login_info is not None:
            self._sdk_login_info = _normalize_sdk_login_info(sdk_login_info) or dict(sdk_login_info)
        elif self._kuro_client is not None:
            self._sdk_login_info = dict(self._kuro_client.sdk_login_info)
        if trace_id:
            self._trace_id = str(trace_id).strip()
        elif self._kuro_client is not None:
            self._trace_id = self._kuro_client.trace_id

        self._closed = False
        self._video_ws_disabled = False
        self.last_frame_seq = 0
        self._last_frame = None
        self.ended_reason = ""
        self._prelaunch_replies_sent = 0

        sidecar_welink = dict(welink_params or {})
        raw_preopen = sidecar_welink.pop("is_preopen", 0)
        try:
            self._is_preopen = int(raw_preopen or 0)
        except (TypeError, ValueError):
            self._is_preopen = 0

        created = self.client.create_session(
            game_id="okww",
            account_tag=self.account_tag,
            protocol="welink",
            width=self._size[0],
            height=self._size[1],
            enable_audio=False,
            welink=sidecar_welink,
        )
        self.session_id = str(created["session_id"])
        self.last_state = str(created.get("state") or "connecting").lower()
        logger.info(
            "Started native WeLink session %s on %s (state=%s, %dx%d)",
            self.session_id,
            self.client.base_url,
            self.last_state,
            self._size[0],
            self._size[1],
        )

        self._start_events_listener()

        # Wait until sidecar reaches streaming (or fails/ends/stops)
        if wait_streaming_timeout > 0 and self.last_state != "streaming":
            deadline = time.monotonic() + float(wait_streaming_timeout)
            step = max(0.05, float(poll_interval))
            while time.monotonic() < deadline:
                if (stop_event is not None and stop_event.is_set()) or (
                    self.exit_event is not None and self.exit_event.is_set()
                ):
                    break
                try:
                    st = self.client.get_status(self.session_id)
                except Exception as err:
                    logger.debug("Sidecar status poll error for %s: %s", self.session_id, err)
                    st = {}
                state = str(st.get("state") or self.last_state).lower()
                self.last_state = state
                if st.get("width") and st.get("height"):
                    self._size = (int(st["width"]), int(st["height"]))
                if st.get("ended_reason"):
                    self.ended_reason = str(st["ended_reason"])
                if state == "streaming":
                    break
                if state in ("ended", "error"):
                    err_msg = str(st.get("last_error") or st.get("ended_reason") or f"session {state}")
                    self.close()
                    raise NativeStreamError(f"Native WeLink session entered state={state}: {err_msg}")
                if stop_event is not None:
                    if stop_event.wait(timeout=step):
                        break
                else:
                    time.sleep(step)

        return created

    def start_browser(self) -> None:
        """Compatibility shim for BaseCaptureMethod/DeviceManager callers."""
        if self.connected():
            return
        welink = self.config.get("welink")
        if isinstance(welink, dict) and welink:
            self.start_session(welink)

    # ── In-band /events listener & RequestLogin -> OnCloudGameLogin responder ──

    def _start_events_listener(self) -> None:
        self._events_stop.clear()
        if self._events_thread is not None and self._events_thread.is_alive():
            return
        self._events_thread = threading.Thread(
            target=self._events_loop,
            daemon=True,
            name=f"NativeEvents-{self.session_id[:8]}",
        )
        self._events_thread.start()

    def _events_loop(self) -> None:
        sid = self.session_id
        if not sid:
            return
        path = f"/api/sessions/{urllib.parse.quote(sid, safe='')}/events"
        backoff = 0.2
        while not self._events_stop.is_set() and not self._closed and self.session_id == sid:
            ws: _SimpleWebSocket | None = None
            try:
                ws = self.client.connect_ws(path, timeout=5.0)
                self._events_ws = ws
                backoff = 0.2
                while not self._events_stop.is_set() and not self._closed:
                    try:
                        msg = ws.recv(timeout=1.0)
                    except socket.timeout:
                        continue
                    if msg is None:
                        break
                    if isinstance(msg, bytes):
                        msg = msg.decode("utf-8", errors="replace")
                    self._handle_event_message(msg)
            except Exception as err:
                if not self._events_stop.is_set() and not self._closed:
                    logger.debug("Native events WS (%s) disconnected: %s", sid, err)
            finally:
                if ws is not None:
                    ws.close()
                if self._events_ws is ws:
                    self._events_ws = None
            if self._events_stop.is_set() or self._closed or self.last_state in ("ended", "error"):
                break
            self._events_stop.wait(timeout=backoff)
            backoff = min(2.0, backoff * 2.0)

    def _handle_event_message(self, raw_text: str) -> None:
        try:
            evt = json.loads(raw_text)
        except Exception:
            logger.debug("Ignoring non-JSON sidecar event: %s", raw_text[:120])
            return
        if not isinstance(evt, dict):
            return
        self.received_events.append(evt)

        evt_type = str(evt.get("type") or evt.get("event") or "").strip()
        evt_key = str(evt.get("key") or evt.get("cmd") or evt.get("method") or "").strip()
        evt_payload_str = str(evt.get("payload") or "").strip()

        # State change notifications
        if evt_type.lower() in ("state", "status", "session_state", "session_ended"):
            new_state = str(evt.get("state") or ("ended" if evt_type.lower() == "session_ended" else "")).lower()
            if new_state:
                self.last_state = new_state
            reason = str(evt.get("reason") or evt.get("ended_reason") or evt.get("payload") or "").strip()
            if reason:
                self.ended_reason = reason

        # Pre-open container handshake on proto_ready / channelReady
        if evt_type.lower() in ("proto_ready", "channel_ready") and self._is_preopen == 1:
            if self._prelaunch_replies_sent == 0:
                self._respond_to_request_login_prelaunch(evt)

        # In-band Kuro Cloud RequestLoginPreLaunch -> SetIsWebPlatform + OnCloudGameLoginPreLaunch
        if (
            evt_payload_str == "RequestLoginPreLaunch"
            or evt_key == "RequestLoginPreLaunch"
            or evt_type == "RequestLoginPreLaunch"
        ):
            self._respond_to_request_login_prelaunch(evt)
            return

        # In-band Kuro Cloud RequestLogin -> OnCloudGameLogin RPC (arrives via unkeyed onGameData!)
        if (
            evt_payload_str == "RequestLogin"
            or evt_key == "RequestLogin"
            or evt_type == "RequestLogin"
        ):
            if self._is_preopen == 1:
                logger.debug("Ignoring RequestLogin on pre-open container (isPreopen=1)")
                return
            self._respond_to_request_login(evt)
            return

        # Optional gamepad state reply when requested by UE client
        if evt_payload_str == "RequestGamePadDevice" or evt_key == "RequestGamePadDevice":
            self.client.send_game_data(
                self.session_id,
                "OnGamePadDeviceChange",
                {"IsConnectPad": 0, "VendorId": 0, "ProductId": 0},
            )

    def _extract_incoming_trace_id(self, evt: dict[str, Any]) -> str:
        incoming_trace = ""
        raw_payload = evt.get("payload") if evt.get("payload") is not None else evt.get("data")
        parsed_payload = KuroCloudHttpClient._parse_json_maybe(raw_payload)
        if isinstance(parsed_payload, dict):
            incoming_trace = str(
                parsed_payload.get("TraceId")
                or parsed_payload.get("traceId")
                or parsed_payload.get("trace_id")
                or ""
            ).strip()
        if not incoming_trace:
            incoming_trace = str(evt.get("TraceId") or evt.get("trace_id") or "").strip()
        return incoming_trace

    def _build_login_info_dict(self, incoming_trace: str = "") -> dict[str, Any] | None:
        if self._kuro_client is not None:
            return self._kuro_client.build_on_cloud_game_login_payload(trace_id=incoming_trace or None)
        if self._sdk_login_info is not None:
            return {
                "LoginCode": 1,
                "Uid": str(self._sdk_login_info.get("cuid") or ""),
                "Token": str(self._sdk_login_info.get("token") or ""),
                "UserName": str(self._sdk_login_info.get("username") or self._sdk_login_info.get("cuid") or ""),
                "TraceId": incoming_trace or self._trace_id,
            }
        return None

    def _respond_to_request_login(self, evt: dict[str, Any]) -> bool:
        if not self.session_id:
            return False
        incoming_trace = self._extract_incoming_trace_id(evt)
        reply_obj = self._build_login_info_dict(incoming_trace)
        if reply_obj is None:
            logger.warning("Received RequestLogin on session %s but sdkLoginInfo is missing", self.session_id)
            return False

        ok = self.client.send_game_data(self.session_id, "OnCloudGameLogin", reply_obj)
        if ok:
            self.login_replies_sent += 1
            logger.info(
                "Replied to in-band RequestLogin with OnCloudGameLogin (session=%s, Uid=%s, TraceId=%s)",
                self.session_id,
                reply_obj.get("Uid"),
                reply_obj.get("TraceId"),
            )
        else:
            logger.warning("Failed sending OnCloudGameLogin game_data for session %s", self.session_id)
        return ok

    def _respond_to_request_login_prelaunch(self, evt: dict[str, Any]) -> bool:
        if not self.session_id:
            return False
        incoming_trace = self._extract_incoming_trace_id(evt)
        login_info = self._build_login_info_dict(incoming_trace)
        if login_info is None:
            logger.warning("Received RequestLoginPreLaunch on session %s but sdkLoginInfo is missing", self.session_id)
            return False

        w, h = self._size
        if self._kuro_client is not None:
            prelaunch_obj = self._kuro_client.build_prelaunch_login_payload(
                width=w,
                height=h,
                trace_id=incoming_trace or None,
            )
        else:
            tid = incoming_trace or self._trace_id
            prelaunch_obj = {
                "TraceId": tid,
                "Platform": "Windows",
                "Fps": 60,
                "Dpi": 96,
                "DeviceResolution": {"Width": int(w), "Height": int(h)},
                "ScreenResolution": {"Width": int(w), "Height": int(h)},
                "Device": DEFAULT_USER_AGENT,
                "LoginInfo": login_info,
            }

        self.client.send_game_data(self.session_id, "SetIsWebPlatform", "1")
        ok = self.client.send_game_data(self.session_id, "OnCloudGameLoginPreLaunch", prelaunch_obj)
        if ok:
            self._prelaunch_replies_sent += 1
            self.login_replies_sent += 1
            logger.info(
                "Replied to pre-open RequestLoginPreLaunch (session=%s, Uid=%s, TraceId=%s)",
                self.session_id,
                login_info.get("Uid"),
                prelaunch_obj.get("TraceId"),
            )
        else:
            logger.warning("Failed sending OnCloudGameLoginPreLaunch game_data for session %s", self.session_id)
        return ok

    # ── Frame capture (OK-WW BaseCaptureMethod interface) ──

    def do_get_frame(self) -> Any:
        return self.do_get_frame_wait(0)

    def do_get_frame_wait(self, timeout: float) -> Any:
        if self.exit_event is not None and self.exit_event.is_set():
            return None
        if not self.connected():
            return None

        acquired = self._frame_lock.acquire(timeout=timeout) if timeout > 0 else self._frame_lock.acquire(False)
        if not acquired:
            raise CaptureBusyException("Native stream capture is busy")
        try:
            timeout_ms = max(200, int(round((timeout if timeout > 0 else 2.0) * 1000)))
            frame = self._pull_frame_locked(timeout_ms=timeout_ms)
            if frame is not None:
                self._last_frame = frame
                return frame
            return self._last_frame
        finally:
            self._frame_lock.release()

    def _pull_frame_locked(self, *, timeout_ms: int = 2000) -> Any:
        if self.use_video_ws and not self._video_ws_disabled:
            frame = self._pull_frame_ws_locked(timeout_ms=timeout_ms)
            if frame is not None:
                return frame
        return self._pull_frame_http_locked(timeout_ms=timeout_ms)

    def _pull_frame_ws_locked(self, *, timeout_ms: int = 2000) -> Any:
        sid = self.session_id
        if not sid:
            return None
        path = f"/api/sessions/{urllib.parse.quote(sid, safe='')}/video"
        try:
            if self._video_ws is None:
                self._video_ws = self.client.connect_ws(path, timeout=max(2.0, timeout_ms / 1000.0))
            self._video_ws.send_text("REQ")
            msg = self._video_ws.recv(timeout=max(0.5, timeout_ms / 1000.0))
            if not isinstance(msg, (bytes, bytearray)):
                return None
            width, height, seq, fmt, raw_bgr = parse_cgmf_frame(bytes(msg))
            if fmt != CGMF_FORMAT_BGR24:
                return None
            self._size = (width, height)
            self.last_frame_seq = seq
            return bgr_bytes_to_frame(raw_bgr, width, height, seq=seq)
        except Exception as err:
            logger.debug("Native video WS frame pull failed (falling back to /frame.bgr): %s", err)
            if self._video_ws is not None:
                self._video_ws.close()
                self._video_ws = None
            self._video_ws_disabled = True
            return None

    def _pull_frame_http_locked(self, *, timeout_ms: int = 2000) -> Any:
        if not self.session_id:
            return None
        try:
            res = self.client.get_frame_bgr(
                self.session_id,
                wait_seq=self.last_frame_seq,
                timeout_ms=timeout_ms,
            )
        except Exception as err:
            logger.debug("Native HTTP /frame.bgr failed: %s", err)
            return None
        if res is None:
            return None
        raw, width, height, seq = res
        w = width or self._size[0]
        h = height or self._size[1]
        if w > 0 and h > 0:
            self._size = (w, h)
        if seq > 0:
            self.last_frame_seq = seq
        return bgr_bytes_to_frame(raw, w, h, seq=seq)

    def capture_bgr(self, timeout_ms: int = 2000) -> Any:
        return self.do_get_frame_wait(max(0.1, timeout_ms / 1000.0))

    def capture_jpeg(self, quality: int = 75, width: int | None = 1280) -> bytes | None:
        if not self.connected():
            return None
        try:
            return self.client.get_frame_jpg(self.session_id, quality=quality, width=width)
        except Exception as err:
            logger.debug("Native capture_jpeg failed: %s", err)
            return None

    def capture_png(self) -> bytes | None:
        if not self.connected():
            return None
        frame = self.capture_bgr(timeout_ms=1500)
        if frame is not None:
            try:
                import cv2

                ok, encoded = cv2.imencode(".png", frame)
                if ok:
                    return bytes(encoded)
            except Exception:
                pass
            try:
                import io
                from PIL import Image

                if hasattr(frame, "shape") and isinstance(frame, NativeRawFrame):
                    img = Image.frombytes("RGB", (frame.width, frame.height), frame.data, "raw", "BGR")
                else:
                    img = Image.fromarray(frame[:, :, ::-1])
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                return buf.getvalue()
            except Exception:
                pass
        return self.capture_jpeg(quality=85, width=None)

    # ── Remote interaction helpers (Operator API & NativeStreamInteraction) ──

    def send_input(self, payload: dict[str, Any]) -> bool:
        if not self.connected():
            return False
        try:
            return self.client.send_input(self.session_id, payload)
        except Exception as err:
            logger.debug("Native send_input failed (%s): %s", payload.get("op"), err)
            return False

    def remote_click(self, x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
        payload: dict[str, Any] = {
            "op": "mouse_click",
            "button": str(button or "left"),
            "hold_ms": max(0, int(delay_ms)),
        }
        if x >= 0 and y >= 0:
            payload["x"] = int(round(x))
            payload["y"] = int(round(y))
        return self.send_input(payload)

    def remote_pointer(self, action: str, x: float, y: float, button: str = "left") -> bool:
        act = str(action or "").strip().lower()
        if act == "move":
            return self.send_input({"op": "mouse_move", "x": int(round(x)), "y": int(round(y))})
        if act == "down":
            payload: dict[str, Any] = {"op": "mouse_down", "button": str(button or "left")}
            if x >= 0 and y >= 0:
                payload["x"] = int(round(x))
                payload["y"] = int(round(y))
            return self.send_input(payload)
        if act == "up":
            payload = {"op": "mouse_up", "button": str(button or "left")}
            if x >= 0 and y >= 0:
                payload["x"] = int(round(x))
                payload["y"] = int(round(y))
            return self.send_input(payload)
        raise ValueError(f"Unsupported pointer action: {action}")

    def remote_move_rel(self, dx: float, dy: float) -> bool:
        return self.send_input({"op": "mouse_move_rel", "dx": int(round(dx)), "dy": int(round(dy))})

    def remote_drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration_ms: int = 350,
        steps: int = 16,
        button: str = "left",
    ) -> bool:
        if not self.connected():
            return False
        n = max(2, min(60, int(steps)))
        if not self.remote_pointer("move", x1, y1, button=button):
            return False
        if not self.remote_pointer("down", x1, y1, button=button):
            return False
        sleep_s = max(0.0, (float(duration_ms) / 1000.0) / n)
        try:
            for i in range(1, n + 1):
                ratio = i / n
                nx = float(x1) + (float(x2) - float(x1)) * ratio
                ny = float(y1) + (float(y2) - float(y1)) * ratio
                self.remote_pointer("move", nx, ny, button=button)
                if sleep_s > 0:
                    time.sleep(sleep_s)
        finally:
            self.remote_pointer("up", x2, y2, button=button)
        return True

    def remote_wheel(self, x: float, y: float, delta_y: float = 0, delta_x: float = 0) -> bool:
        # Browser/DOM delta_y < 0 scrolls UP; Win32/WeLink WHEEL_DELTA > 0 (+120) scrolls UP.
        dy = float(delta_y or 0.0)
        if dy == 0.0 and not delta_x:
            return True
        step_delta = 120 if dy < 0 else (-120 if dy > 0 else 0)
        ticks = max(1, int(round(abs(dy) / 120.0))) if dy != 0.0 else 1
        payload: dict[str, Any] = {
            "op": "mouse_wheel",
            "delta": step_delta,
            "ticks": ticks,
        }
        if x >= 0 and y >= 0:
            payload["x"] = int(round(x))
            payload["y"] = int(round(y))
        if delta_x:
            payload["delta_x"] = int(round(delta_x))
        return self.send_input(payload)

    def remote_key(self, key: str, action: str = "press", delay_ms: int = 30) -> bool:
        act = str(action or "press").strip().lower()
        if act == "down":
            return self.send_input({"op": "key_down", "key": str(key)})
        if act == "up":
            return self.send_input({"op": "key_up", "key": str(key)})
        return self.send_input({"op": "key_press", "key": str(key), "hold_ms": max(0, int(delay_ms))})

    def remote_type_text(self, text: str, delay_ms: int = 20) -> bool:
        if not self.connected():
            return False
        ok = True
        for ch in str(text):
            if not self.remote_key(ch, action="press", delay_ms=delay_ms):
                ok = False
        return ok

    # ── Compatibility stubs for browser-centric helpers ──

    def get_current_url(self) -> str:
        return f"native://welink/{self.session_id}" if self.connected() else ""

    def get_visible_text(self) -> str:
        return ""

    def reload_page(self) -> bool:
        return False

    def goto_url(self, url: str) -> bool:
        return False

    def close(self) -> None:
        if self._closed and not self.session_id:
            return
        self._closed = True
        self._events_stop.set()

        if self._events_ws is not None:
            try:
                self._events_ws.close()
            except Exception:
                pass
            self._events_ws = None

        if self._video_ws is not None:
            try:
                self._video_ws.close()
            except Exception:
                pass
            self._video_ws = None

        if self._events_thread is not None and self._events_thread.is_alive() and self._events_thread is not threading.current_thread():
            self._events_thread.join(timeout=2.0)
        self._events_thread = None

        sid = self.session_id
        self.session_id = ""
        self.last_state = "closed"
        if sid:
            logger.info("Closing native WeLink session %s", sid)
            self.client.delete_session(sid)


# ── NativeStreamInteraction (drop-in replacement for BrowserInteraction) ──


class NativeStreamInteraction(_OkBaseInteraction):
    """Drop-in replacement for ``ok.device.interaction.BrowserInteraction`` forwarding inputs to ``cgm-webrtc``."""

    KEY_MAP: dict[str, str] = {
        "esc": "Escape",
        "return": "Enter",
        "enter": "Enter",
        "space": "Space",
        "backspace": "Backspace",
        "tab": "Tab",
        "left": "ArrowLeft",
        "right": "ArrowRight",
        "up": "ArrowUp",
        "down": "ArrowDown",
        "win": "Meta",
        "windows": "Meta",
        "command": "Meta",
        "cmd": "Meta",
        "cmd_l": "MetaLeft",
        "cmd_r": "MetaRight",
        "meta": "Meta",
        "alt": "Alt",
        "lalt": "Alt",
        "ralt": "Alt",
        "alt_l": "AltLeft",
        "alt_r": "AltRight",
        "alt_gr": "AltRight",
        "ctrl": "Control",
        "control": "Control",
        "lctrl": "Control",
        "rctrl": "Control",
        "lcontrol": "Control",
        "rcontrol": "Control",
        "ctrl_l": "ControlLeft",
        "ctrl_r": "ControlRight",
        "shift": "Shift",
        "lshift": "ShiftLeft",
        "rshift": "Shift",
        "shift_l": "ShiftLeft",
        "shift_r": "ShiftRight",
        "pageup": "PageUp",
        "pagedown": "PageDown",
        "page_up": "PageUp",
        "page_down": "PageDown",
        "capslock": "CapsLock",
        "caps_lock": "CapsLock",
        "numlock": "NumLock",
        "num_lock": "NumLock",
        "scrolllock": "ScrollLock",
        "scroll_lock": "ScrollLock",
        "printscreen": "PrintScreen",
        "print_screen": "PrintScreen",
        "delete": "Delete",
        "insert": "Insert",
        "home": "Home",
        "end": "End",
    }

    MIN_CLICK_HOLD_SEC: float = 0.05
    MIN_KEY_HOLD_SEC: float = 0.05

    def __init__(self, capture: NativeStreamCaptureMethod):
        super().__init__(capture)
        self.key_map = dict(self.KEY_MAP)
        self._last_pointer_pos: tuple[int, int] | None = None

    def _map_key(self, key: Any) -> str:
        key_str = str(key).lower()
        if len(key_str) == 1:
            return key_str
        if key_str in self.key_map:
            return self.key_map[key_str]
        if re.fullmatch(r"f(?:[1-9]|1[0-2])", key_str):
            return key_str.upper()
        return key_str.title()

    @staticmethod
    def _norm_button(key: str) -> str:
        k = str(key or "left").lower()
        if k in ("right", "middle"):
            return k
        return "left"

    def clickable(self) -> bool:
        return bool(self.capture is not None and self.capture.connected())

    def activate(self) -> None:
        pass

    def _compute_pre_move(self, fx: int, fy: int) -> tuple[int, int]:
        vw = int(getattr(self.capture, "width", 1920) or 1920)
        vh = int(getattr(self.capture, "height", 1080) or 1080)
        dx = -2 if fx >= 2 else 2
        dy = -2 if fy >= 2 else 2
        pre_x = max(0, min(max(0, vw - 1), fx + dx))
        pre_y = max(0, min(max(0, vh - 1), fy + dy))
        return pre_x, pre_y

    def send_key(self, key: Any, down_time: float = 0.02) -> None:
        mapped = self._map_key(key)
        min_hold_ms = int(round(self.MIN_KEY_HOLD_SEC * 1000))
        hold_ms = max(min_hold_ms, int(round(max(0.0, float(down_time or 0.0)) * 1000)))
        self.capture.remote_key(mapped, action="press", delay_ms=hold_ms)

    def send_key_down(self, key: Any) -> None:
        mapped = self._map_key(key)
        self.capture.remote_key(mapped, action="down")

    def send_key_up(self, key: Any) -> None:
        mapped = self._map_key(key)
        self.capture.remote_key(mapped, action="up")

    def mouse_down(self, x: int = -1, y: int = -1, name: Any = None, key: str = "left") -> None:
        button = self._norm_button(key)
        if x != -1 and y != -1:
            fx, fy = int(round(x)), int(round(y))
            if self._last_pointer_pos is None or self._last_pointer_pos == (fx, fy):
                pre_x, pre_y = self._compute_pre_move(fx, fy)
                self.capture.remote_pointer("move", pre_x, pre_y)
            self._last_pointer_pos = (fx, fy)
        self.capture.remote_pointer("down", x, y, button=button)

    def mouse_up(self, key: str = "left") -> None:
        button = self._norm_button(key)
        self.capture.remote_pointer("up", -1, -1, button=button)

    def move(self, x: int, y: int) -> None:
        if x != -1 and y != -1:
            self._last_pointer_pos = (int(round(x)), int(round(y)))
        self.capture.remote_pointer("move", x, y)

    def move_rel(self, dx: float, dy: float) -> None:
        self.capture.remote_move_rel(dx, dy)

    def move_mouse_relative(self, dx: float, dy: float) -> None:
        self.capture.remote_move_rel(dx, dy)

    def scroll(self, x: int, y: int, scroll_amount: float) -> None:
        # Win32/WeLink WHEEL_DELTA: +120 per tick = scroll UP (scroll_amount > 0), -120 = scroll DOWN (< 0)
        amount = float(scroll_amount or 0.0)
        if amount == 0.0:
            return
        step_delta = 120 if amount > 0 else -120
        ticks = max(1, int(round(abs(amount))))
        payload: dict[str, Any] = {
            "op": "mouse_wheel",
            "delta": step_delta,
            "ticks": ticks,
        }
        if x != -1 and y != -1:
            payload["x"] = int(round(x))
            payload["y"] = int(round(y))
        self.capture.send_input(payload)
        time.sleep(0.02)

    def click(
        self,
        x: int = -1,
        y: int = -1,
        move_back: bool = False,
        name: Any = None,
        down_time: float = 0.01,
        move: bool = True,
        key: str = "left",
    ) -> None:
        button = self._norm_button(key)
        min_hold_ms = int(round(self.MIN_CLICK_HOLD_SEC * 1000))
        hold_ms = max(min_hold_ms, int(round(max(0.0, float(down_time or 0.0)) * 1000)))
        if x != -1 and y != -1:
            fx, fy = int(round(x)), int(round(y))
            if self._last_pointer_pos is None or self._last_pointer_pos == (fx, fy):
                pre_x, pre_y = self._compute_pre_move(fx, fy)
                self.capture.remote_pointer("move", pre_x, pre_y)
            self._last_pointer_pos = (fx, fy)
        self.capture.remote_click(x, y, button=button, delay_ms=hold_ms)

    def input_text(self, text: str) -> None:
        self.capture.remote_type_text(text)

    def swipe(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration: float,
        settle_time: float = 0,
    ) -> None:
        steps = max(4, min(40, int(round(max(100.0, float(duration)) / 25.0))))
        self.capture.remote_drag(x1, y1, x2, y2, duration_ms=int(round(duration)), steps=steps, button="left")
        if settle_time > 0:
            time.sleep(float(settle_time))

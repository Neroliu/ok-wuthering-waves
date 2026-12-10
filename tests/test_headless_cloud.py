"""Comprehensive unit tests for the zero-invasion OK-WW Headless Cloud Gaming plugin.

Runs with stdlib ``unittest`` (and pytest) without requiring a GPU, Chromium, or Windows.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    EXIT_LOGIN_REQUIRED,
    EXIT_MAINTENANCE,
    EXIT_OK,
    LlmVisionError,
    ServerMaintenanceError,
)
from plugins.headless_cloud.config_overlay import (
    DEFAULT_CLOUD_URL,
    PluginSettingsStore,
    build_headless_ok_config,
    decrypt_secret,
    encrypt_secret,
    mask_secret,
)
from plugins.headless_cloud.headless_browser import (
    HeadlessBrowserCaptureMethod,
    PROFILE_LOCK_FILES,
    build_chromium_launch_args,
    clean_profile_locks,
    sanitize_account_tag,
)
from plugins.headless_cloud.kuro_cloud import (
    KuroCloudManager,
    detect_blocking_popup_hint,
    detect_cloud_disconnect_modal,
    detect_queue_preference_modal,
    extract_strict_queue_info,
    match_maintenance_text,
)
from plugins.headless_cloud.llm_vision import LlmVision
from plugins.headless_cloud.notifier import CloudNotifier
from plugins.headless_cloud.runtime import HeadlessRuntime
from plugins.headless_cloud.scheduler import DailyScheduler
from plugins.headless_cloud.server import HeadlessApiService, create_starlette_app
from plugins.headless_cloud.win32_compat import install_win32_compat, posix_check_mutex, release_posix_mutex


class _FakeCapture:
    """In-memory mock browser capture for deterministic unit testing."""

    def __init__(self, visible_text: str = "", live_webrtc: bool = False):
        self.width = 1920
        self.height = 1080
        self._connected = True
        self._visible_text = visible_text
        self._live_webrtc = live_webrtc
        self.frame_source = "WebRTC video" if live_webrtc else "Playwright screenshot"
        self.last_http_error: tuple[int, str, float] | None = None
        self.closed = False
        self.actions: list[tuple[str, Any]] = []
        self.eval_responses: list[Any] = []
        self.frame_handler: Any = None
        self.native_fill_handler: Any = None
        self.native_click_handler: Any = None
        self.native_visible_handler: Any = None
        self.inject_handler: Any = None
        self.auth_signals: dict[str, Any] = {
            "has_token": False,
            "has_sdk_token": False,
            "cuid": "",
            "cookie_keys": [],
            "storage_keys": [],
        }
        self._url = DEFAULT_CLOUD_URL

    def connected(self) -> bool:
        return self._connected and not self.closed

    def close(self) -> None:
        self.closed = True
        self._connected = False

    def has_live_webrtc_video(self) -> bool:
        return self._live_webrtc

    def get_current_url(self) -> str:
        return self._url

    def get_visible_text(self) -> str:
        return self._visible_text

    def capture_png(self) -> bytes:
        # Minimal valid 1x1 PNG header bytes for testing file write
        return b"\x89PNG\r\n\x1a\nfake-png-bytes"

    def capture_clip_png(self, x: float, y: float, width: float, height: float) -> bytes:
        self.actions.append(("clip_png", (x, y, width, height)))
        return b"\x89PNG\r\n\x1a\nfake-clip-png"

    def capture_jpeg(self, quality: int = 75, width: int | None = None) -> bytes:
        return b"\xff\xd8\xff\xe0fake-jpeg-bytes"

    def export_storage_state(self) -> dict[str, Any]:
        return {"cookies": [{"name": "sid", "value": "abc"}], "origins": []}

    def get_auth_signals(self) -> dict[str, Any]:
        return dict(self.auth_signals)

    def has_visible_selector_in_frames(self, selectors: Any, *, prefer_url_substr: str | None = None, timeout_ms: int = 400) -> dict[str, Any]:
        self.actions.append(("has_visible_selector", (selectors, prefer_url_substr)))
        if callable(self.native_visible_handler):
            return self.native_visible_handler(selectors, prefer_url_substr)
        return {"found": False, "selector": "", "frame_url": ""}

    def find_frame_and_fill(self, selectors: Any, value: str, *, prefer_url_substr: str | None = None, timeout_ms: int = 2000) -> dict[str, Any]:
        self.actions.append(("native_fill", (selectors, value, prefer_url_substr)))
        if callable(self.native_fill_handler):
            return self.native_fill_handler(selectors, value, prefer_url_substr)
        return {"ok": False, "selector": "", "frame_url": ""}

    def find_frame_and_click(self, selectors: Any, *, prefer_url_substr: str | None = None, only_if_unchecked: bool = False, timeout_ms: int = 2000) -> dict[str, Any]:
        self.actions.append(("native_click", (selectors, only_if_unchecked, prefer_url_substr)))
        if callable(self.native_click_handler):
            return self.native_click_handler(selectors, only_if_unchecked, prefer_url_substr)
        return {"ok": False, "clicked": False, "already_checked": False, "selector": "", "frame_url": ""}

    def inject_kuro_session(self, sdk_login_info: dict[str, Any], *, kr_sdk_storage: Any = None, reload: bool = True) -> dict[str, Any]:
        self.actions.append(("inject_session", (sdk_login_info, kr_sdk_storage, reload)))
        if callable(self.inject_handler):
            return self.inject_handler(sdk_login_info, kr_sdk_storage, reload)
        return {"ok": False, "reloaded": False, "kr_sdk_written": False}

    def evaluate_js(self, script: str, arg: Any = None) -> Any:
        self.actions.append(("eval", arg))
        if self.eval_responses:
            return self.eval_responses.pop(0)
        return None

    def evaluate_all_frames(self, script: str, arg: Any = None) -> list[dict[str, Any]]:
        self.actions.append(("eval_frames", arg))
        if callable(self.frame_handler):
            return self.frame_handler(script, arg)
        if self.eval_responses:
            val = self.eval_responses.pop(0)
            if isinstance(val, list):
                return val
            return [{"url": self._url, "is_main": True, "offset": [0.0, 0.0], "result": val}]
        return [{"url": self._url, "is_main": True, "offset": [0.0, 0.0], "result": {"text": self._visible_text}}]

    def remote_click(self, x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
        self.actions.append(("click", (x, y, button)))
        return True

    def remote_pointer(self, action: str, x: float, y: float, button: str = "left") -> bool:
        self.actions.append(("pointer", (action, x, y, button)))
        return True

    def remote_drag(self, x1: float, y1: float, x2: float, y2: float, **kw: Any) -> bool:
        self.actions.append(("drag", (x1, y1, x2, y2)))
        return True

    def remote_wheel(self, x: float, y: float, delta_y: float = 0, delta_x: float = 0) -> bool:
        self.actions.append(("wheel", (x, y, delta_y)))
        return True

    def remote_key(self, key: str, action: str = "press", delay_ms: int = 30) -> bool:
        self.actions.append(("key", (key, action)))
        return True

    def remote_type_text(self, text: str, delay_ms: int = 20) -> bool:
        self.actions.append(("type_text", text))
        return True

    def reload_page(self) -> bool:
        self.actions.append(("reload", None))
        return True

    def goto_url(self, url: str) -> bool:
        self._url = url
        self.actions.append(("goto", url))
        return True


class _LocalMockHttpServer:
    """Context manager running an ephemeral localhost HTTP server for Webhook & LLM tests."""

    def __init__(self, responder):
        self.responder = responder
        self.received: list[dict[str, Any]] = []
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self):
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                body = json.loads(raw)
                parent.received.append({
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": body,
                })
                status, resp_obj = parent.responder(self.path, body, dict(self.headers))
                out = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __exit__(self, *args):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class TestWin32Compat(unittest.TestCase):
    def test_win32_stubs_and_posix_mutex(self):
        install_win32_compat(force=True)
        import ctypes
        import win32api  # type: ignore[import-not-found]
        import win32gui  # type: ignore[import-not-found]

        self.assertEqual(win32api.GetCursorPos(), (0, 0))
        self.assertFalse(win32gui.IsWindow(123))
        self.assertEqual(ctypes.windll.user32.SendMessageW(0, 0, 0, 0), 0)
        self.assertTrue(os.environ.get("WINDIR"))
        self.assertTrue((Path(os.environ["WINDIR"]) / "Fonts").is_dir())
        # Ensure stdlib Windows-detector modules (msvcrt/winreg) are NOT poisoned on Linux
        import asyncio
        import subprocess
        import sys
        self.assertNotIn("msvcrt", sys.modules)
        self.assertNotIn("winreg", sys.modules)
        self.assertTrue(hasattr(asyncio, "run"))
        self.assertTrue(hasattr(subprocess, "Popen"))

        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / "test.lock"
            release_posix_mutex()
            self.assertTrue(posix_check_mutex(lock_path=lock_file))
            release_posix_mutex()


class TestConfigOverlay(unittest.TestCase):
    def test_upstream_config_is_not_mutated_and_url_preserved(self):
        upstream = {
            "gui": {"type": "qt"},
            "windows": {"exe": "Client-Win64-Shipping.exe"},
            "browser": {"url": DEFAULT_CLOUD_URL, "resolution": (1920, 1080), "args": ["--force-color-profile=srgb"]},
            "ocr": {"lib": "onnxocr", "params": {"use_openvino": True, "use_npu": True}},
        }
        snapshot = copy.deepcopy(upstream)
        with tempfile.TemporaryDirectory() as td:
            store = PluginSettingsStore(path=Path(td) / "headless_cloud.json")
            cfg = build_headless_ok_config(upstream, store.get())

        self.assertEqual(upstream, snapshot)
        self.assertNotIn("gui", cfg)
        self.assertNotIn("windows", cfg)
        self.assertNotIn("child_session", cfg)
        self.assertEqual(cfg["browser"]["url"], DEFAULT_CLOUD_URL)
        self.assertTrue(cfg["browser"]["headless"])

    def test_secret_encryption_and_masked_update_preservation(self):
        with tempfile.TemporaryDirectory() as td:
            key_path = Path(td) / ".key"
            enc = encrypt_secret("sk-real-secret-123456", key_path=key_path)
            self.assertNotIn("sk-real-secret-123456", enc)
            self.assertEqual(decrypt_secret(enc, key_path=key_path), "sk-real-secret-123456")

            store = PluginSettingsStore(path=Path(td) / "settings.json", key_path=key_path)
            pub = store.update({"llm_vision": {"api_key": "sk-real-secret-123456", "model": "gpt-4o-mini"}})
            self.assertEqual(pub["llm_vision"]["api_key"], mask_secret("sk-real-secret-123456"))
            self.assertTrue(pub["llm_vision"]["api_key_set"])

            # Echoing masked key back must NOT overwrite real secret
            store.update({"llm_vision": {"api_key": pub["llm_vision"]["api_key"], "enabled": True}})
            self.assertEqual(store.get()["llm_vision"]["api_key"], "sk-real-secret-123456")

            # Reloading from disk decrypts properly
            store2 = PluginSettingsStore(path=Path(td) / "settings.json", key_path=key_path)
            self.assertEqual(store2.get()["llm_vision"]["api_key"], "sk-real-secret-123456")


class TestHeadlessBrowserHelpers(unittest.TestCase):
    def test_launch_args_and_lockfile_cleanup(self):
        linux_args = build_chromium_launch_args(1920, 1080, headless=True, mute_audio=True, platform_name="linux")
        self.assertIn("--no-sandbox", linux_args)
        self.assertIn("--disable-dev-shm-usage", linux_args)
        self.assertIn("--mute-audio", linux_args)
        self.assertIn("--lang=zh-CN", linux_args)

        win_args = build_chromium_launch_args(1920, 1080, headless=True, mute_audio=False, platform_name="win32")
        self.assertNotIn("--no-sandbox", win_args)
        self.assertNotIn("--mute-audio", win_args)

        self.assertEqual(sanitize_account_tag("my / acc:1"), "my_acc_1")

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "profile"
            pdir.mkdir()
            for name in PROFILE_LOCK_FILES:
                (pdir / name).write_text("lock", encoding="utf-8")
            removed = clean_profile_locks(pdir)
            self.assertEqual(len(removed), len(PROFILE_LOCK_FILES))
            for name in PROFILE_LOCK_FILES:
                self.assertFalse((pdir / name).exists())


class TestLlmVision(unittest.TestCase):
    def test_locate_analyze_test_and_budget(self):
        def mock_openai(path, body, headers):
            if "pong" in json.dumps(body):
                return 200, {"model": body["model"], "choices": [{"message": {"content": '{"ok": true, "echo": "pong"}'}}]}
            user_str = json.dumps(body["messages"], ensure_ascii=False)
            if "判断这张截图" in user_str:
                return 200, {
                    "choices": [{"message": {"content": '```json\n{"is_maintenance": true, "reason": "维护至10:00"}\n```'}}]
                }
            # Return pixel coordinates to verify automatic normalization
            return 200, {
                "choices": [
                    {
                        "message": {
                            "content": '{"success": true, "data": {"box": [960, 540, 1152, 648], "confidence": 92}, "message": "匹配开始按钮"}'
                        }
                    }
                ]
            }

        with _LocalMockHttpServer(mock_openai) as srv:
            vision = LlmVision(
                base_url=srv.base_url + "/v1",
                api_key="sk-test-token",
                model="gpt-4o-mini",
                is_enabled=True,
                fallback_enabled=True,
                cooldown_seconds=60.0,
                max_calls_per_task=2,
            )
            ping = vision.test_connection()
            self.assertEqual(ping["status"], 200)
            self.assertEqual(srv.received[-1]["headers"].get("Authorization"), "Bearer sk-test-token")

            res = vision.locate(b"\x89PNG\r\n\x1a\ntpl", b"\x89PNG\r\n\x1a\nshot", description="开始游戏")
            self.assertTrue(res.found)
            self.assertAlmostEqual(res.confidence or 0.0, 0.92, places=2)
            self.assertEqual(res.to_pixel_box(1920, 1080), (960, 540, 1152, 648))

            analysis = vision.analyze_screen(b"\x89PNG\r\n\x1a\nshot", "判断这张截图是否在维护")
            self.assertTrue(analysis["is_maintenance"])

            # Verify fallback cooldown & budget
            self.assertTrue(vision.try_consume_fallback_budget())
            self.assertFalse(vision.try_consume_fallback_budget())  # blocked by cooldown
            vision.cooldown_seconds = 0
            self.assertTrue(vision.try_consume_fallback_budget())
            self.assertFalse(vision.try_consume_fallback_budget())  # blocked by max_calls_per_task=2
            vision.reset_task_budget()
            self.assertTrue(vision.try_consume_fallback_budget())

    def test_disabled_raises_clear_error(self):
        v = LlmVision(base_url="", model="", is_enabled=False)
        with self.assertRaises(LlmVisionError):
            v.locate_by_prompt("button", b"\x89PNG\r\n\x1a\n")


class TestKuroCloudAndMaintenance(unittest.TestCase):
    def test_maintenance_detection_web_and_ingame_ocr(self):
        self.assertIsNotNone(match_maintenance_text("公告：当前服务器维护中，预计11:00开服"))
        self.assertIsNone(match_maintenance_text("欢迎来到鸣潮云游戏，点击开始游戏"))

        with tempfile.TemporaryDirectory() as td:
            cap = _FakeCapture(visible_text="系统提示\n服务器维护中，暂不可用\n预计11:00恢复")
            mgr = KuroCloudManager(
                capture_getter=lambda: cap,
                settings_getter=lambda: {"maintenance": {"enabled": True, "confirm_checks": 2, "confirm_interval": 0.01, "save_screenshot": True}},
                logs_dir=Path(td),
                sessions_dir=Path(td) / "sessions",
            )
            detail = mgr.check_web_maintenance(confirm=True)
            self.assertIsNotNone(detail)
            self.assertEqual(mgr.state, "maintenance")
            self.assertTrue(Path(mgr.maintenance_info["screenshot_path"]).is_file())

            # In-game OCR requires 2 consecutive hits
            mgr.reset_maintenance()
            self.assertIsNone(mgr.check_ingame_ocr_maintenance(["服务器正在维护中"]))
            hit = mgr.check_ingame_ocr_maintenance(["服务器正在维护中"])
            self.assertIsNotNone(hit)

    def test_sms_login_and_captcha_detection(self):
        from plugins.headless_cloud import kuro_cloud as kc

        with tempfile.TemporaryDirectory() as td:
            state = {
                "dialog": False,
                "captcha": False,
                "countdown": 0,
                "logged_in": False,
                "error": "",
            }
            cap = _FakeCapture(visible_text="开始游戏 登录")

            def _handler(script: str, arg: Any = None):
                if script is kc._INSPECT_LOGIN_JS:
                    return [
                        {
                            "url": DEFAULT_CLOUD_URL,
                            "is_main": True,
                            "offset": [0.0, 0.0],
                            "result": {
                                "text": cap._visible_text,
                                "login_dialog_visible": state["dialog"],
                                "login_trigger_visible": not state["logged_in"],
                                "user_profile_visible": state["logged_in"],
                                "captcha_active": state["captcha"],
                                "captcha_box": {"x": 50, "y": 60, "width": 280, "height": 200} if state["captcha"] else None,
                                "captcha_hint": "请完成安全验证" if state["captcha"] else "",
                                "sms_countdown": state["countdown"],
                                "sms_sent_toast": False,
                                "error_message": state["error"],
                            },
                        }
                    ]
                if script is kc._CLICK_TEXT_JS:
                    state["dialog"] = True
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "登录"}}]
                if script is kc._FILL_PHONE_JS:
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"ok": True, "stage": "phone_filled"}}]
                if script is kc._CLICK_SEND_CODE_JS:
                    state["captcha"] = True
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "获取验证码"}}]
                return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": None}]

            cap.frame_handler = _handler
            mgr = KuroCloudManager(
                capture_getter=lambda: cap,
                settings_getter=lambda: {"maintenance": {"enabled": True}},
                logs_dir=Path(td),
                sessions_dir=Path(td) / "sessions",
            )
            res = mgr.sms_send_code("13800138000")
            self.assertTrue(res["ok"])
            self.assertFalse(res["logged_in"])
            self.assertTrue(res.get("captcha_required"))
            self.assertEqual(res["stage"], "captcha_required")

    def test_unauthenticated_landing_page_never_reports_logged_in(self):
        from plugins.headless_cloud import kuro_cloud as kc

        with tempfile.TemporaryDirectory() as td:
            # Landing page displays "开始游戏 / 进入游戏 / 云游戏时长" even before logging in
            cap = _FakeCapture(visible_text="云·鸣潮 开始游戏 进入游戏 云游戏时长")

            def _handler(script: str, arg: Any = None):
                if script is kc._INSPECT_LOGIN_JS:
                    return [
                        {
                            "url": DEFAULT_CLOUD_URL,
                            "is_main": True,
                            "offset": [0.0, 0.0],
                            "result": {
                                "text": cap._visible_text,
                                "login_dialog_visible": False,
                                "login_trigger_visible": True,
                                "user_profile_visible": False,
                                "captcha_active": False,
                                "captcha_box": None,
                                "captcha_hint": "",
                                "sms_countdown": 0,
                                "sms_sent_toast": False,
                                "error_message": "",
                            },
                        }
                    ]
                return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": None}]

            cap.frame_handler = _handler
            mgr = KuroCloudManager(
                capture_getter=lambda: cap,
                settings_getter=lambda: {"maintenance": {"enabled": True}},
                logs_dir=Path(td),
                sessions_dir=Path(td) / "sessions",
            )
            st = mgr.inspect_login_state()
            self.assertFalse(st["logged_in"])
            self.assertEqual(st["state"], "need_login")
            cloud_st = mgr.inspect_state(check_maintenance=False)
            self.assertEqual(cloud_st["state"], "need_login")
            self.assertFalse(cloud_st["logged_in"])

    def test_stepwise_login_http_api_full_flow_and_strict_verification(self):
        from plugins.headless_cloud import kuro_cloud as kc

        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(
                settings_path=Path(td) / "headless_cloud.json",
                configs_dir=Path(td),
                logs_dir=Path(td) / "logs",
            )
            api = HeadlessApiService(rt, access_token="")

            # 0. Browser stopped -> status query returns 200 with logged_in=False; action returns 400
            st, res = api.handle_json("GET", "/api/cloudgame/login/status")
            self.assertEqual(st, 200)
            self.assertTrue(res["success"])
            self.assertFalse(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "browser_not_running")

            st, res = api.handle_json("GET", "/api/cloudgame/login/captcha")
            self.assertEqual(st, 200)
            self.assertFalse(res["data"]["captcha_required"])
            self.assertEqual(res["data"]["stage"], "browser_not_running")

            st, res = api.handle_json("POST", "/api/cloudgame/login/open")
            self.assertEqual(st, 400)
            self.assertFalse(res["success"])

            # Attach fake browser simulating Kuro Cloud SPA + iframe CAPTCHA
            sim = {
                "dialog": False,
                "trigger": True,
                "profile": False,
                "captcha": False,
                "countdown": 0,
                "error": "",
                "submit_mode": "error",  # 'error' -> 'timeout' -> 'success'
            }
            cap = _FakeCapture(visible_text="云·鸣潮 开始游戏 登录")

            def _handler(script: str, arg: Any = None):
                if script is kc._INSPECT_LOGIN_JS:
                    frames = [
                        {
                            "url": DEFAULT_CLOUD_URL,
                            "is_main": True,
                            "offset": [0.0, 0.0],
                            "result": {
                                "text": cap._visible_text,
                                "login_dialog_visible": sim["dialog"],
                                "login_trigger_visible": sim["trigger"],
                                "user_profile_visible": sim["profile"],
                                "captcha_active": False,
                                "captcha_box": None,
                                "captcha_hint": "",
                                "sms_countdown": sim["countdown"],
                                "sms_sent_toast": False,
                                "error_message": sim["error"],
                            },
                        }
                    ]
                    if sim["captcha"]:
                        frames.append(
                            {
                                "url": "https://captcha.example/widget",
                                "is_main": False,
                                "offset": [100.0, 50.0],
                                "result": {
                                    "text": "请完成安全验证",
                                    "login_dialog_visible": False,
                                    "login_trigger_visible": False,
                                    "user_profile_visible": False,
                                    "captcha_active": True,
                                    "captcha_box": {"x": 20.0, "y": 30.0, "width": 300.0, "height": 200.0},
                                    "captcha_hint": "请完成安全验证",
                                    "sms_countdown": 0,
                                    "sms_sent_toast": False,
                                    "error_message": "",
                                },
                            }
                        )
                    return frames
                if script is kc._CLICK_TEXT_JS:
                    sim["dialog"] = True
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "登录"}}]
                if script is kc._FILL_PHONE_JS:
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"ok": sim["dialog"], "stage": "phone_filled"}}]
                if script is kc._CLICK_SEND_CODE_JS:
                    sim["captcha"] = True
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "获取验证码"}}]
                if script is kc._CLICK_CAPTCHA_REFRESH_JS:
                    return [{"url": "https://captcha.example/widget", "is_main": False, "offset": [100.0, 50.0], "result": {"clicked": True, "text": "刷新"}}]
                if script is kc._FILL_CODE_JS:
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"ok": True, "stage": "code_filled"}}]
                if script is kc._CLICK_LOGIN_SUBMIT_JS:
                    if sim["submit_mode"] == "error":
                        sim["error"] = "验证码错误"
                    elif sim["submit_mode"] == "timeout":
                        sim["error"] = ""
                    elif sim["submit_mode"] == "success":
                        sim["error"] = ""
                        sim["dialog"] = False
                        sim["trigger"] = False
                        sim["profile"] = True
                        cap.auth_signals = {
                            "has_token": True,
                            "has_sdk_token": True,
                            "cuid": "10086123",
                            "cookie_keys": [],
                            "storage_keys": [],
                        }
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"ok": True, "clicked": True, "text": "登录"}}]
                return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": None}]

            cap.frame_handler = _handler
            rt._browser_capture = cap

            # 1. Open login dialog -> 200, logged_in MUST still be False
            st, res = api.handle_json("POST", "/api/cloudgame/login/open", body={"timeout": 0.2, "poll_interval": 0.05})
            self.assertEqual(st, 200)
            self.assertTrue(res["success"])
            self.assertFalse(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "login_dialog_open")

            # 2. Input phone: invalid -> 400; valid -> 200 & logged_in=False
            st, res = api.handle_json("POST", "/api/cloudgame/login/phone", body={"phone": "abc"})
            self.assertEqual(st, 400)
            self.assertEqual(res["data"]["stage"], "invalid_phone")

            st, res = api.handle_json("POST", "/api/cloudgame/login/phone", body={"phone": "13800138000", "agree": True})
            self.assertEqual(st, 200)
            self.assertFalse(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "phone_filled")
            self.assertEqual(res["data"]["phone_masked"], "138****8000")

            # 3. Send SMS code -> triggers iframe CAPTCHA with offset-adjusted box
            st, res = api.handle_json("POST", "/api/cloudgame/login/code/send", body={"timeout": 0.2, "poll_interval": 0.05})
            self.assertEqual(st, 200)
            self.assertFalse(res["data"]["logged_in"])
            self.assertTrue(res["data"]["captcha_required"])
            self.assertEqual(res["data"]["stage"], "captcha_required")
            self.assertEqual(res["data"]["captcha"]["box"], {"x": 120.0, "y": 80.0, "width": 300.0, "height": 200.0})

            # 4. Captcha query + cropped image + refresh + human drag forwarding
            st, res = api.handle_json("GET", "/api/cloudgame/login/captcha")
            self.assertEqual(st, 200)
            self.assertTrue(res["data"]["captcha_required"])

            img_st, img_bytes, media = api.get_captcha_image_bytes()
            self.assertEqual(img_st, 200)
            self.assertEqual(media, "image/png")
            self.assertTrue(img_bytes.startswith(b"\x89PNG"))
            self.assertIn(("clip_png", (120.0, 80.0, 300.0, 200.0)), cap.actions)

            # Refresh captcha -> 200 with stage="captcha_refreshed" and captcha still active
            st, res = api.handle_json("POST", "/api/cloudgame/login/captcha/interact", body={"action": "refresh", "wait_after": 0})
            self.assertEqual(st, 200)
            self.assertTrue(res["success"])
            self.assertEqual(res["data"]["stage"], "captcha_refreshed")
            self.assertTrue(res["data"]["captcha_required"])

            # Clicks when captcha remains active -> 400 captcha_still_required
            st, res = api.handle_json(
                "POST",
                "/api/cloudgame/login/captcha/interact",
                body={"action": "clicks", "points": [{"x": 10, "y": 20}], "relative_to_box": True, "wait_after": 0},
            )
            self.assertEqual(st, 400)
            self.assertEqual(res["data"]["stage"], "captcha_still_required")
            self.assertIn(("click", (130.0, 100.0, "left")), cap.actions)

            # Human completes slider drag -> captcha clears and SMS countdown starts
            orig_drag = cap.remote_drag

            def _drag_clears(x1, y1, x2, y2, **kw):
                orig_drag(x1, y1, x2, y2, **kw)
                sim["captcha"] = False
                sim["countdown"] = 58
                return True

            cap.remote_drag = _drag_clears  # type: ignore[method-assign]
            st, res = api.handle_json(
                "POST",
                "/api/cloudgame/login/captcha/interact",
                body={"action": "drag", "x1": 10, "y1": 20, "x2": 160, "y2": 20, "relative_to_box": True, "wait_after": 0},
            )
            self.assertEqual(st, 200)
            self.assertTrue(res["success"])
            self.assertFalse(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "captcha_passed_code_sent")
            self.assertEqual(res["data"]["sms_countdown"], 58)
            self.assertIn(("drag", (130.0, 100.0, 280.0, 100.0)), cap.actions)

            # Captcha image returns 404 once cleared
            img_st, _, _ = api.get_captcha_image_bytes()
            self.assertEqual(img_st, 404)

            # 5. Input SMS code
            st, res = api.handle_json("POST", "/api/cloudgame/login/code/input", body={"code": "12"})
            self.assertEqual(st, 400)
            self.assertEqual(res["data"]["stage"], "invalid_code")

            st, res = api.handle_json("POST", "/api/cloudgame/login/code/input", body={"code": "654321"})
            self.assertEqual(st, 200)
            self.assertFalse(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "code_filled")

            # 6a. Submit with wrong code -> 400, success=False, logged_in=False
            sim["submit_mode"] = "error"
            st, res = api.handle_json("POST", "/api/cloudgame/login/submit", body={"timeout": 0.2, "poll_interval": 0.05})
            self.assertEqual(st, 400)
            self.assertFalse(res["success"])
            self.assertFalse(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "login_failed")

            # 6b. Submit timeout without confirmed login -> 400, success=False, logged_in=False (NEVER false success!)
            sim["submit_mode"] = "timeout"
            st, res = api.handle_json("POST", "/api/cloudgame/login/submit", body={"timeout": 0.1, "poll_interval": 0.05})
            self.assertEqual(st, 400)
            self.assertFalse(res["success"])
            self.assertFalse(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "login_timeout")

            # Legacy /api/cloudgame/sms/verify must also fail when not actually logged in
            st, res = api.handle_json(
                "POST",
                "/api/cloudgame/sms/verify",
                body={"code": "654321", "timeout": 0.1, "poll_interval": 0.05},
            )
            self.assertEqual(st, 400)
            self.assertFalse(res["success"])
            self.assertFalse(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "login_timeout")

            # 6c. Submit with real login confirmed -> 200, success=True, logged_in=True, session backup saved
            sim["submit_mode"] = "success"
            st, res = api.handle_json(
                "POST",
                "/api/cloudgame/login/submit",
                body={"account_tag": "acct1", "timeout": 0.3, "poll_interval": 0.05},
            )
            self.assertEqual(st, 200)
            self.assertTrue(res["success"])
            self.assertTrue(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "logged_in")
            self.assertTrue((Path(td) / "cloud_sessions" / "acct1.enc").is_file())

            # Status now reports logged_in=True
            st, res = api.handle_json("GET", "/api/cloudgame/login/status")
            self.assertEqual(st, 200)
            self.assertTrue(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "logged_in")

    def test_login_open_and_send_code_failure_cases(self):
        from plugins.headless_cloud import kuro_cloud as kc

        with tempfile.TemporaryDirectory() as td:
            cap = _FakeCapture(visible_text="云·鸣潮")
            cap.frame_handler = lambda script, arg=None: [
                {
                    "url": DEFAULT_CLOUD_URL,
                    "is_main": True,
                    "offset": [0.0, 0.0],
                    "result": (
                        {"clicked": True, "text": "获取验证码"}
                        if script is kc._CLICK_SEND_CODE_JS
                        else {
                            "text": "云·鸣潮",
                            "login_dialog_visible": False,
                            "login_trigger_visible": True,
                            "user_profile_visible": False,
                            "captcha_active": False,
                            "captcha_box": None,
                            "captcha_hint": "",
                            "sms_countdown": 0,
                            "sms_sent_toast": False,
                            "error_message": "",
                        }
                    ),
                }
            ]
            mgr = KuroCloudManager(
                capture_getter=lambda: cap,
                settings_getter=lambda: {"maintenance": {"enabled": True}},
                logs_dir=Path(td),
                sessions_dir=Path(td) / "sessions",
            )
            res_open = mgr.login_open(timeout=0.1, poll_interval=0.05)
            self.assertFalse(res_open["ok"])
            self.assertFalse(res_open["logged_in"])
            self.assertEqual(res_open["stage"], "login_dialog_not_found")

            res_send = mgr.login_send_code(timeout=0.1, poll_interval=0.05)
            self.assertFalse(res_send["ok"])
            self.assertFalse(res_send["logged_in"])
            self.assertEqual(res_send["stage"], "send_unconfirmed")

            # Legacy sms_verify_code with fast timeout must return ok=False when not logged in
            res_verify = mgr.sms_verify_code("123456", timeout=0.1, poll_interval=0.05)
            self.assertFalse(res_verify["ok"])
            self.assertFalse(res_verify["logged_in"])

    def test_h5_sdk_native_controls_strict_pinia_token_and_session_inject(self):
        from plugins.headless_cloud import kuro_cloud as kc

        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(
                settings_path=Path(td) / "headless_cloud.json",
                configs_dir=Path(td),
                logs_dir=Path(td) / "logs",
            )
            api = HeadlessApiService(rt, access_token="")

            h5_url = "https://usercenter.kurogames.com/pro/h5_sdk/index.html"
            sim = {
                "h5_open": False,
                "phone": "",
                "agreed": False,
                "code": "",
                "countdown": 0,
                "logged_in": False,
                "cuid": "",
            }
            cap = _FakeCapture(visible_text="云·鸣潮 开始游戏")
            # Even with NO login trigger visible on landing page, has_sdk_token=False MUST mean logged_in=False
            cap.auth_signals = {
                "has_token": False,
                "has_sdk_token": False,
                "cuid": "",
                "cookie_keys": [],
                "storage_keys": [],
            }

            def _frame_handler(script: str, arg: Any = None):
                if script is kc._INSPECT_LOGIN_JS:
                    frames = [
                        {
                            "url": DEFAULT_CLOUD_URL,
                            "is_main": True,
                            "offset": [0.0, 0.0],
                            "result": {
                                "text": "云·鸣潮 进入游戏 通行证ID: 10086" if sim["logged_in"] else "云·鸣潮 开始游戏",
                                "login_dialog_visible": False,
                                "login_trigger_visible": False,
                                "user_profile_visible": sim["logged_in"],
                                "h5_sdk_phone_visible": False,
                                "h5_sdk_code_visible": False,
                                "captcha_active": False,
                                "captcha_box": None,
                                "captcha_hint": "",
                                "sms_countdown": 0,
                                "sms_sent_toast": False,
                                "error_message": "",
                            },
                        }
                    ]
                    if sim["h5_open"]:
                        frames.append(
                            {
                                "url": h5_url,
                                "is_main": False,
                                "offset": [600.0, 200.0],
                                "result": {
                                    "text": f"手机号登录 {sim['countdown']}s" if sim["countdown"] else "手机号登录 获取验证码",
                                    "login_dialog_visible": True,
                                    "login_trigger_visible": False,
                                    "user_profile_visible": False,
                                    "h5_sdk_phone_visible": True,
                                    "h5_sdk_code_visible": True,
                                    "captcha_active": False,
                                    "captcha_box": None,
                                    "captcha_hint": "",
                                    "sms_countdown": sim["countdown"],
                                    "sms_sent_toast": False,
                                    "error_message": "",
                                },
                            }
                        )
                    return frames
                if script is kc._CLICK_TEXT_JS:
                    sim["h5_open"] = True
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "开始游戏"}}]
                return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": None}]

            def _visible_handler(selectors, prefer_url):
                if sim["h5_open"] and "#anchor-phone" in selectors:
                    return {"found": True, "selector": "#anchor-phone", "frame_url": h5_url}
                return {"found": False, "selector": "", "frame_url": ""}

            def _fill_handler(selectors, value, prefer_url):
                if not sim["h5_open"]:
                    return {"ok": False, "selector": "", "frame_url": ""}
                if "#anchor-phone" in selectors:
                    sim["phone"] = value
                    return {"ok": True, "selector": "#anchor-phone", "frame_url": h5_url}
                if "#anchor-code" in selectors:
                    sim["code"] = value
                    return {"ok": True, "selector": "#anchor-code", "frame_url": h5_url}
                return {"ok": False, "selector": "", "frame_url": ""}

            def _click_handler(selectors, only_if_unchecked, prefer_url):
                if not sim["h5_open"]:
                    return {"ok": False, "clicked": False, "already_checked": False, "selector": "", "frame_url": ""}
                if "#anchor-agreement" in selectors:
                    if only_if_unchecked and sim["agreed"]:
                        return {"ok": True, "clicked": False, "already_checked": True, "selector": "#anchor-agreement", "frame_url": h5_url}
                    sim["agreed"] = True
                    return {"ok": True, "clicked": True, "already_checked": False, "selector": "#anchor-agreement", "frame_url": h5_url}
                if "#anchor-get-code" in selectors:
                    sim["countdown"] = 60
                    return {"ok": True, "clicked": True, "already_checked": False, "selector": "#anchor-get-code", "frame_url": h5_url}
                if "#anchor-login" in selectors:
                    sim["h5_open"] = False
                    sim["logged_in"] = True
                    sim["cuid"] = "99887766"
                    cap.auth_signals = {
                        "has_token": True,
                        "has_sdk_token": True,
                        "cuid": "99887766",
                        "cookie_keys": [],
                        "storage_keys": [],
                    }
                    return {"ok": True, "clicked": True, "already_checked": False, "selector": "#anchor-login", "frame_url": h5_url}
                return {"ok": False, "clicked": False, "already_checked": False, "selector": "", "frame_url": ""}

            cap.frame_handler = _frame_handler
            cap.native_visible_handler = _visible_handler
            cap.native_fill_handler = _fill_handler
            cap.native_click_handler = _click_handler
            rt._browser_capture = cap

            # 1. Landing page without login trigger and without Pinia sdkLoginInfo MUST be logged_in=False
            st, res = api.handle_json("GET", "/api/cloudgame/login/status")
            self.assertEqual(st, 200)
            self.assertFalse(res["data"]["logged_in"])
            self.assertFalse(res["data"]["has_sdk_token"])
            self.assertEqual(res["data"]["state"], "need_login")

            # 2. login/open with force=True opens Kuro H5 SDK iframe & detects #anchor-phone
            st, res = api.handle_json("POST", "/api/cloudgame/login/open", body={"force": True, "timeout": 0.3, "poll_interval": 0.05})
            self.assertEqual(st, 200)
            self.assertFalse(res["data"]["logged_in"])
            self.assertTrue(res["data"]["h5_sdk_frame_present"])
            self.assertTrue(res["data"]["h5_sdk_phone_visible"])

            # 3. Native #anchor-phone fill + #anchor-agreement click
            st, res = api.handle_json("POST", "/api/cloudgame/login/phone", body={"phone": "13900139000", "agree": True})
            self.assertEqual(st, 200)
            self.assertEqual(sim["phone"], "13900139000")
            self.assertTrue(sim["agreed"])
            self.assertEqual(res["data"]["selector"], "#anchor-phone")

            # 4. Native #anchor-get-code click -> countdown 60s
            st, res = api.handle_json("POST", "/api/cloudgame/login/code/send", body={"timeout": 0.3, "poll_interval": 0.05})
            self.assertEqual(st, 200)
            self.assertEqual(res["data"]["stage"], "code_sent")
            self.assertEqual(res["data"]["sms_countdown"], 60)

            # 5. Native 4-digit SMS code fill on #anchor-code
            st, res = api.handle_json("POST", "/api/cloudgame/login/code/input", body={"code": "4829"})
            self.assertEqual(st, 200)
            self.assertEqual(sim["code"], "4829")
            self.assertEqual(res["data"]["selector"], "#anchor-code")

            # 6. Native #anchor-login submit -> verified via has_sdk_token + cuid
            st, res = api.handle_json("POST", "/api/cloudgame/login/submit", body={"account_tag": "h5acct", "timeout": 0.3, "poll_interval": 0.05})
            self.assertEqual(st, 200)
            self.assertTrue(res["success"])
            self.assertTrue(res["data"]["logged_in"])
            self.assertTrue(res["data"]["has_sdk_token"])
            self.assertEqual(res["data"]["cuid"], "99887766")

            # 7. force=True on login/open works even when currently logged in
            st, res = api.handle_json("POST", "/api/cloudgame/login/open", body={"force": True, "timeout": 0.2, "poll_interval": 0.05})
            self.assertEqual(st, 200)
            self.assertEqual(res["data"]["stage"], "login_dialog_open")

            # 8. POST /api/cloudgame/session/inject validation + success + unverified failure
            sim["h5_open"] = False
            sim["logged_in"] = False
            cap.auth_signals = {"has_token": False, "has_sdk_token": False, "cuid": "", "cookie_keys": [], "storage_keys": []}

            st, res = api.handle_json("POST", "/api/cloudgame/session/inject", body={"sdk_login_info": {"token": "only-tok"}})
            self.assertEqual(st, 400)
            self.assertEqual(res["data"]["stage"], "invalid_session")

            def _inject_ok(info, kr_sdk, reload_flag):
                sim["logged_in"] = True
                sim["cuid"] = info["cuid"]
                cap.auth_signals = {
                    "has_token": True,
                    "has_sdk_token": True,
                    "cuid": info["cuid"],
                    "cookie_keys": [],
                    "storage_keys": [],
                }
                return {"ok": True, "reloaded": reload_flag, "kr_sdk_written": kr_sdk is not None}

            cap.inject_handler = _inject_ok
            st, res = api.handle_json(
                "POST",
                "/api/cloudgame/session/inject",
                body={
                    "account_tag": "inj1",
                    "sdk_login_info": {"token": "tok-xyz", "cuid": "77665544", "phone": "139****9000"},
                    "kr_sdk_storage": {"token": "tok-xyz"},
                    "reload": True,
                    "verify_timeout": 0.3,
                    "poll_interval": 0.05,
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(res["success"])
            self.assertTrue(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "session_injected")
            self.assertEqual(res["data"]["cuid"], "77665544")
            self.assertTrue(res["data"]["kr_sdk_written"])
            self.assertTrue((Path(td) / "cloud_sessions" / "inj1.enc").is_file())

            # Unverified inject (token rejected by page) must return 400
            sim["logged_in"] = False
            cap.auth_signals = {"has_token": False, "has_sdk_token": False, "cuid": "", "cookie_keys": [], "storage_keys": []}
            cap.inject_handler = lambda info, kr_sdk, reload_flag: {"ok": True, "reloaded": True, "kr_sdk_written": False}
            st, res = api.handle_json(
                "POST",
                "/api/cloudgame/session/inject",
                body={"sdk_login_info": {"token": "expired", "cuid": "12345"}, "verify_timeout": 0.1, "poll_interval": 0.05},
            )
            self.assertEqual(st, 400)
            self.assertFalse(res["success"])
            self.assertFalse(res["data"]["logged_in"])
            self.assertEqual(res["data"]["stage"], "session_inject_unverified")

    def test_fullscreen_gift_popup_not_misclassified_as_queue_and_dismissed_in_enter_game(self):
        from plugins.headless_cloud import kuro_cloud as kc

        # 1. Strict queue detection vs. 赠送畅玩卡 / 点击空白处关闭 / promo copy
        gift_popup_text = (
            "恭喜获得赠送畅玩卡\n"
            "畅玩卡享快速通道免排队，告别排队中，减少预计等待时间\n"
            "点击空白处关闭"
        )
        self.assertEqual(detect_blocking_popup_hint(gift_popup_text), "点击空白处关闭")
        self.assertEqual(extract_strict_queue_info(gift_popup_text), "")

        promo_lobby_text = "云·鸣潮\n开通畅玩卡享免排队快速通道\n开始游戏"
        self.assertEqual(extract_strict_queue_info(promo_lobby_text), "")

        real_queue_text = "云·鸣潮\n当前排队人数：42\n前方还有 42 人\n预计等待 5 分钟"
        self.assertIn("当前排队人数：42", extract_strict_queue_info(real_queue_text))

        # 2. Full enter_game() flow:
        #    Stage 0: logged in, blocked by fullscreen 赠送畅玩卡 popup ('点击空白处关闭')
        #    Stage 1: blank-corner remote_click dismisses popup -> clicks '开始游戏' -> enters real queue
        #    Stage 2: queue finishes -> live WebRTC video stream starts -> enter_game() returns ok=True, state='in_game'
        with tempfile.TemporaryDirectory() as td:
            sim = {
                "popup_open": True,
                "started_clicked": False,
                "queue_polls": 0,
                "video_live": False,
            }
            cap = _FakeCapture(visible_text=gift_popup_text)
            cap.auth_signals = {
                "has_token": True,
                "has_sdk_token": True,
                "cuid": "10086999",
                "cookie_keys": [],
                "storage_keys": [],
            }

            orig_click = cap.remote_click

            def _click_dismisses_popup(x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
                orig_click(x, y, button=button, delay_ms=delay_ms)
                if sim["popup_open"]:
                    sim["popup_open"] = False
                    cap._visible_text = "云·鸣潮 通行证ID: 10086999 开始游戏"
                return True

            cap.remote_click = _click_dismisses_popup  # type: ignore[method-assign]
            cap.has_live_webrtc_video = lambda: bool(sim["video_live"])  # type: ignore[method-assign]

            def _handler(script: str, arg: Any = None):
                if script is kc._INSPECT_LOGIN_JS:
                    if sim["popup_open"]:
                        txt = gift_popup_text
                    elif sim["started_clicked"] and not sim["video_live"]:
                        sim["queue_polls"] += 1
                        if sim["queue_polls"] >= 2:
                            sim["video_live"] = True
                            txt = ""
                        else:
                            txt = "正在排队中\n前方还有 8 人\n预计等待 1 分钟"
                    else:
                        txt = "云·鸣潮 通行证ID: 10086999 开始游戏"
                    return [
                        {
                            "url": DEFAULT_CLOUD_URL,
                            "is_main": True,
                            "offset": [0.0, 0.0],
                            "result": {
                                "text": txt,
                                "login_dialog_visible": False,
                                "login_trigger_visible": False,
                                "user_profile_visible": True,
                                "h5_sdk_phone_visible": False,
                                "h5_sdk_code_visible": False,
                                "popup_blocking": sim["popup_open"],
                                "popup_hint": "点击空白处关闭" if sim["popup_open"] else "",
                                "captcha_active": False,
                                "captcha_box": None,
                                "captcha_hint": "",
                                "sms_countdown": 0,
                                "sms_sent_toast": False,
                                "error_message": "",
                            },
                        }
                    ]
                if script is kc._DISMISS_POPUP_JS:
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"dismissed": False, "method": "", "hint": ""}}]
                if script is kc._CLICK_TEXT_JS:
                    candidates = arg or []
                    if not sim["popup_open"] and "开始游戏" in candidates:
                        sim["started_clicked"] = True
                        return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "开始游戏"}}]
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": False, "text": ""}}]
                return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": None}]

            cap.frame_handler = _handler
            mgr = KuroCloudManager(
                capture_getter=lambda: cap,
                settings_getter=lambda: {"maintenance": {"enabled": False}, "cloud": {"queue_timeout": 10}},
                logs_dir=Path(td),
                sessions_dir=Path(td) / "sessions",
            )

            # Before enter_game, state must be logged_in_lobby (with popup_blocking=True), NOT in_queue!
            st0 = mgr.inspect_state(check_maintenance=False)
            self.assertEqual(st0["state"], "logged_in_lobby")
            self.assertTrue(st0["popup_blocking"])
            self.assertEqual(st0["queue_info"], "")

            res = mgr.enter_game(timeout=5.0, poll_interval=0.05, account_tag="gift_user")
            self.assertTrue(res["ok"])
            self.assertEqual(res["state"], "in_game")
            self.assertFalse(sim["popup_open"])
            self.assertTrue(sim["started_clicked"])
            self.assertTrue(any(act[0] == "click" for act in cap.actions))

    def test_queue_preference_modal_selects_speed_priority_and_confirms(self):
        from plugins.headless_cloud import kuro_cloud as kc

        pref_text = "排队模式偏好\n游戏体验优先：画质与延迟更佳\n排队速度优先：更快进入游戏\n确定"
        self.assertTrue(detect_queue_preference_modal(pref_text))
        self.assertEqual(extract_strict_queue_info(pref_text), "")

        with tempfile.TemporaryDirectory() as td:
            sim = {
                "pref_open": False,
                "speed_selected": False,
                "pref_confirmed": False,
                "video_live": False,
            }
            cap = _FakeCapture(visible_text="云·鸣潮 开始游戏")
            cap.auth_signals = {
                "has_token": True,
                "has_sdk_token": True,
                "cuid": "10086888",
                "cookie_keys": [],
                "storage_keys": [],
            }
            cap.has_live_webrtc_video = lambda: bool(sim["video_live"])  # type: ignore[method-assign]

            def _handler(script: str, arg: Any = None):
                if script is kc._INSPECT_LOGIN_JS:
                    txt = pref_text if sim["pref_open"] else "云·鸣潮 开始游戏"
                    return [
                        {
                            "url": DEFAULT_CLOUD_URL,
                            "is_main": True,
                            "offset": [0.0, 0.0],
                            "result": {
                                "text": txt,
                                "login_dialog_visible": False,
                                "login_trigger_visible": False,
                                "user_profile_visible": True,
                                "h5_sdk_phone_visible": False,
                                "h5_sdk_code_visible": False,
                                "popup_blocking": False,
                                "popup_hint": "",
                                "captcha_active": False,
                                "captcha_box": None,
                                "captcha_hint": "",
                                "sms_countdown": 0,
                                "sms_sent_toast": False,
                                "error_message": "",
                            },
                        }
                    ]
                if script is kc._DISMISS_POPUP_JS:
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"dismissed": False, "method": "", "hint": ""}}]
                if script is kc._CLICK_TEXT_JS:
                    candidates = arg or []
                    if "开始游戏" in candidates and not sim["pref_confirmed"]:
                        sim["pref_open"] = True
                        return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "开始游戏"}}]
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": False, "text": ""}}]
                if script is kc._CLICK_QUEUE_PREF_OPTION_JS:
                    if sim["pref_open"]:
                        sim["speed_selected"] = True
                        return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "排队速度优先"}}]
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": False, "text": ""}}]
                if script is kc._CLICK_QUEUE_PREF_CONFIRM_JS:
                    if sim["pref_open"] and sim["speed_selected"]:
                        sim["pref_open"] = False
                        sim["pref_confirmed"] = True
                        sim["video_live"] = True
                        return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "确定"}}]
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": False, "text": ""}}]
                return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": None}]

            cap.frame_handler = _handler
            mgr = KuroCloudManager(
                capture_getter=lambda: cap,
                settings_getter=lambda: {"maintenance": {"enabled": False}, "cloud": {"queue_timeout": 10}},
                logs_dir=Path(td),
                sessions_dir=Path(td) / "sessions",
            )
            res = mgr.enter_game(timeout=5.0, poll_interval=0.05, account_tag="pref_user")
            self.assertTrue(res["ok"])
            self.assertEqual(res["state"], "in_game")
            self.assertTrue(sim["speed_selected"])
            self.assertTrue(sim["pref_confirmed"])
            self.assertFalse(sim["pref_open"])

    def test_cloud_connection_failure_modal_clicks_exit_and_reenters(self):
        from plugins.headless_cloud import kuro_cloud as kc

        err_text = "提示\n云服务连接失败，请稍后重试\n退出游戏"
        self.assertEqual(detect_cloud_disconnect_modal(err_text), "云服务连接失败")
        self.assertEqual(extract_strict_queue_info(err_text), "")

        with tempfile.TemporaryDirectory() as td:
            sim = {
                "start_clicks": 0,
                "error_open": False,
                "exit_clicks": 0,
                "video_live": False,
            }
            cap = _FakeCapture(visible_text="云·鸣潮 开始游戏")
            cap.auth_signals = {
                "has_token": True,
                "has_sdk_token": True,
                "cuid": "10086777",
                "cookie_keys": [],
                "storage_keys": [],
            }
            cap.has_live_webrtc_video = lambda: bool(sim["video_live"])  # type: ignore[method-assign]

            def _handler(script: str, arg: Any = None):
                if script is kc._INSPECT_LOGIN_JS:
                    txt = err_text if sim["error_open"] else "云·鸣潮 开始游戏"
                    return [
                        {
                            "url": DEFAULT_CLOUD_URL,
                            "is_main": True,
                            "offset": [0.0, 0.0],
                            "result": {
                                "text": txt,
                                "login_dialog_visible": False,
                                "login_trigger_visible": False,
                                "user_profile_visible": True,
                                "h5_sdk_phone_visible": False,
                                "h5_sdk_code_visible": False,
                                "popup_blocking": False,
                                "popup_hint": "",
                                "captcha_active": False,
                                "captcha_box": None,
                                "captcha_hint": "",
                                "sms_countdown": 0,
                                "sms_sent_toast": False,
                                "error_message": "",
                            },
                        }
                    ]
                if script is kc._DISMISS_POPUP_JS:
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"dismissed": False, "method": "", "hint": ""}}]
                if script is kc._CLICK_TEXT_JS:
                    candidates = arg or []
                    if "开始游戏" in candidates and not sim["error_open"]:
                        sim["start_clicks"] += 1
                        if sim["start_clicks"] == 1:
                            # 1st attempt fails with 云服务连接失败 modal (even with stale video element!)
                            sim["error_open"] = True
                            sim["video_live"] = True
                        else:
                            # 2nd attempt after clicking 退出游戏 succeeds!
                            sim["video_live"] = True
                        return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "开始游戏"}}]
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": False, "text": ""}}]
                if script is kc._CLICK_CLOUD_EXIT_JS:
                    if sim["error_open"]:
                        sim["exit_clicks"] += 1
                        sim["error_open"] = False
                        sim["video_live"] = False
                        return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "text": "退出游戏"}}]
                    return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": False, "text": ""}}]
                return [{"url": DEFAULT_CLOUD_URL, "is_main": True, "offset": [0.0, 0.0], "result": None}]

            cap.frame_handler = _handler
            mgr = KuroCloudManager(
                capture_getter=lambda: cap,
                settings_getter=lambda: {"maintenance": {"enabled": False}, "cloud": {"queue_timeout": 10}},
                logs_dir=Path(td),
                sessions_dir=Path(td) / "sessions",
            )
            res = mgr.enter_game(timeout=5.0, poll_interval=0.05, account_tag="retry_user")
            self.assertTrue(res["ok"])
            self.assertEqual(res["state"], "in_game")
            self.assertEqual(sim["exit_clicks"], 1)
            self.assertEqual(sim["start_clicks"], 2)
            self.assertFalse(sim["error_open"])

    def test_enter_game_raises_on_login_required(self):
        with tempfile.TemporaryDirectory() as td:
            cap = _FakeCapture(visible_text="请输入手机号 获取验证码")
            mgr = KuroCloudManager(
                capture_getter=lambda: cap,
                settings_getter=lambda: {"maintenance": {"enabled": True}, "cloud": {"queue_timeout": 5}},
                logs_dir=Path(td),
                sessions_dir=Path(td) / "sessions",
            )
            with self.assertRaises(CloudLoginRequiredError):
                mgr.enter_game(timeout=2)


class TestNotifierAndRuntimeMaintenance(unittest.TestCase):
    def test_notifier_channels_and_cooldown(self):
        with _LocalMockHttpServer(lambda p, b, h: (200, {"code": 0})) as srv:
            notifier = CloudNotifier({
                "enabled": True,
                "type": "feishu",
                "webhook_url": srv.base_url + "/hook",
                "cooldown_seconds": 60,
                "on_maintenance": True,
            })
            r1 = notifier.notify("server_maintenance", "维护通知", "停服更新中", detail="预计11点开服")
            self.assertTrue(r1["external"]["ok"])
            self.assertEqual(srv.received[0]["body"]["msg_type"], "text")

            # Second identical event suppressed by cooldown
            r2 = notifier.notify("server_maintenance", "维护通知", "停服更新中")
            self.assertFalse(r2["sent"])
            self.assertEqual(len(srv.received), 1)

    def test_runtime_handle_maintenance_auto_exits_and_notifies(self):
        with _LocalMockHttpServer(lambda p, b, h: (200, {"ok": True})) as srv:
            with tempfile.TemporaryDirectory() as td:
                rt = HeadlessRuntime(
                    settings_path=Path(td) / "headless_cloud.json",
                    configs_dir=Path(td),
                    logs_dir=Path(td) / "logs",
                )
                rt.update_settings({
                    "notify": {"enabled": True, "type": "webhook", "webhook_url": srv.base_url + "/alert"},
                    "maintenance": {"enabled": True, "auto_exit": True},
                })
                cap = _FakeCapture(visible_text="服务器维护中")
                rt._browser_capture = cap

                out = rt.handle_maintenance(ServerMaintenanceError("云游戏维护中", detail="维护至10:00"))
                self.assertTrue(cap.closed)
                self.assertIsNone(rt._browser_capture)
                self.assertEqual(rt.task_status["last_exit_code"], EXIT_MAINTENANCE)
                self.assertTrue(out["notification"]["external"]["ok"])
                self.assertEqual(srv.received[0]["body"]["event"], "server_maintenance")

    def test_multi_task_execution_preserves_ok_exit_event(self):
        class _FakeTask:
            def __init__(self, name):
                self.name = name
                self.enabled = False

        class _FakeStartController:
            def __init__(self):
                self.started = []

            def do_start(self, task_obj, exit_after=False):
                self.started.append(task_obj.name)
                task_obj.enabled = False
                return True

        class _FakeOk:
            def __init__(self):
                self.exit_event = threading.Event()
                self.headless_app = type("App", (), {"start_controller": _FakeStartController()})()
                self.task_executor = type("Exec", (), {"current_task": None})()

            def get_task(self, sel):
                return _FakeTask(str(sel)), False

        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(
                settings_path=Path(td) / "headless_cloud.json",
                configs_dir=Path(td),
                logs_dir=Path(td) / "logs",
            )
            fake_ok = _FakeOk()
            rt._execute_single_ok_task(fake_ok, "DailyTask")
            rt._execute_single_ok_task(fake_ok, "FarmEchoTask")
            self.assertEqual(fake_ok.headless_app.start_controller.started, ["DailyTask", "FarmEchoTask"])
            self.assertFalse(fake_ok.exit_event.is_set())

    def test_isolated_worker_subprocess_reclaims_memory_and_supports_consecutive_runs(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(
                settings_path=Path(td) / "headless_cloud.json",
                configs_dir=Path(td),
                logs_dir=Path(td) / "logs",
            )
            api = HeadlessApiService(rt, access_token="")
            # Parent has an open browser (e.g. after login); worker handoff must close it first
            cap = _FakeCapture(visible_text="开始游戏")
            rt._browser_capture = cap

            spawned_cmds: list[list[str]] = []

            class _FakeProc:
                def __init__(self, cmd: list[str]):
                    self.pid = 42424 + len(spawned_cmds)
                    self._rc: int | None = None
                    self._status_path = Path(cmd[cmd.index("--status-file") + 1])
                    self._preview_path = Path(cmd[cmd.index("--preview-file") + 1])
                    # Simulate worker writing live preview JPEG and status JSON before exiting
                    self._preview_path.write_bytes(b"\xff\xd8\xff\xe0live-worker-jpeg")
                    self._status_path.write_text(
                        json.dumps({
                            "task_status": {
                                "running": True,
                                "current_task": "DailyTask",
                                "current_task_name": "📅 每日任务",
                                "last_result": None,
                                "last_exit_code": 0,
                                "last_error": "",
                                "finished_at": None,
                            },
                            "cloud_status": {"state": "in_game", "connected": True, "logged_in": True},
                            "exit_code": None,
                        }),
                        encoding="utf-8",
                    )
                    self.stdout = iter([
                        "2026-12-01 13:30:00 [INFO] worker: Starting OK-WW task: DailyTask\n",
                        "2026-12-01 13:30:05 [INFO] worker: Finished OK-WW task: DailyTask\n",
                    ])

                def poll(self):
                    return self._rc

                def wait(self, timeout=None):
                    # Verify parent can read live preview & cloud status right before exit
                    self.live_preview_seen = rt.get_worker_preview_bytes()
                    self.live_cloud_seen = rt.get_cloud_status()
                    self._status_path.write_text(
                        json.dumps({
                            "task_status": {
                                "running": False,
                                "current_task": None,
                                "current_task_name": None,
                                "last_result": "success",
                                "last_exit_code": 0,
                                "last_error": "",
                                "finished_at": "2026-12-01T13:30:06",
                            },
                            "cloud_status": {"state": "stopped", "connected": False, "logged_in": False},
                            "exit_code": 0,
                        }),
                        encoding="utf-8",
                    )
                    self._rc = 0
                    return 0

                def terminate(self):
                    self._rc = 0

                def kill(self):
                    self._rc = -9

            procs: list[_FakeProc] = []

            def _fake_popen(cmd, **kw):
                spawned_cmds.append(list(cmd))
                p = _FakeProc(cmd)
                procs.append(p)
                return p

            with patch("plugins.headless_cloud.runtime.subprocess.Popen", side_effect=_fake_popen):
                # Run #1
                st, res1 = api.handle_json(
                    "POST",
                    "/api/task/single",
                    body={"task": "每日任务", "account_tag": "acct_mem", "notify": False},
                )
                self.assertEqual(st, 200)
                self.assertTrue(res1["data"]["isolated_worker"])
                assert rt._task_thread is not None
                rt._task_thread.join(timeout=5.0)

                # Parent browser was closed before worker launch; OK-WW was NEVER loaded into server process
                self.assertTrue(cap.closed)
                self.assertIsNone(rt._browser_capture)
                self.assertIsNone(rt._ok_instance)
                self.assertFalse(rt.task_status["running"])
                self.assertEqual(rt.task_status["last_result"], "success")
                self.assertEqual(rt.task_status["last_exit_code"], 0)
                self.assertIn("--worker", spawned_cmds[0])
                self.assertIn("--exit", spawned_cmds[0])
                self.assertIn("DailyTask", spawned_cmds[0])
                self.assertIn("acct_mem", spawned_cmds[0])
                self.assertTrue(procs[0].live_preview_seen and procs[0].live_preview_seen.startswith(b"\xff\xd8"))
                self.assertEqual(procs[0].live_cloud_seen["state"], "in_game")
                # Worker stdout lines streamed into log_buffer
                recent_msgs = "\n".join(e["message"] for e in rt.log_buffer.recent(50))
                self.assertIn("Finished OK-WW task: DailyTask", recent_msgs)
                # Temp status & preview files cleaned up after worker exit
                self.assertEqual(list((Path(td) / "logs").glob(".worker_*")), [])

                # Run #2 immediately after: clean re-launch without stale state
                st2, res2 = api.handle_json(
                    "POST",
                    "/api/task/run",
                    body={"tasks": ["DailyTask", "NightmareNestTask"], "account_tag": "acct_mem", "notify": False},
                )
                self.assertEqual(st2, 200)
                assert rt._task_thread is not None
                rt._task_thread.join(timeout=5.0)
                self.assertEqual(len(spawned_cmds), 2)
                self.assertIn("NightmareNestTask", spawned_cmds[1])
                self.assertFalse(rt.task_status["running"])
                self.assertEqual(rt.task_status["last_result"], "success")

    def test_shutdown_ok_releases_in_process_instance(self):
        class _QuitTracker:
            def __init__(self):
                self.quit_called = False

            def quit(self):
                self.quit_called = True

        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(
                settings_path=Path(td) / "headless_cloud.json",
                configs_dir=Path(td),
                logs_dir=Path(td) / "logs",
            )
            api = HeadlessApiService(rt, access_token="")
            tracker = _QuitTracker()
            rt._ok_instance = tracker

            st, res = api.handle_json("POST", "/api/backend/stop")
            self.assertEqual(st, 200)
            self.assertTrue(res["success"])
            self.assertTrue(tracker.quit_called)
            self.assertIsNone(rt._ok_instance)


class TestSchedulerAndHttpApi(unittest.TestCase):
    def test_daily_scheduler_fires_once_per_day(self):
        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(
                settings_path=Path(td) / "headless_cloud.json",
                configs_dir=Path(td),
                logs_dir=Path(td) / "logs",
            )
            rt.update_settings({"scheduler": {"enabled": True, "daily_time": "04:30", "tasks": ["DailyTask"]}})
            triggered: list[Any] = []
            rt.run_tasks_async = lambda tasks, **kw: (triggered.append(tasks) or {"started": True})  # type: ignore[assignment]

            sched = DailyScheduler(rt)
            self.assertFalse(sched.tick(datetime(2026, 11, 30, 4, 29)))
            self.assertTrue(sched.tick(datetime(2026, 11, 30, 4, 30)))
            self.assertFalse(sched.tick(datetime(2026, 11, 30, 4, 30)))  # idempotent same day
            self.assertEqual(triggered, [["DailyTask"]])

    def test_http_api_auth_routes_and_operator(self):
        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(
                settings_path=Path(td) / "headless_cloud.json",
                configs_dir=Path(td),
                logs_dir=Path(td) / "logs",
            )
            cap = _FakeCapture(visible_text="开始游戏")
            rt._browser_capture = cap
            api = HeadlessApiService(rt, access_token="secret-xyz")

            # Unauthenticated health & openapi work
            st, body = api.handle_json("GET", "/api/health")
            self.assertEqual(st, 200)
            self.assertTrue(body["success"])

            st, spec = api.handle_json("GET", "/openapi.json")
            self.assertEqual(st, 200)
            self.assertIn("/api/vision/locate", spec["paths"])

            # Protected endpoints reject missing token
            st, _ = api.handle_json("GET", "/api/app/system-info")
            self.assertEqual(st, 401)

            hdr = "Bearer secret-xyz"
            st, auth_res = api.handle_json("POST", "/api/auth", auth_header=hdr)
            self.assertEqual(st, 200)
            self.assertTrue(auth_res["success"])

            # Configs CRUD + path traversal block
            st, _ = api.handle_json("PUT", "/api/configs/DailyTask", body={"Enable": True}, auth_header=hdr)
            self.assertEqual(st, 200)
            st, cfg_res = api.handle_json("GET", "/api/configs/DailyTask", auth_header=hdr)
            self.assertEqual(st, 200)
            self.assertEqual(cfg_res["data"]["Enable"], True)
            st, _ = api.handle_json("GET", "/api/configs/..%2Fsecret", auth_header=hdr)
            self.assertEqual(st, 400)

            # Operator list / help / call
            st, ops = api.handle_json("GET", "/api/operator/list", auth_header=hdr)
            self.assertEqual(st, 200)
            self.assertIn("drag", ops["data"])

            st, call_res = api.handle_json(
                "POST",
                "/api/operator/call",
                body={"method": "click", "params": {"x": 500, "y": 300}},
                auth_header=hdr,
            )
            self.assertEqual(st, 200)
            self.assertTrue(call_res["success"])
            self.assertEqual(cap.actions[-1], ("click", (500, 300, "left")))

            # Screenshot bytes
            st, jpeg, media = api.get_screenshot_bytes(fmt="jpeg", quality=70)
            self.assertEqual(st, 200)
            self.assertEqual(media, "image/jpeg")
            self.assertTrue(jpeg.startswith(b"\xff\xd8"))

    def test_chinese_task_names_and_full_daily_task_config_api(self):
        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(
                settings_path=Path(td) / "headless_cloud.json",
                configs_dir=Path(td),
                logs_dir=Path(td) / "logs",
            )
            api = HeadlessApiService(rt, access_token="")

            # 1. /api/tasks returns official Chinese names & config counts
            st, tasks_res = api.handle_json("GET", "/api/tasks")
            self.assertEqual(st, 200)
            by_cls = {t["class_name"]: t for t in tasks_res["data"]}
            self.assertEqual(by_cls["DailyTask"]["name"], "📅 每日任务")
            self.assertEqual(by_cls["FarmEchoTask"]["name"], "🌀 副本/大世界刷4C声骸")
            self.assertGreaterEqual(by_cls["DailyTask"]["config_count"], 8)

            # 2. /api/tasks/<DailyTask or 每日任务>/config returns full Chinese schema
            st, cfg_res = api.handle_json("GET", "/api/tasks/每日任务/config")
            self.assertEqual(st, 200)
            d = cfg_res["data"]
            self.assertEqual(d["class_name"], "DailyTask")
            self.assertEqual(d["name"], "📅 每日任务")
            self.assertEqual(d["config_zh"]["刷什么"], "无音区")
            fields_by_key = {f["key"]: f for f in d["fields"]}
            self.assertTrue(fields_by_key["Which Tacet Suppression to Farm"]["visible"])
            self.assertFalse(fields_by_key["Which Forgery Challenge to Farm"]["visible"])

            # 3. PUT accepts Chinese keys/values and persists canonical ok-script JSON
            st, put_res = api.handle_json(
                "PUT",
                "/api/tasks/DailyTask/config",
                body={
                    "刷什么": "凝素领域",
                    "刷第几个凝素领域(F2列表)": 3,
                    "每日任务后运行的附加任务": ["检查每周乐园", "自动刷所有梦魇巢穴"],
                },
            )
            self.assertEqual(st, 200)
            updated = put_res["data"]
            self.assertEqual(updated["config"]["Which to Farm"], "Forgery Challenge")
            self.assertEqual(updated["config"]["Which Forgery Challenge to Farm"], 3)
            self.assertIn("Auto Farm all Nightmare Nest", updated["config"]["Additional Tasks to Run After Daily Task"])
            updated_fields = {f["key"]: f for f in updated["fields"]}
            self.assertFalse(updated_fields["Which Tacet Suppression to Farm"]["visible"])
            self.assertTrue(updated_fields["Which Forgery Challenge to Farm"]["visible"])

            # Verify persisted file matches ok-script's configs/DailyTask.json
            disk = json.loads((Path(td) / "DailyTask.json").read_text(encoding="utf-8"))
            self.assertEqual(disk["Which to Farm"], "Forgery Challenge")
            self.assertEqual(disk["Which Forgery Challenge to Farm"], 3)

            # 4. Reset restores defaults
            st, rst_res = api.handle_json("POST", "/api/tasks/DailyTask/config/reset")
            self.assertEqual(st, 200)
            self.assertEqual(rst_res["data"]["config"]["Which to Farm"], "Tacet Suppression")

            # 5. Global configs (Chinese labels from official ok.mo + update)
            st, g_res = api.handle_json("GET", "/api/global-configs")
            self.assertEqual(st, 200)
            g_keys = {g["key"]: g["name"] for g in g_res["data"]}
            self.assertEqual(g_keys["Monthly Card Config"], "小月卡设置")
            self.assertEqual(g_keys["Game Hotkey"], "游戏快捷键")
            self.assertEqual(g_keys["Character Config"], "角色设置")

            st, g_put = api.handle_json(
                "PUT",
                "/api/global-configs/小月卡设置",
                body={"是否检查月卡": False, "月卡时间": 5},
            )
            self.assertEqual(st, 200)
            self.assertEqual(g_put["data"]["config"]["Check Monthly Card"], False)
            self.assertEqual(g_put["data"]["config"]["Monthly Card Time"], 5)


class TestTaskReliabilityHooks(unittest.TestCase):
    def _install_with_fake_base_task(self, fake_base_cls):
        import sys
        import types
        from unittest.mock import patch
        from plugins.headless_cloud import hooks

        fake_src = types.ModuleType("src")
        fake_src_task = types.ModuleType("src.task")
        fake_mod = types.ModuleType("src.task.BaseWWTask")
        fake_mod.BaseWWTask = fake_base_cls
        fake_src.task = fake_src_task
        fake_src_task.BaseWWTask = fake_mod

        cm = patch.dict(
            sys.modules,
            {
                "src": fake_src,
                "src.task": fake_src_task,
                "src.task.BaseWWTask": fake_mod,
            },
        )
        return cm, hooks

    def test_walk_to_treasure_hook_skips_and_recovers_when_claim_dialog_open(self):
        class WaitFailedException(Exception):
            pass

        class TaskDisabledException(Exception):
            pass

        class _FakeBaseWWTask:
            def __init__(self, *, claim_states, walk_exc=None):
                self._claim_states = list(claim_states)
                self._walk_exc = walk_exc
                self.walk_calls = 0
                self.next_frame_calls = 0
                self.logs = []

            def next_frame(self):
                self.next_frame_calls += 1

            def log_info(self, msg):
                self.logs.append(msg)

            def has_claim_stamina(self):
                if len(self._claim_states) > 1:
                    return self._claim_states.pop(0)
                return self._claim_states[0]

            def walk_to_treasure(self, send_f=True, raise_if_not_found=True):
                self.walk_calls += 1
                if self._walk_exc is not None:
                    raise self._walk_exc
                return "walked"

            def openF2Book(self, feature="gray_book_all_monsters"):
                return "orig_book"

        orig_walk = _FakeBaseWWTask.walk_to_treasure
        cm, hooks = self._install_with_fake_base_task(_FakeBaseWWTask)
        with cm:
            try:
                installed = hooks.install_hooks()
                self.assertTrue(installed.get("claim_aware_walk_to_treasure"))

                # Case 1: claim dialog already open before walk -> skip walk completely
                t1 = _FakeBaseWWTask(claim_states=[True], walk_exc=WaitFailedException("boom"))
                self.assertIsNone(t1.walk_to_treasure())
                self.assertEqual(t1.walk_calls, 0)
                self.assertGreaterEqual(t1.next_frame_calls, 1)

                # Case 2: dialog pops during walk and orig raises WaitFailedException -> recover
                t2 = _FakeBaseWWTask(claim_states=[False, True], walk_exc=WaitFailedException("timeout"))
                self.assertIsNone(t2.walk_to_treasure())
                self.assertEqual(t2.walk_calls, 1)

                # Case 3: genuine WaitFailedException with no claim dialog -> re-raise untouched
                t3 = _FakeBaseWWTask(claim_states=[False, False], walk_exc=WaitFailedException("still in combat"))
                with self.assertRaises(WaitFailedException):
                    t3.walk_to_treasure()
                self.assertEqual(t3.walk_calls, 1)

                # Case 4: unrecoverable TaskDisabledException must NEVER be swallowed
                t4 = _FakeBaseWWTask(claim_states=[False, True], walk_exc=TaskDisabledException("stopped"))
                with self.assertRaises(TaskDisabledException):
                    t4.walk_to_treasure()
            finally:
                hooks.uninstall_hooks()

        self.assertIs(_FakeBaseWWTask.walk_to_treasure, orig_walk)

    def test_open_f2_book_hook_focuses_and_retries_in_browser_mode(self):
        class _FakeFocusCapture:
            def __init__(self):
                self.focus_calls = 0

            def focus_game_surface(self):
                self.focus_calls += 1
                return True

        class _FakeBaseWWTask:
            def __init__(self, *, browser=True, open_on_attempt=3, capture=None):
                self._browser = browser
                self._open_on_attempt = open_on_attempt
                self._attempts = 0
                self._book_open = False
                self.key_config = {"Guidebook Key": "f2"}
                self.events = []
                self.errors = []
                self.orig_called = False
                self.executor = type(
                    "Exec",
                    (),
                    {"device_manager": type("DM", (), {"capture_method": capture})()},
                )()

            def is_browser(self):
                return self._browser

            def tr(self, text):
                return text

            def reset_to_false(self, key):
                self.events.append(("reset", key))

            def ensure_main(self):
                self.events.append(("ensure_main",))

            def log_info(self, msg):
                self.events.append(("log_info", msg))

            def log_error(self, msg, notify=False):
                self.errors.append((msg, notify))

            def in_team_and_world(self):
                return not self._book_open

            def sleep(self, sec):
                self.events.append(("sleep", sec))

            def send_key(self, key, after_sleep=0):
                self.events.append(("send_key", key, after_sleep))
                self._attempts += 1
                if self._attempts >= self._open_on_attempt:
                    self._book_open = True

            def send_key_down(self, key):
                self.events.append(("key_down", key))

            def send_key_up(self, key):
                self.events.append(("key_up", key))

            def click_relative(self, x, y):
                self.events.append(("click_rel", x, y))
                self._attempts += 1
                if self._attempts >= self._open_on_attempt:
                    self._book_open = True

            def wait_book(self, feature="gray_book_all_monsters"):
                return f"BOX:{feature}" if self._book_open else None

            def click_box(self, box, after_sleep=0):
                self.events.append(("click_box", box, after_sleep))

            def walk_to_treasure(self, send_f=True, raise_if_not_found=True):
                return None

            def openF2Book(self, feature="gray_book_all_monsters"):
                self.orig_called = True
                return f"ORIG:{feature}"

        orig_open = _FakeBaseWWTask.openF2Book
        cm, hooks = self._install_with_fake_base_task(_FakeBaseWWTask)
        with cm:
            try:
                installed = hooks.install_hooks()
                self.assertTrue(installed.get("cloud_open_f2_book"))

                # 1. Non-browser mode delegates straight to original openF2Book
                t_desk = _FakeBaseWWTask(browser=False)
                self.assertEqual(t_desk.openF2Book("gray_book_boss"), "ORIG:gray_book_boss")
                self.assertTrue(t_desk.orig_called)

                # 2. Browser mode: first F2 and first Alt+click fail; retry F2 (attempt #3) succeeds!
                cap = _FakeFocusCapture()
                t_cloud = _FakeBaseWWTask(browser=True, open_on_attempt=3, capture=cap)
                box = t_cloud.openF2Book("gray_book_boss")
                self.assertEqual(box, "BOX:gray_book_boss")
                self.assertEqual(t_cloud.errors, [])  # no spurious notify=True error
                self.assertGreaterEqual(cap.focus_calls, 2)
                # Verify cloud-friendly Alt pre-click hold (>= 0.3s) and balanced key_down/key_up
                key_downs = [e for e in t_cloud.events if e == ("key_down", "alt")]
                key_ups = [e for e in t_cloud.events if e == ("key_up", "alt")]
                self.assertEqual(len(key_downs), len(key_ups))
                self.assertIn(("sleep", 0.35), t_cloud.events)
                self.assertIn(("click_box", "BOX:gray_book_boss", 1.5), t_cloud.events)

                # 3. Browser mode: if first 3 attempts fail, 4th attempt Alt+click(0.775, 0.05) succeeds
                t_fourth = _FakeBaseWWTask(browser=True, open_on_attempt=4, capture=cap)
                self.assertEqual(t_fourth.openF2Book("gray_book_boss"), "BOX:gray_book_boss")
                self.assertEqual(t_fourth.errors, [])
                self.assertIn(("click_rel", 0.775, 0.05), t_fourth.events)
                self.assertIn(("sleep", 0.5), t_fourth.events)

                # 4. Browser mode: if all 4 attempts fail, log_error(notify=True) and raise
                t_fail = _FakeBaseWWTask(browser=True, open_on_attempt=99, capture=cap)
                with self.assertRaises(Exception):
                    t_fail.openF2Book("gray_book_boss")
                self.assertEqual(len(t_fail.errors), 1)
                self.assertTrue(t_fail.errors[0][1])

                # 5. Browser mode: Alt key is always released in finally even if click_relative fails
                t_boom = _FakeBaseWWTask(browser=True, open_on_attempt=99, capture=cap)
                t_boom.click_relative = lambda x, y: (_ for _ in ()).throw(RuntimeError("click failed"))
                with self.assertRaises(RuntimeError):
                    t_boom.openF2Book("gray_book_boss")
                self.assertIn(("key_down", "alt"), t_boom.events)
                self.assertIn(("key_up", "alt"), t_boom.events)
            finally:
                hooks.uninstall_hooks()

        self.assertIs(_FakeBaseWWTask.openF2Book, orig_open)

    def test_echo_pickup_hook_prevents_stale_in_combat_not_in_combat_crash(self):
        class NotInCombatException(Exception):
            pass

        class TaskDisabledException(Exception):
            pass

        class _FakeBaseWWTask:
            def __init__(self, *, yolo_exc=None):
                self._in_combat = False
                self.skip_combat_check = False
                self.reset_reasons = []
                self.picked = 0
                self._yolo_exc = yolo_exc

            def reset_to_false(self, reason=""):
                self.reset_reasons.append(reason)
                self._in_combat = False
                self.skip_combat_check = False
                return False

            def sleep_check(self):
                if self.skip_combat_check:
                    return
                if self._in_combat:
                    raise NotInCombatException("sleep check not in combat")

            def walk_to_treasure(self, send_f=True, raise_if_not_found=True):
                return None

            def openF2Book(self, feature="gray_book_all_monsters"):
                return None

            def walk_find_echo(self, backward_time=1, time_out=3):
                # Reproduce NightmareNestTask 21:01:26 bug: false-positive in_combat sets _in_combat=True
                self._in_combat = True
                # pick_f() triggers sleep_check()
                self.sleep_check()
                return None

            def yolo_find_echo(self, use_color=False, turn=True, update_function=None, time_out=8, threshold=0.5):
                if self._yolo_exc is not None:
                    self._in_combat = True
                    raise self._yolo_exc
                # Simulate pick_f -> sleep -> sleep_check after walking to echo
                self.sleep_check()
                self.picked += 1
                return True, False

        orig_walk_echo = _FakeBaseWWTask.walk_find_echo
        orig_yolo_echo = _FakeBaseWWTask.yolo_find_echo
        cm, hooks = self._install_with_fake_base_task(_FakeBaseWWTask)
        with cm:
            try:
                installed = hooks.install_hooks()
                self.assertTrue(installed.get("echo_pickup_combat_guard"))

                # 1. Exact NightmareNestTask post-combat sequence: walk_find_echo pollutes _in_combat,
                #    then yolo_find_echo picks the echo without crashing in sleep_check()
                t = _FakeBaseWWTask()
                self.assertIsNone(t.walk_find_echo(time_out=5, backward_time=2.5))
                self.assertFalse(t._in_combat)
                self.assertFalse(t.skip_combat_check)

                dropped, has_more = t.yolo_find_echo(turn=True, use_color=False, time_out=30)
                self.assertTrue(dropped)
                self.assertFalse(has_more)
                self.assertEqual(t.picked, 1)
                self.assertFalse(t._in_combat)
                self.assertFalse(t.skip_combat_check)
                # Subsequent sleep_check outside pickup works cleanly without raising
                t.sleep_check()

                # 2. Nested skip_combat_check=True is preserved on exit
                t_nested = _FakeBaseWWTask()
                t_nested.skip_combat_check = True
                t_nested.yolo_find_echo()
                self.assertTrue(t_nested.skip_combat_check)
                self.assertFalse(t_nested._in_combat)

                # 3. Exception inside yolo_find_echo propagates and still cleans _in_combat & skip_combat_check
                t_stop = _FakeBaseWWTask(yolo_exc=TaskDisabledException("user stop"))
                with self.assertRaises(TaskDisabledException):
                    t_stop.yolo_find_echo()
                self.assertFalse(t_stop._in_combat)
                self.assertFalse(t_stop.skip_combat_check)
            finally:
                hooks.uninstall_hooks()

        self.assertIs(_FakeBaseWWTask.walk_find_echo, orig_walk_echo)
        self.assertIs(_FakeBaseWWTask.yolo_find_echo, orig_yolo_echo)

    def test_llm_wait_feature_hook_skips_optional_probes_and_validates_bounds(self):
        import sys
        import types
        from unittest.mock import patch
        from plugins.headless_cloud import hooks
        from plugins.headless_cloud.llm_vision import LlmVisionResult

        class CannotFindException(Exception):
            pass

        class _FakeBox:
            def __init__(self, x, y, width, height, confidence=1.0, name=""):
                self.x = x
                self.y = y
                self.width = width
                self.height = height
                self.confidence = confidence
                self.name = name

        class _FakeArray:
            def __init__(self, h, w):
                self.shape = (h, w, 3)

        class _FakeFeature:
            def __init__(self, x, y, w, h):
                self.x = x
                self.y = y
                self.width = w
                self.height = h
                self.mat = _FakeArray(h, w)

        class _FakeFindFeature:
            def __init__(self, features, named_boxes=None):
                self._features = features
                self._named_boxes = named_boxes or {}
                self.executor = type("Exec", (), {"frame": _FakeArray(1080, 1920)})()
                self.logs = []

            def log_info(self, msg):
                self.logs.append(msg)

            def get_feature_by_name(self, name):
                return self._features.get(name)

            def get_box_by_name(self, name):
                return self._named_boxes.get(name)

            def wait_feature(
                self,
                feature,
                horizontal_variance=0,
                vertical_variance=0,
                threshold=0,
                time_out=0,
                pre_action=None,
                post_action=None,
                use_gray_scale=False,
                box=None,
                raise_if_not_found=False,
                canny_lower=0,
                canny_higher=0,
                settle_time=-1,
                frame_processor=None,
                target_height=0,
            ):
                return None

        class _FakeVision:
            def __init__(self, next_result):
                self.min_confidence = 0.7
                self.next_result = next_result
                self.budget_calls = 0
                self.locate_calls = 0

            def try_consume_fallback_budget(self):
                self.budget_calls += 1
                return True

            def locate(self, template_mat, frame, description="", label=""):
                self.locate_calls += 1
                return self.next_result

        fake_ok = types.ModuleType("ok")
        fake_ok_feature = types.ModuleType("ok.feature")
        fake_ok_feature_box = types.ModuleType("ok.feature.Box")
        fake_ok_feature_box.Box = _FakeBox
        fake_ok_task = types.ModuleType("ok.task")
        fake_ok_task_task = types.ModuleType("ok.task.task")
        fake_ok_task_task.FindFeature = _FakeFindFeature
        fake_ok_task_exc = types.ModuleType("ok.task.exceptions")
        fake_ok_task_exc.CannotFindException = CannotFindException

        orig_wait = _FakeFindFeature.wait_feature
        vision = _FakeVision(
            LlmVisionResult(found=True, box=(0.55, 0.38, 0.62, 0.48), confidence=0.92, reason="hallucinated")
        )

        with patch.dict(
            sys.modules,
            {
                "ok": fake_ok,
                "ok.feature": fake_ok_feature,
                "ok.feature.Box": fake_ok_feature_box,
                "ok.task": fake_ok_task,
                "ok.task.task": fake_ok_task_task,
                "ok.task.exceptions": fake_ok_task_exc,
            },
        ):
            try:
                installed = hooks.install_hooks(llm_vision_getter=lambda: vision)
                self.assertTrue(installed.get("llm_wait_feature"))

                ff = _FakeFindFeature(
                    features={
                        "gem_add_stamina": _FakeFeature(1087, 412, 90, 102),
                        "revive_confirm_hcenter_vcenter": _FakeFeature(1200, 640, 120, 60),
                        "team_start_challenge": _FakeFeature(1700, 960, 180, 60),
                    },
                    named_boxes={"right_bottom_roi": _FakeBox(1600, 900, 320, 180)},
                )

                # 1. Optional probes (raise_if_not_found=False, default) must NEVER trigger LLM fallback
                self.assertIsNone(
                    ff.wait_feature("gem_add_stamina", horizontal_variance=0.4, vertical_variance=0.05, time_out=2)
                )
                self.assertIsNone(ff.wait_feature("revive_confirm_hcenter_vcenter", threshold=0.8, time_out=2))
                self.assertEqual(vision.budget_calls, 0)
                self.assertEqual(vision.locate_calls, 0)

                # 2. Required wait with in-bounds LLM match succeeds and logs to task
                vision.next_result = LlmVisionResult(
                    found=True, box=(1710 / 1920, 965 / 1080, 1870 / 1920, 1020 / 1080), confidence=0.88, reason="ok"
                )
                matched = ff.wait_feature("team_start_challenge", time_out=5, raise_if_not_found=True)
                self.assertIsInstance(matched, _FakeBox)
                self.assertEqual(matched.name, "team_start_challenge")
                self.assertEqual(vision.locate_calls, 1)
                self.assertTrue(any("llm_vision fallback matched team_start_challenge" in m for m in ff.logs))

                # 3. Required wait with out-of-bounds hallucination (feature region) is rejected
                vision.next_result = LlmVisionResult(
                    found=True, box=(0.10, 0.10, 0.20, 0.20), confidence=0.95, reason="wrong corner"
                )
                with self.assertRaises(CannotFindException):
                    ff.wait_feature("team_start_challenge", time_out=5, raise_if_not_found=True)
                self.assertTrue(any("out of bounds" in m for m in ff.logs))

                # 4. Required wait with named search box rejects match outside the ROI
                vision.next_result = LlmVisionResult(
                    found=True, box=(0.50, 0.50, 0.58, 0.56), confidence=0.95, reason="center hallucination"
                )
                with self.assertRaises(CannotFindException):
                    ff.wait_feature(
                        "team_start_challenge",
                        box="right_bottom_roi",
                        time_out=5,
                        raise_if_not_found=True,
                    )

                # 5. Required wait rejects degenerate full-screen box
                vision.next_result = LlmVisionResult(
                    found=True, box=(0.01, 0.01, 0.99, 0.99), confidence=0.99, reason="entire screen"
                )
                with self.assertRaises(CannotFindException):
                    ff.wait_feature(
                        "team_start_challenge",
                        horizontal_variance=1.0,
                        vertical_variance=1.0,
                        time_out=5,
                        raise_if_not_found=True,
                    )
                self.assertTrue(any("full-screen box" in m for m in ff.logs))

                # 6. Missing template does NOT consume fallback budget or call LLM
                budget_before = vision.budget_calls
                locate_before = vision.locate_calls
                with self.assertRaises(CannotFindException):
                    ff.wait_feature("missing_template_feature", time_out=5, raise_if_not_found=True)
                self.assertEqual(vision.budget_calls, budget_before)
                self.assertEqual(vision.locate_calls, locate_before)
            finally:
                hooks.uninstall_hooks()

        self.assertIs(_FakeFindFeature.wait_feature, orig_wait)

    def test_wait_login_maintenance_skips_ocr_when_logged_in_and_ensure_main_timeout_floor(self):
        class _FakeBaseWWTask:
            def __init__(self, *, logged_in=False, browser=True, ocr_texts=None):
                self.logged_in = logged_in
                self._browser = browser
                self._ocr_texts = ocr_texts or []
                self.ocr_calls = 0
                self.ensure_main_calls = []

            def is_browser(self):
                return self._browser

            def ocr(self, log=False):
                self.ocr_calls += 1
                return list(self._ocr_texts)

            def wait_login(self):
                if not self.logged_in:
                    return False
                return None

            def ensure_main(self, esc=True, time_out=30):
                self.ensure_main_calls.append((esc, time_out))
                return time_out

            def walk_to_treasure(self, send_f=True, raise_if_not_found=True):
                return None

            def openF2Book(self, feature="gray_book_all_monsters"):
                return None

            def walk_find_echo(self, backward_time=1, time_out=3):
                return None

            def yolo_find_echo(self, use_color=False, turn=True, update_function=None, time_out=8, threshold=0.5):
                return False, False

        orig_wait_login = _FakeBaseWWTask.wait_login
        orig_ensure_main = _FakeBaseWWTask.ensure_main
        maint_events = []
        cm, hooks = self._install_with_fake_base_task(_FakeBaseWWTask)
        with cm:
            try:
                installed = hooks.install_hooks(
                    maintenance_checker=lambda texts, _t: "服务器维护" if "服务器维护" in texts else None,
                    on_maintenance=lambda err: maint_events.append(err.detail),
                )
                self.assertTrue(installed.get("maintenance_wait_login"))
                self.assertTrue(installed.get("cloud_ensure_main_timeout"))

                # 1. Already logged in -> wait_login hook MUST NOT run full-screen OCR
                t_in = _FakeBaseWWTask(logged_in=True, browser=True, ocr_texts=["服务器维护"])
                self.assertIsNone(t_in.wait_login())
                self.assertEqual(t_in.ocr_calls, 0)
                self.assertEqual(maint_events, [])

                # 2. Not yet logged in -> wait_login hook runs maintenance OCR and raises
                t_out = _FakeBaseWWTask(logged_in=False, browser=True, ocr_texts=["服务器维护"])
                with self.assertRaises(ServerMaintenanceError):
                    t_out.wait_login()
                self.assertEqual(t_out.ocr_calls, 1)
                self.assertEqual(maint_events, ["服务器维护"])

                # 3. ensure_main raises short timeout (<20s) to 20s in browser mode, preserves >=20s and desktop mode
                self.assertEqual(t_in.ensure_main(time_out=10), 20)
                self.assertEqual(t_in.ensure_main(esc=False, time_out=180), 180)
                t_desk = _FakeBaseWWTask(logged_in=True, browser=False)
                self.assertEqual(t_desk.ensure_main(time_out=10), 10)
            finally:
                hooks.uninstall_hooks()

        self.assertIs(_FakeBaseWWTask.wait_login, orig_wait_login)
        self.assertIs(_FakeBaseWWTask.ensure_main, orig_ensure_main)

    def test_dec_log_reliability_hooks_skip_dialog_overshoot_esc_monthly_card_and_beacon(self):
        class CannotFindException(Exception):
            pass

        class WaitFailedException(Exception):
            pass

        class _FakeFocusCap:
            def __init__(self):
                self.focus_calls = 0

            def focus_game_surface(self):
                self.focus_calls += 1
                return True

        class _FakeBaseWWTask:
            def __init__(self, *, browser=True, capture=None):
                self._browser = browser
                self.f_search_box = "f_box"
                self.executor = type(
                    "Exec",
                    (),
                    {"device_manager": type("DM", (), {"capture_method": capture})()},
                )()
                self.in_world = False
                self.claim_open = False
                self.skip_dialog_present = False
                self.f_prompt_present = False
                self.monthly_card_visible = False
                self.monthly_card_dismiss_on_center = False
                self.ocr_items = []
                self.events = []
                self.errors = []
                self.walk_fail_count = 0
                self.walk_calls = 0
                self.walk_until_f_result = False
                self.esc_cancel_exc = None
                self.esc_closes_pause_menu = False
                self.team_challenge_exc = None

            def is_browser(self):
                return self._browser

            def next_frame(self):
                pass

            def sleep(self, sec):
                self.events.append(("sleep", sec))

            def log_info(self, msg):
                self.events.append(("log_info", msg))

            def log_error(self, msg, notify=False):
                self.errors.append((msg, notify))

            def in_team_and_world(self):
                return self.in_world

            def has_claim_stamina(self):
                return self.claim_open

            def click_skip_dialog_confirm(self):
                self.events.append(("click_skip_dialog_confirm",))
                if self.skip_dialog_present:
                    self.skip_dialog_present = False
                    return True
                return False

            def is_main(self, esc=True):
                self.events.append(("orig_is_main", esc))
                return self.in_world

            def find_f_with_claim_text(self):
                return self.f_prompt_present

            def find_one(self, name, **kw):
                if name == "pick_up_f_hcenter_vcenter":
                    return self.f_prompt_present
                return None

            def send_key(self, key, after_sleep=0):
                self.events.append(("send_key", key, after_sleep))
                if key == "f" and self.f_prompt_present:
                    self.claim_open = True
                    self.f_prompt_present = False
                elif key == "esc" and self.esc_closes_pause_menu:
                    self.in_world = True

            def click_relative(self, x, y, after_sleep=0):
                self.events.append(("click_rel", x, y, after_sleep))
                if self.monthly_card_dismiss_on_center and (x, y) == (0.50, 0.50):
                    self.monthly_card_visible = False
                    self.in_world = True

            def walk_until_f(self, direction="w", time_out=1, raise_if_not_found=True, backward_time=0, **kw):
                self.events.append(("walk_until_f", direction, time_out, backward_time, raise_if_not_found))
                return self.walk_until_f_result

            def walk_to_treasure(self, send_f=True, raise_if_not_found=True):
                self.walk_calls += 1
                if self.walk_calls <= self.walk_fail_count:
                    raise CannotFindException("cant find the f to enter")
                return "walked"

            def pick_f(self, handle_claim=True):
                self.events.append(("orig_pick_f", handle_claim))
                return None

            def esc_cancel(self, send_esc=True):
                self.events.append(("orig_esc_cancel", send_esc))
                if self.esc_cancel_exc is not None:
                    raise self.esc_cancel_exc
                return None

            def find_monthly_card(self):
                return "MC" if self.monthly_card_visible else None

            def handle_monthly_card(self):
                self.events.append(("orig_handle_monthly_card",))
                return self.monthly_card_visible

            def box_of_screen(self, x1, y1, x2, y2):
                return (x1, y1, x2, y2)

            def ocr(self, box=None, log=False):
                return list(self.ocr_items)

            def click_team_challenge(self):
                if self.team_challenge_exc is not None:
                    raise self.team_challenge_exc
                return "started"

            def openF2Book(self, feature="gray_book_all_monsters"):
                return None

            def walk_find_echo(self, backward_time=1, time_out=3):
                return None

            def yolo_find_echo(self, use_color=False, turn=True, update_function=None, time_out=8, threshold=0.5):
                return False, False

            def ensure_main(self, esc=True, time_out=30):
                return None

        originals = {
            name: getattr(_FakeBaseWWTask, name)
            for name in ("is_main", "walk_to_treasure", "pick_f", "esc_cancel", "handle_monthly_card", "click_team_challenge")
        }
        cm, hooks = self._install_with_fake_base_task(_FakeBaseWWTask)
        with cm:
            try:
                installed = hooks.install_hooks()
                self.assertTrue(installed.get("is_main_skip_dialog_confirm"))
                self.assertTrue(installed.get("tacet_f_and_esc_cancel_guard"))
                self.assertTrue(installed.get("cloud_monthly_card_guard"))
                self.assertTrue(installed.get("team_challenge_beacon_hint"))

                # 1. Story-skip confirmation dialog inside is_main(esc=True)
                t1 = _FakeBaseWWTask()
                t1.skip_dialog_present = True
                self.assertFalse(t1.is_main(esc=True))
                self.assertFalse(t1.skip_dialog_present)
                self.assertIn(("click_skip_dialog_confirm",), t1.events)
                self.assertNotIn(("orig_is_main", True), t1.events)
                # When already in world, skip_dialog_confirm is NOT called
                t1.events.clear()
                t1.in_world = True
                self.assertTrue(t1.is_main(esc=True))
                self.assertNotIn(("click_skip_dialog_confirm",), t1.events)

                # 2. walk_to_treasure overshoot recovery via backward walk_until_f, and retry fallback
                t2 = _FakeBaseWWTask()
                t2.walk_fail_count = 1
                t2.walk_until_f_result = True
                self.assertIsNone(t2.walk_to_treasure())
                self.assertIn(("walk_until_f", "w", 2, 1.8, False), t2.events)
                self.assertEqual(t2.walk_calls, 1)

                t2b = _FakeBaseWWTask()
                t2b.walk_fail_count = 1
                t2b.walk_until_f_result = False
                self.assertEqual(t2b.walk_to_treasure(), "walked")
                self.assertEqual(t2b.walk_calls, 2)

                # 3. pick_f(handle_claim=False) retries dropped F, and esc_cancel never crashes in world
                t3 = _FakeBaseWWTask(browser=True)
                t3.f_prompt_present = True
                self.assertTrue(t3.pick_f(handle_claim=False))
                self.assertTrue(t3.claim_open)
                self.assertIn(("send_key", "f", 1.2), t3.events)

                t3b = _FakeBaseWWTask()
                t3b.in_world = True
                t3b.esc_cancel_exc = CannotFindException("can't find dialog left button")
                self.assertIsNone(t3b.esc_cancel())
                self.assertNotIn(("orig_esc_cancel", True), t3b.events)

                t3c = _FakeBaseWWTask()
                t3c.in_world = False
                t3c.esc_cancel_exc = CannotFindException("can't find dialog left button")
                t3c.esc_closes_pause_menu = True
                self.assertIsNone(t3c.esc_cancel())
                self.assertTrue(t3c.in_world)

                # 4. handle_monthly_card cloud focus + center click recovery
                cap = _FakeFocusCap()
                t4 = _FakeBaseWWTask(browser=True, capture=cap)
                t4.monthly_card_visible = True
                t4.monthly_card_dismiss_on_center = True
                self.assertTrue(t4.handle_monthly_card())
                self.assertGreaterEqual(cap.focus_calls, 2)
                self.assertFalse(t4.monthly_card_visible)
                self.assertTrue(t4.in_world)
                self.assertIn(("click_rel", 0.50, 0.50, 1.5), t4.events)

                # 5. click_team_challenge locked beacon friendly error vs normal WaitFailedException
                t5 = _FakeBaseWWTask()
                t5.team_challenge_exc = WaitFailedException()
                t5.ocr_items = [type("Box", (), {"name": "附近信标无法快速到达"})()]
                with self.assertRaises(RuntimeError) as ctx:
                    t5.click_team_challenge()
                self.assertIn("附近信标无法快速到达", str(ctx.exception))
                self.assertEqual(len(t5.errors), 1)
                self.assertTrue(t5.errors[0][1])

                t5b = _FakeBaseWWTask()
                t5b.team_challenge_exc = WaitFailedException()
                t5b.ocr_items = [type("Box", (), {"name": "其他文本"})()]
                with self.assertRaises(WaitFailedException):
                    t5b.click_team_challenge()
            finally:
                hooks.uninstall_hooks()

        for name, orig_fn in originals.items():
            self.assertIs(getattr(_FakeBaseWWTask, name), orig_fn)


class TestCloudGameManagerIntegrationFixes(unittest.TestCase):
    def test_sanitize_account_tag_ascii_contract(self):
        self.assertEqual(sanitize_account_tag("my / acc:1"), "my_acc_1")
        self.assertEqual(sanitize_account_tag("user.1+test"), "user_1_test")
        self.assertEqual(sanitize_account_tag("__acc-01__"), "acc-01")
        self.assertEqual(sanitize_account_tag("测试账号"), "default")
        self.assertEqual(sanitize_account_tag("   "), "default")

    def test_env_overrides_are_memory_only_and_empty_cdp_disables_cdp(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "headless_cloud.json"
            # Pre-seed a stale cdp_url on disk
            cfg_path.write_text(
                json.dumps({"cloud": {"cdp_url": "http://127.0.0.1:9222", "isolate_task_worker": True}}),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "OKWW_CDP_URL": "http://127.0.0.1:9333",
                    "OKWW_ISOLATE_TASK_WORKER": "false",
                    "OKWW_HOST": "127.0.0.1",
                    "OKWW_PORT": "15074",
                    "OKWW_PROFILE_ROOT": "/tmp/cgm_profiles/okww",
                    "OKWW_BROWSER_PATH": "/usr/local/bin/chromium-container",
                },
                clear=False,
            ):
                store = PluginSettingsStore(path=cfg_path)
                eff = store.get()
                self.assertEqual(eff["cloud"]["cdp_url"], "http://127.0.0.1:9333")
                self.assertFalse(eff["cloud"]["isolate_task_worker"])
                self.assertEqual(eff["server"]["host"], "127.0.0.1")
                self.assertEqual(eff["server"]["port"], 15074)
                self.assertEqual(eff["cloud"]["profile_root"], "/tmp/cgm_profiles/okww")
                self.assertEqual(eff["cloud"]["executable_path"], "/usr/local/bin/chromium-container")

                # Saving an unrelated setting must NOT persist env overrides to disk
                store.update(
                    {
                        "notify": {"cooldown_seconds": 120},
                        "cloud": {"cdp_url": "http://127.0.0.1:9333", "account_tag": "acc1"},
                    }
                )
                on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(on_disk["notify"]["cooldown_seconds"], 120)
                self.assertEqual(on_disk["cloud"]["account_tag"], "acc1")
                self.assertEqual(on_disk["cloud"]["cdp_url"], "http://127.0.0.1:9222")
                self.assertTrue(on_disk["cloud"]["isolate_task_worker"])
                self.assertEqual(on_disk["server"]["host"], "0.0.0.0")
                self.assertEqual(on_disk["server"]["port"], 5074)

            # Explicit empty OKWW_CDP_URL="" disables CDP even when disk had a stale cdp_url
            with mock.patch.dict(os.environ, {"OKWW_CDP_URL": ""}, clear=False):
                store2 = PluginSettingsStore(path=cfg_path)
                self.assertEqual(store2.get()["cloud"]["cdp_url"], "")
                ok_cfg = build_headless_ok_config({"browser": {}}, store2.get())
                self.assertEqual(ok_cfg["browser"]["cdp_url"], "")

                cap = HeadlessBrowserCaptureMethod(ok_cfg["browser"], threading.Event())
                try:
                    self.assertEqual(cap.cdp_url, "")
                finally:
                    cap.close()

    def test_zero_repo_dir_writes_configs_and_logs_redirection(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "game_configs"
            log_dir = Path(td) / "game_logs"
            rt = HeadlessRuntime(configs_dir=cfg_dir, logs_dir=log_dir)
            self.assertEqual(rt.settings_store.path, cfg_dir / "headless_cloud.json")
            self.assertEqual(rt.settings_store.key_path, cfg_dir / ".headless_cloud.key")
            self.assertEqual(rt.cloud.key_path, cfg_dir / ".headless_cloud.key")
            self.assertEqual(rt.llm_vision.debug_dir, log_dir / "llm_vision")

            ok_cfg = build_headless_ok_config(
                {
                    "config_folder": "configs",
                    "log_file": "logs/ok-ww.log",
                    "error_log_file": "logs/ok-ww_error.log",
                    "screenshots_folder": "screenshots",
                    "browser": {},
                },
                rt.settings_store.get(),
                configs_dir=cfg_dir,
                logs_dir=log_dir,
            )
            self.assertEqual(ok_cfg["config_folder"], str(cfg_dir.resolve()))
            self.assertEqual(ok_cfg["log_file"], str((log_dir / "ok-ww.log").resolve()))
            self.assertEqual(ok_cfg["error_log_file"], str((log_dir / "ok-ww_error.log").resolve()))
            self.assertEqual(ok_cfg["screenshots_folder"], str((log_dir / "screenshots").resolve()))

    def test_focus_game_surface_uses_self_page_and_cdp_close_clears_emulation(self):
        import asyncio

        cap = HeadlessBrowserCaptureMethod({"cdp_url": "http://127.0.0.1:9222"}, threading.Event())
        try:
            events: list[tuple[str, Any]] = []

            class _FakeFrame:
                async def evaluate(self, script: str):
                    events.append(("focus_eval", "querySelectorAll" in script))
                    return True

            class _FakePage:
                def __init__(self):
                    self.main_frame = _FakeFrame()
                    self.frames = [self.main_frame]

                def is_closed(self) -> bool:
                    return False

                async def goto(self, url: str, timeout: int = 5000):
                    events.append(("goto", url))

                async def close(self):
                    events.append(("page_close", None))

            class _FakeCdp:
                async def send(self, method: str, params=None):
                    events.append(("cdp_send", method))

                async def detach(self):
                    events.append(("cdp_detach", None))

            class _FakeBrowser:
                def __init__(self, page):
                    self.pages = [page]

                async def close(self):
                    events.append(("browser_close", None))

            class _FakePlaywright:
                async def stop(self):
                    events.append(("pw_stop", None))

            page = _FakePage()
            cap.page = page
            cap._cdp = _FakeCdp()
            cap.browser = _FakeBrowser(page)
            cap.playwright = _FakePlaywright()
            cap._owns_browser = False
            cap._init_script_keys.add("fake_pointer_lock")

            self.assertTrue(cap.focus_game_surface())
            self.assertIn(("focus_eval", True), events)

            cap.run_in_loop(cap._close_async(), timeout=5.0)
            self.assertIn(("cdp_send", "Emulation.clearDeviceMetricsOverride"), events)
            self.assertIn(("cdp_detach", None), events)
            self.assertIn(("goto", "about:blank"), events)
            self.assertNotIn(("browser_close", None), events)
            self.assertIn(("pw_stop", None), events)
            self.assertEqual(len(cap._init_script_keys), 0)
        finally:
            cap.close()
        self.assertTrue(cap.loop.is_closed())

    def test_account_switch_closes_old_capture_and_login_required_cleans_up(self):
        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(configs_dir=Path(td) / "cfg", logs_dir=Path(td) / "logs")
            created: list[Any] = []

            class _DummyCap:
                def __init__(self, cfg, exit_event):
                    self.account_tag = sanitize_account_tag(cfg.get("account_tag", "default"))
                    self.cdp_url = str(cfg.get("cdp_url") or "")
                    self.is_conn = False
                    self.closed = False
                    self.frame_source = "none"
                    self.last_http_error = None
                    created.append(self)

                def start_browser(self):
                    self.is_conn = True

                def connected(self):
                    return self.is_conn and not self.closed

                def close(self):
                    self.closed = True
                    self.is_conn = False

                def get_current_url(self):
                    return "https://mc.kurogames.com/cloud/#/"

                def get_visible_text(self):
                    return ""

                def evaluate_all_frames(self, *a, **kw):
                    return []

                def get_auth_signals(self):
                    return {"has_token": False, "has_sdk_token": False}

                def has_live_webrtc_video(self):
                    return False

            with mock.patch("plugins.headless_cloud.runtime.HeadlessBrowserCaptureMethod", _DummyCap):
                rt.ensure_browser_started(account_tag="acc1", persist_tag=False)
                self.assertEqual(len(created), 1)
                self.assertEqual(created[0].account_tag, "acc1")
                # Same account reuses existing capture
                rt.ensure_browser_started(account_tag="acc1", persist_tag=False)
                self.assertEqual(len(created), 1)
                # Switching account closes old capture and opens a new one
                rt.ensure_browser_started(account_tag="acc2", persist_tag=False)
                self.assertEqual(len(created), 2)
                self.assertTrue(created[0].closed)
                self.assertEqual(created[1].account_tag, "acc2")

                # EXIT_LOGIN_REQUIRED with exit_browser_after=True MUST still clean up browser & OK
                shutdown_ok_called = []
                rt.shutdown_ok = lambda: shutdown_ok_called.append(True)  # type: ignore[method-assign]
                rt.cloud.enter_game = mock.MagicMock(side_effect=CloudLoginRequiredError("need login"))
                code = rt.run_tasks_blocking(["DailyTask"], account_tag="acc2", exit_browser_after=True, notify=False)
                self.assertEqual(code, EXIT_LOGIN_REQUIRED)
                self.assertTrue(created[1].closed)
                self.assertIsNone(rt._browser_capture)
                self.assertTrue(shutdown_ok_called)
                self.assertFalse(rt.task_status["running"])
                self.assertEqual(rt.task_status["last_exit_code"], EXIT_LOGIN_REQUIRED)

    def test_stop_tasks_waits_for_teardown_and_resets_status_on_start(self):
        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(configs_dir=Path(td) / "cfg", logs_dir=Path(td) / "logs")
            rt.task_status["last_exit_code"] = 1
            rt.task_status["last_error"] = "stale error"
            teardown_done = threading.Event()
            entered = threading.Event()

            rt.ensure_browser_started = mock.MagicMock(return_value={"state": "logged_in_lobby"})

            def _blocking_enter(**kwargs):
                entered.set()
                stop_ev = kwargs.get("stop_event")
                while stop_ev is not None and not stop_ev.is_set():
                    time.sleep(0.02)
                return {"ok": False, "message": "已取消进入游戏"}

            orig_stop_browser = rt.stop_browser

            def _slow_stop_browser():
                time.sleep(0.15)
                orig_stop_browser()
                teardown_done.set()

            rt.cloud.enter_game = _blocking_enter  # type: ignore[method-assign]
            rt.stop_browser = _slow_stop_browser  # type: ignore[method-assign]

            res = rt.run_tasks_async(["DailyTask"], exit_browser_after=True, notify=False, isolate_worker=False)
            self.assertTrue(res["started"])
            self.assertIsNone(rt.task_status["last_exit_code"])
            self.assertEqual(rt.task_status["last_error"], "")
            self.assertTrue(entered.wait(timeout=2.0))

            st = rt.stop_tasks(join_timeout=3.0)
            self.assertTrue(teardown_done.is_set())
            self.assertFalse(st["running"])
            self.assertEqual(st["last_result"], "stopped")

    def test_server_x_access_token_query_guard_and_proxied_ui_flag(self):
        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(configs_dir=Path(td) / "cfg", logs_dir=Path(td) / "logs")
            svc = HeadlessApiService(rt, access_token="sec-tok")
            code_ok, _ = svc.handle_json("GET", "/api/backend/logs", x_access_token="sec-tok")
            self.assertEqual(code_ok, 200)
            code_bad, _ = svc.handle_json("GET", "/api/backend/logs", query={"limit": "abc"}, x_access_token="sec-tok")
            self.assertEqual(code_bad, 400)

        html = (Path(__file__).resolve().parents[1] / "plugins" / "headless_cloud" / "static" / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("__CGM_PROXIED__", html)
        self.assertIn("if (IS_CGM_PROXIED || !token) return url;", html)

    def test_sse_logs_stream_emits_keepalive_when_idle(self):
        import asyncio

        with tempfile.TemporaryDirectory() as td:
            rt = HeadlessRuntime(configs_dir=Path(td) / "cfg", logs_dir=Path(td) / "logs")
            app = create_starlette_app(rt, access_token="sse-tok")
            route = next(r for r in app.routes if getattr(r, "path", "") == "/api/backend/logs/stream")

            class _FakeRequest:
                headers = {"x-access-token": "sse-tok"}
                query_params: dict[str, str] = {}

                async def is_disconnected(self) -> bool:
                    return False

            # Advance monotonic clock by 16s on the second check so keepalive emits immediately
            clock = iter([100.0, 116.0, 116.0, 116.0])

            async def _read_first_chunk() -> str:
                with mock.patch("plugins.headless_cloud.server.time.monotonic", side_effect=lambda: next(clock, 120.0)):
                    resp = await route.endpoint(_FakeRequest())
                    agen = resp.body_iterator
                    try:
                        return await agen.__anext__()
                    finally:
                        await agen.aclose()

            chunk = asyncio.run(_read_first_chunk())
            self.assertEqual(chunk, ": keepalive\n\n")

    def test_ok_logger_path_redirect_log_buffer_reattach_and_maintenance_running_guard(self):
        import logging
        import sys
        import types
        from plugins.headless_cloud import hooks

        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "game_logs"
            cfg_dir = Path(td) / "game_cfg"
            rt = HeadlessRuntime(configs_dir=cfg_dir, logs_dir=logs_dir)

            # 1. Verify ok.util.logger.get_relative_path hook redirects logs/ -> logs_dir
            fake_ok = types.ModuleType("ok")
            fake_util = types.ModuleType("ok.util")
            fake_logger_mod = types.ModuleType("ok.util.logger")
            fake_logger_mod.get_relative_path = lambda *parts: str(Path("/repo_dir").joinpath(*parts))  # type: ignore[attr-defined]

            with mock.patch.dict(
                sys.modules,
                {"ok": fake_ok, "ok.util": fake_util, "ok.util.logger": fake_logger_mod},
            ):
                try:
                    installed = hooks.install_hooks(logs_dir=logs_dir)
                    self.assertTrue(installed.get("logger_logs_dir"))
                    self.assertEqual(
                        fake_logger_mod.get_relative_path("logs", "ok-script.log"),
                        str((logs_dir / "ok-script.log").resolve()),
                    )
                    self.assertEqual(
                        fake_logger_mod.get_relative_path("logs/ok-ww.log"),
                        str((logs_dir / "ok-ww.log").resolve()),
                    )
                    self.assertEqual(
                        fake_logger_mod.get_relative_path("assets", "foo.png"),
                        "/repo_dir/assets/foo.png",
                    )
                finally:
                    hooks.uninstall_hooks()

            # 2. Verify _attach_log_buffer re-attaches after root handler clear & non-propagating ok logger
            root_lg = logging.getLogger()
            orig_root_handlers = list(root_lg.handlers)
            ok_lg = logging.getLogger("ok")
            orig_ok_prop = ok_lg.propagate
            orig_ok_handlers = list(ok_lg.handlers)
            try:
                root_lg.handlers = []
                ok_lg.propagate = False
                ok_lg.handlers = []
                rt._attach_log_buffer()
                self.assertIn(rt.log_buffer, root_lg.handlers)
                self.assertIn(rt.log_buffer, ok_lg.handlers)
            finally:
                root_lg.handlers = orig_root_handlers
                ok_lg.propagate = orig_ok_prop
                ok_lg.handlers = orig_ok_handlers

            # 3. Verify handle_maintenance preserves running=True while _task_thread is still alive
            release_ev = threading.Event()
            worker_started = threading.Event()

            def _dummy_worker():
                worker_started.set()
                release_ev.wait(timeout=3.0)

            t = threading.Thread(target=_dummy_worker, daemon=True)
            t.start()
            self.assertTrue(worker_started.wait(timeout=2.0))
            try:
                rt._task_thread = t
                rt.task_status["running"] = True
                rt.handle_maintenance(ServerMaintenanceError("维护中", detail="test"))
                self.assertTrue(rt.task_status["running"])
                self.assertEqual(rt.task_status["last_result"], "maintenance")
                self.assertEqual(rt.task_status["last_exit_code"], EXIT_MAINTENANCE)
            finally:
                release_ev.set()
                t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()

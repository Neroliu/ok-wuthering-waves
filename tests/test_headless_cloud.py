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
import unittest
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
    PROFILE_LOCK_FILES,
    build_chromium_launch_args,
    clean_profile_locks,
    sanitize_account_tag,
)
from plugins.headless_cloud.kuro_cloud import KuroCloudManager, match_maintenance_text
from plugins.headless_cloud.llm_vision import LlmVision
from plugins.headless_cloud.notifier import CloudNotifier
from plugins.headless_cloud.runtime import HeadlessRuntime
from plugins.headless_cloud.scheduler import DailyScheduler
from plugins.headless_cloud.server import HeadlessApiService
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

    def capture_jpeg(self, quality: int = 75, width: int | None = None) -> bytes:
        return b"\xff\xd8\xff\xe0fake-jpeg-bytes"

    def export_storage_state(self) -> dict[str, Any]:
        return {"cookies": [{"name": "sid", "value": "abc"}], "origins": []}

    def evaluate_js(self, script: str, arg: Any = None) -> Any:
        self.actions.append(("eval", arg))
        if self.eval_responses:
            return self.eval_responses.pop(0)
        return None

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
        with tempfile.TemporaryDirectory() as td:
            cap = _FakeCapture(visible_text="手机号登录 获取验证码")
            # 1st eval: click login entry, 2nd: sms send ok, 3rd: captcha detected
            cap.eval_responses = [
                {"clicked": True, "text": "登录"},
                {"ok": True, "stage": "code_requested", "message": "已发送"},
                True,
            ]
            mgr = KuroCloudManager(
                capture_getter=lambda: cap,
                settings_getter=lambda: {"maintenance": {"enabled": True}},
                logs_dir=Path(td),
                sessions_dir=Path(td) / "sessions",
            )
            res = mgr.sms_send_code("13800138000")
            self.assertTrue(res["ok"])
            self.assertTrue(res.get("captcha_required"))
            self.assertEqual(res["stage"], "captcha_required")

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


if __name__ == "__main__":
    unittest.main()

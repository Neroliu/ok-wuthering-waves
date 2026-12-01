"""Unified lifecycle runtime for the OK-WW Headless Cloud Gaming plugin.

Coordinates:
- Win32 compatibility shim (Linux/Docker) + zero-invasion runtime hooks
- Plugin settings, notifier, LLM vision client, browser capture, and KuroCloudManager
- Lazy initialization of OK-WW's OK/TaskExecutor runtime
- Maintenance detection -> auto-abort -> browser shutdown -> notification
- SRA-compatible Operator methods & OK-WW task config read/write
"""

from __future__ import annotations

import collections
import json
import logging
import os
import platform
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    EXIT_ERROR,
    EXIT_LOGIN_REQUIRED,
    EXIT_MAINTENANCE,
    EXIT_OK,
    PLUGIN_VERSION,
    ServerMaintenanceError,
)
from plugins.headless_cloud.config_overlay import PluginSettingsStore, build_headless_ok_config
from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod
from plugins.headless_cloud.hooks import install_hooks, uninstall_hooks
from plugins.headless_cloud.kuro_cloud import KuroCloudManager
from plugins.headless_cloud.llm_vision import LlmVision
from plugins.headless_cloud.notifier import CloudNotifier
from plugins.headless_cloud.task_catalog import TaskCatalog
from plugins.headless_cloud.win32_compat import install_win32_compat, release_posix_mutex

logger = logging.getLogger("headless_cloud.runtime")


class LogRingBufferHandler(logging.Handler):
    """Captures recent log lines in memory for HTTP /logs and SSE /logs/stream."""

    def __init__(self, maxlen: int = 500):
        super().__init__()
        self._lock = threading.Lock()
        self._entries: collections.deque[dict[str, Any]] = collections.deque(maxlen=maxlen)
        self._seq: int = 0
        self._subscribers: list[collections.deque[dict[str, Any]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "time": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
            }
            self._entries.append(entry)
            for q in list(self._subscribers):
                q.append(entry)

    def recent(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._entries)[-max(1, int(limit)):]

    def subscribe(self) -> collections.deque[dict[str, Any]]:
        q: collections.deque[dict[str, Any]] = collections.deque(maxlen=200)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: collections.deque[dict[str, Any]]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)


class HeadlessRuntime:
    """Central runtime facade consumed by both main_headless.py (CLI) and server.py (HTTP)."""

    def __init__(
        self,
        settings_path: str | Path = "configs/headless_cloud.json",
        configs_dir: str | Path = "configs",
        logs_dir: str | Path = "logs",
    ):
        self.configs_dir = Path(configs_dir)
        self.logs_dir = Path(logs_dir)
        self.repo_root = Path(__file__).resolve().parents[2]
        self.settings_store = PluginSettingsStore(path=settings_path)
        self.notifier = CloudNotifier(self.settings_store.get().get("notify"))
        self.llm_vision = LlmVision.from_dict(self.settings_store.get().get("llm_vision") or {})
        self.catalog = TaskCatalog(repo_root=self.repo_root, configs_dir=self.configs_dir)

        self.exit_event = threading.Event()
        self._task_stop_event = threading.Event()
        self._task_lock = threading.Lock()
        self._task_thread: threading.Thread | None = None
        self._ok_instance: Any = None
        self._browser_capture: HeadlessBrowserCaptureMethod | None = None
        self._hooks_installed = False

        self.cloud = KuroCloudManager(
            capture_getter=lambda: self._browser_capture,
            settings_getter=self.settings_store.get,
            llm_vision_getter=lambda: self.llm_vision,
            logs_dir=self.logs_dir,
            sessions_dir=self.configs_dir / "cloud_sessions",
        )

        self.task_status: dict[str, Any] = {
            "running": False,
            "current_task": None,
            "current_task_name": None,
            "queue": [],
            "queue_names": [],
            "last_result": None,
            "last_exit_code": EXIT_OK,
            "last_error": "",
            "started_at": None,
            "finished_at": None,
        }

        self.log_buffer = LogRingBufferHandler(maxlen=600)
        self.log_buffer.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        root_logger = logging.getLogger()
        if self.log_buffer not in root_logger.handlers:
            root_logger.addHandler(self.log_buffer)

    # ── Bootstrap & settings ──

    def bootstrap(self) -> dict[str, bool]:
        """Install Linux Win32 shims (if needed) and zero-invasion runtime hooks."""
        install_win32_compat()
        if not self._hooks_installed:
            result = install_hooks(
                maintenance_checker=self.cloud.check_ingame_ocr_maintenance,
                on_maintenance=lambda err: self.handle_maintenance(
                    err,
                    account_tag=(self.settings_store.get().get("cloud") or {}).get("account_tag", "default"),
                ),
                llm_vision_getter=lambda: self.llm_vision,
                on_browser_created=self._bind_browser_capture,
                browser_exit_event=self.exit_event,
            )
            self._hooks_installed = True
            return result
        return {}

    def _bind_browser_capture(self, capture: HeadlessBrowserCaptureMethod) -> None:
        self._browser_capture = capture

    def get_settings_public(self) -> dict[str, Any]:
        return self.settings_store.get_public()

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        public = self.settings_store.update(patch)
        full = self.settings_store.get()
        self.notifier.update_config(full.get("notify") or {})
        self.llm_vision = LlmVision.from_dict(full.get("llm_vision") or {})
        logger.info("Updated headless cloud plugin settings.")
        return public

    # ── Browser & OK instance lifecycle ──

    def ensure_browser_started(self, account_tag: str | None = None) -> dict[str, Any]:
        self.bootstrap()
        self.cloud.reset_maintenance()
        if account_tag:
            self.update_settings({"cloud": {"account_tag": account_tag}})

        if self._browser_capture is not None and self._browser_capture.connected():
            return self.cloud.inspect_state()

        if self._ok_instance is not None:
            dm = self._ok_instance.device_manager
            dm.update_browser_device()
            dm.config["preferred"] = "browser"
            dm.do_start(notify=False)
            if isinstance(dm.capture_method, HeadlessBrowserCaptureMethod):
                self._browser_capture = dm.capture_method
        else:
            settings = self.settings_store.get()
            cloud_cfg = settings.get("cloud") or {}
            browser_cfg = {
                "url": cloud_cfg.get("url") or "https://mc.kurogames.com/cloud/#/",
                "resolution": tuple(cloud_cfg.get("resolution") or (1920, 1080)),
                "headless": bool(cloud_cfg.get("headless", True)),
                "mute_audio": bool(cloud_cfg.get("mute_audio", True)),
                "capture": cloud_cfg.get("capture") or "webrtc",
                "fake_pointer_lock": bool(cloud_cfg.get("fake_pointer_lock", True)),
                "account_tag": cloud_cfg.get("account_tag") or "default",
                "profile_root": cloud_cfg.get("profile_root") or "cache/playwright_headless",
                "executable_path": cloud_cfg.get("executable_path") or "",
                "channels": list(cloud_cfg.get("channels") or ["msedge", "chrome", "chromium"]),
                "args": list(cloud_cfg.get("extra_args") or []),
                "navigation_timeout": int(cloud_cfg.get("navigation_timeout", 60)),
            }
            self._browser_capture = HeadlessBrowserCaptureMethod(browser_cfg, self.exit_event)
            self._browser_capture.start_browser()

        return self.cloud.inspect_state()

    def stop_browser(self) -> None:
        if self._browser_capture is not None:
            try:
                self._browser_capture.close()
            except Exception as e:
                logger.debug("Error closing browser capture: %s", e)
            self._browser_capture = None
        if self._ok_instance is not None and getattr(self._ok_instance, "device_manager", None):
            dm = self._ok_instance.device_manager
            if dm.capture_method is not None:
                try:
                    dm.capture_method.close()
                except Exception:
                    pass
                dm.capture_method = None

    def restart_browser(self) -> dict[str, Any]:
        self.stop_tasks()
        self.stop_browser()
        return self.ensure_browser_started()

    def ensure_ok_initialized(self) -> Any:
        """Lazily initialize OK-WW's OK engine using a zero-invasion runtime config copy."""
        if self._ok_instance is not None:
            dm = getattr(self._ok_instance, "device_manager", None)
            if (
                dm is not None
                and self._browser_capture is not None
                and self._browser_capture.connected()
                and dm.capture_method is not self._browser_capture
            ):
                from ok.device.interaction import BrowserInteraction

                dm.capture_method = self._browser_capture
                dm.interaction = BrowserInteraction(self._browser_capture)
                if "browser" in getattr(dm, "device_dict", {}):
                    dm.device_dict["browser"]["connected"] = True
            return self._ok_instance
        self.bootstrap()
        from config import config as upstream_config
        from ok import OK

        headless_cfg = build_headless_ok_config(upstream_config, self.settings_store.get())
        ok_inst = OK(headless_cfg)
        dm = ok_inst.device_manager
        dm.update_browser_device()
        dm.config["preferred"] = "browser"
        # Reuse already-open browser capture if the user started it via Web UI for login
        if self._browser_capture is not None and self._browser_capture.connected():
            from ok.device.interaction import BrowserInteraction

            dm.capture_method = self._browser_capture
            dm.interaction = BrowserInteraction(self._browser_capture)
            if "browser" in dm.device_dict:
                dm.device_dict["browser"]["connected"] = True
        self._ok_instance = ok_inst
        return ok_inst

    # ── Maintenance handling ──

    def handle_maintenance(self, err: ServerMaintenanceError, *, account_tag: str = "default") -> dict[str, Any]:
        """Auto-stop tasks, close headless browser, update state, and push notifications."""
        logger.error("Server maintenance detected: %s | detail=%s", err, err.detail)
        self._task_stop_event.set()
        self._stop_ok_executor()
        mcfg = self.settings_store.get().get("maintenance") or {}
        if mcfg.get("auto_exit", True):
            self.stop_browser()

        screenshot_path = err.screenshot_path or (self.cloud.maintenance_info or {}).get("screenshot_path", "")
        notify_res = self.notifier.notify(
            "server_maintenance",
            "鸣潮云游戏服务器维护中，已自动退出",
            str(err),
            detail=err.detail,
            account_tag=account_tag,
            screenshot_path=screenshot_path,
        )
        self.task_status.update({
            "running": False,
            "current_task": None,
            "last_result": "maintenance",
            "last_exit_code": EXIT_MAINTENANCE,
            "last_error": err.detail or str(err),
            "finished_at": datetime.now().isoformat(timespec="seconds"),
        })
        return {"maintenance": self.cloud.maintenance_info, "notification": notify_res}

    def _stop_ok_executor(self) -> None:
        if self._ok_instance is None:
            return
        executor = getattr(self._ok_instance, "task_executor", None)
        if executor is not None:
            try:
                executor.pause()
            except Exception:
                pass
            for t in getattr(executor, "onetime_tasks", []):
                try:
                    t.disable()
                except Exception:
                    pass

    # ── Task execution & structured Chinese task/global config ──

    def list_tasks(self) -> list[dict[str, Any]]:
        """List available OK-WW tasks with official Simplified Chinese names and config metadata."""
        return self.catalog.list_tasks(ok_inst=self._ok_instance)

    def get_task_config(self, task_id: str | int) -> dict[str, Any]:
        return self.catalog.get_task_config_detail(task_id, ok_inst=self._ok_instance)

    def update_task_config(self, task_id: str | int, patch: dict[str, Any]) -> dict[str, Any]:
        return self.catalog.update_task_config(task_id, patch, ok_inst=self._ok_instance)

    def reset_task_config(self, task_id: str | int) -> dict[str, Any]:
        return self.catalog.reset_task_config(task_id, ok_inst=self._ok_instance)

    def list_global_configs(self) -> list[dict[str, Any]]:
        return self.catalog.list_global_configs(ok_inst=self._ok_instance)

    def update_global_config(self, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        return self.catalog.update_global_config(name, patch, ok_inst=self._ok_instance)

    def _resolve_task_selectors(self, tasks: list[str | int]) -> list[tuple[str, str]]:
        """Map user task selectors (Chinese name / class_name / index) to (class_name, zh_name)."""
        resolved: list[tuple[str, str]] = []
        for item in tasks:
            try:
                entry = self.catalog.resolve_task_entry(item, ok_inst=self._ok_instance)
                resolved.append((entry["class_name"], entry["name"]))
            except ValueError:
                resolved.append((str(item), str(item)))
        return resolved

    def run_tasks_async(
        self,
        tasks: list[str | int],
        *,
        account_tag: str | None = None,
        exit_browser_after: bool = False,
        notify: bool = True,
    ) -> dict[str, Any]:
        pairs = self._resolve_task_selectors(tasks)
        class_names = [p[0] for p in pairs]
        zh_names = [p[1] for p in pairs]
        with self._task_lock:
            if self.task_status["running"]:
                return {"started": False, "message": "已有任务正在运行中"}
            self._task_stop_event.clear()
            self.task_status.update({
                "running": True,
                "current_task": None,
                "current_task_name": None,
                "queue": class_names,
                "queue_names": zh_names,
                "last_result": None,
                "last_error": "",
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": None,
            })
            self._task_thread = threading.Thread(
                target=self._run_tasks_worker,
                args=(pairs, account_tag, exit_browser_after, notify),
                daemon=True,
                name="HeadlessTaskWorker",
            )
            self._task_thread.start()
            return {
                "started": True,
                "queue": class_names,
                "queue_names": zh_names,
                "message": f"已启动任务：{'、'.join(zh_names)}",
            }

    def run_tasks_blocking(
        self,
        tasks: list[str | int],
        *,
        account_tag: str | None = None,
        exit_browser_after: bool = True,
        notify: bool = True,
    ) -> int:
        """Run one or more tasks synchronously and return a standardized CLI exit code."""
        pairs = self._resolve_task_selectors(tasks)
        self._task_stop_event.clear()
        self.task_status.update({
            "running": True,
            "current_task": None,
            "current_task_name": None,
            "queue": [p[0] for p in pairs],
            "queue_names": [p[1] for p in pairs],
            "last_result": None,
            "last_error": "",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": None,
        })
        return self._run_tasks_worker(pairs, account_tag, exit_browser_after, notify)

    def _run_tasks_worker(
        self,
        task_pairs: list[tuple[str, str]],
        account_tag: str | None,
        exit_browser_after: bool,
        notify: bool,
    ) -> int:
        tag = account_tag or (self.settings_store.get().get("cloud") or {}).get("account_tag") or "default"
        exit_code = EXIT_OK
        try:
            self.ensure_browser_started(account_tag=tag)
            enter_res = self.cloud.enter_game(stop_event=self._task_stop_event, account_tag=tag)
            if not enter_res.get("ok"):
                raise RuntimeError(enter_res.get("message") or "未能进入云游戏")

            ok_inst = self.ensure_ok_initialized()
            for task_selector, zh_name in task_pairs:
                if self._task_stop_event.is_set() or self.exit_event.is_set():
                    break
                if self.cloud.state == "maintenance":
                    return EXIT_MAINTENANCE
                self.llm_vision.reset_task_budget()
                self.task_status["current_task"] = task_selector
                self.task_status["current_task_name"] = zh_name
                logger.info("Starting OK-WW task: %s (%s)", zh_name, task_selector)
                self._execute_single_ok_task(ok_inst, task_selector)
                if self.cloud.state == "maintenance":
                    return EXIT_MAINTENANCE
                logger.info("Finished OK-WW task: %s (%s)", zh_name, task_selector)

            if self.cloud.state == "maintenance":
                return EXIT_MAINTENANCE

            self.task_status.update({
                "running": False,
                "current_task": None,
                "current_task_name": None,
                "last_result": "success",
                "last_exit_code": EXIT_OK,
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            })
            if notify:
                self.notifier.notify(
                    "task_finish",
                    "OK-WW 云游戏任务已完成",
                    f"已完成任务：{'、'.join(p[1] for p in task_pairs)}",
                    account_tag=tag,
                )
        except ServerMaintenanceError as err:
            exit_code = EXIT_MAINTENANCE
            self.handle_maintenance(err, account_tag=tag)
        except CloudLoginRequiredError as err:
            exit_code = EXIT_LOGIN_REQUIRED
            logger.warning("Cloud login required: %s", err)
            self.task_status.update({
                "running": False,
                "current_task": None,
                "current_task_name": None,
                "last_result": "login_required",
                "last_exit_code": EXIT_LOGIN_REQUIRED,
                "last_error": str(err),
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            })
            if notify:
                self.notifier.notify(
                    "login_required",
                    "OK-WW 云·鸣潮登录态已过期",
                    str(err),
                    account_tag=tag,
                )
        except Exception as err:
            exit_code = EXIT_ERROR
            logger.exception("Task execution failed: %s", err)
            self.task_status.update({
                "running": False,
                "current_task": None,
                "current_task_name": None,
                "last_result": "error",
                "last_exit_code": EXIT_ERROR,
                "last_error": str(err),
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            })
            if notify:
                self.notifier.notify(
                    "task_error",
                    "OK-WW 云游戏任务执行异常",
                    str(err),
                    account_tag=tag,
                )
        finally:
            if exit_browser_after and exit_code != EXIT_LOGIN_REQUIRED:
                self.stop_browser()
        return exit_code

    def _execute_single_ok_task(self, ok_inst: Any, task_selector: str | int) -> None:
        """Run one OK-WW task without poisoning ok_inst.exit_event for subsequent runs."""
        task_obj, is_trigger = ok_inst.get_task(task_selector)
        if hasattr(ok_inst, "exit_event") and ok_inst.exit_event.is_set():
            ok_inst.exit_event.clear()

        if is_trigger:
            ok_inst.run_trigger_task(task_obj)
            return

        started = ok_inst.headless_app.start_controller.do_start(task_obj, exit_after=False)
        if not started:
            raise RuntimeError(f"Start task failed: {getattr(task_obj, 'name', task_selector)}")

        executor = ok_inst.task_executor
        while not self.exit_event.is_set() and not self._task_stop_event.is_set():
            if self.cloud.state == "maintenance":
                break
            if not getattr(task_obj, "enabled", False) and getattr(executor, "current_task", None) is not task_obj:
                break
            time.sleep(0.5)

    def stop_tasks(self) -> dict[str, Any]:
        self._task_stop_event.set()
        self._stop_ok_executor()
        self.task_status["running"] = False
        self.task_status["current_task"] = None
        return dict(self.task_status)

    # ── Native OK-WW task config files (configs/*.json) ──

    def list_ok_configs(self) -> list[str]:
        if not self.configs_dir.is_dir():
            return []
        return sorted(
            p.stem
            for p in self.configs_dir.glob("*.json")
            if p.name != self.settings_store.path.name
        )

    def _safe_config_path(self, name: str) -> Path:
        from urllib.parse import unquote

        decoded = unquote(name or "")
        if not decoded or "/" in decoded or "\\" in decoded or ".." in decoded:
            raise ValueError("Invalid config name")
        target = (self.configs_dir / f"{decoded}.json").resolve()
        if target.parent != self.configs_dir.resolve():
            raise ValueError("Invalid config name")
        return target

    def get_ok_config(self, name: str) -> dict[str, Any] | None:
        path = self._safe_config_path(name)
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def update_ok_config(self, name: str, data: dict[str, Any]) -> dict[str, Any]:
        path = self._safe_config_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return data

    # ── SRA-aligned Operator remote call interface ──

    _OPERATOR_DOCS: dict[str, str] = {
        "click": "点击坐标: {x: float, y: float, button?: 'left'|'right'|'middle', delay_ms?: int}",
        "pointer": "底层鼠标事件: {action: 'down'|'move'|'up', x: float, y: float, button?: str}",
        "drag": "平滑拖拽(适合滑块/地图): {x1: float, y1: float, x2: float, y2: float, duration_ms?: int, steps?: int}",
        "wheel": "滚轮滚动: {x: float, y: float, delta_y: float, delta_x?: float}",
        "press_key": "按键: {key: str, action?: 'press'|'down'|'up', delay_ms?: int}",
        "type_text": "输入文本: {text: str, delay_ms?: int}",
        "goto": "跳转 URL: {url: str}",
        "reload": "刷新当前页面: {}",
        "check_maintenance": "立即执行网页维护状态检查: {confirm?: bool}",
        "llm_locate_prompt": "多模态 LLM 语义定位: {prompt: str}",
        "llm_analyze": "多模态 LLM 画面分析: {question: str}",
    }

    def operator_list(self) -> list[str]:
        return sorted(self._OPERATOR_DOCS.keys())

    def operator_help(self, method: str) -> dict[str, str] | None:
        doc = self._OPERATOR_DOCS.get(method)
        if doc is None:
            return None
        return {"method": method, "description": doc}

    def operator_call(self, method: str, params: dict[str, Any] | None = None) -> tuple[bool, str, Any]:
        p = params or {}
        if method == "check_maintenance":
            excerpt = self.cloud.check_web_maintenance(confirm=bool(p.get("confirm", False)))
            return True, "ok", {"is_maintenance": bool(excerpt), "detail": excerpt or ""}

        cap = self._browser_capture
        if cap is None or not cap.connected():
            return False, "无头浏览器尚未启动", None

        try:
            if method == "click":
                ok = cap.remote_click(p["x"], p["y"], button=p.get("button", "left"), delay_ms=p.get("delay_ms", 30))
                return ok, "ok" if ok else "click failed", {"clicked": ok}
            if method == "pointer":
                ok = cap.remote_pointer(p["action"], p["x"], p["y"], button=p.get("button", "left"))
                return ok, "ok" if ok else "pointer failed", {"ok": ok}
            if method == "drag":
                ok = cap.remote_drag(
                    p["x1"],
                    p["y1"],
                    p["x2"],
                    p["y2"],
                    duration_ms=int(p.get("duration_ms", 350)),
                    steps=int(p.get("steps", 16)),
                    button=p.get("button", "left"),
                )
                return ok, "ok" if ok else "drag failed", {"ok": ok}
            if method == "wheel":
                ok = cap.remote_wheel(
                    p.get("x", -1), p.get("y", -1), delta_y=p.get("delta_y", 0), delta_x=p.get("delta_x", 0)
                )
                return ok, "ok" if ok else "wheel failed", {"ok": ok}
            if method == "press_key":
                ok = cap.remote_key(p["key"], action=p.get("action", "press"), delay_ms=int(p.get("delay_ms", 30)))
                return ok, "ok" if ok else "press_key failed", {"ok": ok}
            if method == "type_text":
                ok = cap.remote_type_text(p["text"], delay_ms=int(p.get("delay_ms", 20)))
                return ok, "ok" if ok else "type_text failed", {"ok": ok}
            if method == "goto":
                ok = cap.goto_url(p["url"])
                return ok, "ok" if ok else "goto failed", {"url": cap.get_current_url()}
            if method == "reload":
                ok = cap.reload_page()
                return ok, "ok" if ok else "reload failed", {"url": cap.get_current_url()}
            if method == "llm_locate_prompt":
                shot = cap.capture_jpeg(quality=85)
                if not shot:
                    return False, "截图失败", None
                res = self.llm_vision.locate_by_prompt(str(p.get("prompt", "")), shot)
                return True, "ok", res.to_dict(cap.width, cap.height)
            if method == "llm_analyze":
                shot = cap.capture_jpeg(quality=85)
                if not shot:
                    return False, "截图失败", None
                ans = self.llm_vision.analyze_screen(shot, str(p.get("question", "")))
                return True, "ok", ans
            return False, f"Unknown operator method: {method}", None
        except Exception as e:
            return False, str(e), None

    def vision_locate(
        self,
        *,
        prompt: str = "",
        template_name: str = "",
        template_base64: str = "",
    ) -> dict[str, Any]:
        cap = self._browser_capture
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器未启动")
        shot = cap.capture_jpeg(quality=85)
        if not shot:
            raise RuntimeError("无法获取当前浏览器截图")

        if template_base64:
            import base64

            tpl_bytes = base64.b64decode(template_base64)
            res = self.llm_vision.locate(tpl_bytes, shot, description=prompt, label=template_name or "api_template")
            return res.to_dict(cap.width, cap.height)

        if template_name:
            tpl_path = Path("assets") / "templates" / f"{template_name}.png"
            if not tpl_path.is_file():
                tpl_path = Path(template_name)
            if tpl_path.is_file():
                res = self.llm_vision.locate(
                    tpl_path.read_bytes(), shot, description=prompt or template_name, label=template_name
                )
                return res.to_dict(cap.width, cap.height)

        if not prompt:
            raise ValueError("必须提供 prompt、template_name 或 template_base64")
        res = self.llm_vision.locate_by_prompt(prompt, shot, label="api_prompt")
        return res.to_dict(cap.width, cap.height)

    def vision_analyze(self, question: str) -> dict[str, Any]:
        cap = self._browser_capture
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器未启动")
        shot = cap.capture_jpeg(quality=85)
        if not shot:
            raise RuntimeError("无法获取当前浏览器截图")
        return self.llm_vision.analyze_screen(shot, question)

    def get_system_info(self) -> dict[str, Any]:
        settings = self.settings_store.get()
        return {
            "plugin_version": PLUGIN_VERSION,
            "platform": sys.platform,
            "python": platform.python_version(),
            "pid": os.getpid(),
            "ok_initialized": self._ok_instance is not None,
            "cloud": self.cloud.get_status(),
            "task": dict(self.task_status),
            "llm_vision_enabled": self.llm_vision.enabled,
            "llm_vision_model": self.llm_vision.model,
            "scheduler": settings.get("scheduler"),
        }

    def shutdown(self) -> None:
        logger.info("Shutting down HeadlessRuntime...")
        self.exit_event.set()
        self.stop_tasks()
        self.stop_browser()
        if self._ok_instance is not None:
            try:
                self._ok_instance.quit()
            except Exception:
                pass
            self._ok_instance = None
        if self._hooks_installed:
            uninstall_hooks()
            self._hooks_installed = False
        release_posix_mutex()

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
import ctypes
import gc
import json
import logging
import os
import platform
import subprocess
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
from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod, sanitize_account_tag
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

    def append_raw(self, message: str, *, level: str = "INFO", logger_name: str = "worker") -> None:
        """Append a pre-formatted line (e.g. from an isolated task worker subprocess) to the ring buffer."""
        clean = (message or "").rstrip("\r\n")
        if not clean:
            return
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "level": level,
                "logger": logger_name,
                "message": clean,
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
        settings_path: str | Path | None = None,
        configs_dir: str | Path = "configs",
        logs_dir: str | Path = "logs",
    ):
        self.configs_dir = Path(configs_dir)
        self.logs_dir = Path(logs_dir)
        self.repo_root = Path(__file__).resolve().parents[2]
        effective_settings_path = (
            Path(settings_path) if settings_path is not None else self.configs_dir / "headless_cloud.json"
        )
        self.settings_store = PluginSettingsStore(path=effective_settings_path)
        self.notifier = CloudNotifier(self.settings_store.get().get("notify"))
        self.llm_vision = LlmVision.from_dict(
            self.settings_store.get().get("llm_vision") or {},
            debug_dir=self.logs_dir / "llm_vision",
        )
        self.catalog = TaskCatalog(repo_root=self.repo_root, configs_dir=self.configs_dir)

        self.exit_event = threading.Event()
        self._task_stop_event = threading.Event()
        self._task_lock = threading.Lock()
        self._task_thread: threading.Thread | None = None
        self._worker_proc: subprocess.Popen[str] | None = None
        self._worker_status_path: Path | None = None
        self._worker_preview_path: Path | None = None
        self._worker_cloud_status: dict[str, Any] | None = None
        self._ok_instance: Any = None
        self._browser_capture: HeadlessBrowserCaptureMethod | None = None
        self._hooks_installed = False

        self.cloud = KuroCloudManager(
            capture_getter=lambda: self._browser_capture,
            settings_getter=self.settings_store.get,
            llm_vision_getter=lambda: self.llm_vision,
            logs_dir=self.logs_dir,
            sessions_dir=self.configs_dir / "cloud_sessions",
            key_path=self.settings_store.key_path,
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
        self._attach_log_buffer()

    def _attach_log_buffer(self) -> None:
        """Ensure LogRingBufferHandler is attached to root and non-propagating ok loggers."""
        root_logger = logging.getLogger()
        if self.log_buffer not in root_logger.handlers:
            root_logger.addHandler(self.log_buffer)
        for name in ("ok", "ok-script"):
            ok_logger = logging.getLogger(name)
            if not ok_logger.propagate and self.log_buffer not in ok_logger.handlers:
                ok_logger.addHandler(self.log_buffer)

    # ── Bootstrap & settings ──

    def bootstrap(self) -> dict[str, bool]:
        """Install Linux Win32 shims (if needed) and zero-invasion runtime hooks."""
        install_win32_compat(compat_dir=self.logs_dir / ".compat")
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
                logs_dir=self.logs_dir,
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
        self.llm_vision = LlmVision.from_dict(
            full.get("llm_vision") or {},
            debug_dir=self.logs_dir / "llm_vision",
        )
        logger.info("Updated headless cloud plugin settings.")
        return public

    # ── Browser & OK instance lifecycle ──

    def _is_worker_proc_alive(self) -> bool:
        proc = self._worker_proc
        return proc is not None and proc.poll() is None

    def ensure_browser_started(
        self,
        account_tag: str | None = None,
        *,
        persist_tag: bool = True,
    ) -> dict[str, Any]:
        if self._is_worker_proc_alive():
            raise RuntimeError("任务正在隔离进程中运行，请等待任务完成或先停止任务再操作浏览器")
        self.bootstrap()
        self.cloud.reset_maintenance()
        if account_tag and persist_tag:
            self.update_settings({"cloud": {"account_tag": account_tag}})

        settings = self.settings_store.get()
        cloud_cfg = settings.get("cloud") or {}
        effective_tag = sanitize_account_tag(account_tag or cloud_cfg.get("account_tag") or "default")
        effective_cdp_url = str(cloud_cfg.get("cdp_url") or "").strip()

        if self._browser_capture is not None:
            same_tag = getattr(self._browser_capture, "account_tag", None) == effective_tag
            same_cdp = str(getattr(self._browser_capture, "cdp_url", "") or "").strip() == effective_cdp_url
            if self._browser_capture.connected() and same_tag and same_cdp:
                return self.cloud.inspect_state()
            logger.info(
                "Closing previous browser capture before reconnect (connected=%s, tag=%s->%s, cdp_changed=%s)",
                self._browser_capture.connected(),
                getattr(self._browser_capture, "account_tag", None),
                effective_tag,
                not same_cdp,
            )
            self.stop_browser()

        if self._ok_instance is not None:
            dm = self._ok_instance.device_manager
            if isinstance(getattr(dm, "browser_config", None), dict):
                dm.browser_config["account_tag"] = effective_tag
                dm.browser_config["cdp_url"] = effective_cdp_url
            dm.update_browser_device()
            dm.config["preferred"] = "browser"
            dm.do_start(notify=False)
            if isinstance(dm.capture_method, HeadlessBrowserCaptureMethod):
                self._browser_capture = dm.capture_method
        else:
            browser_cfg = {
                "url": cloud_cfg.get("url") or "https://mc.kurogames.com/cloud/#/",
                "resolution": tuple(cloud_cfg.get("resolution") or (1920, 1080)),
                "headless": bool(cloud_cfg.get("headless", True)),
                "mute_audio": bool(cloud_cfg.get("mute_audio", True)),
                "capture": cloud_cfg.get("capture") or "webrtc",
                "fake_pointer_lock": bool(cloud_cfg.get("fake_pointer_lock", True)),
                "account_tag": effective_tag,
                "profile_root": cloud_cfg.get("profile_root") or "cache/playwright_headless",
                "cdp_url": effective_cdp_url,
                "executable_path": cloud_cfg.get("executable_path") or "",
                "channels": list(cloud_cfg.get("channels") or ["msedge", "chrome", "chromium"]),
                "args": list(cloud_cfg.get("extra_args") or []),
                "navigation_timeout": int(cloud_cfg.get("navigation_timeout", 60)),
            }
            self._browser_capture = HeadlessBrowserCaptureMethod(browser_cfg, self.exit_event)
            self._browser_capture.start_browser()

        return self.cloud.inspect_state()

    @staticmethod
    def _trim_process_memory() -> None:
        """Encourage Python GC and glibc heap trim to return freed pages to the OS."""
        try:
            gc.collect()
        except Exception:
            pass
        if sys.platform.startswith("linux"):
            try:
                libc = ctypes.CDLL("libc.so.6")
                libc.malloc_trim(0)
            except Exception:
                pass

    def shutdown_ok(self) -> None:
        """Release the in-process OK-WW engine (OCR / FeatureSet / TaskExecutor) and trim heap."""
        if self._ok_instance is not None:
            ok_inst = self._ok_instance
            self._ok_instance = None
            try:
                ok_inst.quit()
            except Exception as e:
                logger.debug("Error quitting OK instance: %s", e)
            # Clear global ok-script references so heavy FeatureSet / OCR objects can be GC'd
            try:
                from ok import og

                for attr in ("ok", "executor", "task_manager", "device_manager", "app", "global_config"):
                    if hasattr(og, attr):
                        setattr(og, attr, None)
            except Exception:
                pass
            release_posix_mutex()
            self._trim_process_memory()
            logger.info("Released in-process OK-WW runtime to reclaim memory.")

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

        headless_cfg = build_headless_ok_config(
            upstream_config,
            self.settings_store.get(),
            configs_dir=self.configs_dir,
            logs_dir=self.logs_dir,
        )
        ok_inst = OK(headless_cfg)
        self._attach_log_buffer()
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
        status_update: dict[str, Any] = {
            "last_result": "maintenance",
            "last_exit_code": EXIT_MAINTENANCE,
            "last_error": err.detail or str(err),
            "finished_at": datetime.now().isoformat(timespec="seconds"),
        }
        thread = self._task_thread
        if thread is None or not thread.is_alive():
            status_update["running"] = False
            status_update["current_task"] = None
            status_update["current_task_name"] = None
        self.task_status.update(status_update)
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

    def _should_isolate_task_worker(self, override: bool | None = None) -> bool:
        if override is not None:
            return bool(override)
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        return bool(cloud_cfg.get("isolate_task_worker", True))

    def _write_worker_status(self, status_path: Path | None, exit_code: int | None = None) -> None:
        if status_path is None:
            return
        payload = {
            "task_status": dict(self.task_status),
            "cloud_status": self.cloud.get_status(),
            "exit_code": exit_code,
            "updated_at": time.time(),
        }
        try:
            status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = status_path.with_suffix(status_path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, status_path)
        except Exception as e:
            logger.debug("Failed writing worker status file %s: %s", status_path, e)

    def _sync_worker_status(self) -> dict[str, Any] | None:
        path = self._worker_status_path
        if path is None or not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        ts = data.get("task_status")
        if isinstance(ts, dict):
            for k in ("current_task", "current_task_name", "last_result", "last_exit_code", "last_error", "finished_at"):
                if k in ts and ts[k] is not None:
                    self.task_status[k] = ts[k]
        cs = data.get("cloud_status")
        if isinstance(cs, dict):
            self._worker_cloud_status = cs
            if cs.get("state") == "maintenance" and cs.get("maintenance"):
                with self.cloud._lock:
                    self.cloud.state = "maintenance"
                    self.cloud.maintenance_info = cs.get("maintenance")
        return data

    def get_task_status(self) -> dict[str, Any]:
        if self._is_worker_proc_alive():
            self._sync_worker_status()
        return dict(self.task_status)

    def get_cloud_status(self, *, live: bool = False) -> dict[str, Any]:
        if self._is_worker_proc_alive():
            self._sync_worker_status()
            if isinstance(self._worker_cloud_status, dict):
                return dict(self._worker_cloud_status)
        return self.cloud.inspect_state() if live else self.cloud.get_status()

    def get_worker_preview_bytes(self) -> bytes | None:
        """Return latest live JPEG screenshot produced by an active isolated worker subprocess."""
        path = self._worker_preview_path
        if not self._is_worker_proc_alive() or path is None or not path.is_file():
            return None
        try:
            st = path.stat()
            if time.time() - st.st_mtime > 15.0:
                return None
            data = path.read_bytes()
            return data if data else None
        except OSError:
            return None

    def run_tasks_async(
        self,
        tasks: list[str | int],
        *,
        account_tag: str | None = None,
        exit_browser_after: bool = False,
        notify: bool = True,
        isolate_worker: bool | None = None,
    ) -> dict[str, Any]:
        pairs = self._resolve_task_selectors(tasks)
        class_names = [p[0] for p in pairs]
        zh_names = [p[1] for p in pairs]
        use_subprocess = self._should_isolate_task_worker(isolate_worker)
        with self._task_lock:
            if self.task_status["running"]:
                return {"started": False, "message": "已有任务正在运行中"}
            self._task_stop_event.clear()
            self._worker_cloud_status = None
            self.task_status.update({
                "running": True,
                "current_task": None,
                "current_task_name": None,
                "queue": class_names,
                "queue_names": zh_names,
                "last_result": None,
                "last_exit_code": None,
                "last_error": "",
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": None,
            })
            target_fn = self._run_tasks_subprocess_worker if use_subprocess else self._run_tasks_worker
            self._task_thread = threading.Thread(
                target=target_fn,
                args=(pairs, account_tag, exit_browser_after, notify),
                daemon=True,
                name="HeadlessTaskWorker",
            )
            self._task_thread.start()
            return {
                "started": True,
                "isolated_worker": use_subprocess,
                "queue": class_names,
                "queue_names": zh_names,
                "message": f"已启动任务：{'、'.join(zh_names)}",
            }

    def _run_tasks_subprocess_worker(
        self,
        task_pairs: list[tuple[str, str]],
        account_tag: str | None,
        exit_browser_after: bool,
        notify: bool,
    ) -> int:
        """Run OK-WW tasks in a dedicated child process so 100% of OK-WW/OCR/Chromium RAM is freed on exit."""
        tag = account_tag or (self.settings_store.get().get("cloud") or {}).get("account_tag") or "default"
        # Close parent's browser first (persistent Playwright profile on disk retains login session)
        if self._browser_capture is not None:
            logger.info("Closing server browser before handing off profile '%s' to isolated task worker...", tag)
            self.stop_browser()
        # Release any stale in-process OK instance if one was ever initialized
        if self._ok_instance is not None:
            self.shutdown_ok()

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        run_id = f"{os.getpid()}_{int(time.time() * 1000)}"
        status_path = self.logs_dir / f".worker_status_{run_id}.json"
        preview_path = self.logs_dir / f".worker_preview_{run_id}.jpg"
        self._worker_status_path = status_path
        self._worker_preview_path = preview_path
        self._worker_cloud_status = None

        cmd = [
            sys.executable,
            str(self.repo_root / "main_headless.py"),
            "--worker",
            "--exit",
            "--settings-path",
            str(self.settings_store.path),
            "--configs-dir",
            str(self.configs_dir),
            "--logs-dir",
            str(self.logs_dir),
            "--status-file",
            str(status_path),
            "--preview-file",
            str(preview_path),
            "--account",
            str(tag),
        ]
        if not notify:
            cmd.append("--no-notify")
        for cls_name, _ in task_pairs:
            cmd.extend(["--task", str(cls_name)])

        exit_code = EXIT_ERROR
        proc: subprocess.Popen[str] | None = None
        try:
            logger.info("Spawning isolated OK-WW task worker for account='%s', tasks=%s", tag, [p[0] for p in task_pairs])
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(self.repo_root),
            )
            self._worker_proc = proc
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    if line:
                        self.log_buffer.append_raw(line, logger_name="worker")
                        try:
                            sys.stdout.write(line + "\n")
                            sys.stdout.flush()
                        except Exception:
                            pass
                    self._sync_worker_status()
            exit_code = int(proc.wait())
            final_data = self._sync_worker_status()

            if final_data is None:
                # Worker exited abruptly without writing status file (e.g. terminated or OOM)
                if self._task_stop_event.is_set():
                    self.task_status.update({
                        "last_result": "stopped",
                        "last_exit_code": EXIT_OK,
                        "last_error": "",
                    })
                    exit_code = EXIT_OK
                else:
                    err_msg = f"隔离任务进程异常退出 (exit_code={exit_code})"
                    self.task_status.update({
                        "last_result": "error",
                        "last_exit_code": exit_code if exit_code != 0 else EXIT_ERROR,
                        "last_error": err_msg,
                    })
                    if notify:
                        self.notifier.notify("task_error", "OK-WW 云游戏任务执行异常", err_msg, account_tag=tag)
            else:
                if self.task_status.get("last_result") is None:
                    self.task_status["last_result"] = "success" if exit_code == EXIT_OK else "error"
                self.task_status["last_exit_code"] = exit_code

            logger.info(
                "Isolated OK-WW task worker exited (code=%d, result=%s); Chromium & OK-WW memory fully reclaimed.",
                exit_code,
                self.task_status.get("last_result"),
            )
        except Exception as err:
            exit_code = EXIT_ERROR
            logger.exception("Failed running isolated task worker: %s", err)
            self.task_status.update({
                "last_result": "error",
                "last_exit_code": EXIT_ERROR,
                "last_error": str(err),
            })
            if notify:
                self.notifier.notify("task_error", "OK-WW 云游戏任务启动失败", str(err), account_tag=tag)
        finally:
            self._worker_proc = None
            self._worker_cloud_status = None
            self.task_status.update({
                "running": False,
                "current_task": None,
                "current_task_name": None,
                "finished_at": self.task_status.get("finished_at") or datetime.now().isoformat(timespec="seconds"),
            })
            for p in (status_path, preview_path):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
            self._worker_status_path = None
            self._worker_preview_path = None
            self._trim_process_memory()
        return exit_code

    def run_tasks_blocking(
        self,
        tasks: list[str | int],
        *,
        account_tag: str | None = None,
        exit_browser_after: bool = True,
        notify: bool = True,
        status_file: str | Path | None = None,
        preview_file: str | Path | None = None,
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
            "last_exit_code": None,
            "last_error": "",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": None,
        })
        return self._run_tasks_worker(
            pairs,
            account_tag,
            exit_browser_after,
            notify,
            status_path=Path(status_file) if status_file else None,
            preview_path=Path(preview_file) if preview_file else None,
        )

    def _run_tasks_worker(
        self,
        task_pairs: list[tuple[str, str]],
        account_tag: str | None,
        exit_browser_after: bool,
        notify: bool,
        *,
        status_path: Path | None = None,
        preview_path: Path | None = None,
    ) -> int:
        tag = account_tag or (self.settings_store.get().get("cloud") or {}).get("account_tag") or "default"
        exit_code = EXIT_OK
        preview_stop = threading.Event()
        preview_thread: threading.Thread | None = None

        if preview_path is not None:
            def _preview_loop() -> None:
                while not preview_stop.is_set() and not self.exit_event.is_set():
                    cap = self._browser_capture
                    if cap is not None and cap.connected():
                        try:
                            jpg = cap.capture_jpeg(quality=65, width=1280)
                            if jpg:
                                preview_path.parent.mkdir(parents=True, exist_ok=True)
                                tmp = preview_path.with_suffix(preview_path.suffix + ".tmp")
                                tmp.write_bytes(jpg)
                                os.replace(tmp, preview_path)
                        except Exception:
                            pass
                    self._write_worker_status(status_path)
                    preview_stop.wait(timeout=1.5)

            preview_thread = threading.Thread(target=_preview_loop, daemon=True, name="WorkerPreview")
            preview_thread.start()

        try:
            self._write_worker_status(status_path)
            self.ensure_browser_started(account_tag=tag, persist_tag=False)
            self._write_worker_status(status_path)
            enter_res = self.cloud.enter_game(stop_event=self._task_stop_event, account_tag=tag)
            self._write_worker_status(status_path)
            if not enter_res.get("ok"):
                if self._task_stop_event.is_set() or self.exit_event.is_set():
                    self.task_status.update({
                        "last_result": "stopped",
                        "last_exit_code": EXIT_OK,
                        "last_error": "",
                        "finished_at": datetime.now().isoformat(timespec="seconds"),
                    })
                    return EXIT_OK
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
                self._write_worker_status(status_path)
                logger.info("Starting OK-WW task: %s (%s)", zh_name, task_selector)
                self._execute_single_ok_task(ok_inst, task_selector)
                if self.cloud.state == "maintenance":
                    return EXIT_MAINTENANCE
                logger.info("Finished OK-WW task: %s (%s)", zh_name, task_selector)

            if self.cloud.state == "maintenance":
                return EXIT_MAINTENANCE

            if self._task_stop_event.is_set() or self.exit_event.is_set():
                self.task_status.update({
                    "last_result": "stopped",
                    "last_exit_code": EXIT_OK,
                    "last_error": "",
                    "finished_at": datetime.now().isoformat(timespec="seconds"),
                })
                return EXIT_OK

            self.task_status.update({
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
            preview_stop.set()
            if preview_thread is not None and preview_thread.is_alive():
                preview_thread.join(timeout=2.0)
            if exit_browser_after:
                self.stop_browser()
                self.shutdown_ok()
            self.task_status.update({
                "running": False,
                "current_task": None,
                "current_task_name": None,
                "finished_at": self.task_status.get("finished_at") or datetime.now().isoformat(timespec="seconds"),
            })
            self._write_worker_status(status_path, exit_code=exit_code)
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

    def stop_tasks(self, *, join_timeout: float = 8.0) -> dict[str, Any]:
        self._task_stop_event.set()
        proc = self._worker_proc
        if proc is not None and proc.poll() is None:
            logger.info("Stopping isolated OK-WW task worker (pid=%d)...", proc.pid)
            try:
                proc.terminate()
                proc.wait(timeout=6.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3.0)
                except Exception:
                    pass
        self._stop_ok_executor()
        thread = self._task_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(join_timeout)))
        if thread is None or not thread.is_alive():
            self.task_status["running"] = False
            self.task_status["current_task"] = None
            self.task_status["current_task_name"] = None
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
        worker_alive = self._is_worker_proc_alive()
        return {
            "plugin_version": PLUGIN_VERSION,
            "platform": sys.platform,
            "python": platform.python_version(),
            "pid": os.getpid(),
            "ok_initialized": self._ok_instance is not None,
            "worker_isolated": self._should_isolate_task_worker(),
            "worker_pid": self._worker_proc.pid if (worker_alive and self._worker_proc is not None) else None,
            "cloud": self.get_cloud_status(live=False),
            "task": self.get_task_status(),
            "llm_vision_enabled": self.llm_vision.enabled,
            "llm_vision_model": self.llm_vision.model,
            "scheduler": settings.get("scheduler"),
        }

    def shutdown(self) -> None:
        logger.info("Shutting down HeadlessRuntime...")
        self.exit_event.set()
        self.stop_tasks()
        self.stop_browser()
        self.shutdown_ok()
        if self._hooks_installed:
            uninstall_hooks()
            self._hooks_installed = False
        release_posix_mutex()

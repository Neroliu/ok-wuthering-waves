"""SRA-aligned external HTTP API & Web Console server for OK-WW Headless Cloud.

Separates pure-Python request dispatch (``HeadlessApiService``) from the ASGI transport
(Starlette + Uvicorn, with a stdlib ThreadingHTTPServer fallback) so every endpoint is
easy to test and invoke both internally and externally.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any

from plugins.headless_cloud import LlmVisionError, PLUGIN_VERSION, ServerMaintenanceError
from plugins.headless_cloud.runtime import HeadlessRuntime

logger = logging.getLogger("headless_cloud.server")

STATIC_INDEX_PATH = Path(__file__).resolve().parent / "static" / "index.html"


def envelope(success: bool, message: str = "ok", data: Any = None) -> dict[str, Any]:
    """Standard SRAServer-style JSON response envelope."""
    return {"success": bool(success), "message": message, "data": data}


def build_openapi_spec() -> dict[str, Any]:
    """OpenAPI 3.0 spec exposed at /openapi.json for external clients & healthchecks."""
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "OK-WW Headless Cloud API",
            "version": PLUGIN_VERSION,
            "description": "External HTTP API for OK-WW Headless Cloud Gaming (aligned with StarRailAssistant SRAServer).",
        },
        "paths": {
            "/api/health": {"get": {"summary": "Health check (unauthenticated)"}},
            "/api/auth": {"post": {"summary": "Verify access token"}},
            "/api/app/system-info": {"get": {"summary": "System, cloud, task, and LLM vision status"}},
            "/api/tasks": {"get": {"summary": "List available OK-WW tasks (Chinese names & config counts)"}},
            "/api/tasks/{task_id}/config": {
                "get": {"summary": "Get full Chinese task config schema & values (supports DailyTask or 每日任务)"},
                "put": {"summary": "Update task config (accepts English keys or Chinese labels/values)"},
            },
            "/api/tasks/{task_id}/config/reset": {"post": {"summary": "Reset a task config to defaults"}},
            "/api/global-configs": {"get": {"summary": "List OK-WW global configs (游戏快捷键 / 角色配置 / 月卡配置)"}},
            "/api/global-configs/{name}": {"put": {"summary": "Update a global config"}},
            "/api/task/run": {"post": {"summary": "Run one or more OK-WW tasks (supports Chinese or English names)"}},
            "/api/task/single": {"post": {"summary": "Run a single OK-WW task (supports Chinese or English names)"}},
            "/api/task/stop": {"post": {"summary": "Stop running tasks"}},
            "/api/task/status": {"get": {"summary": "Get task execution status"}},
            "/api/backend/restart": {"post": {"summary": "Restart headless browser"}},
            "/api/backend/stop": {"post": {"summary": "Stop tasks and close headless browser"}},
            "/api/backend/logs": {"get": {"summary": "Fetch recent logs"}},
            "/api/backend/logs/stream": {"get": {"summary": "SSE real-time log stream"}},
            "/api/backend/screenshot": {"get": {"summary": "Capture current browser screen (JPEG/PNG)"}},
            "/api/cloudgame/status": {"get": {"summary": "Cloud game state machine & maintenance status"}},
            "/api/cloudgame/start": {"post": {"summary": "Start headless browser"}},
            "/api/cloudgame/stop": {"post": {"summary": "Stop headless browser"}},
            "/api/cloudgame/enter": {"post": {"summary": "Enter game & poll queue"}},
            "/api/cloudgame/reload": {"post": {"summary": "Reload cloud page"}},
            "/api/cloudgame/sms/send": {"post": {"summary": "Phone SMS login helper: send code"}},
            "/api/cloudgame/sms/verify": {"post": {"summary": "Phone SMS login helper: submit code"}},
            "/api/cloudgame/login/status": {"get": {"summary": "Cloud game stepwise login status"}},
            "/api/cloudgame/login/open": {"post": {"summary": "Open cloud game login page and poll"}},
            "/api/cloudgame/login/phone": {"post": {"summary": "Input phone number and accept terms"}},
            "/api/cloudgame/login/code/send": {"post": {"summary": "Send SMS login code and poll"}},
            "/api/cloudgame/login/captcha": {"get": {"summary": "Fetch current captcha state"}},
            "/api/cloudgame/login/captcha/image": {"get": {"summary": "Fetch current captcha image (PNG)"}},
            "/api/cloudgame/login/captcha/interact": {"post": {"summary": "Interact with a captcha action"}},
            "/api/cloudgame/login/code/input": {"post": {"summary": "Input SMS login code"}},
            "/api/cloudgame/login/submit": {"post": {"summary": "Submit login and require logged-in state"}},
            "/api/cloudgame/session/inject": {"post": {"summary": "Inject external Kuro H5 SDK sdkLoginInfo into browser storage and verify login"}},
            "/api/vision/test": {"post": {"summary": "Test OpenAI-compatible multimodal LLM connection"}},
            "/api/vision/locate": {"post": {"summary": "Locate template or prompt target via LLM vision"}},
            "/api/vision/analyze": {"post": {"summary": "Analyze current screen via LLM vision"}},
            "/api/configs": {"get": {"summary": "List OK-WW task config names"}},
            "/api/configs/{name}": {"get": {"summary": "Read task config"}, "put": {"summary": "Update task config"}},
            "/api/settings": {"get": {"summary": "Read plugin settings"}, "put": {"summary": "Update plugin settings"}},
            "/api/notify/test": {"post": {"summary": "Send test notification"}},
            "/api/operator/list": {"get": {"summary": "List remote operator methods"}},
            "/api/operator/help/{method}": {"get": {"summary": "Describe an operator method"}},
            "/api/operator/call": {"post": {"summary": "Invoke a remote operator method"}},
        },
    }


class HeadlessApiService:
    """Framework-agnostic API controller backing Starlette and stdlib HTTP servers."""

    def __init__(self, runtime: HeadlessRuntime, access_token: str | None = None):
        self.runtime = runtime
        env_token = os.environ.get("OKWW_ACCESS_TOKEN", "")
        self.access_token = (access_token if access_token is not None else env_token).strip()

    def is_authorized(
        self, auth_header: str = "", query_token: str = "", x_access_token: str = ""
    ) -> bool:
        if not self.access_token:
            return True
        candidate = ""
        if auth_header:
            parts = auth_header.strip().split(" ", 1)
            candidate = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else auth_header.strip()
        if not candidate and x_access_token:
            candidate = x_access_token.strip()
        if not candidate and query_token:
            candidate = query_token.strip()
        return bool(candidate) and secrets.compare_digest(candidate, self.access_token)

    def handle_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
        auth_header: str = "",
        x_access_token: str = "",
    ) -> tuple[int, dict[str, Any]]:
        """Dispatch a JSON API request and return ``(http_status, response_dict)``."""
        m = method.upper()
        q = query or {}
        p = path.rstrip("/") or "/"
        payload = body if isinstance(body, dict) else {}

        # Unauthenticated endpoints
        if m == "GET" and p == "/api/health":
            return 200, envelope(True, "healthy", {"status": "ok", "version": PLUGIN_VERSION})
        if m == "GET" and p == "/openapi.json":
            return 200, build_openapi_spec()

        # Auth check endpoint (supports checking token in body or header)
        if m == "POST" and p == "/api/auth":
            tok = str(payload.get("token", ""))
            ok = self.is_authorized(
                auth_header=auth_header,
                query_token=tok or q.get("token", ""),
                x_access_token=x_access_token,
            )
            return (200, envelope(True, "authorized", {"auth_required": bool(self.access_token)})) if ok else (
                401,
                envelope(False, "Invalid access token"),
            )

        if not self.is_authorized(
            auth_header=auth_header,
            query_token=q.get("token", ""),
            x_access_token=x_access_token,
        ):
            return 401, envelope(False, "Unauthorized: invalid or missing access token")

        try:
            # App / system info
            if m == "GET" and p == "/api/app/system-info":
                return 200, envelope(True, "ok", self.runtime.get_system_info())

            # Tasks & structured Chinese task/global configs
            if m == "GET" and p == "/api/tasks":
                return 200, envelope(True, "ok", self.runtime.list_tasks())
            if p.startswith("/api/tasks/"):
                from urllib.parse import unquote

                rest = p[len("/api/tasks/"):]
                if m == "POST" and rest.endswith("/config/reset"):
                    task_id = unquote(rest[:-len("/config/reset")])
                    data = self.runtime.reset_task_config(task_id)
                    return 200, envelope(True, f"已重置任务配置：{data['name']}", data)
                if rest.endswith("/config"):
                    task_id = unquote(rest[:-len("/config")])
                    if m == "GET":
                        data = self.runtime.get_task_config(task_id)
                        return 200, envelope(True, "ok", data)
                    if m == "PUT":
                        data = self.runtime.update_task_config(task_id, payload)
                        return 200, envelope(True, f"已保存任务配置：{data['name']}", data)
            if m == "GET" and p == "/api/global-configs":
                return 200, envelope(True, "ok", self.runtime.list_global_configs())
            if m == "PUT" and p.startswith("/api/global-configs/"):
                from urllib.parse import unquote

                cfg_key = unquote(p[len("/api/global-configs/"):])
                data = self.runtime.update_global_config(cfg_key, payload)
                return 200, envelope(True, f"已保存全局配置：{data['name']}", data)
            if m == "GET" and p == "/api/task/status":
                return 200, envelope(True, "ok", self.runtime.get_task_status())
            if m == "POST" and p == "/api/task/run":
                tasks = payload.get("tasks") or ["DailyTask"]
                if not isinstance(tasks, list) or not tasks:
                    return 400, envelope(False, "tasks must be a non-empty list")
                res = self.runtime.run_tasks_async(
                    tasks,
                    account_tag=payload.get("account_tag"),
                    exit_browser_after=bool(payload.get("exit_browser_after", True)),
                    notify=bool(payload.get("notify", True)),
                    isolate_worker=payload.get("isolate_worker"),
                )
                return (200 if res.get("started") else 409), envelope(
                    bool(res.get("started")), res.get("message", "tasks started"), res
                )
            if m == "POST" and p == "/api/task/single":
                task = payload.get("task")
                if not task:
                    return 400, envelope(False, "task is required")
                res = self.runtime.run_tasks_async(
                    [task],
                    account_tag=payload.get("account_tag"),
                    exit_browser_after=bool(payload.get("exit_browser_after", True)),
                    notify=bool(payload.get("notify", True)),
                    isolate_worker=payload.get("isolate_worker"),
                )
                return (200 if res.get("started") else 409), envelope(
                    bool(res.get("started")), res.get("message", "task started"), res
                )
            if m == "POST" and p == "/api/task/stop":
                return 200, envelope(True, "task stop requested", self.runtime.stop_tasks())

            # Backend lifecycle & logs
            if m == "POST" and p == "/api/backend/restart":
                st = self.runtime.restart_browser()
                return 200, envelope(True, "browser restarted", st)
            if m == "POST" and p == "/api/backend/stop":
                self.runtime.stop_tasks()
                self.runtime.stop_browser()
                self.runtime.shutdown_ok()
                return 200, envelope(True, "backend stopped", self.runtime.get_cloud_status(live=False))
            if m == "GET" and p == "/api/backend/logs":
                try:
                    limit = max(1, min(2000, int(q.get("limit", "200"))))
                except (TypeError, ValueError):
                    return 400, envelope(False, "Invalid limit parameter")
                return 200, envelope(True, "ok", self.runtime.log_buffer.recent(limit=limit))

            # Cloud game & SMS login
            if m == "GET" and p == "/api/cloudgame/status":
                live = q.get("inspect", "true").lower() in ("1", "true", "yes")
                st = self.runtime.get_cloud_status(live=live)
                return 200, envelope(True, "ok", st)
            if m == "POST" and p == "/api/cloudgame/start":
                st = self.runtime.ensure_browser_started(account_tag=payload.get("account_tag"))
                return 200, envelope(True, "browser started", st)
            if m == "POST" and p == "/api/cloudgame/stop":
                self.runtime.stop_browser()
                return 200, envelope(True, "browser stopped", self.runtime.cloud.get_status())
            if m == "POST" and p == "/api/cloudgame/enter":
                timeout = float(payload.get("timeout", 120))
                tag = payload.get("account_tag") or (self.runtime.settings_store.get().get("cloud") or {}).get(
                    "account_tag", "default"
                )
                res = self.runtime.cloud.enter_game(timeout=timeout, account_tag=tag)
                return 200, envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/reload":
                ok, msg, data = self.runtime.operator_call("reload", {})
                return (200 if ok else 400), envelope(ok, msg, data)
            if m == "POST" and p == "/api/cloudgame/sms/send":
                phone = str(payload.get("phone", ""))
                res = self.runtime.cloud.sms_send_code(phone)
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/sms/verify":
                code = str(payload.get("code", ""))
                tag = payload.get("account_tag") or (self.runtime.settings_store.get().get("cloud") or {}).get(
                    "account_tag", "default"
                )
                timeout = float(payload.get("timeout", 15.0))
                poll_interval = float(payload.get("poll_interval", 0.5))
                res = self.runtime.cloud.sms_verify_code(
                    code, account_tag=tag, timeout=timeout, poll_interval=poll_interval
                )
                ok = bool(res.get("ok")) and bool(res.get("logged_in"))
                return (200 if ok else 400), envelope(ok, res.get("message", ""), res)

            # Cloud game stepwise login
            if m == "GET" and p == "/api/cloudgame/login/status":
                res = self.runtime.cloud.login_status()
                return 200, envelope(bool(res.get("ok", True)), res.get("message", "ok"), res)
            if m == "POST" and p == "/api/cloudgame/login/open":
                force = bool(payload.get("force", False))
                timeout = float(payload.get("timeout", 8.0))
                poll_interval = float(payload.get("poll_interval", 0.4))
                res = self.runtime.cloud.login_open(force=force, timeout=timeout, poll_interval=poll_interval)
                return (200 if res.get("ok") else 400), envelope(
                    bool(res.get("ok")), res.get("message", ""), res
                )
            if m == "POST" and p == "/api/cloudgame/login/phone":
                phone = str(payload.get("phone", ""))
                agree = bool(payload.get("agree", True))
                res = self.runtime.cloud.login_input_phone(phone, agree=agree)
                return (200 if res.get("ok") else 400), envelope(
                    bool(res.get("ok")), res.get("message", ""), res
                )
            if m == "POST" and p == "/api/cloudgame/login/code/send":
                timeout = float(payload.get("timeout", 4.0))
                poll_interval = float(payload.get("poll_interval", 0.4))
                res = self.runtime.cloud.login_send_code(timeout=timeout, poll_interval=poll_interval)
                return (200 if res.get("ok") else 400), envelope(
                    bool(res.get("ok")), res.get("message", ""), res
                )
            if m == "GET" and p == "/api/cloudgame/login/captcha":
                res = self.runtime.cloud.login_get_captcha()
                return 200, envelope(bool(res.get("ok", True)), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/captcha/interact":
                action = str(payload.get("action", ""))
                wait_after = float(payload.get("wait_after", 1.5))
                raw_params = payload.get("params")
                if isinstance(raw_params, dict):
                    params = raw_params
                else:
                    params = {k: v for k, v in payload.items() if k not in ("action", "wait_after")}
                res = self.runtime.cloud.login_interact_captcha(action, params, wait_after=wait_after)
                return (200 if res.get("ok") else 400), envelope(
                    bool(res.get("ok")), res.get("message", ""), res
                )
            if m == "POST" and p == "/api/cloudgame/login/code/input":
                code = str(payload.get("code", ""))
                res = self.runtime.cloud.login_input_code(code)
                return (200 if res.get("ok") else 400), envelope(
                    bool(res.get("ok")), res.get("message", ""), res
                )
            if m == "POST" and p == "/api/cloudgame/login/submit":
                tag = payload.get("account_tag") or (self.runtime.settings_store.get().get("cloud") or {}).get(
                    "account_tag", "default"
                )
                timeout = float(payload.get("timeout", 15.0))
                poll_interval = float(payload.get("poll_interval", 0.5))
                res = self.runtime.cloud.login_submit(account_tag=tag, timeout=timeout, poll_interval=poll_interval)
                ok = bool(res.get("ok")) and bool(res.get("logged_in"))
                if ok:
                    return 200, envelope(True, res.get("message", "ok"), res)
                return 400, envelope(False, res.get("message", "登录未成功"), res)
            if m == "POST" and p == "/api/cloudgame/session/inject":
                tag = payload.get("account_tag") or (self.runtime.settings_store.get().get("cloud") or {}).get(
                    "account_tag", "default"
                )
                if bool(payload.get("auto_start", False)):
                    self.runtime.ensure_browser_started(account_tag=tag)
                raw_info = payload.get("sdk_login_info") or payload.get("sdkLoginInfo")
                if isinstance(raw_info, dict):
                    sdk_info = dict(raw_info)
                else:
                    sdk_info = {
                        k: payload[k]
                        for k in ("token", "cuid", "phone", "sdk_openid", "userId", "uid", "username", "nickname")
                        if k in payload and payload[k] is not None
                    }
                kr_sdk = payload.get("kr_sdk_storage")
                if kr_sdk is None:
                    kr_sdk = payload.get("__KrSDK__")
                reload_page = bool(payload.get("reload", True))
                verify_timeout = float(payload.get("verify_timeout", 8.0))
                poll_interval = float(payload.get("poll_interval", 0.5))
                res = self.runtime.cloud.inject_session(
                    sdk_info,
                    kr_sdk_storage=kr_sdk,
                    account_tag=tag,
                    reload=reload_page,
                    verify_timeout=verify_timeout,
                    poll_interval=poll_interval,
                )
                ok = bool(res.get("ok")) and bool(res.get("logged_in"))
                return (200 if ok else 400), envelope(ok, res.get("message", ""), res)

            # Multimodal LLM vision
            if m == "POST" and p == "/api/vision/test":
                if payload.get("base_url") or payload.get("model"):
                    from plugins.headless_cloud.llm_vision import LlmVision

                    current = self.runtime.settings_store.get().get("llm_vision") or {}
                    merged = dict(current)
                    merged.update({k: v for k, v in payload.items() if v is not None and "****" not in str(v)})
                    merged["enabled"] = True
                    client = LlmVision.from_dict(merged, debug_dir=self.runtime.logs_dir / "llm_vision")
                else:
                    client = self.runtime.llm_vision
                res = client.test_connection()
                return 200, envelope(True, "LLM vision connection OK", res)
            if m == "POST" and p == "/api/vision/locate":
                res = self.runtime.vision_locate(
                    prompt=str(payload.get("prompt", "")),
                    template_name=str(payload.get("template_name", "")),
                    template_base64=str(payload.get("template_base64", "")),
                )
                return 200, envelope(bool(res.get("found")), res.get("reason") or "ok", res)
            if m == "POST" and p == "/api/vision/analyze":
                question = str(payload.get("question", "")).strip()
                if not question:
                    return 400, envelope(False, "question is required")
                res = self.runtime.vision_analyze(question)
                return 200, envelope(True, "ok", res)

            # Native OK-WW configs
            if m == "GET" and p == "/api/configs":
                return 200, envelope(True, "ok", self.runtime.list_ok_configs())
            if p.startswith("/api/configs/"):
                cfg_name = p[len("/api/configs/"):]
                if m == "GET":
                    data = self.runtime.get_ok_config(cfg_name)
                    if data is None:
                        return 404, envelope(False, f"Config '{cfg_name}' not found")
                    return 200, envelope(True, "ok", data)
                if m == "PUT":
                    updated = self.runtime.update_ok_config(cfg_name, payload)
                    return 200, envelope(True, "config updated", updated)

            # Plugin settings & notifications
            if m == "GET" and p == "/api/settings":
                return 200, envelope(True, "ok", self.runtime.get_settings_public())
            if m == "PUT" and p == "/api/settings":
                updated = self.runtime.update_settings(payload)
                return 200, envelope(True, "settings updated", updated)
            if m == "POST" and p == "/api/notify/test":
                res = self.runtime.notifier.send_test()
                return 200, envelope(bool(res.get("sent")), "test notification dispatched", res)

            # SRA-aligned Operator endpoints
            if m == "GET" and p == "/api/operator/list":
                return 200, envelope(True, "Operator methods", self.runtime.operator_list())
            if m == "GET" and p.startswith("/api/operator/help/"):
                op_name = p[len("/api/operator/help/"):]
                info = self.runtime.operator_help(op_name)
                if info is None:
                    return 404, envelope(False, f"Method '{op_name}' not found")
                return 200, envelope(True, op_name, info)
            if m == "POST" and p == "/api/operator/call":
                op_method = str(payload.get("method", "")).strip()
                if not op_method:
                    return 400, envelope(False, "method is required")
                ok, msg, res = self.runtime.operator_call(op_method, payload.get("params"))
                return (200 if ok else 400), envelope(ok, msg, res)

            return 404, envelope(False, f"Endpoint not found: {m} {p}")
        except ServerMaintenanceError as err:
            info = self.runtime.handle_maintenance(err)
            return 503, envelope(False, f"服务器维护中: {err.detail or err}", info)
        except LlmVisionError as err:
            return 400, envelope(False, str(err))
        except ValueError as err:
            return 400, envelope(False, str(err))
        except Exception as err:
            logger.exception("API error on %s %s", m, p)
            return 500, envelope(False, str(err))

    def get_screenshot_bytes(
        self, *, fmt: str = "jpeg", quality: int = 70, width: int | None = None
    ) -> tuple[int, bytes, str]:
        cap = self.runtime._browser_capture
        if cap is None or not cap.connected():
            worker_jpg = self.runtime.get_worker_preview_bytes()
            if worker_jpg:
                return 200, worker_jpg, "image/jpeg"
            return 404, json.dumps(envelope(False, "Browser not running")).encode("utf-8"), "application/json"
        if fmt.lower() == "png":
            data = cap.capture_png()
            media = "image/png"
        else:
            data = cap.capture_jpeg(quality=quality, width=width)
            media = "image/jpeg"
        if not data:
            return 503, json.dumps(envelope(False, "Screenshot unavailable")).encode("utf-8"), "application/json"
        return 200, data, media

    def get_captcha_image_bytes(self) -> tuple[int, bytes, str]:
        data = self.runtime.cloud.login_get_captcha_image()
        if isinstance(data, (bytes, bytearray)) and data:
            return 200, bytes(data), "image/png"
        return 404, json.dumps(envelope(False, "No active captcha")).encode("utf-8"), "application/json"


def create_starlette_app(runtime: HeadlessRuntime, access_token: str | None = None):
    """Build Starlette ASGI application hosting the REST API, SSE logs, and Web Console."""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
    from starlette.routing import Route

    service = HeadlessApiService(runtime, access_token=access_token)

    async def index_page(_request: Request) -> Response:
        if STATIC_INDEX_PATH.is_file():
            return HTMLResponse(STATIC_INDEX_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>OK-WW Headless Cloud Server</h1><p>UI file missing.</p>")

    async def screenshot_endpoint(request: Request) -> Response:
        if not service.is_authorized(
            auth_header=request.headers.get("authorization", ""),
            query_token=request.query_params.get("token", ""),
            x_access_token=request.headers.get("x-access-token", ""),
        ):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)
        fmt = request.query_params.get("format", "jpeg")
        try:
            quality = max(10, min(100, int(request.query_params.get("quality", "70"))))
        except (TypeError, ValueError):
            return JSONResponse(envelope(False, "Invalid quality parameter"), status_code=400)
        width_raw = request.query_params.get("width")
        width = int(width_raw) if (width_raw and width_raw.isdigit()) else None
        status, data, media = await asyncio.to_thread(
            service.get_screenshot_bytes, fmt=fmt, quality=quality, width=width
        )
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    async def captcha_image_endpoint(request: Request) -> Response:
        if not service.is_authorized(
            auth_header=request.headers.get("authorization", ""),
            query_token=request.query_params.get("token", ""),
            x_access_token=request.headers.get("x-access-token", ""),
        ):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)
        status, data, media = await asyncio.to_thread(service.get_captcha_image_bytes)
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    async def logs_stream_endpoint(request: Request) -> Response:
        if not service.is_authorized(
            auth_header=request.headers.get("authorization", ""),
            query_token=request.query_params.get("token", ""),
            x_access_token=request.headers.get("x-access-token", ""),
        ):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)

        keepalive_interval = 15.0

        async def event_gen():
            q = runtime.log_buffer.subscribe()
            last_emit = time.monotonic()
            try:
                for entry in runtime.log_buffer.recent(limit=80):
                    yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                    last_emit = time.monotonic()
                while not runtime.exit_event.is_set():
                    if await request.is_disconnected():
                        break
                    if q:
                        while q:
                            entry = q.popleft()
                            yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                        last_emit = time.monotonic()
                    else:
                        if time.monotonic() - last_emit >= keepalive_interval:
                            yield ": keepalive\n\n"
                            last_emit = time.monotonic()
                        await asyncio.sleep(0.3)
            finally:
                runtime.log_buffer.unsubscribe(q)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def api_catchall(request: Request) -> Response:
        body: dict[str, Any] = {}
        if request.method in ("POST", "PUT", "PATCH"):
            raw = await request.body()
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    return JSONResponse(envelope(False, "Invalid JSON body"), status_code=400)
        status, resp_data = await asyncio.to_thread(
            service.handle_json,
            request.method,
            request.url.path,
            body=body,
            query=dict(request.query_params),
            auth_header=request.headers.get("authorization", ""),
            x_access_token=request.headers.get("x-access-token", ""),
        )
        return JSONResponse(resp_data, status_code=status)

    routes = [
        Route("/", index_page, methods=["GET"]),
        Route("/openapi.json", api_catchall, methods=["GET"]),
        Route("/api/backend/screenshot", screenshot_endpoint, methods=["GET"]),
        Route("/api/cloudgame/login/captcha/image", captcha_image_endpoint, methods=["GET"]),
        Route("/api/backend/logs/stream", logs_stream_endpoint, methods=["GET"]),
        Route("/api/{rest:path}", api_catchall, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
    ]
    return Starlette(routes=routes)


def run_server(runtime: HeadlessRuntime, host: str = "0.0.0.0", port: int = 5074) -> None:
    """Start the HTTP server (Starlette + Uvicorn, falling back to stdlib ThreadingHTTPServer)."""
    try:
        import uvicorn

        app = create_starlette_app(runtime)
        logger.info("Starting OK-WW Headless Cloud Server (uvicorn) on http://%s:%d", host, port)
        uvicorn.run(app, host=host, port=port, log_level="info")
    except ImportError:
        logger.warning("uvicorn/starlette not installed; falling back to stdlib ThreadingHTTPServer.")
        _run_stdlib_server(runtime, host, port)


def _run_stdlib_server(runtime: HeadlessRuntime, host: str, port: int) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    service = HeadlessApiService(runtime)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("HTTP " + fmt, *args)

        def _dispatch(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            query = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
            auth = self.headers.get("Authorization", "")
            x_tok = self.headers.get("X-Access-Token", "")

            if self.command == "GET" and path == "/":
                html = STATIC_INDEX_PATH.read_bytes() if STATIC_INDEX_PATH.is_file() else b"<h1>OK-WW</h1>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if self.command == "GET" and path == "/api/backend/logs/stream":
                if not service.is_authorized(
                    auth_header=auth, query_token=query.get("token", ""), x_access_token=x_tok
                ):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                q = runtime.log_buffer.subscribe()
                last_emit = time.monotonic()
                try:
                    for entry in runtime.log_buffer.recent(limit=80):
                        self.wfile.write(f"data: {json.dumps(entry, ensure_ascii=False)}\n\n".encode("utf-8"))
                        last_emit = time.monotonic()
                    self.wfile.flush()

                    while not runtime.exit_event.is_set():
                        if q:
                            while q:
                                entry = q.popleft()
                                self.wfile.write(f"data: {json.dumps(entry, ensure_ascii=False)}\n\n".encode("utf-8"))
                            self.wfile.flush()
                            last_emit = time.monotonic()
                        else:
                            if time.monotonic() - last_emit >= 15.0:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                                last_emit = time.monotonic()
                            time.sleep(0.3)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    runtime.log_buffer.unsubscribe(q)
                return

            if self.command == "GET" and path == "/api/backend/screenshot":
                if not service.is_authorized(
                    auth_header=auth, query_token=query.get("token", ""), x_access_token=x_tok
                ):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                w = int(query["width"]) if query.get("width", "").isdigit() else None
                try:
                    qual = max(10, min(100, int(query.get("quality", "70"))))
                except (TypeError, ValueError):
                    self._send_json(400, envelope(False, "Invalid quality parameter"))
                    return
                st, data, media = service.get_screenshot_bytes(
                    fmt=query.get("format", "jpeg"), quality=qual, width=w
                )
                self.send_response(st)
                self.send_header("Content-Type", media)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if self.command == "GET" and path == "/api/cloudgame/login/captcha/image":
                if not service.is_authorized(
                    auth_header=auth, query_token=query.get("token", ""), x_access_token=x_tok
                ):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                st, data, media = service.get_captcha_image_bytes()
                self.send_response(st)
                self.send_header("Content-Type", media)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            body: dict[str, Any] = {}
            if self.command in ("POST", "PUT", "PATCH"):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except json.JSONDecodeError:
                        self._send_json(400, envelope(False, "Invalid JSON"))
                        return
            st, resp = service.handle_json(
                self.command, path, body=body, query=query, auth_header=auth, x_access_token=x_tok
            )
            self._send_json(st, resp)

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = _dispatch
        do_POST = _dispatch
        do_PUT = _dispatch
        do_DELETE = _dispatch

    srv = ThreadingHTTPServer((host, port), _Handler)
    logger.info("Starting OK-WW Headless Cloud Server (stdlib) on http://%s:%d", host, port)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()

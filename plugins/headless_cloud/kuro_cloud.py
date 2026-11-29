"""Kuro Cloud Gaming (云·鸣潮) state machine: phone+SMS login, queue polling, and maintenance detection.

Designed for ``https://mc.kurogames.com/cloud/#/`` (and compatible URLs):
- Phone + SMS verification code login helper (never attempts to bypass CAPTCHAs;
  prompts the user to complete any graphic/slider verification manually in the live Web UI)
- Dual-stage server maintenance detection (web DOM/HTTP + in-game OCR) with confirmation
- Queue waiting with ETA logging and cancellation support
- Encrypted session snapshot backup alongside per-account persistent Playwright profiles
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from plugins.headless_cloud import CloudLoginRequiredError, ServerMaintenanceError
from plugins.headless_cloud.config_overlay import DEFAULT_MAINTENANCE_KEYWORDS, encrypt_secret
from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod, sanitize_account_tag

logger = logging.getLogger("headless_cloud.kuro")

_SMS_SEND_JS = r"""(phone) => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const setInputValue = (input, val) => {
    input.focus();
    const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
    if (proto && proto.set) {
      proto.set.call(input, val);
    } else {
      input.value = val;
    }
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  };

  // 1. Find phone input
  const inputs = Array.from(document.querySelectorAll('input')).filter(isVisible);
  let phoneInput = inputs.find((el) => {
    const hint = ((el.placeholder || '') + ' ' + (el.name || '') + ' ' + (el.ariaLabel || '') + ' ' + (el.type || '')).toLowerCase();
    return hint.includes('手机') || hint.includes('phone') || hint.includes('tel') || hint.includes('账号');
  });
  if (!phoneInput && inputs.length > 0) {
    phoneInput = inputs[0];
  }
  if (!phoneInput) {
    return { ok: false, stage: 'phone_input_not_found', message: '未在页面中找到手机号输入框，请在左侧实时画面中手动操作' };
  }
  setInputValue(phoneInput, phone);

  // 2. Tick agreement checkbox if unchecked
  const checkboxes = Array.from(document.querySelectorAll('input[type="checkbox"], [role="checkbox"], .checkbox, .agree-checkbox'))
    .filter(isVisible);
  for (const cb of checkboxes) {
    const checked = cb.checked === true || cb.getAttribute('aria-checked') === 'true' || cb.className.includes('checked') || cb.className.includes('active');
    if (!checked) {
      try { cb.click(); } catch (e) {}
    }
  }

  // 3. Click "获取验证码" / "发送验证码" button
  const clickables = Array.from(document.querySelectorAll('button, div, span, a')).filter(isVisible);
  const sendBtn = clickables.find((el) => {
    const txt = (el.innerText || el.textContent || '').trim();
    return txt.length <= 16 && (txt.includes('获取验证码') || txt.includes('发送验证码') || txt.includes('重新获取'));
  });
  if (!sendBtn) {
    return { ok: false, stage: 'send_button_not_found', message: '已填入手机号，但未找到“获取验证码”按钮，请在左侧实时画面点击' };
  }
  sendBtn.click();
  return { ok: true, stage: 'code_requested', message: '已填入手机号并点击获取验证码' };
}"""

_SMS_VERIFY_JS = r"""(code) => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const setInputValue = (input, val) => {
    input.focus();
    const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
    if (proto && proto.set) {
      proto.set.call(input, val);
    } else {
      input.value = val;
    }
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  };

  const inputs = Array.from(document.querySelectorAll('input')).filter(isVisible);
  let codeInput = inputs.find((el) => {
    const hint = ((el.placeholder || '') + ' ' + (el.name || '') + ' ' + (el.ariaLabel || '')).toLowerCase();
    return hint.includes('验证码') || hint.includes('code') || hint.includes('sms');
  });
  if (!codeInput && inputs.length >= 2) {
    codeInput = inputs[1];
  }
  if (!codeInput) {
    return { ok: false, stage: 'code_input_not_found', message: '未找到验证码输入框，请在左侧实时画面手动输入' };
  }
  setInputValue(codeInput, code);

  // Ensure agreement is checked
  const checkboxes = Array.from(document.querySelectorAll('input[type="checkbox"], [role="checkbox"]')).filter(isVisible);
  for (const cb of checkboxes) {
    if (cb.checked === false || cb.getAttribute('aria-checked') === 'false') {
      try { cb.click(); } catch (e) {}
    }
  }

  const clickables = Array.from(document.querySelectorAll('button, div, span')).filter(isVisible);
  const loginBtn = clickables.find((el) => {
    const txt = (el.innerText || el.textContent || '').trim();
    return txt.length <= 12 && (txt === '登录' || txt === '立即登录' || txt === '登 录' || txt === '登录/注册' || txt === '确认登录');
  });
  if (!loginBtn) {
    return { ok: false, stage: 'login_button_not_found', message: '已填入验证码，但未找到登录按钮，请在左侧实时画面点击登录' };
  }
  loginBtn.click();
  return { ok: true, stage: 'login_submitted', message: '已填入验证码并提交登录' };
}"""

_CLICK_TEXT_JS = r"""(candidates) => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 12 && r.height > 12;
  };
  const els = Array.from(document.querySelectorAll('button, a, div, span')).filter(isVisible);
  for (const target of candidates) {
    const matched = els.find((el) => {
      const txt = (el.innerText || el.textContent || '').trim();
      return txt && txt.length <= 20 && txt.includes(target);
    });
    if (matched) {
      matched.click();
      return { clicked: true, text: (matched.innerText || '').trim() };
    }
  }
  return { clicked: false, text: '' };
}"""

_DETECT_CAPTCHA_JS = r"""() => {
  const text = (document.body && document.body.innerText) ? document.body.innerText : '';
  const hasCaptchaText = /请完成安全验证|拖动滑块|向右滑动|安全验证|点击图中|图形验证码/.test(text);
  const hasCaptchaDom = Boolean(document.querySelector(
    '.geetest_panel, .geetest_box, [class*="geetest"], [class*="captcha"], [id*="captcha"], iframe[src*="captcha"]'
  ));
  return hasCaptchaText || hasCaptchaDom;
}"""


def match_maintenance_text(text: str, keywords: list[str] | None = None) -> str | None:
    """Return a concise excerpt if ``text`` clearly indicates server maintenance."""
    if not text:
        return None
    kws = keywords or DEFAULT_MAINTENANCE_KEYWORDS
    lowered = text.lower()
    for kw in kws:
        kw_clean = (kw or "").strip()
        if not kw_clean:
            continue
        if kw_clean.lower() in lowered:
            # Extract surrounding context line(s) for readable notification
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            matched_lines = [ln for ln in lines if kw_clean.lower() in ln.lower()]
            excerpt = " | ".join(matched_lines[:3]) if matched_lines else kw_clean
            return excerpt[:260]
    return None


class KuroCloudManager:
    """High-level manager for Kuro Cloud Gaming page state, SMS login, queue, and maintenance."""

    def __init__(
        self,
        capture_getter: Callable[[], HeadlessBrowserCaptureMethod | None],
        settings_getter: Callable[[], dict[str, Any]],
        llm_vision_getter: Callable[[], Any] | None = None,
        logs_dir: str | Path = "logs",
        sessions_dir: str | Path = "configs/cloud_sessions",
    ):
        self._capture_getter = capture_getter
        self._settings_getter = settings_getter
        self._llm_vision_getter = llm_vision_getter
        self.logs_dir = Path(logs_dir)
        self.sessions_dir = Path(sessions_dir)

        self._lock = threading.Lock()
        self.state: str = "stopped"
        self.queue_info: str = ""
        self.maintenance_info: dict[str, Any] | None = None
        self._ocr_maintenance_hits: int = 0

    def _capture(self) -> HeadlessBrowserCaptureMethod | None:
        return self._capture_getter()

    def _maintenance_cfg(self) -> dict[str, Any]:
        return dict(self._settings_getter().get("maintenance") or {})

    def reset_maintenance(self) -> None:
        with self._lock:
            self.maintenance_info = None
            self._ocr_maintenance_hits = 0
            if self.state == "maintenance":
                self.state = "stopped"

    def get_status(self) -> dict[str, Any]:
        cap = self._capture()
        connected = bool(cap and cap.connected())
        with self._lock:
            current_state = self.state
            if not connected and current_state != "maintenance":
                current_state = "stopped"
            return {
                "state": current_state,
                "connected": connected,
                "url": cap.get_current_url() if connected else "",
                "frame_source": cap.frame_source if connected else "none",
                "queue_info": self.queue_info,
                "maintenance": self.maintenance_info,
            }

    def inspect_state(self, *, check_maintenance: bool = True) -> dict[str, Any]:
        """Inspect live browser DOM/video state and update internal state machine."""
        cap = self._capture()
        if cap is None or not cap.connected():
            with self._lock:
                if self.state != "maintenance":
                    self.state = "stopped"
            return self.get_status()

        if check_maintenance:
            maint = self.check_web_maintenance(confirm=False)
            if maint:
                with self._lock:
                    self.state = "maintenance"
                return self.get_status()

        if cap.has_live_webrtc_video():
            with self._lock:
                self.state = "in_game"
                self.queue_info = ""
            return self.get_status()

        text = cap.get_visible_text()
        state = self._classify_page_text(text)
        queue_excerpt = self._extract_queue_info(text) if state == "in_queue" else ""
        with self._lock:
            self.state = state
            self.queue_info = queue_excerpt
        return self.get_status()

    @staticmethod
    def _classify_page_text(text: str) -> str:
        if not text or not text.strip():
            return "unknown"
        if any(k in text for k in ("排队中", "正在排队", "当前排队", "前方还有", "预计等待")):
            return "in_queue"
        if any(k in text for k in ("连接已断开", "已断开连接", "长时间未操作", "重新连接", "退出游戏")):
            return "disconnected"
        if any(k in text for k in ("获取验证码", "手机号登录", "请输入手机号", "短信登录", "登录/注册")):
            return "need_login"
        if any(k in text for k in ("开始游戏", "进入游戏", "云游戏时长", "立即畅玩", "启动游戏")):
            return "logged_in_lobby"
        return "unknown"

    @staticmethod
    def _extract_queue_info(text: str) -> str:
        for line in text.splitlines():
            clean = line.strip()
            if any(k in clean for k in ("排队", "前方", "预计", "等待")):
                return clean[:120]
        return "正在排队中..."

    def check_web_maintenance(self, *, confirm: bool = True) -> str | None:
        """Detect cloud platform maintenance via HTTP 5xx or visible page text (with confirmation)."""
        mcfg = self._maintenance_cfg()
        if not mcfg.get("enabled", True):
            return None
        cap = self._capture()
        if cap is None or not cap.connected():
            return None

        keywords = list(mcfg.get("keywords") or DEFAULT_MAINTENANCE_KEYWORDS)
        confirm_checks = max(1, int(mcfg.get("confirm_checks", 2))) if confirm else 1
        confirm_interval = max(0.2, float(mcfg.get("confirm_interval", 2.0)))

        hits = 0
        last_excerpt = ""
        for idx in range(confirm_checks):
            excerpt = None
            http_err = cap.last_http_error
            if http_err and (time.monotonic() - http_err[2]) < 30.0:
                excerpt = f"云游戏服务返回 HTTP {http_err[0]} ({http_err[1]})"
            else:
                text = cap.get_visible_text()
                excerpt = match_maintenance_text(text, keywords)
                # Optional multimodal LLM verification when text looks suspicious
                if excerpt is None and text and ("维护" in text or "停服" in text):
                    excerpt = self._llm_verify_maintenance(cap)

            if excerpt:
                hits += 1
                last_excerpt = excerpt
                if hits >= confirm_checks:
                    self._record_maintenance(last_excerpt, stage="web")
                    return last_excerpt
                if idx + 1 < confirm_checks:
                    time.sleep(confirm_interval)
            else:
                break
        return None

    def check_ingame_ocr_maintenance(self, ocr_boxes: list[Any], _task: Any = None) -> str | None:
        """Hook target for BaseWWTask.wait_login to detect in-game server maintenance popups."""
        mcfg = self._maintenance_cfg()
        if not mcfg.get("enabled", True):
            return None
        keywords = list(mcfg.get("keywords") or DEFAULT_MAINTENANCE_KEYWORDS)
        confirm_checks = max(1, int(mcfg.get("confirm_checks", 2)))

        joined = "\n".join(str(getattr(b, "name", b)) for b in (ocr_boxes or []) if b is not None)
        excerpt = match_maintenance_text(joined, keywords)
        if not excerpt:
            self._ocr_maintenance_hits = 0
            return None

        self._ocr_maintenance_hits += 1
        logger.warning(
            "In-game maintenance text matched (%d/%d): %s",
            self._ocr_maintenance_hits,
            confirm_checks,
            excerpt,
        )
        if self._ocr_maintenance_hits >= confirm_checks:
            self._ocr_maintenance_hits = 0
            self._record_maintenance(excerpt, stage="ingame_ocr")
            return excerpt
        return None

    def _llm_verify_maintenance(self, cap: HeadlessBrowserCaptureMethod) -> str | None:
        if self._llm_vision_getter is None:
            return None
        vision = self._llm_vision_getter()
        if vision is None or not vision.enabled:
            return None
        shot = cap.capture_jpeg(quality=80, width=1280)
        if not shot:
            return None
        try:
            ans = vision.analyze_screen(
                shot,
                '判断这张截图是否显示云游戏或游戏服务器当前正在停服维护而无法进入游戏。'
                '只返回 JSON：{"is_maintenance": true/false, "reason": "简短说明或预计维护时间"}',
            )
            if ans.get("is_maintenance") is True:
                return str(ans.get("reason") or "多模态模型判定当前服务器维护中")[:240]
        except Exception as e:
            logger.debug("LLM maintenance verification failed: %s", e)
        return None

    def _record_maintenance(self, detail: str, *, stage: str) -> str:
        screenshot_path = ""
        mcfg = self._maintenance_cfg()
        if mcfg.get("save_screenshot", True):
            cap = self._capture()
            if cap is not None and cap.connected():
                png = cap.capture_png()
                if png:
                    self.logs_dir.mkdir(parents=True, exist_ok=True)
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    out = self.logs_dir / f"maintenance_{ts}.png"
                    try:
                        out.write_bytes(png)
                        screenshot_path = str(out)
                    except OSError as e:
                        logger.warning("Failed to save maintenance screenshot: %s", e)
        with self._lock:
            self.state = "maintenance"
            self.maintenance_info = {
                "stage": stage,
                "detail": detail,
                "detected_at": datetime.now().isoformat(timespec="seconds"),
                "screenshot_path": screenshot_path,
            }
        return screenshot_path

    # ── Phone + SMS login helpers ──

    def sms_send_code(self, phone: str) -> dict[str, Any]:
        """Fill phone number, tick agreement, and request an SMS verification code."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "stage": "browser_not_running", "message": "无头浏览器未启动，请先启动浏览器"}

        phone_clean = re.sub(r"\s+", "", (phone or ""))
        if not re.fullmatch(r"\d{6,15}", phone_clean):
            return {"ok": False, "stage": "invalid_phone", "message": "手机号格式不正确"}

        maint = self.check_web_maintenance(confirm=False)
        if maint:
            raise ServerMaintenanceError("检测到云游戏服务器正在维护", detail=maint)

        # Open login dialog first if the landing page has a top-level "登录" button
        cap.evaluate_js(_CLICK_TEXT_JS, ["手机号登录", "立即登录", "登录"])
        time.sleep(0.5)

        res = cap.evaluate_js(_SMS_SEND_JS, phone_clean) or {
            "ok": False,
            "stage": "eval_failed",
            "message": "页面脚本执行失败",
        }
        time.sleep(1.2)
        if res.get("ok") and cap.evaluate_js(_DETECT_CAPTCHA_JS):
            res["stage"] = "captcha_required"
            res["captcha_required"] = True
            res["message"] = "已点击获取验证码并触发图形/滑块验证，请在左侧实时画面中手动完成验证后输入短信验证码"
        return res

    def sms_verify_code(self, code: str, account_tag: str = "default") -> dict[str, Any]:
        """Fill received SMS verification code and submit login."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "stage": "browser_not_running", "message": "无头浏览器未启动"}

        code_clean = re.sub(r"\s+", "", (code or ""))
        if not re.fullmatch(r"\d{4,8}", code_clean):
            return {"ok": False, "stage": "invalid_code", "message": "验证码格式不正确"}

        res = cap.evaluate_js(_SMS_VERIFY_JS, code_clean) or {
            "ok": False,
            "stage": "eval_failed",
            "message": "页面脚本执行失败",
        }
        if not res.get("ok"):
            return res

        # Wait briefly for login transition
        for _ in range(10):
            time.sleep(1.0)
            st = self.inspect_state(check_maintenance=True)
            if st["state"] == "maintenance":
                raise ServerMaintenanceError(
                    "检测到云游戏服务器正在维护",
                    detail=(st.get("maintenance") or {}).get("detail", ""),
                )
            if st["state"] in ("logged_in_lobby", "in_queue", "in_game"):
                self.save_session_backup(account_tag)
                return {
                    "ok": True,
                    "stage": "logged_in",
                    "state": st["state"],
                    "message": "手机号验证码登录成功，登录态已持久化保存",
                }
        return {
            "ok": True,
            "stage": "submitted_pending",
            "state": self.state,
            "message": "已提交验证码，请查看左侧实时画面确认登录结果",
        }

    def save_session_backup(self, account_tag: str = "default") -> str | None:
        """Persist encrypted Playwright storage_state snapshot as an extra backup."""
        cap = self._capture()
        if cap is None:
            return None
        state = cap.export_storage_state()
        if not state:
            return None
        try:
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            out = self.sessions_dir / f"{sanitize_account_tag(account_tag)}.enc"
            encrypted = encrypt_secret(json.dumps(state, ensure_ascii=False))
            out.write_text(encrypted, encoding="utf-8")
            logger.info("Saved encrypted cloud session backup: %s", out)
            return str(out)
        except Exception as e:
            logger.warning("Failed to save cloud session backup: %s", e)
            return None

    # ── Enter game & queue polling ──

    def enter_game(
        self,
        *,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
        account_tag: str = "default",
    ) -> dict[str, Any]:
        """Click 'Start / Enter Game', handle queue waiting, and raise on maintenance/login expiry."""
        cap = self._capture()
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器未启动")

        cloud_cfg = self._settings_getter().get("cloud") or {}
        max_wait = float(timeout if timeout is not None else cloud_cfg.get("queue_timeout", 3600))
        deadline = time.monotonic() + max_wait

        # Check maintenance before proceeding
        maint = self.check_web_maintenance(confirm=True)
        if maint:
            info = self.maintenance_info or {}
            raise ServerMaintenanceError(
                "云游戏服务器维护中",
                detail=maint,
                screenshot_path=info.get("screenshot_path", ""),
            )

        status = self.inspect_state(check_maintenance=False)
        if status["state"] == "need_login":
            raise CloudLoginRequiredError("云·鸣潮尚未登录或登录态已过期，请通过 Web 控制台完成手机号验证码登录")

        if status["state"] == "in_game":
            return {"ok": True, "state": "in_game", "message": "已在云游戏画面中"}

        # Dismiss optional announcement / guide popups and click Start Game
        cap.evaluate_js(_CLICK_TEXT_JS, ["我知道了", "下次再说", "关闭", "同意并继续"])
        time.sleep(0.5)
        clicked = cap.evaluate_js(_CLICK_TEXT_JS, ["进入游戏", "开始游戏", "立即畅玩", "启动游戏"])
        if clicked and clicked.get("clicked"):
            logger.info("Clicked cloud lobby button: %s", clicked.get("text"))
            self.save_session_backup(account_tag)

        last_queue_log = ""
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "state": self.state, "message": "已取消进入游戏"}

            maint = self.check_web_maintenance(confirm=True)
            if maint:
                info = self.maintenance_info or {}
                raise ServerMaintenanceError(
                    "云游戏排队/进入期间检测到服务器维护",
                    detail=maint,
                    screenshot_path=info.get("screenshot_path", ""),
                )

            st = self.inspect_state(check_maintenance=False)
            if st["state"] == "need_login":
                raise CloudLoginRequiredError("云·鸣潮要求重新登录（手机号验证码）")
            if st["state"] == "in_game":
                logger.info("Cloud game WebRTC stream is live; handing off to OK-WW tasks.")
                return {"ok": True, "state": "in_game", "message": "已成功进入云游戏"}

            if st["state"] == "in_queue" and st["queue_info"] != last_queue_log:
                last_queue_log = st["queue_info"]
                logger.info("Cloud queue status: %s", last_queue_log)
            elif st["state"] == "logged_in_lobby":
                cap.evaluate_js(_CLICK_TEXT_JS, ["进入游戏", "开始游戏", "立即畅玩", "启动游戏"])

            time.sleep(3.0)

        return {"ok": False, "state": self.state, "message": "等待进入云游戏超时"}

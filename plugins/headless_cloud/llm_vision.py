"""OpenAI-compatible multimodal LLM vision enhancement (aligned with StarRailAssistant).

Uses Python stdlib HTTP (urllib.request) so no extra openai SDK is required.
Supports:
- Template-guided UI element location (``locate``)
- Natural-language UI element location (``locate_by_prompt``)
- Screen semantic analysis (``analyze_screen``), e.g. maintenance / popup verification
- Rate-limiting & per-task budget guard to prevent runaway token usage in combat loops
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from plugins.headless_cloud import LlmVisionError

logger = logging.getLogger("headless_cloud.llm_vision")


@dataclass(frozen=True)
class LlmVisionResult:
    """Structured localization result; ``box`` is normalized (x1, y1, x2, y2) in 0..1."""

    found: bool
    box: tuple[float, float, float, float] | None = None
    confidence: float | None = None
    reason: str = ""
    raw: str = ""

    def to_pixel_box(self, width: int, height: int) -> tuple[int, int, int, int] | None:
        if not self.found or self.box is None or width <= 0 or height <= 0:
            return None
        x1, y1, x2, y2 = self.box
        px1 = max(0, min(width - 1, int(round(x1 * width))))
        py1 = max(0, min(height - 1, int(round(y1 * height))))
        px2 = max(px1 + 1, min(width, int(round(x2 * width))))
        py2 = max(py1 + 1, min(height, int(round(y2 * height))))
        return (px1, py1, px2, py2)

    def to_dict(self, width: int = 0, height: int = 0) -> dict[str, Any]:
        out: dict[str, Any] = {
            "found": self.found,
            "box": list(self.box) if self.box is not None else None,
            "confidence": self.confidence,
            "reason": self.reason,
        }
        if width > 0 and height > 0:
            pbox = self.to_pixel_box(width, height)
            out["pixel_box"] = list(pbox) if pbox is not None else None
        return out


class LlmVision:
    """OpenAI-compatible multimodal LLM client for enhanced image recognition."""

    _LOCATE_SYSTEM_PROMPT = (
        "你是游戏界面视觉定位助手。用户会给出目标说明（以及可能附带模板图 TARGET）和当前游戏截图 SCREENSHOT，"
        "请判断 SCREENSHOT 中是否存在匹配的目标界面元素，并给出该元素的外接矩形。"
        "坐标使用相对 SCREENSHOT 宽高的 0~1 比例。"
        "如果 SCREENSHOT 中不存在与目标高度一致的元素，或你不确定，必须返回 success=false、data=null，严禁猜测或勉强匹配其他相似图标。"
        "只输出一个 JSON 对象，不要输出 Markdown 代码块、解释或任何多余文本。"
    )

    _ANALYZE_SYSTEM_PROMPT = (
        "你是云游戏自动化运维视觉分析助手。请根据用户给出的游戏/网页截图回答问题，"
        "严格输出一个 JSON 对象，不要输出 Markdown 代码块或多余文字。"
    )

    _RESULT_FORMAT = (
        '{"success": true, "data": {"box": [x1, y1, x2, y2], "confidence": 0.0}, '
        '"message": "简短判断依据"}；未找到时 success 为 false、data 为 null'
    )

    _JSON_OBJECT = re.compile(r"\{.*\}", re.S)
    _FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")

    def __init__(
        self,
        base_url: str = "",
        api_key: str = "",
        model: str = "",
        *,
        timeout: float = 30.0,
        max_side: int = 1280,
        jpeg_quality: int = 85,
        proxy_url: str = "",
        response_format: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        extra_body: dict[str, Any] | None = None,
        is_enabled: bool = True,
        fallback_enabled: bool = False,
        min_confidence: float = 0.7,
        cooldown_seconds: float = 5.0,
        max_calls_per_task: int = 15,
        save_debug_images: bool = False,
        debug_dir: str | Path = "logs/llm_vision",
    ):
        self.base_url = (base_url or "").strip()
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.timeout = float(timeout)
        self.max_side = int(max_side)
        self.jpeg_quality = int(jpeg_quality)
        self.proxy_url = (proxy_url or "").strip()
        self.response_format = {"type": "json_object"} if response_format is None else response_format
        self.extra_headers = dict(extra_headers or {})
        self.extra_body = dict(extra_body or {})
        self.is_enabled = bool(is_enabled)
        self.fallback_enabled = bool(fallback_enabled)
        self.min_confidence = float(min_confidence)
        self.cooldown_seconds = float(cooldown_seconds)
        self.max_calls_per_task = int(max_calls_per_task)
        self.save_debug_images = bool(save_debug_images)
        self.debug_dir = Path(debug_dir)

        self._lock = threading.Lock()
        self._last_fallback_at: float = 0.0
        self._task_call_count: int = 0

    @property
    def enabled(self) -> bool:
        """Enabled when toggled on and both base_url and model are provided (api_key optional for local servers)."""
        return self.is_enabled and bool(self.base_url and self.model)

    @classmethod
    def from_dict(cls, config: dict[str, Any], *, debug_dir: str | Path | None = None) -> "LlmVision":
        cfg = config or {}
        rf = cfg.get("response_format", {"type": "json_object"})
        resolved_debug_dir = debug_dir if debug_dir is not None else cfg.get("debug_dir", "logs/llm_vision")
        return cls(
            base_url=cfg.get("base_url", ""),
            api_key=cfg.get("api_key", ""),
            model=cfg.get("model", ""),
            timeout=float(cfg.get("timeout", 30.0)),
            max_side=int(cfg.get("max_side", 1280)),
            jpeg_quality=int(cfg.get("jpeg_quality", 85)),
            proxy_url=cfg.get("proxy_url", ""),
            response_format=rf if isinstance(rf, dict) else {},
            is_enabled=bool(cfg.get("enabled", False)),
            fallback_enabled=bool(cfg.get("fallback_enabled", False)),
            min_confidence=float(cfg.get("min_confidence", 0.7)),
            cooldown_seconds=float(cfg.get("cooldown_seconds", 5.0)),
            max_calls_per_task=int(cfg.get("max_calls_per_task", 15)),
            save_debug_images=bool(cfg.get("save_debug_images", False)),
            debug_dir=resolved_debug_dir,
        )

    def reset_task_budget(self) -> None:
        with self._lock:
            self._task_call_count = 0
            self._last_fallback_at = 0.0

    def try_consume_fallback_budget(self) -> bool:
        """Enforce cooldown & per-task call limit for automatic task fallback."""
        if not self.enabled or not self.fallback_enabled:
            return False
        now = time.monotonic()
        with self._lock:
            if self.max_calls_per_task > 0 and self._task_call_count >= self.max_calls_per_task:
                return False
            if self.cooldown_seconds > 0 and (now - self._last_fallback_at) < self.cooldown_seconds:
                return False
            self._last_fallback_at = now
            self._task_call_count += 1
            return True

    def test_connection(self) -> dict[str, Any]:
        """Lightweight text-only ping against the configured OpenAI-compatible endpoint."""
        if not self.base_url or not self.model:
            raise LlmVisionError("缺少 base_url 或 model 配置")
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": "Reply with valid JSON only."},
                {"role": "user", "content": 'Return {"ok": true, "echo": "pong"}'},
            ],
            "temperature": 0,
            "max_tokens": 32,
        }
        status, body, error = self._send_chat(payload)
        if not 200 <= status < 300 or error:
            raise LlmVisionError(f"连接失败 (HTTP {status}): {error or body[:240]}")
        try:
            resp = json.loads(body)
        except json.JSONDecodeError as e:
            raise LlmVisionError(f"响应不是合法 JSON: {body[:200]}") from e
        content = self._extract_content(resp)
        return {"status": status, "model": resp.get("model", self.model), "reply": content[:200]}

    def locate(
        self,
        template: Any,
        screenshot: Any,
        *,
        description: str = "",
        label: str = "",
    ) -> LlmVisionResult:
        """Locate ``template`` inside ``screenshot`` using the multimodal LLM."""
        if not self.enabled:
            raise LlmVisionError("未启用或未完整配置多模态 LLM（需要 base_url 和 model）")

        template_url, _ = self._encode_image(template, max_side=self.max_side, quality=self.jpeg_quality)
        screenshot_url, screenshot_size = self._encode_image(
            screenshot, max_side=self.max_side, quality=self.jpeg_quality
        )

        instruction = "请在 SCREENSHOT 中定位与 TARGET 相同或高度相似的界面元素。"
        if description.strip():
            instruction += f"\n目标说明：{description.strip()}"
        instruction += f"\n只返回 JSON，格式：{self._RESULT_FORMAT}"

        messages = [
            {"role": "system", "content": self._LOCATE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": instruction},
                    {"type": "text", "text": "【模板图 TARGET】"},
                    {"type": "image_url", "image_url": {"url": template_url}},
                    {"type": "text", "text": "【游戏截图 SCREENSHOT】"},
                    {"type": "image_url", "image_url": {"url": screenshot_url}},
                ],
            },
        ]
        result = self._call_locate(messages, screenshot_size)
        if self.save_debug_images:
            self._save_annotated_debug(screenshot, result, label or description or "locate")
        return result

    def locate_by_prompt(
        self,
        prompt: str,
        screenshot: Any,
        *,
        label: str = "",
    ) -> LlmVisionResult:
        """Locate a UI element in ``screenshot`` purely by natural-language description."""
        if not self.enabled:
            raise LlmVisionError("未启用或未完整配置多模态 LLM（需要 base_url 和 model）")

        screenshot_url, screenshot_size = self._encode_image(
            screenshot, max_side=self.max_side, quality=self.jpeg_quality
        )
        instruction = (
            f"请在 SCREENSHOT 中定位以下目标元素：{prompt.strip()}\n"
            f"只返回 JSON，格式：{self._RESULT_FORMAT}"
        )
        messages = [
            {"role": "system", "content": self._LOCATE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": instruction},
                    {"type": "text", "text": "【当前截图 SCREENSHOT】"},
                    {"type": "image_url", "image_url": {"url": screenshot_url}},
                ],
            },
        ]
        result = self._call_locate(messages, screenshot_size)
        if self.save_debug_images:
            self._save_annotated_debug(screenshot, result, label or prompt[:24])
        return result

    def analyze_screen(self, screenshot: Any, question: str) -> dict[str, Any]:
        """Ask the multimodal LLM to analyze a screenshot and return structured JSON."""
        if not self.enabled:
            raise LlmVisionError("未启用或未完整配置多模态 LLM（需要 base_url 和 model）")

        screenshot_url, _ = self._encode_image(screenshot, max_side=self.max_side, quality=self.jpeg_quality)
        messages = [
            {"role": "system", "content": self._ANALYZE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": question.strip()},
                    {"type": "image_url", "image_url": {"url": screenshot_url}},
                ],
            },
        ]
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
        }
        if self.response_format:
            payload["response_format"] = self.response_format
        payload.update(self.extra_body)

        status, body, error = self._send_chat(payload)
        if not 200 <= status < 300 or error:
            raise LlmVisionError(f"视觉分析请求失败 (HTTP {status}): {error or body[:240]}")
        try:
            response = json.loads(body)
        except json.JSONDecodeError as e:
            raise LlmVisionError(f"响应不是合法 JSON: {body[:200]}") from e
        content = self._extract_content(response)
        return self._load_json_object(content)

    def _call_locate(
        self, messages: list[dict[str, Any]], screenshot_size: tuple[int, int]
    ) -> LlmVisionResult:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
        }
        if self.response_format:
            payload["response_format"] = self.response_format
        payload.update(self.extra_body)

        status, body, error = self._send_chat(payload)
        if not 200 <= status < 300 or error:
            raise LlmVisionError(f"视觉定位请求失败 (HTTP {status}): {error or body[:240]}")
        try:
            response = json.loads(body)
        except json.JSONDecodeError as parse_error:
            raise LlmVisionError(f"响应不是合法 JSON: {body[:200]}") from parse_error
        content = self._extract_content(response)
        return self._parse_result(self._load_json_object(content), screenshot_size, content)

    def _send_chat(self, payload: dict[str, Any]) -> tuple[int, str, str]:
        headers = {"Content-Type": "application/json", "User-Agent": "OK-WW-Headless/1.0"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        headers.update(self.extra_headers)
        url = self._chat_completions_url(self.base_url)
        return self._post_json(url, payload, headers, timeout=self.timeout, proxy_url=self.proxy_url)

    @staticmethod
    def _chat_completions_url(base_url: str) -> str:
        url = base_url.strip().rstrip("/")
        if url.endswith("/chat/completions"):
            return url
        return url + "/chat/completions"

    @staticmethod
    def _encode_image(image: Any, *, max_side: int, quality: int) -> tuple[str, tuple[int, int]]:
        """Encode PIL.Image, numpy BGR ndarray, or raw PNG/JPEG bytes to a JPEG data URL."""
        if isinstance(image, (bytes, bytearray)):
            # Try decoding with PIL to normalize & resize; fallback to raw base64 if PIL unavailable
            try:
                from PIL import Image

                pil_img = Image.open(io.BytesIO(image))
                return LlmVision._encode_pil(pil_img, max_side=max_side, quality=quality)
            except ImportError:
                b64 = base64.b64encode(bytes(image)).decode("ascii")
                mime = "image/png" if bytes(image[:8]).startswith(b"\x89PNG") else "image/jpeg"
                return f"data:{mime};base64,{b64}", (1920, 1080)

        # numpy ndarray (OpenCV BGR frame)
        if hasattr(image, "shape") and hasattr(image, "dtype"):
            from PIL import Image

            arr = image
            if len(arr.shape) == 3 and arr.shape[2] >= 3:
                arr = arr[:, :, :3][:, :, ::-1]  # BGR -> RGB
            pil_img = Image.fromarray(arr)
            return LlmVision._encode_pil(pil_img, max_side=max_side, quality=quality)

        # PIL.Image
        if hasattr(image, "convert") and hasattr(image, "save"):
            return LlmVision._encode_pil(image, max_side=max_side, quality=quality)

        raise LlmVisionError(f"不支持的图像类型: {type(image).__name__}")

    @staticmethod
    def _encode_pil(image: Any, *, max_side: int, quality: int) -> tuple[str, tuple[int, int]]:
        from PIL import Image

        rgb = image.convert("RGB")
        if max_side > 0 and max(rgb.size) > max_side:
            scale = max_side / max(rgb.size)
            resample = getattr(Image, "Resampling", Image).LANCZOS
            rgb = rgb.resize((max(1, round(rgb.width * scale)), max(1, round(rgb.height * scale))), resample)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=max(1, min(95, quality)))
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}", rgb.size

    @staticmethod
    def _post_json(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        *,
        timeout: float,
        proxy_url: str = "",
    ) -> tuple[int, str, str]:
        logger.debug("POST %s", url)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        if proxy_url:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
            )
        else:
            opener = urllib.request.build_opener()
        try:
            with opener.open(request, timeout=timeout) as response:
                return response.status, response.read().decode("utf-8", errors="replace"), ""
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode("utf-8", errors="replace"), "http error"
        except urllib.error.URLError as error:
            return 0, "", f"url error: {error.reason}"
        except Exception as error:
            return 0, "", f"{type(error).__name__}: {error}"

    @staticmethod
    def _extract_content(response: dict[str, Any]) -> str:
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LlmVisionError(f"响应缺少 choices: {json.dumps(response, ensure_ascii=False)[:200]}")
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
        if not isinstance(content, str) or not content.strip():
            raise LlmVisionError("模型返回内容为空")
        return content

    @classmethod
    def _load_json_object(cls, text: str) -> dict[str, Any]:
        candidate = cls._FENCE.sub("", text.strip())
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            match = cls._JSON_OBJECT.search(text)
            if match is None:
                raise LlmVisionError(f"模型未返回 JSON: {text[:200]}") from None
            try:
                data = json.loads(match.group(0))
            except json.JSONDecodeError as error:
                raise LlmVisionError(f"模型返回的 JSON 无法解析: {error}") from error
        if not isinstance(data, dict):
            raise LlmVisionError("模型返回的 JSON 不是对象")
        return data

    def _parse_result(
        self, data: dict[str, Any], image_size: tuple[int, int], raw: str
    ) -> LlmVisionResult:
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        box = self._coerce_box(
            payload.get("box") or payload.get("bbox") or payload.get("boundingBox") or data.get("box"),
            image_size,
        )
        success = data.get("success")
        if success is None:
            success = data.get("found", box is not None)
        return LlmVisionResult(
            found=bool(success) and box is not None,
            box=box,
            confidence=self._coerce_confidence(payload.get("confidence", data.get("confidence"))),
            reason=str(data.get("message") or data.get("reason") or "").strip(),
            raw=raw,
        )

    @staticmethod
    def _coerce_box(value: Any, image_size: tuple[int, int]) -> tuple[float, float, float, float] | None:
        if not isinstance(value, (list, tuple)) or len(value) != 4:
            return None
        try:
            coords = [float(item) for item in value]
        except (TypeError, ValueError):
            return None
        width, height = image_size
        if width <= 0 or height <= 0:
            return None
        max_value = max(abs(item) for item in coords)
        if 2.0 < max_value <= max(width, height) * 1.05:
            coords = [coords[0] / width, coords[1] / height, coords[2] / width, coords[3] / height]
        x1, y1, x2, y2 = coords
        if x1 > x2:
            x1, x2 = x2, x1
        if y1 > y2:
            y1, y2 = y2, y1
        x1, y1 = max(0.0, min(1.0, x1)), max(0.0, min(1.0, y1))
        x2, y2 = max(0.0, min(1.0, x2)), max(0.0, min(1.0, y2))
        if x2 - x1 <= 0 or y2 - y1 <= 0:
            return None
        return (x1, y1, x2, y2)

    @staticmethod
    def _coerce_confidence(value: Any) -> float | None:
        if value is None:
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if number > 1.0:
            number /= 100.0
        return max(0.0, min(1.0, number))

    def _save_annotated_debug(self, screenshot: Any, result: LlmVisionResult, label: str) -> None:
        try:
            from PIL import Image, ImageDraw

            if isinstance(screenshot, (bytes, bytearray)):
                img = Image.open(io.BytesIO(screenshot)).convert("RGB")
            elif hasattr(screenshot, "shape"):
                arr = screenshot[:, :, :3][:, :, ::-1]
                img = Image.fromarray(arr).convert("RGB")
            else:
                img = screenshot.convert("RGB").copy()

            draw = ImageDraw.Draw(img)
            pbox = result.to_pixel_box(img.width, img.height)
            if pbox:
                draw.rectangle(pbox, outline=(0, 255, 0), width=3)
                draw.text((pbox[0], max(0, pbox[1] - 16)), f"{label} ({result.confidence})", fill=(0, 255, 0))
            else:
                draw.text((12, 12), f"MISS: {label} - {result.reason}", fill=(255, 64, 64))

            self.debug_dir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^a-zA-Z0-9_\-]+", "_", label)[:40] or "vision"
            out = self.debug_dir / f"{int(time.time())}_{safe}.jpg"
            img.save(out, format="JPEG", quality=85)
        except Exception as e:
            logger.debug("Failed to save LLM vision debug image: %s", e)

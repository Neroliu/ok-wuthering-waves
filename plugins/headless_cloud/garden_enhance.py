"""Zero-invasion runtime hook enhancing ``GardenTask`` for headless cloud gaming.

Installed by ``plugins.headless_cloud.hooks.install_hooks`` without modifying
any file under ``src/``, keeping upstream ``ok-oldking/ok-wuthering-waves``
merges conflict-free and fully reversible via ``uninstall_hooks()``.

Enhancements:
- Prioritize ``garden_tip_close`` to dismiss glossary/tip modals immediately.
- Rank 3 card slots via OpenCV HSV header rarity (red/pink > gold > purple >
  blue > green) and click portrait-top safe zones to avoid text hyperlinks.
- Prioritize ``garden_shop_buy`` so runs buy relics before closing the shop.
- Trim redundant per-step sleeps for faster weekly clears (~12.5 min / run).
- On stage-clear settlement ("无尽" / "endless"), click ``a_garden_back`` to
  start a fresh run instead of wasting playtime in endless mode.
- Detect static stuck screens via frame-diff motion, recover via configured
  LLM vision fallback (respecting budget/cooldown) or safe dismiss/ESC, and
  enforce a 40-minute hard runtime guard.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable

import cv2
import numpy as np

logger = logging.getLogger("headless_cloud.garden_enhance")

MAX_RUN_SECONDS = 40 * 60
STUCK_STATIC_SECONDS = 15.0

# Top-bar speed multiplier pill ("× 1.0" -> max speed) in normalized 16:9 coordinates
SPEED_ROI: tuple[float, float, float, float] = (0.625, 0.030, 0.710, 0.095)
SPEED_CLICK: tuple[float, float] = (0.668, 0.060)
_SPEED_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)")

# 3 card slots normalized (16:9) portrait/header safe click centers (avoiding text hyperlinks)
CARD_SAFE_CENTERS: tuple[tuple[float, float], ...] = (
    (0.270, 0.300),
    (0.500, 0.300),
    (0.730, 0.300),
)
CARD_HEADER_ROIS: tuple[tuple[float, float, float, float], ...] = (
    (0.172, 0.195, 0.370, 0.265),
    (0.402, 0.195, 0.600, 0.265),
    (0.632, 0.195, 0.830, 0.265),
)

ENHANCED_PRIORITY_FEATURES: list[str] = [
    "garden_tip_close",
    "garden_get_skip",
    "garden_not_interested_confirm",
    "garden_shop_buy",
]


def _compute_frame_motion(task_obj: Any, prev_small_gray: np.ndarray | None) -> tuple[float, np.ndarray | None]:
    """Compute downsampled frame diff (0..1) to detect static stuck screens."""
    frame = getattr(task_obj, "frame", None)
    if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
        return 1.0, prev_small_gray
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    small = cv2.resize(gray, (160, 90), interpolation=cv2.INTER_AREA).astype(np.float32) * (1.0 / 255.0)
    if prev_small_gray is None:
        return 1.0, small
    diff = float(np.abs(small - prev_small_gray).mean())
    return diff, small


def _score_cards_rarity(frame: Any) -> list[tuple[int, float, str]]:
    """Score 3 card slots by header rarity color (red/pink > gold > purple > blue > green)."""
    if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
        return [(1, 0.0, "default")]
    h, w = frame.shape[:2]
    results: list[tuple[int, float, str]] = []
    for idx, (rx1, ry1, rx2, ry2) in enumerate(CARD_HEADER_ROIS):
        x1, y1 = max(0, int(rx1 * w)), max(0, int(ry1 * h))
        x2, y2 = min(w, int(rx2 * w)), min(h, int(ry2 * h))
        patch = frame[y1:y2, x1:x2]
        if patch.size == 0:
            results.append((idx, 0.0, "empty"))
            continue
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        hue = hsv[:, :, 0].astype(np.float32) * 2.0  # 0..360 deg
        sat = hsv[:, :, 1].astype(np.float32) / 255.0
        val = hsv[:, :, 2].astype(np.float32) / 255.0
        colored = (sat > 0.22) & (val > 0.35)
        r_red = float((colored & ((hue < 18) | (hue > 315))).mean())
        r_gold = float((colored & (hue >= 18) & (hue < 55)).mean())
        r_purple = float((colored & (hue >= 255) & (hue <= 315)).mean())
        r_blue = float((colored & (hue >= 185) & (hue < 255)).mean())
        r_green = float((colored & (hue >= 75) & (hue < 175)).mean())
        score = r_red * 5.0 + r_gold * 4.0 + r_purple * 3.0 + r_blue * 2.0 + r_green * 1.0
        best_tier = max(
            [("red", r_red), ("gold", r_gold), ("purple", r_purple), ("blue", r_blue), ("green", r_green)],
            key=lambda x: x[1],
        )[0]
        results.append((idx, score, best_tier))
    results.sort(key=lambda x: x[1], reverse=True)
    return results


def _read_speed_multiplier(task_obj: Any) -> float | None:
    """OCR the top-bar speed pill (e.g. '× 1.0', '× 2.0') and return its float value."""
    try:
        texts = task_obj.ocr(*SPEED_ROI)
    except Exception:
        return None
    joined = " ".join(str(getattr(box, "name", box)) for box in (texts or []))
    match = _SPEED_NUM_RE.search(joined)
    if not match:
        return None
    try:
        val = float(match.group(1))
        return val if 0.5 <= val <= 10.0 else None
    except ValueError:
        return None


def _ensure_max_speed(task_obj: Any) -> bool:
    """Click the garden speed pill until the highest available multiplier is active.

    Automatically handles any tier table (e.g. 1.0->1.5->2.0 or 1.0->2.0->3.0)
    by stepping up while the OCR value increases and stepping back up if a click
    wraps around to 1.0. Returns True once speed has been verified/maximized.
    """
    cur = _read_speed_multiplier(task_obj)
    if cur is None:
        return False
    best = cur
    steps_to_best = 0
    for step in range(1, 5):
        task_obj.click(*SPEED_CLICK, after_sleep=0.28)
        nxt = _read_speed_multiplier(task_obj)
        if nxt is None:
            break
        if nxt > best + 0.05:
            best = nxt
            steps_to_best = step
            continue
        if nxt < best - 0.05:
            # Wrapped around to lower tier (e.g. 1.0): click back up to best
            for _ in range(4):
                if nxt is not None and abs(nxt - best) < 0.05:
                    break
                task_obj.click(*SPEED_CLICK, after_sleep=0.28)
                nxt = _read_speed_multiplier(task_obj)
            break
        # Unchanged value -> already at max or non-interactive
        break
    task_obj.log_info(f"GardenTask speed maximized: {cur:.1f}x -> {best:.1f}x (steps={steps_to_best})")
    return True


def _try_stuck_recovery(
    task_obj: Any,
    attempt: int,
    llm_vision_getter: Callable[[], Any] | None,
) -> None:
    """Attempt to recover from an unknown static screen (glossary/popup/overlay)."""
    task_obj.log_info(f"GardenTask static screen detected (attempt={attempt}), attempting recovery")
    vision = llm_vision_getter() if callable(llm_vision_getter) else None
    frame = getattr(task_obj, "frame", None)
    if vision is not None and frame is not None:
        try:
            if vision.try_consume_fallback_budget():
                res = vision.locate_by_prompt(
                    "请定位当前界面中可以关闭弹窗、跳过、确认、继续或进入下一步的主要按钮（避免点击文字超链接）",
                    frame,
                    label="garden_stuck_recovery",
                )
                min_conf = max(0.65, float(getattr(vision, "min_confidence", 0.7) or 0.7))
                if res.found and res.box is not None and (res.confidence or 0.0) >= min_conf:
                    x1, y1, x2, y2 = res.box
                    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
                    task_obj.log_info(f"GardenTask LLM recovery click ({cx:.3f}, {cy:.3f}): {res.reason}")
                    task_obj.click(cx, cy, after_sleep=0.5)
                    return
        except Exception as e:
            logger.debug("GardenTask LLM recovery skipped: %s", e)

    # Fallback: close glossary/tip modal at top-right safe zone or press ESC
    if attempt % 2 == 1:
        task_obj.click(0.818, 0.215, after_sleep=0.3)
    else:
        task_obj.send_key("esc", after_sleep=0.4)


def install_garden_task_hook(
    patch_fn: Callable[[Any, str, Any], None],
    *,
    llm_vision_getter: Callable[[], Any] | None = None,
) -> bool:
    """Install reversible runtime hooks on ``src.task.GardenTask.GardenTask``."""
    from src.task.GardenTask import GardenTask
    from src.task.WWOneTimeTask import WWOneTimeTask

    def _enhanced_open_garden_weekly_page(self_task: Any) -> None:
        self_task.openF2Book("gray_book_quest")
        self_task.sleep(0.6)
        self_task.click(0.343, 0.129, after_sleep=0.7)
        self_task.click(0.927, 0.893, after_sleep=2.0)
        self_task.click(0.927, 0.893, after_sleep=1.2)

    def _enhanced_choose_first_blessing(self_task: Any) -> None:
        self_task.click(965 / 1920, 860 / 1080, after_sleep=1.0)
        self_task.click(700 / 1920, 666 / 1080, after_sleep=1.0)
        self_task.click(1600 / 1920, 900 / 1080, after_sleep=1.0)

    def _enhanced_run(self_task: Any) -> None:
        # Ensure enhanced priority order on this instance without modifying src/
        self_task.garden_priority_features = list(ENHANCED_PRIORITY_FEATURES)

        WWOneTimeTask.run(self_task)
        self_task.ensure_main()
        self_task.open_garden_weekly_page()
        if self_task.is_weekly_garden_completed():
            self_task.log_info(self_task.tr("Garden task completed; limit reached"), notify=True)
            return
        self_task.click(0.246, 0.486, after_sleep=0.6)

        t_start = time.monotonic()
        unknown_since: float | None = None
        stuck_attempts = 0
        prev_small_gray: np.ndarray | None = None
        speed_maximized = False

        while True:
            now = time.monotonic()
            if (now - t_start) >= MAX_RUN_SECONDS:
                self_task.log_error(
                    f"GardenTask reached max runtime guard ({MAX_RUN_SECONDS}s), stopping safely."
                )
                break

            self_task.sleep(0.08)
            target = self_task.find_best_garden_feature()
            if target:
                unknown_since = None
                stuck_attempts = 0
                self_task.info_set("current task", target.name)

                if target.name == "garden_tip_close":
                    self_task.log_info(f"dismiss garden_tip_close {target.confidence:.3f}")
                    self_task.click(target, after_sleep=0.25)
                    continue

                if target.name == "garden_get_skip":
                    self_task.sleep(0.35)
                    self_task.log_info(self_task.tr("click garden_get_confirm"))
                    if gold := self_task.find_one("garden_get_gold", horizontal_variance=0.9):
                        self_task.click(gold, after_sleep=0.35)
                    elif purple := self_task.find_one("garden_get_purple", horizontal_variance=0.9):
                        self_task.click(purple, after_sleep=0.35)
                    else:
                        ranked = _score_cards_rarity(getattr(self_task, "frame", None))
                        best_idx, best_score, tier = ranked[0]
                        cx, cy = CARD_SAFE_CENTERS[best_idx]
                        self_task.log_info(f"pick card slot={best_idx} tier={tier} score={best_score:.3f}")
                        self_task.click(cx, cy, after_sleep=0.30)
                    self_task.click(self_task.get_box_by_name("garden_get_confirm_gray"), after_sleep=0.40)
                    continue

                if target.name == "garden_not_interested":
                    not_interested = self_task.find_feature("garden_not_interested", vertical_variance=0.4)
                    self_task.click(not_interested[-1], after_sleep=0.35)
                    self_task.click(self_task.get_box_by_name("garden_not_interested_confirm"), after_sleep=0.45)
                    continue

                if target.name == "garden_shop_buy":
                    self_task.log_info(f"click garden_shop_buy {target.confidence:.3f}")
                    self_task.click(target, after_sleep=0.35)
                    continue

                if target.name == "garden_start_game":
                    speed_maximized = False
                    self_task._choose_first_blessing()

                if target.name == "garden_next_day" and not speed_maximized:
                    speed_maximized = _ensure_max_speed(self_task)

                self_task.log_info(
                    self_task.tr("click {name} {confidence:.3f}").format(
                        name=target.name, confidence=target.confidence
                    )
                )
                after = 0.25 if target.name in ("garden_next_day", "garden_confirm", "garden_shop_close") else 0.55
                self_task.click(target, after_sleep=after)
            else:
                garden_restart = self_task.find_one("a_garden_restart")
                garden_back = self_task.find_one("a_garden_back")
                if garden_restart and garden_back:
                    unknown_since = None
                    stuck_attempts = 0
                    self_task.sleep(1.2)
                    texts = self_task.ocr(0.373, 0.346, 0.859, 0.615)
                    self_task.log_info(self_task.tr("Garden finished: {texts}").format(texts=texts))
                    if self_task.is_garden_done(texts):
                        self_task.click(garden_back, after_sleep=0.8)
                        if self_task.wait_feature("garden_start_game", settle_time=0.6, time_out=5):
                            self_task.back(after_sleep=0.6)
                        if self_task.wait_book("gray_book_quest", time_out=30):
                            self_task.click(0.927, 0.893, after_sleep=1.5)
                            self_task.click(0.927, 0.893, after_sleep=0.8)
                        break
                    ocr_joined = " ".join(str(getattr(box, "name", box)) for box in texts)
                    if "无尽" in ocr_joined or "endless" in ocr_joined.lower():
                        self_task.log_info("Garden cleared (endless prompt detected); returning to lobby for a fresh run")
                        speed_maximized = False
                        self_task.click(garden_back, after_sleep=0.8)
                    else:
                        speed_maximized = False
                        self_task.click(garden_restart, after_sleep=0.6)
                    continue

                motion, prev_small_gray = _compute_frame_motion(self_task, prev_small_gray)
                if motion < 0.006:
                    if unknown_since is None:
                        unknown_since = now
                    elif (now - unknown_since) >= STUCK_STATIC_SECONDS:
                        stuck_attempts += 1
                        _try_stuck_recovery(self_task, stuck_attempts, llm_vision_getter)
                        unknown_since = time.monotonic()
                else:
                    unknown_since = None

                self_task.sleep(0.15)
        self_task.log_info(self_task.tr("Garden task completed; limit reached"), notify=True)

    patch_fn(GardenTask, "open_garden_weekly_page", _enhanced_open_garden_weekly_page)
    patch_fn(GardenTask, "_choose_first_blessing", _enhanced_choose_first_blessing)
    patch_fn(GardenTask, "run", _enhanced_run)
    return True

"""Zero-invasion runtime hook enhancing ``GardenTask`` for headless cloud gaming.

Installed by ``plugins.headless_cloud.hooks.install_hooks`` without modifying
any file under ``src/``, keeping upstream ``ok-oldking/ok-wuthering-waves``
merges conflict-free and fully reversible via ``uninstall_hooks()``.

Enhancements:
- Prioritize ``garden_tip_close`` to dismiss glossary/tip modals immediately.
- Rank 3 card slots via OpenCV HSV header rarity (red/pink > gold > purple >
  blue > green) before falling back to purple template matching, and click
  portrait-top safe zones to avoid text hyperlinks.
- Prioritize ``garden_shop_buy`` so runs buy relics before closing the shop,
  with consecutive unchanged-frame detection to exit cleanly when unaffordable.
- Maximize garden speed multiplier with cloud-RTT-safe OCR verification.
- On stage-clear settlement ("无尽" / "無盡" / "endless"), click ``a_garden_back``
  to start a fresh run instead of wasting playtime in endless mode.
- Detect Kuro Cloud DOM disconnect modals / web lobby drops and static stuck
  screens, recover via cloud reconnect, configured LLM vision fallback
  (rejecting degenerate boxes and respecting budget/cooldown), or safe
  dismiss/ESC, and enforce bounded stuck-recovery & 40-minute runtime guards.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable

logger = logging.getLogger("headless_cloud.garden_enhance")

MAX_RUN_SECONDS = 40 * 60
STUCK_STATIC_SECONDS = 15.0
MAX_STUCK_ATTEMPTS = 12
MAX_CONSECUTIVE_SHOP_BUY_UNCHANGED = 3
MAX_CLOUD_RECOVERIES = 3
CLOUD_HEALTH_CHECK_INTERVAL = 3.0
FRAME_SIMILAR_THRESHOLD = 0.006
CARD_RARITY_MIN_SCORE = 0.05
SPEED_CLICK_AFTER_SLEEP = 0.5

# Top-bar speed multiplier pill ("× 1.0" -> max speed) in normalized 16:9 coordinates
SPEED_ROI: tuple[float, float, float, float] = (0.625, 0.030, 0.710, 0.095)
SPEED_CLICK: tuple[float, float] = (0.668, 0.060)
_SPEED_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)")
_GARDEN_SCORE_TOKEN_RE = re.compile(r"^(?:0|[1-9][0-9]{0,3})(?:/[1-9][0-9]{0,4})?$")
GARDEN_OCR_MIN_CONFIDENCE = 0.70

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

_FALLBACK_UNRECOVERABLE_ERROR_NAMES = frozenset(
    {
        "TaskDisabledException",
        "FinishedException",
        "ServerMaintenanceError",
        "CharDeadException",
        "CharRevivedException",
    }
)


def _is_unrecoverable_error(err: BaseException) -> bool:
    """Return True for task-control / fatal errors that must never be swallowed."""
    if isinstance(err, (KeyboardInterrupt, SystemExit)):
        return True
    try:
        from plugins.headless_cloud.hooks import _is_unrecoverable_task_error

        if _is_unrecoverable_task_error(err):
            return True
    except Exception:
        pass
    return type(err).__name__ in _FALLBACK_UNRECOVERABLE_ERROR_NAMES


def _import_cv2_np() -> tuple[Any, Any] | tuple[None, None]:
    """Lazily import cv2 and numpy so stdlib-only imports and unit tests never fail."""
    try:
        import cv2
        import numpy as np

        return cv2, np
    except Exception:
        return None, None


def _frame_to_sig(frame: Any) -> Any:
    """Convert a frame into a compact comparable signature (downsampled gray or raw bytes)."""
    if frame is None:
        return None
    cv2, np = _import_cv2_np()
    if cv2 is not None and np is not None and isinstance(frame, np.ndarray):
        if frame.size == 0:
            return None
        if frame.ndim == 2:
            gray = frame
        elif frame.ndim == 3 and frame.shape[2] == 3:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        elif frame.ndim == 3 and frame.shape[2] == 4:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGRA2GRAY)
        elif frame.ndim == 3 and frame.shape[2] == 1:
            gray = frame[:, :, 0]
        else:
            return None
        return cv2.resize(gray, (160, 90), interpolation=cv2.INTER_AREA).astype(np.float32) * (1.0 / 255.0)

    if isinstance(frame, (bytes, bytearray)):
        return bytes(frame)
    if isinstance(frame, str):
        return frame
    tobytes_fn = getattr(frame, "tobytes", None)
    if callable(tobytes_fn):
        try:
            return tobytes_fn()
        except Exception:
            return None
    return None


def _frame_sigs_similar(sig_a: Any, sig_b: Any, threshold: float = FRAME_SIMILAR_THRESHOLD) -> bool:
    """Return True when two frame signatures are visually unchanged."""
    if sig_a is None or sig_b is None:
        return False
    if isinstance(sig_a, (bytes, str)) and isinstance(sig_b, (bytes, str)):
        return sig_a == sig_b
    _, np = _import_cv2_np()
    if (
        np is not None
        and isinstance(sig_a, np.ndarray)
        and isinstance(sig_b, np.ndarray)
        and sig_a.shape == sig_b.shape
    ):
        return float(np.abs(sig_a - sig_b).mean()) < threshold
    return False


def _frames_similar(frame_a: Any, frame_b: Any, threshold: float = FRAME_SIMILAR_THRESHOLD) -> bool:
    """Return True when two raw frames look visually identical (diff below threshold)."""
    if frame_a is None or frame_b is None:
        return False
    return _frame_sigs_similar(_frame_to_sig(frame_a), _frame_to_sig(frame_b), threshold=threshold)


def _compute_frame_motion(task_obj: Any, prev_small_gray: Any) -> tuple[float, Any]:
    """Compute downsampled frame diff (0..1) to detect static stuck screens."""
    frame = getattr(task_obj, "frame", None)
    sig = _frame_to_sig(frame)
    if sig is None:
        return 1.0, prev_small_gray
    if prev_small_gray is None:
        return 1.0, sig
    if isinstance(sig, (bytes, str)) and isinstance(prev_small_gray, (bytes, str)):
        return (0.0 if sig == prev_small_gray else 1.0), sig
    _, np = _import_cv2_np()
    if (
        np is not None
        and isinstance(sig, np.ndarray)
        and isinstance(prev_small_gray, np.ndarray)
        and sig.shape == prev_small_gray.shape
    ):
        diff = float(np.abs(sig - prev_small_gray).mean())
        return diff, sig
    return 1.0, sig


def _score_cards_rarity(frame: Any) -> list[tuple[int, float, str]]:
    """Score 3 card slots by header rarity color (red/pink > gold > purple > blue > green)."""
    if frame is None:
        return [(1, 0.0, "default")]
    cv2, np = _import_cv2_np()
    if cv2 is None or np is None or not isinstance(frame, np.ndarray) or frame.size == 0:
        return [(1, 0.0, "default")]
    if frame.ndim == 2:
        return [(1, 0.0, "default")]
    if frame.ndim != 3 or frame.shape[2] not in (3, 4):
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
        if patch.shape[2] == 4:
            patch = cv2.cvtColor(patch, cv2.COLOR_BGRA2BGR)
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
    except Exception as err:
        if _is_unrecoverable_error(err):
            raise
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
    wraps around to 1.0. Returns True only once speed has been verified/maximized.
    """
    cur = _read_speed_multiplier(task_obj)
    if cur is None:
        return False
    best = cur
    steps_to_best = 0
    nxt: float | None = None
    verified = False
    for step in range(1, 5):
        task_obj.click(*SPEED_CLICK, after_sleep=SPEED_CLICK_AFTER_SLEEP)
        nxt = _read_speed_multiplier(task_obj)
        if nxt is None:
            return False
        if nxt > best + 0.05:
            best = nxt
            steps_to_best = step
            continue
        if nxt < best - 0.05:
            # Wrapped around to lower tier (e.g. 1.0): click back up to best
            for _ in range(4):
                if nxt is not None and abs(nxt - best) < 0.05:
                    verified = True
                    break
                task_obj.click(*SPEED_CLICK, after_sleep=SPEED_CLICK_AFTER_SLEEP)
                nxt = _read_speed_multiplier(task_obj)
            if nxt is not None and abs(nxt - best) < 0.05:
                verified = True
            break
        # Unchanged value -> already at max or non-interactive
        verified = True
        break

    if not verified and nxt is not None and best > cur + 0.05:
        verified = True
    if not verified:
        return False
    task_obj.log_info(f"GardenTask speed maximized: {cur:.1f}x -> {best:.1f}x (steps={steps_to_best})")
    return True


def _check_cloud_disconnect_or_lobby(task_obj: Any) -> bool:
    """Check Kuro Cloud HTML DOM disconnect modals or unexpected web-lobby drop.

    Returns True when a cloud disconnect modal was dismissed or web lobby was detected
    (with ``task_obj.logged_in = False`` set so the caller can reconnect via ``ensure_main``).
    """
    is_browser = getattr(task_obj, "is_browser", None)
    if callable(is_browser):
        try:
            if not is_browser():
                return False
        except Exception as err:
            if _is_unrecoverable_error(err):
                raise
            return False

    from plugins.headless_cloud.hooks import _handle_cloud_dom_disconnect, _is_cloud_web_lobby

    if _handle_cloud_dom_disconnect(task_obj):
        return True
    if _is_cloud_web_lobby(task_obj):
        logger.warning(
            "GardenTask detected Kuro Cloud web lobby mid-run; resetting logged_in=False to re-enter game."
        )
        log_info = getattr(task_obj, "log_info", None)
        if callable(log_info):
            log_info("GardenTask cloud lobby detected mid-run; resetting logged_in to re-enter")
        try:
            task_obj.logged_in = False
        except Exception:
            pass
        return True
    return False


def _try_stuck_recovery(
    task_obj: Any,
    attempt: int,
    llm_vision_getter: Callable[[], Any] | None,
) -> str:
    """Attempt to recover from an unknown static screen (cloud error/glossary/popup/overlay)."""
    if _check_cloud_disconnect_or_lobby(task_obj):
        return "cloud_disconnect"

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
                    bw, bh = abs(x2 - x1), abs(y2 - y1)
                    if bw > 0.9 and bh > 0.9:
                        logger.info(
                            "GardenTask LLM recovery candidate rejected: degenerate full-screen box (%.3f,%.3f,%.3f,%.3f)",
                            x1,
                            y1,
                            x2,
                            y2,
                        )
                    else:
                        cx = max(0.0, min(1.0, (x1 + x2) / 2.0))
                        cy = max(0.0, min(1.0, (y1 + y2) / 2.0))
                        task_obj.log_info(f"GardenTask LLM recovery click ({cx:.3f}, {cy:.3f}): {res.reason}")
                        task_obj.click(cx, cy, after_sleep=0.5)
                        return "llm_click"
        except Exception as err:
            if _is_unrecoverable_error(err):
                raise
            logger.debug("GardenTask LLM recovery skipped: %s", err)

    # Fallback: close glossary/tip modal at top-right safe zone or focus + press ESC
    if attempt % 2 == 1:
        task_obj.click(0.818, 0.215, after_sleep=0.3)
        return "safe_click"

    try:
        from plugins.headless_cloud.hooks import _focus_cloud_game_surface

        _focus_cloud_game_surface(task_obj)
    except Exception as err:
        if _is_unrecoverable_error(err):
            raise
    task_obj.send_key("esc", after_sleep=0.4)
    return "esc"


def _box_confidence(box: Any) -> float | None:
    conf = getattr(box, "confidence", None)
    if conf is None or isinstance(conf, bool):
        return None
    try:
        return float(conf)
    except (TypeError, ValueError):
        return None


def _filter_garden_ocr_noise(
    garden_cls: Any,
    orig_garden_status: Callable[..., bool | None],
    texts: Any,
    *,
    guide: bool = False,
) -> bool | None:
    """Delegate to upstream ``GardenTask._garden_status``, tolerating low-confidence UI art noise.

    On crisp 1080p native WebRTC frames, PPOCRv6 occasionally detects tiny decorative UI ticks
    above the weekly points number (e.g. ``4_0.58``) or the micro-barcode under ``游历值``
    (e.g. ``470%128_0.57``, ``47052871484077_0.53``) inside ``(0.102, 0.793, 0.284, 0.956)``.
    Upstream ``_garden_status`` rejects any extra token, causing false ``Failed to read Check
    Weekly Garden`` errors even when ``[6000_1.00, 游历值_1.00]`` was read cleanly.
    """
    direct = orig_garden_status(texts, guide=guide)
    if direct is not None:
        return direct

    boxes = list(texts or ())
    if len(boxes) < 2:
        return None

    # Pass 1: drop low-confidence (< 0.70) OCR hallucinations while keeping text-only items.
    high_conf = [
        b for b in boxes
        if (c := _box_confidence(b)) is None or c >= GARDEN_OCR_MIN_CONFIDENCE
    ]
    if high_conf and len(high_conf) < len(boxes):
        filtered_res = orig_garden_status(high_conf, guide=guide)
        if filtered_res is not None:
            return filtered_res

    # Pass 2: locate a high-confidence (GARDEN_LABEL, value) pair satisfying upstream's
    # exact layout check:
    # - guide=True (weekly guide screen): stacked (score above GARDEN_LABEL) in same column.
    # - guide=False (settlement screen, e.g. Stage 12 clear): same-row (GARDEN_LABEL on left,
    #   '已达到上限' or 'N/6000' on right), ignoring extra stats above and endless-mode hint
    #   lines below ('通关后可以继续挑战无尽模式，阶段目标难度大幅提升' / '通关阶段12，可获得6000游历值').
    label_re = getattr(garden_cls, "GARDEN_LABEL", None)
    pair_matches = getattr(garden_cls, "_garden_pair_matches", None)
    if label_re is None or not callable(pair_matches):
        return None

    candidates = high_conf or boxes
    if guide:
        for idx, label_box in enumerate(candidates):
            label_text = str(getattr(label_box, "name", label_box)).strip().rstrip(" :：")
            if not label_re.fullmatch(label_text):
                continue
            label_conf = _box_confidence(label_box)
            if label_conf is not None and label_conf < GARDEN_OCR_MIN_CONFIDENCE:
                continue
            for jdx, score_box in enumerate(candidates):
                if jdx == idx:
                    continue
                score_text = str(getattr(score_box, "name", score_box)).strip().replace("／", "/")
                if not _GARDEN_SCORE_TOKEN_RE.fullmatch(score_text):
                    continue
                score_conf = _box_confidence(score_box)
                if score_conf is not None and score_conf < GARDEN_OCR_MIN_CONFIDENCE:
                    continue
                if pair_matches(score_box, label_box, stacked=True, wide=False):
                    pair_res = orig_garden_status([score_box, label_box], guide=True)
                    if pair_res is not None:
                        return pair_res
        return None

    # Settlement screen (guide=False): isolate the row starting with GARDEN_LABEL.
    for idx, label_box in enumerate(candidates):
        label_text = str(getattr(label_box, "name", label_box)).strip().rstrip(" :：")
        if not label_re.fullmatch(label_text):
            continue
        label_conf = _box_confidence(label_box)
        if label_conf is not None and label_conf < GARDEN_OCR_MIN_CONFIDENCE:
            continue

        if hasattr(label_box, "x") and hasattr(label_box, "y"):
            row_values = [
                b
                for jdx, b in enumerate(candidates)
                if jdx != idx
                and hasattr(b, "x")
                and hasattr(b, "y")
                and pair_matches(label_box, b, stacked=False, wide=True)
            ]
            row_values.sort(key=lambda b: float(getattr(b, "x", 0.0)))
            if row_values:
                row_res = orig_garden_status([label_box, *row_values], guide=False)
                if row_res is not None:
                    return row_res
                # Fallback to the nearest value box right of GARDEN_LABEL (e.g. '已达到上限')
                first_res = orig_garden_status([label_box, row_values[0]], guide=False)
                if first_res is not None:
                    return first_res
        else:
            # Text-only observations without layout boxes: try 1..3 tokens immediately after label
            for span in (1, 2, 3):
                slice_vals = candidates[idx + 1 : idx + 1 + span]
                if not slice_vals:
                    break
                row_res = orig_garden_status([label_box, *slice_vals], guide=False)
                if row_res is not None:
                    return row_res
    return None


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
        self_task.sleep(1.0)
        self_task.click(0.343, 0.129, after_sleep=1.0)
        self_task.click(0.927, 0.893, after_sleep=3.0)
        self_task.click(0.927, 0.893, after_sleep=2.0)

    def _enhanced_choose_first_blessing(self_task: Any) -> None:
        self_task.click(965 / 1920, 860 / 1080, after_sleep=1.0)
        self_task.click(700 / 1920, 666 / 1080, after_sleep=1.0)
        self_task.click(1600 / 1920, 900 / 1080, after_sleep=1.0)

    def _enhanced_run(self_task: Any) -> None:
        had_priority = hasattr(self_task, "garden_priority_features")
        orig_priority = list(getattr(self_task, "garden_priority_features", [])) if had_priority else None
        self_task.garden_priority_features = list(ENHANCED_PRIORITY_FEATURES)

        try:
            WWOneTimeTask.run(self_task)
            self_task.ensure_main()
            self_task.open_garden_weekly_page()
            if self_task.is_weekly_garden_completed():
                self_task.log_info(self_task.tr("Garden task completed; limit reached"), notify=True)
                return
            self_task.click(0.246, 0.486, after_sleep=1.0)

            t_start = time.monotonic()
            unknown_since: float | None = None
            stuck_attempts = 0
            prev_small_gray: Any = None
            speed_maximized = False
            shop_buy_unchanged = 0
            shop_buy_cooldown_sig: Any = None
            shop_close_fallback_clicks = 0
            cloud_recoveries = 0
            last_cloud_check = t_start - CLOUD_HEALTH_CHECK_INTERVAL

            def _recover_from_cloud_disconnect() -> bool:
                """Re-enter game and weekly garden after cloud disconnect/lobby drop.

                Returns True if weekly garden is already completed so the caller should finish.
                """
                nonlocal cloud_recoveries, unknown_since, stuck_attempts, prev_small_gray
                nonlocal speed_maximized, shop_buy_unchanged, shop_buy_cooldown_sig, shop_close_fallback_clicks
                cloud_recoveries += 1
                if cloud_recoveries > MAX_CLOUD_RECOVERIES:
                    msg = f"Garden task cloud disconnect recovery limit reached ({MAX_CLOUD_RECOVERIES})"
                    self_task.log_error(msg)
                    raise RuntimeError(msg)
                self_task.log_info(
                    f"GardenTask recovering from cloud disconnect ({cloud_recoveries}/{MAX_CLOUD_RECOVERIES})"
                )
                self_task.ensure_main()
                self_task.open_garden_weekly_page()
                if self_task.is_weekly_garden_completed():
                    self_task.log_info(self_task.tr("Garden task completed; limit reached"), notify=True)
                    return True
                self_task.click(0.246, 0.486, after_sleep=1.0)
                unknown_since = None
                stuck_attempts = 0
                prev_small_gray = None
                speed_maximized = False
                shop_buy_unchanged = 0
                shop_buy_cooldown_sig = None
                shop_close_fallback_clicks = 0
                return False

            while True:
                now = time.monotonic()
                if (now - t_start) >= MAX_RUN_SECONDS:
                    msg = f"Garden task timed out after {MAX_RUN_SECONDS}s"
                    self_task.log_error(msg)
                    raise TimeoutError(msg)

                if (now - last_cloud_check) >= CLOUD_HEALTH_CHECK_INTERVAL:
                    last_cloud_check = now
                    if _check_cloud_disconnect_or_lobby(self_task):
                        if _recover_from_cloud_disconnect():
                            return
                        continue

                self_task.sleep(0.08)
                target = self_task.find_best_garden_feature()
                if target:
                    if target.name == "garden_shop_buy":
                        cur_sig = _frame_to_sig(getattr(self_task, "frame", None))
                        if shop_buy_cooldown_sig is not None:
                            if _frame_sigs_similar(cur_sig, shop_buy_cooldown_sig):
                                shop_close = self_task.find_one("garden_shop_close")
                                if shop_close is not None and shop_close_fallback_clicks < 2:
                                    shop_close_fallback_clicks += 1
                                    self_task.log_info("garden_shop_buy on cooldown (unchanged); clicking garden_shop_close")
                                    self_task.click(shop_close, after_sleep=0.40)
                                    continue
                                # Shop still unchanged and close unavailable/ineffective: fall through to stuck recovery
                                target = None
                            else:
                                shop_buy_cooldown_sig = None
                                shop_close_fallback_clicks = 0
                                shop_buy_unchanged = 0

                    if target is not None:
                        if target.name != "garden_shop_buy":
                            unknown_since = None
                            stuck_attempts = 0
                            shop_buy_unchanged = 0
                            if shop_buy_cooldown_sig is not None:
                                cur_sig = _frame_to_sig(getattr(self_task, "frame", None))
                                if not _frame_sigs_similar(cur_sig, shop_buy_cooldown_sig):
                                    shop_buy_cooldown_sig = None
                                    shop_close_fallback_clicks = 0
                        self_task.info_set("current task", target.name)

                        if target.name == "garden_tip_close":
                            self_task.log_info(f"dismiss garden_tip_close {target.confidence:.3f}")
                            self_task.click(target, after_sleep=0.25)
                            continue

                        if target.name == "garden_get_skip":
                            self_task.sleep(0.35)
                            self_task.log_info(self_task.tr("click garden_get_confirm"))
                            ranked = _score_cards_rarity(getattr(self_task, "frame", None))
                            best_idx, best_score, tier = ranked[0]
                            if best_score >= CARD_RARITY_MIN_SCORE and tier in ("red", "gold"):
                                cx, cy = CARD_SAFE_CENTERS[best_idx]
                                self_task.log_info(f"pick card slot={best_idx} tier={tier} score={best_score:.3f}")
                                self_task.click(cx, cy, after_sleep=0.35)
                            elif gold := self_task.find_one("garden_get_gold", horizontal_variance=0.9):
                                self_task.click(gold, after_sleep=0.35)
                            elif purple := self_task.find_one("garden_get_purple", horizontal_variance=0.9):
                                self_task.click(purple, after_sleep=0.35)
                            else:
                                cx, cy = CARD_SAFE_CENTERS[best_idx]
                                self_task.log_info(f"pick card slot={best_idx} tier={tier} score={best_score:.3f}")
                                self_task.click(cx, cy, after_sleep=0.30)
                            self_task.click(self_task.get_box_by_name("garden_get_confirm_gray"), after_sleep=0.40)
                            continue

                        if target.name == "garden_not_interested":
                            not_interested = self_task.find_feature("garden_not_interested", vertical_variance=0.4)
                            self_task.click(not_interested[-1] if not_interested else target, after_sleep=0.35)
                            self_task.click(self_task.get_box_by_name("garden_not_interested_confirm"), after_sleep=0.45)
                            continue

                        if target.name == "garden_shop_buy":
                            before_frame = getattr(self_task, "frame", None)
                            before_sig = _frame_to_sig(before_frame)
                            self_task.log_info(f"click garden_shop_buy {target.confidence:.3f}")
                            self_task.click(target, after_sleep=0.35)
                            after_frame = getattr(self_task, "frame", None)
                            after_sig = _frame_to_sig(after_frame)
                            if _frame_sigs_similar(before_sig, after_sig):
                                shop_buy_unchanged += 1
                                if shop_buy_unchanged >= MAX_CONSECUTIVE_SHOP_BUY_UNCHANGED:
                                    self_task.log_info(
                                        f"garden_shop_buy unchanged for {shop_buy_unchanged} consecutive clicks; "
                                        "closing shop"
                                    )
                                    shop_buy_unchanged = 0
                                    shop_buy_cooldown_sig = after_sig
                                    shop_close_fallback_clicks = 0
                                    shop_close = self_task.find_one("garden_shop_close")
                                    if shop_close is not None:
                                        self_task.click(shop_close, after_sleep=0.40)
                            else:
                                shop_buy_unchanged = 0
                                shop_buy_cooldown_sig = None
                                shop_close_fallback_clicks = 0
                                unknown_since = None
                                stuck_attempts = 0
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
                        after = (
                            0.25
                            if target.name in ("garden_next_day", "garden_confirm", "garden_shop_close")
                            else 0.55
                        )
                        self_task.click(target, after_sleep=after)
                        continue

                garden_restart = self_task.find_one("a_garden_restart")
                garden_back = self_task.find_one("a_garden_back")
                if garden_restart and garden_back:
                    unknown_since = None
                    stuck_attempts = 0
                    shop_buy_unchanged = 0
                    shop_buy_cooldown_sig = None
                    shop_close_fallback_clicks = 0
                    # Safe settlement sleep matching upstream (prevents premature OCR before fade-in)
                    self_task.sleep(2.0)
                    texts = self_task.ocr(0.373, 0.346, 0.859, 0.615)
                    self_task.log_info(self_task.tr("Garden finished: {texts}").format(texts=texts))
                    if self_task.is_garden_done(texts):
                        self_task.click(garden_back, after_sleep=1.0)
                        if self_task.wait_feature("garden_start_game", settle_time=0.8, time_out=5):
                            self_task.back(after_sleep=0.8)
                        if self_task.wait_book("gray_book_quest", time_out=30):
                            self_task.click(0.927, 0.893, after_sleep=2.0)
                            self_task.click(0.927, 0.893, after_sleep=1.0)
                        break
                    ocr_joined = " ".join(str(getattr(box, "name", box)) for box in (texts or []))
                    if "无尽" in ocr_joined or "無盡" in ocr_joined or "endless" in ocr_joined.lower():
                        self_task.log_info("Garden cleared (endless prompt detected); returning to lobby for a fresh run")
                        speed_maximized = False
                        self_task.click(garden_back, after_sleep=1.0)
                    else:
                        speed_maximized = False
                        self_task.click(garden_restart, after_sleep=1.0)
                    continue

                motion, prev_small_gray = _compute_frame_motion(self_task, prev_small_gray)
                if motion < FRAME_SIMILAR_THRESHOLD:
                    if unknown_since is None:
                        unknown_since = now
                    elif (now - unknown_since) >= STUCK_STATIC_SECONDS:
                        if stuck_attempts >= MAX_STUCK_ATTEMPTS:
                            msg = "Garden task stuck recovery limit reached"
                            self_task.log_error(f"{msg} ({stuck_attempts}/{MAX_STUCK_ATTEMPTS})")
                            raise RuntimeError(msg)
                        stuck_attempts += 1
                        outcome = _try_stuck_recovery(self_task, stuck_attempts, llm_vision_getter)
                        if outcome == "cloud_disconnect":
                            if _recover_from_cloud_disconnect():
                                return
                            continue
                        unknown_since = time.monotonic()
                else:
                    unknown_since = None

                self_task.sleep(0.15)
            self_task.log_info(self_task.tr("Garden task completed; limit reached"), notify=True)
        finally:
            if had_priority and orig_priority is not None:
                self_task.garden_priority_features = orig_priority
            elif not had_priority and hasattr(self_task, "garden_priority_features"):
                try:
                    delattr(self_task, "garden_priority_features")
                except Exception:
                    pass

    orig_garden_status = getattr(GardenTask, "_garden_status", None)
    if callable(orig_garden_status):
        def _enhanced_garden_status(cls, texts, *, guide=False):
            return _filter_garden_ocr_noise(cls, orig_garden_status, texts, guide=guide)

        patch_fn(GardenTask, "_garden_status", classmethod(_enhanced_garden_status))

    patch_fn(GardenTask, "open_garden_weekly_page", _enhanced_open_garden_weekly_page)
    patch_fn(GardenTask, "_choose_first_blessing", _enhanced_choose_first_blessing)
    patch_fn(GardenTask, "run", _enhanced_run)
    return True

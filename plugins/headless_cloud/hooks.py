"""Reversible runtime hooks that wire the headless cloud plugin into ok-script & OK-WW.

Zero upstream files are modified. Hooks are only active when started through the
headless plugin entrypoint (``main_headless.py``) and can be cleanly uninstalled.
"""

from __future__ import annotations

import logging
import sys
import time
from typing import Any, Callable

from plugins.headless_cloud import ServerMaintenanceError
from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod

logger = logging.getLogger("headless_cloud.hooks")

_ORIGINALS: dict[tuple[Any, str], Any] = {}
_ACTIVE = False


def _patch(obj: Any, attr: str, replacement: Any) -> None:
    key = (obj, attr)
    if key not in _ORIGINALS:
        _ORIGINALS[key] = getattr(obj, attr)
    setattr(obj, attr, replacement)


def uninstall_hooks() -> None:
    """Restore every monkey-patched attribute to its exact original object."""
    global _ACTIVE
    for (obj, attr), orig in list(_ORIGINALS.items()):
        try:
            setattr(obj, attr, orig)
        except Exception:
            pass
    _ORIGINALS.clear()
    _ACTIVE = False
    logger.debug("Uninstalled headless cloud runtime hooks.")


def are_hooks_installed() -> bool:
    return _ACTIVE


def install_hooks(
    *,
    maintenance_checker: Callable[[list[Any], Any], str | None] | None = None,
    on_maintenance: Callable[[ServerMaintenanceError], None] | None = None,
    llm_vision_getter: Callable[[], Any] | None = None,
    on_browser_created: Callable[[HeadlessBrowserCaptureMethod], None] | None = None,
    browser_exit_event: Any = None,
) -> dict[str, bool]:
    """Install all zero-invasion runtime hooks into ok-script and ok-wuthering-waves."""
    global _ACTIVE
    installed: dict[str, bool] = {}

    # 1. Linux process mutex & shortcut hooks in ok-script
    if sys.platform != "win32":
        try:
            import ok.util.process as ok_process
            from plugins.headless_cloud.win32_compat import posix_check_mutex

            _patch(ok_process, "check_mutex", posix_check_mutex)
            installed["posix_mutex"] = True
        except Exception as e:
            logger.debug("Skipping ok.util.process hook: %s", e)
            installed["posix_mutex"] = False

        try:
            import ok.util.shortcut as ok_shortcut

            _patch(ok_shortcut, "create_app_shortcut", lambda *a, **kw: None)
            installed["shortcut_noop"] = True
        except Exception as e:
            logger.debug("Skipping ok.util.shortcut hook: %s", e)
            installed["shortcut_noop"] = False

        # Guard ok.core.screenshot against None from find_first_existing_file when no Windows font exists
        try:
            import ok.core.screenshot as ok_screenshot

            orig_find_font = getattr(ok_screenshot, "find_first_existing_file", None)
            if callable(orig_find_font):
                def _safe_find_first_existing_file(filenames: Any, directory: Any) -> str:
                    found = orig_find_font(filenames, directory)
                    return str(found) if found else ""

                _patch(ok_screenshot, "find_first_existing_file", _safe_find_first_existing_file)
                installed["screenshot_font_guard"] = True
        except Exception as e:
            logger.debug("Skipping ok.core.screenshot font guard: %s", e)
            installed["screenshot_font_guard"] = False

    # 2. DeviceManager headless browser registration & instantiation
    try:
        from ok.device.DeviceManager import DeviceManager
        from ok.device.interaction import BrowserInteraction

        orig_do_start = DeviceManager.do_start

        def _headless_update_browser_device(self_dm: Any) -> None:
            if not self_dm.browser_config:
                return
            width, height = self_dm.browser_config.get("resolution", (1920, 1080))
            nick = self_dm.browser_config.get("nick", "云游戏 (Headless)")
            connected = False
            if isinstance(self_dm.capture_method, HeadlessBrowserCaptureMethod):
                connected = self_dm.capture_method.connected()
            self_dm.device_dict["browser"] = {
                "address": self_dm.browser_config.get("url"),
                "imei": "browser",
                "device": "browser",
                "nick": nick,
                "width": width,
                "height": height,
                "connected": connected,
                "resolution": f"{width}x{height}",
            }

        def _headless_do_start(self_dm: Any, notify: bool = True) -> Any:
            preferred = self_dm.get_preferred_device()
            if preferred is None and "browser" in self_dm.device_dict:
                self_dm.config["preferred"] = "browser"
                preferred = self_dm.device_dict["browser"]

            if preferred and preferred.get("device") == "browser":
                if not isinstance(self_dm.capture_method, HeadlessBrowserCaptureMethod):
                    if self_dm.capture_method is not None:
                        try:
                            self_dm.capture_method.close()
                        except Exception:
                            pass
                    capture = HeadlessBrowserCaptureMethod(
                        self_dm.browser_config,
                        browser_exit_event if browser_exit_event is not None else self_dm.exit_event,
                        global_config=self_dm.global_config,
                    )
                    self_dm.capture_method = capture
                    if on_browser_created is not None:
                        on_browser_created(capture)
                if not isinstance(self_dm.interaction, BrowserInteraction):
                    self_dm.interaction = BrowserInteraction(self_dm.capture_method)
                if not self_dm.capture_method.connected():
                    self_dm.capture_method.start_browser()
                preferred["connected"] = self_dm.capture_method.connected()
                if notify:
                    try:
                        from ok.core.events import communicate

                        communicate.adb_devices.emit(True)
                    except Exception:
                        pass
                return None
            return orig_do_start(self_dm, notify=notify)

        _patch(DeviceManager, "update_browser_device", _headless_update_browser_device)
        _patch(DeviceManager, "do_start", _headless_do_start)
        installed["device_manager"] = True
    except Exception as e:
        logger.debug("Skipping DeviceManager hook: %s", e)
        installed["device_manager"] = False

    # 2b. StartController.check_device_error: auto-start HeadlessBrowserCaptureMethod like BrowserCaptureMethod
    try:
        from ok.core.start_controller import StartController

        orig_check_device_error = StartController.check_device_error

        def _headless_check_device_error(self_sc: Any) -> Any:
            from ok import og

            cm = getattr(getattr(og, "device_manager", None), "capture_method", None)
            if isinstance(cm, HeadlessBrowserCaptureMethod) and not cm.connected():
                cm.start_browser()
            return orig_check_device_error(self_sc)

        _patch(StartController, "check_device_error", _headless_check_device_error)
        installed["start_controller"] = True
    except Exception as e:
        logger.debug("Skipping StartController hook: %s", e)
        installed["start_controller"] = False

    # 3. CombatCheck.ensure_levitator guard: never hijack host mouse cursor in browser mode
    try:
        from src.combat.CombatCheck import CombatCheck

        orig_ensure_levitator = CombatCheck.ensure_levitator

        def _browser_safe_ensure_levitator(self_cc: Any, *args: Any, **kwargs: Any) -> Any:
            if callable(getattr(self_cc, "is_browser", None)) and self_cc.is_browser():
                # Temporarily wrap win32api cursor ops inside CombatCheck module so host cursor stays untouched
                import src.combat.CombatCheck as cc_mod

                real_win32 = getattr(cc_mod, "win32api", None)
                if real_win32 is not None:

                    class _CursorNoOp:
                        def __getattr__(self, name: str) -> Any:
                            if name == "GetCursorPos":
                                return lambda: (0, 0)
                            if name == "SetCursorPos":
                                return lambda _pos: None
                            return getattr(real_win32, name)

                    cc_mod.win32api = _CursorNoOp()
                    try:
                        return orig_ensure_levitator(self_cc, *args, **kwargs)
                    finally:
                        cc_mod.win32api = real_win32
            return orig_ensure_levitator(self_cc, *args, **kwargs)

        _patch(CombatCheck, "ensure_levitator", _browser_safe_ensure_levitator)
        installed["combat_check"] = True
    except Exception as e:
        logger.debug("Skipping CombatCheck hook: %s", e)
        installed["combat_check"] = False

    # 4. BaseWWTask.wait_login in-game maintenance OCR detection hook
    if maintenance_checker is not None:
        try:
            from src.task.BaseWWTask import BaseWWTask

            orig_wait_login = BaseWWTask.wait_login

            def _maintenance_aware_wait_login(self_task: Any, *args: Any, **kwargs: Any) -> Any:
                result = orig_wait_login(self_task, *args, **kwargs)
                if not result and getattr(self_task, "is_browser", lambda: False)():
                    try:
                        texts = self_task.ocr(log=False) or []
                        matched = maintenance_checker(texts, self_task)
                        if matched:
                            err = ServerMaintenanceError(
                                "检测到鸣潮游戏服务器正在维护",
                                detail=matched,
                            )
                            if on_maintenance is not None:
                                try:
                                    on_maintenance(err)
                                except Exception as cb_err:
                                    logger.warning("on_maintenance callback error: %s", cb_err)
                            raise err
                    except ServerMaintenanceError:
                        raise
                    except Exception as err:
                        logger.debug("Maintenance OCR check skipped: %s", err)
                return result

            _patch(BaseWWTask, "wait_login", _maintenance_aware_wait_login)
            installed["maintenance_wait_login"] = True
        except Exception as e:
            logger.debug("Skipping BaseWWTask.wait_login hook: %s", e)
            installed["maintenance_wait_login"] = False

    # 5. Optional rate-limited LLM Vision fallback on FindFeature.wait_feature timeout
    if llm_vision_getter is not None:
        try:
            from ok.feature.Box import Box
            from ok.task.task import FindFeature

            orig_wait_feature = FindFeature.wait_feature

            def _llm_enhanced_wait_feature(
                self_ff: Any,
                feature: Any,
                horizontal_variance: float = 0,
                vertical_variance: float = 0,
                threshold: float = 0,
                time_out: float = 0,
                pre_action: Any = None,
                post_action: Any = None,
                use_gray_scale: bool = False,
                box: Any = None,
                raise_if_not_found: bool = False,
                canny_lower: int = 0,
                canny_higher: int = 0,
                settle_time: float = -1,
                frame_processor: Any = None,
                target_height: int = 0,
            ) -> Any:
                # First run native template matching without raising so we can offer LLM fallback once
                found = orig_wait_feature(
                    self_ff,
                    feature,
                    horizontal_variance=horizontal_variance,
                    vertical_variance=vertical_variance,
                    threshold=threshold,
                    time_out=time_out,
                    pre_action=pre_action,
                    post_action=post_action,
                    use_gray_scale=use_gray_scale,
                    box=box,
                    raise_if_not_found=False,
                    canny_lower=canny_lower,
                    canny_higher=canny_higher,
                    settle_time=settle_time,
                    frame_processor=frame_processor,
                    target_height=target_height,
                )
                if found is not None:
                    return found

                vision = llm_vision_getter()
                if (
                    vision is not None
                    and isinstance(feature, str)
                    and time_out >= 1.0
                    and vision.try_consume_fallback_budget()
                ):
                    fallback_box = _try_llm_locate_feature(self_ff, vision, feature, Box)
                    if fallback_box is not None:
                        return fallback_box

                if raise_if_not_found:
                    from ok.task.exceptions import CannotFindException

                    raise CannotFindException(f"Cannot find feature: {feature}")
                return None

            _patch(FindFeature, "wait_feature", _llm_enhanced_wait_feature)
            installed["llm_wait_feature"] = True
        except Exception as e:
            logger.debug("Skipping FindFeature.wait_feature hook: %s", e)
            installed["llm_wait_feature"] = False

    _ACTIVE = True
    logger.info("Installed headless cloud runtime hooks: %s", installed)
    return installed


def _try_llm_locate_feature(task_obj: Any, vision: Any, feature_name: str, box_cls: Any) -> Any:
    """Attempt a single multimodal LLM template lookup when native matching times out."""
    try:
        frame = getattr(getattr(task_obj, "executor", None), "frame", None)
        if frame is None:
            return None
        feat = task_obj.get_feature_by_name(feature_name)
        template_mat = getattr(feat, "mat", None)
        if template_mat is None:
            return None
        res = vision.locate(template_mat, frame, description=f"UI element '{feature_name}'", label=feature_name)
        if not res.found or res.box is None:
            return None
        if res.confidence is not None and res.confidence < vision.min_confidence:
            logger.info(
                "LLM vision candidate for '%s' rejected: confidence %.2f < %.2f",
                feature_name,
                res.confidence,
                vision.min_confidence,
            )
            return None
        h, w = frame.shape[:2]
        pbox = res.to_pixel_box(w, h)
        if pbox is None:
            return None
        x1, y1, x2, y2 = pbox
        logger.info(
            "LLM vision fallback matched '%s' at (%d,%d,%d,%d) conf=%s reason=%s",
            feature_name,
            x1,
            y1,
            x2,
            y2,
            res.confidence,
            res.reason,
        )
        return box_cls(x1, y1, x2 - x1, y2 - y1, confidence=res.confidence or 0.8, name=feature_name)
    except Exception as e:
        logger.debug("LLM vision fallback for '%s' failed: %s", feature_name, e)
        return None

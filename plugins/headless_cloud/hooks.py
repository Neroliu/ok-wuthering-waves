"""Reversible runtime hooks that wire the headless cloud plugin into ok-script & OK-WW.

Zero upstream files are modified. Hooks are only active when started through the
headless plugin entrypoint (``main_headless.py``) and can be cleanly uninstalled.
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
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
    logs_dir: str | Path | None = None,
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

    # 1b. Redirect ok.util.logger.get_relative_path('logs' / 'logs/*') into configured logs_dir
    if logs_dir is not None:
        try:
            import ok.util.logger as ok_logger_mod

            orig_get_rel = getattr(ok_logger_mod, "get_relative_path", None)
            if callable(orig_get_rel):
                resolved_logs_dir = Path(logs_dir).resolve()

                def _redirected_logger_path(*parts: Any) -> str:
                    joined = "/".join(
                        str(p).replace("\\", "/").strip("/") for p in parts if p is not None and str(p)
                    )
                    if joined == "logs":
                        resolved_logs_dir.mkdir(parents=True, exist_ok=True)
                        return str(resolved_logs_dir)
                    if joined.startswith("logs/"):
                        target = resolved_logs_dir / joined[len("logs/"):]
                        target.parent.mkdir(parents=True, exist_ok=True)
                        return str(target)
                    return orig_get_rel(*parts)

                _patch(ok_logger_mod, "get_relative_path", _redirected_logger_path)
                installed["logger_logs_dir"] = True
        except Exception as e:
            logger.debug("Skipping ok.util.logger path hook: %s", e)
            installed["logger_logs_dir"] = False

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

            orig_wait_login = _ORIGINALS.get((BaseWWTask, "wait_login"), BaseWWTask.wait_login)

            def _maintenance_aware_wait_login(self_task: Any, *args: Any, **kwargs: Any) -> Any:
                result = orig_wait_login(self_task, *args, **kwargs)
                # Mirror upstream wait_login(): skip expensive full-screen maintenance OCR once logged in,
                # otherwise every in-game is_main() ESC iteration wastes ~2-3s on CPU OCR and can starve
                # short ensure_main(time_out=10) calls (e.g. DailyTask.claim_daily / claim_mail).
                if (
                    not result
                    and not getattr(self_task, "logged_in", False)
                    and getattr(self_task, "is_browser", lambda: False)()
                ):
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

    # 5. Optional rate-limited LLM Vision fallback on required FindFeature.wait_feature timeout
    if llm_vision_getter is not None:
        try:
            from ok.feature.Box import Box
            from ok.task.task import FindFeature

            orig_wait_feature = _ORIGINALS.get((FindFeature, "wait_feature"), FindFeature.wait_feature)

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

                # Only invoke LLM fallback for required waits (raise_if_not_found=True).
                # Optional probes (raise_if_not_found=False, e.g. gem_add_stamina, revive_confirm)
                # expect None in the common case; an LLM false positive triggers wrong recovery clicks.
                vision = llm_vision_getter()
                if (
                    raise_if_not_found
                    and vision is not None
                    and isinstance(feature, str)
                    and time_out >= 1.0
                ):
                    fallback_box = _try_llm_locate_feature(
                        self_ff,
                        vision,
                        feature,
                        Box,
                        search_box=box,
                        horizontal_variance=horizontal_variance,
                        vertical_variance=vertical_variance,
                    )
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

    # 6. BaseWWTask.walk_to_treasure guard: skip/recover when stamina claim dialog is already open
    #    or when cloud overshoot drops F during walk_until_f(time_out=2, backward_time=0)
    try:
        from src.task.BaseWWTask import BaseWWTask

        orig_walk_to_treasure = _ORIGINALS.get((BaseWWTask, "walk_to_treasure"), BaseWWTask.walk_to_treasure)

        def _claim_aware_walk_to_treasure(self_task: Any, *args: Any, **kwargs: Any) -> Any:
            _refresh_task_frame(self_task)
            if _task_has_claim_stamina(self_task):
                logger.info("Stamina claim dialog already open before walk_to_treasure; skipping walk.")
                _task_log_info(self_task, "claim stamina dialog already open, skipping walk_to_treasure")
                return None
            try:
                return orig_walk_to_treasure(self_task, *args, **kwargs)
            except Exception as err:
                if _is_unrecoverable_task_error(err):
                    raise
                _refresh_task_frame(self_task)
                if _task_has_claim_stamina(self_task):
                    logger.info(
                        "Stamina claim dialog detected after walk_to_treasure (%s); continuing to claim.",
                        type(err).__name__,
                    )
                    _task_log_info(self_task, "claim stamina dialog already open after walk_to_treasure, continuing")
                    return None
                # Recover from cloud-stream overshoot where do_walk_to_box found F, then
                # walk_until_f(time_out=2, backward_time=0) walked past the flower and raised CannotFindException.
                if type(err).__name__ == "CannotFindException":
                    logger.warning(
                        "walk_to_treasure raised %s (%s); stepping backward to recover F prompt.",
                        type(err).__name__,
                        err,
                    )
                    _task_log_info(self_task, "walk_to_treasure overshot F; backing up to recover")
                    walk_until_f = getattr(self_task, "walk_until_f", None)
                    recovered = False
                    if callable(walk_until_f):
                        try:
                            recovered = bool(
                                walk_until_f(
                                    direction="w",
                                    time_out=2,
                                    backward_time=1.8,
                                    raise_if_not_found=False,
                                )
                            )
                        except Exception as rec_err:
                            if _is_unrecoverable_task_error(rec_err):
                                raise
                            logger.debug("walk_to_treasure backward recovery error: %s", rec_err)
                    _refresh_task_frame(self_task)
                    if recovered or _task_has_claim_stamina(self_task):
                        sleep_fn = getattr(self_task, "sleep", None)
                        if callable(sleep_fn):
                            sleep_fn(0.5)
                        return None
                    # One final full retry after stepping back so treasure_icon is back in front
                    try:
                        return orig_walk_to_treasure(self_task, *args, **kwargs)
                    except Exception as retry_err:
                        if _is_unrecoverable_task_error(retry_err):
                            raise
                        _refresh_task_frame(self_task)
                        if _task_has_claim_stamina(self_task):
                            return None
                        raise
                raise

        _patch(BaseWWTask, "walk_to_treasure", _claim_aware_walk_to_treasure)
        installed["claim_aware_walk_to_treasure"] = True
    except Exception as e:
        logger.debug("Skipping BaseWWTask.walk_to_treasure hook: %s", e)
        installed["claim_aware_walk_to_treasure"] = False

    # 7. BaseWWTask.openF2Book cloud-browser focus, Alt-hold timing, and retry guard
    try:
        from src.task.BaseWWTask import BaseWWTask

        orig_open_f2_book = _ORIGINALS.get((BaseWWTask, "openF2Book"), BaseWWTask.openF2Book)

        def _cloud_safe_open_f2_book(self_task: Any, feature: str = "gray_book_all_monsters") -> Any:
            is_browser = getattr(self_task, "is_browser", None)
            if not (callable(is_browser) and is_browser()):
                return orig_open_f2_book(self_task, feature)

            if hasattr(self_task, "reset_to_false"):
                self_task.reset_to_false("opening book")
            self_task.ensure_main()
            key_cfg = getattr(self_task, "key_config", None) or {}
            book_key = key_cfg.get("Guidebook Key", key_cfg.get("索拉指南", "f2"))
            tr = getattr(self_task, "tr", lambda s: s)
            self_task.log_info(tr("click {book_key} to open the book").format(book_key=book_key))

            _focus_cloud_game_surface(self_task)

            def _try_send_book_key(after_sleep: float = 4.0) -> None:
                if self_task.in_team_and_world():
                    self_task.send_key(book_key, after_sleep=after_sleep)
                    self_task.log_info(tr("send {book_key} key to open").format(book_key=book_key))

            def _try_alt_click_book(
                rel_x: float = 0.77,
                rel_y: float = 0.05,
                alt_pre_sleep: float = 0.35,
                alt_post_sleep: float = 0.15,
                after_sleep: float = 4.0,
            ) -> None:
                if self_task.in_team_and_world():
                    self_task.log_info(tr("send f2 key mouse key to open the book"))
                    self_task.send_key_down("alt")
                    try:
                        self_task.sleep(alt_pre_sleep)
                        self_task.click_relative(rel_x, rel_y)
                        self_task.sleep(alt_post_sleep)
                    finally:
                        self_task.send_key_up("alt")
                    self_task.sleep(after_sleep)

            # Standard flow with cloud-friendly Alt hold duration
            _try_send_book_key(after_sleep=4.0)
            _try_alt_click_book(rel_x=0.77, rel_y=0.05, alt_pre_sleep=0.35, alt_post_sleep=0.15, after_sleep=4.0)
            gray_book_boss = self_task.wait_book(feature)

            # Cloud recovery retries if initial focus/RTT swallowed the first F2 and Alt+click
            if not gray_book_boss:
                for retry_idx in range(2):
                    logger.warning(
                        "openF2Book('%s') did not find guidebook in browser mode; retrying (%d/2).",
                        feature,
                        retry_idx + 1,
                    )
                    if not self_task.in_team_and_world():
                        self_task.ensure_main()
                    _focus_cloud_game_surface(self_task)
                    if retry_idx == 0:
                        _try_send_book_key(after_sleep=4.0)
                    else:
                        _try_alt_click_book(
                            rel_x=0.775,
                            rel_y=0.05,
                            alt_pre_sleep=0.5,
                            alt_post_sleep=0.2,
                            after_sleep=4.0,
                        )
                    gray_book_boss = self_task.wait_book(feature)
                    if gray_book_boss:
                        break

            if not gray_book_boss:
                msg = tr("can't find gray_book_boss, make sure f2 is the hotkey for book")
                self_task.log_error(msg, notify=True)
                raise Exception(msg)
            self_task.sleep(2)
            self_task.click_box(gray_book_boss, after_sleep=1.5)
            return gray_book_boss

        _patch(BaseWWTask, "openF2Book", _cloud_safe_open_f2_book)
        installed["cloud_open_f2_book"] = True
    except Exception as e:
        logger.debug("Skipping BaseWWTask.openF2Book hook: %s", e)
        installed["cloud_open_f2_book"] = False

    # 8. BaseWWTask echo-pickup guard: isolate stale _in_combat from walk_find_echo / yolo_find_echo
    try:
        from src.task.BaseWWTask import BaseWWTask

        orig_walk_find_echo = _ORIGINALS.get((BaseWWTask, "walk_find_echo"), BaseWWTask.walk_find_echo)
        orig_yolo_find_echo = _ORIGINALS.get((BaseWWTask, "yolo_find_echo"), BaseWWTask.yolo_find_echo)

        _patch(BaseWWTask, "walk_find_echo", _wrap_echo_pickup_method(orig_walk_find_echo, "walk_find_echo"))
        _patch(BaseWWTask, "yolo_find_echo", _wrap_echo_pickup_method(orig_yolo_find_echo, "yolo_find_echo"))
        installed["echo_pickup_combat_guard"] = True
    except Exception as e:
        logger.debug("Skipping BaseWWTask echo pickup guard: %s", e)
        installed["echo_pickup_combat_guard"] = False

    # 9. BaseWWTask.ensure_main cloud-browser timeout floor (accounts for cloud OCR + stream RTT)
    try:
        from src.task.BaseWWTask import BaseWWTask

        orig_ensure_main = _ORIGINALS.get((BaseWWTask, "ensure_main"), BaseWWTask.ensure_main)

        def _cloud_safe_ensure_main(self_task: Any, *args: Any, **kwargs: Any) -> Any:
            is_browser = getattr(self_task, "is_browser", None)
            if callable(is_browser) and is_browser():
                if "time_out" in kwargs and kwargs["time_out"] is not None and kwargs["time_out"] < 20:
                    logger.debug(
                        "Raising ensure_main timeout from %.1fs to 20.0s in cloud browser mode.",
                        float(kwargs["time_out"]),
                    )
                    kwargs = dict(kwargs)
                    kwargs["time_out"] = 20
                elif len(args) >= 2 and args[1] is not None and args[1] < 20:
                    logger.debug(
                        "Raising ensure_main timeout from %.1fs to 20.0s in cloud browser mode.",
                        float(args[1]),
                    )
                    args = (args[0], 20, *args[2:])
            return orig_ensure_main(self_task, *args, **kwargs)

        _patch(BaseWWTask, "ensure_main", _cloud_safe_ensure_main)
        installed["cloud_ensure_main_timeout"] = True
    except Exception as e:
        logger.debug("Skipping BaseWWTask.ensure_main hook: %s", e)
        installed["cloud_ensure_main_timeout"] = False

    # 10. BaseWWTask.is_main guard: confirm accidental story-skip dialogs ("是否确认跳过？") instead of ESC looping
    try:
        from src.task.BaseWWTask import BaseWWTask

        orig_is_main = _ORIGINALS.get((BaseWWTask, "is_main"), BaseWWTask.is_main)

        def _skip_dialog_aware_is_main(self_task: Any, *args: Any, **kwargs: Any) -> Any:
            esc = kwargs.get("esc", args[0] if args else True)
            if esc and not _task_in_team_and_world(self_task):
                click_skip = getattr(self_task, "click_skip_dialog_confirm", None)
                if callable(click_skip):
                    try:
                        if click_skip():
                            logger.info("Confirmed story-skip dialog inside is_main().")
                            _task_log_info(self_task, "confirmed story-skip dialog inside is_main")
                            return False
                    except Exception as err:
                        if _is_unrecoverable_task_error(err):
                            raise
                        logger.debug("click_skip_dialog_confirm inside is_main failed: %s", err)
            return orig_is_main(self_task, *args, **kwargs)

        _patch(BaseWWTask, "is_main", _skip_dialog_aware_is_main)
        installed["is_main_skip_dialog_confirm"] = True
    except Exception as e:
        logger.debug("Skipping BaseWWTask.is_main hook: %s", e)
        installed["is_main_skip_dialog_confirm"] = False

    # 11. BaseWWTask.pick_f & esc_cancel guard: retry dropped F before claim and never crash esc_cancel in world
    try:
        from src.task.BaseWWTask import BaseWWTask

        orig_pick_f = _ORIGINALS.get((BaseWWTask, "pick_f"), BaseWWTask.pick_f)
        orig_esc_cancel = _ORIGINALS.get((BaseWWTask, "esc_cancel"), BaseWWTask.esc_cancel)

        def _cloud_safe_pick_f(self_task: Any, *args: Any, **kwargs: Any) -> Any:
            res = orig_pick_f(self_task, *args, **kwargs)
            handle_claim = kwargs.get("handle_claim", args[0] if args else True)
            is_browser = getattr(self_task, "is_browser", None)
            if handle_claim is False and callable(is_browser) and is_browser():
                _refresh_task_frame(self_task)
                if not _task_has_claim_stamina(self_task):
                    sleep_fn = getattr(self_task, "sleep", None)
                    if callable(sleep_fn):
                        sleep_fn(0.8)
                    _refresh_task_frame(self_task)
                    if not _task_has_claim_stamina(self_task) and _task_has_f_prompt(self_task):
                        logger.info("Retrying F press for stamina claim prompt in cloud browser mode.")
                        _task_log_info(self_task, "retrying F press to open stamina claim dialog")
                        send_key = getattr(self_task, "send_key", None)
                        if callable(send_key):
                            send_key("f", after_sleep=1.2)
                            return True
            return res

        def _safe_esc_cancel(self_task: Any, *args: Any, **kwargs: Any) -> Any:
            send_esc = kwargs.get("send_esc", args[0] if args else True)
            _refresh_task_frame(self_task)
            if _task_in_team_and_world(self_task):
                logger.info("esc_cancel skipped: already in team and world with no modal dialog open.")
                _task_log_info(self_task, "esc_cancel skipped: already in world (no dialog open)")
                return None
            try:
                return orig_esc_cancel(self_task, *args, **kwargs)
            except Exception as err:
                if _is_unrecoverable_task_error(err):
                    raise
                if type(err).__name__ == "CannotFindException":
                    _refresh_task_frame(self_task)
                    if _task_in_team_and_world(self_task):
                        logger.info("esc_cancel recovered: already back in team and world.")
                        return None
                    if send_esc:
                        send_key = getattr(self_task, "send_key", None)
                        if callable(send_key):
                            send_key("esc", after_sleep=1)
                            _refresh_task_frame(self_task)
                            if _task_in_team_and_world(self_task):
                                logger.info("esc_cancel recovered: closed stray pause menu with ESC.")
                                _task_log_info(self_task, "esc_cancel recovered from pause menu")
                                return None
                raise

        _patch(BaseWWTask, "pick_f", _cloud_safe_pick_f)
        _patch(BaseWWTask, "esc_cancel", _safe_esc_cancel)
        installed["tacet_f_and_esc_cancel_guard"] = True
    except Exception as e:
        logger.debug("Skipping BaseWWTask pick_f/esc_cancel hook: %s", e)
        installed["tacet_f_and_esc_cancel_guard"] = False

    # 12. BaseWWTask.handle_monthly_card cloud-browser focus & center-click/space fallback
    try:
        from src.task.BaseWWTask import BaseWWTask

        orig_handle_monthly_card = _ORIGINALS.get(
            (BaseWWTask, "handle_monthly_card"), BaseWWTask.handle_monthly_card
        )

        def _cloud_safe_handle_monthly_card(self_task: Any, *args: Any, **kwargs: Any) -> Any:
            is_browser = getattr(self_task, "is_browser", None)
            if not (callable(is_browser) and is_browser()):
                return orig_handle_monthly_card(self_task, *args, **kwargs)

            find_mc = getattr(self_task, "find_monthly_card", None)
            if callable(find_mc):
                try:
                    if find_mc() is not None:
                        _focus_cloud_game_surface(self_task)
                except Exception as err:
                    if _is_unrecoverable_task_error(err):
                        raise

            handled = orig_handle_monthly_card(self_task, *args, **kwargs)
            if handled:
                _refresh_task_frame(self_task)
                still_mc = False
                if not _task_in_team_and_world(self_task) and callable(find_mc):
                    try:
                        still_mc = find_mc() is not None
                    except Exception as err:
                        if _is_unrecoverable_task_error(err):
                            raise
                if still_mc:
                    logger.warning(
                        "Monthly card still visible after default (0.50, 0.89) clicks in cloud mode; "
                        "retrying with surface focus, center click, and Space."
                    )
                    _task_log_info(self_task, "monthly_card stuck in cloud mode; trying focus + center click + space")
                    _focus_cloud_game_surface(self_task)
                    click_rel = getattr(self_task, "click_relative", None)
                    send_key = getattr(self_task, "send_key", None)
                    steps: list[tuple[str, Any]] = [
                        ("click", (0.50, 0.50)),
                        ("key", "space"),
                        ("click", (0.50, 0.50)),
                        ("click", (0.50, 0.89)),
                    ]
                    for kind, payload in steps:
                        if kind == "click" and callable(click_rel):
                            click_rel(payload[0], payload[1], after_sleep=1.5)
                        elif kind == "key" and callable(send_key):
                            send_key(payload, after_sleep=1.5)
                        _refresh_task_frame(self_task)
                        if _task_in_team_and_world(self_task):
                            break
                        if callable(find_mc):
                            try:
                                if find_mc() is None:
                                    break
                            except Exception as err:
                                if _is_unrecoverable_task_error(err):
                                    raise
            return handled

        _patch(BaseWWTask, "handle_monthly_card", _cloud_safe_handle_monthly_card)
        installed["cloud_monthly_card_guard"] = True
    except Exception as e:
        logger.debug("Skipping BaseWWTask.handle_monthly_card hook: %s", e)
        installed["cloud_monthly_card_guard"] = False

    # 13. BaseWWTask.click_team_challenge friendly error when target beacon/tacet field is locked
    try:
        from src.task.BaseWWTask import BaseWWTask

        orig_click_team_challenge = _ORIGINALS.get(
            (BaseWWTask, "click_team_challenge"), BaseWWTask.click_team_challenge
        )

        def _beacon_aware_click_team_challenge(self_task: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return orig_click_team_challenge(self_task, *args, **kwargs)
            except Exception as err:
                if _is_unrecoverable_task_error(err):
                    raise
                locked_hint = _detect_locked_beacon_hint(self_task)
                if locked_hint:
                    msg = (
                        f"当前配置的目标无音区/副本附近信标尚未解锁（界面提示：{locked_hint}），"
                        "请修改该账号的「刷第几个无音区」配置或在游戏内解锁附近信标"
                    )
                    logger.error(msg)
                    log_error = getattr(self_task, "log_error", None)
                    if callable(log_error):
                        try:
                            log_error(msg, notify=True)
                        except Exception:
                            pass
                    raise RuntimeError(msg) from err
                raise

        _patch(BaseWWTask, "click_team_challenge", _beacon_aware_click_team_challenge)
        installed["team_challenge_beacon_hint"] = True
    except Exception as e:
        logger.debug("Skipping BaseWWTask.click_team_challenge hook: %s", e)
        installed["team_challenge_beacon_hint"] = False

    _ACTIVE = True
    logger.info("Installed headless cloud runtime hooks: %s", installed)
    return installed


_UNRECOVERABLE_TASK_ERROR_NAMES = frozenset(
    {
        "TaskDisabledException",
        "FinishedException",
        "ServerMaintenanceError",
        "CharDeadException",
        "CharRevivedException",
    }
)


def _is_unrecoverable_task_error(err: BaseException) -> bool:
    if isinstance(err, ServerMaintenanceError):
        return True
    return type(err).__name__ in _UNRECOVERABLE_TASK_ERROR_NAMES


def _refresh_task_frame(task_obj: Any) -> None:
    next_frame = getattr(task_obj, "next_frame", None)
    if callable(next_frame):
        try:
            next_frame()
        except Exception as err:
            if _is_unrecoverable_task_error(err):
                raise
            logger.debug("next_frame before claim check failed: %s", err)


def _task_has_claim_stamina(task_obj: Any) -> bool:
    checker = getattr(task_obj, "has_claim_stamina", None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except Exception as err:
        if _is_unrecoverable_task_error(err):
            raise
        logger.debug("has_claim_stamina check failed: %s", err)
        return False


def _task_in_team_and_world(task_obj: Any) -> bool:
    checker = getattr(task_obj, "in_team_and_world", None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except Exception as err:
        if _is_unrecoverable_task_error(err):
            raise
        logger.debug("in_team_and_world check failed: %s", err)
        return False


def _task_has_f_prompt(task_obj: Any) -> bool:
    find_claim = getattr(task_obj, "find_f_with_claim_text", None)
    if callable(find_claim):
        try:
            if find_claim():
                return True
        except Exception as err:
            if _is_unrecoverable_task_error(err):
                raise
    find_one = getattr(task_obj, "find_one", None)
    if callable(find_one):
        try:
            f_box = getattr(task_obj, "f_search_box", None)
            if f_box is not None:
                return bool(find_one("pick_up_f_hcenter_vcenter", box=f_box, threshold=0.72))
            return bool(find_one("pick_up_f_hcenter_vcenter", threshold=0.72))
        except Exception as err:
            if _is_unrecoverable_task_error(err):
                raise
    return False


_LOCKED_BEACON_HINTS = (
    "附近信标无法快速到达",
    "无法快速到达",
    "信标尚未解锁",
    "未解锁信标",
    "cannot fast travel",
    "unable to fast travel",
)


def _detect_locked_beacon_hint(task_obj: Any) -> str:
    ocr_fn = getattr(task_obj, "ocr", None)
    if not callable(ocr_fn):
        return ""
    try:
        box_fn = getattr(task_obj, "box_of_screen", None)
        if callable(box_fn):
            roi = box_fn(0.64, 0.76, 0.99, 0.97)
            boxes = ocr_fn(box=roi, log=False) or []
        else:
            boxes = ocr_fn(log=False) or []
    except Exception as err:
        if _is_unrecoverable_task_error(err):
            raise
        logger.debug("Locked beacon OCR check failed: %s", err)
        return ""

    for item in boxes:
        text = str(getattr(item, "name", item) or "").strip()
        lowered = text.lower()
        for hint in _LOCKED_BEACON_HINTS:
            if hint in lowered or hint in text:
                return text
    return ""


def _focus_cloud_game_surface(task_obj: Any) -> bool:
    cap = None
    dm = getattr(getattr(task_obj, "executor", None), "device_manager", None)
    if dm is not None:
        cap = getattr(dm, "capture_method", None)
    if cap is None:
        try:
            from ok import og

            cap = getattr(getattr(og, "device_manager", None), "capture_method", None)
        except Exception:
            cap = None
    focus_fn = getattr(cap, "focus_game_surface", None)
    if callable(focus_fn):
        try:
            return bool(focus_fn())
        except Exception as e:
            logger.debug("focus_game_surface failed: %s", e)
    return False


def _reset_stale_combat_state(task_obj: Any, reason: str) -> None:
    """Clear stale _in_combat outside combat_once so sleep_check() cannot raise NotInCombatException."""
    reset_fn = getattr(task_obj, "reset_to_false", None)
    if callable(reset_fn):
        try:
            reset_fn(reason=reason)
            return
        except TypeError:
            try:
                reset_fn(reason)
                return
            except Exception as err:
                if _is_unrecoverable_task_error(err):
                    raise
                logger.debug("reset_to_false(%s) failed: %s", reason, err)
        except Exception as err:
            if _is_unrecoverable_task_error(err):
                raise
            logger.debug("reset_to_false(%s) failed: %s", reason, err)
    if hasattr(task_obj, "_in_combat"):
        try:
            task_obj._in_combat = False
        except Exception:
            pass


def _wrap_echo_pickup_method(orig_fn: Callable[..., Any], method_name: str) -> Callable[..., Any]:
    """Guard post-combat echo pickup against stale _in_combat triggering sleep_check() crashes."""

    def _safe_echo_pickup(self_task: Any, *args: Any, **kwargs: Any) -> Any:
        has_skip_attr = hasattr(self_task, "skip_combat_check") and not callable(
            getattr(self_task, "skip_combat_check", None)
        )
        prev_skip = bool(getattr(self_task, "skip_combat_check", False)) if has_skip_attr else False
        _reset_stale_combat_state(self_task, f"before {method_name}")
        if has_skip_attr:
            self_task.skip_combat_check = True
        try:
            return orig_fn(self_task, *args, **kwargs)
        finally:
            _reset_stale_combat_state(self_task, f"after {method_name}")
            if has_skip_attr:
                self_task.skip_combat_check = prev_skip

    return _safe_echo_pickup


def _task_log_info(task_obj: Any, message: str) -> None:
    """Mirror key hook diagnostics into ok-script's task logger when available."""
    log_info = getattr(task_obj, "log_info", None)
    if callable(log_info):
        try:
            log_info(message)
        except Exception:
            pass


def _extract_box_bounds(box_obj: Any) -> tuple[float, float, float, float] | None:
    if box_obj is None:
        return None
    try:
        x = float(getattr(box_obj, "x"))
        y = float(getattr(box_obj, "y"))
        bw = float(getattr(box_obj, "width"))
        bh = float(getattr(box_obj, "height"))
    except (AttributeError, TypeError, ValueError):
        return None
    if bw <= 0 or bh <= 0:
        return None
    return (x, y, x + bw, y + bh)


def _resolve_llm_allowed_region(
    task_obj: Any,
    feat: Any,
    *,
    frame_width: int,
    frame_height: int,
    search_box: Any = None,
    horizontal_variance: float = 0.0,
    vertical_variance: float = 0.0,
) -> tuple[float, float, float, float] | None:
    """Compute allowed pixel bounds (x1, y1, x2, y2) for validating an LLM fallback match."""
    resolved_box = search_box
    if isinstance(resolved_box, str):
        getter = getattr(task_obj, "get_box_by_name", None)
        if callable(getter):
            try:
                resolved_box = getter(resolved_box)
            except Exception:
                resolved_box = None
        else:
            resolved_box = None

    explicit_bounds = _extract_box_bounds(resolved_box)
    if explicit_bounds is not None:
        bx1, by1, bx2, by2 = explicit_bounds
        pad_x = max(8.0, frame_width * 0.02)
        pad_y = max(8.0, frame_height * 0.02)
        return (
            max(0.0, bx1 - pad_x),
            max(0.0, by1 - pad_y),
            min(float(frame_width), bx2 + pad_x),
            min(float(frame_height), by2 + pad_y),
        )

    feat_bounds = _extract_box_bounds(feat)
    if feat_bounds is None:
        return None
    fx1, fy1, fx2, fy2 = feat_bounds
    hv = max(float(horizontal_variance or 0.0), 0.08)
    vv = max(float(vertical_variance or 0.0), 0.08)
    pad_x = frame_width * hv
    pad_y = frame_height * vv
    return (
        max(0.0, fx1 - pad_x),
        max(0.0, fy1 - pad_y),
        min(float(frame_width), fx2 + pad_x),
        min(float(frame_height), fy2 + pad_y),
    )


def _try_llm_locate_feature(
    task_obj: Any,
    vision: Any,
    feature_name: str,
    box_cls: Any,
    *,
    search_box: Any = None,
    horizontal_variance: float = 0.0,
    vertical_variance: float = 0.0,
) -> Any:
    """Attempt a single multimodal LLM template lookup when a required native match times out."""
    display_name = feature_name.value if hasattr(feature_name, "value") else str(feature_name)
    try:
        frame = getattr(getattr(task_obj, "executor", None), "frame", None)
        if frame is None:
            return None
        feat = task_obj.get_feature_by_name(feature_name)
        template_mat = getattr(feat, "mat", None)
        if template_mat is None:
            return None
        if not vision.try_consume_fallback_budget():
            return None
        res = vision.locate(
            template_mat,
            frame,
            description=f"UI element '{display_name}'",
            label=display_name,
        )
        if not res.found or res.box is None:
            logger.info("LLM vision fallback missed '%s' reason=%s", display_name, res.reason)
            _task_log_info(task_obj, f"llm_vision fallback missed {display_name}")
            return None
        if res.confidence is not None and res.confidence < vision.min_confidence:
            logger.info(
                "LLM vision candidate for '%s' rejected: confidence %.2f < %.2f",
                display_name,
                res.confidence,
                vision.min_confidence,
            )
            _task_log_info(
                task_obj,
                f"llm_vision fallback rejected {display_name}: conf {res.confidence:.2f} < {vision.min_confidence:.2f}",
            )
            return None
        h, w = frame.shape[:2]
        pbox = res.to_pixel_box(w, h)
        if pbox is None:
            return None
        x1, y1, x2, y2 = pbox
        bw, bh = x2 - x1, y2 - y1
        # Reject degenerate full-screen boxes unless the template itself covers almost the entire screen
        tpl_h, tpl_w = template_mat.shape[:2] if hasattr(template_mat, "shape") else (0, 0)
        if bw > w * 0.9 and bh > h * 0.9 and not (tpl_w > w * 0.8 and tpl_h > h * 0.8):
            logger.info(
                "LLM vision candidate for '%s' rejected: degenerate full-screen box (%d,%d,%d,%d)",
                display_name,
                x1,
                y1,
                x2,
                y2,
            )
            _task_log_info(task_obj, f"llm_vision fallback rejected {display_name}: full-screen box")
            return None

        allowed = _resolve_llm_allowed_region(
            task_obj,
            feat,
            frame_width=w,
            frame_height=h,
            search_box=search_box,
            horizontal_variance=horizontal_variance,
            vertical_variance=vertical_variance,
        )
        if allowed is not None:
            cx = (x1 + x2) / 2.0
            cy = (y1 + y2) / 2.0
            ax1, ay1, ax2, ay2 = allowed
            if not (ax1 <= cx <= ax2 and ay1 <= cy <= ay2):
                logger.info(
                    "LLM vision candidate for '%s' rejected: center (%.0f,%.0f) outside allowed (%.0f,%.0f,%.0f,%.0f)",
                    display_name,
                    cx,
                    cy,
                    ax1,
                    ay1,
                    ax2,
                    ay2,
                )
                _task_log_info(
                    task_obj,
                    f"llm_vision fallback rejected {display_name}: center ({int(cx)},{int(cy)}) out of bounds",
                )
                return None

        logger.info(
            "LLM vision fallback matched '%s' at (%d,%d,%d,%d) conf=%s reason=%s",
            display_name,
            x1,
            y1,
            x2,
            y2,
            res.confidence,
            res.reason,
        )
        _task_log_info(
            task_obj,
            f"llm_vision fallback matched {display_name} at ({x1},{y1},{x2},{y2}) conf={res.confidence}",
        )
        return box_cls(x1, y1, bw, bh, confidence=res.confidence or 0.8, name=feature_name)
    except Exception as e:
        logger.debug("LLM vision fallback for '%s' failed: %s", display_name, e)
        return None

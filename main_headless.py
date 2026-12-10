"""Standalone zero-invasion entrypoint for OK-WW Headless Cloud Gaming plugin.

Usage examples:
  # 1. Start Web Console + SRA-aligned HTTP API server (recommended for Docker & 24/7 hosting)
  python main_headless.py --serve --host 0.0.0.0 --port 5074

  # 2. Run a single task headlessly and exit (great for cron / Windows Task Scheduler)
  python main_headless.py --task DailyTask --exit

  # 3. Run with a visible browser window locally for debugging
  python main_headless.py --serve --headed

Exit codes (CLI mode):
  0  - Success
  1  - General error
  20 - Server maintenance detected (gracefully exited & notified)
  21 - Cloud login expired (SMS re-login required via Web console)
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from pathlib import Path

# Ensure repository root is importable regardless of cwd
REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="OK-WW Headless Cloud Gaming Plugin")
    parser.add_argument("--serve", action="store_true", help="Run HTTP API server & Web Console")
    parser.add_argument("--host", default="", help="HTTP server bind host (default from settings/env)")
    parser.add_argument("--port", type=int, default=0, help="HTTP server bind port (default 5074)")
    parser.add_argument("--task", "-t", action="append", default=[], help="Task name/index to run (repeatable)")
    parser.add_argument("--exit", "-e", action="store_true", help="Close headless browser and exit after task(s)")
    parser.add_argument("--headed", action="store_true", help="Show browser window instead of headless mode")
    parser.add_argument("--account", default="", help="Cloud account tag (profile isolation)")
    parser.add_argument("--url", default="", help="Override cloud gaming URL")
    parser.add_argument("--no-scheduler", action="store_true", help="Disable daily scheduler in server mode")
    parser.add_argument("--log-level", default="INFO", help="Logging level (DEBUG, INFO, WARNING, ERROR)")
    # Internal worker-subprocess flags used by server mode to isolate OK-WW & release 100% RAM after tasks finish
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--settings-path", default="", help=argparse.SUPPRESS)
    parser.add_argument("--configs-dir", default="", help=argparse.SUPPRESS)
    parser.add_argument("--logs-dir", default="", help=argparse.SUPPRESS)
    parser.add_argument("--status-file", default="", help=argparse.SUPPRESS)
    parser.add_argument("--preview-file", default="", help=argparse.SUPPRESS)
    parser.add_argument("--no-notify", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    _configure_logging(args.log_level)

    # Install non-Windows Win32 compat stubs BEFORE importing ok or src.*
    from plugins.headless_cloud.win32_compat import install_win32_compat

    compat_base: Path | None = None
    if args.logs_dir:
        compat_base = Path(args.logs_dir) / ".compat"
    elif args.configs_dir:
        compat_base = Path(args.configs_dir) / ".compat"
    install_win32_compat(compat_dir=compat_base)

    from plugins.headless_cloud import EXIT_OK
    from plugins.headless_cloud.runtime import HeadlessRuntime

    rt_kwargs: dict = {}
    if args.settings_path:
        rt_kwargs["settings_path"] = args.settings_path
    if args.configs_dir:
        rt_kwargs["configs_dir"] = args.configs_dir
    if args.logs_dir:
        rt_kwargs["logs_dir"] = args.logs_dir
    runtime = HeadlessRuntime(**rt_kwargs)

    if not args.worker:
        patch: dict = {}
        cloud_patch: dict = {}
        if args.headed:
            cloud_patch["headless"] = False
        if args.account:
            cloud_patch["account_tag"] = args.account
        if args.url:
            cloud_patch["url"] = args.url
        if cloud_patch:
            patch["cloud"] = cloud_patch
        if patch:
            runtime.update_settings(patch)

    def _handle_sig(_signum, _frame):
        runtime.exit_event.set()
        runtime._task_stop_event.set()
        raise SystemExit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_sig)
        except Exception:
            pass

    if (args.serve or not args.task) and not args.worker:
        from plugins.headless_cloud.scheduler import DailyScheduler
        from plugins.headless_cloud.server import run_server

        server_cfg = runtime.settings_store.get().get("server") or {}
        host = args.host or server_cfg.get("host", "0.0.0.0")
        port = args.port or int(server_cfg.get("port", 5074))
        scheduler = None if args.no_scheduler else DailyScheduler(runtime)
        if scheduler is not None:
            scheduler.start()
        try:
            run_server(runtime, host=host, port=port)
        finally:
            if scheduler is not None:
                scheduler.stop()
            runtime.shutdown()
        return EXIT_OK

    try:
        return runtime.run_tasks_blocking(
            args.task,
            account_tag=args.account or None,
            exit_browser_after=True if (args.exit or args.worker) else False,
            notify=not args.no_notify,
            status_file=args.status_file or None,
            preview_file=args.preview_file or None,
        )
    finally:
        runtime.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())

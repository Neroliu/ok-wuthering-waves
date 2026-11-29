"""OK-WW Headless Cloud Gaming Plugin (zero-invasion drop-in package).

Provides Windows headless & Linux/Docker cloud gaming support for ok-wuthering-waves
without modifying any upstream repository files.
"""

from __future__ import annotations

__all__ = [
    "PLUGIN_NAME",
    "PLUGIN_VERSION",
    "EXIT_OK",
    "EXIT_ERROR",
    "EXIT_MAINTENANCE",
    "EXIT_LOGIN_REQUIRED",
    "HeadlessCloudError",
    "ServerMaintenanceError",
    "CloudLoginRequiredError",
    "LlmVisionError",
]

PLUGIN_NAME = "headless_cloud"
PLUGIN_VERSION = "1.0.0"

# Standardized CLI exit codes for cron / external orchestration
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_MAINTENANCE = 20
EXIT_LOGIN_REQUIRED = 21


class HeadlessCloudError(RuntimeError):
    """Base exception for the headless cloud plugin."""


class ServerMaintenanceError(HeadlessCloudError):
    """Raised when cloud platform or game server maintenance is detected."""

    def __init__(self, message: str, detail: str = "", screenshot_path: str = ""):
        super().__init__(message)
        self.detail = detail
        self.screenshot_path = screenshot_path


class CloudLoginRequiredError(HeadlessCloudError):
    """Raised when cloud session is missing/expired and requires SMS login."""


class LlmVisionError(HeadlessCloudError):
    """Raised when multimodal LLM vision request fails or returns invalid output."""

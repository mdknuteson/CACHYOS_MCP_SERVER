"""Multi-provider Cloud domain (Google Drive/Photos first + rclone multi-cloud + local vault)."""

from .manager import CLOUD_MANAGER, CloudManager

__all__ = ["CLOUD_MANAGER", "CloudManager"]

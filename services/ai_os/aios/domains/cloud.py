"""Unified Cloud Vault tools across Google Drive, Google Photos, iCloud, and /mnt/CLOUD."""
from __future__ import annotations

from typing import Any

import aios_cloud_hub

from aios.mcp.registry import tool


def _dispatch(action: str, **kw: Any) -> dict[str, Any]:
    return aios_cloud_hub.get_hub().dispatch(action=action, **kw)


@tool(
    name="aios_cloud_status",
    description=(
        "Unified Cloud Vault status across Google Drive, Google Photos, iCloud Drive, iCloud Photos, "
        "rclone mounts, macOS peer Rail B, FTS5 index counts, storage gauges, and iCloud 2FA TTL alerts."
    ),
    schema={
        "type": "object",
        "properties": {
            "probe": {"type": "boolean", "default": False, "description": "Actively probe upstream APIs and macOS peer"},
        },
        "additionalProperties": False,
    },
)
def aios_cloud_status(probe: bool = False) -> dict[str, Any]:
    return aios_cloud_hub.get_hub().status(probe=probe)


@tool(
    name="aios_cloud_search",
    description=(
        "Sub-50ms FTS5 search across Google Drive, Google Photos, iCloud Drive, iCloud Photos, and /mnt/CLOUD "
        "(filenames, paths, albums, Vision AI captions, and extracted document text)."
    ),
    schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search keywords"},
            "provider": {
                "type": "string",
                "default": "all",
                "description": "all | gdrive | gphotos | photos_picker | drive_media | icloud_drive | icloud_photos | local",
            },
            "kind": {"type": "string", "default": "all", "description": "all | folder | doc | image | video | live_photo"},
            "limit": {"type": "integer", "default": 40, "minimum": 1, "maximum": 200},
        },
        "additionalProperties": False,
    },
)
def aios_cloud_search(
    query: str = "",
    provider: str = "all",
    kind: str = "all",
    limit: int = 40,
) -> dict[str, Any]:
    return aios_cloud_hub.get_hub().search(query=query, provider=provider, kind=kind, limit=limit)


@tool(
    name="aios_cloud_list",
    description="List files and folders in Google Drive, iCloud Drive, or local /mnt/CLOUD.",
    schema={
        "type": "object",
        "properties": {
            "provider": {"type": "string", "enum": ["gdrive", "icloud_drive", "local"], "default": "gdrive"},
            "folder_id": {
                "type": "string",
                "default": "",
                "description": "Folder ID (Google Drive) or relative path (iCloud Drive / local)",
            },
            "query": {"type": "string", "default": ""},
            "limit": {"type": "integer", "default": 80, "minimum": 1, "maximum": 300},
        },
        "additionalProperties": False,
    },
)
def aios_cloud_list(
    provider: str = "gdrive",
    folder_id: str = "",
    query: str = "",
    limit: int = 80,
) -> dict[str, Any]:
    return aios_cloud_hub.get_hub().list_files(provider=provider, folder_id=folder_id, query=query, limit=limit)


@tool(
    name="aios_cloud_photos",
    description=(
        "List unified deduplicated photo/video timeline across Google Photos, iCloud Photos, "
        "Google Drive Media, and /mnt/CLOUD."
    ),
    schema={
        "type": "object",
        "properties": {
            "provider": {"type": "string", "default": "all", "description": "all | gphotos | icloud_photos | drive_media | local"},
            "album": {"type": "string", "default": ""},
            "query": {"type": "string", "default": ""},
            "dedupe": {
                "type": "boolean",
                "default": True,
                "description": "Collapse exact & dHash perceptual duplicates across clouds",
            },
            "live_fetch": {
                "type": "boolean",
                "default": False,
                "description": "Force live upstream provider fetch in addition to local index",
            },
            "limit": {"type": "integer", "default": 60, "minimum": 1, "maximum": 200},
        },
        "additionalProperties": False,
    },
)
def aios_cloud_photos(
    provider: str = "all",
    album: str = "",
    query: str = "",
    dedupe: bool = True,
    live_fetch: bool = False,
    limit: int = 60,
) -> dict[str, Any]:
    return aios_cloud_hub.get_hub().list_photos(
        provider=provider,
        album=album,
        query=query,
        dedupe=dedupe,
        live_fetch=live_fetch,
        limit=limit,
    )


@tool(
    name="aios_cloud_read_text",
    description=(
        "Read and extract plain text, Markdown, JSON, CSV, or PDF text from a Google Drive, iCloud Drive, "
        "or /mnt/CLOUD document (also indexes extracted snippet into cloud_index.db)."
    ),
    schema={
        "type": "object",
        "properties": {
            "provider": {"type": "string", "enum": ["gdrive", "icloud_drive", "local"]},
            "item_id": {
                "type": "string",
                "description": "File ID (Google Drive) or relative path (iCloud Drive / local)",
            },
            "max_chars": {"type": "integer", "default": 24000, "minimum": 256, "maximum": 60000},
        },
        "required": ["provider", "item_id"],
        "additionalProperties": False,
    },
)
def aios_cloud_read_text(provider: str, item_id: str, max_chars: int = 24000) -> dict[str, Any]:
    return aios_cloud_hub.get_hub().read_text(provider=provider, item_id=item_id, max_chars=max_chars)


@tool(
    name="aios_cloud_pull",
    description=(
        "Pull a Google Drive, Google Photos, iCloud Drive, or iCloud Photos item onto local "
        "/mnt/sas3008/CLOUD archive and return its local path + sha256/dHash."
    ),
    schema={
        "type": "object",
        "properties": {
            "provider": {"type": "string", "description": "gdrive | gphotos | photos_picker | drive_media | icloud_drive | icloud_photos"},
            "item_id": {"type": "string", "default": ""},
            "media_url": {"type": "string", "default": ""},
            "filename": {"type": "string", "default": ""},
        },
        "required": ["provider"],
        "additionalProperties": False,
    },
)
def aios_cloud_pull(provider: str, item_id: str = "", media_url: str = "", filename: str = "") -> dict[str, Any]:
    return _dispatch("local", provider=provider, item_id=item_id, media_url=media_url, filename=filename)


@tool(
    name="aios_cloud_send_to_studio",
    description=(
        "Import a Google Drive, Google Photos, or iCloud image (auto-converting HEIC -> JPEG) "
        "directly into Companion Studio Reference Vault."
    ),
    schema={
        "type": "object",
        "properties": {
            "provider": {"type": "string", "description": "gdrive | gphotos | photos_picker | drive_media | icloud_drive | icloud_photos | local"},
            "item_id": {"type": "string", "default": ""},
            "media_url": {"type": "string", "default": ""},
            "filename": {"type": "string", "default": ""},
        },
        "required": ["provider"],
        "additionalProperties": False,
    },
)
def aios_cloud_send_to_studio(
    provider: str,
    item_id: str = "",
    media_url: str = "",
    filename: str = "",
) -> dict[str, Any]:
    return _dispatch("studio", provider=provider, item_id=item_id, media_url=media_url, filename=filename)


@tool(
    name="aios_cloud_vision_describe",
    description=(
        "Run AI_OS Vision (Venice or Grok) on a cloud photo (auto-converting HEIC -> JPEG) "
        "and persist the caption and tags into cloud_index.db FTS5."
    ),
    schema={
        "type": "object",
        "properties": {
            "provider": {"type": "string"},
            "item_id": {"type": "string", "default": ""},
            "media_url": {"type": "string", "default": ""},
            "filename": {"type": "string", "default": ""},
            "engine": {"type": "string", "enum": ["venice", "grok", "grok-deep"], "default": "venice"},
            "preset": {
                "type": "string",
                "enum": ["describe", "tags", "stash_metadata", "visual_prompt", "quality"],
                "default": "describe",
            },
        },
        "required": ["provider"],
        "additionalProperties": False,
    },
    cost="paid",
)
def aios_cloud_vision_describe(
    provider: str,
    item_id: str = "",
    media_url: str = "",
    filename: str = "",
    engine: str = "venice",
    preset: str = "describe",
) -> dict[str, Any]:
    return _dispatch(
        "vision",
        provider=provider,
        item_id=item_id,
        media_url=media_url,
        filename=filename,
        engine=engine,
        preset=preset,
    )


@tool(
    name="aios_cloud_cross_copy",
    description=(
        "Copy a file between Google Drive, iCloud Drive, and local /mnt/CLOUD via the tracked background "
        "transfer queue (respects per-provider read-only locks; no delete)."
    ),
    schema={
        "type": "object",
        "properties": {
            "source_provider": {
                "type": "string",
                "description": "gdrive | gphotos | photos_picker | drive_media | icloud_drive | icloud_photos | local",
            },
            "source_id": {"type": "string"},
            "target_provider": {"type": "string", "enum": ["gdrive", "icloud_drive", "local"]},
            "target_folder": {"type": "string", "default": ""},
            "filename": {"type": "string", "default": ""},
            "sync": {"type": "boolean", "default": False, "description": "Wait for completion instead of queuing asynchronously"},
        },
        "required": ["source_provider", "source_id", "target_provider"],
        "additionalProperties": False,
    },
)
def aios_cloud_cross_copy(
    source_provider: str,
    source_id: str,
    target_provider: str,
    target_folder: str = "",
    filename: str = "",
    sync: bool = False,
) -> dict[str, Any]:
    return aios_cloud_hub.get_hub().start_transfer(
        source_provider=source_provider,
        source_id=source_id,
        target_provider=target_provider,
        target_folder=target_folder,
        filename=filename,
        sync=sync,
    )

"""Persistent, shared asset match aliases for the MiniMax H3 mobile/desktop director."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

import folder_paths
from aiohttp import web
from server import PromptServer

from .mobile_sync import _get_session

log = __import__("logging").getLogger("MiniMaxH3TimelineDirector.AssetLibrary")
_lock = asyncio.Lock()
MAX_LIBRARY_BYTES = 4 * 1024 * 1024
MAX_ASSETS = 5000
MAX_ALIAS_LENGTH = 2000


def _library_path() -> Path:
    # Shared across workflows and devices; survives browser and ComfyUI restarts.
    return Path(folder_paths.get_user_directory()) / "m3td_mobile_director" / "asset_match_aliases.json"


def _read_library() -> dict[str, Any]:
    path = _library_path()
    if not path.exists():
        return {"version": 1, "assets": {}, "updated_at": 0}
    raw = path.read_bytes()
    if len(raw) > MAX_LIBRARY_BYTES:
        raise ValueError("asset_library_too_large")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("assets"), dict):
        raise ValueError("asset_library_corrupt")
    return data


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".asset-aliases-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _validate_assets(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > MAX_ASSETS:
        raise ValueError("invalid_asset_aliases")
    result: dict[str, str] = {}
    for key, aliases in value.items():
        if not isinstance(key, str) or len(key) > 1100 or "\x00" in key:
            raise ValueError("invalid_asset_key")
        if not (key.startswith("images|") or key.startswith("audios|")):
            raise ValueError("invalid_asset_kind")
        if not isinstance(aliases, str) or len(aliases) > MAX_ALIAS_LENGTH:
            raise ValueError("invalid_asset_aliases")
        result[key] = aliases.strip()
    return result


@PromptServer.instance.routes.get("/minimax_h3_timeline/mobile/asset-aliases")
async def asset_aliases_get(request: web.Request) -> web.Response:
    try:
        await _get_session(request)
        async with _lock:
            data = _read_library()
    except web.HTTPException:
        raise
    except Exception as exc:
        log.exception("Unable to read persistent asset aliases")
        return web.json_response({"error": str(exc) or "asset_library_read_failed"}, status=500)
    return web.json_response({"version": 1, "assets": data.get("assets", {}), "updated_at": data.get("updated_at", 0)})


@PromptServer.instance.routes.put("/minimax_h3_timeline/mobile/asset-aliases")
async def asset_aliases_put(request: web.Request) -> web.Response:
    try:
        await _get_session(request)
        if request.content_length is not None and request.content_length > MAX_LIBRARY_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_LIBRARY_BYTES, actual_size=request.content_length)
        raw = await request.read()
        if len(raw) > MAX_LIBRARY_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_LIBRARY_BYTES, actual_size=len(raw))
        payload = json.loads(raw.decode("utf-8"))
        aliases = _validate_assets(payload.get("assets") if isinstance(payload, dict) else None)
    except web.HTTPException:
        raise
    except (ValueError, TypeError, UnicodeDecodeError) as exc:
        return web.json_response({"error": str(exc) or "invalid_asset_aliases"}, status=400)

    async with _lock:
        try:
            data = _read_library()
            merged = dict(data.get("assets", {}))
            merged.update(aliases)
            record = {"version": 1, "assets": merged, "updated_at": time.time()}
            encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            if len(encoded) > MAX_LIBRARY_BYTES:
                return web.json_response({"error": "asset_library_too_large"}, status=413)
            _atomic_write(_library_path(), encoded)
        except Exception as exc:
            log.exception("Unable to persist asset aliases")
            return web.json_response({"error": str(exc) or "asset_library_write_failed"}, status=500)
    return web.json_response({"ok": True, "saved": len(aliases), "updated_at": record["updated_at"]})

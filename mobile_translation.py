"""DeepL fallback translation for unmatched asset references.

API credentials stay on the ComfyUI host and are never returned to browsers.
Translations are cached locally so known identities do not consume API quota again.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

import aiohttp
import folder_paths
from aiohttp import web
from server import PromptServer

from .mobile_sync import _get_session

log = logging.getLogger("MiniMaxH3TimelineDirector.Translation")
_lock = asyncio.Lock()
MAX_STORE_BYTES = 2 * 1024 * 1024
MAX_REFS_PER_REQUEST = 16
MAX_TEXT_LENGTH = 600
_RATE: dict[str, list[float]] = {}


def _store_path() -> Path:
    return Path(folder_paths.get_user_directory()) / "m3td_mobile_director" / "translation_settings.json"


def _read_store() -> dict[str, Any]:
    path = _store_path()
    if not path.exists():
        return {"version": 1, "enabled": False, "api_key": "", "translations": {}, "updated_at": 0}
    raw = path.read_bytes()
    if len(raw) > MAX_STORE_BYTES:
        raise ValueError("translation_settings_too_large")
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("translations", {}), dict):
        raise ValueError("translation_settings_corrupt")
    value.setdefault("enabled", False)
    value.setdefault("api_key", "")
    value.setdefault("translations", {})
    return value


def _write_store(value: dict[str, Any]) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_STORE_BYTES:
        raise ValueError("translation_settings_too_large")
    fd, temp_name = tempfile.mkstemp(prefix=".translation-settings-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp_name, 0o600)
        except OSError:
            pass
        os.replace(temp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _normal(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", value.casefold(), flags=re.UNICODE)).strip()


def _cache_key(identity: str, description: str) -> str:
    source = _normal(identity) + "|" + _normal(description[:MAX_TEXT_LENGTH])
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _rate_limit(token: str) -> bool:
    now = time.time()
    recent = [stamp for stamp in _RATE.get(token, []) if now - stamp < 60]
    if len(recent) >= 10:
        _RATE[token] = recent
        return False
    recent.append(now)
    _RATE[token] = recent
    return True


def _safe_settings(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider": "DeepL",
        "enabled": bool(value.get("enabled")),
        "configured": bool(str(value.get("api_key") or "").strip()),
        "cached_count": len(value.get("translations") or {}),
    }


@PromptServer.instance.routes.get("/minimax_h3_timeline/mobile/translation/settings")
async def translation_settings_get(request: web.Request) -> web.Response:
    try:
        await _get_session(request)
        async with _lock:
            store = _read_store()
        return web.json_response(_safe_settings(store))
    except web.HTTPException:
        raise
    except Exception as exc:
        log.exception("Unable to read translation settings")
        return web.json_response({"error": str(exc) or "translation_settings_read_failed"}, status=500)


@PromptServer.instance.routes.put("/minimax_h3_timeline/mobile/translation/settings")
async def translation_settings_put(request: web.Request) -> web.Response:
    try:
        await _get_session(request)
        if request.content_length is not None and request.content_length > 8192:
            raise web.HTTPRequestEntityTooLarge(max_size=8192, actual_size=request.content_length)
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("invalid_translation_settings")
        enabled = payload.get("enabled", False)
        if not isinstance(enabled, bool):
            raise ValueError("enabled_must_be_boolean")
        api_key = payload.get("api_key")
        clear_key = payload.get("clear_key") is True
        if api_key is not None and (not isinstance(api_key, str) or len(api_key.strip()) > 512):
            raise ValueError("invalid_deepl_api_key")
        async with _lock:
            store = _read_store()
            if clear_key:
                store["api_key"] = ""
            elif isinstance(api_key, str) and api_key.strip():
                store["api_key"] = api_key.strip()
            store["enabled"] = enabled
            store["version"] = 1
            store["updated_at"] = time.time()
            _write_store(store)
        return web.json_response({"ok": True, **_safe_settings(store)})
    except web.HTTPException:
        raise
    except (ValueError, TypeError) as exc:
        return web.json_response({"error": str(exc) or "invalid_translation_settings"}, status=400)
    except Exception as exc:
        log.exception("Unable to save translation settings")
        return web.json_response({"error": str(exc) or "translation_settings_write_failed"}, status=500)


@PromptServer.instance.routes.post("/minimax_h3_timeline/mobile/translation/translate")
async def translation_translate(request: web.Request) -> web.Response:
    try:
        await _get_session(request)
        if request.content_length is not None and request.content_length > 32768:
            raise web.HTTPRequestEntityTooLarge(max_size=32768, actual_size=request.content_length)
        payload = await request.json()
        refs = payload.get("references") if isinstance(payload, dict) else None
        if not isinstance(refs, list) or not refs or len(refs) > MAX_REFS_PER_REQUEST:
            raise ValueError("references_must_contain_1_to_16_items")
        cleaned: list[dict[str, str]] = []
        for item in refs:
            if not isinstance(item, dict):
                continue
            identity = str(item.get("identity") or "").strip()[:160]
            description = str(item.get("description") or "").strip()[:MAX_TEXT_LENGTH]
            if identity:
                cleaned.append({"identity": identity, "description": description})
        if not cleaned:
            raise ValueError("no_translatable_identity")
        async with _lock:
            store = _read_store()
        api_key = str(store.get("api_key") or "").strip()
        if not api_key or not store.get("enabled"):
            return web.json_response({"error": "deepl_not_configured_or_disabled"}, status=409)
        token_digest = hashlib.sha256((request.headers.get("Authorization", "")).encode("utf-8")).hexdigest()
        if not _rate_limit(token_digest):
            return web.json_response({"error": "translation_rate_limited"}, status=429)

        cache = store.get("translations") if isinstance(store.get("translations"), dict) else {}
        result: dict[str, dict[str, str]] = {}
        pending: list[dict[str, str]] = []
        for item in cleaned:
            key = _cache_key(item["identity"], item["description"])
            cached = cache.get(key)
            if isinstance(cached, dict) and str(cached.get("translated") or "").strip():
                result[_normal(item["identity"])] = {"translated": str(cached["translated"]), "cached": "true"}
            else:
                pending.append({**item, "cache_key": key})

        if pending:
            base_url = "https://api-free.deepl.com" if api_key.endswith(":fx") else "https://api.deepl.com"
            texts = [
                item["identity"] + (("\nContext: " + item["description"]) if item["description"] else "")
                for item in pending
            ]
            timeout = aiohttp.ClientTimeout(total=25, connect=8)
            try:
                async with aiohttp.ClientSession(timeout=timeout) as client:
                    async with client.post(
                        base_url + "/v2/translate",
                        headers={"Authorization": "DeepL-Auth-Key " + api_key, "Content-Type": "application/json"},
                        json={"text": texts, "target_lang": "ZH"},
                    ) as response:
                        if response.status != 200:
                            if response.status == 403:
                                message = "deepl_auth_failed"
                            elif response.status == 456:
                                message = "deepl_quota_exceeded"
                            elif response.status == 429:
                                message = "deepl_rate_limited"
                            else:
                                message = "deepl_http_" + str(response.status)
                            log.warning("DeepL translation request failed: HTTP %s", response.status)
                            return web.json_response({"error": message}, status=502)
                        data = await response.json()
            except asyncio.TimeoutError:
                return web.json_response({"error": "deepl_timeout"}, status=504)
            except aiohttp.ClientError:
                log.exception("DeepL network request failed")
                return web.json_response({"error": "deepl_network_error"}, status=502)

            translated_items = data.get("translations") if isinstance(data, dict) else None
            if not isinstance(translated_items, list) or len(translated_items) != len(pending):
                return web.json_response({"error": "deepl_invalid_response"}, status=502)
            now = time.time()
            for item, translated_item in zip(pending, translated_items):
                translated = str(translated_item.get("text") or "").strip() if isinstance(translated_item, dict) else ""
                if not translated:
                    continue
                cache[item["cache_key"]] = {
                    "source": item["identity"],
                    "translated": translated,
                    "updated_at": now,
                }
                result[_normal(item["identity"])] = {"translated": translated, "cached": "false"}
            async with _lock:
                latest = _read_store()
                latest_cache = latest.get("translations") if isinstance(latest.get("translations"), dict) else {}
                latest_cache.update(cache)
                if len(latest_cache) > 2000:
                    keep = sorted(latest_cache.items(), key=lambda pair: float((pair[1] or {}).get("updated_at", 0)), reverse=True)[:2000]
                    latest_cache = dict(keep)
                latest["translations"] = latest_cache
                latest["updated_at"] = now
                _write_store(latest)

        return web.json_response({"provider": "DeepL", "translations": result, "cached_count": len(cache)})
    except web.HTTPException:
        raise
    except (ValueError, TypeError) as exc:
        return web.json_response({"error": str(exc) or "invalid_translation_request"}, status=400)
    except Exception as exc:
        log.exception("Unexpected translation service error")
        return web.json_response({"error": str(exc) or "translation_service_failed"}, status=500)

"""Google-first translation with Baidu fallback for unmatched asset references.

API credentials stay on the ComfyUI host and are never returned to browsers.
Translations are cached locally so known identities do not consume API quota again.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import tempfile
import time
import urllib.parse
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
        return {"version": 2, "enabled": False, "google_api_key": "", "baidu_app_id": "",
                "baidu_secret": "", "api_key": "", "translations": {}, "updated_at": 0}
    raw = path.read_bytes()
    if len(raw) > MAX_STORE_BYTES:
        raise ValueError("translation_settings_too_large")
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("translations", {}), dict):
        raise ValueError("translation_settings_corrupt")
    value.setdefault("enabled", False)
    value.setdefault("google_api_key", "")
    value.setdefault("baidu_app_id", "")
    value.setdefault("baidu_secret", "")
    value.setdefault("api_key", "")  # retain the earlier DeepL key as a tertiary fallback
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
    import re
    return re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", value.casefold(), flags=__import__("re").UNICODE)).strip()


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
        "provider": "Google → Baidu",
        "enabled": bool(value.get("enabled")),
        "google_configured": bool(str(value.get("google_api_key") or "").strip()),
        "baidu_configured": bool(str(value.get("baidu_app_id") or "").strip() and str(value.get("baidu_secret") or "").strip()),
        "deepl_configured": bool(str(value.get("api_key") or "").strip()),
        "configured": bool(str(value.get("google_api_key") or "").strip()
                           or (str(value.get("baidu_app_id") or "").strip() and str(value.get("baidu_secret") or "").strip())
                           or str(value.get("api_key") or "").strip()),
        "cached_count": len(value.get("translations") or {}),
    }


async def _google_translate(client: aiohttp.ClientSession, api_key: str, texts: list[str]) -> list[str]:
    form = [("q", item) for item in texts]
    form.extend([("source", "en"), ("target", "zh-CN"), ("format", "text")])
    async with client.post("https://translation.googleapis.com/language/translate/v2",
                           params={"key": api_key}, data=form) as response:
        data = await response.json(content_type=None)
        if response.status != 200:
            error = ((data.get("error") or {}).get("message") if isinstance(data, dict) else "") or "google_http_" + str(response.status)
            raise RuntimeError("google_" + str(error)[:180])
    rows = (data.get("data") or {}).get("translations") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) != len(texts):
        raise RuntimeError("google_invalid_response")
    translated = [html.unescape(str(row.get("translatedText") or "")).strip() for row in rows]
    if any(not item for item in translated):
        raise RuntimeError("google_empty_translation")
    return translated


async def _baidu_translate(client: aiohttp.ClientSession, app_id: str, secret: str, texts: list[str]) -> list[str]:
    translated: list[str] = []
    for text in texts:
        salt = str(int(time.time() * 1000))
        sign = hashlib.md5((app_id + text + salt + secret).encode("utf-8")).hexdigest()
        params = {"q": text, "from": "en", "to": "zh", "appid": app_id, "salt": salt, "sign": sign}
        async with client.get("https://fanyi-api.baidu.com/api/trans/vip/translate", params=params) as response:
            data = await response.json(content_type=None)
            if response.status != 200 or not isinstance(data, dict):
                raise RuntimeError("baidu_http_" + str(response.status))
        rows = data.get("trans_result")
        if not isinstance(rows, list) or not rows:
            code = str(data.get("error_code") or "unknown")
            raise RuntimeError("baidu_api_error_" + code)
        translated.append(" ".join(str(row.get("dst") or "") for row in rows).strip())
    if any(not item for item in translated):
        raise RuntimeError("baidu_empty_translation")
    return translated


async def _deepl_translate(client: aiohttp.ClientSession, api_key: str, texts: list[str]) -> list[str]:
    base_url = "https://api-free.deepl.com" if api_key.endswith(":fx") else "https://api.deepl.com"
    async with client.post(base_url + "/v2/translate",
                           headers={"Authorization": "DeepL-Auth-Key " + api_key, "Content-Type": "application/json"},
                           json={"text": texts, "target_lang": "ZH"}) as response:
        data = await response.json(content_type=None)
        if response.status != 200:
            raise RuntimeError("deepl_http_" + str(response.status))
    rows = data.get("translations") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) != len(texts):
        raise RuntimeError("deepl_invalid_response")
    return [str(row.get("text") or "").strip() for row in rows]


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
        fields = ("google_api_key", "baidu_app_id", "baidu_secret", "api_key")
        for field in fields:
            value = payload.get(field)
            if value is not None and (not isinstance(value, str) or len(value.strip()) > 512):
                raise ValueError("invalid_" + field)
        async with _lock:
            store = _read_store()
            for field in fields:
                value = payload.get(field)
                if isinstance(value, str) and value.strip():
                    store[field] = value.strip()
                elif payload.get("clear_" + field) is True:
                    store[field] = ""
            store["enabled"] = enabled
            store["version"] = 2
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
        if not store.get("enabled"):
            return web.json_response({"error": "translation_not_enabled"}, status=409)
        google_key = str(store.get("google_api_key") or "").strip()
        baidu_app_id = str(store.get("baidu_app_id") or "").strip()
        baidu_secret = str(store.get("baidu_secret") or "").strip()
        deepl_key = str(store.get("api_key") or "").strip()
        if not (google_key or (baidu_app_id and baidu_secret) or deepl_key):
            return web.json_response({"error": "translation_provider_not_configured"}, status=409)
        token_digest = hashlib.sha256((request.headers.get("Authorization", "")).encode("utf-8")).hexdigest()
        if not _rate_limit(token_digest):
            return web.json_response({"error": "translation_rate_limited"}, status=429)

        cache = store.get("translations") if isinstance(store.get("translations"), dict) else {}
        result: dict[str, dict[str, str]] = {}
        pending: list[dict[str, str]] = []
        force = bool(payload.get("force"))
        for item in cleaned:
            key = _cache_key(item["identity"], item["description"])
            cached = cache.get(key)
            if not force and isinstance(cached, dict) and str(cached.get("translated") or "").strip():
                result[_normal(item["identity"])] = {"translated": str(cached["translated"]), "cached": "true", "provider": str(cached.get("provider") or "cache")}
            else:
                pending.append({**item, "cache_key": key})

        provider_used = ""
        if pending:
            texts = [item["identity"] + (("\nContext: " + item["description"]) if item["description"] else "") for item in pending]
            timeout = aiohttp.ClientTimeout(total=25, connect=8)
            failures: list[str] = []
            async with aiohttp.ClientSession(timeout=timeout) as client:
                translated_items: list[str] | None = None
                if google_key:
                    try:
                        translated_items = await _google_translate(client, google_key, texts)
                        provider_used = "Google"
                    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                        failures.append("Google request failed (" + type(exc).__name__ + ")")
                        log.warning("Google Translation failed; trying Baidu fallback (%s)", type(exc).__name__)
                if translated_items is None and baidu_app_id and baidu_secret:
                    try:
                        translated_items = await _baidu_translate(client, baidu_app_id, baidu_secret, texts)
                        provider_used = "Baidu"
                    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                        failures.append("Baidu request failed (" + type(exc).__name__ + ")")
                        log.warning("Baidu Translation failed (%s)", type(exc).__name__)
                if translated_items is None and deepl_key:
                    try:
                        translated_items = await _deepl_translate(client, deepl_key, texts)
                        provider_used = "DeepL"
                    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                        failures.append("DeepL request failed (" + type(exc).__name__ + ")")
                        log.warning("DeepL legacy fallback failed (%s)", type(exc).__name__)
                if translated_items is None:
                    return web.json_response({"error": "translation_providers_failed", "details": failures[-3:]}, status=502)

            now = time.time()
            for item, translated in zip(pending, translated_items):
                if not translated:
                    continue
                cache[item["cache_key"]] = {
                    "source": item["identity"], "translated": translated,
                    "provider": provider_used, "updated_at": now,
                }
                result[_normal(item["identity"])] = {"translated": translated, "cached": "false", "provider": provider_used}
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

        return web.json_response({"provider": provider_used or "cache", "translations": result, "cached_count": len(cache)})
    except web.HTTPException:
        raise
    except (ValueError, TypeError) as exc:
        return web.json_response({"error": str(exc) or "invalid_translation_request"}, status=400)
    except asyncio.TimeoutError:
        return web.json_response({"error": "translation_timeout"}, status=504)
    except aiohttp.ClientError:
        log.exception("Translation network request failed")
        return web.json_response({"error": "translation_network_error"}, status=502)
    except Exception as exc:
        log.exception("Unexpected translation service error")
        return web.json_response({"error": str(exc) or "translation_service_failed"}, status=500)

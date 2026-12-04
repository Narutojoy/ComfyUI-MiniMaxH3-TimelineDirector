"""Direct mobile submission and targeted interruption for Timeline Director V2."""
from __future__ import annotations

import copy
import json
import logging
import time
import uuid
from typing import Any

import asyncio
from aiohttp import web
import execution
from comfy_execution.progress import ProgressHandler, get_progress_state
from server import PromptServer

from .mobile_snapshot import _locks as _snapshot_locks, _snapshot_path
from .mobile_sync import _broadcast, _get_session, _lock, _sessions, _valid_state

log = logging.getLogger("MiniMaxH3TimelineDirector.MobileExecution")
MAX_COMMAND_BYTES = 4096

# Per-prompt sampler accounting. VAE, decode, mux and file-save progress is ignored.
# Finite Segment Sampler expands at runtime, so its actual sampler children are
# discovered through ComfyUI's DynamicPrompt parent-node relationship.
_sampler_nodes_by_prompt: dict[str, set[str]] = {}
_sampler_values_by_prompt: dict[str, dict[str, tuple[float, float]]] = {}
_finite_sampler_parents_by_prompt: dict[str, set[str]] = {}
_EXPANDED_SAMPLER_TYPES = {
    "SamplerCustomAdvanced",
    "MiniMaxH3TimelineSelfLiftSampler",
}


def _register_sampler_nodes(prompt_id: str, prompt: dict[str, Any]) -> None:
    sampler_steps: dict[str, float] = {}
    finite_parents: set[str] = set()
    for node_id, node in prompt.items():
        if not isinstance(node, dict):
            continue
        class_type = node.get("class_type")
        if not isinstance(class_type, str):
            continue
        node_key = str(node_id)
        if class_type == "MiniMaxH3FiniteSegmentSampler":
            finite_parents.add(node_key)
            continue
        # Count only nodes that perform sampling. Do not include sampler
        # selector/helper nodes whose names also contain "sampler".
        if class_type not in {"KSampler", "KSamplerAdvanced", "SamplerCustom", "SamplerCustomAdvanced"}:
            continue
        inputs = node.get("inputs")
        steps = inputs.get("steps") if isinstance(inputs, dict) else None
        if isinstance(steps, (int, float)) and not isinstance(steps, bool) and steps > 0:
            sampler_steps[node_key] = float(steps)
        else:
            sampler_steps[node_key] = 0.0
    sampler_ids = set(sampler_steps)
    _sampler_nodes_by_prompt[prompt_id] = sampler_ids
    _finite_sampler_parents_by_prompt[prompt_id] = finite_parents
    # Preseed known step counts so the first sampler does not temporarily
    # report 100% before a later sampler node starts. Expanded finite-sampler
    # children are preseeded together when the first child reports progress.
    _sampler_values_by_prompt[prompt_id] = {
        node_id: (0.0, steps) for node_id, steps in sampler_steps.items() if steps > 0
    }
    while len(_sampler_nodes_by_prompt) > 128:
        oldest = next(iter(_sampler_nodes_by_prompt))
        _sampler_nodes_by_prompt.pop(oldest, None)
        _sampler_values_by_prompt.pop(oldest, None)
        _finite_sampler_parents_by_prompt.pop(oldest, None)


class _MobileSamplerProgressHandler(ProgressHandler):
    """Forward native ComfyUI sampler progress to its owning mobile session."""

    def __init__(self):
        super().__init__("m3td_mobile_sampler")

    def start_handler(self, node_id, state, prompt_id):
        # The start callback may not contain a valid step maximum yet.
        # Preseeded graph totals are authoritative; the first update callback
        # will move the progress bar. Avoid replacing a known total with 1
        # and producing a misleading initial percentage.
        return

    def update_handler(self, node_id, value, max_value, state, prompt_id, image=None):
        _route_sampler_progress(prompt_id, node_id, value, max_value, "running")

    def finish_handler(self, node_id, state, prompt_id):
        node_key = str(node_id)
        known = _sampler_values_by_prompt.get(str(prompt_id), {}).get(node_key)
        maximum = known[1] if known and known[1] > 0 else state.get("max", 1)
        _route_sampler_progress(prompt_id, node_id, maximum, maximum, "finished")


def _deliver_sampler_progress(prompt_id: str, node_id: str, value: float, max_value: float, phase: str) -> None:
    from .mobile_sync import _sessions

    if not isinstance(prompt_id, str) or not prompt_id:
        return
    try:
        value = float(value)
        max_value = float(max_value)
    except (TypeError, ValueError):
        return
    if not (max_value > 0):
        return

    sampler_ids = _sampler_nodes_by_prompt.get(prompt_id)
    if sampler_ids is None:
        return
    node_key = str(node_id)

    # MiniMaxH3FiniteSegmentSampler expands into ephemeral graph nodes. Their
    # IDs are runtime-generated, so resolve ownership via ComfyUI's supported
    # DynamicPrompt API rather than guessing an ID prefix.
    if node_key not in sampler_ids:
        finite_parents = _finite_sampler_parents_by_prompt.get(prompt_id, set())
        if not finite_parents:
            return
        try:
            registry = get_progress_state()
            dynprompt = getattr(registry, "dynprompt", None)
            if getattr(registry, "prompt_id", None) != prompt_id or dynprompt is None:
                return
            parent_id = dynprompt.get_parent_node_id(node_key)
            if parent_id not in finite_parents:
                return
            current_node = dynprompt.get_node(node_key)
            if current_node.get("class_type") not in _EXPANDED_SAMPLER_TYPES:
                return

            # The finite sampler expands every enabled segment in one graph.
            # Register all of its sampler children now, before counting the
            # first callback, so the progress denominator includes every
            # segment from the outset (not only the currently running one).
            values = _sampler_values_by_prompt.setdefault(prompt_id, {})
            for candidate_id in dynprompt.all_node_ids():
                if dynprompt.get_parent_node_id(candidate_id) != parent_id:
                    continue
                candidate = dynprompt.get_node(candidate_id)
                if candidate.get("class_type") not in _EXPANDED_SAMPLER_TYPES:
                    continue
                candidate_key = str(candidate_id)
                sampler_ids.add(candidate_key)
                if candidate_key not in values or values[candidate_key][1] <= 0:
                    values[candidate_key] = (0.0, max_value)
        except Exception:
            log.debug("Unable to resolve expanded finite sampler progress node %s", node_key, exc_info=True)
            return
        if node_key not in sampler_ids:
            return

    # Combine sampler nodes as one weighted sequence. SelfLift's low/high
    # callbacks already use one continuous step index and one full-step maximum.
    values = _sampler_values_by_prompt.setdefault(prompt_id, {})
    previous = values.get(node_key)
    # Keep a graph-derived maximum when available. Progress callbacks can
    # expose transient/local maxima that differ from the node's configured
    # step count; replacing the preseeded maximum causes false jumps.
    effective_max = previous[1] if previous and previous[1] > 0 else max_value
    values[node_key] = (max(0.0, min(value, effective_max)), effective_max)
    total_max = sum(item[1] for item in values.values())
    total_value = sum(item[0] for item in values.values())
    if not (total_max > 0):
        return
    percent = max(0, min(100, round(total_value / total_max * 100)))
    for session in tuple(_sessions.values()):
        if prompt_id not in session.prompt_ids:
            continue
        progress = {
            "prompt_id": prompt_id,
            "node": node_key[:128],
            "value": total_value,
            "max": total_max,
            "percent": percent,
            "sampler_phase": phase,
        }
        session.sampler_progress = progress
        message = dict(session.execution_status or {})
        message.update({
            "type": "execution_status",
            "status": "running",
            **progress,
        })
        session.execution_status = message
        loop = getattr(PromptServer.instance, "loop", None)
        if loop is not None and not loop.is_closed():
            loop.create_task(_broadcast(session, message))


def _route_sampler_progress(prompt_id: str, node_id: str, value: float, max_value: float, phase: str) -> None:
    """Schedule worker-thread progress callbacks on ComfyUI's event loop."""
    loop = getattr(PromptServer.instance, "loop", None)
    if loop is None or loop.is_closed():
        return

    def deliver():
        try:
            loop.create_task(_deliver_sampler_progress(
                str(prompt_id), str(node_id), value, max_value, phase
            ))
        except Exception:
            log.exception("Unable to schedule mobile sampler progress delivery")

    try:
        loop.call_soon_threadsafe(deliver)
    except RuntimeError:
        log.debug("ComfyUI event loop is stopping; dropping mobile sampler progress")


# execution.py imports add_progress_handler into its module namespace. Wrap that
# registration point so our handler is added after the per-prompt registry reset
# and alongside ComfyUI's WebUI handler, without editing ComfyUI core files.
if not getattr(execution.add_progress_handler, "_m3td_mobile_wrapped", False):
    _original_add_progress_handler = execution.add_progress_handler

    def _add_progress_handler_with_mobile(handler):
        _original_add_progress_handler(handler)
        if getattr(handler, "name", "") == "webui":
            _original_add_progress_handler(_MobileSamplerProgressHandler())

    _add_progress_handler_with_mobile._m3td_mobile_wrapped = True
    execution.add_progress_handler = _add_progress_handler_with_mobile


async def _read_command(request: web.Request) -> dict[str, Any]:
    if request.content_length is not None and request.content_length > MAX_COMMAND_BYTES:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_COMMAND_BYTES, actual_size=request.content_length)
    raw = await request.read()
    if len(raw) > MAX_COMMAND_BYTES:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_COMMAND_BYTES, actual_size=len(raw))
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("request body must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    return payload


def _queue_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, (tuple, list)) or len(item) < 2:
        return None
    prompt_id = item[1]
    if not isinstance(prompt_id, str):
        return None
    extra = item[3] if len(item) > 3 and isinstance(item[3], dict) else {}
    return {
        "prompt_id": prompt_id[:128],
        "label": "手机导演台任务",
        "number": item[0] if isinstance(item[0], (int, float)) else 0,
        "create_time": extra.get("create_time", 0),
    }


def _queue_status(prompt_server) -> dict[str, list[dict[str, Any]]]:
    running, pending = prompt_server.prompt_queue.get_current_queue_volatile()
    return {
        "queue_running": [item for raw in running if (item := _queue_item(raw))],
        "queue_pending": [item for raw in pending if (item := _queue_item(raw))],
    }


async def _publish_queue(session, prompt_server) -> None:
    status = _queue_status(prompt_server)
    session.queue_status = status
    await _broadcast(session, {"type": "queue_status", **status})


def _build_prompt_from_snapshot(session, expected_snapshot_revision: int) -> tuple[dict[str, Any], dict[str, Any]]:
    path = _snapshot_path(session.node_uuid)
    if not path.is_file():
        raise FileNotFoundError("workflow_snapshot_missing")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError("stored_snapshot_corrupt") from exc
    if not isinstance(record, dict) or record.get("node_uuid") != session.node_uuid:
        raise ValueError("snapshot_identity_mismatch")
    current_revision = record.get("snapshot_revision")
    if not isinstance(current_revision, int) or current_revision != expected_snapshot_revision:
        raise RuntimeError("snapshot_revision_conflict")
    output = record.get("output")
    if not isinstance(output, dict) or not output:
        raise ValueError("snapshot_api_prompt_missing")

    execution_node_id = str(record.get("execution_node_id") or "")
    node = output.get(execution_node_id)
    if not isinstance(node, dict) or node.get("class_type") not in {
        "MiniMaxH3TimelinePlanner", "MiniMaxH3TimelineDirector"
    }:
        raise ValueError("snapshot_director_node_missing")
    inputs = node.get("inputs")
    if not isinstance(inputs, dict) or "timeline_data" not in inputs:
        raise ValueError("snapshot_timeline_data_missing")

    # The mobile/desktop Director state is the canonical editable timeline
    # payload. Apply it to a private copy of the saved API graph so the phone
    # can run without a browser relay and without mutating the stored snapshot.
    state = _valid_state(session.state)
    execution_state = copy.deepcopy(state)
    execution_state["_m3td_mobile_node_uuid"] = session.node_uuid
    prompt = copy.deepcopy(output)
    prompt_node = prompt[execution_node_id]
    prompt_inputs = prompt_node["inputs"]
    prompt_inputs["timeline_data"] = json.dumps(
        execution_state, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    selection = state.get("selection")
    if isinstance(selection, dict):
        duration = selection.get("duration")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            prompt_inputs["generation_seconds"] = float(duration)
    return prompt, record


@PromptServer.instance.routes.post("/minimax_h3_timeline/mobile/run")
async def mobile_run(request: web.Request) -> web.Response:
    try:
        session = await _get_session(request)
        payload = await _read_command(request)
        expected_revision = payload.get("expected_revision")
        expected_snapshot_revision = payload.get("expected_snapshot_revision")
        request_id = str(payload.get("request_id") or "")
        uuid.UUID(request_id)
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool):
            raise ValueError("expected_revision must be an integer")
        if not isinstance(expected_snapshot_revision, int) or isinstance(expected_snapshot_revision, bool):
            raise ValueError("expected_snapshot_revision must be an integer")
        if request_id in session.run_requests:
            existing_prompt_id = session.run_requests[request_id]
            return web.json_response({"ok": True, "status": "already_queued", "prompt_id": existing_prompt_id, "revision": session.revision})
        if expected_revision != session.revision:
            return web.json_response({
                "error": "revision_conflict",
                "revision": session.revision,
                "state": session.state,
            }, status=409)
        prompt, snapshot = _build_prompt_from_snapshot(session, expected_snapshot_revision)
    except web.HTTPException:
        raise
    except FileNotFoundError as exc:
        return web.json_response({"error": str(exc)}, status=404)
    except RuntimeError as exc:
        if str(exc) == "snapshot_revision_conflict":
            return web.json_response({"error": str(exc)}, status=409)
        return web.json_response({"error": str(exc)}, status=400)
    except (ValueError, TypeError, AttributeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)

    # Reuse the same validation and queue semantics as ComfyUI's native
    # POST /prompt handler. Never enqueue an unvalidated API prompt.
    prompt_server = PromptServer.instance
    try:
        prompt_request = prompt_server.trigger_on_prompt({"prompt": prompt})
        if isinstance(prompt_request, dict) and isinstance(prompt_request.get("prompt"), dict):
            prompt = prompt_request["prompt"]
        prompt_server.node_replace_manager.apply_replacements(prompt)
        prompt_id = str(uuid.uuid4())
        valid = await execution.validate_prompt(prompt_id, prompt, None)
    except Exception as exc:
        log.exception("Mobile prompt validation failed")
        return web.json_response({"error": "prompt_validation_exception", "message": str(exc)[:500]}, status=500)

    if not valid[0]:
        return web.json_response({"error": valid[1], "node_errors": valid[3]}, status=400)

    extra_data: dict[str, Any] = {
        "create_time": int(time.time() * 1000),
        "m3td_mobile_node_uuid": session.node_uuid,
        "m3td_snapshot_revision": snapshot["snapshot_revision"],
        "m3td_director_revision": session.revision,
        "comfy_usage_source": "m3td-mobile-director",
    }
    sensitive = {}
    for key in execution.SENSITIVE_EXTRA_DATA_KEYS:
        if key in extra_data:
            sensitive[key] = extra_data.pop(key)

    snapshot_lock = _snapshot_locks.setdefault(session.node_uuid, asyncio.Lock())
    async with snapshot_lock:
        try:
            latest_snapshot = json.loads(_snapshot_path(session.node_uuid).read_text(encoding="utf-8"))
        except Exception:
            return web.json_response({"error": "stored_snapshot_unavailable"}, status=409)
        if latest_snapshot.get("snapshot_revision") != expected_snapshot_revision:
            return web.json_response({"error": "snapshot_revision_conflict"}, status=409)
        async with _lock:
            if not any(item is session for item in _sessions.values()):
                raise web.HTTPUnauthorized(text="Pairing was replaced or revoked")
            if expected_revision != session.revision:
                return web.json_response({
                    "error": "revision_conflict",
                    "revision": session.revision,
                    "state": session.state,
                }, status=409)
            if request_id in session.run_requests:
                existing_prompt_id = session.run_requests[request_id]
                return web.json_response({"ok": True, "status": "already_queued", "prompt_id": existing_prompt_id, "revision": session.revision})
            number = prompt_server.number
            prompt_server.number += 1
            _register_sampler_nodes(prompt_id, prompt)
            prompt_server.prompt_queue.put((number, prompt_id, prompt, extra_data, valid[2], sensitive))
            session.prompt_ids.add(prompt_id)
            session.run_requests[request_id] = prompt_id
            if len(session.run_requests) > 128:
                session.run_requests.pop(next(iter(session.run_requests)))
            session.active_prompt_id = prompt_id
            session.sampler_progress = {}
            session.execution_status = {
                "type": "execution_status",
                "status": "queued",
                "prompt_id": prompt_id,
                "snapshot_revision": snapshot["snapshot_revision"],
                "revision": session.revision,
            }
    await _broadcast(session, session.execution_status)
    await _publish_queue(session, prompt_server)
    return web.json_response({
        "ok": True,
        "status": "queued",
        "prompt_id": prompt_id,
        "number": number,
        "snapshot_revision": snapshot["snapshot_revision"],
        "revision": session.revision,
        "node_errors": valid[3],
    })


@PromptServer.instance.routes.get("/minimax_h3_timeline/mobile/status")
async def mobile_status(request: web.Request) -> web.Response:
    try:
        session = await _get_session(request)
    except web.HTTPException:
        raise

    prompt_server = PromptServer.instance
    running, pending = prompt_server.prompt_queue.get_current_queue_volatile()
    queue_status = {
        "queue_running": [item for raw in running if (item := _queue_item(raw))],
        "queue_pending": [item for raw in pending if (item := _queue_item(raw))],
    }
    previous_queue_status = session.queue_status
    previous_execution_status = dict(session.execution_status)

    owned_running = []
    owned_pending = []
    for raw in running:
        item = _queue_item(raw)
        if item and item["prompt_id"] in session.prompt_ids:
            owned_running.append(item)
    for raw in pending:
        item = _queue_item(raw)
        if item and item["prompt_id"] in session.prompt_ids:
            owned_pending.append(item)

    next_item = owned_running[0] if owned_running else (
        min(owned_pending, key=lambda item: item.get("number", 0)) if owned_pending else None
    )
    if next_item:
        prompt_id = next_item["prompt_id"]
        session.active_prompt_id = prompt_id
        current = session.execution_status
        if owned_running:
            if current.get("prompt_id") != prompt_id or current.get("status") not in {"running", "stopping"}:
                session.execution_status = {
                    "type": "execution_status",
                    "status": "running",
                    "prompt_id": prompt_id,
                }
        elif current.get("prompt_id") != prompt_id or current.get("status") != "queued":
            session.execution_status = {
                "type": "execution_status",
                "status": "queued",
                "prompt_id": prompt_id,
            }
    elif session.active_prompt_id:
        prompt_id = session.active_prompt_id
        history = prompt_server.prompt_queue.get_history(
            prompt_id=prompt_id, map_function=lambda item: item
        )
        entry = history.get(prompt_id) if isinstance(history, dict) else None
        if isinstance(entry, dict):
            status_data = entry.get("status") or {}
            status_str = str(status_data.get("status_str") or "").lower()
            if session.execution_status.get("status") == "stopping":
                terminal_status = "interrupted"
            elif status_str == "success" or status_data.get("completed") is True:
                terminal_status = "completed"
            else:
                terminal_status = "failed"
            session.execution_status = {
                "type": "execution_status",
                "status": terminal_status,
                "prompt_id": prompt_id,
            }
            session.active_prompt_id = ""
    session.queue_status = queue_status
    if queue_status != previous_queue_status:
        await _broadcast(session, {"type": "queue_status", **queue_status})
    if session.execution_status != previous_execution_status:
        await _broadcast(session, session.execution_status)
    return web.json_response({
        "node_uuid": session.node_uuid,
        "revision": session.revision,
        "snapshot_revision": session.snapshot_revision,
        "queue_status": queue_status,
        "execution_status": session.execution_status,
    })


@PromptServer.instance.routes.post("/minimax_h3_timeline/mobile/interrupt")
async def mobile_interrupt(request: web.Request) -> web.Response:
    try:
        session = await _get_session(request)
        payload = await _read_command(request)
        prompt_id = str(payload.get("prompt_id") or session.active_prompt_id or "")
        uuid.UUID(prompt_id)
    except web.HTTPException:
        raise
    except (ValueError, TypeError, AttributeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)

    owned = getattr(session, "prompt_ids", set())
    if prompt_id not in owned:
        return web.json_response({"error": "prompt_not_owned_by_session"}, status=403)

    prompt_server = PromptServer.instance
    running = prompt_server.prompt_queue.interrupt_if_running(prompt_id)
    if running:
        session.execution_status = {
            "type": "execution_status",
            "status": "stopping",
            "prompt_id": prompt_id,
        }
        await _broadcast(session, session.execution_status)
        await _publish_queue(session, prompt_server)
        return web.json_response({"ok": True, "status": "interrupt_requested", "prompt_id": prompt_id})

    removed = prompt_server.prompt_queue.delete_queue_item(lambda item: len(item) > 1 and item[1] == prompt_id)
    if removed:
        session.execution_status = {
            "type": "execution_status",
            "status": "interrupted",
            "prompt_id": prompt_id,
        }
        if getattr(session, "active_prompt_id", None) == prompt_id:
            session.active_prompt_id = ""
        await _broadcast(session, session.execution_status)
        await _publish_queue(session, prompt_server)
        return web.json_response({"ok": True, "status": "removed_from_queue", "prompt_id": prompt_id})

    return web.json_response({"ok": False, "status": "not_active", "prompt_id": prompt_id}, status=409)

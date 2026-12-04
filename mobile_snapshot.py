"""Persistent workflow/API-prompt snapshots for the standalone mobile director."""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import tempfile
import time
import uuid
import hashlib
import secrets
from pathlib import Path
from typing import Any

import folder_paths
from aiohttp import web
from server import PromptServer

from . import mobile_sync as _mobile_sync
from .mobile_sync import _get_session

log = __import__("logging").getLogger("MiniMaxH3TimelineDirector.MobileSnapshot")

MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024
_NODE_ID_RE = re.compile(r"^[0-9]{1,20}$")
_locks: dict[str, asyncio.Lock] = {}


def _snapshot_dir() -> Path:
    # ComfyUI's user directory survives custom-node updates and is separate
    # from the plugin source tree.
    return Path(folder_paths.get_user_directory()) / "m3td_mobile_director" / "snapshots"


def _snapshot_path(node_uuid: str) -> Path:
    return _snapshot_dir() / (str(uuid.UUID(node_uuid)) + ".json")


def _validate_workflow_path(value: Any) -> str:
    """Accept only a relative JSON path inside ComfyUI's workflows directory."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError("workflow_path_missing_or_invalid")
    if "\\" in value or value.startswith("/") or "\x00" in value:
        raise ValueError("workflow_path_missing_or_invalid")
    parts = value.split("/")
    if len(parts) < 2 or parts[0] != "workflows" or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("workflow_path_must_be_inside_workflows")
    if not value.lower().endswith(".json"):
        raise ValueError("workflow_path_must_be_json")
    return value


def _require_desktop_snapshot_writer(request: web.Request, session) -> None:
    """Only the paired desktop credential may register a filesystem target."""
    token = _mobile_sync._token_from_request(request)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if not secrets.compare_digest(session.token_hash, digest):
        raise web.HTTPForbidden(text="Only the paired desktop can register the workflow save target")


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _validate_snapshot(payload: Any, expected_uuid: str) -> tuple[dict[str, Any], dict[str, Any], str, str, str | None]:
    if not isinstance(payload, dict):
        raise ValueError('snapshot body must be a JSON object')
    workflow = payload.get('workflow')
    output = payload.get('output')
    if not isinstance(workflow, dict) or not isinstance(output, dict):
        raise ValueError('workflow and output must both be JSON objects')
    if not isinstance(workflow.get('nodes'), list) or not workflow['nodes']:
        raise ValueError('workflow.nodes is missing or empty')
    if not output:
        raise ValueError('API prompt output is empty')

    identity_matches = []
    for node in workflow['nodes']:
        if not isinstance(node, dict):
            continue
        properties = node.get('properties')
        if isinstance(properties, dict) and str(properties.get('m3tdMobileUuid') or '') == expected_uuid:
            identity_matches.append(node)
    if len(identity_matches) != 1:
        raise ValueError('snapshot must contain exactly one Director node with this pairing UUID (found %d)' % len(identity_matches))

    identity_node = identity_matches[0]
    execution_node_id = str(identity_node.get('id') or '')
    if not _NODE_ID_RE.fullmatch(execution_node_id):
        raise ValueError('paired Director node has an invalid workflow node ID')
    api_node = output.get(execution_node_id)
    if not isinstance(api_node, dict) or not isinstance(api_node.get('class_type'), str):
        raise ValueError('paired Director node is missing from the API prompt graph')
    node_class_type = str(api_node['class_type'])
    if node_class_type not in {'MiniMaxH3TimelinePlanner', 'MiniMaxH3TimelineDirector'}:
        raise ValueError('paired node is not a supported Timeline Director/Planner node')

    for node_id, node in output.items():
        if not isinstance(node_id, str) or not _NODE_ID_RE.fullmatch(node_id):
            raise ValueError('API prompt contains an invalid node ID')
        if not isinstance(node, dict) or not isinstance(node.get('class_type'), str):
            raise ValueError('API prompt node %s is malformed' % node_id)

    requested_execution_id = str(payload.get('execution_node_id') or execution_node_id)
    if requested_execution_id != execution_node_id:
        raise ValueError('execution_node_id does not match the paired Director node')
    planner_node_id = execution_node_id if node_class_type == 'MiniMaxH3TimelinePlanner' else None
    requested_planner = str(payload.get('planner_node_id') or '')
    if requested_planner and requested_planner != planner_node_id:
        raise ValueError('planner_node_id does not match the paired Planner node')

    snapshot = {
        'workflow': workflow,
        'output': output,
        'execution_node_id': execution_node_id,
        'planner_node_id': planner_node_id,
        'node_class_type': node_class_type,
        'captured_at': time.time(),
        'format': 'comfyui-graph-to-prompt-v1',
    }
    if len(_json_bytes(snapshot)) > MAX_SNAPSHOT_BYTES:
        raise ValueError('workflow snapshot exceeds the 64 MiB limit')
    return workflow, output, execution_node_id, node_class_type, planner_node_id

async def _read_payload(request: web.Request) -> dict[str, Any]:
    if request.content_length is not None and request.content_length > MAX_SNAPSHOT_BYTES:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_SNAPSHOT_BYTES, actual_size=request.content_length)
    raw = await request.read()
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_SNAPSHOT_BYTES, actual_size=len(raw))
    try:
        value = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("request body must be valid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("request body must be a JSON object")
    return value


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".snapshot-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


async def _get_snapshot_session(request: web.Request):
    return await _get_session(request)


@PromptServer.instance.routes.put("/minimax_h3_timeline/mobile/snapshot")
async def mobile_snapshot_put(request: web.Request) -> web.Response:
    try:
        session = await _get_snapshot_session(request)
        payload = await _read_payload(request)
        _require_desktop_snapshot_writer(request, session)
        workflow_path = _validate_workflow_path(payload.get("workflow_path"))
        expected = payload.get("expected_snapshot_revision")
        if not isinstance(expected, int) or isinstance(expected, bool) or expected < 0:
            raise ValueError("expected_snapshot_revision must be a non-negative integer")
        workflow, output, execution_id, node_class_type, planner_id = _validate_snapshot(payload, session.node_uuid)
    except web.HTTPException:
        raise
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    lock = _locks.setdefault(session.node_uuid, asyncio.Lock())
    async with lock:
        path = _snapshot_path(session.node_uuid)
        current_revision = 0
        existing_workflow_path = ""
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
                current_revision = int(existing.get("snapshot_revision", 0))
                existing_workflow_path = str(existing.get("workflow_path") or "")
            except Exception:
                log.exception("Unable to read existing snapshot metadata for %s", session.node_uuid)
                return web.json_response({"error": "stored_snapshot_corrupt"}, status=500)
        # Bind the save target to the first snapshot of this pairing. A copied
        # Director node can carry the same UUID into another workflow; do not
        # silently retarget an existing phone session to that different file.
        # An explicit re-pair creates a fresh session and may register a new path.
        if existing_workflow_path and existing_workflow_path != workflow_path and session.snapshot_revision > 0:
            return web.json_response({"error": "workflow_target_changed_repair_required"}, status=409)
        if expected != current_revision:
            return web.json_response({
                "error": "snapshot_revision_conflict",
                "snapshot_revision": current_revision,
            }, status=409)

        next_revision = current_revision + 1
        record = {
            "node_uuid": session.node_uuid,
            "workflow_path": workflow_path,
            "planner_node_id": planner_id,
            "execution_node_id": execution_id,
            "node_class_type": node_class_type,
            "snapshot_revision": next_revision,
            "updated_at": time.time(),
            "workflow": workflow,
            "output": output,
            "format": "comfyui-graph-to-prompt-v1",
        }
        try:
            _atomic_write(path, _json_bytes(record))
        except Exception:
            log.exception("Unable to persist workflow snapshot for %s", session.node_uuid)
            return web.json_response({"error": "snapshot_persist_failed"}, status=500)

    async with _mobile_sync._lock:
        if any(item is session for item in _mobile_sync._sessions.values()):
            session.planner_node_id = planner_id or ""
            session.snapshot_revision = next_revision

    await _mobile_sync._broadcast(session, {
        "type": "snapshot",
        "snapshot_revision": next_revision,
        "planner_node_id": planner_id,
        "execution_node_id": execution_id,
        "updated_at": record["updated_at"],
    })
    return web.json_response({
        "ok": True,
        "node_uuid": session.node_uuid,
        "planner_node_id": planner_id,
        "execution_node_id": execution_id,
        "snapshot_revision": next_revision,
        "updated_at": record["updated_at"],
    })


def _workflow_with_mobile_state(record: dict[str, Any], session) -> dict[str, Any]:
    """Return a portable ComfyUI graph workflow with the latest mobile timeline embedded."""
    workflow = copy.deepcopy(record.get("workflow"))
    if not isinstance(workflow, dict) or not isinstance(workflow.get("nodes"), list):
        raise ValueError("stored_workflow_graph_missing")

    execution_id = str(record.get("execution_node_id") or "")
    matches = [
        node for node in workflow["nodes"]
        if isinstance(node, dict) and str(node.get("id") or "") == execution_id
    ]
    if len(matches) != 1:
        raise ValueError("director_node_missing_from_workflow")
    node = matches[0]
    properties = node.get("properties")
    if not isinstance(properties, dict) or str(properties.get("m3tdMobileUuid") or "") != session.node_uuid:
        raise ValueError("director_node_identity_mismatch")

    state = _mobile_sync._valid_state(session.state)
    timeline_json = json.dumps(state, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    selection = state.get("selection")
    duration = None
    if isinstance(selection, dict):
        raw_duration = selection.get("duration")
        if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool):
            duration = float(raw_duration)

    values = node.get("widgets_values")
    named_values = node.get("widgets_values_named")
    updated = False

    # Newer ComfyUI graph serializers may store widget values by name. Prefer
    # that representation because graph input socket metadata is not guaranteed
    # to include the legacy LiteGraph "widget" descriptor.
    if isinstance(named_values, dict):
        named_values["timeline_data"] = timeline_json
        if duration is not None and "generation_seconds" in named_values:
            named_values["generation_seconds"] = duration
        updated = True

    if isinstance(values, list):
        widget_names = []
        for input_item in node.get("inputs", []):
            if not isinstance(input_item, dict):
                continue
            widget = input_item.get("widget")
            # Only legacy widget descriptors map 1:1 to widgets_values. Plain
            # socket names also include force_input connections and would shift
            # the widget-array indices on io.Schema nodes.
            if isinstance(widget, dict):
                name = str(widget.get("name") or input_item.get("name") or "")
                if name:
                    widget_names.append(name)

        timeline_index = widget_names.index("timeline_data") if "timeline_data" in widget_names else None
        duration_index = widget_names.index("generation_seconds") if "generation_seconds" in widget_names else None

        # ComfyUI's newer io.Schema nodes can serialize the widget array without
        # legacy per-input widget descriptors. Their visible widget order follows
        # the declared schema order (force_input sockets are not widgets).
        if timeline_index is None:
            schema_widget_orders = {
                "MiniMaxH3TimelinePlanner": ["width", "height", "generation_seconds", "timeline_data"],
                "MiniMaxH3TimelineDirector": ["prompt", "width", "height", "generation_seconds", "ref_image_size", "timeline_data"],
            }
            schema_order = schema_widget_orders.get(str(record.get("node_class_type") or ""))
            if schema_order and len(values) >= len(schema_order):
                timeline_index = schema_order.index("timeline_data")
                duration_index = schema_order.index("generation_seconds")

        if timeline_index is None or timeline_index >= len(values):
            if not updated:
                raise ValueError("timeline_data_widget_not_found_in_workflow")
        else:
            values[timeline_index] = timeline_json
            updated = True
            if duration is not None and duration_index is not None and duration_index < len(values):
                values[duration_index] = duration

    if not updated:
        raise ValueError("workflow_has_no_serialized_timeline_widget")
    return workflow


@PromptServer.instance.routes.post("/minimax_h3_timeline/mobile/workflow/save")
async def mobile_workflow_save(request: web.Request) -> web.Response:
    """Save the latest mobile-edited graph directly into ComfyUI's user workflows."""
    try:
        session = await _get_snapshot_session(request)
    except web.HTTPException:
        raise

    path = _snapshot_path(session.node_uuid)
    if not path.is_file():
        return web.json_response({"error": "workflow_snapshot_missing"}, status=404)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("node_uuid") != session.node_uuid:
            raise ValueError("snapshot_identity_mismatch")
        workflow = _workflow_with_mobile_state(record, session)
        payload = _json_bytes(workflow)

        # Resolve the current ComfyUI user through its own UserManager. This
        # keeps multi-user storage correct and prevents writing outside userdata.
        user_manager = getattr(PromptServer.instance, "user_manager", None)
        get_user_filepath = getattr(user_manager, "get_request_user_filepath", None)
        if not callable(get_user_filepath):
            raise ValueError("comfyui_user_workflow_storage_unavailable")
        relative_path = _validate_workflow_path(record.get("workflow_path"))
        destination = get_user_filepath(request, relative_path)
        if not destination:
            raise ValueError("comfyui_workflow_save_path_unavailable")
        destination_path = Path(destination)
        if not destination_path.is_file():
            raise ValueError("original_workflow_file_not_found")
        _atomic_write(destination_path, payload)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        log.exception("Unable to save mobile workflow for %s", session.node_uuid)
        return web.json_response({"error": str(exc) or "workflow_save_failed"}, status=500)

    log.info("Saved mobile workflow for %s to %s", session.node_uuid, destination_path)
    return web.json_response({
        "ok": True,
        "saved_to": relative_path,
        "size": len(payload),
        "updated_at": time.time(),
    })


@PromptServer.instance.routes.get("/minimax_h3_timeline/mobile/workflow/export")
async def mobile_workflow_export(request: web.Request) -> web.Response:
    try:
        session = await _get_snapshot_session(request)
    except web.HTTPException:
        raise

    path = _snapshot_path(session.node_uuid)
    if not path.is_file():
        return web.json_response({"error": "workflow_snapshot_missing"}, status=404)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("node_uuid") != session.node_uuid:
            raise ValueError("snapshot_identity_mismatch")
        workflow = _workflow_with_mobile_state(record, session)
        payload = _json_bytes(workflow)
    except (OSError, ValueError, TypeError) as exc:
        log.exception("Unable to export mobile workflow for %s", session.node_uuid)
        return web.json_response({"error": str(exc) or "workflow_export_failed"}, status=500)

    filename = "MiniMax_H3_Timeline_Director_" + session.node_uuid[:8] + ".json"
    return web.Response(
        body=payload,
        content_type="application/json",
        headers={
            "Content-Disposition": 'attachment; filename="' + filename + '"',
            "Cache-Control": "no-store",
        },
    )


@PromptServer.instance.routes.get("/minimax_h3_timeline/mobile/snapshot")
async def mobile_snapshot_get(request: web.Request) -> web.Response:
    try:
        session = await _get_snapshot_session(request)
    except web.HTTPException:
        raise
    path = _snapshot_path(session.node_uuid)
    if not path.exists():
        return web.json_response({
            "node_uuid": session.node_uuid,
            "snapshot_revision": 0,
            "snapshot": None,
        })
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        log.exception("Unable to read workflow snapshot for %s", session.node_uuid)
        return web.json_response({"error": "stored_snapshot_corrupt"}, status=500)
    return web.json_response({
        "node_uuid": session.node_uuid,
        "planner_node_id": record.get("planner_node_id"),
        "execution_node_id": record.get("execution_node_id"),
        "node_class_type": record.get("node_class_type"),
        "snapshot_revision": int(record.get("snapshot_revision", 0)),
        "updated_at": record.get("updated_at"),
        "snapshot": record,
    })

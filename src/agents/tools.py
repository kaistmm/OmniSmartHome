from __future__ import annotations

import math
from contextvars import ContextVar
from threading import Lock
from typing import Dict, Any, Callable, Optional
from langchain_openai import OpenAIEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter
import os
import re
import hashlib
import random
from pathlib import Path
from dataclasses import dataclass
from src.simulator.api.responses import HTTPStatus, ResponseBuilder
from src.simulator.domain.result import Result, ErrorCode
from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document
from dotenv import load_dotenv
from src.clients.smarthome_client import SmartHomeClient, resolve_simulator_base_url

root_dir = Path(__file__).parent.parent  # .../src
project_root = root_dir.parent  # repo root
load_dotenv()


def _device_bbox_enabled() -> bool:
    """Whether get_room_devices reports each device's box in the image.

    ON by default; set SIMUHOME_DEVICE_BBOX=0 to disable numeric boxes. Legacy
    target/untarget marked images are withheld in bbox mode; the neutral core
    reference image remains available after get_room_devices and uses the same
    boxes and labels as the JSON result. Defined up here because the tool's
    docstring -- which the prompt's tool table is rendered from -- is selected
    at import time.
    """
    return os.getenv("SIMUHOME_DEVICE_BBOX", "1").lower() not in ("0", "false", "no")


def _image_input_suppressed() -> bool:
    """True when this run sends no image to the model (SIMUHOME_SUPPRESS_IMAGE=1 or
    SIMUHOME_ABLATE_INPUT=image|visual|video|text). 11-07: in that case get_room_devices
    must not leak image-derived evidence either -- no D-badge labels / image left-to-right
    order, no bbox_xyxy, no in_frame -- and the prompt's tool description stays the plain one.
    Mirrors strategies/react_agent._image_input_suppressed (kept separate to avoid a cycle)."""
    if os.getenv("SIMUHOME_SUPPRESS_IMAGE", "").lower() in ("1", "true", "yes"):
        return True
    return os.getenv("SIMUHOME_ABLATE_INPUT", "").strip().lower() in ("image", "visual", "video", "text")


def _user_media_suppressed() -> bool:
    """11-07: no enrolled face image / voice clip may reach the model -- neither as get_users
    attachments (react_agent) nor as paths in the get_users JSON. On when SIMUHOME_SUPPRESS_USER_MEDIA=1,
    and implied by the speech-only arm (SIMUHOME_AUDIO_SOURCE=tts): "speech-only" means the person's
    utterance is the ONLY audio-visual evidence, so the roster must not carry identity media either."""
    if os.getenv("SIMUHOME_SUPPRESS_USER_MEDIA", "").lower() in ("1", "true", "yes"):
        return True
    return os.getenv("SIMUHOME_AUDIO_SOURCE", "").strip().lower() == "tts"


def load_docs():
    docs_path = project_root / "docs" / "clusters"
    docs = []
    if docs_path.exists():
        for md_file in docs_path.glob("*.md"):
            try:
                with open(md_file, "r", encoding="utf-8") as f:
                    content = f.read()
                content = content.encode("ascii", errors="ignore").decode("ascii")
                doc = Document(
                    page_content=content,
                    metadata={"source": str(md_file), "filename": md_file.name},
                )
                docs.append(doc)
            except Exception as e:
                raise ValueError(f"Failed to load {md_file}: {e}")
        return docs
    else:
        raise ValueError("Docs directory does not exist")


def load_faiss():
    index_path = project_root / "data" / "vector_db" / "matter_index"
    faiss_file = index_path / "index.faiss"
    pkl_file = index_path / "index.pkl"

    if faiss_file.exists() and pkl_file.exists():
        embeddings = OpenAIEmbeddings()
        db = FAISS.load_local(
            str(index_path), embeddings, allow_dangerous_deserialization=True
        )
        return db
    else:
        docs = load_docs()

        text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=1000, chunk_overlap=200
        )
        split_docs = text_splitter.split_documents(docs)
        embeddings = OpenAIEmbeddings()
        db = FAISS.from_documents(split_docs, embeddings)
        index_path.mkdir(parents=True, exist_ok=True)
        db.save_local(str(index_path))
        return db


@dataclass
class ToolConfig:
    """setup for tools"""

    base_url: str = resolve_simulator_base_url()
    timeout: int = 10
    db: Optional[FAISS] = None
    # Per-episode ground-truth payload used by the oracle perception tools
    # (asr / estimate_doa / people_detection): the
    # episode's `meta` block plus its scene layout and spoken transcript,
    # injected by the evaluation runner. None for non-AV episodes, in which case
    # the oracle tools degrade to an empty/"not available" response.
    oracle: Optional[Dict[str, Any]] = None
    # Per-run tool visibility, set by the evaluation runner. oracle_tools_hidden
    # hides/rejects the oracle perception tools for this run only (same effect
    # as SIMUHOME_DISABLE_ORACLE_TOOLS, scoped to this ToolConfig). read_only
    # additionally hides/rejects the mutating tools (observe-only runs).
    oracle_tools_hidden: bool = False
    read_only: bool = False


_DEFAULT_TOOL_CONFIG = ToolConfig(
    base_url=resolve_simulator_base_url(),
    timeout=int(os.getenv("SIMULATOR_API_TIMEOUT", "10")),
    db=None,
)
_tool_config_var: ContextVar[ToolConfig] = ContextVar(
    "tool_config", default=_DEFAULT_TOOL_CONFIG
)
_tool_artifact_var: ContextVar[Dict[str, str]] = ContextVar(
    "tool_artifact", default={}
)
_shared_db_lock = Lock()
_shared_db: Optional[FAISS] = None


def get_tool_config() -> ToolConfig:
    return _tool_config_var.get()


def set_tool_config(config: ToolConfig) -> None:
    _tool_config_var.set(config)


def _clear_tool_artifact(name: str) -> None:
    artifacts = dict(_tool_artifact_var.get())
    artifacts.pop(name, None)
    _tool_artifact_var.set(artifacts)


def _set_tool_artifact(name: str, path_value: str) -> None:
    path = Path(path_value).expanduser().resolve()
    if not path.is_file():
        return
    artifacts = dict(_tool_artifact_var.get())
    artifacts[name] = str(path)
    _tool_artifact_var.set(artifacts)


def consume_tool_artifact(name: str) -> str | None:
    """Return and clear the image selected by the most recent tool call."""
    artifacts = dict(_tool_artifact_var.get())
    path = artifacts.pop(name, None)
    _tool_artifact_var.set(artifacts)
    return path


def _learned_tool_response(
    name: str, *, item_key: str | None = None
) -> Dict[str, Any] | None:
    """Return a cached observation with the matching oracle-tool schema."""
    record = (get_tool_config().oracle or {}).get("learned_tools")
    if not isinstance(record, dict):
        return None
    entry = (record.get("tools") or {}).get(name)
    # C2/C3 historically use the legacy learned-DoA cache rather than a full
    # learned_tools record.  A pointing-only record augments that backend; it
    # must not turn unrelated tools into cache errors or oracle-surface changes.
    if record.get("partial") is True and not isinstance(entry, dict):
        return None
    if not isinstance(entry, dict) or entry.get("status") != "ready":
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.INTERNAL_ERROR,
                "LearnedToolCacheUnavailable",
                f"{name} cache is not ready.",
            )
        )
    data = entry.get("data") if item_key is None else (entry.get("items") or {}).get(item_key)
    if not isinstance(data, dict):
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.VALIDATION_ERROR,
                "UnknownLearnedToolInput",
                f"{name} has no cached result for {item_key!r}.",
            )
        )
    return ResponseBuilder.from_result(Result.ok(data))


def _people_label_index(label: str) -> Optional[int]:
    """0-based index of a people_detection label like "P1"; None if malformed."""
    if label.upper().startswith("P") and label[1:].isdigit():
        index = int(label[1:]) - 1
        return index if index >= 0 else None
    return None


def _people_surface(oracle: Dict[str, Any]) -> list[Dict[str, Any]]:
    """The people entries the current people_detection surface reports, in
    label order: the learned people caches when one backs this run, the
    oracle projection otherwise. Every entry gains a people_label so the
    labels the agent saw resolve here."""
    record = oracle.get("learned_tools")
    if isinstance(record, dict):
        entry = (record.get("tools") or {}).get("people_detection")
        if isinstance(entry, dict) and entry.get("status") == "ready":
            people = (entry.get("data") or {}).get("people") or []
        else:
            people = []
    elif _learned_audio_tool_enabled():
        people = oracle.get("learned_people") or []
    else:
        detected, _camera = _detected_people(oracle)
        people = detected
    surface: list[Dict[str, Any]] = []
    for idx, person in enumerate(people, 1):
        if not isinstance(person, dict):
            continue
        entry = dict(person)
        entry.setdefault("people_label", f"P{idx}")
        surface.append(entry)
    return surface


def _people_label_bbox(
    oracle: Dict[str, Any], label: str
) -> tuple[float, float, float, float] | None:
    """Resolve a people_label to that person's bbox on the people_detection
    surface. None when the label names no known person or carries no box."""
    for person in _people_surface(oracle):
        if str(person.get("people_label") or "").upper() != label.upper():
            continue
        bbox = person.get("bbox_xyxy")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            try:
                return tuple(float(value) for value in bbox)
            except (TypeError, ValueError):
                return None
        return None
    return None


def _unknown_people_label_response(
    oracle: Dict[str, Any], label: str
) -> Dict[str, Any]:
    known = ", ".join(
        str(person.get("people_label")) for person in _people_surface(oracle)
    ) or "(none)"
    return ResponseBuilder.from_result(
        Result.fail(
            ErrorCode.VALIDATION_ERROR,
            "UnknownPeopleLabel",
            f"people_label '{label}' not found; people_detection reported: {known}.",
        )
    )


def _bbox_center_distance(
    query: tuple[float, float, float, float], candidate: list[Any]
) -> tuple[float, float]:
    try:
        x1, y1, x2, y2 = (float(value) for value in candidate)
    except (TypeError, ValueError):
        return float("inf"), float("inf")
    qx = (query[0] + query[2]) / 2.0
    qy = (query[1] + query[3]) / 2.0
    outside = math.hypot(max(x1 - qx, 0.0, qx - x2), max(y1 - qy, 0.0, qy - y2))
    center = math.hypot(qx - (x1 + x2) / 2.0, qy - (y1 + y2) / 2.0)
    return outside, center


def _learned_pointing_response(people_label: str) -> Dict[str, Any] | None:
    oracle = get_tool_config().oracle or {}
    record = oracle.get("learned_tools")
    if not isinstance(record, dict):
        return None
    learned = (record.get("tools") or {}).get("estimate_pointing")
    if not isinstance(learned, dict) or learned.get("status") != "ready":
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.INTERNAL_ERROR,
                "LearnedToolCacheUnavailable",
                "estimate_pointing cache is not ready.",
            )
        )
    candidates = [
        candidate
        for candidate in learned.get("candidates") or []
        if isinstance(candidate, dict) and isinstance(candidate.get("data"), dict)
    ]
    if not candidates:
        image_path = learned.get("failure_image_path")
        if isinstance(image_path, str) and image_path:
            _set_tool_artifact("estimate_pointing", image_path)
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "hand_bbox_xyxy": None,
                    "ray_xyxy": None,
                    "in_frame": False,
                    "detail": "The learned pointing model localized no usable hand.",
                }
            )
        )
    selected = next(
        (
            candidate
            for candidate in candidates
            if str(candidate.get("people_label") or "").upper()
            == people_label.upper()
        ),
        None,
    )
    if selected is None:
        # Older caches key candidates by person box only: resolve the label
        # to its box on the people surface and pick the nearest candidate.
        bbox = _people_label_bbox(oracle, people_label)
        boxed = [
            candidate
            for candidate in candidates
            if isinstance(candidate.get("person_bbox_xyxy"), list)
        ]
        if bbox is None or not boxed:
            return _unknown_people_label_response(oracle, people_label)
        selected = min(
            boxed,
            key=lambda candidate: (
                *_bbox_center_distance(bbox, candidate["person_bbox_xyxy"]),
                -float(candidate.get("score") or 0.0),
            ),
        )
    image_path = selected.get("image_path") or learned.get("failure_image_path")
    if isinstance(image_path, str) and image_path:
        _set_tool_artifact("estimate_pointing", image_path)
    return ResponseBuilder.from_result(Result.ok(dict(selected["data"])))


def _cached_pointing_response(
    cached: Dict[str, Any],
    speaker_bbox: tuple[float, float, float, float],
) -> Dict[str, Any]:
    """Select a person-conditioned oracle pointing observation by bbox."""
    candidates = [
        candidate
        for candidate in cached.get("candidates") or []
        if isinstance(candidate, dict)
        and isinstance(candidate.get("data"), dict)
        and isinstance(candidate.get("person_bbox_xyxy"), list)
    ]
    if not candidates:
        # Compatibility with the original one-speaker flat cache.
        return ResponseBuilder.from_result(Result.ok(dict(cached)))
    selected = min(
        candidates,
        key=lambda candidate: _bbox_center_distance(
            speaker_bbox, candidate["person_bbox_xyxy"]
        ),
    )
    image_path = selected.get("image_path")
    if not image_path:
        image_path = cached.get("failure_image_path")
    if isinstance(image_path, str) and image_path:
        _set_tool_artifact("estimate_pointing", image_path)
    return ResponseBuilder.from_result(Result.ok(dict(selected["data"])))


def _load_shared_db() -> FAISS:
    global _shared_db
    if _shared_db is not None:
        return _shared_db

    with _shared_db_lock:
        if _shared_db is None:
            _shared_db = load_faiss()
        assert _shared_db is not None
        return _shared_db


def _make_request(
    method: str, path: str, json_body: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    config = get_tool_config()
    url = f"{config.base_url}{path}"

    try:
        client = SmartHomeClient(
            base_url=config.base_url, timeout=float(config.timeout)
        )
        method_upper = method.upper()
        if method_upper == "GET":
            return client.get(path, params=json_body or {})
        elif method_upper == "POST":
            return client.post(path, json=json_body or {})
        elif method_upper == "DELETE":
            return client.delete(path)
        else:
            raise ValueError(f"Unsupported HTTP method: {method}")

    except Exception as e:
        try:
            import requests as _req
        except Exception:
            _req = None

        if _req is not None and isinstance(e, _req.exceptions.Timeout):
            return ResponseBuilder.from_result(
                Result.fail(
                    ErrorCode.TIMEOUT_ERROR,
                    "Request Timeout",
                    f"Request to {url} timed out after {config.timeout}s",
                )
            )
        if _req is not None and isinstance(e, _req.exceptions.ConnectionError):
            return ResponseBuilder.from_result(
                Result.fail(
                    ErrorCode.CONNECTION_ERROR,
                    "Connection Error",
                    f"Cannot connect to {url}",
                )
            )
        if _req is not None and isinstance(e, _req.exceptions.HTTPError):
            response = getattr(e, "response", None)
            status_code = (
                response.status_code
                if response is not None
                else int(HTTPStatus.BAD_REQUEST)
            )
            # Surface the simulator's response body (e.g. "Expected parameters:
            # [...]") instead of the bare "400 Client Error" status line, which
            # otherwise discards the diagnostic the server already produced.
            server_detail: Optional[str] = None
            if response is not None:
                try:
                    body = response.json()
                    if isinstance(body, dict):
                        raw_detail = body.get("detail")
                        if raw_detail is not None:
                            server_detail = str(raw_detail)
                except Exception:
                    text = (getattr(response, "text", "") or "").strip()
                    server_detail = text or None
            detail = (
                f"{status_code}: {server_detail}"
                if server_detail
                else f"{status_code}: {str(e)}"
            )
            return ResponseBuilder.from_result(
                Result.fail(
                    ErrorCode.HTTP_ERROR,
                    "HTTP Error",
                    detail,
                )
            )
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.INTERNAL_ERROR,
                "Unknown Error",
                str(e),
            )
        )


def tool_add_device(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Add a new device to a room.

    Args:
      room_id (str): Target room id (e.g., "living_room") [required]
      device_type (str): Simulator device type identifier (e.g., "on_off_light", "air_conditioner") [required]
      device_id (str): New device id (e.g., "living_room_on_off_light_1") [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"room_id": str, "device_id": str}, "error": {"type": str, "detail": str}}
    """
    return _make_request("POST", "/devices/add", args)


def tool_remove_device(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Remove a device.

    Args:
      device_id (str): Target device id (e.g., "living_room_on_off_light_1") [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {...}, "error": {"type": "...", "detail": "..."}}
    """
    device_id = args["device_id"]
    return _make_request("DELETE", f"/devices/{device_id}")


def tool_set_tick_interval(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Set simulation tick interval in seconds.

    Args:
      tick_interval (float): Seconds between simulator ticks (e.g., 0.5, 1, 2) [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {...}, "error": {"type": "...", "detail": "..."}}
    """
    return _make_request("POST", "/simulation/tick_interval", args)


def tool_execute_command(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Execute a command exposed by a device (e.g., turn a light on or move its level).

    Args:
      device_id (str): Target device id (e.g., "living_room_on_off_light_1") [required]
      endpoint_id (int): Endpoint id (e.g., 1) [required]
      cluster_id (str): Cluster id (e.g., "OnOff", "LevelControl", "Thermostat") [required]
      command_id (str): Command id listed by get_device_structure (e.g., "On", "Off", "MoveToLevel") [required]
      args (dict): Command arguments. Use {} if no arguments are needed. [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {...}, "error": {"type": str, "detail": str}}
    """
    device_id = args.pop("device_id")
    return _make_request("POST", f"/devices/{device_id}/commands", args)


def tool_write_attribute(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Directly set a device attribute value.

    Args:
      device_id (str): Target device id (e.g., "living_room_on_off_light_1") [required]
      endpoint_id (int): Endpoint id (e.g., 1) [required]
      cluster_id (str): Cluster id containing a writable attribute (e.g., "FanControl") [required]
      attribute_id (str): Writable attribute id reported by get_device_structure (e.g., "PercentSetting") [required]
      value (any): New value using the reported attribute type (e.g., 37) [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {...}, "error": {"type": "...", "detail": "..."}}
    """
    device_id = args.pop("device_id")
    return _make_request("POST", f"/devices/{device_id}/attributes/write", args)


def tool_get_device_structure(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get device structure (endpoints, clusters, attributes, and commands).

    Args:
      device_id (str): Target device id (e.g., "living_room_on_off_light_1") [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {...}, "error": {"type": str, "detail": str}}
    """
    device_id = args["device_id"]
    return _make_request("GET", f"/devices/{device_id}/structure")


def tool_get_all_attributes(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get all attributes of a device.

    Args:
      device_id (str): Target device id (e.g., "living_room_on_off_light_1") [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {...}, "error": {"type": str, "detail": str}}
    """
    device_id = args["device_id"]
    return _make_request("GET", f"/devices/{device_id}/attributes")


def tool_get_attribute(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get a specific attribute of a device.

    Args:
      device_id (str): Target device id (e.g., "living_room_on_off_light_1") [required]
      endpoint_id (int): Endpoint id [required]
      cluster_id (str): Cluster id (e.g., "OnOff", "LevelControl", "Thermostat") [required]
      attribute_id (str): Attribute id (e.g., "OnOff", "CurrentLevel", "LocalTemperature") [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {...}, "error": {"type": str, "detail": str}}
    """
    return _make_request(
        "GET",
        f"/devices/{args['device_id']}/attributes/{args['endpoint_id']}/{args['cluster_id']}/{args['attribute_id']}",
    )


def _order_shuffled(keys) -> list:
    """Deterministically shuffled ordering for device/room enumerations.

    Tool outputs used to enumerate devices in a fixed (alphabetical/simulator)
    order; agents break evidence ties by picking the first-listed item, and the
    benchmark's target placement correlates with that order — a systematic
    bias. Ordering is now shuffled with a seed derived from the key set, so it
    is stable within an episode (same set -> same order) but uncorrelated with
    the alphabet. SIMUHOME_NO_SHUFFLE=1 restores the raw order."""
    ks = list(keys)
    if os.getenv("SIMUHOME_NO_SHUFFLE", "").lower() in ("1", "true", "yes"):
        return ks
    seed = int(hashlib.md5(",".join(sorted(map(str, ks))).encode()).hexdigest(), 16) & 0xFFFFFFFF
    random.Random(seed).shuffle(ks)
    return ks


def tool_get_room_devices(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get all devices in a room.

    Args:
      room_id (str): Room id (e.g., "living_room") [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"devices": [...]}, "error": {"type": "...", "detail": "..."}}
    """
    response = _make_request("GET", f"/rooms/{args['room_id']}/devices")
    data = response.get("data")
    if isinstance(data, dict):
        # With a D-badged reference image, devices are listed in the image's
        # left->right badge order and tagged with that badge (device_label,
        # "D1", "D2", ...); devices without a badge (off-frame / other rooms)
        # keep the shuffled order and device_label null. Without reference
        # labels: shuffle only.
        raw_ref_labels = (get_tool_config().oracle or {}).get("reference_labels")
        if _image_input_suppressed():  # no image shown -> no image-derived labels/order
            raw_ref_labels = None
        reference_available = isinstance(raw_ref_labels, dict)
        ref_labels = raw_ref_labels or {}
        base_order = _order_shuffled(data.keys())
        if ref_labels:
            def _label_of(device_id):
                info = ref_labels.get(device_id)
                return (info or {}).get("device_label") if isinstance(info, dict) else None

            def _label_order(device_id):
                text = str(_label_of(device_id) or "")
                return int(text[1:]) if text[1:].isdigit() else None

            order = sorted(
                base_order,
                key=lambda k: (_label_order(k) is None, _label_order(k) or 0),
            )
            response["data"] = {k: data[k] for k in order}
            for device_id, entry in response["data"].items():
                if isinstance(entry, dict):
                    entry["device_label"] = _label_of(device_id)
        else:
            response["data"] = {k: data[k] for k in base_order}
    if not _device_bbox_enabled() or _image_input_suppressed():
        return response
    devices = response.get("data")
    if not isinstance(devices, dict):
        return response
    oracle = get_tool_config().oracle or {}
    camera = _camera_annotation(oracle)
    layout = oracle.get("layout") or {}
    # C1/C4 use the union layout schema.  ``marked_devices`` is only the
    # legacy/native subset and is empty in every C4 layout; the authoritative
    # geometry lives in ``devices``.  Merge both views, preferring any
    # non-null marked-device value for backward compatibility.
    centroids = {}
    for device in [*(layout.get("devices") or []), *(layout.get("marked_devices") or [])]:
        if not isinstance(device, dict):
            continue
        device_id = device.get("device_id")
        centroid = device.get("centroid_xyz")
        if device_id and centroid is not None:
            centroids[str(device_id)] = centroid
    for device_id, entry in devices.items():
        if not isinstance(entry, dict):
            continue
        # The numbered reference annotation is the visibility and bbox
        # authority when present. C1 preserves the original deterministic
        # marked render; C4 checks projected centroids against a clean-render
        # depth buffer so devices behind another room's wall remain out of
        # frame. An empty label map is meaningful: the reference render saw no
        # devices.
        if reference_available:
            info = ref_labels.get(device_id)
            if isinstance(info, dict):
                entry.update(
                    {
                        "device_label": info.get("device_label"),
                        "bbox_xyxy": info.get("bbox_xyxy"),
                        "in_frame": bool(info.get("in_frame")),
                    }
                )
            else:
                entry.update({"device_label": None, "bbox_xyxy": None, "in_frame": False})
            continue
        box = _device_image_box(
            centroids.get(device_id), camera, device_type=entry.get("device_type")
        )
        if box is not None:
            entry.update(box)
    return response


# The prompt's tool table is rendered from __doc__, so the description has to
# match what the tool actually returns under this run's toggle.
_GET_ROOM_DEVICES_BBOX_DOC = """
    Get all devices in a room, and where each one appears in the room image: every device carries a bbox_xyxy [x_min, y_min, x_max, y_max] on a 0-1000 scale with the origin at the image's top-left corner, the same scale every other image-space box is reported on (sound directions, people), so the boxes can be compared directly -- to name what made a sound, or which person a reading points at, take that reading's box and keep the devices whose boxes overlap it or lie nearest its centre.

    Every device carries a bbox_xyxy [x_min, y_min, x_max, y_max] on a 0-1000
    scale with the origin at the image's top-left corner -- the same coordinates
    estimate_doa reports a sound's box in, so the two can be compared directly.
    A box's size tracks the device's distance from the camera: nearby devices
    get larger boxes, distant ones smaller, matching how large each device
    appears in the image. To name what made a sound, take that sound's box and
    find the device whose box lies closest to its centre. A device that is in
    the room but out of shot has bbox_xyxy null and in_frame false.

    When a D-badged reference image of the room is available it is shown with
    this tool's result: each visible device is boxed and badged "D1", "D2",
    ..., devices are listed in that image's left-to-right badge order, and
    each entry's device_label is its badge (null for devices without a badge).
    D-badges number DEVICES only -- they are unrelated to the "S1"/"S2" sound
    badges of estimate_doa and the "P1"/"P2" people badges of
    people_detection; match a sound to a device by comparing the boxes, never
    the badge numbers.

    Args:
      room_id (str): Room id (e.g., "living_room") [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"<device_id>": {"device_type": str, "device_label": str | null, "bbox_xyxy": [int, int, int, int] | null, "in_frame": bool}}, "error": {"type": "...", "detail": "..."}}
    """

if _device_bbox_enabled() and not _image_input_suppressed():
    tool_get_room_devices.__doc__ = _GET_ROOM_DEVICES_BBOX_DOC


def tool_find_devices_by_cluster(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Find all devices that expose a given cluster (capability), across every room.

    Use this to locate which devices support a capability (e.g. which devices
    have an "Alarm" cluster) without enumerating each room and inspecting device
    structures one by one. Matching is case-insensitive. Note that a device
    merely *having* a cluster does not mean it is active; read the relevant
    attribute (e.g. Alarm.AlarmActive via get_attribute) to confirm state.

    Args:
      cluster_id (str): Cluster id to search for (e.g. "Alarm", "OnOff", "Thermostat") [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"cluster_id": str, "devices": [{"device_id": str, "room_id": str, "device_type": str, "endpoint_ids": [int]}]}, "error": {"type": str, "detail": str}}
    """
    response = _make_request("GET", f"/devices/find_by_cluster/{args['cluster_id']}")
    data = response.get("data")
    if isinstance(data, dict) and isinstance(data.get("devices"), list):
        devs = data["devices"]
        order = _order_shuffled([str((d or {}).get("device_id", i)) for i, d in enumerate(devs)])
        by_key = {str((d or {}).get("device_id", i)): d for i, d in enumerate(devs)}
        data["devices"] = [by_key[k] for k in order]
    return response


def tool_get_room_states(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get environmental states of a room (temperature, humidity, illuminance, PM10).

    Args:
      room_id (str): Room id (e.g., "living_room") [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"temperature": int, "humidity": int, "illuminance": int, "pm10": int}, "error": {"type": "...", "detail": "..."}}
    """
    return _make_request("GET", f"/rooms/{args['room_id']}/states")


def tool_get_cluster_doc(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Perform semantic search across Matter cluster documentation (covering specifications for clusters, commands, and attributes)

    Args:
      query (str): Search query (e.g., "Explain the OperationalState attribute.") [required]
      top_k (int): Number of top relevant documentation chunks to return [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"text": str}, "error": {"type": str, "detail": str}}
    """
    try:
        config = get_tool_config()
        db = config.db or _load_shared_db()
        hits = db.similarity_search(args["query"], k=int(args["top_k"]))
        if not hits:
            return ResponseBuilder.from_result(Result.ok({"text": ""}))

        text = "\n\n".join(h.page_content for h in hits)
        return ResponseBuilder.from_result(Result.ok({"text": text}))
    except Exception as e:
        return ResponseBuilder.from_result(
            Result.fail(ErrorCode.INTERNAL_ERROR, "DocSearchError", str(e))
        )


def tool_get_home_state(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get a full home snapshot in home_config format.

    Args:
      (none)

    Returns:
      {"status": {"code": int, "message": str}, "data": {...}, "error": {"type": str, "detail": str}}
    """
    response = _make_request("GET", "/home/state")
    data = response.get("data")
    rooms = data.get("rooms") if isinstance(data, dict) else None
    if isinstance(rooms, dict):
        shuffled = {}
        for rid in _order_shuffled(rooms.keys()):
            room = rooms[rid]
            if isinstance(room, dict) and isinstance(room.get("devices"), list):
                devs = room["devices"]
                order = _order_shuffled([str((d or {}).get("device_id", i)) for i, d in enumerate(devs)])
                by_key = {str((d or {}).get("device_id", i)): d for i, d in enumerate(devs)}
                room = {**room, "devices": [by_key[k] for k in order]}
            shuffled[rid] = room
        data["rooms"] = shuffled
    return response


def tool_schedule_workflow(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Schedule a sequential workflow of steps at a virtual absolute time. The scheduled time must be in the future relative to the current time.
    WARNING: A success response indicates that scheduling was successful, but it does not guarantee that all steps will execute successfully.

    Args:
      start_time (str): The scheduled execution time in the format "YYYY-MM-DD HH:MM:SS". [required]
      steps (list): An ordered list of workflow steps, e.g., [{"tool": "execute_command"|"write_attribute", "args": {...}}] [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"workflow_id": "..."}, "error": {"type": "...", "detail": "..."}}
    """
    return _make_request("POST", "/schedule/workflow", args)


def tool_get_workflow_status(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get workflow status by id.

    Args:
      workflow_id (str): Workflow identifier [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"status": "pending|running|completed|failed|cancelled"}, "error": {"type": "...", "detail": "..."}}
    """
    return _make_request("GET", f"/schedule/workflow/{args['workflow_id']}/status")


def tool_cancel_workflow(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Cancel a scheduled workflow by id.

    Args:
      workflow_id (str): Workflow identifier [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"workflow_id": str, "status": "cancelled"}, "error": {"type": "...", "detail": "..."}}
    """
    return _make_request("POST", f"/schedule/workflow/{args['workflow_id']}/cancel")


def tool_get_current_time(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get current virtual time as human-friendly string "YYYY-MM-DD HH:MM:SS".

    Args:
      (none)

    Returns:
      {"status": {"code": int, "message": str}, "data": {"now": "YYYY-MM-DD HH:MM:SS"}, "error": {"type": "...", "detail": "..."}}
    """
    return _make_request("GET", "/time")


def tool_get_workflow_list(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get list of workflows with optional filtering.

    Args:
      (none)

    Returns:
      {"status": {"code": int, "message": str}, "data": [...], "error": {"type": "...", "detail": "..."}}
    """
    return _make_request("GET", "/schedule/workflows", args)


def tool_finish(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Complete the task and return the final natural-language answer.

    Args:
      answer (str): Final response text [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"answer": str}, "error": {"type": str, "detail": str}}
    """
    answer_text = str(args["answer"])
    return ResponseBuilder.from_result(Result.ok({"answer": answer_text}))


def tool_get_rooms(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get all rooms in the home along with their display names.

    Args:
      (none)

    Returns:
      {"status": {"code": int, "message": str}, "data": {"rooms": [{"room_id": str, "display_name": str}, ...]}, "error": {"type": str, "detail": str}}
    """
    response = _make_request("GET", "/rooms", args)
    data = response.get("data")
    if isinstance(data, dict) and isinstance(data.get("rooms"), list):
        rooms = data["rooms"]
        order = _order_shuffled(range(len(rooms)))
        data["rooms"] = [rooms[i] for i in order]
    return response


def tool_get_environment_control_rules(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get control rules for a specific environmental state.

    Args:
      state (str): Environmental state (e.g., "temperature", "humidity", "air_quality", "illuminance") [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"state": str, "control_rules": str}, "error": {"type": str, "detail": str}}
    """
    state = args["state"]
    return _make_request("GET", f"/environment/control_rules/{state}", args)


# --- Oracle perception tools -------------------------------------------------
# These two tools return simulator ground truth about the sound in the scene so
# an agent can *ground* which device the user means without having to perceive
# raw audio itself. They read ToolConfig.oracle (the episode `meta` block),
# injected per-episode by the evaluation runner; on non-AV episodes (oracle is
# None or lacks sound info) they degrade to a "no audio" response. By design
# they report a perceptual *quantity* (sound kind / direction), never a
# device id -- resolving to a device is left to the agent, which must combine
# these with get_room_devices and what it sees.

# A point falls in the left/right (or top/bottom) third of the frame when its
# normalized image coordinate exceeds this magnitude; otherwise it reads centre.
_REGION_THIRD = 1.0 / 3.0

_ORACLE_TOOL_NAMES = frozenset(
    {
        "asr",
        "estimate_doa",
        "estimate_pointing",
        "match_face",
        "verify_speaker",
        "people_detection",
        "estimate_head_pos",
        "people_head_pose",
        "audio_event_doa",
    }
)

# The oracle people tool and its predicted replacement. When
# SIMUHOME_PRED_HEAD_TOOL is set, people_detection (which reports each
# person's box AND facing in one call) is replaced by the people_head_pose tool, whose readings come from
# DirectMHP predictions on the rendered image (tool/directmhp/<image>.json,
# injected as ToolConfig.oracle["directmhp"] by the runner) instead of the
# layout ground truth. The remaining oracle tools (asr / estimate_doa) are
# unaffected.
_ORACLE_PEOPLE_TOOL_NAMES = frozenset({"people_detection", "estimate_head_pos"})
_PRED_HEAD_TOOL_NAME = "people_head_pose"


def _pred_head_tool_enabled() -> bool:
    return os.getenv("SIMUHOME_PRED_HEAD_TOOL", "").lower() in ("1", "true", "yes")


# The oracle audio tool and its predicted replacement. When
# SIMUHOME_PRED_AUDIO_TOOL is set, estimate_doa is replaced by the
# audio_event_doa tool, whose readings come from a SELD model's output
# (OpenVocabularySELD on the episode's FOA recording,
# tool/ovseld/<clip>_foa.json, injected as ToolConfig.oracle["ovseld"] by the
# runner) instead of the ground-truth timeline/geometry. asr stays oracle
# either way. (The hidden oracle tool also serves SELD-backed readings in this
# mode so every internal consumer stays tool-honest.)
_ORACLE_AUDIO_TOOL_NAMES = frozenset({"estimate_doa"})
_PRED_AUDIO_TOOL_NAME = "audio_event_doa"


def _pred_audio_tool_enabled() -> bool:
    return os.getenv("SIMUHOME_PRED_AUDIO_TOOL", "").lower() in ("1", "true", "yes")


def _learned_audio_tool_enabled() -> bool:
    """Learned-prediction DoA backend: estimate_doa serves the precomputed
    sounds list from av_simuhome_final/tool_cache/learned/<case>/<qt>/<diff>/
    <room>/doa_labels.json (injected as oracle["learned_sounds"] by the
    runner, together with that cache's doa_image.png). Same payload schema and
    prompt as the oracle tool -- only the readings are model predictions."""
    return os.getenv("SIMUHOME_LEARNED_AUDIO_TOOL", "").lower() in ("1", "true", "yes")


# Tools that change simulator state (device population, attributes, schedules,
# clock). Hidden and rejected when the current run is read-only (an
# observe-only ToolConfig): those agents observe the home but must not act.
_MUTATING_TOOL_NAMES = frozenset(
    {
        "add_device",
        "remove_device",
        "set_tick_interval",
        "execute_command",
        "write_attribute",
        "schedule_workflow",
        "cancel_workflow",
    }
)


def _oracle_tools_disabled() -> bool:
    """Ablation switch: when set, the oracle perception tools (asr /
    estimate_doa / people_detection) are hidden from the
    prompt and rejected if called, so the agent must ground without them.
    Either the process-wide env var or the per-run ToolConfig flag enables it."""
    if get_tool_config().oracle_tools_hidden:
        return True
    return os.getenv("SIMUHOME_DISABLE_ORACLE_TOOLS", "").lower() in ("1", "true", "yes")


def _hidden_oracle_tools() -> frozenset:
    """Oracle tools to hide from the prompt / reject: all of them when the
    ablation switch is set, none otherwise."""
    return _ORACLE_TOOL_NAMES if _oracle_tools_disabled() else frozenset()


def _ground_declare_enabled() -> bool:
    """Grounding-probe switch: the declare_target_device tool is visible and
    the agent is instructed (runner-side) to declare the grounded device_id
    (or "none") before acting, so grounding accuracy can be scored separately
    from goal success. This ground-then-act protocol is the DEFAULT; set
    SIMUHOME_GROUND_DECLARE=0 for a plain single-step run."""
    return os.getenv("SIMUHOME_GROUND_DECLARE", "1").lower() not in ("0", "false", "no")


# Oracle tool surface: for now only the audio tool (estimate_doa, or its pred
# replacement audio_event_doa) is exposed to the agent -- asr and the people
# tools stay hidden even when the oracle tools are enabled.
# SIMUHOME_ALL_ORACLE_TOOLS=1 restores the full oracle set (the learned /
# oracle arms need it).
_NON_DOA_ORACLE_TOOL_NAMES = frozenset(
    {
        "asr",
        "people_detection",
        "estimate_head_pos",
        "people_head_pose",
        "match_face",
        "verify_speaker",
    }
)


def _all_oracle_tools_enabled() -> bool:
    return os.getenv("SIMUHOME_ALL_ORACLE_TOOLS", "").lower() in ("1", "true", "yes")


def _hidden_tool_names() -> frozenset:
    """Every tool hidden for the current run: the oracle perception tools when
    disabled, plus the mutating tools when the run is read-only. Exactly one of
    the people-tool surfaces is ever visible: the predicted merged tool in pred
    mode, the two oracle tools otherwise -- and both surfaces stay hidden
    unless SIMUHOME_ALL_ORACLE_TOOLS is set."""
    hidden = _hidden_oracle_tools()
    if not _all_oracle_tools_enabled():
        hidden = hidden | _NON_DOA_ORACLE_TOOL_NAMES
    if _pred_head_tool_enabled():
        hidden = hidden | _ORACLE_PEOPLE_TOOL_NAMES
    else:
        hidden = hidden | frozenset({_PRED_HEAD_TOOL_NAME})
    if _pred_audio_tool_enabled():
        hidden = hidden | _ORACLE_AUDIO_TOOL_NAMES
    else:
        hidden = hidden | frozenset({_PRED_AUDIO_TOOL_NAME})
    if get_tool_config().read_only:
        hidden = hidden | _MUTATING_TOOL_NAMES
    if not _ground_declare_enabled():
        hidden = hidden | frozenset({"declare_target_device"})
    # get_users only exists where the episode carries a household roster
    # (c4-style "my room" references); everywhere else the tool is hidden so
    # the other cases' prompts are unchanged.
    if not (get_tool_config().oracle or {}).get("users"):
        hidden = hidden | frozenset({"get_users", "match_face", "verify_speaker"})

    oracle = get_tool_config().oracle or {}
    layout = oracle.get("layout") or {}
    render = layout.get("render") or {}
    person = layout.get("person") or {}
    # A person-conditioned oracle pointing cache can serve estimate_pointing
    # even when the layout carries no hand annotations.
    if not (
        isinstance(oracle.get("pointing_cache"), dict)
        or (
            (render.get("hand_uv") or person.get("hand_uv"))
            and (render.get("elbow_uv") or person.get("elbow_uv"))
        )
    ):
        hidden = hidden | frozenset({"estimate_pointing"})

    # A learned run must never silently fall through to an oracle perception
    # implementation for a tool that was not cached.  Besides producing
    # mismatched person_ids (learned people_detection vs oracle layout), that
    # leaks ground truth into the learned condition.  Expose exactly the
    # learned perception surface present in this episode's cache.
    learned_record = oracle.get("learned_tools")
    if isinstance(learned_record, dict):
        cached = {
            name
            for name, entry in (learned_record.get("tools") or {}).items()
            if isinstance(entry, dict) and entry.get("status") == "ready"
        }
        learned_bound = frozenset(
            {
                "asr",
                "estimate_doa",
                "estimate_pointing",
                "match_face",
                "verify_speaker",
                "people_detection",
                "estimate_head_pos",
            }
        )
        hidden = hidden | (learned_bound - cached)

    # SIMUHOME_HIDE_TOOLS: comma list of tool names to hide on top of everything
    # above (2026-08-31). This exists to run LEAVE-ONE-TOOL-OUT ablation arms.
    # Learning "do not call tool T here" from the agent's own rollouts is
    # confounded: the agent skips T when it already feels sure, so
    # P(success | skipped T) is not the causal effect of skipping -- measured on
    # this benchmark the sign even flips (direction_word -> people_detection
    # scored -12.2pp offline and +14pp when injected). Hiding exactly one tool
    # over the SAME episodes forces the skip, which randomises the treatment and
    # makes the paired full-vs-minus-T difference the causal effect of that
    # tool's availability.
    extra = os.getenv("SIMUHOME_HIDE_TOOLS", "").strip()
    if extra:
        hidden = hidden | frozenset(
            name.strip() for name in extra.split(",") if name.strip()
        )
    return hidden


def _cross3(a: list[float], b: list[float]) -> list[float]:
    return [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(c * c for c in v))
    return [c / n for c in v] if n else list(v)


def _camera_tangents(camera: Dict[str, Any]):
    """(tan_h, tan_v) of the camera's half field of view."""
    resolution = camera.get("resolution") or [1, 1]
    width, height = resolution[0], resolution[1]
    tan_h = math.tan(math.radians(camera.get("hfov_deg", 90.0)) / 2.0)
    tan_v = tan_h * height / width if width else tan_h
    return tan_h, tan_v


def _project_uvd(point_xyz, camera: Dict[str, Any]):
    """Project a world point into normalized image coordinates.

    Returns (u, v, depth) where u in [-1,1] is left(-)..right(+), v in [-1,1]
    is bottom(-)..top(+) and depth is meters along the optical axis; or None if
    the point is behind the camera or the pose is incomplete. `camera` is
    meta.camera_pose.annotation (eye_position_xyz, sensor_offset_xyz,
    forward_dir_xyz [horizontal], pitch_deg, hfov_deg, resolution [W, H])."""
    eye = camera.get("eye_position_xyz")
    forward = camera.get("forward_dir_xyz")
    resolution = camera.get("resolution")
    if not (point_xyz and eye and forward and resolution):
        return None
    offset = camera.get("sensor_offset_xyz") or [0.0, 0.0, 0.0]
    horiz = _unit([forward[0], 0.0, forward[2]])
    pitch = math.radians(camera.get("pitch_deg", 0.0))
    f = _unit([horiz[0] * math.cos(pitch), math.sin(pitch), horiz[2] * math.cos(pitch)])
    right = _unit(_cross3(f, [0.0, 1.0, 0.0]))
    up = _cross3(right, f)
    if camera.get("sensor_offset_is_local"):
        # Habitat sensor offsets are agent-local. Local +X/+Y are camera
        # right/up and local +Z points backward because optical forward is -Z.
        world_offset = [
            offset[0] * right[i] + offset[1] * up[i] - offset[2] * f[i]
            for i in range(3)
        ]
    else:
        # Preserve the existing camera_pose.annotation convention used by
        # C2/C3, where the offset was already consumed as annotation-frame data.
        world_offset = offset
    center = [eye[i] + world_offset[i] for i in range(3)]
    d = [point_xyz[i] - center[i] for i in range(3)]
    depth = sum(d[i] * f[i] for i in range(3))
    if depth <= 1e-6:
        return None  # behind the camera
    x_cam = sum(d[i] * right[i] for i in range(3))
    y_cam = sum(d[i] * up[i] for i in range(3))
    tan_h, tan_v = _camera_tangents(camera)
    u = (x_cam / depth) / tan_h if tan_h else 0.0
    v = (y_cam / depth) / tan_v if tan_v else 0.0
    return u, v, depth


def _project_to_frame(point_xyz, camera: Dict[str, Any]):
    """Like _project_uvd but returns (u, v, region) where region =
    {"horizontal","vertical","in_frame"}; None if not projectable."""
    proj = _project_uvd(point_xyz, camera)
    if proj is None:
        return None
    u, v, _depth = proj
    horizontal = "left" if u < -_REGION_THIRD else ("right" if u > _REGION_THIRD else "center")
    vertical = "top" if v > _REGION_THIRD else ("bottom" if v < -_REGION_THIRD else "middle")
    in_frame = abs(u) <= 1.0 and abs(v) <= 1.0
    return u, v, {"horizontal": horizontal, "vertical": vertical, "in_frame": in_frame}


def _camera_annotation(oracle: Dict[str, Any]) -> Dict[str, Any]:
    annotation = (oracle.get("camera_pose") or {}).get("annotation") or {}
    if annotation:
        return annotation
    # c1/c4 episodes carry no camera_pose.annotation in their meta; rebuild it
    # from the scene layout's camera block (habitat convention: forward = -Z
    # rotated by yaw_deg_from_-Z about +Y — same math as
    # make_reference_images.annotation_from_layout).
    camera = (oracle.get("layout") or {}).get("camera") or {}
    if "eye_position_xyz" not in camera or "yaw_deg_from_-Z" not in camera:
        return {}
    yaw = math.radians(camera["yaw_deg_from_-Z"])
    return {
        "eye_position_xyz": camera["eye_position_xyz"],
        "sensor_offset_xyz": camera.get("sensor_offset_xyz") or [0.0, 0.0, 0.0],
        "sensor_offset_is_local": True,
        "forward_dir_xyz": [-math.sin(yaw), 0.0, -math.cos(yaw)],
        "pitch_deg": camera.get("pitch_deg", 0.0),
        "hfov_deg": camera.get("hfov_deg", 90.0),
        "resolution": camera.get("resolution") or [1024, 576],
    }


def _region_response(point_xyz, camera: Dict[str, Any], *, subject: str, missing_detail: str):
    proj = _project_to_frame(point_xyz, camera)
    if proj is None:
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "subject": subject,
                    "horizontal": None,
                    "vertical": None,
                    "region": None,
                    "in_frame": False,
                    "detail": missing_detail,
                }
            )
        )
    _u, _v, region = proj
    return ResponseBuilder.from_result(
        Result.ok(
            {
                "subject": subject,
                "horizontal": region["horizontal"],
                "vertical": region["vertical"],
                "region": f"{region['vertical']}-{region['horizontal']}",
                "in_frame": region["in_frame"],
            }
        )
    )


# Human-readable class labels for the device sound kinds used by the
# audio-event tools (meta.target_sound_kind values).
_SOUND_KIND_LABELS = {
    "media": "music",
    "alarm": "alarm beeping",
    "operating": "machine operating hum",
}

# Half-size (in 0-1000 image units) of the box drawn around a DoA point
# estimate when converting it to a bounding box.
_DOA_BBOX_HALF = 150.0


# --- SELD-predicted audio scene (SIMUHOME_PRED_AUDIO_TOOL) -------------------

# ovseld frame hop in seconds (run_benchmark.py writes one row per 0.1 s).
_OVSELD_FRAME_S = 0.1
# Frames with model activity below this are treated as silence.
_OVSELD_ACTIVITY_MIN = 0.5
# Active frames closer than this many frames are merged into one event; runs
# shorter than _OVSELD_MIN_FRAMES are dropped as blips.
_OVSELD_GAP_FRAMES = 5
_OVSELD_MIN_FRAMES = 3
# ovseld cannot measure range; DoA re-projection uses this nominal distance
# (the benchmark's median mic-to-source distance) for the mic-camera parallax.
_OVSELD_NOMINAL_RANGE_M = 2.5
# Half-size of the predicted DoA box, in DEGREES: sized to the SELD model's
# actual error (speech ~20deg, device sounds ~47deg median) instead of the
# oracle's tight _DOA_BBOX_HALF, so the box honestly covers where the source
# may be. Converted to 0-1000 image units through the camera hfov. Widening it
# also widens any box-overlap audio check to the same tolerance. Horizontal only: the predicted box is a full-height vertical
# band (SELD elevation is biased to ~0 and carries no information, so the
# box does not pretend to know the sound's height).
_OVSELD_BBOX_HALF_DEG = 40.0

_OVSELD_DEVICE_CLASSES = frozenset(_SOUND_KIND_LABELS.values())


def _circular_mean_deg(angles_deg: list[float]) -> float:
    s = sum(math.sin(math.radians(a)) for a in angles_deg)
    c = sum(math.cos(math.radians(a)) for a in angles_deg)
    return math.degrees(math.atan2(s, c))


def _ovseld_event_table(oracle: Dict[str, Any]) -> list[Dict[str, Any]]:
    """Audio events segmented from the SELD model's per-frame output.

    Groups active frames (activity >= 0.5) into events, labels each event with
    the model's top-1 classes, and derives the sources estimate_doa can be
    asked about ("speech" / "device_sound"). Each event keeps its frames under
    the internal "_frames" key so estimate_doa can aggregate their directions.
    Returns [] when no prediction record was injected for the episode."""
    record = oracle.get("ovseld") or {}
    frames = [
        fr
        for fr in (record.get("frames") or [])
        if isinstance(fr, dict)
        and fr.get("activity", 0.0) >= _OVSELD_ACTIVITY_MIN
        and fr.get("azimuth_deg") is not None
    ]
    frames.sort(key=lambda fr: fr.get("frame", 0))
    runs: list[list[Dict[str, Any]]] = []
    for fr in frames:
        if runs and fr["frame"] - runs[-1][-1]["frame"] <= _OVSELD_GAP_FRAMES:
            runs[-1].append(fr)
        else:
            runs.append([fr])
    events: list[Dict[str, Any]] = []
    for run in runs:
        if len(run) < _OVSELD_MIN_FRAMES:
            continue
        counts: Dict[str, int] = {}
        for fr in run:
            top = fr.get("top") or []
            cat = (top[0] or {}).get("category") if top else None
            if cat:
                counts[cat] = counts.get(cat, 0) + 1
        if not counts:
            continue
        floor = max(2, int(0.2 * len(run)))
        classes = [
            c
            for c, n in sorted(counts.items(), key=lambda kv: -kv[1])
            if n >= floor or n == max(counts.values())
        ]
        sources = []
        if "speech" in classes:
            sources.append("speech")
        if any(c in _OVSELD_DEVICE_CLASSES for c in classes):
            sources.append("device_sound")
        if not sources:
            continue
        events.append(
            {
                "event_id": f"e{len(events) + 1}",
                "start_s": round(run[0]["frame"] * _OVSELD_FRAME_S, 2),
                "end_s": round((run[-1]["frame"] + 1) * _OVSELD_FRAME_S, 2),
                "classes": classes,
                "sources": sources,
                "_frames": run,
            }
        )
    return events


def _ovseld_frames_for_source(event: Dict[str, Any], source: str):
    """The event's frames whose top-1 class matches the source; all frames of
    the event when the class-filtered subset is empty (single-source events or
    minority-class sources)."""
    frames = event.get("_frames") or []
    if source == "speech":
        picked = [
            fr
            for fr in frames
            if ((fr.get("top") or [{}])[0] or {}).get("category") == "speech"
        ]
    else:
        picked = [
            fr
            for fr in frames
            if ((fr.get("top") or [{}])[0] or {}).get("category")
            in _OVSELD_DEVICE_CLASSES
        ]
    return picked or frames


def _ovseld_doa(event: Dict[str, Any], source: str):
    """Aggregate the event's frame directions into one DoA for the source.

    ovseld azimuth (after the FOA yaw-rotation fix) is in the camera-yaw frame
    with DCASE sign convention (CCW positive / left positive); the tool
    contract is right positive, hence the sign flip. Elevation is up positive
    in both."""
    frames = _ovseld_frames_for_source(event, source)
    if not frames:
        return None
    az_dcase = _circular_mean_deg([fr["azimuth_deg"] for fr in frames])
    els = sorted(fr.get("elevation_deg", 0.0) for fr in frames)
    return {
        "azimuth_deg": -az_dcase,
        "elevation_deg": els[len(els) // 2],
        "range_m": _OVSELD_NOMINAL_RANGE_M,
    }


def _audio_event_table(oracle: Dict[str, Any]) -> list[Dict[str, Any]]:
    """Audio events of the episode clip, in playback order: SELD-predicted
    when the pred audio tool is on, ground truth otherwise."""
    if _pred_audio_tool_enabled():
        return _ovseld_event_table(oracle)
    return _oracle_audio_event_table(oracle)


def _oracle_audio_event_table(oracle: Dict[str, Any]) -> list[Dict[str, Any]]:
    """Ground-truth audio events of the episode clip, in playback order.

    The AV clips are structured as: the target device's sound plays alone from
    t=0, then the person speaks over it from timeline.speech_start_s to the end.
    Returns [] when the episode has no audio scene."""
    layout = oracle.get("layout") or {}
    timeline = layout.get("timeline") or {}
    kind = oracle.get("target_sound_kind")
    if not kind:
        kind = (oracle.get("target_device") or {}).get("sound_kind")
    speech_start = timeline.get("speech_start_s", timeline.get("device_lead_s"))
    total = timeline.get("total_s")
    if speech_start is None:
        return []
    label = _SOUND_KIND_LABELS.get(kind, kind)
    events: list[Dict[str, Any]] = []
    if kind:
        events.append(
            {
                "event_id": "e1",
                "start_s": 0.0,
                "end_s": round(float(speech_start), 2),
                "classes": [label],
                "sources": ["device_sound"],
            }
        )
    events.append(
        {
            "event_id": f"e{len(events) + 1}",
            "start_s": round(float(speech_start), 2),
            "end_s": round(float(total), 2) if total is not None else None,
            "classes": (["speech", label] if kind else ["speech"]),
            "sources": (["speech", "device_sound"] if kind else ["speech"]),
        }
    )
    return events


def _uv_to_px1000(u: float, v: float):
    """Normalized (u, v) [-1,1] -> image coordinates on a 0-1000 scale,
    origin at the top-left corner (y grows downward)."""
    return (u + 1.0) / 2.0 * 1000.0, (1.0 - v) / 2.0 * 1000.0


def _clamp1000(t: float) -> int:
    return int(round(min(1000.0, max(0.0, t))))


# A device's box scales with its distance from the camera: a nominal physical
# half-size (per device type — a ceiling light is much smaller than a fridge)
# is projected through the same pinhole model as the centroid, so a near
# device gets a large box and a far one a small box — matching how big the
# device actually looks in the image. The projected half-size is clamped so a
# very close device cannot swallow the frame and a very distant one stays a
# usable click target. The box stays narrow relative to a DoA box (300/1000),
# which pads an *estimated* direction rather than an exactly known position.
_DEVICE_BBOX_HALF_M_DEFAULT = 0.35   # nominal physical half-size, meters
_DEVICE_BBOX_HALF_M_BY_TYPE = {
    "on_off_light": 0.15,
    "dimmable_light": 0.15,
    "rvc": 0.18,
    "microwave": 0.25,
    "air_purifier": 0.25,
    "humidifier": 0.25,
    "dehumidifier": 0.25,
    "heat_pump": 0.40,
    "air_conditioner": 0.45,
    "fan": 0.45,
    "dishwasher": 0.45,
    "laundry_washer": 0.45,
    "laundry_dryer": 0.45,
    "freezer": 0.50,
    "refrigerator": 0.55,
    "tv": 0.55,
    "window_covering_controller": 0.60,
}
_DEVICE_BBOX_HALF_MIN = 18.0   # clamp, 0-1000 image units
_DEVICE_BBOX_HALF_MAX = 170.0


def _device_image_box(point_xyz, camera: Dict[str, Any], device_type: Optional[str] = None):
    """Project a device centroid into the image and pad it into a box.

    The padding is the device type's nominal half-size seen at the device's
    depth, per axis, so boxes shrink with distance and are square in real
    pixels (the 0-1000 grid is anisotropic; dividing by tan_h/tan_v per axis
    undoes that).

    Returns {"bbox_xyxy": [...] | None, "in_frame": bool}, or None when the
    point cannot be projected at all. A device that is in the room but outside
    the camera's view is reported with a null box rather than dropped, so the
    agent can tell "not visible" apart from "not present".
    """
    proj = _project_uvd(point_xyz, camera)
    if proj is None:
        return None
    u, v, depth = proj
    if abs(u) > 1.0 or abs(v) > 1.0:
        return {"bbox_xyxy": None, "in_frame": False}
    x, y = _uv_to_px1000(u, v)
    half_m = _DEVICE_BBOX_HALF_M_BY_TYPE.get(
        str(device_type or "").lower(), _DEVICE_BBOX_HALF_M_DEFAULT
    )
    tan_h, tan_v = _camera_tangents(camera)
    half_x = 500.0 * half_m / (depth * tan_h) if tan_h else _DEVICE_BBOX_HALF_MAX
    half_y = 500.0 * half_m / (depth * tan_v) if tan_v else _DEVICE_BBOX_HALF_MAX
    half_x = min(max(half_x, _DEVICE_BBOX_HALF_MIN), _DEVICE_BBOX_HALF_MAX)
    half_y = min(max(half_y, _DEVICE_BBOX_HALF_MIN), _DEVICE_BBOX_HALF_MAX)
    return {
        "bbox_xyxy": [
            _clamp1000(x - half_x),
            _clamp1000(y - half_y),
            _clamp1000(x + half_x),
            _clamp1000(y + half_y),
        ],
        "in_frame": True,
    }


def _mic_position(oracle: Dict[str, Any]):
    """World position of the microphone; falls back to the camera's optical
    center when the layout does not carry an explicit mic_xyz."""
    layout = oracle.get("layout") or {}
    if layout.get("mic_xyz"):
        return layout["mic_xyz"]
    camera = _camera_annotation(oracle)
    eye = camera.get("eye_position_xyz")
    if not eye:
        return None
    offset = camera.get("sensor_offset_xyz") or [0.0, 0.0, 0.0]
    return [eye[i] + offset[i] for i in range(3)]


def _camera_heading_axes(camera: Dict[str, Any]):
    """(forward, right) horizontal unit axes of the camera's heading. The DoA
    azimuth is measured against this heading, so the mic frame stays aligned
    with the camera rig the mic sits on."""
    forward = camera.get("forward_dir_xyz")
    if not forward:
        return None
    f_h = _unit([forward[0], 0.0, forward[2]])
    r_h = _unit(_cross3(f_h, [0.0, 1.0, 0.0]))
    return f_h, r_h


def _doa_at_mic(point_xyz, mic_xyz, camera: Dict[str, Any]):
    """Step 1 of DoA localization: direction of arrival of a source AT THE
    MICROPHONE. Azimuth is relative to the camera's horizontal heading (right
    positive), elevation is above the horizontal plane (up positive); range_m
    is the mic-to-source distance, kept only to correct the mic-to-camera
    parallax when re-projecting. None if positions are missing."""
    axes = _camera_heading_axes(camera)
    if not (point_xyz and mic_xyz and axes):
        return None
    f_h, r_h = axes
    d = [point_xyz[i] - mic_xyz[i] for i in range(3)]
    rng = math.sqrt(sum(c * c for c in d))
    if rng <= 1e-6:
        return None
    x = sum(d[i] * r_h[i] for i in range(3))
    z = sum(d[i] * f_h[i] for i in range(3))
    return {
        "azimuth_deg": math.degrees(math.atan2(x, z)),
        "elevation_deg": math.degrees(math.atan2(d[1], math.hypot(x, z))),
        "range_m": rng,
    }


def _doa_to_image_bbox(
    doa: Dict[str, Any],
    mic_xyz,
    camera: Dict[str, Any],
    half_px: float = None,
    band: bool = False,
):
    """Step 2 of DoA localization: re-project a mic-frame DoA into the camera
    image. Rebuilds the world-space ray from (azimuth, elevation), walks it
    range_m out of the mic, and projects that point through the camera pose;
    returns {bbox_xyxy (0-1000, top-left origin), in_frame} or None. half_px
    overrides the box half-size (0-1000 units); default _DOA_BBOX_HALF.
    band=True stretches the box over the full image height and judges
    in_frame horizontally only -- for predicted DoAs, whose elevation carries
    no information (the SELD model is biased to 0), so only the horizontal
    span is a real estimate."""
    axes = _camera_heading_axes(camera)
    if not (doa and mic_xyz and axes):
        return None
    f_h, r_h = axes
    az = math.radians(doa["azimuth_deg"])
    el = math.radians(doa["elevation_deg"])
    direction = [
        math.cos(el) * (math.cos(az) * f_h[i] + math.sin(az) * r_h[i])
        for i in range(3)
    ]
    direction[1] += math.sin(el)
    rng = doa.get("range_m") or 100.0
    point = [mic_xyz[i] + rng * direction[i] for i in range(3)]
    proj = _project_uvd(point, camera)
    if proj is None:
        return None
    u, v, _depth = proj
    x, y = _uv_to_px1000(u, v)
    half = _DOA_BBOX_HALF if half_px is None else half_px
    if band:
        return {
            "bbox_xyxy": [_clamp1000(x - half), 0, _clamp1000(x + half), 1000],
            "in_frame": abs(u) <= 1.0,
        }
    return {
        "bbox_xyxy": [
            _clamp1000(x - half),
            _clamp1000(y - half),
            _clamp1000(x + half),
            _clamp1000(y + half),
        ],
        "in_frame": abs(u) <= 1.0 and abs(v) <= 1.0,
    }


def _speaker_head_xyz(layout: Dict[str, Any]):
    """World position of the active speaker's head, from the scene layout."""
    person = layout.get("speaker") or layout.get("person") or {}
    if person.get("mouth_xyz"):
        return person["mouth_xyz"]
    pos_xz = person.get("position_xz")
    head_y = person.get("head_top_y")
    if pos_xz and head_y is not None:
        return [pos_xz[0], head_y - 0.15, pos_xz[1]]
    # c1/c4 layouts carry no head_top_y; the mouth position is an even better
    # anchor for a speech source when it is available.
    mouth = person.get("mouth_xyz")
    if mouth and len(mouth) == 3:
        return list(mouth)
    return None


def tool_asr(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Transcribe the speech in the audio recording.

    Use this when you could not hear or understand the person's spoken question
    clearly (e.g. it is masked by the device sound, or you have no audio input).
    Returns the exact transcript of what the person said; it does NOT describe
    any non-speech sound.

    Args:
      (none)

    Returns:
      {"status": {"code": int, "message": str}, "data": {"transcript": str | null}, "error": {"type": str, "detail": str}}
    """
    learned = _learned_tool_response("asr")
    if learned is not None:
        return learned
    oracle = get_tool_config().oracle or {}
    transcript = oracle.get("query_text")
    if not transcript:
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "transcript": None,
                    "detail": "No speech is available for this episode.",
                }
            )
        )
    return ResponseBuilder.from_result(Result.ok({"transcript": transcript}))


def _doa_estimates_for_event(
    oracle: Dict[str, Any], event: Dict[str, Any], sources: list
) -> list:
    """One DoA estimate per source of an event, re-projected into the image.

    Oracle mode measures the true direction from the layout geometry; pred
    mode aggregates the SELD model's frame directions for the event (already
    measured at the mic in the camera frame). Both re-project through the
    camera pose the same way."""
    layout = oracle.get("layout") or {}
    camera = _camera_annotation(oracle)
    mic = _mic_position(oracle)
    pred_half_px = None
    if _pred_audio_tool_enabled():
        hfov = camera.get("hfov_deg") or 90.0
        pred_half_px = min(500.0, _OVSELD_BBOX_HALF_DEG / hfov * 1000.0)
    estimates = []
    for source in sources:
        if _pred_audio_tool_enabled():
            doa = _ovseld_doa(event, source)
        else:
            if source == "device_sound":
                point = (oracle.get("target_device") or {}).get("centroid_xyz")
            else:
                point = _speaker_head_xyz(layout)
            # Two-stage DoA: direction measured at the mic first, then that
            # direction re-projected into the image through the camera pose.
            doa = _doa_at_mic(point, mic, camera)
        if doa is None:
            continue
        box = _doa_to_image_bbox(
            doa, mic, camera, half_px=pred_half_px,
            band=_pred_audio_tool_enabled(),
        )
        if box is None:
            if not _pred_audio_tool_enabled():
                continue
            # Predicted directions can point outside the camera's view (the
            # re-projected ray falls behind the image plane). The azimuth is
            # still the reliable part of the reading, so report it with a null
            # box instead of dropping the estimate.
            box = {"bbox_xyxy": None, "in_frame": False}
        estimate = {
            "source": source,
            "bbox_xyxy": box["bbox_xyxy"],
            "in_frame": box["in_frame"],
        }
        # Raw angles are hidden by default: agents anchor on the numeric
        # azimuth/elevation (the least reliable part of a predicted reading)
        # instead of the deliberately widened image box. SIMUHOME_DOA_ANGLES=1
        # restores the old payload for reproducibility.
        if os.getenv("SIMUHOME_DOA_ANGLES", "").lower() in ("1", "true", "yes"):
            estimate["azimuth_deg"] = round(doa["azimuth_deg"], 1)
            estimate["elevation_deg"] = round(doa["elevation_deg"], 1)
        estimates.append(estimate)
    return estimates


def _sound_label(oracle: Dict[str, Any], event: Dict[str, Any], source: str) -> str:
    """Human-readable label for one sound source of an event.

    Speech is always "speech". A device sound is labelled with the episode's
    free-text sound description (e.g. "upbeat music") when the oracle carries
    one -- the same wording the sound was generated from -- falling back to
    the generic class label. In pred mode the label is the SELD model's class
    for the event (the description is not observable from audio alone)."""
    if source == "speech":
        return "speech"
    if _pred_audio_tool_enabled():
        for cls in event.get("classes") or []:
            if cls != "speech":
                return str(cls)
        return "device sound"
    description = oracle.get("target_sound_description")
    if description:
        return str(description)
    kind = oracle.get("target_sound_kind")
    if not kind:
        kind = (oracle.get("target_device") or {}).get("sound_kind")
    return str(_SOUND_KIND_LABELS.get(kind, kind) or "device sound")


def tool_estimate_doa(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Report each sound in the recording: what kind of sound it is, and its approximate direction as a bounding box [x_min, y_min, x_max, y_max] on the 0-1000 image scale, origin top-left. Use it when several devices or people could be the source and they need to be told apart by the sound. The direction is measured from the audio and is approximate; the box always spans the full image height (audio cannot measure a sound's height), so only its horizontal position is meaningful. A sound coming from outside the camera view has bbox_xyxy null and in_frame false. A listed sound is only what was heard: it is not evidence that the particular thing the person described is sounding, and when no listed sound matches the KIND they described, that sound may simply not be present. It does NOT name the device or the person making each sound, and does NOT transcribe the speech.

    One call analyses the whole recording and returns one entry per sound
    heard: a short description of the sound (e.g. "upbeat music", or "speech"
    for a person talking) and that sound's direction box.

    When a direction-annotated image of the room is available it is shown with
    this tool's result: each sound's direction box is drawn on it and badged
    "S1", "S2", ... and each entry's sound_label is its badge (null for sounds
    outside the camera view). These S-badges number the SOUNDS only and are
    unrelated to any other badge numbering; compare boxes, never badge
    numbers.

    Args:
      (none)

    Returns:
      {"status": {"code": int, "message": str}, "data": {"sounds": [{"sound": str, "sound_label": str | null, "bbox_xyxy": [int, int, int, int] | null, "in_frame": bool}]}, "error": {"type": str, "detail": str}}
    """
    learned = _learned_tool_response("estimate_doa")
    if learned is not None:
        # Region-form records carry no S-badge image, so a sound_label from an
        # older cache would reference a badge the agent never sees -- drop it.
        sounds = ((learned.get("data") or {}) if isinstance(learned, dict) else {}).get("sounds")
        if isinstance(sounds, list):
            for sound in sounds:
                if isinstance(sound, dict) and "direction" in sound:
                    sound.pop("sound_label", None)
        return learned
    oracle = get_tool_config().oracle or {}
    # Learned-prediction backend: serve the precomputed sounds verbatim.
    if _learned_audio_tool_enabled():
        learned = oracle.get("learned_sounds")
        if learned:
            return ResponseBuilder.from_result(Result.ok({"sounds": learned}))
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "sounds": [],
                    "detail": "No audio scene is available for this episode.",
                }
            )
        )
    events = _audio_event_table(oracle)
    # c3v/c1/c4 (and their variants, e.g. "c4_infeasible"): the tool reports
    # only the speech (so badge 1 = the speaker). c2/c3a keep both the device
    # sound and the speech.
    case = str(oracle.get("case") or "").lower()
    speech_only = case.startswith(("c3v", "c1", "c4"))
    sounds: list[Dict[str, Any]] = []
    seen = set()
    for event in events:
        sources = event["sources"]
        if speech_only:
            sources = [s for s in sources if s == "speech"]
        for estimate in _doa_estimates_for_event(oracle, event, sources):
            entry = {"sound": _sound_label(oracle, event, estimate["source"])}
            entry.update({k: v for k, v in estimate.items() if k != "source"})
            # The oracle timeline lists the device sound in every event it
            # spans; the box is identical each time, so report it once.
            key = (entry["sound"], tuple(entry["bbox_xyxy"] or ()))
            if key in seen:
                continue
            seen.add(key)
            sounds.append(entry)
    # Badges "S1", "S2", ... in list order over the in-frame boxes: the
    # pre-rendered DoA image (make_doa_images.py) draws its badges with the
    # same rule, so sound_label here matches the badge in the attached image.
    # The S prefix keeps them visually distinct from the plain-number DEVICE
    # badges of the get_room_devices reference image -- agents were conflating
    # the two numbering schemes.
    label = 0
    for entry in sounds:
        if entry.get("bbox_xyxy"):
            label += 1
            entry["sound_label"] = f"S{label}"
        else:
            entry["sound_label"] = None
    if not sounds:
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "sounds": [],
                    "detail": "No audio scene is available for this episode.",
                }
            )
        )
    return ResponseBuilder.from_result(Result.ok({"sounds": sounds}))


def _pixel_to_1000(value: float, extent: float) -> int:
    if extent <= 0:
        return 0
    return _clamp1000(float(value) / float(extent) * 1000.0)


def tool_estimate_pointing(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Localize a chosen person's visible pointing hand and the direction it points: a hand box and a ray [start_x, start_y, end_x, end_y] that starts at the hand, both on the 0-1000 image scale (origin top-left). The ray gives only a direction from the hand -- what is pointed at lies further along the extended ray. The hand or its direction may not be localizable, and the result never names a target device.

    Args:
      people_label (str): The people_label of the person whose pointing to read, as reported by people_detection, e.g. "P1". [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"hand_bbox_xyxy": [int, int, int, int] | null, "ray_xyxy": [int, int, int, int] | null, "in_frame": bool}, "error": {"type": str, "detail": str}}
    """
    label = str(args.get("people_label") or "").strip()
    if _people_label_index(label) is None:
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.VALIDATION_ERROR,
                "UnknownPeopleLabel",
                f"people_label '{label}' is not a people_detection label like 'P1'.",
            )
        )
    label = label.upper()

    learned = _learned_pointing_response(label)
    if learned is not None:
        return learned

    oracle = get_tool_config().oracle or {}
    speaker_bbox = _people_label_bbox(oracle, label)
    if speaker_bbox is None:
        return _unknown_people_label_response(oracle, label)

    cached = oracle.get("pointing_cache")
    if isinstance(cached, dict):
        return _cached_pointing_response(cached, speaker_bbox)

    layout = (oracle.get("layout") or {})
    render = layout.get("render") or {}
    primary = layout.get("person") or layout.get("speaker") or {}
    person = primary
    try:
        detected, _camera = _detected_people(oracle)
        selected = min(
            detected,
            key=lambda candidate: _bbox_center_distance(
                speaker_bbox, candidate["bbox_xyxy"]
            ),
        )
        person = selected.get("layout") or primary
    except (ValueError, KeyError):
        pass
    is_primary = person is primary or (
        person.get("user_id") is not None
        and person.get("user_id") == primary.get("user_id")
    )
    hand = person.get("hand_uv") or (render.get("hand_uv") if is_primary else None)
    elbow = person.get("elbow_uv") or (render.get("elbow_uv") if is_primary else None)
    mouth = person.get("mouth_uv") or (render.get("mouth_uv") if is_primary else None)
    head_top = person.get("head_top_uv") or (render.get("head_top_uv") if is_primary else None)
    base = person.get("base_uv") or (render.get("base_uv") if is_primary else None)
    resolution = (
        (render.get("camera") or {}).get("resolution")
        or (layout.get("camera") or {}).get("resolution")
        or [1024, 576]
    )
    try:
        width, height = float(resolution[0]), float(resolution[1])
        hx, hy = float(hand[0]), float(hand[1])
        ex, ey = float(elbow[0]), float(elbow[1])
    except (TypeError, ValueError, IndexError):
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "hand_bbox_xyxy": None,
                    "ray_xyxy": None,
                    "in_frame": False,
                    "detail": "No pointing gesture could be localized in this episode.",
                }
            )
        )

    # Confirm that the selected person box belongs to the rendered speaker.
    # C1 kid clips historically placed the acoustic mouth source at the adult
    # mouth height, which can sit above the rendered child's body.  The union
    # layout now carries the actual head-top/base projection, so use the body
    # centre as the identity anchor and retain mouth only as a legacy fallback.
    anchor = None
    if (
        isinstance(head_top, (list, tuple)) and len(head_top) == 2
        and isinstance(base, (list, tuple)) and len(base) == 2
    ):
        anchor = [
            (float(head_top[0]) + float(base[0])) / 2.0,
            (float(head_top[1]) + float(base[1])) / 2.0,
        ]
    elif isinstance(mouth, (list, tuple)) and len(mouth) == 2:
        anchor = [float(mouth[0]), float(mouth[1])]
    if anchor is not None:
        mx = anchor[0] / width * 1000.0
        my = anchor[1] / height * 1000.0
        if not (
            speaker_bbox[0] <= mx <= speaker_bbox[2]
            and speaker_bbox[1] <= my <= speaker_bbox[3]
        ):
            return ResponseBuilder.from_result(
                Result.ok(
                    {
                        "hand_bbox_xyxy": None,
                        "ray_xyxy": None,
                        "in_frame": False,
                        "detail": "The selected speaker has no localized pointing gesture.",
                    }
                )
            )

    dx, dy = hx - ex, hy - ey
    norm = math.hypot(dx, dy)
    if norm <= 1e-6:
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "hand_bbox_xyxy": None,
                    "ray_xyxy": None,
                    "in_frame": False,
                    "detail": "The hand is visible but its pointing direction is unavailable.",
                }
            )
        )

    ray_len_px = max(60.0, 0.18 * min(width, height))
    rx = hx + dx / norm * ray_len_px
    ry = hy + dy / norm * ray_len_px
    hand_half_px = max(22.0, 0.055 * min(width, height))
    return ResponseBuilder.from_result(
        Result.ok(
            {
                "hand_bbox_xyxy": [
                    _pixel_to_1000(hx - hand_half_px, width),
                    _pixel_to_1000(hy - hand_half_px, height),
                    _pixel_to_1000(hx + hand_half_px, width),
                    _pixel_to_1000(hy + hand_half_px, height),
                ],
                "ray_xyxy": [
                    _pixel_to_1000(hx, width),
                    _pixel_to_1000(hy, height),
                    _pixel_to_1000(rx, width),
                    _pixel_to_1000(ry, height),
                ],
                "in_frame": 0.0 <= hx <= width and 0.0 <= hy <= height,
            }
        )
    )


def _image_direction_label(x: float, z: float) -> str:
    """Name the image-space direction of a horizontal world vector decomposed
    into camera axes (x: + toward image-right, z: + away from the camera)."""
    ang = math.degrees(math.atan2(x, z))
    if abs(ang) <= 22.5:
        return "away from the camera (deeper into the scene)"
    if abs(ang) >= 157.5:
        return "toward the camera (out of the image)"
    side = "image-right" if x > 0 else "image-left"
    if abs(ang) < 67.5:
        return f"{side}, angled away from the camera"
    if abs(ang) > 112.5:
        return f"{side}, angled toward the camera"
    return side


def _person_facing_annotation(
    person: Dict[str, Any], camera: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Translate a person's body orientation into image directions.

    Uses body_forward_xz when the layout has it, else facing_yaw_deg
    (convention verified against layouts: forward_xz = (sin yaw, cos yaw)).
    Camera axes follow _project_uvd: right = cross(forward, up), +u = image
    right. Returns None when either orientation or camera pose is missing.
    """
    fwd_xz = person.get("body_forward_xz")
    if not fwd_xz:
        yaw = person.get("facing_yaw_deg")
        # C1 device-absent renders did not persist facing_yaw_deg, but do carry
        # the exact final elbow/hand world coordinates.  The pointing forearm
        # is aligned with the body-facing target direction, so it is a safe
        # fallback for a pose hint instead of failing the tool outright.
        if yaw is None:
            hand = person.get("hand_xyz")
            elbow = person.get("elbow_xyz")
            if hand and elbow and len(hand) >= 3 and len(elbow) >= 3:
                yaw = math.degrees(
                    math.atan2(float(hand[0]) - float(elbow[0]), float(hand[2]) - float(elbow[2]))
                )
        if yaw is None:
            return None
        r = math.radians(float(yaw))
        fwd_xz = [math.sin(r), math.cos(r)]
    cam_fwd = camera.get("forward_dir_xyz")
    if not cam_fwd:
        return None
    f = _unit([fwd_xz[0], 0.0, fwd_xz[1]])
    cf = _unit([cam_fwd[0], 0.0, cam_fwd[2]])
    cr = _unit(_cross3(cf, [0.0, 1.0, 0.0]))

    def decompose(w):
        return (
            sum(w[i] * cr[i] for i in range(3)),
            sum(w[i] * cf[i] for i in range(3)),
        )

    person_right = _cross3(f, [0.0, 1.0, 0.0])
    fx, fz = decompose(f)
    rx, rz = decompose(person_right)
    front = _image_direction_label(fx, fz)
    right = _image_direction_label(rx, rz)
    left = _image_direction_label(-rx, -rz)
    return {
        # 0 = facing away from the camera, +/-180 = facing the camera,
        # +90 = facing image-right, -90 = facing image-left.
        "yaw_deg_in_camera": round(math.degrees(math.atan2(fx, fz)), 1),
        "front_toward": front,
        "their_right_toward": right,
        "their_left_toward": left,
        "hint": (
            f"This person faces {front}. Their RIGHT-hand side points "
            f"{right}; their LEFT points {left}. A request like "
            '"the device on my right" means the person\'s right, NOT the '
            "image's right."
        ),
    }


def _pred_people(oracle: Dict[str, Any]):
    """People from the DirectMHP prediction record, numbered left-to-right.

    Each entry mirrors the oracle _detected_people shape ({person_id,
    bbox_xyxy, in_frame}) plus "pred": the raw DirectMHP person record whose
    derived block carries the facing directions. bbox_xyxy is the predicted
    head box, already on the 0-1000 image scale. No layout ground truth is
    read; a missing/empty prediction file means no people are reported.
    """
    record = oracle.get("directmhp") or {}
    people = []
    for person in record.get("people") or []:
        bbox = person.get("bbox_xyxy")
        if not bbox or len(bbox) != 4:
            continue
        people.append(
            {
                "bbox_xyxy": [_clamp1000(float(v)) for v in bbox],
                "in_frame": True,
                "conf": person.get("conf"),
                "pred": person,
            }
        )
    people.sort(key=lambda p: p["bbox_xyxy"][0])
    for idx, person in enumerate(people):
        person["person_id"] = f"person_{idx}"
    return people


def _pred_facing(pred: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Facing annotation from a DirectMHP person record's derived block, in the
    same facing shape people_detection reports for the oracle path."""
    derived = (pred or {}).get("derived") or {}
    front = derived.get("front_toward")
    right = derived.get("their_right_toward")
    left = derived.get("their_left_toward")
    if not front or not right or not left:
        return None
    return {
        "yaw_deg_in_camera": derived.get("yaw_deg_in_camera"),
        "front_toward": front,
        "their_right_toward": right,
        "their_left_toward": left,
        "hint": (
            f"This person faces {front}. Their RIGHT-hand side points "
            f"{right}; their LEFT points {left}. A request like "
            '"the device on my right" means the person\'s right, NOT the '
            "image's right."
        ),
    }


def _detected_people(oracle: Dict[str, Any]):
    """Project every rendered person into the image, numbered left-to-right.

    Returns ([{person_id, bbox_xyxy, in_frame, layout}], camera) where layout
    is the person's raw layout record. The left-to-right numbering is shared by
    every people consumer (people_detection, match_face, evidence memory) so
    the P-labels and internal person ids agree; the layout
    lists the speaker first, so numbering by list order would hand over who is
    talking -- ordering by position keeps that answerable only via estimate_doa
    on a speech event.

    In pred mode (SIMUHOME_PRED_HEAD_TOOL) the people come from the DirectMHP
    prediction record instead of the layout, so every consumer (the merged
    people_head_pose tool and the evidence memory) sees the same predicted
    boxes and poses.
    """
    if _pred_head_tool_enabled():
        return _pred_people(oracle), _camera_annotation(oracle)
    layout = oracle.get("layout") or {}
    # Every rendered human in the scene: the "people" list where the layout
    # has one (c1/c4), plus the singleton entries (c2 person, c3 speaker,
    # c3 hard's untarget_person, c4's untarget_person which duplicates a
    # "people" entry). Merge them all and dedupe by position -- dropping
    # untarget_person here is exactly the bug that made two-person scenes
    # report a single person.
    candidates = list(layout.get("people") or layout.get("persons") or [])
    for key in ("speaker", "person", "extra_person", "untarget_person"):
        entry = layout.get(key)
        if entry:
            candidates.append(entry)
    persons, seen = [], set()
    for person in candidates:
        pos = person.get("position_xz") if isinstance(person, dict) else None
        if not pos or len(pos) != 2:
            continue
        k = (round(float(pos[0]), 2), round(float(pos[1]), 2))
        if k in seen:
            continue
        seen.add(k)
        persons.append(person)
    camera = _camera_annotation(oracle)
    tan_h, _tan_v = _camera_tangents(camera)
    people = []
    for person in persons:
        pos_xz = person.get("position_xz")
        floor_y = person.get("floor_y")
        head_y = person.get("head_top_y")
        if not pos_xz or floor_y is None or head_y is None:
            continue
        top = _project_uvd([pos_xz[0], head_y, pos_xz[1]], camera)
        bottom = _project_uvd([pos_xz[0], floor_y, pos_xz[1]], camera)
        if top is None or bottom is None:
            continue
        x_top, y_top = _uv_to_px1000(top[0], top[1])
        x_bot, y_bot = _uv_to_px1000(bottom[0], bottom[1])
        # Body half-width: ~0.35 m at the person's depth, in 0-1000 units.
        depth = top[2]
        half_w = (0.35 / (depth * tan_h)) * 500.0 if tan_h and depth else 40.0
        x_center = (x_top + x_bot) / 2.0
        x_min = x_center - half_w
        x_max = x_center + half_w
        y_min = min(y_top, y_bot)
        y_max = max(y_top, y_bot)

        # A pointing/reaching arm can extend well outside the nominal upright
        # body cylinder.  Union exact projected joints into the person box so
        # people_detection covers the whole rendered person instead of cutting
        # off the hand (or, for a raised arm, the top of the figure).
        resolution = camera.get("resolution") or [1024, 576]
        width, height = float(resolution[0]), float(resolution[1])
        pad_x = 0.035 * 1000.0
        pad_y = 0.055 * 1000.0
        for key in ("hand_uv", "wrist_uv", "elbow_uv", "shoulder_uv"):
            uv = person.get(key)
            if not isinstance(uv, (list, tuple)) or len(uv) != 2:
                continue
            try:
                joint_x = float(uv[0]) / width * 1000.0
                joint_y = float(uv[1]) / height * 1000.0
            except (TypeError, ValueError, ZeroDivisionError):
                continue
            x_min = min(x_min, joint_x - pad_x)
            x_max = max(x_max, joint_x + pad_x)
            y_min = min(y_min, joint_y - pad_y)
            y_max = max(y_max, joint_y + pad_y)
        people.append(
            {
                "bbox_xyxy": [
                    _clamp1000(x_min),
                    _clamp1000(y_min),
                    _clamp1000(x_max),
                    _clamp1000(y_max),
                ],
                "in_frame": abs(top[0]) <= 1.0 or abs(bottom[0]) <= 1.0,
                "layout": person,
            }
        )
    people.sort(key=lambda p: p["bbox_xyxy"][0])
    for idx, person in enumerate(people):
        person["person_id"] = f"person_{idx}"
    return people, camera


# NOTE: removed from the agent tool surface (people_detection reports each
# person's facing directly, so a separate head-pose call was redundant). The
# function stays as an internal helper; it is NOT in TOOL_REGISTRY and never
# rendered to the agent.
def tool_head_pose_estimation(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    (Internal head/body pose lookup -- not an agent tool) Given a person_id reported by people_detection, tell which image direction that person's FRONT, RIGHT and LEFT point -- required for egocentric requests like "the device on my right", where "my right" is that person's right, NOT the image's right (they only coincide when the person faces away from the camera; mirrored when they face the camera).

    Args:
      person_id (str): a person_id from a prior people_detection call, e.g. "person_0". [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"person_id": str, "yaw_deg_in_camera": float, "front_toward": str, "their_right_toward": str, "their_left_toward": str, "hint": str}, "error": {"type": str, "detail": str}}
    """
    person_id = str(args.get("person_id") or "").strip()
    learned = _learned_tool_response(
        "head_pose_estimation", item_key=person_id
    )
    if learned is not None:
        return learned

    oracle = get_tool_config().oracle or {}
    detected, camera = _detected_people(oracle)
    if not detected:
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.VALIDATION_ERROR,
                "NoPeopleVisible",
                "No person is visible in this scene.",
            )
        )
    match = next((p for p in detected if p["person_id"] == person_id), None)
    if match is None:
        known = ", ".join(p["person_id"] for p in detected)
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.VALIDATION_ERROR,
                "UnknownPersonId",
                f"person_id '{person_id}' not found; people_detection reported: {known}.",
            )
        )
    if _pred_head_tool_enabled():
        facing = _pred_facing(match.get("pred") or {})
    else:
        facing = _person_facing_annotation(match["layout"], camera)
    if facing is None:
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.INTERNAL_ERROR,
                "PoseUnavailable",
                f"No orientation annotation is available for '{person_id}'.",
            )
        )
    return ResponseBuilder.from_result(Result.ok({"person_id": person_id, **facing}))


def tool_people_detection(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Report every person visible in the room image: a people_label ("P1", "P2", ... -- the badge in the attached image), a bounding box [x_min, y_min, x_max, y_max] on the 0-1000 image scale (origin top-left), and -- when available -- which image direction that person's FRONT, RIGHT and LEFT point. Use it when more than one person may be visible, and it is a REQUIRED first call before the person-specific tools (estimate_head_pos, estimate_pointing) -- they only accept a people_label this tool reported. The facing readings define that person's viewpoint: "my right" spoken by a person is THAT person's right, NOT the image's right (they coincide only when the person faces away from the camera, and are mirrored when they face the camera). Detections are estimates: boxes can be off and facing fields may be null. It does NOT say which person is speaking.

    One call returns one entry per visible person. people_label is the handle
    the other people tools accept as input.

    When an annotated image of the room is attached, its P-badges number the
    PEOPLE only and are unrelated to any other badge numbering; compare
    boxes, never badge numbers.

    Args:
      (none)

    Returns:
      {"status": {"code": int, "message": str}, "data": {"people": [{"people_label": str, "bbox_xyxy": [int, int, int, int], "in_frame": bool, "front_toward": str | null, "their_right_toward": str | null, "their_left_toward": str | null}]}, "error": {"type": str, "detail": str}}
    """
    learned = _learned_tool_response("people_detection")
    if learned is not None:
        data = learned.get("data") if isinstance(learned, dict) else None
        people = data.get("people") if isinstance(data, dict) else None
        if isinstance(people, list):
            for idx, person in enumerate(people, 1):
                if isinstance(person, dict):
                    person.setdefault("people_label", f"P{idx}")
                    person.pop("person_id", None)
                    for key in (
                        "front_toward",
                        "their_right_toward",
                        "their_left_toward",
                    ):
                        person.setdefault(key, None)
        return learned
    oracle = get_tool_config().oracle or {}
    # Learned-prediction backend (c2/c3 caches): serve the DirectMHP-based
    # people_labels.json verbatim (runner injects oracle["learned_people"]
    # from tool_cache/learned). Never fall through to the layout ground truth
    # in a learned run -- an empty cache means "no people detected".
    if _learned_audio_tool_enabled():
        learned_people = oracle.get("learned_people")
        if learned_people:
            return ResponseBuilder.from_result(
                Result.ok({"people": learned_people})
            )
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "people": [],
                    "detail": "No person is visible in this scene.",
                }
            )
        )
    detected, camera = _detected_people(oracle)
    people = []
    for idx, person in enumerate(detected, 1):
        entry = {
            "people_label": f"P{idx}",
            "bbox_xyxy": person["bbox_xyxy"],
            "in_frame": person["in_frame"],
        }
        facing = (
            _person_facing_annotation(person.get("layout") or {}, camera)
            if camera
            else None
        )
        for key in ("front_toward", "their_right_toward", "their_left_toward"):
            entry[key] = (facing or {}).get(key)
        people.append(entry)
    if not people:
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "people": [],
                    "detail": "No person is visible in this scene.",
                }
            )
        )
    return ResponseBuilder.from_result(Result.ok({"people": people}))


def tool_estimate_head_pos(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    (People head/body pose) Report which image direction a chosen person's FRONT, RIGHT and LEFT point, given that person's people_label from people_detection. Use it when an egocentric direction must be resolved -- a request phrased from a person's viewpoint like "on my right/left" or "in front of me": "my right" spoken by that person is THAT person's right, NOT the image's right (they coincide only when the person faces away from the camera, and are mirrored when they face the camera). The pose is an estimate and may be unavailable for some people.

    When people_detection already reports a person's facing, that reading is
    the same and a second call is unnecessary.

    Args:
      people_label (str): A people_label returned by people_detection, e.g. "P1". [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"front_toward": str, "their_right_toward": str, "their_left_toward": str}, "error": {"type": str, "detail": str}}
    """
    label = str(args.get("people_label") or "").strip()
    index = _people_label_index(label)
    if index is None:
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.VALIDATION_ERROR,
                "UnknownPeopleLabel",
                f"people_label '{label}' is not a people_detection label like 'P1'.",
            )
        )
    label = label.upper()

    learned = _learned_tool_response("estimate_head_pos", item_key=label)
    if learned is not None:
        return learned

    oracle = get_tool_config().oracle or {}
    detected, camera = _detected_people(oracle)
    if index >= len(detected):
        return _unknown_people_label_response(oracle, label)
    person = detected[index]
    facing = (
        _person_facing_annotation(person.get("layout") or {}, camera)
        if camera
        else None
    )
    if not facing or not facing.get("front_toward"):
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.INTERNAL_ERROR,
                "PoseUnavailable",
                f"No pose annotation is available for '{label}'.",
            )
        )
    return ResponseBuilder.from_result(
        Result.ok(
            {
                "front_toward": facing.get("front_toward"),
                "their_right_toward": facing.get("their_right_toward"),
                "their_left_toward": facing.get("their_left_toward"),
            }
        )
    )


def tool_people_head_pose(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    (Predicted people detection + head/body pose) Find every person visible in the room image and, for each, which image direction their FRONT, RIGHT and LEFT point. Predicted replacement for people_detection: one call returns the boxes and the poses together. The pose is required for egocentric requests like "the device on my right", where "my right" is that person's right, NOT the image's right (they only coincide when the person faces away from the camera; mirrored when they face the camera). Boxes are predicted head boxes, [x_min, y_min, x_max, y_max] on a 0-1000 scale, origin top-left. It does NOT say which person is speaking (use estimate_doa on a speech event for that).

    Args:
      (none)

    Returns:
      {"status": {"code": int, "message": str}, "data": {"people": [{"people_label": str, "bbox_xyxy": [int, int, int, int], "confidence": float, "yaw_deg_in_camera": float, "front_toward": str, "their_right_toward": str, "their_left_toward": str}]}, "error": {"type": str, "detail": str}}
    """
    oracle = get_tool_config().oracle or {}
    detected, _camera = _detected_people(oracle)
    people = []
    for idx, person in enumerate(detected, 1):
        entry: Dict[str, Any] = {
            "people_label": f"P{idx}",
            "bbox_xyxy": person["bbox_xyxy"],
            "in_frame": person.get("in_frame", True),
        }
        if person.get("conf") is not None:
            entry["confidence"] = person["conf"]
        facing = _pred_facing(person.get("pred") or {})
        if facing is not None:
            entry.update(facing)
        people.append(entry)
    if not people:
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "people": [],
                    "detail": "No person is detected in this scene.",
                }
            )
        )
    return ResponseBuilder.from_result(Result.ok({"people": people}))


def tool_audio_event_doa(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    (Audio scene analysis) Report each sound in the recording: what kind of sound it is, and its approximate direction in the image -- the spatial hint for telling apart WHICH device is making the sound, or WHICH of several people is speaking, when you cannot decide between candidates.

    One call analyses the whole recording and returns the sound events heard
    -- each with a time span in seconds and its classes (e.g. speech / music /
    alarm beeping / machine operating hum) -- and, per event, one direction
    estimate for each sound source in it ("speech" and/or "device_sound"):
    that direction's bounding box [x_min, y_min, x_max, y_max] in the image,
    on a 0-1000 scale with the origin at the top-left corner -- the same
    coordinates get_room_devices reports each device's box in, so the two can
    be compared directly. Call it especially when you cannot tell the source
    apart: e.g. either of two devices could be making the sound you hear, or
    more than one person is visible and you need to know which one is
    speaking. The box always spans the full image height (audio cannot
    measure a sound's height), so compare candidates by left/right position
    alone: the candidate whose horizontal span overlaps or lies closest to
    the box is the likelier source, regardless of how high or low it sits in
    the image. A sound whose direction points outside the camera view has
    bbox_xyxy null and in_frame false. It does NOT name the device or the
    person, and does NOT transcribe the speech (use asr for the spoken
    question).

    The readings are measured from the recorded audio and can be somewhat
    inaccurate: the sound class is occasionally wrong and the direction is
    approximate. Treat them as a hint, not a verdict -- before committing to
    a device, confirm with the device's actual state (e.g. Alarm.AlarmActive,
    OperationalState or MediaPlayback.CurrentState via get_attribute /
    get_room_states) and with what you see; when the audio hint and the
    device state disagree, trust the state.

    Args:
      (none)

    Returns:
      {"status": {"code": int, "message": str}, "data": {"events": [{"event_id": str, "start_s": float, "end_s": float, "classes": [str], "estimates": [{"source": str, "bbox_xyxy": [int, int, int, int] | null, "in_frame": bool}]}]}, "error": {"type": str, "detail": str}}
    """
    oracle = get_tool_config().oracle or {}
    events = _audio_event_table(oracle)
    if not events:
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "events": [],
                    "detail": "No audio scene is available for this episode.",
                }
            )
        )
    public = []
    for event in events:
        public.append(
            {
                "event_id": event["event_id"],
                "start_s": event["start_s"],
                "end_s": event["end_s"],
                "classes": event["classes"],
                "estimates": _doa_estimates_for_event(
                    oracle, event, event["sources"]
                ),
            }
        )
    return ResponseBuilder.from_result(Result.ok({"events": public}))


def tool_match_face(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Identify one detected person against the household face gallery. When the request depends on WHO is speaking ("my room", "my light"), find the speaker's people_label (speech direction -> person) and call this to get a match confidence for every household member -- the highest-scoring member is the most likely identity, and get_users maps that user to their room.

    Args:
      people_label (str): A people_label returned by people_detection, e.g. "P1". [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"people_label": str, "scores": {str: float}}, "error": {"type": str, "detail": str}}
    """
    label = str(args.get("people_label") or "").strip()
    # P-labels are assigned by enumeration order everywhere people are listed
    # (people_detection, the learned cache records, _detected_people), so
    # "P<n>" resolves to the n-th person = internal id "person_<n-1>".
    index = _people_label_index(label)
    if index is None:
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.VALIDATION_ERROR,
                "UnknownPeopleLabel",
                f"people_label '{label}' is not a people_detection label like 'P1'.",
            )
        )
    label = label.upper()
    person_id = f"person_{index}"
    learned = _learned_tool_response("match_face", item_key=label)
    if isinstance(learned, dict) and learned.get("data") is None:
        # Older caches (an earlier tool cache) key match_face items by the internal
        # id ("person_0"); current caches use the people_label ("P1"). Swap in
        # the legacy lookup only when it actually resolves, so a genuinely
        # unknown label keeps the original error.
        fallback = _learned_tool_response("match_face", item_key=person_id)
        if isinstance(fallback, dict) and fallback.get("data") is not None:
            learned = fallback
    if learned is not None:
        data = learned.get("data") if isinstance(learned, dict) else None
        if isinstance(data, dict):
            data.pop("person_id", None)
            data.setdefault("people_label", label)
        return learned

    oracle = get_tool_config().oracle or {}
    detected, _camera = _detected_people(oracle)
    if index >= len(detected):
        return _unknown_people_label_response(oracle, label)
    match = detected[index]
    roster_ids = [
        str(user.get("user_id"))
        for user in (oracle.get("users") or [])
        if isinstance(user, dict) and user.get("user_id")
    ]
    matched_user = (match.get("layout") or {}).get("user_id")
    if matched_user not in roster_ids:
        matched_user = None
    scores = {
        user_id: (1.0 if user_id == matched_user else 0.0)
        for user_id in roster_ids
    }
    return ResponseBuilder.from_result(
        Result.ok(
            {
                "people_label": label,
                "scores": scores,
            }
        )
    )


def tool_verify_speaker(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Compare the request's speaking voice with one household member's enrolled voice and report the similarity confidence (higher = more likely the same speaker). Use it to rank get_users candidates as the speaker when the face match is unavailable or ambiguous; call it for each candidate and compare the scores.

    Args:
      candidate_user_id (str): A user_id returned by get_users. [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"candidate_user_id": str, "score": float}, "error": {"type": str, "detail": str}}
    """
    candidate = str(args.get("candidate_user_id") or "").strip()
    learned = _learned_tool_response("verify_speaker", item_key=candidate)
    if learned is not None:
        return learned

    oracle = get_tool_config().oracle or {}
    roster_ids = {
        str(user.get("user_id"))
        for user in (oracle.get("users") or [])
        if isinstance(user, dict) and user.get("user_id")
    }
    if candidate not in roster_ids:
        known = ", ".join(sorted(roster_ids)) or "(none)"
        return ResponseBuilder.from_result(
            Result.fail(
                ErrorCode.VALIDATION_ERROR,
                "UnknownUserId",
                f"candidate_user_id '{candidate}' is not in get_users; known users: {known}.",
            )
        )
    speaker_id = (oracle.get("speaker") or {}).get("user_id")
    same = bool(speaker_id and candidate == str(speaker_id))
    return ResponseBuilder.from_result(
        Result.ok(
            {
                "candidate_user_id": candidate,
                "score": 1.0 if same else 0.0,
            }
        )
    )


def tool_get_users(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    List household members and their room_id mappings; use this for room information associated with a person before looking up room devices, and reuse the returned user_id and room_id rather than inventing identifiers.

    Use this to resolve personal references in the request -- e.g. "my room"
    (the speaker's own room) or "Grandpa's room". Each user carries a user_id,
    their relation in the household (e.g. "grandpa"), and the room_id of their
    room; combine it with who is speaking and the rooms/devices tools.

    Args:
      (none)

    The tool observation also attaches each member's enrolled face image and
    reference voice clip, in user order. These are identity references, not
    evidence that the member is the current speaker or is visible; use
    match_face / verify_speaker when an explicit comparison is needed.

    Returns:
      {"status": {"code": int, "message": str}, "data": {"users": [{"user_id": str, "relation": str, "room_id": str, "age_range": str, "gender": str, "face_image": str | null, "voice_clip": str | null}]}, "error": {"type": str, "detail": str}}
    """
    oracle = get_tool_config().oracle or {}
    users = oracle.get("users") or []
    public = [
        {
            k: u.get(k)
            for k in (
                "user_id",
                "relation",
                "room_id",
                "age_range",
                "gender",
                "face_image",
                "voice_clip",
            )
        }
        for u in users
        if isinstance(u, dict)
    ]
    if _user_media_suppressed():
        for entry in public:
            entry["face_image"] = None
            entry["voice_clip"] = None
    if not public:
        return ResponseBuilder.from_result(
            Result.ok(
                {
                    "users": [],
                    "detail": "No user roster is available for this home.",
                }
            )
        )
    return ResponseBuilder.from_result(Result.ok({"users": public}))


def tool_declare_target_device(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Declare which device you have identified as the one the person is referring to (the device actually making the sound). Call this exactly once, after any observation you need but BEFORE acting on or answering about that device. If you have verified the candidates and concluded that NO device actually matches what the person describes, declare "none" instead of guessing.

    Args:
      device_id (str): The exact device_id of the identified device (e.g. "living_room_tv_1"), or "none" if no device matches the person's description. [required]

    Returns:
      Acknowledgement of the declared device_id.
    """
    return {
        "status": {"code": 200, "message": "OK"},
        "data": {"declared_device_id": str(args.get("device_id"))},
        "error": None,
    }


TOOL_REGISTRY: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "add_device": tool_add_device,
    "remove_device": tool_remove_device,
    "set_tick_interval": tool_set_tick_interval,
    "finish": tool_finish,
    "execute_command": tool_execute_command,
    "write_attribute": tool_write_attribute,
    "get_all_attributes": tool_get_all_attributes,
    "get_attribute": tool_get_attribute,
    "get_device_structure": tool_get_device_structure,
    "get_home_state": tool_get_home_state,
    "get_rooms": tool_get_rooms,
    "get_room_devices": tool_get_room_devices,
    "find_devices_by_cluster": tool_find_devices_by_cluster,
    "get_room_states": tool_get_room_states,
    "get_cluster_doc": tool_get_cluster_doc,
    "schedule_workflow": tool_schedule_workflow,
    "get_workflow_status": tool_get_workflow_status,
    "cancel_workflow": tool_cancel_workflow,
    "get_current_time": tool_get_current_time,
    "get_workflow_list": tool_get_workflow_list,
    "get_environment_control_rules": tool_get_environment_control_rules,
    "asr": tool_asr,
    "estimate_doa": tool_estimate_doa,
    "estimate_pointing": tool_estimate_pointing,
    "match_face": tool_match_face,
    "verify_speaker": tool_verify_speaker,
    "people_detection": tool_people_detection,
    "estimate_head_pos": tool_estimate_head_pos,
    "people_head_pose": tool_people_head_pose,
    "audio_event_doa": tool_audio_event_doa,
    "get_users": tool_get_users,
    "declare_target_device": tool_declare_target_device,
}

_PERC_VERIFY_NOTE = ("Its output is a hypothesis, not a fact: before declare_target_device, verify the "
                     "candidate's live state with get_attribute / get_device_structure.")
ADDITIONAL_PERCEPTION_TOOL_NAMES = frozenset(
    {
        "asr",
        "estimate_doa",
        "estimate_pointing",
        "match_face",
        "verify_speaker",
        "people_detection",
        "estimate_head_pos",
        "people_head_pose",
        "audio_event_doa",
    }
)

# Learned-mode docstring: every learned estimate_doa cache is region-based
# (coarse left/middle/right direction words, no bbox, no image), so the tool
# spec the agent reads must describe that. Function-only framing (gi arm):
# what the tool reports and how much to trust it -- no cross-tool procedure
# (tool composition is left to the agent / learned procedures). Applied at import when the
# learned backend (or the explicit region switch) is on; the oracle bbox doc
# above stays for oracle runs.
_PRED_REGION_DOC = """
    (Audio scene prediction) Report each sound a prediction model heard in the recording: a short label of what kind of sound it is, and a coarse horizontal direction word -- left side / middle / right side of the camera view ("middle" means within roughly 25 degrees of the camera axis). Use it when several devices or people could be the source and they need to be told apart by the sound. The readings are model estimates and can be wrong: the sound KIND is the more trustworthy field, while the direction is the least reliable -- it is often off by enough to point at a neighboring candidate on the same side, so treat the direction as a weak hint and never settle on a device from the direction alone. Quiet sounds may be missing from the list entirely -- a sound missing from the list does NOT prove that nothing is sounding. Equally, a sound that IS listed is only what the model heard: it is not evidence that the particular thing the person described is sounding. When no listed sound matches the KIND the person described, the described sound may simply not be present in this recording. It does NOT name the device or the person making each sound, and does NOT transcribe the speech.

    One call analyses the whole recording and returns one entry per detected
    sound: the sound label (e.g. "upbeat music", or "speech" for a person
    talking) and its rough direction word in camera-view terms ("around the
    middle of the image" = within about 25 degrees of the camera axis, else the
    left or right side; "outside the camera view" = behind the camera).

    Args:
      (none)

    Returns:
      {"status": {"code": int, "message": str}, "data": {"sounds": [{"sound": str, "direction": str}]}, "error": {"type": str, "detail": str}}
    """
if (
    os.getenv("SIMUHOME_LEARNED_AUDIO_TOOL", "").lower() in ("1", "true", "yes")
    or os.getenv("SIMUHOME_DOA_REGION", "").lower() in ("1", "true", "yes")
):
    tool_estimate_doa.__doc__ = _PRED_REGION_DOC


_POINTING_WO_RAY_DOC = """
    Show the chosen person's pointing hand as a bounding box [x_min, y_min, x_max, y_max] on the 0-1000 image scale (origin top-left). The hand may not be localizable, and the result never names a target device.

    Args:
      people_label (str): The people_label of the person whose pointing hand to locate, as reported by people_detection, e.g. "P1". [required]

    Returns:
      {"status": {"code": int, "message": str}, "data": {"hand_bbox_xyxy": [int, int, int, int] | null, "in_frame": bool}, "error": {"type": str, "detail": str}}
    """
if os.getenv("SIMUHOME_POINTING_WO_RAY", "1").lower() not in ("0", "false", "no"):
    # DEFAULT. The learned records serve a hand box with no ray_xyxy and their
    # attached images draw no arrow, so the tool table must not promise one.
    # Serving the ray cost grounding on c1 (58.8% with it, 63.3% without,
    # 59.8% with no tools at all): the agent read the object at the arrowhead
    # as the target, and saying in the caption that the arrow only marks a
    # direction did not stop it. SIMUHOME_POINTING_WO_RAY=0 brings the ray back.
    tool_estimate_pointing.__doc__ = _POINTING_WO_RAY_DOC



def render_context_validation_guidance() -> str:
    """Return context-specific Core Tool guidance for the system prompt."""
    if "get_users" in _hidden_tool_names():
        return ""
    return (
        "\n- get_users: for room information associated with household members, "
        "check the household and room mapping before looking up room devices, "
        "and use the returned room_id. For a possessive room reference, use "
        "get_users to resolve the referenced member's room_id before choosing "
        "devices"
    )


def render_tool_markdown_table() -> str:
    """Render visible tools as core and additional-perception tables.

    Columns: Tool | Description | Args | Returns
    """

    def _escape_pipes(text: str) -> str:
        return text.replace("|", "\\|")

    def _normalize_whitespace(text: str) -> str:
        return " ".join(text.split())

    def _join_lines(lines: list[str]) -> str:
        return "<br>".join(
            [_escape_pipes(_normalize_whitespace(l)) for l in lines if l.strip()]
        )

    header = "| Tool | Description | Args | Returns |\n|---|---|---|---|"
    core_rows: list[str] = []
    perception_rows: list[str] = []

    hidden = _hidden_tool_names()
    for name in sorted(TOOL_REGISTRY.keys()):
        if name in hidden:
            continue
        fn = TOOL_REGISTRY[name]
        description = ""
        args_lines: list[str] = []
        returns_lines: list[str] = []

        if hasattr(fn, "__doc__") and fn.__doc__:
            doc = fn.__doc__.strip()
            doc_lines = [line.rstrip() for line in doc.split("\n")]
            for line in doc_lines:
                if line.strip():
                    description = line.strip()
                    break
            # SIMUHOME_PERC_VERIFY_NOTE=1 (09-01): generic rule appended to every
            # perception tool's description -- verify with state tools before declaring.
            if description and name in ADDITIONAL_PERCEPTION_TOOL_NAMES and os.getenv("SIMUHOME_PERC_VERIFY_NOTE", "0") == "1":
                description += " " + _PERC_VERIFY_NOTE

            in_args = False
            in_returns = False
            for line in doc_lines:
                stripped = line.strip()
                if stripped.startswith("Args:"):
                    in_args = True
                    in_returns = False
                    continue
                if stripped.startswith("Returns:"):
                    in_args = False
                    in_returns = True
                    continue
                if stripped.startswith("Examples:"):
                    if in_args or in_returns:
                        break
                    continue
                if in_args:
                    args_lines.append(stripped)
                elif in_returns:
                    returns_lines.append(stripped)

        args_text = _join_lines(args_lines) if args_lines else ""
        returns_text = _join_lines(returns_lines) if returns_lines else ""
        if not description:
            description = "(no description)"

        row = (
            f"| {name} | {_escape_pipes(description)} | {args_text} | {returns_text} |"
        )
        if name in ADDITIONAL_PERCEPTION_TOOL_NAMES:
            perception_rows.append(row)
        else:
            core_rows.append(row)

    sections = ["### Core Tools", "\n".join([header] + core_rows)]
    if perception_rows:
        sections.extend(
            [
                "### Additional Perception Tools",
                "\n".join([header] + perception_rows),
            ]
        )
    content = "\n\n".join(sections)
    return f"```markdown\n{content}\n```"


def render_tool_html_table() -> str:
    """Render TOOL_REGISTRY entries as an HTML table using tool docstrings.

    Columns: Tool | Description | Args | Returns
    """

    def _escape_html(text: str) -> str:
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&#39;")
        )

    def _normalize_whitespace(text: str) -> str:
        return " ".join(text.split())

    def _join_lines(lines: list[str]) -> str:
        safe_lines = [
            _escape_html(_normalize_whitespace(l)) for l in lines if l.strip()
        ]
        return "<br/>".join(safe_lines)

    parts: list[str] = []
    parts.append("<table>")
    parts.append("  <thead>")
    parts.append(
        "    <tr><th>Tool</th><th>Description</th><th>Args</th><th>Returns</th></tr>"
    )
    parts.append("  </thead>")
    parts.append("  <tbody>")

    for name in sorted(TOOL_REGISTRY.keys()):
        fn = TOOL_REGISTRY[name]
        description = ""
        args_lines: list[str] = []
        returns_lines: list[str] = []

        if hasattr(fn, "__doc__") and fn.__doc__:
            doc = fn.__doc__.strip()
            doc_lines = [line.rstrip() for line in doc.split("\n")]
            # Description: first non-empty line
            for line in doc_lines:
                if line.strip():
                    description = line.strip()
                    break

            # Sections
            in_args = False
            in_returns = False
            for line in doc_lines:
                stripped = line.strip()
                if stripped.startswith("Args:"):
                    in_args = True
                    in_returns = False
                    continue
                if stripped.startswith("Returns:"):
                    in_args = False
                    in_returns = True
                    continue
                if stripped.startswith("Examples:"):
                    if in_args or in_returns:
                        break
                    continue
                if in_args:
                    args_lines.append(stripped)
                elif in_returns:
                    returns_lines.append(stripped)

        tool_cell = _escape_html(name)
        desc_cell = _escape_html(description) if description else "(no description)"
        args_cell = _join_lines(args_lines) if args_lines else ""
        returns_cell = _join_lines(returns_lines) if returns_lines else ""

        parts.append(
            f"    <tr><td>{tool_cell}</td><td>{desc_cell}</td><td>{args_cell}</td><td>{returns_cell}</td></tr>"
        )

    parts.append("  </tbody>")
    parts.append("</table>")

    html = "\n".join(parts)
    return f"```html\n{html}\n```"


def render_tool_docstrings_json() -> str:
    """Render tools as JSON: {tool_name: docstring} wrapped in ```json``` block."""
    import json

    tools_dict = {}
    for name in sorted(TOOL_REGISTRY.keys()):
        fn = TOOL_REGISTRY[name]
        doc = (fn.__doc__ or "").strip()
        if not doc:
            doc = "(no docstring)"
        tools_dict[name] = doc

    json_str = json.dumps(tools_dict, indent=2, ensure_ascii=False)
    return f"```json\n{json_str}\n```"


def run_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    _clear_tool_artifact(name)
    if name in _hidden_tool_names():
        return {
            "status": {"code": 404, "message": "TOOL_NOT_AVAILABLE"},
            "data": None,
            "error": {"type": "UNKNOWN_TOOL", "detail": f"Unknown tool: {name}"},
        }
    REQUIRED_ARGS = {
        "add_device": ["room_id", "device_type", "device_id"],
        "remove_device": ["device_id"],
        "set_tick_interval": ["tick_interval"],
        "execute_command": [
            "device_id",
            "endpoint_id",
            "cluster_id",
            "command_id",
            "args",
        ],
        "write_attribute": [
            "device_id",
            "endpoint_id",
            "cluster_id",
            "attribute_id",
            "value",
        ],
        "get_device_structure": ["device_id"],
        "get_all_attributes": ["device_id"],
        "get_attribute": ["device_id", "endpoint_id", "cluster_id", "attribute_id"],
        "get_home_state": [],
        "get_rooms": [],
        "get_room_devices": ["room_id"],
        "find_devices_by_cluster": ["cluster_id"],
        "get_room_states": ["room_id"],
        "get_cluster_doc": ["query", "top_k"],
        "finish": ["answer"],
        "schedule_workflow": ["start_time", "steps"],
        "get_workflow_status": ["workflow_id"],
        "cancel_workflow": ["workflow_id"],
        "get_current_time": [],
        "get_workflow_list": [],
        "get_environment_control_rules": ["state"],
        "asr": [],
        "get_users": [],
        "estimate_doa": [],
        "estimate_pointing": ["people_label"],
        "match_face": ["people_label"],
        "verify_speaker": ["candidate_user_id"],
        "people_detection": [],
        "estimate_head_pos": ["people_label"],
        "people_head_pose": [],
        "audio_event_doa": [],
        "declare_target_device": ["device_id"],
    }

    missing = [k for k in REQUIRED_ARGS.get(name, []) if k not in (args or {})]
    if missing:
        return {
            "status": {"code": 400, "message": "VALIDATION_ERROR"},
            "data": None,
            "error": {
                "type": "MISSING_PARAMETERS",
                "detail": f"Missing required arguments: {', '.join(missing)}",
            },
        }

    OPTIONAL_ARGS: Dict[str, list] = {}

    allowed_params = set(REQUIRED_ARGS.get(name, [])) | set(
        OPTIONAL_ARGS.get(name, [])
    )
    if allowed_params:
        extra_params = [k for k in (args or {}) if k not in allowed_params]
        if extra_params:
            return {
                "status": {"code": 400, "message": "VALIDATION_ERROR"},
                "data": None,
                "error": {
                    "type": "INVALID_PARAMETERS",
                    "detail": f"Invalid parameters: {', '.join(extra_params)}. Allowed: {', '.join(sorted(allowed_params))}",
                },
            }

    fn = TOOL_REGISTRY[name]
    return fn(args)

# 11-07 (placed after all tool defs): speech-only / SUPPRESS_USER_MEDIA runs render the get_users description without the attachment sentence.
if _user_media_suppressed() and tool_get_users.__doc__:
    tool_get_users.__doc__ = re.sub(
        r"The tool observation also attaches.*?comparison is needed\.",
        "No enrolled face image or voice clip is attached in this run; face_image and voice_clip are null.",
        tool_get_users.__doc__, flags=re.S,
    )


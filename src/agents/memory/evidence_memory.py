"""Evidence Memory (EM): the agent's OWN tool observations aggregated into an
evidence context, incrementally, as the ReAct loop runs.

EM only knows what the agent has actually observed this episode (never the
full cache record or the true device states):

  * request  -- the spoken transcript (asr observation; falls back to the
               predicted-ASR transcript the runner already holds for the same
               audio the agent hears) -> direction words / sound kind
  * sounds   -- estimate_doa observations (region-form direction words)
  * people   -- people_detection / estimate_head_pos / people_head_pose
  * pointing -- estimate_pointing
  * identity -- match_face / verify_speaker / get_users
  * devices  -- ids/types/boxes from get_room_devices (+ find_devices_by_cluster,
               get_home_state), states from get_all_attributes / get_attribute /
               get_device_structure (structure carries attribute values too) and
               the agent's own successful write_attribute / OnOff commands

The ctx() dict is the state the EPM procedures' state predicates and
conformance checks read (procedure_memory.state_predicates), with fields
such as devices[*].state_read, observed_tools, declared, command_failures.
Unobserved fields are None so a defensively written predicate abstains.

Two entry points share the code path: EvidenceMemory.ingest() at runtime
(react_agent, one call per tool observation) and EvidenceMemory.from_steps()
offline (mining stored trajectories for procedure synthesis) -- train and
inference therefore see byte-identical contexts for identical observations.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

_KINDS = ("alarm", "media", "operating")

# Egocentric direction words in the request -> direction token.
_DIRECTION_PATTERNS = {
    "right": r"\b(?:on|to|at)?\s*my\s+right\b|\bright[- ]hand\s+side\b",
    "left": r"\b(?:on|to|at)?\s*my\s+left\b|\bleft[- ]hand\s+side\b",
    "front": r"\bin\s+front\s+of\s+me\b|\bahead\s+of\s+me\b|\bfacing\s+me\b",
    "behind": r"\bbehind\s+me\b",
    "overhead": r"\babove\s+(?:my\s+head|me)\b|\boverhead\b|\bon\s+the\s+ceiling\b|\bceiling\b",
}

# Sound kind named in the request -> regex over the request text.
_SOUND_PATTERNS = {
    "media": r"\bmusic\b|\bsong\b|\bplaying\b|\btune\b",
    "alarm": r"\balarm\b|\bbeep|\bchim|\bgoing\s+off\b|\bringing\b",
    "operating": r"\bmechanical\b|\brunning\b|\bhumming\b|\bwhirring\b|\bbuzzing\b",
}

# Region-form direction words -> coarse side token, the same fold the learned
# estimate_doa cache uses ("left side of the image" / narrow middle band /
# "right side" / outside the camera view).
_REGION_SIDES = {
    "left": "left",
    "middle": "middle",
    "right": "right",
    "outside": "outside",
}


def region_side(direction: Optional[str]) -> Optional[str]:
    """Fold a region-form direction phrase to left/middle/right/outside."""
    text = str(direction or "").lower()
    for token, side in _REGION_SIDES.items():
        if token in text:
            return side
    return None


def bbox_side(bbox: Optional[List[float]]) -> Optional[str]:
    """Side token for an image box on the 0-1000 scale (matches the region
    fold: centre band 450-550 is "middle")."""
    if not bbox or len(bbox) != 4:
        return None
    cx = (bbox[0] + bbox[2]) / 2.0
    if cx < 450:
        return "left"
    if cx <= 550:
        return "middle"
    return "right"

# Attribute keys the state slots read (same flat "<endpoint>.<cluster>.<attr>"
# form get_all_attributes returns).
_K_ONOFF = "1.OnOff.OnOff"
_K_ALARM = "1.Alarm.AlarmActive"
_K_OPSTATE = "1.OperationalState.OperationalState"
_K_MEDIA = "1.MediaPlayback.CurrentState"


def _sounding_state(attrs: Dict[str, Any], kind: str) -> Optional[bool]:
    """Whether the READ state could produce sound kind `kind` (None = unread).

    Simulator enums: MediaPlayback.CurrentState 0=NOT_PLAYING 1=PLAYING
    2=PAUSED; OperationalState.OperationalState 0=Stopped 1=Running 2=Paused
    3=Error. Media/operating fall back to OnOff when the specific cluster was
    not read.
    """
    alarm = attrs.get(_K_ALARM)
    on = attrs.get(_K_ONOFF)
    op = attrs.get(_K_OPSTATE)
    media = attrs.get(_K_MEDIA)
    if kind == "alarm":
        return None if alarm is None else bool(alarm)
    if kind == "media":
        if media is not None:
            try:
                return int(media) == 1
            except (TypeError, ValueError):
                return None
        return None if on is None else bool(on)
    if kind == "operating":
        if op is not None:
            try:
                return int(op) == 1
            except (TypeError, ValueError):
                return None
        return None if on is None else bool(on)
    return None


def _status_ok(observation: Any) -> bool:
    if not isinstance(observation, dict):
        return False
    status = observation.get("status")
    if isinstance(status, dict):
        code = status.get("code")
        if code is not None:
            try:
                return int(code) == 200
            except (TypeError, ValueError):
                return False
    return observation.get("error") in (None, "", {}) and observation.get("data") is not None


def _data(observation: Any) -> Any:
    if isinstance(observation, dict):
        return observation.get("data")
    return None


def _flatten_structure(structure: Dict[str, Any]) -> Dict[str, Any]:
    """get_device_structure -> {"1.OnOff.OnOff": value, ...}."""
    flat: Dict[str, Any] = {}
    endpoints = structure.get("endpoints") if isinstance(structure, dict) else None
    if not isinstance(endpoints, dict):
        return flat
    for ep_id, ep in endpoints.items():
        clusters = (ep or {}).get("clusters") if isinstance(ep, dict) else None
        if not isinstance(clusters, dict):
            continue
        for cl_id, cl in clusters.items():
            attrs = (cl or {}).get("attributes") if isinstance(cl, dict) else None
            if not isinstance(attrs, dict):
                continue
            for name, meta in attrs.items():
                value = meta.get("value") if isinstance(meta, dict) else meta
                flat[f"{ep_id}.{cl_id}.{name}"] = value
    return flat


class EvidenceMemory:
    """Per-episode aggregate of the agent's tool observations."""

    def __init__(
        self,
        *,
        transcript_fallback: Optional[str] = None,
        user_location: Optional[str] = None,
        users_fallback: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self._transcript_fallback = str(transcript_fallback or "")
        self._asr_transcript: Optional[str] = None
        self.user_location = user_location
        self._users_fallback = list(users_fallback or [])
        self._users: List[Dict[str, Any]] = []
        self._users_seen = False
        self.events: List[Dict[str, Any]] = []
        self.people: List[Dict[str, Any]] = []
        self._facing: Dict[str, Dict[str, Any]] = {}
        self._pointing_calls: List[Dict[str, Any]] = []
        self.face_match: Dict[str, Any] = {}
        self.voice_match: Dict[str, Any] = {}
        self.rooms: List[str] = []
        self.devices: Dict[str, Dict[str, Any]] = {}
        self.observed_tools: List[str] = []
        self.declared: List[str] = []
        self.command_failures: Dict[str, int] = {}
        self.n_ingested = 0

    # ------------------------------------------------------------ ingest

    def _device(self, device_id: str, room_id: Optional[str] = None) -> Dict[str, Any]:
        entry = self.devices.get(device_id)
        if entry is None:
            entry = {
                "room_id": None,
                "device_type": None,
                "device_label": None,
                "bbox_xyxy": None,
                "in_frame": None,
                "attrs": {},        # current best knowledge (incl. own mutations)
                "attrs_pre": {},    # readings taken BEFORE the agent mutated it
                "mutated": False,
                "state_read": False,
                "structure_read": False,
                "listed": False,
            }
            self.devices[device_id] = entry
        if room_id and not entry.get("room_id"):
            entry["room_id"] = str(room_id)
        return entry

    @staticmethod
    def _read(entry: Dict[str, Any], attrs: Dict[str, Any]) -> None:
        """Record attribute readings; pre-mutation readings are kept apart so
        the referent's ORIGINAL state survives the agent's own commands."""
        entry["attrs"].update(attrs)
        if not entry.get("mutated"):
            entry["attrs_pre"].update(attrs)
        entry["state_read"] = True

    def ingest(self, tool_name: str, action_input: Any, observation: Any) -> None:
        """Absorb one tool observation (the parsed observation object)."""
        self.n_ingested += 1
        name = str(tool_name or "")
        args = action_input if isinstance(action_input, dict) else {}
        if name and name != "finish":
            self.observed_tools.append(name)
        ok = _status_ok(observation)
        data = _data(observation)

        if name == "declare_target_device":
            did = str(args.get("device_id") or "").strip()
            if did:
                self.declared.append(did)
            return

        if not ok:
            if name in ("write_attribute", "execute_command"):
                did = str(args.get("device_id") or "").strip()
                if did:
                    self.command_failures[did] = self.command_failures.get(did, 0) + 1
            return

        if name == "asr":
            if isinstance(data, dict) and data.get("transcript"):
                self._asr_transcript = str(data["transcript"])
        elif name in ("estimate_doa", "audio_event_doa"):
            sounds = data.get("sounds") if isinstance(data, dict) else None
            if isinstance(sounds, list):
                self.events = []
                for est in sounds:
                    if not isinstance(est, dict):
                        continue
                    label = str(est.get("sound") or est.get("label") or "")
                    direction = est.get("direction")
                    self.events.append(
                        {
                            "sound": label,
                            "is_speech": "speech" in label.lower(),
                            "direction": direction,
                            "side": region_side(direction),
                            "bbox_xyxy": est.get("bbox_xyxy"),
                        }
                    )
        elif name in ("people_detection", "people_head_pose"):
            people = data.get("people") if isinstance(data, dict) else None
            if isinstance(people, list):
                self.people = []
                for person in people:
                    if not isinstance(person, dict):
                        continue
                    label = str(person.get("people_label") or person.get("label") or "")
                    box = person.get("bbox_xyxy")
                    facing = None
                    if person.get("front_toward"):
                        facing = {
                            "front_toward": person.get("front_toward"),
                            "their_right_toward": person.get("their_right_toward"),
                            "their_left_toward": person.get("their_left_toward"),
                        }
                        self._facing[label] = facing
                    self.people.append(
                        {
                            "label": label,
                            "bbox_xyxy": box,
                            "in_frame": person.get("in_frame"),
                            "side": bbox_side(box),
                            "facing": facing,
                        }
                    )
        elif name == "estimate_head_pos":
            label = str(args.get("people_label") or "")
            if isinstance(data, dict) and label:
                self._facing[label] = {
                    "front_toward": data.get("front_toward"),
                    "their_right_toward": data.get("their_right_toward"),
                    "their_left_toward": data.get("their_left_toward"),
                }
        elif name == "estimate_pointing":
            label = str(args.get("people_label") or "")
            if isinstance(data, dict):
                self._pointing_calls.append(
                    {
                        "label": label,
                        "hand_bbox_xyxy": data.get("hand_bbox_xyxy"),
                        "ray_xyxy": data.get("ray_xyxy"),
                        "in_frame": data.get("in_frame"),
                    }
                )
        elif name == "match_face":
            label = str(args.get("people_label") or (data or {}).get("people_label") or "")
            if isinstance(data, dict) and label:
                # match_face reports per-member confidences only; who that
                # makes the person is decided in procedure_memory, not here.
                self.face_match[label] = {"scores": data.get("scores")}
        elif name == "verify_speaker":
            uid = str(args.get("candidate_user_id") or (data or {}).get("candidate_user_id") or "")
            if isinstance(data, dict) and uid:
                self.voice_match[uid] = {"score": data.get("score")}
        elif name == "get_users":
            users = data.get("users") if isinstance(data, dict) else None
            if isinstance(users, list):
                self._users_seen = True
                self._users = [
                    {
                        "user_id": u.get("user_id"),
                        "relation": u.get("relation"),
                        "room_id": u.get("room_id"),
                        "age_range": u.get("age_range"),
                        "gender": u.get("gender"),
                    }
                    for u in users
                    if isinstance(u, dict)
                ]
        elif name == "get_rooms":
            rooms = data.get("rooms") if isinstance(data, dict) else None
            if isinstance(rooms, list):
                self.rooms = [str(r.get("room_id")) for r in rooms if isinstance(r, dict)]
        elif name == "get_room_devices":
            room_id = args.get("room_id")
            if isinstance(data, dict):
                for did, info in data.items():
                    if not isinstance(info, dict):
                        continue
                    entry = self._device(str(did), room_id)
                    entry["listed"] = True
                    entry["device_type"] = info.get("device_type") or entry.get("device_type")
                    if info.get("device_label") is not None:
                        entry["device_label"] = info.get("device_label")
                    if info.get("bbox_xyxy") is not None or entry.get("bbox_xyxy") is None:
                        entry["bbox_xyxy"] = info.get("bbox_xyxy")
                    if info.get("in_frame") is not None:
                        entry["in_frame"] = info.get("in_frame")
        elif name == "find_devices_by_cluster":
            devs = data.get("devices") if isinstance(data, dict) else None
            if isinstance(devs, list):
                for info in devs:
                    if not isinstance(info, dict) or not info.get("device_id"):
                        continue
                    entry = self._device(str(info["device_id"]), info.get("room_id"))
                    entry["listed"] = True
                    entry["device_type"] = info.get("device_type") or entry.get("device_type")
        elif name == "get_home_state":
            # {room_id: {device_id: {...attrs...}}} or {rooms: [...]}: absorb
            # ids + any flat attribute values present.
            if isinstance(data, dict):
                for room_id, devs in data.items():
                    if not isinstance(devs, dict):
                        continue
                    for did, info in devs.items():
                        if not isinstance(info, dict):
                            continue
                        entry = self._device(str(did), str(room_id))
                        entry["listed"] = True
                        entry["device_type"] = info.get("device_type") or entry.get("device_type")
                        attrs = info.get("attributes")
                        if isinstance(attrs, dict):
                            self._read(entry, attrs)
        elif name == "get_all_attributes":
            did = str(args.get("device_id") or "").strip()
            if did and isinstance(data, dict):
                entry = self._device(did)
                self._read(entry, data)
        elif name == "get_attribute":
            did = str(args.get("device_id") or "").strip()
            if did:
                key = f"{args.get('endpoint_id', 1)}.{args.get('cluster_id')}.{args.get('attribute_id')}"
                entry = self._device(did)
                self._read(entry, {key: data})
        elif name == "get_device_structure":
            did = str(args.get("device_id") or (data or {}).get("device_id") or "").strip()
            if did and isinstance(data, dict):
                entry = self._device(did)
                entry["device_type"] = data.get("device_type") or entry.get("device_type")
                flat = _flatten_structure(data)
                if flat:
                    self._read(entry, flat)
                entry["structure_read"] = True
        elif name == "write_attribute":
            did = str(args.get("device_id") or "").strip()
            if did and isinstance(data, dict):
                entry = self._device(did)
                key = f"{args.get('endpoint_id', 1)}.{data.get('cluster') or args.get('cluster_id')}.{data.get('attribute') or args.get('attribute_id')}"
                entry["mutated"] = True
                entry["attrs"][key] = data.get("new_value", args.get("value"))
        elif name == "execute_command":
            did = str(args.get("device_id") or "").strip()
            if did and isinstance(data, dict):
                entry = self._device(did)
                cluster = str(data.get("cluster") or args.get("cluster_id") or "")
                command = str(data.get("command") or args.get("command_id") or "")
                ep = args.get("endpoint_id", 1)
                entry["mutated"] = True
                if cluster == "OnOff" and command in ("On", "Off", "Toggle"):
                    key = f"{ep}.OnOff.OnOff"
                    if command == "Toggle":
                        prev = entry["attrs"].get(key)
                        entry["attrs"][key] = (not prev) if isinstance(prev, bool) else None
                    else:
                        entry["attrs"][key] = command == "On"

    @classmethod
    def from_steps(
        cls,
        steps: Iterable[Dict[str, Any]],
        *,
        until_last_declare: bool = False,
        **kwargs: Any,
    ) -> "EvidenceMemory":
        """Rebuild the memory from a stored trajectory's steps[] list.

        until_last_declare=True stops right after the LAST declare_target_device
        step -- the memory the runtime verifier sees at that declaration."""
        mem = cls(**kwargs)
        steps = [s for s in (steps or []) if isinstance(s, dict)]
        if until_last_declare:
            last = max(
                (i for i, s in enumerate(steps) if s.get("action") == "declare_target_device"),
                default=None,
            )
            if last is not None:
                steps = steps[: last + 1]
        for step in steps:
            if not isinstance(step, dict):
                continue
            action = step.get("action")
            if not action or action == "finish":
                continue
            observation = step.get("observation")
            if isinstance(observation, str):
                try:
                    observation = json.loads(observation)
                except Exception:
                    observation = {"raw": observation}
            mem.ingest(str(action), step.get("action_input"), observation)
        return mem

    # --------------------------------------------------------------- ctx

    @property
    def transcript(self) -> str:
        return (self._asr_transcript or self._transcript_fallback or "").lower()

    def _speaker(self) -> Optional[Dict[str, Any]]:
        people = self.people
        if len(people) == 1:
            return people[0]
        if people:
            speech_sides = {e.get("side") for e in self.events if e.get("is_speech") and e.get("side")}
            for side in speech_sides:
                matches = [p for p in people if p.get("side") == side]
                if len(matches) == 1:
                    return matches[0]
        return None

    def _pointing(self) -> Optional[Dict[str, Any]]:
        if not self._pointing_calls:
            return None
        first = self._pointing_calls[0]
        cands = []
        for call in self._pointing_calls:
            person_box = None
            for p in self.people:
                if p.get("label") == call.get("label"):
                    person_box = p.get("bbox_xyxy")
                    break
            cands.append(
                {
                    "label": call.get("label"),
                    "person_bbox_xyxy": person_box,
                    "hand_bbox_xyxy": call.get("hand_bbox_xyxy"),
                    "score": None,
                }
            )
        return {
            "hand_bbox_xyxy": first.get("hand_bbox_xyxy"),
            "in_frame": first.get("in_frame"),
            "side": bbox_side(first.get("hand_bbox_xyxy")),
            "candidates": cands,
        }

    def ctx(self) -> Dict[str, Any]:
        text = self.transcript
        direction_words = [
            word for word, pattern in _DIRECTION_PATTERNS.items() if re.search(pattern, text)
        ]
        sound_kind = next(
            (kind for kind, pattern in _SOUND_PATTERNS.items() if re.search(pattern, text)),
            None,
        )
        people = []
        for p in self.people:
            entry = dict(p)
            entry["facing"] = self._facing.get(p.get("label")) or p.get("facing")
            people.append(entry)
        self.people = people
        devices: Dict[str, Any] = {}
        for did, entry in self.devices.items():
            # the referent's ORIGINAL state: readings taken before the agent's
            # own commands on it; a device only read after being mutated
            # counts as unread (its pre-command state is unknown).
            attrs = (entry.get("attrs_pre") or {}) if entry.get("mutated") else (entry.get("attrs") or {})
            state_read = bool(attrs)
            box = entry.get("bbox_xyxy")
            devices[did] = {
                "room_id": entry.get("room_id"),
                "device_type": entry.get("device_type"),
                "device_label": entry.get("device_label"),
                "bbox_xyxy": box,
                "in_frame": entry.get("in_frame"),
                "side": bbox_side(box),
                "onoff": attrs.get(_K_ONOFF),
                "alarm_active": attrs.get(_K_ALARM),
                "operational_state": attrs.get(_K_OPSTATE),
                "media_state": attrs.get(_K_MEDIA),
                "sounding": {k: _sounding_state(attrs, k) for k in _KINDS},
                "state_read": state_read,
                "mutated": bool(entry.get("mutated")),
                "listed": bool(entry.get("listed")),
            }
        users = self._users if self._users_seen else (
            self._users_fallback if (self.face_match or self.voice_match) else []
        )
        return {
            "transcript": text,
            "transcript_source": "asr" if self._asr_transcript else ("pred_asr" if self._transcript_fallback else None),
            "direction_words": direction_words,
            "sound_kind": sound_kind,
            "events": list(self.events),
            "people": people,
            "speaker": self._speaker(),
            "pointing": self._pointing(),
            "face_match": dict(self.face_match),
            "voice_match": dict(self.voice_match),
            "users": users,
            "user_location": self.user_location,
            "devices": devices,
            "observed_tools": list(self.observed_tools),
            "declared": list(self.declared),
            "command_failures": dict(self.command_failures),
        }

    # ------------------------------------------------------------ render

    def render(self, max_rows: int = 8) -> str:
        """Compact [MEMORY] block: facts only, unread state marked '?'."""
        c = self.ctx()
        req = []
        if c["sound_kind"]:
            req.append(f"kind={c['sound_kind']}")
        if c["direction_words"]:
            req.append("dir=" + "/".join(c["direction_words"]))
        head = "[MEMORY] request: " + (", ".join(req) if req else "(no sound/direction words)")
        sp = c.get("speaker")
        if sp:
            facing = (sp.get("facing") or {}).get("front_toward")
            head += f" | speaker {sp.get('label')} side={sp.get('side')} facing={facing or '?'}"
        lines = [head]
        if c["events"]:
            lines.append("sounds: " + ", ".join(f"{e['sound']}@{e.get('side') or '?'}" for e in c["events"]))
        rows: List[Tuple[int, str]] = []
        for did, d in c["devices"].items():
            if not d.get("listed") and not d.get("state_read"):
                continue
            state = "?"
            if d.get("state_read"):
                bits = []
                if d.get("alarm_active") is not None:
                    bits.append("alarm=" + ("on" if d["alarm_active"] else "off"))
                if d.get("media_state") is not None:
                    bits.append(f"media={d['media_state']}")
                if d.get("operational_state") is not None:
                    bits.append(f"op={d['operational_state']}")
                if d.get("onoff") is not None:
                    bits.append("power=" + ("on" if d["onoff"] else "off"))
                state = ",".join(bits) if bits else "read"
            support = 0
            if c["sound_kind"] and d.get("sounding", {}).get(c["sound_kind"]):
                support += 1
            rows.append((support, f"  {did} type={d.get('device_type')} side={d.get('side') or 'out'} state={state}"))
        rows.sort(key=lambda r: -r[0])
        lines.extend(r[1] for r in rows[:max_rows])
        if len(rows) > max_rows:
            lines.append(f"  (+{len(rows) - max_rows} more devices)")
        unread = [did for did, d in c["devices"].items() if d.get("listed") and not d.get("state_read")]
        if unread:
            lines.append("OPEN: state unread for " + ", ".join(unread[:6]) + (" ..." if len(unread) > 6 else "") + " (get_all_attributes)")
        return "\n".join(lines)

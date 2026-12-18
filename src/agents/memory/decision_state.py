"""Decision state and action classes for the lesson-conditioned state policy
(09-03 design: MarkovMem-style GRPO + seedv5 decision states).

Ported from scripts/memory/refine_seedr2.py::decision_states with three
changes: the request cue is NOT part of the state (the lesson id carries it),
``people`` is dropped, and the perception tools already used are bucketed into
{none, spatial, identity, both}.  The SAME Tracker serves the offline prior
mining (experience rows) and the runtime hint (trajectory prefix), so the
thought-text refinement of the candidate set is disabled in both: at runtime
the hint is produced before the model thinks.

State S = plausible|checked|perc   (09-04: ``active`` dropped -- whether a read
  device is on only means something relative to the request's polarity, e.g.
  "turn on" targets an OFF device, so it is not a resolution signal)
  plausible  requested-type candidates after listing: prelist / unique / multi / absent / unknown
  checked    devices whose state was read so far: 0 / 1 / 2+
  perc       none / spatial / identity / both
Action A = LIST | READ | PERC:<tool> | DECLARE
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterator, Mapping, Optional, Sequence

_D_BADGE = re.compile(r"\bD\d{1,2}\b")
_SENT_SPLIT = re.compile(r"(?<=[.!?;:])\s+|\n+")
# commitment: the reasoning settles on one device
_COMMIT_RE = re.compile(
    r"\b(the only|only (one|device|candidate|source|the)|must be|has to be|have to be|"
    r"is (clearly|definitely|certainly|obviously|therefore|thus|hence) |"
    r"(definitely|certainly|clearly|obviously) (the|is)|no other|the sole|"
    r"is the (target|device|source|one|culprit|answer)|is responsible|identified as|"
    r"(therefore|thus|hence|so),? (the|it|this|that)|conclude|confirmed that|"
    r"is (what|the one) (the user|they|he|she) (means|meant|refers)|refers to|"
    r"indicating (that )?(it|this|the)|is making the|is producing|is playing|"
    r"declare (this|that|it|the \w+( \w+)?) (device )?as|as the target|the target (device )?is|"
    r"is '?[a-z][a-z_']*_\d+\b|(device|light|tv|fan|player|speaker|machine|washer|dryer|microwave|"
    r"refrigerator|fridge|freezer|dishwasher|sensor|outlet|conditioner|vacuum|rvc)"
    r" (is|=) '?[a-z][a-z_']*_\d+\b)", re.I)
# hedge: still weighing alternatives
_HEDGE_RE = re.compile(
    r"\b(might|may|could|possibly|perhaps|probably|likely|either|whether|unsure|not sure|unclear|"
    r"candidates?|options?|alternatively|or the|or a|check (if|whether)|need to (check|verify|confirm|determine|identify|see))\b", re.I)

SPATIAL_PERC = ("estimate_doa", "estimate_pointing", "estimate_head_pos", "people_detection")
IDENTITY_PERC = ("match_face", "verify_speaker", "asr")
# 09-04 (user decision): get_users is a LIST-class lookup (household roster =
# simulator read, like listing a room), not a perception tool.
ROSTER_TOOLS = ("get_users",)
PERC_TOOLS: tuple = SPATIAL_PERC + IDENTITY_PERC
READ_TOOLS = ("get_attribute", "get_device_structure", "get_all_attributes")
LIST_TOOLS = ("get_room_devices", "get_home_state", "get_room_states", "find_devices_by_cluster")
DECLARE_TOOL = "declare_target_device"

ACTIONS: tuple = ("LIST", "READ") + tuple(f"PERC:{t}" for t in PERC_TOOLS) + ("DECLARE",)
TERMINAL = "DECLARE"

PLAUSIBLE = ("prelist", "unique", "multi", "absent", "unknown")
BUCKETS = ("0", "1", "2+")
PERC_BUCKETS = ("none", "spatial", "identity", "both")
STATES: tuple = tuple(
    f"plausible={p}|checked={c}|perc={u}"
    for p in PLAUSIBLE for c in BUCKETS for u in PERC_BUCKETS
)

_STATE_KEYS = (
    "1.OnOff.OnOff", "1.Alarm.AlarmActive", "1.OperationalState.OperationalState",
    "1.MediaPlayback.CurrentState", "1.LevelControl.CurrentLevel", "1.RVCOperationalState.OperationalState",
    "1.FanControl.PercentSetting", "1.Thermostat.SystemMode", "1.MediaPlayback.Volume",
)


def bucket(n: int) -> str:
    return "0" if n == 0 else ("1" if n == 1 else "2+")


def perc_bucket(used: Sequence[str]) -> str:
    s = any(t in SPATIAL_PERC for t in used)
    i = any(t in IDENTITY_PERC for t in used)
    return "both" if (s and i) else ("spatial" if s else ("identity" if i else "none"))


def action_tool(action: str) -> Optional[str]:
    """The concrete tool a PERC action needs (None for LIST/READ/DECLARE)."""
    return action.split(":", 1)[1] if action.startswith("PERC:") else None


def action_of(tool: str, listed: bool) -> Optional[str]:
    if tool == DECLARE_TOOL:
        return "DECLARE"
    if tool in READ_TOOLS:
        return "READ"
    if tool in PERC_TOOLS:
        return f"PERC:{tool}"
    if tool in LIST_TOOLS and not listed:
        return "LIST"
    if tool in ROSTER_TOOLS and not listed:
        return "LIST"                     # roster lookup before listing counts as the LIST decision
    return None


def is_active(state: Any) -> bool:
    if not isinstance(state, Mapping):
        return False
    for k, v in state.items():
        if k.endswith("OnOff.OnOff") and v is True:
            return True
        if k.endswith("Alarm.AlarmActive") and v is True:
            return True
        if k.endswith("OperationalState.OperationalState") and isinstance(v, (int, float)) and v not in (0, None):
            return True
    return False


# ------------------------------------------------------------------ runtime obs summary
def _ok(obs: Any) -> bool:
    if not isinstance(obs, dict):
        return False
    st = obs.get("status")
    if isinstance(st, dict) and st.get("code") is not None:
        try:
            return int(st["code"]) == 200
        except (TypeError, ValueError):
            return False
    return obs.get("error") in (None, "", {}) and obs.get("data") is not None


def summarize_for_state(tool: str, args: Mapping[str, Any], obs: Any) -> Dict[str, Any]:
    """The subset of build_experience._summarize the Tracker consumes, computed
    from a raw runtime observation so offline and online states agree."""
    if not _ok(obs):
        return {}
    data = obs.get("data")
    if tool in LIST_TOOLS and isinstance(data, dict):
        if tool == "get_room_devices":
            return {"devices": [f"{did}:{(info or {}).get('device_type')}" for did, info in data.items()
                                if isinstance(info, dict)]}
        if tool == "find_devices_by_cluster":
            return {"devices": [str(d.get("device_id")) for d in data.get("devices") or [] if isinstance(d, dict)]}
        return {"devices": []}
    if tool == "get_device_structure" and isinstance(data, dict):
        from src.agents.memory.evidence_memory import _flatten_structure

        flat = _flatten_structure(data)
        state = {k.split(".", 1)[1]: flat[k] for k in _STATE_KEYS if k in flat}
        return {"device_id": args.get("device_id") or data.get("device_id"), "state": state}
    if tool == "get_all_attributes" and isinstance(data, dict):
        state = {k.split(".", 1)[1]: data[k] for k in _STATE_KEYS if k in data}
        return {"device_id": args.get("device_id"), "state": state}
    if tool == "get_attribute":
        return {"device_id": args.get("device_id"),
                "attr": f"{args.get('cluster_id')}.{args.get('attribute_id')}", "value": data}
    return {}


# ------------------------------------------------------------------ tracker
class Tracker:
    """Incrementally tracks the decision state over a trajectory prefix."""

    def __init__(self, device_noun: bool = True) -> None:
        self.noun = device_noun
        self.listed = False
        self.listed_ids: set = set()
        self.listed_types: Dict[str, str] = {}
        self.checked: Dict[str, bool] = {}
        self.perc_used: list = []
        self.plaus = "unknown"
        self.narrowed_by_thought = False
        self.users_known = False          # get_users already called (roster lookup)

    def _named_in(self, text: str) -> set:
        """Listed device ids, D-badges, and type nouns ("the TV") resolved to the
        listed devices of that type (one TV listed -> that id; three lights ->
        all three, i.e. still ambiguous)."""
        ids = {d for d in self.listed_ids if d and d in text}
        if self.listed_types:
            from src.agents.memory.procedure_memory import requested_types

            types = requested_types(text)
            if types:
                ids |= {d for d, ty in self.listed_types.items() if ty in types}
        # D-badges cannot be mapped to ids offline (experience rows carry no
        # labels), so they count only when nothing else names a device:
        # "the TV (D4)" is one device, "D4 or D2" are two.
        return ids if ids else set(_D_BADGE.findall(text))

    def named_candidates(self, thought: Optional[str]) -> set:
        """Listed device ids or D-badges (D1, D2, ...) the model names in ``thought``."""
        th = str(thought or "")
        return self._named_in(th) if th else set()

    def committed_candidate(self, thought: Optional[str]) -> Optional[str]:
        """The single device the reasoning COMMITS to, or None.  A device merely
        mentioned ("let me check the TV") is not a commitment; the thought must
        contain a sentence that names exactly that device together with a
        commitment marker ("the only", "must be", "is the source", ...) and no
        hedge ("might", "could", "either ... or", ...) in the same sentence,
        and must not name a second candidate anywhere."""
        th = str(thought or "")
        if not th:
            return None
        chosen = None
        for sent in _SENT_SPLIT.split(th):
            named = self._named_in(sent)
            if not named or _HEDGE_RE.search(sent):
                continue
            marks = list(_COMMIT_RE.finditer(sent))
            if not marks:
                continue
            if len(named) == 1:
                chosen = next(iter(named))
                continue
            # several devices in one committing sentence ("D2 is off, so D4 is
            # the source"): take the LITERAL mention (id / badge) nearest to
            # the last commitment marker.  If the plurality comes only from an
            # ambiguous noun ("the light must be it" with three lights) there
            # is no single committed device.
            literal = [d for d in named if d in sent]
            if not literal:
                continue
            pos = marks[-1].start()
            chosen = min(literal, key=lambda d: abs(sent.find(d) - pos))
        return chosen

    def key(self) -> str:
        return (f"plausible={self.plaus if self.listed else 'prelist'}"
                f"|checked={bucket(len(self.checked))}"
                f"|perc={perc_bucket(self.perc_used)}")

    def update(self, tool: str, obs_summary: Any, state_pred: Optional[Mapping[str, Any]],
               thought: Optional[str] = None) -> None:
        """Fold one executed step into the state. ``thought`` is the reasoning
        the model wrote BEFORE this step's action: at runtime it is the latest
        text available when the next hint is produced, and the offline miner
        feeds the same step's thought here, so both sides see identical
        prefixes (the model's own candidate set, named as device ids or
        D-badges, narrows ``plausible`` when the request has no type noun)."""
        summ = obs_summary if isinstance(obs_summary, Mapping) else {}
        st = state_pred or {}
        # (09-04, design decision) ``plausible`` is the model's OWN candidate set:
        # the listed device ids / D-badges it names in the reasoning it wrote
        # before this step ("only the TV could be playing music" -> unique).
        # It re-narrows at every step, so multi -> unique as the reasoning
        # progresses.  The request-noun predicates (requested_type_*) are only
        # the initial value, used until the reasoning names a candidate.
        # (History: v3 had this, v4 removed it after c2 premature "none"
        # declarations; the cost table now asks for one READ before DECLARE
        # on a thought-derived unique instead.)
        if tool in ROSTER_TOOLS:
            self.users_known = True
        if tool in LIST_TOOLS:
            self.listed = True
            for d in summ.get("devices") or []:
                parts = str(d).split(":")
                self.listed_ids.add(parts[0])
                if len(parts) >= 2 and parts[1]:
                    self.listed_types[parts[0]] = parts[1]
        if self.listed:
            named = self.named_candidates(thought)
            if self.committed_candidate(thought):
                self.plaus = "unique"            # "only the TV can be playing this" -> committed
                self.narrowed_by_thought = True
            elif len(named) >= 2:
                self.plaus = "multi"             # an enumerated candidate set
                self.narrowed_by_thought = True
            elif named:
                pass                             # one device merely mentioned: keep the previous value
            elif not self.narrowed_by_thought:
                if st.get("requested_type_unique"):
                    self.plaus = "unique"
                elif st.get("requested_type_dup"):
                    self.plaus = "multi"
                elif st.get("requested_type_absent"):
                    self.plaus = "absent"
        if tool in ("get_device_structure", "get_all_attributes") and summ.get("device_id"):
            self.checked[str(summ["device_id"])] = is_active(summ.get("state"))
        if tool == "get_attribute" and summ.get("device_id"):
            a = str(summ.get("attr") or "")
            act = (a.endswith("OnOff") or a.endswith("AlarmActive")) and summ.get("value") is True
            did = str(summ["device_id"])
            self.checked[did] = self.checked.get(did, False) or act
        if tool in PERC_TOOLS:
            self.perc_used.append(tool)


def decision_states(row: Mapping[str, Any]) -> Iterator[tuple]:
    """Yield (state_key, action, step_index) for every decision point of one
    experience row (build_experience.py schema: req_pred, steps[{tool,
    obs_summary, state_pred}]).  state_pred is the memory AFTER the step."""
    tr = Tracker()
    for i, s in enumerate(row.get("steps") or []):
        t = str(s.get("tool") or "")
        act = action_of(t, tr.listed)
        if act:
            yield tr.key(), act, i
        tr.update(t, s.get("obs_summary"), s.get("state_pred") or {}, thought=str(s.get("thought") or ""))
        if act == TERMINAL:
            break


# ------------------------------------------------------------------ text rendering
def backoff_keys(key: str) -> list:
    """Coarser row keys tried when the exact state has no counts:
    perc=* , then checked=*|perc=* (plausible only)."""
    f = dict(part.split("=", 1) for part in key.split("|"))
    return [
        f"plausible={f['plausible']}|checked={f['checked']}|perc=*",
        f"plausible={f['plausible']}|checked=*|perc=*",
    ]


def describe_state(key: str) -> str:
    f = dict(part.split("=", 1) for part in key.split("|"))
    parts = [{
        "prelist": "the room's devices have not been listed yet",
        "unique": "exactly one listed device matches the requested kind",
        "multi": "two or more listed devices match the requested kind",
        "absent": "no listed device matches the requested kind",
        "unknown": "the devices are listed but the matching candidates are not narrowed yet",
    }[f["plausible"]]]
    if f["checked"] == "0":
        parts.append("no candidate state read yet")
    else:
        parts.append(f"the state of {f['checked']} candidate(s) has been read")
    parts.append({
        "none": "no perception tool used yet",
        "spatial": "a spatial perception tool has already been used",
        "identity": "an identity tool has already been used",
        "both": "spatial and identity tools have already been used",
    }[f["perc"]])
    return "; ".join(parts) + "."


def describe_action(action: str) -> str:
    if action == "LIST":
        return ("list the candidate devices of the room the request refers to (get_room_devices; "
                "for a his/her request, look up whose room it is with get_users first)")
    if action == "READ":
        return "read the candidates' state (get_attribute / get_device_structure)"
    if action == "DECLARE":
        return "stop gathering evidence and declare the target now (declare_target_device)"
    return f"call {action_tool(action)} to acquire the missing evidence"

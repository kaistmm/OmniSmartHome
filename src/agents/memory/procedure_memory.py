"""Experience-Procedure Memory (EPM): procedures learned from the agent's OWN
train trajectories + outcome signal (design: SimuHome_real/agent_paper/
procedure_memory_method.md). This module is the single source of truth for

  * request text         (the utterance the predicates are computed on) request_text()
  * request predicates   (observable from the request text)          request_predicates()
  * state predicates     (observable from the EvidenceMemory ctx)     state_predicates()
  * argument provenance  (which earlier observation field fed an arg) arg_provenance()
  * conformance          (did a trajectory follow a procedure?)       conformance()
  * retrieval / render   (which procedures fire; prompt block; note)  ProcedureMemory

shared by train validation (scripts/memory/synthesize_procedures.py,
mine_procedures.py) and the runtime hook (react_agent.py, SIMUHOME_PROCEDURES).
No case labels anywhere.

Procedure schema (memory/procedures.json):
  {"version": 1, "procedures": [
     {"id": str, "polarity": "follow"|"avoid",
      "trigger": {"request_all": [...], "request_none": [...], "state_all": [...], "state_none": [...],
                  "observe_all": [[phrase,...],...], "observe_none": [phrase,...]},
      "steps": [{"tools": [str,...], "optional": bool, "args_from": [str,...], "args_not": [str,...]}],
      "lesson": str, "pitfalls": [str], "evidence": {...}}]}

observe_all / observe_none (EPM v6, 2026-08-30): free-phrase conditions matched
against the agent's OWN step-0 tool-free observation of the scene
(SIMUHOME_OBSERVE_FIRST). observe_all is a list of GROUPS; each group is a list
of alternative phrasings (ANY of them may appear, case-insensitive substring)
and ALL groups must match. observe_none lists phrases none of which may appear.
The phrase vocabulary is MINED from the agent's own observations by the
distiller and validated by code -- never hand-enumerated.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ------------------------------------------------------------ predicates

_REL = r"(mom|mother|dad|father|grandma|grandmother|grandpa|grandfather|son|daughter|brother|sister|kid|child|wife|husband|guest)"
REQUEST_PATTERNS: Dict[str, str] = {
    "possessive_room": r"\b(my|his|her|their|our|" + _REL + r"'?s)\s+(own\s+)?(room|bedroom)\b",
    "sound_word": r"\b(alarm|beep\w*|chim\w*|ring\w*|jingle|alert|buzz\w*|siren|bell|music|song|melody|tune|playback|playing|radio|track|volume|hum\w*|whir\w*|running|mechanical|motor|rumbl\w*|whine|drone|noise|sound|loud)\b",
    "demonstrative": r"\b(this|that|these|those|here|there)\b(?!\s+(is|are|was|were)\s+no)",
    "direction_word": r"\b(left|right|front|behind|back|above|overhead|ceiling|below|beside|next to|near me|in front|over there)\b",
    "named_person": r"\b" + _REL + r"'?s?\b",
    "control_verb": r"\b(turn|switch|set|start|stop|pause|resume|play|silence|mute|dim|brighten|open|close|lock|unlock|adjust|increase|decrease|raise|lower|schedule|run)\b",
    "question": r"^(what|which|is|are|does|do|can|how|when|where|who)\b|\?",
    # device-type nouns seen in the train room lists (15 device_type values of the
    # benchmark + their spoken forms); "request_none: [device_noun]" = the request
    # names no device kind at all ("turn that off", "silence it").
    "device_noun": r"\b(light\w*|lamp\w*|fan\w*|tv|television|refrigerator|fridge|freezer|wash\w*|dryer|microwave|coffee\w*|sensor\w*|outlet\w*|plug\w*|dishwasher|audio|speaker\w*|player|radio|stereo|air[- ]?con\w*|ac|vacuum|rvc|robot\w*|purifier|humidifier|heater|thermostat)\b",
}
_REQUEST_RE = {k: re.compile(v, re.I) for k, v in REQUEST_PATTERNS.items()}

STATE_PREDICATES: Tuple[str, ...] = (
    "people_visible", "pointing_seen", "facing_known", "nonspeech_heard", "speech_heard",
    "identity_known", "users_known", "owner_room_listed", "candidates_listed",
    "any_state_read", "all_candidates_read", "declared_none", "declared_device",
    "current_room_listed",
    # observable cues (09-01): mined as triggers for evidence-gathering procedures
    "dup_type_listed",   # >=2 listed devices of the same device_type in one room
    "many_listed",       # >=6 devices listed in one room
    "people_multi",      # >=2 people detected
    "requested_type_dup",     # the request names a device kind and >=2 listed devices are of that kind
    "requested_type_unique",  # ... exactly one listed device is of that kind
    "requested_type_absent",  # ... a room is listed but no listed device is of that kind
)

# spoken device nouns -> benchmark device_type values (the 15 types seen in the
# train room lists); used only to join the request text with the listed devices.
_NOUN_TO_TYPES: Dict[str, Tuple[str, ...]] = {
    r"\b(light\w*|lamp\w*)\b": ("on_off_light", "dimmable_light"),
    r"\bfan\w*\b": ("fan",),
    r"\b(tv|television)\b": ("tv",),
    r"\b(refrigerator|fridge)\b": ("refrigerator",),
    r"\bfreezer\b": ("freezer",),
    r"\b(wash\w*)\b": ("laundry_washer",),
    r"\bdryer\b": ("laundry_dryer",),
    r"\bmicrowave\b": ("microwave",),
    r"\bcoffee\w*\b": ("coffee_machine",),
    r"\b(sensor\w*|outlet\w*|plug\w*)\b": ("electrical_sensor",),
    r"\bdishwasher\b": ("dishwasher",),
    r"\b(audio|speaker\w*|player|radio|stereo)\b": ("audio_player",),
    r"\b(air[- ]?con\w*|ac)\b": ("air_conditioner",),
    r"\b(vacuum|rvc|robot\w*)\b": ("rvc",),
}
_NOUN_TO_TYPES_RE = [(re.compile(k, re.I), v) for k, v in _NOUN_TO_TYPES.items()]


def requested_types(text: str) -> set:
    t = str(text or "")
    out: set = set()
    for rx, types in _NOUN_TO_TYPES_RE:
        if rx.search(t):
            out.update(types)
    return out


def request_predicates(text: str) -> Dict[str, bool]:
    t = str(text or "").lower()
    return {k: bool(rx.search(t)) for k, rx in _REQUEST_RE.items()}


# ---------------------------------------------------------- request text
# The request predicates must be computed on the SAME text at train
# (build_experience.py reads the stored result-json query) and at test
# (react_agent.py receives the query the runner built: raw episode query +
# ground-declare protocol / INFEASIBLE_AWARE / INJECT_* paragraphs, each
# appended with a blank line -- raw episode queries never contain one). For
# the audio tasks the raw query is only the constant system PREAMBLE; the
# utterance lives in the transcript (asr observation, else the predicted-ASR
# transcript the runner already holds from episode start).

AV_PREAMBLE_RE = re.compile(r"listen to the audio|audio recording", re.I)
_USER_QUERY_MARKER = "User Query:"
_SPOKEN_QUESTION_RE = re.compile(r"spoken question \(transcript\):\s*(.+)", re.I)


def is_av_preamble(query: str) -> bool:
    q = str(query or "")
    return bool(AV_PREAMBLE_RE.search(q)) or (q.startswith("You are a smart-home assistant") and len(q) > 200)


def strip_runtime_query(query: str) -> str:
    """The raw episode query: drop a 'User Query:' head and every paragraph
    the runner appends at run time (blank-line separated)."""
    q = str(query or "")
    if _USER_QUERY_MARKER in q:
        q = q.split(_USER_QUERY_MARKER)[-1]
        q = re.split(r"\n\s*Current (user location|time):", q, maxsplit=1)[0]
    q = q.strip()
    if "\n\n" in q:
        q = q.split("\n\n", 1)[0].strip()
    return q


def _query_tail(query: str) -> str:
    sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+", str(query or "").strip()) if x.strip()]
    return sents[-1] if sents else str(query or "").strip()


def request_text(query: str, transcript: Optional[str] = None) -> Tuple[str, str]:
    """(text, source) the request predicates are computed on -- shared by
    build_experience (train) and react_agent (test).
    AV preamble query -> the spoken utterance (`transcript`; the caller passes
    the asr observation, else the predicted-ASR transcript; a 'spoken question
    (transcript): ...' line appended by the runner is the last resort), else
    the preamble's last sentence. Text query -> the raw query."""
    raw = str(query or "")
    q = strip_runtime_query(raw)
    if is_av_preamble(q):
        t = str(transcript or "").strip()
        if t:
            return t, "transcript"
        m = _SPOKEN_QUESTION_RE.search(raw)
        if m and m.group(1).strip():
            return m.group(1).strip().split("\n")[0].strip(), "spoken_question"
        return _query_tail(q), "query_tail"
    return q, "query"


def _top_scoring(scores: Any) -> Optional[str]:
    """Leading member of a confidence map, or None when nothing scores above
    zero.  match_face / verify_speaker report confidences without a verdict,
    so the identification is taken here."""
    if not isinstance(scores, dict):
        return None
    ranked = sorted(
        ((str(k), float(v or 0.0)) for k, v in scores.items() if isinstance(v, (int, float))),
        key=lambda kv: -kv[1],
    )
    if not ranked or ranked[0][1] <= 0.0:
        return None
    return ranked[0][0]


def _identified_user_ids(ctx: Dict[str, Any]) -> List[str]:
    ids: List[str] = []
    for _, m in (ctx.get("face_match") or {}).items():
        uid = _top_scoring((m or {}).get("scores")) if isinstance(m, dict) else None
        if uid:
            ids.append(uid)
    # verify_speaker is called per candidate, so the voice verdict is the
    # best-scoring candidate across the calls made so far.
    voices = {
        str(uid): float((m or {}).get("score") or 0.0)
        for uid, m in (ctx.get("voice_match") or {}).items()
        if isinstance(m, dict)
    }
    uid = _top_scoring(voices)
    if uid:
        ids.append(uid)
    return ids


def state_predicates(ctx: Dict[str, Any]) -> Dict[str, bool]:
    """Observable memory-state predicates from an EvidenceMemory ctx (or the
    sanitised view; uses only evidence content + listed/state_read flags)."""
    ctx = ctx or {}
    devices = ctx.get("devices") or {}
    events = ctx.get("events") or []
    people = ctx.get("people") or []
    users = ctx.get("users") or []
    ids = _identified_user_ids(ctx)
    text = str(ctx.get("transcript") or "").lower()
    listed_rooms = {str((i or {}).get("room_id") or "").lower() for i in devices.values()}
    owner_rooms = {str(u.get("room_id") or "").lower() for u in users if str(u.get("user_id")) in ids and u.get("room_id")}
    if not owner_rooms:
        m = re.search(r"\b" + _REL + r"'?s\s+(own\s+)?(room|bedroom)\b", text)
        if m:
            rel = m.group(1)
            rel = {"mother": "mom", "father": "dad", "grandmother": "grandma", "grandfather": "grandpa"}.get(rel, rel)
            owner_rooms = {str(u.get("room_id") or "").lower() for u in users if str(u.get("relation") or "").lower() == rel and u.get("room_id")}
    listed = [d for d, i in devices.items() if (i or {}).get("listed")]
    read = [d for d in listed if (devices.get(d) or {}).get("state_read")]
    declared = [str(x) for x in (ctx.get("declared") or [])]
    loc = str(ctx.get("user_location") or "").lower()
    per_room_types: Dict[str, List[str]] = {}
    for d, i in devices.items():
        if (i or {}).get("listed"):
            per_room_types.setdefault(str((i or {}).get("room_id") or ""), []).append(str((i or {}).get("device_type") or ""))
    dup_type = any(len(ts) != len(set(ts)) for ts in per_room_types.values() if any(ts))
    many = any(len(ts) >= 6 for ts in per_room_types.values())
    req_types = requested_types(text)
    n_req = sum(1 for i in devices.values() if (i or {}).get("listed") and str((i or {}).get("device_type") or "") in req_types) if req_types else 0
    return {
        "requested_type_dup": bool(req_types) and n_req >= 2,
        "requested_type_unique": bool(req_types) and n_req == 1,
        "requested_type_absent": bool(req_types) and bool(listed) and n_req == 0,
        "dup_type_listed": bool(dup_type),
        "many_listed": bool(many),
        "people_multi": len([p for p in people if isinstance(p, dict)]) >= 2,
        "people_visible": bool(people),
        "pointing_seen": bool(ctx.get("pointing")),
        "facing_known": any((p.get("facing") or {}).get("front_toward") for p in people if isinstance(p, dict)),
        "nonspeech_heard": any(not e.get("is_speech") for e in events),
        "speech_heard": any(e.get("is_speech") for e in events),
        "identity_known": bool(ids),
        "users_known": bool(users),
        "owner_room_listed": bool(owner_rooms) and any(r in listed_rooms for r in owner_rooms),
        "candidates_listed": bool(listed) or bool(devices),
        "any_state_read": bool(read) or any((i or {}).get("state_read") for i in devices.values()),
        "all_candidates_read": bool(listed) and len(read) == len(listed),
        "declared_none": any(d.lower() == "none" for d in declared),
        "declared_device": any(d.lower() != "none" for d in declared),
        "current_room_listed": bool(loc) and loc in listed_rooms,
    }


# ------------------------------------------------------- provenance / joins

def _leaves(obj: Any, prefix: str = "") -> Iterable[Tuple[str, Any]]:
    """(path, scalar) leaves; list indices collapse to [] so paths are schema-like."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _leaves(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for v in obj:
            yield from _leaves(v, prefix + "[]")
    else:
        yield prefix, obj


def _norm(v: Any) -> Optional[str]:
    if v is None or isinstance(v, bool):
        return None
    s = str(v).strip().lower()
    return s if len(s) >= 2 else None


def arg_provenance(steps: Sequence[Dict[str, Any]], *, user_location: Optional[str] = None) -> List[Dict[str, Any]]:
    """For every tool-call argument value, the earliest earlier observation
    field that carried the same value. Also flags args equal to user_location.
    steps: [{"tool","args"|"action_input","observation"}] in order."""
    seen: Dict[str, Tuple[str, int]] = {}  # value -> (path, step index)
    joins: List[Dict[str, Any]] = []
    loc = _norm(user_location)
    for i, s in enumerate(steps):
        tool = str(s.get("tool") or s.get("action") or "")
        args = s.get("args") if "args" in s else s.get("action_input")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {"_raw": args}
        for name, val in (args or {}).items() if isinstance(args, dict) else []:
            nv = _norm(val)
            if not nv:
                continue
            entry = {"i": i, "tool": tool, "arg": name, "value": nv, "from": None, "from_i": None,
                     "equals_user_location": bool(loc and nv == loc)}
            if nv in seen:
                entry["from"], entry["from_i"] = seen[nv]
            joins.append(entry)
        obs = s.get("observation")
        if isinstance(obs, str):
            try:
                obs = json.loads(obs)
            except Exception:
                obs = None
        if isinstance(obs, dict):
            data = obs.get("data", obs)
            for path, leaf in _leaves(data):
                nv = _norm(leaf)
                if nv and nv not in seen:
                    seen[nv] = (f"{tool}.{path}", i)
            # dict keys of the data payload (device ids of get_room_devices) are values too
            if isinstance(data, dict):
                for k in data.keys():
                    nv = _norm(k)
                    if nv and nv not in seen:
                        seen[nv] = (f"{tool}.<key>", i)
    return joins


# ---------------------------------------------------------- conformance

def _tool_calls(steps: Sequence[Dict[str, Any]]) -> List[Tuple[int, str, Dict[str, Any]]]:
    out = []
    for i, s in enumerate(steps):
        tool = str(s.get("tool") or s.get("action") or "")
        if not tool or tool == "finish":
            continue
        args = s.get("args") if "args" in s else s.get("action_input")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        out.append((i, tool, args if isinstance(args, dict) else {}))
    return out


def conformance(procedure: Dict[str, Any], steps: Sequence[Dict[str, Any]], *,
                user_location: Optional[str] = None,
                joins: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Did the trajectory follow the procedure?
    follow: every non-optional step matched to a distinct tool call (any order —
            data dependencies are carried by args_from provenance; "ordered" is
            reported); args_from = ANY of the listed provenance fields feeds an
            argument of the call; args_not = the argument must differ from that ctx value.
    avoid : conforms (=violates the advice) if any listed tool was called.
    Returns {"conforms": bool, "matched": [step_idx...], "missing": [step_idx...],
             "first_missing": int|None, "calls_used": [call_i...]}"""
    calls = _tool_calls(steps)
    if joins is None:
        joins = arg_provenance(steps, user_location=user_location)
    join_by_call: Dict[int, List[Dict[str, Any]]] = {}
    for j in joins:
        join_by_call.setdefault(j["i"], []).append(j)
    pol = procedure.get("polarity", "follow")
    pspec = procedure.get("steps") or []
    if pol == "avoid":
        tools = set(t for st in pspec for t in (st.get("tools") or []))
        used = [i for i, t, _ in calls if t in tools]
        return {"conforms": bool(used), "matched": [0] if used else [], "missing": [] if used else [0],
                "first_missing": None if used else 0, "calls_used": used}
    matched: List[int] = []
    missing: List[int] = []
    used: List[int] = []
    used_calls: set = set()
    for si, st in enumerate(pspec):
        tools = set(st.get("tools") or [])
        ok_call = None
        for ci, (i, t, args) in enumerate(calls):
            if ci in used_calls or t not in tools:
                continue
            good = True
            srcs = st.get("args_from") or []
            if srcs:
                # ANY of the listed provenance fields must feed some argument of this call
                jl = join_by_call.get(i, [])
                if not any(j.get("from") and any(_path_matches(j["from"], src) for src in srcs) for j in jl):
                    good = False
            if good:
                for forbid in st.get("args_not") or []:
                    if forbid == "user_location" and any(j.get("equals_user_location") for j in join_by_call.get(i, [])):
                        good = False
                        break
            if good:
                ok_call = ci
                break
        if ok_call is None:
            if st.get("optional"):
                continue
            missing.append(si)
            continue
        matched.append(si)
        used.append(calls[ok_call][0])
        used_calls.add(ok_call)
    ordered = all(a < b for a, b in zip(used, used[1:]))
    return {"conforms": not missing, "matched": matched, "missing": missing,
            "first_missing": missing[0] if missing else None, "calls_used": used, "ordered": ordered}


def _path_matches(actual: str, wanted: str) -> bool:
    """'get_users.users[].room_id' matches actual 'get_users.users[].room_id';
    a wanted path without a tool prefix ('users[].room_id') matches any tool."""
    a = actual.lower()
    w = wanted.lower()
    return a == w or a.endswith("." + w) or a.endswith(w)


# ------------------------------------------------------------- memory

def load_procedures(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("procedures"), list):
            return data
    except Exception:
        pass
    return {"version": 1, "procedures": []}


def _obs_groups(v: Any) -> List[List[str]]:
    """observe_all/observe_none entries -> list of alternative-phrase groups.
    A plain string is a single-phrase group."""
    out: List[List[str]] = []
    for g in (v or []) if isinstance(v, list) else []:
        alts = [g] if isinstance(g, str) else [str(x) for x in g if isinstance(x, str)] if isinstance(g, list) else []
        alts = [a.strip().lower() for a in alts if a and a.strip()]
        if alts:
            out.append(alts)
    return out


def observe_match(observation: Optional[str], trig: Dict[str, Any]) -> bool:
    """EPM v6: does the step-0 tool-free observation satisfy the trigger's
    observe conditions? (case-insensitive substring; observe_all = every group
    matched by ANY of its alternative phrasings; observe_none = no phrase
    present). A trigger with observe_all requirements never fires without an
    observation."""
    trig = trig or {}
    all_groups = _obs_groups(trig.get("observe_all"))
    none_groups = _obs_groups(trig.get("observe_none"))
    if not all_groups and not none_groups:
        return True
    obs = str(observation or "").lower()
    if all_groups and not obs:
        return False
    for group in all_groups:
        if not any(a in obs for a in group):
            return False
    for group in none_groups:
        if any(a in obs for a in group):
            return False
    return True


def _trigger_ok(trig: Dict[str, Any], req: Dict[str, bool], state: Optional[Dict[str, bool]],
                observation: Optional[str] = None) -> Tuple[bool, bool]:
    """(request part ok, state part ok). state None = unknown yet -> state part ok
    only when the trigger has no state requirements. The observe conditions
    (EPM v6) count toward the request part: like request predicates they are
    decidable at episode start (the step-0 observation precedes every tool)."""
    trig = trig or {}
    r_all = all(req.get(p) for p in trig.get("request_all") or [])
    r_none = not any(req.get(p) for p in trig.get("request_none") or [])
    o_ok = observe_match(observation, trig)
    s_all_req = trig.get("state_all") or []
    s_none_req = trig.get("state_none") or []
    if state is None:
        s_ok = not s_all_req and not s_none_req
    else:
        s_ok = all(state.get(p) for p in s_all_req) and not any(state.get(p) for p in s_none_req)
    return (r_all and r_none and o_ok), s_ok


# --------------------------------------------------- situation & belief
# Procedure selection is a BELIEF, not a switch (design: procedure_memory_method.md
# section 6b, 2026-08-16): a procedure carries per-SITUATION calibrated gains
# (evidence.gains, written by the trainer) and the runtime scores it on the
# situation observed so far, presenting only what it is confident about.
#
# A situation bucket is a coarse, observable description of "what the agent can
# see right now" -- request kind x perception state -- computed identically at
# train and test. Coarse on purpose: with ~10^3 train trajectories a per-procedure
# continuous model would overfit, while 2-4 buckets keep >= 12 trajectories each.

SITUATION_BUCKETS: Tuple[str, ...] = ("sound", "people", "listed", "read", "bare")


def situation_bucket(ctx: Optional[Dict[str, Any]]) -> str:
    """The dominant evidence the agent holds right now (first match wins):
    read   - it has read at least one device state (latest evidence stage)
    sound  - a non-speech sound was heard (estimate_doa)
    people - a person / pointing / identity was observed
    listed - a room's devices were listed but nothing above
    bare   - nothing observed yet (episode start)"""
    if ctx is None:
        return "bare"
    st = state_predicates(ctx)
    if st.get("any_state_read"):
        return "read"
    if st.get("nonspeech_heard"):
        return "sound"
    if st.get("people_visible") or st.get("pointing_seen") or st.get("identity_known") or st.get("users_known"):
        return "people"
    if st.get("candidates_listed"):
        return "listed"
    return "bare"


def _gain_entry(p: Dict[str, Any], bucket: str) -> Optional[Dict[str, Any]]:
    """The procedure's calibrated gain for this situation (falls back to the
    procedure-level gain when the bucket was never estimated)."""
    ev = p.get("evidence") or {}
    gains = ev.get("gains") or {}
    g = gains.get(bucket)
    if isinstance(g, dict) and g.get("lcb") is not None:
        return g
    g = gains.get("*")
    if isinstance(g, dict) and g.get("lcb") is not None:
        return g
    lift = ev.get("lift_oof")
    if lift is None:
        return None
    # legacy store (v1/v2): point estimate only -- treat the OOF lift as the mean and
    # be conservative about its lower bound (half the lift) so old stores still work.
    return {"lift": lift, "lcb": lift / 2.0, "n_conform": ev.get("n_conform"), "n_other": ev.get("n_other"),
            "succ_conform": ev.get("succ_conform"), "succ_other": ev.get("succ_other"), "source": "legacy"}


def _confidence_word(g: Dict[str, Any]) -> str:
    n = int(g.get("n_conform") or 0)
    lcb = abs(float(g.get("lcb") or 0.0))
    if n >= 40 and lcb >= 0.15:
        return "strong"
    if n >= 20 and lcb >= 0.05:
        return "moderate"
    return "weak"


class ProcedureMemory:
    """Read-only store + retrieval + rendering for the runtime and the trainer."""

    def __init__(self, data: Dict[str, Any], *, topk: int = 3, soft: bool = True,
                 min_lcb: float = 0.03, show_stats: bool = True) -> None:
        self.data = data or {"procedures": []}
        self.procedures: List[Dict[str, Any]] = [p for p in self.data.get("procedures") or [] if p.get("id")]
        self.topk = topk
        self.soft = soft          # belief mode: gate on the situation gain's confidence bound
        self.min_lcb = min_lcb    # smallest |lower bound| worth telling the agent about
        # v4 serving: retrieval/gating still uses the measured gains, but the
        # rendered text carries no numbers (no "+12 pp", no n=, no hedges).
        self.show_stats = show_stats

    @classmethod
    def from_json(cls, path: str, **kw) -> "ProcedureMemory":
        return cls(load_procedures(path), **kw)

    def score(self, request: str, ctx: Optional[Dict[str, Any]] = None,
              observation: Optional[str] = None) -> List[Dict[str, Any]]:
        """[{procedure, bucket, gain, lcb, n, confidence}] for every procedure whose
        trigger holds, ranked by the LOWER confidence bound of its situation gain.
        Soft mode (self.soft, default): only procedures whose |lcb| exceeds
        self.min_lcb are returned, so an uncertain procedure stays silent instead
        of being asserted. Hard mode reproduces the v1/v2 behaviour (trigger only,
        ranked by |lift|). `observation` (EPM v6): the step-0 tool-free scene
        observation the observe_all/observe_none conditions are matched on."""
        req = request_predicates(request)
        state = state_predicates(ctx) if ctx is not None else None
        bucket = situation_bucket(ctx)
        out: List[Dict[str, Any]] = []
        for p in self.procedures:
            r_ok, s_ok = _trigger_ok(p.get("trigger") or {}, req, state, observation)
            if not (r_ok and s_ok):
                continue
            g = _gain_entry(p, bucket)
            if g is None:
                continue
            lcb = float(g.get("lcb") or 0.0)
            lift = float(g.get("lift") or 0.0)
            if self.soft and abs(lcb) < self.min_lcb:
                continue
            # an avoid procedure must have a negative gain and vice versa
            if self.soft and ((p.get("polarity") == "avoid") != (lcb < 0)):
                continue
            out.append({"procedure": p, "bucket": bucket, "gain": lift, "lcb": lcb,
                        "n": int(g.get("n_conform") or 0), "confidence": _confidence_word(g),
                        "source": g.get("source", "bucket")})
        out.sort(key=lambda e: -abs(e["lcb"]))
        return out[: self.topk]

    def active(self, request: str, ctx: Optional[Dict[str, Any]] = None,
               observation: Optional[str] = None) -> List[Dict[str, Any]]:
        """Backwards-compatible list of procedures (the runtime hook uses this)."""
        return [e["procedure"] for e in self.score(request, ctx, observation=observation)]

    # -- rendering ------------------------------------------------------

    @staticmethod
    def _stats(p: Dict[str, Any]) -> str:
        e = p.get("evidence") or {}
        if e.get("succ_conform") is None:
            return ""
        return (f"train: followed {e.get('succ_conform'):.2f} vs not {e.get('succ_other'):.2f} "
                f"(n={int(e.get('n_conform') or 0)}+{int(e.get('n_other') or 0)})")

    @staticmethod
    def _src_str(src: str) -> str:
        """Provenance path -> join hint: 'get_users.users[].room_id' ->
        'room_id from get_users'; 'get_room_devices.<key>' -> 'a device id
        listed by get_room_devices'; a path without a tool prefix ->
        'room_id from an earlier observation'."""
        src = str(src or "")
        tool, _, field = src.partition(".")
        if not field or "[]" in tool or "<" in tool:
            tool, field = "", src
        leaf = field.split(".")[-1]
        origin = tool or "an earlier observation"
        if leaf == "<key>":
            return f"a device id listed by {origin}"
        return f"{leaf} from {origin}"

    @classmethod
    def _step_hint(cls, st: Dict[str, Any]) -> str:
        """'room_id from get_users, not user_location' (empty when the step
        has no data-flow constraint)."""
        parts = [cls._src_str(a) for a in (st.get("args_from") or [])]
        if "user_location" in (st.get("args_not") or []):
            parts.append("not user_location")
        return ", ".join(parts)

    @classmethod
    def _steps_str(cls, p: Dict[str, Any]) -> str:
        parts = []
        for st in p.get("steps") or []:
            name = "|".join(st.get("tools") or [])
            hint = cls._step_hint(st)
            if hint:
                name += "(" + hint + ")"
            if st.get("optional"):
                name += "?"
            parts.append(name)
        return " → ".join(parts)

    @classmethod
    def _unmet_str(cls, st: Dict[str, Any], calls: List[Tuple[int, str, Dict[str, Any]]],
                   user_location: Optional[str]) -> str:
        """How a non-optional step failed: 'not called' vs 'called without the
        required data flow' (its args are shown, ones equal to the user's own
        location flagged)."""
        name = "|".join(st.get("tools") or [])
        hint = cls._step_hint(st)
        tools = set(st.get("tools") or [])
        called = [(i, t, a) for i, t, a in calls if t in tools]
        if not called:
            return f"{name} not called" + (f" (needs {hint})" if hint else "")
        _, t, args = called[-1]
        loc = _norm(user_location)
        shown = []
        for k, v in (args or {}).items():
            nv = _norm(v)
            if nv is None:
                continue
            flag = " (= user_location, the person's own location)" if (loc and nv == loc) else ""
            shown.append(f"{k}={str(v)[:40]}{flag}")
        argstr = ", ".join(shown[:3]) or "no arguments"
        if hint:
            return f"{t} called with {argstr} but not with {hint}"
        return f"{t} called with {argstr} but not as this step requires"

    def _gain_str(self, p: Dict[str, Any], scored: Optional[Dict[str, Any]] = None) -> str:
        """'+12 pp in this situation (moderate, n=35)' -- the calibrated gain the
        runtime is actually acting on; falls back to the flat train stats.
        Empty in stats-free serving (show_stats=False, the v4 arm)."""
        if not self.show_stats:
            return ""
        if not scored:
            return self._stats(p)
        return (f"train: {100 * scored['gain']:+.0f} pp success in this situation "
                f"({scored['confidence']}, n={scored['n']})")

    @staticmethod
    def _with_gain(text: str, gain: str) -> str:
        """Append the evidence parenthetical only when there is one."""
        return f"{text} ({gain})" if gain else text

    def render_block(self, procs: List[Dict[str, Any]], scored: Optional[List[Dict[str, Any]]] = None) -> str:
        """`procs` may be the plain list (v1 behaviour) or, with `scored` from
        score(), the belief-weighted view: each line carries the gain measured
        for the CURRENT situation and how confident that estimate is."""
        if not procs:
            return ""
        by_id = {e["procedure"].get("id"): e for e in (scored or [])}
        ranked = " (advisory, ranked by measured gain):" if self.show_stats else " (advisory):"
        lines = ["[PROCEDURES learned from experience] Tool procedures that separated success from failure "
                 "on this agent's own training runs in situations like this one" + ranked]
        for p in procs:
            gain = self._gain_str(p, by_id.get(p.get("id")))
            if p.get("polarity") == "avoid":
                lines.append(self._with_gain(f"- AVOID {self._steps_str(p)}: {p.get('lesson','')}", gain))
            else:
                lines.append(self._with_gain(f"- {p.get('lesson','')} Steps: {self._steps_str(p)}.", gain))
            for pit in (p.get("pitfalls") or [])[:3]:
                lines.append(f"    · {pit}")
        return "\n".join(lines)

    def verify(self, procs: List[Dict[str, Any]], steps: Sequence[Dict[str, Any]], *,
               user_location: Optional[str] = None,
               scored: Optional[List[Dict[str, Any]]] = None) -> Tuple[List[str], Dict[str, Any]]:
        """Declare-time check: which active follow-procedures have missing steps
        (and which avoid-procedures were violated). Returns (note_lines, trace)."""
        joins = arg_provenance(steps, user_location=user_location)
        calls = _tool_calls(steps)
        by_id = {e["procedure"].get("id"): e for e in (scored or [])}
        lines: List[str] = []
        trace: Dict[str, Any] = {"procedures": []}
        for p in procs:
            c = conformance(p, steps, user_location=user_location, joins=joins)
            entry = {"id": p.get("id"), "polarity": p.get("polarity", "follow"), "conforms": c["conforms"],
                     "missing": c["missing"], "matched": c["matched"]}
            trace["procedures"].append(entry)
            if p.get("polarity") == "avoid":
                if c["conforms"]:
                    lines.append(self._with_gain(
                        f"procedure {p['id']}: you used {self._steps_str(p)} — {p.get('lesson','')}",
                        self._gain_str(p, by_id.get(p.get("id")))))
                continue
            if not c["conforms"]:
                # 'not called' vs 'called without the required data flow'
                # (args_from / args_not): the agent may well have called the
                # tool -- say what was wrong with the call instead of "missing".
                unmet = [self._unmet_str(p["steps"][i], calls, user_location) for i in c["missing"]]
                entry["unmet"] = unmet
                sc = by_id.get(p.get("id"))
                done = len(c["matched"]); total = done + len(c["missing"])
                entry["progress"] = f"{done}/{total}"
                hedge = "" if not self.show_stats or not sc or sc["confidence"] == "strong" else (
                    " (the estimate is moderate)" if sc and sc["confidence"] == "moderate" else " (weak evidence)")
                lines.append(self._with_gain(
                    f"procedure {p['id']} [{done}/{total} steps]: unmet: {'; '.join(unmet)} — "
                    f"{p.get('lesson','')}", self._gain_str(p, sc)) + hedge)
        return lines, trace

"""Runtime side of the lesson-conditioned state policy: per-step next-action
hints sampled from a frozen table (SIMUHOME_STATE_POLICY).

Env:
  SIMUHOME_STATE_POLICY       table json written by scripts/markovmem_state/build_prior.py
                              (rows[lesson][state] = {logits, support, ...})
  SIMUHOME_STATE_REGISTRY     registry.json  [{lesson_id, lesson}]
  SIMUHOME_STATE_ASSIGNMENTS  jsonl {config, lesson_id}; the episode is matched by
                              its <qt>/<level>/<room> directory triple, taken from
                              the runtime image/audio path
  SIMUHOME_STATE_SEED         rng seed (default 0); per-episode stream = seed + room hash
  SIMUHOME_STATE_GREEDY       1 = serve the argmax action (eval); default 0 = sample
  SIMUHOME_STATE_HINT_LESSON  1 (default) to show the lesson sentence in the first hint
  SIMUHOME_STATE_HINT_MODE    "prompt" = no per-step hints: the first user message gets one
                              static [EVIDENCE COST TABLE] block (the action_cost() table the
                              fixed procedure is built from, rendered as text); the tracker
                              still records the action the table would have served at every
                              step (shown=False) for compliance analysis. Default: per-step hints.

The hint block is appended to the first user message (prelist state) and to
every tool observation until the agent declares.  Every sampled (state, action,
probability) and the action the agent actually took next are recorded, so the
trajectory carries the actual executed transitions for GRPO credit and the
hint-compliance metric.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

from src.agents.memory.decision_state import (
    ACTIONS,
    TERMINAL,
    Tracker,
    action_of,
    action_tool,
    backoff_keys,
    describe_action,
    describe_state,
    summarize_for_state,
)

_ROOM_DIR = re.compile(r"/(q[0-9a-z_]+)/(easy|mid|hard|infeasible|feasible)/([^/]+)/")   # real-world levels: feasible|infeasible


def episode_triple(*paths: Optional[str]) -> Optional[str]:
    for p in paths:
        if not p:
            continue
        m = _ROOM_DIR.search(str(p))
        if m:
            return "/".join(m.groups())
    return None


def enabled() -> bool:
    return bool(os.getenv("SIMUHOME_STATE_POLICY", "").strip())


class StateHint:
    def __init__(self) -> None:
        self.table = json.loads(open(os.environ["SIMUHOME_STATE_POLICY"], encoding="utf-8").read())
        self.actions: List[str] = list(self.table.get("actions") or ACTIONS)
        # 09-04: SIMUHOME_STATE_GREEDY=1 serves the argmax action instead of a
        # sample (eval); sampling stays the default for training rollouts.
        self.greedy = os.getenv("SIMUHOME_STATE_GREEDY", "0").strip() == "1"
        self.sample_min = float(os.getenv("SIMUHOME_STATE_SAMPLE_MIN", "0") or 0)
        # 09-22: SIMUHOME_STATE_TIE_SKIP=1 -> greedy serving gives no hint when the top
        # probability is shared (a flat row of a zero-initialised table), instead of the
        # first action in ACTIONS order (LIST/READ), which would act as a hidden hand rule.
        self.tie_skip = os.getenv("SIMUHOME_STATE_TIE_SKIP", "0").strip() == "1"
        # SIMUHOME_STATE_LIST_HINT=split -> short tool-first LIST sentences (see _hint)
        self.list_hint = os.getenv("SIMUHOME_STATE_LIST_HINT", "").strip()
        self.roster_lessons = {x.strip() for x in os.getenv("SIMUHOME_STATE_ROSTER_LESSONS", "lesson_005").split(",") if x.strip()}
        # 09-04: the state key dropped the ``active`` field; refuse tables built
        # with the old key so they cannot silently fall through to backoff rows.
        stale = [k for lrows in (self.table.get("rows") or {}).values() for k in lrows if "active=" in k]
        if stale:
            raise SystemExit(f"SIMUHOME_STATE_POLICY uses the old state key (active=...): {stale[0]}; rebuild the prior (state_prior_v6+)")
        reg_path = os.getenv("SIMUHOME_STATE_REGISTRY", "").strip()
        self.lesson_text: Dict[str, str] = {}
        if reg_path:
            for item in json.loads(open(reg_path, encoding="utf-8").read()):
                self.lesson_text[str(item["lesson_id"])] = str(item["lesson"])
        self.assignments: Dict[str, str] = {}
        asg = os.getenv("SIMUHOME_STATE_ASSIGNMENTS", "").strip()
        if asg:
            for line in open(asg, encoding="utf-8"):
                r = json.loads(line)
                key = episode_triple(str(r.get("config") or ""))
                if key:
                    self.assignments[key] = str(r["lesson_id"])
        self.seed = int(os.getenv("SIMUHOME_STATE_SEED", "0") or 0)
        self.show_lesson = os.getenv("SIMUHOME_STATE_HINT_LESSON", "1").lower() not in ("0", "false", "no")
        self.min_n = float(os.getenv("SIMUHOME_STATE_MIN_N", "3") or 3)
        # v2 wording (SIMUHOME_STATE_HINT_V2=1): the declare hint tells the model to
        # carry on with the request as usual afterwards, and the observation right
        # after the declaration closes the hint sequence explicitly -- the v1 text
        # ("stop gathering evidence and declare now") was shortening the execution
        # phase on q3 tasks (fewer get_device_structure / execute_command calls).
        self.v2 = os.getenv("SIMUHOME_STATE_HINT_V2", "0").lower() in ("1", "true", "yes")
        # 11-09 : cost information in the prompt instead of per-step table hints
        self.prompt_mode = os.getenv("SIMUHOME_STATE_HINT_MODE", "").strip().lower() == "prompt"
        # per-episode state
        self.lesson: Optional[str] = None
        self.assigned_lesson: Optional[str] = None
        self.tracker = Tracker()
        self.rng = random.Random(self.seed)
        self.records: List[Dict[str, Any]] = []
        self.pending: Optional[Dict[str, Any]] = None
        self.done = False
        self.visible: Optional[set] = None

    # ------------------------------------------------------------ episode start
    def start(self, *, image_path: Optional[str], audio_path: Optional[str],
              visible_tools: Optional[Sequence[str]], device_noun: bool = True,
              video_path: Optional[str] = None) -> Optional[str]:
        # 09-08: real-world runs that feed the mp4 directly (SIMUHOME_VIDEO_HAS_AUDIO=1, Gemini)
        # have no image/audio path at all, so the episode key must also come from the video path;
        # without it the hint was silently "disabled" for every Gemini real-world episode.
        key = episode_triple(image_path, audio_path, video_path)
        self.lesson = self.assignments.get(key or "")
        self.assigned_lesson = self.lesson
        rows = self.table.get("rows") or {}
        if self.lesson is None:
            self.done = True
            self.records.append({"event": "disabled", "episode": key, "lesson": None})
            return None
        if self.lesson not in rows:
            # lesson without any train rollouts -> pooled table
            self.lesson = "*" if "*" in rows else None
            if self.lesson is None:
                self.done = True
                self.records.append({"event": "disabled", "episode": key, "lesson": self.assigned_lesson})
                return None
            self.records.append({"event": "lesson_fallback", "episode": key,
                                 "assigned": self.assigned_lesson, "used": "*"})
        h = int(hashlib.sha1(f"{self.seed}:{key}".encode()).hexdigest()[:8], 16)
        self.rng = random.Random(h)
        self.tracker = Tracker(device_noun=device_noun)
        self.visible = set(visible_tools) if visible_tools is not None else None
        text = self._hint(step=0, first=True)
        if self.prompt_mode:
            return self._cost_block()
        return text

    # ------------------------------------------------------------ per step
    def after_tool(self, step: int, tool: str, args: Mapping[str, Any], obs: Any,
                   state_pred: Optional[Mapping[str, Any]], thought: Optional[str] = None) -> Optional[str]:
        if self.done:
            return None
        actual = action_of(tool, self.tracker.listed)
        if self.pending is not None:
            self.pending["actual_tool"] = tool
            self.pending["actual_action"] = actual
            self.pending["complied"] = (actual == self.pending["action"]) if actual else None
        self.tracker.update(tool, summarize_for_state(tool, args, obs), state_pred, thought=thought)
        if actual == TERMINAL:
            self.done = True
            self.pending = None
            if self.v2 and not self.prompt_mode:   # prompt mode: the closing note is in the static block
                text = ("[GROUNDING HINT] Target declared; grounding hints end here. "
                        "Now complete the person's request as usual: read the declared device's "
                        "structure if you have not, then issue every command the request needs.")
                self.records.append({"step": step, "state": self.tracker.key(), "action": None,
                                     "reason": "declared", "text": text})
                return text
            return None
        text = self._hint(step=step)
        return None if self.prompt_mode else text

    # ------------------------------------------------------------ prompt mode
    # Situation groups of the cost table; every member state must have the same
    # cost vector (checked in _cost_block, else it falls back to one row per state).
    _COST_GROUPS = (
        ("the room's devices have not been listed yet", (("prelist", "0"),)),
        ("exactly one listed device fits the request; its state not read yet", (("unique", "0"),)),
        ("exactly one listed device fits the request; its state already read", (("unique", "1"), ("unique", "2+"))),
        ("listed, but two or more devices fit, none fits, or the candidates are not narrowed yet; "
         "fewer than 2 candidates read", tuple((p, c) for p in ("multi", "absent", "unknown") for c in ("0", "1"))),
        ("same as above, but 2 or more candidates already read", tuple((p, "2+") for p in ("multi", "absent", "unknown"))),
    )

    def _cost_block(self) -> str:
        """The fixed procedure's cost function (build_prior.action_cost, the same one
        prior_fixed.json is built from) as one static text table."""
        import importlib.util
        from pathlib import Path

        bp = Path(__file__).resolve().parents[3] / "scripts" / "markovmem_state" / "build_prior.py"
        spec = importlib.util.spec_from_file_location("_markovmem_build_prior", bp)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)   # type: ignore[union-attr]
        cost = mod.action_cost
        perc = [a for a in self.actions if a.startswith("PERC:")]
        perc_vis = [action_tool(a) for a in perc if self.visible is None or action_tool(a) in self.visible]

        def vec(p: str, c: str):
            s = f"plausible={p}|checked={c}|perc=none"
            pc = {cost(a, s) for a in perc}
            if len(pc) != 1:
                raise ValueError(f"perception costs differ in {s}: {pc}")
            return (cost("LIST", s), cost("READ", s), pc.pop(), cost("DECLARE", s))

        rows = []
        for label, members in self._COST_GROUPS:
            vs = {vec(p, c) for p, c in members}
            if len(vs) == 1:
                rows.append((label, vs.pop()))
            else:   # cost function changed: one row per state instead of a wrong merged row
                rows.extend((f"plausible={p}, {c} read", vec(p, c)) for p, c in members)
        has_roster = self.visible is None or "get_users" in self.visible
        list_txt = "list the candidate devices of the room the request refers to (get_room_devices"
        list_txt += ("; get_users looks up whose room it is when the request says his/her/their)" if has_roster else ")")
        lines = ["[EVIDENCE COST TABLE]"]
        if self.show_lesson and self.lesson_text.get(self.assigned_lesson or ""):
            lines.append(f"Situation: {self.lesson_text[self.assigned_lesson]}")
        lines += [
            "Until you declare the target device, every evidence step has a cost that depends on your "
            "current situation. Lower is better: in each situation, prefer the cheapest step. "
            "\"Fits\" means the listed devices you yourself consider candidates for the request.",
            "Steps:",
            f"- LIST: {list_txt}",
            "- READ: read a candidate's state (get_attribute / get_device_structure / get_all_attributes)",
            "- PERCEIVE: any perception tool (" + (", ".join(perc_vis) if perc_vis else "none available") + ")",
            "- DECLARE: declare the target device (declare_target_device)",
            "| situation | LIST | READ | PERCEIVE | DECLARE |",
            "|---|---|---|---|---|",
        ]
        lines += [f"| {label} | " + " | ".join(f"{x:g}" for x in v) + " |" for label, v in rows]
        lines.append("After declaring, the costs no longer apply: complete the person's request as usual "
                     "(read the declared device's structure if you have not, then issue every command the request needs).")
        return "\n".join(lines)

    def _row(self, state: str):
        """Exact row if it carries counts, else the first backoff row that does."""
        for lesson in ([self.lesson, "*"] if self.lesson != "*" else ["*"]):
            rows = self.table["rows"].get(lesson) or {}
            for key in [state] + backoff_keys(state):
                row = rows.get(key)
                if row and float(row.get("n") or 0) >= self.min_n:
                    return (key if lesson == self.lesson else f"{lesson}:{key}"), row
        return None, None

    def _probs(self, state: str) -> List[float]:
        _, row = self._row(state)
        if not row:
            return []
        logits = list(row["logits"])
        support = set(row.get("support") or self.actions)
        keep = []
        for i, a in enumerate(self.actions):
            t = action_tool(a)
            ok = a in support and (t is None or self.visible is None or t in self.visible)
            keep.append(ok)
        if not any(keep):
            return []
        m = max(l for l, k in zip(logits, keep) if k)
        w = [math.exp(l - m) if k else 0.0 for l, k in zip(logits, keep)]
        z = sum(w)
        return [x / z for x in w]

    def _hint(self, *, step: int, first: bool = False) -> Optional[str]:
        state = self.tracker.key()
        probs = self._probs(state)
        if not probs:
            self.records.append({"step": step, "state": state, "action": None, "reason": "no_row"})
            self.pending = None
            return None
        if self.greedy:
            top = max(probs)
            if self.tie_skip and sum(1 for x in probs if x >= top - 1e-9) > 1:
                self.records.append({"step": step, "state": state, "action": None, "reason": "tie"})
                self.pending = None
                return None
            action = self.actions[max(range(len(probs)), key=probs.__getitem__)]
        else:
            w = list(probs)
            if self.sample_min > 0:
                # 09-04 : sampling ignores actions below the floor (p < 0.1 -> 0)
                w2 = [x if x >= self.sample_min else 0.0 for x in w]
                if sum(w2) > 0:
                    w = w2
            action = self.rng.choices(self.actions, weights=w, k=1)[0]
        p = probs[self.actions.index(action)]
        used_key, _ = self._row(state)
        self.pending = {"step": step, "lesson": self.lesson, "state": state, "row": used_key,
                        "action": action, "probability": round(p, 4),
                        "probabilities": {a: round(x, 4) for a, x in zip(self.actions, probs) if x > 0}}
        self.records.append(self.pending)
        lines = ["[GROUNDING HINT]"]
        if first and self.show_lesson and self.lesson_text.get(self.assigned_lesson):
            lines.append(f"Situation: {self.lesson_text[self.assigned_lesson]}")
        lines.append(f"Now: {describe_state(state)}")
        suggestion = describe_action(action)
        if action == "LIST" and self.list_hint in ("split", "visible"):
            # 09-04 : the original one-line LIST hint plus a get_users sentence
            # until get_users has been called. "split": for lessons whose train
            # rollouts use get_users (SIMUHOME_STATE_ROSTER_LESSONS, default
            # lesson_005). "visible": for every episode that DEFINES get_users --
            # the tool is only registered when the episode carries a household
            # roster (tools._hidden_tool_names), so this is an episode property,
            # not a lesson guess.
            suggestion = "call get_room_devices to list the candidate devices in the room"
            if self.list_hint == "visible":
                has_roster = self.visible is None or "get_users" in self.visible
            else:
                has_roster = self.assigned_lesson in self.roster_lessons
            if has_roster and not getattr(self.tracker, "users_known", False):
                suggestion += ", call get_users to look up whose room the request refers to"
        if self.v2 and action == TERMINAL:
            suggestion += (" -- after declaring, continue with the request as usual "
                           "(device structure, then the commands it needs)")
        lines.append(f"Suggested next action: {suggestion}.")
        text = "\n".join(lines)
        self.pending["text"] = text   # 09-04: the block as shown to the model, recorded verbatim
        if self.prompt_mode:
            self.pending["shown"] = False   # prompt mode: what the table would have served, not shown
        return text

    def summary(self) -> Dict[str, Any]:
        hints = [r for r in self.records if r.get("action")]
        judged = [r for r in hints if r.get("complied") is not None]
        return {"lesson": self.assigned_lesson, "table_lesson": self.lesson, "n_hints": len(hints),
                "n_judged": len(judged),
                "compliance": (sum(1 for r in judged if r["complied"]) / len(judged)) if judged else None,
                "records": self.records}

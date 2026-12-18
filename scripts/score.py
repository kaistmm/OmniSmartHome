#!/usr/bin/env python3
"""Tally GROUND / GOAL over a result tree written by run_vanilla.sh or run_prome.sh.

GROUND  the device declared with declare_target_device is the target
        ("none" for an infeasible request); computed offline from the trajectory.
GOAL    the episode evaluator's verdict (evaluation_result.score == 1): final
        simulator state for control / scheduling requests, LLM judge for spoken
        answers (q1) and infeasible requests.
The denominator is every episode: crashed, timed-out and undeclared runs count as
wrong. Episodes whose LLM judge was deferred (DEFER_JUDGE=1) are reported as
pending and left out of GOAL only.

Usage (from the repository root): python scripts/score.py results/<run>/<model> [--per-episode]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.pipelines.episode_evaluation.check import evaluate_declaration_grounding  # noqa: E402

# directory name -> paper name. Query-type directories keep the benchmark's internal numbering.
G_TYPE = {"c0": "G0 speech", "c1": "G1 gesture", "c2": "G2 sound",
          "c3a": "G3 space", "c3v": "G3 space", "c4": "G4 identity"}
Q_TYPE = {"q1": "Q1 inquiry", "q3": "Q2 control", "q4": "Q3 schedule", "q2": "Q4 implicit"}
SKIP = {"manifest.json", "run_state.json", "run_summary.json"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("root", nargs="?", default="results")
    ap.add_argument("--per-episode", action="store_true", help="also print one line per episode")
    a = ap.parse_args()
    root = Path(a.root).resolve()

    rows = defaultdict(lambda: {"n": 0, "ground": 0, "goal": 0, "pending": 0, "infra": 0})
    for path in sorted(root.rglob("*.json")):
        if path.name in SKIP:
            continue
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if "evaluation_result" not in rec or "config_path" not in rec:
            continue
        ev = rec.get("evaluation_result") or {}
        grounding = ev.get("grounding")
        if not grounding:
            episode = json.loads(Path(rec["config_path"]).read_text(encoding="utf-8"))
            grounding = evaluate_declaration_grounding(
                {"episode": episode, "tools_invoked": rec.get("tools_invoked") or []})
        case, qt, level = path.relative_to(root).parts[:3]
        feas = "infeasible" if level == "infeasible" else "feasible"
        score = ev.get("score")
        ground = bool(grounding.get("correct"))
        for key in ("ALL", G_TYPE.get(case, case), Q_TYPE.get(qt, qt), feas):
            r = rows[key]
            r["n"] += 1
            r["ground"] += ground
            r["infra"] += ev.get("error_category") == "infra"
            if score is None:
                r["pending"] += 1
            else:
                r["goal"] += score == 1
        if a.per_episode:
            hints = sum(1 for e in rec.get("agent_events") or [] if e.get("event") == "state_hint_text")
            print(f"{'/'.join(path.relative_to(root).parts[:4]):<90} ground={int(ground)} "
                  f"goal={'pending' if score is None else int(score == 1)} "
                  f"declared={grounding.get('declared')} steps={len(rec.get('steps') or [])} hints={hints}")
    if not rows:
        sys.exit(f"no result records under {root}")

    order = [*dict.fromkeys(G_TYPE.values()), *Q_TYPE.values(), "feasible", "infeasible", "ALL"]
    keys = [k for k in order if k in rows] + sorted(k for k in rows if k not in order)
    if a.per_episode:
        print()
    print(f"{'':<12} {'n':>5} {'GROUND':>7} {'GOAL':>7}  {'judge pending':>13} {'infra errors':>12}")
    for k in keys:
        r = rows[k]
        judged = r["n"] - r["pending"]
        goal = f"{100 * r['goal'] / judged:6.1f}%" if judged else "    n/a"
        print(f"{k:<12} {r['n']:>5} {100 * r['ground'] / r['n']:6.1f}% {goal}  {r['pending']:>13} {r['infra']:>12}")


if __name__ == "__main__":
    main()

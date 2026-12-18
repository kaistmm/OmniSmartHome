#!/usr/bin/env python3
"""Write one evaluation spec (yml) per benchmark episode, served through OpenRouter.

  <bench-root>/<case>/<qt>/<level>/<episode>/episodes_av/*.json
      -> <out>/<case>/<qt>/<level>/<episode>.yml
  the trajectory lands in <results>/<case>/<qt>/<level>/<episode>/<model dir>/<episode file>.json

Filters (all optional) pick a subset: --cases c2 c3a, --qts q1 q3, --levels easy hard,
--per-level N (the first N episodes of every <case>/<qt>/<level>, in name order).

--require-learned <dir>: every selected episode must have its predicted perception record
under <dir>/<case>/<qt>/<level>/<episode>/; otherwise nothing is written and the script
exits with status 2 (ProMe must never fall back to the simulator's ground-truth readings).
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

SPEC = """schema: simuhome-eval-spec-v1

run:
  id: {episode}
  output_root: {output_root}

episode:
  dir: {episode_dir}

strategy:
  name: react
  timeout: {call_timeout}
  temperature: {temperature}
  max_steps: {max_steps}

orchestration:
  max_workers: 1
  simulator_start_timeout: 30
  simulator_start_retries: 1
  evaluation_retries: 1
  allow_partial_start: true

api:
  base: {api_base}
  key: env:{key_env}

judge:
  model: {judge_model}
  api_base: {api_base}
  api_key: env:{key_env}

models:
  - model: {model}
    api_base: {api_base}
    api_key: env:{key_env}
"""

LEARNED_RECORDS = ("learned_tools_wo_ray.json", "learned_tools.json")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bench-root", required=True, help="e.g. data/benchmark_final")
    ap.add_argument("--out", required=True, help="spec directory to (re)write")
    ap.add_argument("--results", required=True, help="result root for this run")
    ap.add_argument("--model", default="google/gemini-2.5-flash", help="OpenRouter model id")
    ap.add_argument("--judge-model", default="openai/gpt-5-mini", help="OpenRouter model id of the GOAL judge")
    ap.add_argument("--api-base", default="https://openrouter.ai/api/v1")
    ap.add_argument("--key-env", default="OPENROUTER_API_KEY", help="environment variable holding the API key")
    ap.add_argument("--temperature", type=float, default=0.6)
    ap.add_argument("--max-steps", type=int, default=20)
    ap.add_argument("--call-timeout", type=int, default=600, help="seconds per LLM call")
    ap.add_argument("--cases", nargs="*", default=None)
    ap.add_argument("--qts", nargs="*", default=None)
    ap.add_argument("--levels", nargs="*", default=None)
    ap.add_argument("--per-level", type=int, default=0, help="keep the first N episodes of every case/qt/level")
    ap.add_argument("--require-learned", default=None, help="learned perception tier to check every episode against")
    a = ap.parse_args()

    bench = Path(a.bench_root).resolve()
    out = Path(a.out).resolve()
    results = Path(a.results).resolve()
    if not bench.is_dir():
        sys.exit(f"[make_specs] no benchmark tree at {bench} (run scripts/download_data.sh first)")

    picked: list[Path] = []
    taken: dict[Path, int] = {}
    for ep_dir in sorted(bench.glob("*/*/*/*/episodes_av")):
        if not any(ep_dir.glob("*.json")):
            continue
        case, qt, level, _ = ep_dir.parent.relative_to(bench).parts
        if (a.cases and case not in a.cases) or (a.qts and qt not in a.qts) or (a.levels and level not in a.levels):
            continue
        cell = ep_dir.parent.parent
        if a.per_level and taken.get(cell, 0) >= a.per_level:
            continue
        taken[cell] = taken.get(cell, 0) + 1
        picked.append(ep_dir)
    if not picked:
        sys.exit("[make_specs] no episode matches the filters")

    if a.require_learned:
        learned = Path(a.require_learned).resolve()
        def has_record(rel: Path) -> bool:  # <room>__<episode stem>/ or <room>/ (runner._load_cached_tool_image)
            dirs = [learned / rel, *learned.glob(f"{rel}__*")]
            return any((d / r).is_file() for d in dirs for r in LEARNED_RECORDS)

        missing = [p.parent.relative_to(bench) for p in picked if not has_record(p.parent.relative_to(bench))]
        if missing:
            print(f"[make_specs] {len(missing)}/{len(picked)} episodes have no predicted perception record "
                  f"under {learned}, e.g. {missing[0]}", file=sys.stderr)
            sys.exit(2)

    if out.exists():
        shutil.rmtree(out)
    for ep_dir in picked:
        rel = ep_dir.parent.relative_to(bench)  # <case>/<qt>/<level>/<episode>
        spec = out / rel.parent / f"{rel.name}.yml"
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text(SPEC.format(
            episode=rel.name, output_root=results / rel.parent, episode_dir=ep_dir,
            call_timeout=a.call_timeout, temperature=a.temperature, max_steps=a.max_steps,
            api_base=a.api_base, key_env=a.key_env, model=a.model, judge_model=a.judge_model))
    print(f"[make_specs] {len(picked)} specs -> {out}")


if __name__ == "__main__":
    main()

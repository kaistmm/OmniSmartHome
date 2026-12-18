#!/usr/bin/env bash
# Run one evaluation spec under a hard time cap (EPISODE_TIMEOUT seconds).
# An over-long episode exits with status 124 and gets a score -1 "Timeout" record,
# so it counts as wrong in the tally and a restart does not run (and bill) it again.
# Delete that record to make the episode eligible again.
SPEC="$1"
PY="${PYTHON_BIN:-python}"
BUDGET="${EPISODE_TIMEOUT:-2400}"
timeout -k 10 "$BUDGET" "$PY" -m src.cli.parallel_model_evaluation --spec "$SPEC"
rc=$?
if [ "$rc" -eq 124 ]; then
  "$PY" - "$SPEC" "$BUDGET" <<'PY'
import glob, json, os, sys

import yaml

spec_path, budget = sys.argv[1], sys.argv[2]
spec = yaml.safe_load(open(spec_path))
run = spec["run"]
model_name = str((spec.get("models") or [{}])[0].get("model") or "model")
# results are written under the model id with "/" and ":" replaced by "_"
model_dir = os.path.join(str(run["output_root"]), str(run["id"]),
                         model_name.replace("/", "_").replace(":", "_"))
os.makedirs(model_dir, exist_ok=True)
for cfg in sorted(glob.glob(os.path.join(str(spec["episode"]["dir"]), "*.json"))):
    out = os.path.join(model_dir, os.path.basename(cfg))
    if os.path.exists(out):
        continue
    episode = json.load(open(cfg))
    meta = episode.get("meta") or {}
    marker = {
        "seed": meta.get("seed"), "query_type": meta.get("query_type"), "case": meta.get("case"),
        "config_path": cfg, "query": episode.get("query"), "duration": None,
        "evaluation_result": {"score": -1, "error_type": "Timeout", "error_category": "infra",
                              "detail": f"episode exceeded EPISODE_TIMEOUT={budget}s"},
        "tools_invoked": [], "steps": [], "trace_type": "react",
    }
    with open(out, "w", encoding="utf-8") as f:
        json.dump(marker, f, indent=1)
    print(f"[timeout-marker] {out}")
PY
fi
exit "$rc"

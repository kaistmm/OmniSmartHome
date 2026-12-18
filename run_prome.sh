#!/usr/bin/env bash
# ProMe: the same ReAct agent as run_vanilla.sh, plus
#   (1) perception tools (asr, estimate_doa, people_detection, estimate_pointing,
#       estimate_head_pos, match_face, verify_speaker), served from the pre-computed outputs of
#       the learned perception models (DATA_ROOT/tool_cache_final/learned), and
#   (2) the state-conditioned procedural memory: at every step until the target is declared, a
#       frozen (lesson, decision state) -> next-action table adds one [GROUNDING HINT] to the
#       prompt (src/agents/memory/state_policy.py).
#
# Usage: bash run_prome.sh
#   TABLE=grpo | prior               memory/<model>/policy_<TABLE>.json: the prior + one GRPO round
#                                    (default) or the prior alone
#   STATE_POLICY=<json>              any other table (e.g. to run a backbone without its own table)
#   MODEL, DATA_ROOT, PARALLEL, CASES, QTS, LEVELS, PER_LEVEL, JUDGE_MODEL, DEFER_JUDGE, REASONING,
#   SEED, EPISODE_TIMEOUT, RUN: as in run_vanilla.sh (RUN defaults to prome_<TABLE>)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; cd "$HERE"
[[ -f .env ]] && { set -a; source .env; set +a; }
MODEL="${MODEL:-google/gemini-2.5-flash}"
TABLE="${TABLE:-grpo}"

if [[ -n "${STATE_POLICY:-}" ]]; then
  POLICY="$(realpath "$STATE_POLICY")"; RUN="${RUN:-prome_$(basename "$POLICY" .json)}"
else
  POLICY="$HERE/memory/${MODEL##*/}/policy_${TABLE}.json"; RUN="${RUN:-prome_$TABLE}"
fi
if [[ ! -f "$POLICY" ]]; then
  echo "[run] no ProMe table at $POLICY" >&2
  echo "      tables shipped: $(cd memory && ls -d */ | tr -d / | tr '\n' ' ')(TABLE=grpo|prior); set STATE_POLICY=<json> for another backbone" >&2
  exit 1
fi

# --- arm definition -----------------------------------------------------------
export SIMUHOME_GROUND_DECLARE=1          # ground-then-act protocol (declare_target_device)
export SIMUHOME_DISABLE_ORACLE_TOOLS=0    # perception tools visible ...
export SIMUHOME_ALL_ORACLE_TOOLS=1
export SIMUHOME_LEARNED_AUDIO_TOOL=1      # ... and served from the learned (predicted) tier
# procedural memory
export SIMUHOME_STATE_POLICY="$POLICY"
export SIMUHOME_STATE_REGISTRY="$HERE/memory/lesson_registry.json"
export SIMUHOME_STATE_ASSIGNMENTS="$HERE/memory/lesson_assignments.jsonl"
export SIMUHOME_STATE_GREEDY=1            # serve the argmax action of the row
export SIMUHOME_STATE_LIST_HINT=visible
export SIMUHOME_STATE_HINT_V2=1
export SIMUHOME_STATE_MIN_N=3             # rows with fewer visits back off to coarser states
export SIMUHOME_STATE_SEED=0
# An episode without its predicted record would be served by the simulator-side reference
# implementation of the perception tools (ground truth): make_specs.py refuses to run then.
SPEC_EXTRA=(--require-learned "${DATA_ROOT:-$HERE/data}/tool_cache_final/learned")
# -------------------------------------------------------------------------------

echo "[run] ProMe table $POLICY"
source "$HERE/scripts/run_arm.sh"

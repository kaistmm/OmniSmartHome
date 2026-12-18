# Shared body of run_vanilla.sh / run_prome.sh (sourced, not executed).
# Expects: HERE (repository root), RUN (result sub-directory), and the arm's SIMUHOME_* variables
# exported by the caller; SPEC_EXTRA (array) is passed on to scripts/make_specs.py.

MODEL="${MODEL:-google/gemini-2.5-flash}"
MODEL_DIR="${MODEL//[\/:]/_}"
DATA_ROOT="$(cd "${DATA_ROOT:-$HERE/data}" 2>/dev/null && pwd)" \
  || { echo "[run] no data directory (${DATA_ROOT:-$HERE/data}); run scripts/download_data.sh first" >&2; exit 1; }
BENCH="$DATA_ROOT/benchmark_final"
export PYTHON_BIN="${PYTHON_BIN:-python}" EPISODE_TIMEOUT="${EPISODE_TIMEOUT:-2400}"

if [[ -z "${OPENROUTER_API_KEY:-}" ]]; then
  echo "[run] OPENROUTER_API_KEY is not set (export it or put it in .env)" >&2; exit 1
fi
[[ -d "$BENCH" ]] || { echo "[run] $BENCH not found; run scripts/download_data.sh first" >&2; exit 1; }
[[ -d "$DATA_ROOT/tool_cache_final/core" ]] \
  || { echo "[run] $DATA_ROOT/tool_cache_final/core not found; run scripts/download_data.sh first" >&2; exit 1; }

# episode media paths are relative to DATA_ROOT; tool cache = reference images, household roster (+ learned tier)
export SIMUHOME_DATASET_ROOT="$DATA_ROOT"
export SIMUHOME_TOOL_CACHE_ROOT="$DATA_ROOT/tool_cache_final"
export SIMUHOME_LLM_SEED="${SEED:-42}"
# OpenRouter request body "reasoning" (JSON), e.g. REASONING='{"enabled": true}'; unset = provider default
if [[ -n "${REASONING:-}" ]]; then export SIMUHOME_OPENROUTER_REASONING="$REASONING"
else unset SIMUHOME_OPENROUTER_REASONING; fi
# DEFER_JUDGE=1: no judge calls during the run; q1 / infeasible GOAL is reported as pending
if [[ "${DEFER_JUDGE:-0}" == 1 ]]; then export SIMUHOME_DEFER_LLM_JUDGE=1; else unset SIMUHOME_DEFER_LLM_JUDGE; fi

FILTER=()
[[ -n "${CASES:-}" ]] && FILTER+=(--cases $CASES)
[[ -n "${QTS:-}" ]] && FILTER+=(--qts $QTS)
[[ -n "${LEVELS:-}" ]] && FILTER+=(--levels $LEVELS)
[[ -n "${PER_LEVEL:-}" ]] && FILTER+=(--per-level "$PER_LEVEL")

RESULTS="$HERE/results/$RUN/$MODEL_DIR"
SPECS="$HERE/specs/$RUN/$MODEL_DIR"
"$PYTHON_BIN" "$HERE/scripts/make_specs.py" --bench-root "$BENCH" --out "$SPECS" --results "$RESULTS" \
  --model "$MODEL" --judge-model "${JUDGE_MODEL:-openai/gpt-5-mini}" \
  --api-base "${API_BASE:-https://openrouter.ai/api/v1}" ${FILTER[@]+"${FILTER[@]}"} ${SPEC_EXTRA[@]+"${SPEC_EXTRA[@]}"}

echo "[run] $RUN / $MODEL: $(find "$SPECS" -name '*.yml' | wc -l) episodes, ${PARALLEL:-8} in flight -> $RESULTS"
cd "$HERE"
find "$SPECS" -name '*.yml' -print0 | sort -z \
  | xargs -0 -r -P "${PARALLEL:-8}" -n 1 "$HERE/scripts/run_one_spec.sh" || true
"$PYTHON_BIN" "$HERE/scripts/score.py" "$RESULTS"

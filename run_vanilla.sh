#!/usr/bin/env bash
# Vanilla agent (baseline): the ReAct smart-home agent with the base SimuHome tool surface.
# It receives the room image and the audio recording of the spoken request, and has NO
# perception tools and NO memory: it must ground the target device from the raw media itself.
#
# Usage: bash run_vanilla.sh
#   MODEL=google/gemini-2.5-flash   OpenRouter model id (must accept image + audio input)
#   DATA_ROOT=data                  holds benchmark_final/ and tool_cache_final/ (scripts/download_data.sh)
#   PARALLEL=8                      episodes in flight
#   CASES="c2 c3a" QTS="q1 q3" LEVELS="easy hard" PER_LEVEL=2   optional subset
#   JUDGE_MODEL=openai/gpt-5-mini   GOAL judge for q1 / infeasible episodes; DEFER_JUDGE=1 skips it
#   REASONING='{"enabled": true}'   OpenRouter reasoning body (default: provider default)
#   SEED=42  EPISODE_TIMEOUT=2400   RUN=vanilla (result sub-directory)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; cd "$HERE"
[[ -f .env ]] && { set -a; source .env; set +a; }
RUN="${RUN:-vanilla}"

# --- arm definition -----------------------------------------------------------
export SIMUHOME_GROUND_DECLARE=1          # ground-then-act protocol (declare_target_device)
export SIMUHOME_DISABLE_ORACLE_TOOLS=1    # perception tools hidden
unset SIMUHOME_ALL_ORACLE_TOOLS SIMUHOME_LEARNED_AUDIO_TOOL SIMUHOME_STATE_POLICY 2>/dev/null || true
SPEC_EXTRA=()
# -------------------------------------------------------------------------------

source "$HERE/scripts/run_arm.sh"

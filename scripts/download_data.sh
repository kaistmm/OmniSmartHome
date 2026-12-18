#!/usr/bin/env bash
# Download the synthetic benchmark into data/ (or DATA_ROOT) from Google Drive:
#   https://drive.google.com/drive/folders/1VgDksji78LF1RIZvIdaNhLCxJwkq6Isi
#
#   benchmark_final.tar.gz          (8.7 GB)  -> data/benchmark_final/          1,360 episodes
#   tool_cache_final_core.tar.gz    (1.1 GB)  -> data/tool_cache_final/core/    reference images, household roster
#   tool_cache_final_learned.tar.gz (1.7 GB)  -> data/tool_cache_final/learned/ predicted perception outputs
#                                                (needed by run_prome.sh only; pass --with-learned)
#
# Usage: bash scripts/download_data.sh [--with-learned]      KEEP_ARCHIVES=1 keeps the .tar.gz files
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA="${DATA_ROOT:-$HERE/data}"
mkdir -p "$DATA"

FILES=(
  "benchmark_final.tar.gz 1kXFfBmJtj6Lilq8roXdrzPKtvwDPoPUn benchmark_final"
  "tool_cache_final_core.tar.gz 1cbmJ-lOQqvhXfx_tgflQlDB9YrrMG6zL tool_cache_final/core"
)
LEARNED_ID=""   # Google Drive file id of tool_cache_final_learned.tar.gz
if [[ "${1:-}" == "--with-learned" ]]; then
  if [[ -z "$LEARNED_ID" ]]; then
    echo "[download] tool_cache_final_learned.tar.gz has no file id in this script yet; download it from the" >&2
    echo "           folder above into $DATA and re-run, or set LEARNED_ID in $0" >&2
    [[ -f "$DATA/tool_cache_final_learned.tar.gz" ]] || exit 1
  fi
  FILES+=("tool_cache_final_learned.tar.gz ${LEARNED_ID:-local} tool_cache_final/learned")
fi

command -v gdown >/dev/null || { echo "[download] installing gdown"; "${PYTHON_BIN:-python}" -m pip install -q gdown; }

for entry in "${FILES[@]}"; do
  read -r name id target <<< "$entry"
  if [[ -d "$DATA/$target" ]]; then
    echo "[download] $DATA/$target exists, skipping $name"; continue
  fi
  if [[ ! -f "$DATA/$name" ]]; then
    echo "[download] $name"
    gdown "https://drive.google.com/uc?id=$id" -O "$DATA/$name"
  fi
  echo "[download] extracting $name"
  tar -xzf "$DATA/$name" -C "$DATA"
  [[ "${KEEP_ARCHIVES:-0}" == 1 ]] || rm -f "$DATA/$name"
done
echo "[download] done: $(find "$DATA/benchmark_final" -path '*/episodes_av/*.json' | wc -l) episodes under $DATA/benchmark_final"

#!/bin/bash
set -euo pipefail
: "${GUARD:?Set GUARD to host_resource_guard.py}" "${DATA:?Set DATA to the IDX directory}"
bash verify.sh
bash build.sh
python3 "$GUARD" --exec --pool heavy --min-mem-gib 10 --require-gpu-idle --wait-seconds 900 --timeout-seconds 900 -- "${PY:-python3}" -B bench.py "$DATA"
nvidia-smi --query-gpu=name,driver_version,memory.used --format=csv > receipts/post.csv
cat receipts/post.csv
test "$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits)" -lt 50
python3 -I -B check_results.py

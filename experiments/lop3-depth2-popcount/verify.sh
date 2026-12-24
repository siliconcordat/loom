#!/bin/bash
set -euo pipefail
v=verify_lop3_depth2_exact.py
python3 -I -B "$v" > receipts/exact.json
python3 -I -O -B "$v" > receipts/optimized.json
python3 -I -B -W error "$v" > receipts/strict.json
cmp receipts/{exact,optimized}.json
cmp receipts/{exact,strict}.json
sha256sum receipts/{exact,optimized,strict}.json > receipts/modes.txt
cat receipts/modes.txt

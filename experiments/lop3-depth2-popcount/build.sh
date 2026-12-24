#!/bin/bash
set -euo pipefail
nvcc --version > receipts/nvcc.txt
nvcc -arch=sm_86 -O3 -std=c++17 -Xptxas=-v --shared -Xcompiler=-fPIC kernels.cu -o kernels.so 2> receipts/ptxas.txt
cuobjdump --dump-sass kernels.so > receipts/sass.txt
cuobjdump --dump-resource-usage kernels.so > receipts/resources.txt
sed -i 's/[[:blank:]]*$//' receipts/{sass,resources}.txt

# Keeping binary activations packed across layers

This experiment measures the cost of converting bits to floats between GPU layers.
It gives CUDA developers the kernels, exact checks and power readings for an RTX 3080 Laptop GPU.
Keeping the same three-input network packed cut the time for 1,024 images from 78.36 to 31.30 microseconds.

## Verified results

| Test | Result | Measurement |
| --- | --- | --- |
| K1, correct outputs and compiled code | PASS | Zero differences, zero local memory and zero spill bytes |
| K2, faster counts across all sizes | FAIL | Five instructions beat the packed adder at two of five sizes |
| K3, end-to-end latency | FAIL | The two-gate path took 24.37 us against 24.20 us for three gates |
| K4, accuracy comparison and four-bit tests | PASS | Two gates led at equal width. One gate led at equal instruction budget. |

[Criteria](protocol.md) define a strict timing comparison. K4 tests coverage and reports accuracy without an accuracy cutoff. [The full results](STAGE1_VERDICT.json) include every timing group. A gate here means one three-input Boolean instruction. D1, D2 and D3 use one, two and three such instructions per feature.

A [second guarded run](receipts/repeat/STAGE1_VERDICT.json) gave the same four results and identical accuracy scores. D1 took 32.85 us against 77.49 us with conversions. D2 took 25.45 us against 25.23 us for D3. The two builds produced identical instruction and resource listings. The tables below use the first run.

## What changed when the bits stayed packed

| Path | Batch time (us) | Images/J | Mean W |
| --- | ---: | ---: | ---: |
| PyTorch FP16 | 260.79 | 52,960 | 79.78 |
| PyTorch FP32 | 993.22 | 13,113 | 79.76 |
| D1 with float conversions | 78.36 | 214,269 | 79.63 |
| D1 packed | 31.30 | 961,279 | 65.32 |
| D2 packed | 24.37 | 954,731 | 64.53 |
| D3 packed, complete graph | 24.20 | 921,826 | 66.87 |
| D3 packed, same function as D2 | 30.48 | 912,743 | 65.60 |

Only the two D1 rows isolate the conversion cost. The conversion path expands every packed word to 32 floats and packs them again at both hidden boundaries. It models the overhead seen in [PR 13](https://github.com/siliconcordat/loom/pull/13). That experiment used a different workload and batch size.

The first 1,024 Fashion-MNIST test images start in device memory with examples contiguous for each pixel. The packed paths threshold the input once, then map 784 pixels through three layers of 1,024 features. Each feature reads a fixed random group of inputs. D1 takes a majority of three. D2 computes `(a AND b) XOR (c AND d)`. D3 uses all six pair products or repeats D2 for the control.

Each of ten scores sums 104 consecutive votes in groups of four with wraparound. The last class reuses 16 votes from the first class. The head counts four bits at a time and sums the three output planes within each warp. All paths include selection of the largest score.

The dense baselines use PyTorch matrix multiplication with random weights, three ReLU activations and a ten-class linear head. FP16 uses shapes eligible for Tensor Cores in the hidden layers. The run did not trace which cuBLAS instructions executed. FP32 uses the highest precision setting. Inputs start in each path's native type.

These timings compare workloads with the same dimensions. The sparse Boolean layers and dense matrices do different work. The timing networks use fixed wiring or random weights. The trained accuracy experiment below is separate.

All paths replay a CUDA graph. Each wall time is the median of 11 groups in shuffled order. A group averages 101 batches with a device synchronisation after each batch. Timing includes graph dispatch, input packing where needed, all layers, scores and class selection. It excludes graph construction, preprocessing and host transfers. The 0.17 us gap between D2 and D3 is small relative to the spread across groups.

## Counting four bits at a time

One count is the number of ones in four input bits. The packed kernels read four words and write three words per 32 counts. The unpacked kernels read four scalars and write one per count. They start with the same values in their respective formats. Conversion is excluded here.

| Counts | Five gates (us) | Gcounts/s | Gcounts/J | vs adder | vs byte | vs FP16 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2^20 | 1.483 | 706.89 | 10.854 | 0.979x | 10.79x | 20.16x |
| 2^21 | 1.864 | 1,125.08 | 14.024 | 1.002x | 16.51x | 31.34x |
| 2^22 | 3.044 | 1,377.89 | 17.246 | 0.997x | 19.82x | 37.92x |
| 2^23 | 19.124 | 438.64 | 5.538 | 1.006x | 6.22x | 11.99x |
| 2^24 | 42.896 | 391.11 | 4.970 | 0.988x | 5.55x | 10.66x |

Ratios divide the other kernel's latency by the five-gate latency. CUDA events time 31 groups of 256 launches after warmup. Each group reuses the same buffers, so small inputs can benefit from caching. The [machine code](receipts/sass.txt) shows the compiler combined much of the ordinary adder logic.

| Kernel | Registers | LOP3.LUT instructions |
| --- | ---: | ---: |
| Five gates | 24 | 5 |
| Packed adder | 22 | 7 |
| Byte sum | 16 | 0 |
| FP16 sum | 14 | 0 |
| D1 / D2 / D3 hidden | 16 / 16 / 18 | 2 / 3 / 4 |

Each hidden kernel uses one additional lookup for addressing. The [compiler log](receipts/ptxas.txt) and [resource dump](receipts/resources.txt) cover all 12 kernels. The GPU checked every function using 32 words each, one with all nibbles repeated and 31 random words. The CPU also checked 10,000 random quadruples across 32 lanes and caught seven planted faults.

## What the extra input buys

The quality test uses 60,000 training and 10,000 test images. Each feature thresholds a random set of pixels and favours one class. Its table marks patterns more frequent in that class than in the average of the others. D1 learns from the first three pixels. D3 learns from four. D2 takes the closest allowed table by number of changed outputs, breaking ties in a fixed order.

A linear classifier fits the resulting features by least squares with a penalty of 100 on the squared weights. The instruction budget covers the Boolean tables alone, excluding routes, thresholds and classifier. Equal width uses 768 features each. A budget of 1,536 instructions allows 1,536, 768 and 512 features respectively.

| Seed | D1 equal width | D2 | D3 | D1 equal budget | D2 | D3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 17 | 0.8168 | 0.8200 | 0.8190 | 0.8358 | 0.8200 | 0.8070 |
| 29 | 0.8150 | 0.8168 | 0.8146 | 0.8349 | 0.8168 | 0.8029 |
| 43 | 0.8114 | 0.8161 | 0.8161 | 0.8340 | 0.8161 | 0.8069 |
| Mean | 0.8144 | 0.8176 | 0.8166 | 0.8349 | 0.8176 | 0.8056 |

Only 36, 42 and 27 of the 768 four-input tables needed changes. The small accuracy difference between D2 and D3 at equal width comes from three seeds.

The four-bit test asks how many of the 16 inputs a single feature can classify correctly. A bent function has the same absolute correlation with every parity pattern. D1 cannot represent any of the 896 bent functions. D2 covers 864. The remaining 32 have every pair product, with optional linear terms and a constant. D3 covers all 896.

| Target | D1 | D2 | D3 |
| --- | ---: | ---: | ---: |
| At least two ones | 13 | 15 | 16 |
| Strict majority | 13 | 15 | 16 |
| XOR of two disjoint pair products | 12 | 16 | 16 |
| XOR of all six pair products | 12 | 14 | 16 |

## Power and memory

[The NVML samples](receipts/nvml.json) give elapsed nanoseconds, board power in milliwatts and used bytes. Each path warms up for at least 1.1 seconds before at least 1.5 seconds of sustained replay. The harness integrates adjacent readings using the trapezoid rule. Sampling occurs between groups at intervals of at least 20 ms. The slowest path has eight samples.

Energy includes idle board power. It uses groups of 64 batches for inference and 512 launches for counts. This measures sustained work per joule separately from synchronised latency. Sampled device memory peaked at 1.86 GiB. PyTorch allocated zero bytes at exit and [nvidia-smi reported 2 MiB](receipts/post.csv) after exit.

## How the instructions work

One register holds the same bit from 32 examples. NVIDIA's [PTX instruction reference](https://docs.nvidia.com/cuda/parallel-thread-execution/#logic-and-shift-instructions-lop3) defines a three-input lookup table with eight bits. At each position the instruction selects bit `4a + 2b + c`. The input patterns `f0, cc, aa` therefore return the instruction's own table byte.

With four inputs, a first lookup can compress three bits to one. A second lookup sees this bit, one shared input and the fourth input. For each fixed value of the shared input, list the output pairs obtained by toggling the fourth input. One bit can identify at most two different pairs. Conversely, if there are at most two, use that bit to label them and the second lookup to select the answer.

The verifier checks this condition against direct enumeration of both table bytes for all 12 choices of shared and fourth inputs. It regenerates the decomposition table in memory and hashes the sorted witnesses.

Of 65,536 functions, 35,192 fit in two lookups, including 942 that fit in one. That leaves 34,250 requiring two. Three suffice for all functions by evaluating both values of the fourth input and selecting one result.

A four-bit population count gives a number from zero to four. Its three output bits share two intermediate tables. In order from low to high input bit, the calculation is

```text
h   = lut(b, c, d, 0x17)
t   = lut(b, c, d, 0x66)
low = lut(a, b, t, 0x96)
mid = lut(a, h, low, 0x63)
hi  = lut(a, h, low, 0x10)
```

The two helper tables are `0x033f` and `0x0ff0` across the 16 inputs. Each output depends on all four inputs, so a four-instruction solution would have to start with its only helper. For each possible first helper, the verifier repeatedly adds every output obtainable from three available signals. No helper reaches all three. Five is the minimum in this model. Instruction count alone says little about elapsed time.

## Reproduce

Run in this directory. Python 3.10 or later suffices for the CPU checks. The first two commands check the committed files. The third regenerates the integer results in three isolated modes, including optimised Python and warnings as errors.

```bash
sha256sum -c SHA256SUMS
python3 -I -B check_results.py
bash verify.sh
```

The hardware run overwrites the measurements. Use a fresh checkout with a single idle sm_86 GPU, CUDA, NVML, PyTorch and NumPy. Supply the external host guard and the directory containing the four original compressed Fashion-MNIST IDX files. The run uses no downloads. The installed versions and dataset hashes are in the verdict and compiler log.

```bash
export GUARD=/path/to/host_resource_guard.py
export DATA=/path/to/fashion_mnist
export PY=python3
bash run.sh
python3 -I -B check_results.py
```

The guard requires an idle GPU and 10 GiB of available host memory. Both the wait and execution limits are 900 seconds. The compiler targets sm_86 with optimisation level 3. The build saves the instruction listing and resource use from cuobjdump, trimming trailing spaces. The repository contains no binaries, learned weights or images.

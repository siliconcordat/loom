# Bit-native LOP3 kernel bridge for A_16 packed weights, measured on an RTX 3080

## What this is

This folder holds a GPU study with one question: if quantized weights are
already stored as packed bits, can a kernel read them directly, with no
unpacking step, and beat a standard FP16 pipeline?

It contains two scripts, the full benchmark verdict, per-seed training results,
raw power telemetry, and a checksum manifest. All numbers were measured live on
a single RTX 3080 Laptop GPU (sm_86). No model weights or datasets are included.

## Headline result: the kernel wins, the conversion wall eats the win

The kernel that reads packed A_16 bits and routes them through LOP3
(bitwise logic-unit) instructions is genuinely fast:

| measurement | this kernel | FP16 reference |
|---|---|---|
| register spill | 0 bytes (0 STL/LDL, both widths) | n/a |
| A_16 to LOP3 bridge, 65,536 blocks | 3.36 us, bit-exact 65,536/65,536 | n/a |
| A_16 to LOP3 bridge, 262,144 blocks | 6.15 us (42,631 Mblocks/s) | n/a |
| kernel only, 262,144 images | 163.12 us | 1,982.95 us end-to-end (12.16x) |
| pack cost charged, end-to-end | 2,160.77 us | 1,982.95 us |

The honest reading: kernel-only latency is 12.16x better than the FP16
end-to-end number, but once the cost of packing float weights into bits is
charged, the end-to-end wall is 2,160.77 us against 1,982.95 us for FP16.
The speed gate fails at every batch size. The kernel win is real, but it only
pays off when the producer upstream already emits bit-packed weights, which is
why bit-native quantized domains (A_16 style) are required rather than optional.

## Fashion-MNIST, three seeds

Test accuracy of a small net trained on raw truth tables (raw_tt), on WHT_3
(Walsh-Hadamard transform of order 3) features, and on an even-parity A_16
projection (even_a16), against an FP16 reference:

| seed | raw_tt | wht3 | even_a16 | fp16 |
|---|---|---|---|---|
| 42 | 0.8527 | 0.8563 | 0.8535 | 0.8791 |
| 43 | 0.8564 | 0.8573 | 0.8522 | 0.8796 |
| 44 | 0.8605 | 0.8626 | 0.8541 | 0.8795 |
| mean | 0.8565 | 0.8587 | 0.8533 | 0.8794 |

wht3 wins on all three seeds against both bit-native baselines. Two gates
still fail, reported honestly: the two-dataset training gate (on a synthetic
Boolean mix wht3 scores 0.4033 against raw_tt 0.4049 and even_a16 0.4096), and
the end-to-end speed gate above. The WHT_3 parity wall itself holds: 0
recovered errors where the raw table has 4 dead-corner errors.

## Bait-proof deficit-credit router

A speculative-decoding router that tracks an exact integer deficit instead of
a consecutive-rejection streak. Exact rational verification shows every
bait-and-switch cycle has non-positive net deficit, locking worst-case
slowdown to 37/36 (about +2.78 percent) at R=8 and 69/68 (about +1.47 percent)
at R=16, against 7/5 for a naive streak-reset counter and 7/4 uncapped. That
is a 14.4x overhead cut versus the naive counter and 27x versus uncapped.

## Power telemetry (NVML)

| run | avg power | energy | peak VRAM | exit allocated |
|---|---|---|---|---|
| training (width 64) | 71.16 W | 7.75 Wh | 1,509 MiB | 0 bytes |
| sustained inference | 79.88 W over 18.90 s | 0.703 uJ/image (1.422 M images/J) | 1,055 MiB | 0 bytes |

Raw per-sample traces are in `traces/` as [seconds, watts, MiB] triples.

## Reproduce

CPU-only exact-rational verification (no GPU needed), three isolated modes,
byte-identical stdout SHA-256 `5a0c80372d94a2a7165c5e2944b5eefa7a664a8ae02a9d8e23989b262dd2d27f`:

```
CUDA_VISIBLE_DEVICES="" python3 -I -B verify_wht3_and_drought_router.py
CUDA_VISIBLE_DEVICES="" python3 -I -O -B verify_wht3_and_drought_router.py
CUDA_VISIBLE_DEVICES="" python3 -I -B -W error verify_wht3_and_drought_router.py
```

Integrity check:

```
sha256sum -c SHA256SUMS
```

## Files

- `verify_wht3_and_drought_router.py`: exact rational verifier for the WHT_3
  basis, the parity wall, the A_16 bridge math, and the deficit-credit router.
- `gpu_bench_lop3_wht3_packed.py`: live RTX 3080 benchmark harness (CUDA).
- `STAGE1_VERDICT_2B.json`: full benchmark verdict with kernel audit, latency
  tables, bridge correctness, and telemetry summary.
- `results/seed_42.json`, `results/seed_43.json`, `results/seed_44.json`:
  per-seed training records.
- `traces/`: raw NVML power and memory samples.
- `SHA256SUMS`: checksums for every file above.

# Cayley-432 fabric evaluation: final report

## VERDICT: NO_PROMOTION (both hardware arms, pre-registered gate §11)

Matched budget = 3 TX + 3 RX lanes, 6 wire pairs/node; 6 matched baselines
(kautz_gen, circulant, random_regular, undirected_cubic, undirected_cubic_rand
plus the cayley candidate).

- chiplet: 1/5 gate workloads won (moe_uniform comm energy -10.08% vs best
  matched baseline) but p99 tail regression up to +3481% (tp) against the
  <= +5% allowed gate => FAIL.

- rack: 0/5 workloads won; p99 regression up to +1152% => FAIL.

- Routing certificates PASS both arms (CDG acyclic 22/22 combinations;
  1-arc-fault reroute re-certified acyclic with full reachability, fault_ok
  x10). PROMOTE requires every arm to pass => NO_PROMOTION. Honest negative
  result, recorded as a first-class deliverable.

## Structural bottleneck (isolated)

1. p99 tail: Cayley's non-local arcs + up*/down* paths congest under bursty
   TP/CP; tp p99 315333 ns (chiplet) vs 8806 ns undirected_cubic (jump-1 arcs
   ID-local; TP/CP groups are consecutive IDs, pre-registered co-location,
   kept per Addendum C). Wire-length honesty.

2. Wire/cable energy on ID-local traffic: tp comm energy -120.94% (chiplet) /
   -225.48% (rack) vs best baseline; rack arm loses everywhere (cable
   0.4 pJ/bit/m dominates).

3. What Cayley DOES win: measured saturation 0.0422 GB/s/node (chiplet), best    matched directed baseline (kautz 0.0275, circulant 0.0203, random 0.0365);    analytical bound 4.45 vs kautz 2.99 GB/s. moe_uniform energy -10.08%    (chiplet). Exact MoE AllToAll peak arc bytes vs Kautz: uniform -38.4%,    Zipf -16.0%, hot -15.4%.

The congestion win survives skew but shrinks    ~2.5x and does not survive p99/wire accounting.

## Exact witness certificates (independently reproduced, exact Fraction)

- Cayley-432: peak arc load 1551/2 = 775.5, mean 2134/3, mean hops
  2134/431 = 4.951276, D = 6, BFS layers [1, 3, 9, 26, 75, 173, 145],
  0 reciprocal pairs, vertex-transitive.

- Generalized Kautz-432: peak 2303/2 = 1151.5, mean 115015/162, mean hops
  115015/23274 = 4.941781 (strictly lower mean hops than Cayley-432), D = 6,
  8 reciprocal pairs.

- Equal-split peak reduction: -32.65% (exact -16/49), peak congestion only,
  NOT mean hops. Greedy min-congestion routing: 803 vs 1207 (-33.5%), the
  advantage survives load-aware routing.

- Edge connectivity lambda = 3 for both (two independent Edmonds-Karp
  implementations), kappa_upper = 3, 1-node / 1-arc fault worst diameter 7
  (all pairs reachable), bisection width bounds [63, 272].

## Controls (contract §11)

- compute_bound_control: |dE2E| = 0.0% across all 10 topologies and both
  arms => PASS (anti-hallucination). Energy delta 2438% recorded
  informational (real physics of the trace's 432 small messages; Addendum E
  aligns the flag to the §11 E2E criterion).
- permuted_control (comm-dominant): makespan 9.1 us (torus3d) to 771 us
  (circulant) chiplet; Cayley 381 us mid-pack. Placement sensitivity
  confirmed.

## Findings log (all closed; each independently reproduced before ruling)

F1 max-flow residual bug (blocking), fixed and verified against
counterexamples. F2 regular != VT, fixed. F3 kautz self-loop degree drop,
fixed (raises).

F7 disconnected undirected_cubic a=3, gcd(3,432)=3 gives 3 components
(found during audit, blocking), fixed (a=1 + gcd/connectivity assertion).
F5 VC charging, fixed (max(observed, certified min_vcs)). F8 alltoall LB
diagonal bytes, fixed (off-diagonal only). E1 M<n zero-byte messages,
fixed (raises).

Self-found pre-freeze: tuple identity-vs-equality missed-wakeup (false
deadlock at scale), per-VC serializer bandwidth leak (VCs now share one
per-arc serializer), utilization window, src==dst payload accounting.
Rulings recorded as Addenda A to E in INTERFACE_CONTRACT.md.

## Verification battery (re-run independently after final re-seal)

- sha256sum -c SHA256SUMS.txt: 12/12 OK

- verify_fabric.py --full --strict: 269 checks, 0 failures, 0 warnings
  (zero shared code)

- mutate_fabric.py: 61 mutants, 61 killed, 0 survivors, 0 misattributed

- run_r4.py --check: OK (3x byte-identical parity under -I -B, -I -O -B,
  -I -B -W error; battery SHA-256
  aa81def5b926feff83f02457202ba07fbdbdad9bbc89c861bd58a7cb6eb5b589;
  6 CLI exit-2 probes; AST lint; tamper-tested)

- Hygiene: 0 __pycache__, 0 absolute paths, 0 bare asserts, 0 internal IDs
  or model names.

- 49-run stress battery: 100% delivery, 0 false deadlocks, util <= 1,
  byte-identical determinism; true-deadlock injection still detected.

## SHA-256 (post re-seal; first 16 hex, full digests in SHA256SUMS.txt)

```
INTERFACE_CONTRACT.md      2fce3aeda3b23636
ADVERSARIAL_FINDINGS.md    69d9430ac4c5dcee
cayley_fabric/__init__.py  4d5640193d2c8333
cayley_fabric/simulator.py abab55879e700109
cayley_fabric/topologies.py 925156cc3e46a393
cayley_fabric/math_certs.py 4753348731cf7d9d
cayley_fabric/routing.py   4882a4160cf12c91
cayley_fabric/collectives.py a02a482dbf5d0d99
cayley_fabric/workloads.py b996cc5f4cc4203d
cayley_fabric/verify_fabric.py 1ed33564fde6cff9
cayley_fabric/mutate_fabric.py 7cc9cccab0eb0efb
cayley_fabric/run_r4.py    03899ec3d3b47e98
RESULTS.json               97f69fed11220525
math_cert_results.json     d922bf56aea02fa1
collective_sched_certs.json 44e0abf2fb709f9e
SHA256SUMS.txt             852e03665cb8dfff
R4_RECEIPT.json            a777397237e21e1a
```

## Notes

- RESULTS.json was produced by a checkpointed driver mirroring run_benchmark
  exactly via the sealed public API (long background processes were
  repeatedly killed in the build environment); parameters identical to the
  canonical call (Addendum E). Canonical CLI:
  `python3 -m cayley_fabric.simulator`.

- The negative result is first-class: Cayley's exact congestion advantage
  (-32.65% equal-split peak; survives skew and load-aware routing) does NOT
  convert to a matched-budget E2E or energy win once wire length, placement
  locality, and p99 tail latency are enforced.

- Companion pure-math certificate bundle (standalone exact-Fraction
  verifier, mutation suite and R4 harness for the graph certificates):
  `studies/cayley-432-congestion-certs/` in Foundation-0/math0.

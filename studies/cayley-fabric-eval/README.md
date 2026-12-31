# Cayley-432 fabric hardware evaluation

This study evaluates whether a low-radix Cayley interconnect (432 nodes, out-degree 3, diameter 6) reduces ML communication energy or time at a fixed hardware budget, against six budget-matched baseline fabrics.

It ships a complete self-contained package: graph constructors, exact rational congestion certificates, deterministic routing and collective schedules, workload traces, a flit-level discrete-event simulator, an independent zero-shared-code verifier, an in-memory mutation suite, and a sealing harness. The verdict is NO_PROMOTION on both hardware arms.

The negative result is the deliverable, recorded with the same weight as a positive one.

## Verdict

At a matched budget of 3 TX + 3 RX lanes (6 wire pairs per node), against
kautz_gen, circulant, random_regular, undirected_cubic and
undirected_cubic_rand baselines:

- Chiplet arm: 1 of 5 gate workloads won (moe_uniform communication energy
  -10.08% vs the best matched baseline), but the p99 tail latency regressed
  up to +3481% (tp workload) against the pre-registered <= +5% gate. FAIL.

- Rack arm: 0 of 5 workloads won; p99 regressed up to +1152% and cable
  energy (0.4 pJ/bit/m) dominated ID-local TP/CP traffic. FAIL.

- Routing certificates passed on both arms (channel dependency graph
  acyclic in 22/22 combinations; 1-arc-fault reroute re-certified acyclic
  with full reachability in 10/10 fault cases).

- The exact congestion advantage is real but does not convert: equal-split
  peak arc load 1551/2 vs Kautz 2303/2 (exactly -16/49, -32.65%), yet mean
  hops are strictly lower on Kautz (115015/23274 vs 2134/431) and the win
  does not survive wire-length and p99 tail accounting.

## Reproduce

Python 3.14.8, standard library only, no network. Run from this directory:

```sh
sha256sum -c SHA256SUMS.txt
python3 -I -B cayley_fabric/run_r4.py --check
python3 -I -B cayley_fabric/verify_fabric.py --full --strict
PYTHONDONTWRITEBYTECODE=1 python3 -B -m cayley_fabric.mutate_fabric
```

`run_r4.py --check` re-runs the whole battery three times under the locked
interpreter flags (-I -B, -I -O -B, -I -B -W error), requires byte-identical
output, re-verifies every sealed hash, probes CLI exit codes and runs the
AST hygiene lint. Expected results: 12/12 hashes OK, 269 verifier checks
with 0 failures, 61/61 mutants killed with 0 survivors, 0 `__pycache__`.

## Files

- `cayley_fabric/`: the package. `topologies.py` holds the graph
  constructors and loaders for the 20 pinned witnesses in
  `sources/interconnects/`.

- `math_certs.py` holds the exact int/Fraction certificates.
  `routing.py` holds routing tables and the CDG certifier.
  `collectives.py` holds collective schedules with exact bounds.

- `workloads.py` holds the deterministic traces. `simulator.py` holds the
  chiplet and rack hardware models. `verify_fabric.py` is the independent
  verifier. `mutate_fabric.py` is the mutation suite. `run_r4.py` is the
  sealing harness.

- `INTERFACE_CONTRACT.md`: locked interfaces, hardware parameters, the
  pre-registered promotion gate and the audit rulings (Addenda A to E).

- `ADVERSARIAL_FINDINGS.md`: the adversarial audit, all findings closed.

- `REPORT.md`: final report with the verdict, exact numbers and hashes.

- `RESULTS.json`, `math_cert_results.json`, `collective_sched_certs.json`:
  measured results, exact certificate values, collective schedule
  certificates.

- `R4_RECEIPT.json`, `SHA256SUMS.txt`: sealed verification receipt and hash
  manifest.

## Controls

The compute-bound control shows |dE2E| = 0.0% across all 10 topologies and
both arms (anti-hallucination check, PASS). The permuted control confirms
placement sensitivity: chiplet makespan swings from 9.1 us (torus3d) to
771 us (circulant), with Cayley at 381 us mid-pack.

A standalone pure-math certificate bundle for the graph certificates
(exact-Fraction verifier, mutation suite, R4 harness) lives in
Foundation-0/math0 at `studies/cayley-432-congestion-certs/`.

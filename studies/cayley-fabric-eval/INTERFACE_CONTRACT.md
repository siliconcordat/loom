# INTERFACE_CONTRACT.md: Cayley-432 fabric evaluation

Status: **LOCKED**. All modules code against these interfaces. One shared
package `cayley_fabric/` at the study root; no per-repo copies of any module.

## 0. Hard rules (all modules)

- Pure Python 3 stdlib ONLY. No numpy/scipy/torch, no network, no subprocess in runtime libs.

- Run everything with `PYTHONDONTWRITEBYTECODE=1`; deliverables must leave zero `__pycache__`.

- Exact combinatorial certificates (`math_certs.py`, bounds in `collectives.py`): `int` /
  `fractions.Fraction` ONLY: zero floats anywhere in exact paths.

- Queueing/latency/energy models (`simulator.py`) may use floats but must be deterministic:
  no wall-clock, no unseeded randomness. Any randomness = local LCG or `random.Random(fixed_seed)`
  with the seed recorded in outputs.

- Hygiene: zero bare `assert` (use explicit `raise`), zero absolute/home-directory
  paths in code, zero internal IDs / model names in deliverables. CLI tools exit 2 on usage errors.

- Every deliverable file is sealed by SHA-256 in `SHA256SUMS.txt`; `run_r4.py --check`
  re-verifies every sealed hash on disk and re-runs the full battery.

## 1. File inventory

| File | Content |
|---|---|
| `INTERFACE_CONTRACT.md` | this contract (locked) |
| `cayley_fabric/__init__.py` | version, shared constants, schema helpers |
| `cayley_fabric/simulator.py` | discrete-event sim + chiplet/rack HW models + benchmark runner → `RESULTS.json` |
| `cayley_fabric/topologies.py` | graph constructors/loaders (interface §3) |
| `cayley_fabric/math_certs.py` | exact certificates (interface §4) |
| `cayley_fabric/routing.py` | routing tables, CDG certifier, fault reroute (§5) |
| `cayley_fabric/collectives.py` | collective schedules + exact bounds (§6) |
| `cayley_fabric/workloads.py` | deterministic trace generators (§7) |
| `cayley_fabric/verify_fabric.py` | zero-shared-code independent verifier |
| `cayley_fabric/mutate_fabric.py` | in-memory mutation suite, ≥50 mutants, 0 survivors |
| `cayley_fabric/run_r4.py` | `--write`/`--check` R4 harness, `SHA256SUMS.txt`, `R4_RECEIPT.json` |
| `REPORT.md`, `RESULTS.json`, `SHA256SUMS.txt` | final report, results, hash manifest |

## 2. Source data (read-only inputs)

- `sources/interconnects/*.json`: 20 graph witnesses. Schema: keys `construction, S, adj, aut,   n, d, D, g, undirected, layers, mean, port_totals, arc_min, arc_max, expansion_lower,   bisection_lower` (+`sturm` on some `u_*`). `adj[u]` = list of out-neighbors of `u` (directed   arcs).

`d_*` = directed (out-degree `d`), `u_*` = undirected (degree `d`, each edge = 2 arcs).   The witnesses originate from the public degree-diameter study in Foundation-0/math0.

- Pinned witness `d_3_6.json`: AGL(2,3) Cayley, n=432, out-degree 3, diameter 6,
  layers [1,3,9,26,75,173,145], mean distance 2134/431, **zero reciprocal arcs**
  (6 distinct physical neighbors = 6 unidirectional links, NOT 3 full-duplex cables).
  SHA-256 `565a4317a028102b2d608aba5ada544b2a2f57ea461c0119b6036c8d2a0088de`.

- Generalized Kautz comparator (construct in code): `x -> (-3x - i) mod 432`, i ∈ {1,2,3};
  n=432, out-degree 3, diameter 6, 8 reciprocal pairs.

### Replicated ground truth (independently reproduced, exact Fraction arithmetic,
equal-split-over-all-shortest-paths unit traffic per ordered distinct pair):

| Graph | mean hops | mean arc load | peak arc load |
|---|---|---|---|
| Cayley AGL(2,3) 432 | 2134/431 = 4.951276 | 2134/3 = 711.3333 | 1551/2 = **775.5** |
| gen. Kautz 432 | 115015/23274 = 4.941781 | 115015/162 = 709.9691 | 2303/2 = **1151.5** |

Cayley peak-load reduction vs Kautz = **-32.65%** under this routing rule only (NOT lower mean
hops, NOT measured throughput). These exact Fractions must be reproduced from
`topologies.py` constructors by any independent verifier; any deviation is a blocking
adversarial finding.

## 3. `topologies.py` interface

```python
class Topology:
    name: str; n: int; directed: bool
    out_adj: list[list[int]]          # out_adj[u] = sorted out-neighbors
    in_adj:  list[list[int]]
    arcs:    list[tuple[int,int]]     # all directed arcs, sorted
    link_groups: list[tuple[int,...]] # groups of arc indices sharing ONE physical cable
    meta: dict                        # construction, source file, degree, diameter, ...

def load_interconnect(path: str) -> Topology            # reads sources/interconnects/*.json
def cayley_agl23() -> Topology                          # 432 witness from d_3_6.json
def kautz_generalized(n: int, d: int) -> Topology       # x -> (-d*x - i) mod n, i=1..d
def torus(dims: tuple[int,...]) -> Topology             # bidirectional dims; opposite arcs
                                                       # grouped in link_groups (full-duplex)
def mesh(dims: tuple[int,...]) -> Topology
def circulant(n: int, jumps: tuple[int,...]) -> Topology # Z_n directed circulant
def random_regular(n: int, d: int, seed: int) -> Topology # deterministic seeded
def baseline_suite(n: int = 432) -> dict[str, Topology]  # matched-N baselines:
    # cayley_agl23, kautz_generalized(432,3), torus((6,8,9)), mesh variants,
    # circulant, random_regular(432,3,seed=...): all with EXACTLY 3 TX + 3 RX lanes/node
```

**Link-group / duplex accounting (mandatory, fairness-critical):**

- Cayley/Kautz/circulant/random directed: every arc is its own `link_groups` singleton
  (unidirectional cable). Cayley-432: 6 groups/node, 3 TX + 3 RX lanes.

- Torus/mesh (bidimensional links): each opposite arc pair `(u,v),(v,u)` shares one group
  (full-duplex cable = 2 wire pairs). Torus-3D: 3 groups/node, 3 TX + 3 RX lanes, 6 wire pairs.

- `meta["tx_lanes"]`, `meta["rx_lanes"]`, `meta["wire_pairs"]`, `meta["cable_groups"]` per node
  must be filled by every constructor; the simulator charges budget from these, never from
  raw arc counts.

## 4. `math_certs.py` interface: exact int/Fraction only

```python
def all_pairs_bfs(t: Topology) -> dict        # diameter:int, mean_distance:Fraction,
                                              # layers:list[int], vertex_transitive:bool
def equal_split_arc_load(t: Topology) -> dict  # peak/mean/min:Gini as Fraction; MUST
                                              # reproduce 775.5 vs 1151.5 table above
def arc_connectivity(t: Topology) -> int       # exact max-flow (Edmonds-Karp, unit caps)
def vertex_connectivity_bound(t: Topology) -> dict
def fault_survival(t: Topology, node_faults=(), arc_faults=()) -> dict
                                              # reachable ordered pairs, worst diameter
def bisection_bounds(t: Topology) -> dict      # exact lower + upper (Fraction/int)
def pareto_sweep(paths: list[str]) -> list[dict] # per-JSON: n, d, D, mean, peak load
```

## 5. `routing.py` interface

```python
class RoutingTable:
    def path(self, src: int, dst: int, faults: frozenset = frozenset()) -> list[int]
    def vc_of_hop(self, hop_index: int, path_len: int) -> int
def build_routing(t: Topology, policy: str) -> RoutingTable
    # policies: "minhop_vc" (vc=hop index), "up_down" (spanning-tree up*/down*),
    #           "dim_order" (XY/XYZ, torus/mesh only)
def certify_cdg_acyclic(t: Topology, table: RoutingTable) -> dict
    # builds full (arc,vc)->(next_arc,next_vc) channel dependency graph, Kahn topological
    # sort; returns {"acyclic": bool, "min_vcs": int, "witness_cycle": None | list}
def reroute_single_fault(t: Topology, table: RoutingTable, failed_arc: tuple[int,int]) -> RoutingTable
    # must preserve CDG acyclicity; report worst hop inflation + peak congestion
```

## 6. `collectives.py` interface

Each function returns `(messages, bounds)` where `messages` conforms to the trace schema (§7)
and `bounds` holds exact theoretical lower bounds for simulator cross-check:

```python
def allreduce(t, table, nbytes_per_node: int, algo: str) -> tuple[list[dict], dict]
    # algo in {"ring","tree","halving_doubling","cayley_multitree","shortest_path"}
def reduce_scatter(t, table, nbytes_per_node: int) -> tuple[list[dict], dict]
def allgather(t, table, nbytes_per_node: int) -> tuple[list[dict], dict]
def alltoall(t, table, traffic: list[list[int]]) -> tuple[list[dict], dict]
    # traffic[src][dst] = bytes; uniform AND Zipf/hot-expert skew matrices
# bounds dict keys (exact Fraction/int): min_hops, min_steps, peak_arc_bytes_lb,
# injection_bw_lb, total_bytes (must equal payload accounting exactly)
```

## 7. Trace schema (`workloads.py` → `simulator.py`): `cayley-fabric-trace/1`

```json
{"schema": "cayley-fabric-trace/1",
 "workload": "tp|cp|moe_uniform|moe_zipf|dp_es|compute_bound_control|permuted_control",
 "n": 432, "hw_arm": "chiplet|rack",
 "messages": [{"id": int, "src": int, "dst": int, "bytes": int,
               "ready_ns": int, "dep": int|null}],
 "compute_windows_ns": [[start_ns, end_ns], ...]}
```
- `dep` = id of a message that must fully complete before this message's `ready_ns` counts.

- Workloads (N=432 AND one smaller scale, e.g. N=36/72/108/168 from the JSON family):
  TP (small/medium AllReduce/RS+AG in low-latency subgroups), CP (ring/AllGather KV exchange),
  MoE AllToAll (uniform AND Zipf hot-expert), DP/ES (bulk AllReduce overlapped with backward
  compute),

  plus negative controls: `compute_bound_control` (0% comm; simulator must show
  |ΔE2E| < 1%) and `permuted_control` (deterministic node-mapping permutation).
- Same total application bytes and same mathematical work across topologies: mandatory.

## 8. `simulator.py` interface

```python
class HWModel:  # frozen dataclass; two instances: CHIPLET, RACK (parameters in §9)
def simulate(t: Topology, table: RoutingTable, trace: dict, hw: HWModel,
             placement: dict) -> dict
    # deterministic finite-queue discrete-event flit simulator:
    # per-(arc,vc) finite buffers, credit flow control, flit serialization,
    # event tie-break by (time_ns, seq); returns SimResult dict (schema §10)
def placement_row_major(t) / placement_permutation(t, seed) -> dict  # node->grid pos
def run_benchmark(suite: dict[str, Topology], traces: list[dict], out="RESULTS.json") -> dict
```

Simulator MUST: never produce negative latency; conserve bytes exactly; report per-arc
utilization, per-message completion, p50/p99, makespan, and energy broken down by
serdes_tx / serdes_rx / wire / router / buffer-leakage; cross-check collective makespans
against `collectives.py` exact lower bounds (report ratio).

## 9. Matched-budget hardware parameters (LOCKED: do not tune per topology)

Budget vector per node: `(tx_lanes, rx_lanes, wire_pairs, cable_groups)`. Matched comparison
= equal `n`, equal TX lanes, equal RX lanes, equal wire_pairs. `cable_groups` (connector /
cable-sheath count) is NOT equalized; it is charged honestly in area/energy (this is where
6-unidirectional-vs-3-full-duplex fairness is enforced and reported).

**CHIPLET arm** (on-package die-to-die): lane 8 GB/s/dir; serdes 2.0 pJ/bit TX + 1.2 pJ/bit RX;
wire 0.05 pJ/bit/mm; router hop pipeline 20 ns; flit 64 B (header 8 B); VC buffer 4 KiB,
0.02 mm²/VC; grid pitch 2.0 mm; wire length = Manhattan distance × pitch.

**RACK arm** (rack switch, cabled): lane 4 GB/s/dir; serdes 7.0 pJ/bit TX + 5.0 pJ/bit RX;
cable 0.4 pJ/bit/m; hop pipeline 120 ns; flit 64 B (header 8 B); VC buffer 16 KiB;
rack pitch 0.5 m/slot + 0.5 m slack per cable; cable length = Manhattan × pitch + slack.

Placement: deterministic row-major node→grid by default; `permuted_control` uses a seeded
permutation. Torus/mesh additionally get dimension-order (locality) placement; Cayley/Kautz
get row-major (their arcs are non-local); wire-length honesty is part of the gate.

VC overhead: simulator charges buffer area + leakage per VC actually used by the routing
table's `min_vcs` from `certify_cdg_acyclic`; VC count differences must cost real budget.

## 10. `RESULTS.json` schema (simulator output)

```json
{"schema": "cayley-fabric-results/1",
 "arms": {"chiplet": {...}, "rack": {...}},
 "per_arm": {"topology": {"workload": {"e2e_step_ns": float, "comm_energy_pj": float,
   "p50_ns": float, "p99_ns": float, "makespan_ns": float, "saturation_throughput_gbps": float,
   "energy_breakdown_pj": {...}, "arc_util_max": float, "lb_ratio": float}}},
 "controls": {"compute_bound_max_abs_delta_pct": float, "permuted": {...}},
 "gate": {"verdict": "PROMOTE|NO_PROMOTION", "criteria": {...}, "bottleneck": "..."}}
```

## 11. Pre-registered promotion gate (HONEST: no tuning after seeing results)

**PROMOTE** iff ALL hold, per hardware arm, at matched budget (§9):

1. ≥10% reduction in modeled communication energy **OR** E2E step time on ≥2 of
   {TP, CP, MoE AllToAll, DP/ES} vs the best matched baseline;

2. p99 tail latency regression ≤ +5% vs best matched baseline on those workloads;

3. `certify_cdg_acyclic` passes for the chosen routing at its stated VC count;

4. 1-arc-fault AND 1-node-fault survival verified (full reachability + deadlock-free reroute).

Otherwise **NO_PROMOTION**, and the report must isolate the exact structural bottleneck
(e.g. wire length, VC overhead, unidirectional-vs-duplex port fairness, MoE hot-expert skew,
compute overlap eating comm gains). Negative results are first-class deliverables.
Controls: `compute_bound_control` must show |ΔE2E| < 1% (anti-hallucination check).

## 12. Verification battery

- `sha256sum -c SHA256SUMS.txt`: every sealed deliverable hash matches on disk.

- `python3 -I -B -m cayley_fabric.verify_fabric --full --strict`: 269 independent
  zero-shared-code checks, 0 failures, 0 warnings (quick mode: 203 checks).

- `python3 -I -B -m cayley_fabric.mutate_fabric`: 61 in-memory mutants, all killed,
  0 survivors, 0 misattributed.

- `python3 -I -B -m cayley_fabric.run_r4 --check`: re-runs the battery 3x under
  `-I -B`, `-I -O -B`, `-I -B -W error`, requires byte-identical output, re-verifies
  every sealed hash, probes CLI exit-2 behavior (6 cases) and runs the AST hygiene lint
  (zero bare asserts, zero absolute-path literals, zero floats in exact modules).

- Zero `__pycache__` directories anywhere under the study root.

- Disputes found during audit were reproduced independently with separate code before
  any ruling; rulings are recorded as Addenda A to E below.

## 13. Addendum A: ruling on matched-budget baselines (issued BEFORE any
## benchmark results exist; tightens honesty, changes NO threshold)

- A standard 3D torus node has SIX full-duplex links (+/-x, +/-y, +/-z) = 6 TX + 6 RX
  lanes and 12 wire pairs. It is NOT port-matched to the 3 TX + 3 RX / 6-wire-pair
  Cayley and must never be counted as a matched baseline. Same for 2D torus (4+4)
  and meshes (irregular degree).

- The matched full-duplex comparator at 3 TX + 3 RX / 6 wire pairs is a 3-regular   UNDIRECTED graph: 3 full-duplex links = 3 cable groups vs the Cayley's 6   unidirectional cable groups: the exact "6 unidirectional vs 3 full-duplex at   matched port/SerDes/pin budget" test.

The suite therefore includes a deterministic   3-regular undirected constructor (`undirected_cubic(n, seed)` and circulant   with jumps (a, n/2)) in `baseline_suite`.

- Gate comparisons (section 11) use ONLY budget-matched baselines (equal per-node
  TX lanes, RX lanes, wire pairs; cable-group count charged honestly via connector
  area, never equalized). Unmatched topologies are reported as
  `reference_unmatched` in RESULTS.json: visible, never counted for the verdict.

## 14. Addendum B: ruling on reciprocal-arc cable accounting (pre-results)

- Directed constructors MUST group reciprocal arc pairs (u,v),(v,u) into one   full-duplex cable group when both arcs exist (best-case physical wiring for the   baseline; wire_pairs unchanged at 1 per arc). Singletons only for non-reciprocal   arcs.

Rationale: charging Kautz-432 all 1296 arcs as singleton cables when 8   reciprocal pairs physically allow 1288 groups OVERCHARGES the baseline and biases   the comparison in Cayley's favor: the dishonest direction. Cayley-432 has zero   reciprocal pairs and is unaffected.

- `kautz_generalized` / `circulant` / `random_regular` link grouping follows this
  rule. Verified impact: Kautz groups 1296 -> 1288.

- Cross-check answers (independently reproduced with separate code): Kautz mean hops   115015/23274 = 4.941781 < Cayley 2134/431 = 4.951276, and Kautz has 8 reciprocal   pairs vs Cayley 0: Cayley's edge is PEAK congestion only (775.5 vs 1151.5   equal-split), NOT mean hops. Greedy min-congestion routing (own heuristic):   Cayley peak 803 vs Kautz 1207 (-33.5%).

The advantage survives load-aware   routing; equal-split (fractional) beats greedy integral for BOTH graphs, so exact   LP-style optimized routing remains an open check.

- No spectral criteria exist in math_certs.py; if any are added, the symmetrization
  ((A+A^T)/2 or Chung directed Laplacian) MUST be declared first.

## 15. Addendum C: rulings on the adversarial audit findings
## (all findings independently reproduced with separate code before ruling)

- F1 (BLOCKING, confirmed): math_certs._max_flow_unit never traversed residual   reverse edges: greedy path packing, not max-flow. Reproduced: random_regular(8,2,7)   pair (3,4) and random_regular(10,2,11) pair (9,8) returned 1, true max-flow 2   (claimed arc-disjoint paths verified to exist).

Fixed: full residual BFS (real   capacity tracked separately from residual) and all lambda certificates re-derived.   Witness lambda=3 for Cayley AND Kautz re-verified CORRECT with an independent   correct Edmonds-Karp (Kautz from 5 sources), so posted witness values stand.

- F2 (latent, confirmed): degree-regular must NOT be treated as vertex-transitive;
  source-0 shortcut only when meta["vertex_transitive"] is True. Fixed.

- F3 (latent, confirmed): kautz_generalized(30,3) dropped to out-degree 2 on self-loop
  nodes (7, 22). Fixed: the constructor raises when degree < d. Simulator fixed:
  _budget_vector now returns None for per-node list metas (irregular topologies can
  never be labeled budget-matched; no more max-reduction masking).

- F5 (ruling): simulator now charges buffer area + leakage per
  max(observed_vcs, certified min_vcs from certify_cdg_acyclic), reported as
  vcs_used_observed / vcs_charged in RESULTS.json (contract §9 honored).

- Q1 (ruling): TP/CP consecutive-ID group traces are KEPT unchanged for the   gate: they were fixed pre-results, model realistic co-location, and wire-length   honesty biting Cayley on ID-local traffic is a genuine structural finding, not an   artifact. Amending traces after seeing smoke numbers would be tuning.

A clearly   labeled supplementary scattered-group sensitivity arm may be added pre-full-results   but is NOT gate-counted.

- Q2 (ruling): permuted_control was vacuous (E2E masked by compute window).
  Simulator fixed: controls now record permuted makespan/energy/p99 in addition to
  E2E, and compute-bound energy delta. Permuted traffic was made comm-dominant
  (disclosed, pre-results, control-only: no gate impact).

- F6: certifier fails loud on malformed input: accepted, no action.

## 17. Addendum E: ruling on compute-bound control criterion aligned to §11
## (post-benchmark reporting fix; does NOT change the gate verdict or any threshold)

- Contract §11 pre-registers the compute-bound control criterion as |dE2E| < 1%   (anti-hallucination of E2E speedups). Addendum C had additionally gated   compute_bound_ok on the energy delta; benchmark results showed that flag   misfires because the control trace carries 432 small messages whose modeled   comm energy legitimately differs across topologies (real physics, not   hallucination).

evaluate_controls now gates compute_bound_ok on the §11 E2E   criterion only; the energy delta is retained as an informational field with   an explicit note. Gate verdict and all gate thresholds are unchanged.

- Benchmark execution note: RESULTS.json was produced by a checkpointed driver   (a scratch script outside the deliverable set) that mirrors run_benchmark   phase 1/phase 2 exactly via the sealed public API (same helpers, same entry   schema, same evaluate_gate/evaluate_controls), because long background   processes were repeatedly killed in the build environment.

Parameters   identical to the canonical call: fault_samples=2, saturation on   (2 msgs x 1024 B per node), both arms, all 7 traces at n=432, full   10-topology suite. Analytical saturation bound computed only for topologies   with diameter <= 12 (path-count DP cost guard); measured saturation probe   runs for all topologies.

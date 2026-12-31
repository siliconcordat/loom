# Adversarial audit findings

## Re-verification addendum (all findings closed)

All findings F1 to F8 were fixed and independently re-verified with
zero-shared-code implementations:

- F1 (max-flow): fixed (full residual BFS). Re-verified: counterexamples
  now return 2; lambda=3 Cayley+Kautz; all-pairs lambda matches own correct
  Edmonds-Karp on the counterexample graphs.

- F2 (VT from degree): fixed (explicit meta flag only). Re-verified via
  instrumented source-count test.

- F3 (kautz degree drop): fixed (raises). Re-verified at n=30 (raises) and
  n=36/72/108/168/432 (degree exactly 3).

- F5 (VC charging): fixed (max(observed, certified min_vcs)). Re-verified
  via vcs_charged >= provisioned checks.

- F7 (disconnected cubic): fixed (coprime jump + connectivity assertion).
  Re-verified: a=3 raises, suite 10 topologies all 1-component, 6 matched.

- E1 (M<n guard): fixed per ruling. Re-verified: M<n raises, M=n OK.

- F8 (alltoall diagonal LB): fixed (off-diagonal-only LB + new keys).
  Re-verified: all-diagonal lb=0 (was 500), mixed zipf lb=55 <= actual 375,
  uniform unchanged. verify_fabric now checks this STRICTLY (no known-issue
  exemptions remain open).

Verification deliverables (sealed by this addendum):

- verify_fabric.py: 269 checks full mode / 203 quick mode, 0 failures,
  0 warnings. Zero-shared-code (own BFS/DP/max-flow/CDG/schema/sim
  arithmetic; package imported only to obtain artifacts).

- mutate_fabric.py: 61 mutants (in-memory, 0 temp files, 0 source
  mutation), 61 killed, 0 survivors, 0 misattributed. Includes the
  identity-vs-equality channel-key class (kills black-box via a congested
  shared-channel run) and the M<n guard class.

- run_r4.py: 3x byte-identical battery parity under -I -B, -I -O -B,
  -I -B -W error; CLI exit-2 probes (6 cases); AST hygiene lint;
  SHA256SUMS.txt + R4_RECEIPT.json sealed; --check re-verifies and was
  tamper-tested (detects single-byte file changes).

Minor notes (non-blocking):

- The kautz duplicate-neighbor guard (`if len(nbrs) != d`) is unreachable
  dead code: duplicates require d >= n+1, which forces a self-loop at
  x=0, i=n first, so the self-loop guard always fires first. Harmless;
  noted for completeness.

- topologies.py `_find_dims` uses the float literal 0.5 (`n ** 0.5`);
  trivially replaceable with math.isqrt if float-free constructors are
  desired. (Lint reports it as informational only.)

- Observational: a `cap[key] = 1` (no +1) max-flow variant showed no
  max-flow VALUE difference from correct Edmonds-Karp across ~4000 random
  digraphs (unit caps); the F1 reverse-traversal bug remains the real
  defect and is covered by a dedicated mutant.

## Original audit findings (preserved for the record)

Scope: `topologies.py`, `math_certs.py`, `routing.py`, `simulator.py`,
`__init__.py` (revisions current at audit time). All probes run with
`PYTHONDONTWRITEBYTECODE=1`, pure stdlib.

### F1: BLOCKING, `math_certs._max_flow_unit` is not a valid max-flow

The augmenting-path BFS iterates only **real** arcs (`for v in t.out_adj[u]`)
and never traverses residual **reverse** edges, so this is greedy path
packing, not Edmonds-Karp. It underestimates max-flow whenever an augmenting
path must cancel earlier flow.

Minimal counterexample (reproducible):

- `random_regular(8, 2, seed=7)`, pair (3,4): `_max_flow_unit` returns **1**,
  correct max-flow = **2**.
- `random_regular(10, 2, seed=11)`, pair (9,8): returns **1**, correct = **2**.
  Two explicit arc-disjoint paths exist: 9→0→5→1→8 and 9→7→4→8
  (arcs (9,0),(0,5),(5,1),(1,8) and (9,7),(7,4),(4,8)).

Secondary hazard in the same function: when the reverse arc (v,u) already
exists, `cap[(v,u)] = cap.get((v,u),0) + 1` inflates a unit-capacity real arc
to capacity 2 (overestimation direction; no concrete instance found in a
sample of ~2000 pairs, but the code path is wrong).

Impact: `arc_connectivity()` certificates are unsound in both directions. Note: the posted Cayley/Kautz λ=3 values were re-verified correct with an independent correct max-flow (all 431 sinks from source 0 give exactly 3 on both graphs), so the witness table stands.

The function was fixed to traverse the full residual graph (real + reverse edges) without inflating existing reverse arcs (real capacity tracked separately from residual), and all-pairs λ was re-derived before any certificate relying on it was frozen. Re-verification uses the independent implementation in `verify_fabric.py`.

### F2: Latent, `arc_connectivity` treats degree-regular as vertex-transitive

```python
vt = (len(set(out_deg)) == 1 and len(set(in_deg)) == 1)  # then sources=[0]
```

Regular ≠ vertex-transitive; source-0-only min can overestimate λ for non-VT regular graphs. No concrete counterexample found yet (searched random_regular n∈{10..20}, d∈{2,3}, 60 seeds, with a *correct* max-flow: source-0 min equaled all-pairs min in every sample), so severity is latent, but the assumption is unsound in principle.

Fix applied: sources are skipped only when `meta['vertex_transitive'] is True` (set by `all_pairs_bfs`), else sources are sampled as the non-VT branch already does.

### F3: Latent, `kautz_generalized` silently drops degree on self-loops

`nbrs.discard(x)` removes self-loops without checking the resulting degree. Concrete: `kautz_generalized(30, 3)` yields nodes with out-degree **2** (x=7 maps to itself for i=2 since -3·7-2 ≡ 7 mod 30); `meta['tx_lanes']` becomes a per-node list.

Combined with `simulator._budget_vector`'s `max()`-reduction of list values, an irregular-degree topology could be silently labeled budget-matched (3 TX lanes) while some nodes have 2. Verified clean at n ∈ {36, 72, 108, 168, 432} (degree exactly 3 everywhere), so current suites are unaffected.

Fixes applied: the constructor raises when degree drops below d, and `_budget_vector` rejects (not max-reduces) per-node lists for the matched-budget keys.

### F4: Verified SOUND (no action), CDG certifier, cable accounting, witness

- `certify_cdg_acyclic` **rejects** a synthetic cyclic routing table
  (mesh(2,3), 4-channel cycle on VC 0 across pairs (0,4),(1,3),(4,0),(3,1))
  with `acyclic=False` and exact witness
  `[((0,1),0),((1,4),0),((4,3),0),((3,0),0),((0,1),0)]`; accepts
  minhop_vc / up_down / dim_order on all probed topologies.

- Per-node budget vectors verified: cayley (3TX,3RX,6wp,6cg), kautz-432   (3,3,6; 1288 graph-wide groups after Addendum B), undirected_cubic   (3,3,6,3), torus3d (6,6,12 → reference_unmatched). Wire-pair charging is   consistent (each arc = 1 wp at each endpoint; duplex group = 1 TX + 1 RX   wp per endpoint).

RACK slack charged per arc equals per physical cable for   duplex pairs (each direction pays the full cable length), checked, not a   bug. Connector area charged graph-wide via `len(link_groups)`: honest.

- Witness table independently replicated with **zero shared code** (own BFS +
  path-count DP reading raw JSON): Cayley peak 1551/2, mean 2134/3, hops
  2134/431, D=6; Kautz peak 2303/2, mean 115015/162, hops 115015/23274;
  reduction -16/49 = -32.653%. Conservation sum(loads)==total_hops holds.

### F5: Minor contract deviation (ruling requested), VC buffer charging

Contract §9 says buffer area + leakage are charged per the routing table's `min_vcs` from `certify_cdg_acyclic`. The simulator charged observed `vcs_used` (max VC instantiated in the run + 1) instead. Concrete: `compute_bound_control` (few short messages) on cayley-432 charges 1 to 2 VCs/arc where the certified min_vcs = 6.

Symmetric across topologies, but it understates provisioned buffer area/leakage vs the contract whenever traces don't exercise diameter-length paths. Ruling: charge `max(observed_vcs_used, cert min_vcs)` per topology (the certificate is already computed in `run_benchmark`); implemented and reported as vcs_used_observed / vcs_charged in RESULTS.json.

### F6: Minor robustness note, certifier input validation

`certify_cdg_acyclic` raises an uncaught `ValueError` on malformed channel
tuples (e.g. flat 3-tuples) instead of returning `acyclic=False`. Fails loud,
not silent, acceptable; noted for completeness.

## Deliverable accompanying this audit

`cayley_fabric/workloads.py`: deterministic trace generator (7 workloads at
scales n=432 and n=168), schema-valid, deterministic (regeneration
byte-identical), moe_uniform/moe_zipf exactly equal total bytes, CLI exit-2
probes pass, 0 bare asserts / 0 absolute paths / 0 __pycache__.

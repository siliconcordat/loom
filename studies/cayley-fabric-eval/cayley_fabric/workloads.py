"""cayley_fabric/workloads.py: deterministic synthetic ML workload trace generator.

Interface: INTERFACE_CONTRACT.md section 7.
Pure Python stdlib. Every trace conforms to the locked ``cayley-fabric-trace/1``
schema (contract section 7) and validates against ``cayley_fabric.check_trace``.

Workloads (generated at N=432 and at the smaller scale N=168, both from the
pinned witness family; any other n >= 4 is supported):

``tp``           Tensor-parallel step: small/medium direct-AllReduce exchanges
                 inside low-latency subgroups (consecutive node-id groups),
                 layer-chained via ``dep`` and staggered ``ready_ns``.
                 Sensitive to latency & diameter.
``cp``           Context-parallel KV exchange: ring AllGather inside CP
                 groups, ring order deterministically shuffled per group,
                 exact per-step ``dep`` chain along the ring.
                 Sensitive to bisection & bandwidth.
``moe_uniform``  Mixture-of-experts AllToAll, uniform random routing.
``moe_zipf``     Same message/byte multiset as ``moe_uniform`` (identical
                 per-(src,idx) byte stream) but destinations drawn from a
                 Zipf-like skewed hot-expert distribution (integer weights,
                 hot set scattered by a seeded permutation so hotness is not
                 placement-correlated). Total application bytes are EXACTLY
                 equal to ``moe_uniform`` by construction. Tests congestion
                 and p99 tail latency.
``dp_es``        Data-parallel / evolutionary-strategies sync: tree
                 reduce-scatter of gradient shards overlapped with a backward
                 compute window, tree allgather broadcast afterwards, plus an
                 ES seed sync star. Tests whether communication savings
                 survive compute overlap in E2E step time.
``compute_bound_control``  Negative control: a long compute window with a
                 tiny heartbeat message set fully hidden underneath it.
                 E2E step time must be identical across topologies
                 (|delta| < 1%, contract section 11) — anti-hallucination.
``permuted_control``       Placement-sensitivity control: moderate uniform
                 traffic executed under a seeded permutation of the
                 node->grid placement (``placement: permuted:<seed>``),
                 comm-dominant (tiny compute window) so E2E/makespan/energy
                 expose placement sensitivity. Checks whether
                 vertex-transitive non-local fabrics are placement-invariant
                 while locality fabrics are not.

Fairness invariants (mandatory, contract section 7):
- The SAME trace dict runs on every topology with matching ``n``; total
  application bytes and mathematical work are therefore identical across
  topologies by construction.
- ``moe_uniform`` and ``moe_zipf`` carry exactly equal total bytes.

Determinism: all pseudo-randomness comes from a local LCG (no global random
state, no wall clock); every seed is recorded in the trace under ``seed``.
Exact lower bounds in ``bounds`` are computed with int/Fraction arithmetic
only; the single emitted bound ``e2e_lb_ns`` is the floor of an exact
Fraction (a valid, conservative lower bound for both hardware arms because
it is derived from the slower RACK-arm constants of contract section 9).

Hygiene: no bare ``assert`` (explicit ``raise``), no absolute paths, no
internal IDs or model names. CLI exits 2 on usage errors.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from fractions import Fraction

from . import SCHEMA_TRACE, check_trace

DEFAULT_SCALE = 432
SMALL_SCALE = 168          # d_3_5.json witness (PSL(2,7) family member)
MIN_N = 4

# Fixed seeds (recorded in every trace; contract section 0 determinism rule).
SEED_TP = 101
SEED_CP = 202
SEED_MOE = 303
SEED_DP = 404
SEED_CONTROL = 505
SEED_PERMUTED = 20261231

# Workload shape constants (synthetic but realistic magnitudes; identical
# for every topology because the trace itself is topology-agnostic).
TP_GROUP_TARGET = 8        # tensor-parallel subgroup size (divisor of n)
TP_LAYERS = 4              # allreduce rounds per step
TP_SHARD_BYTES = 512       # per-pair per-layer shard
TP_LAYER_GAP_NS = 20000    # per-layer compute gap (ready_ns stagger)

CP_GROUP_TARGET = 8        # context-parallel group size
CP_CHUNK_BYTES = 2048      # KV chunk per ring step
CP_STEP_GAP_NS = 5000      # per-step pipeline gap

MOE_MIN_MSGS = 4           # token messages per source node (min)
MOE_MAX_MSGS = 8           # token messages per source node (max)
MOE_MIN_BYTES = 256
MOE_MAX_BYTES = 2048
MOE_BATCHES = 8
MOE_BATCH_GAP_NS = 15000
MOE_HOT_FRACTION = 16     # hot expert set size = max(2, n // 16)
MOE_HOT_SHARE_NUM = 7     # 7/10 of messages target the hot set (zipf arm)
MOE_HOT_SHARE_DEN = 10

DP_GROUP_TARGET = 32       # data-parallel group size (largest divisor <= 32)
DP_GRADIENT_BYTES = 65536  # per-node gradient (shard = gradient / group)
DP_BACKWARD_NS = 400000    # backward compute window
DP_OPT_NS = 100000         # optimizer compute window
DP_LEVEL_GAP_NS = 40000    # per-tree-level stagger inside windows
DP_SEED_BYTES = 64         # ES seed sync message

CONTROL_WINDOW_NS = 5000000   # 5 ms compute window (comm fully hidden)
CONTROL_HEARTBEAT_BYTES = 256
PERM_MSGS_PER_NODE = 4
PERM_MSG_BYTES = 4096
PERM_WINDOW_NS = 2000         # tiny window: comm makespan dominates E2E

# Conservative lower-bound constants mirroring contract section 9 RACK arm
# (the slower arm): a bound derived from these is valid for BOTH arms.
LB_TX_LANES = 3             # matched budget TX lanes per node
LB_LANE_BYTES_PER_NS = 4    # RACK lane rate (byte/ns == GB/s)
LB_HOP_PIPELINE_NS = 120    # RACK router hop pipeline

WORKLOAD_NAMES = (
    "tp", "cp", "moe_uniform", "moe_zipf", "dp_es",
    "compute_bound_control", "permuted_control",
)


class WorkloadError(ValueError):
    """Raised on any workload-generation contract violation."""


def _require(cond, msg):
    if not cond:
        raise WorkloadError(msg)


# ---------------------------------------------------------------------------
# Deterministic local LCG (no global state; seed recorded in outputs)
# ---------------------------------------------------------------------------

class _Lcg:
    """Local linear congruential generator (Numerical-Recipes constants)."""

    def __init__(self, seed):
        self.state = (int(seed) * 2654435761 + 12345) & 0x7FFFFFFF

    def next(self):
        self.state = (1103515245 * self.state + 12345) & 0x7FFFFFFF
        return self.state

    def below(self, bound):
        """Uniform int in [0, bound)."""
        _require(bound > 0, "lcg.below needs positive bound")
        return self.next() % bound

    def shuffle(self, seq):
        """In-place deterministic Fisher-Yates shuffle."""
        for i in range(len(seq) - 1, 0, -1):
            j = self.below(i + 1)
            seq[i], seq[j] = seq[j], seq[i]
        return seq


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _group_size(n, target):
    """Deterministic group size: largest divisor of n in [2, target].

    Falls back to the smallest divisor >= 2 (the whole fabric for prime n)
    when no divisor fits the target.
    """
    divisors = [d for d in range(2, n + 1) if n % d == 0]
    _require(divisors, "no valid group size for n=%d" % n)
    fitting = [d for d in divisors if d <= target]
    return max(fitting) if fitting else min(divisors)


def _groups(n, size):
    """Consecutive node-id groups of the given size (n % size == 0)."""
    _require(n % size == 0, "group size %d does not divide n=%d" % (size, n))
    return [list(range(g * size, (g + 1) * size)) for g in range(n // size)]


class _TraceBuilder:
    """Accumulates messages with sequential ids and dependency checking."""

    def __init__(self, workload, n, seed):
        self.workload = workload
        self.n = n
        self.seed = seed
        self.messages = []
        self._ids = set()

    def add(self, src, dst, nbytes, ready_ns, dep):
        _require(0 <= src < self.n and 0 <= dst < self.n,
                 "endpoint out of range (%r, %r)" % (src, dst))
        _require(src != dst, "self-message %r->%r not allowed" % (src, dst))
        _require(isinstance(nbytes, int) and nbytes > 0,
                 "bytes must be a positive int")
        _require(isinstance(ready_ns, int) and ready_ns >= 0,
                 "ready_ns must be a non-negative int")
        mid = len(self.messages)
        if dep is not None:
            _require(isinstance(dep, int) and dep in self._ids,
                     "dep %r must reference an earlier message id" % (dep,))
            _require(dep != mid, "self-dependency")
        self._ids.add(mid)
        self.messages.append({
            "id": mid, "src": int(src), "dst": int(dst),
            "bytes": int(nbytes), "ready_ns": int(ready_ns),
            "dep": dep,
        })
        return mid

    def finish(self, compute_windows_ns, placement=None, extra=None):
        trace = {
            "schema": SCHEMA_TRACE,
            "workload": self.workload,
            "n": self.n,
            "hw_arm": "all",  # arm-agnostic: simulator runs it under each arm
            "seed": self.seed,
            "messages": self.messages,
            "compute_windows_ns": [list(w) for w in compute_windows_ns],
        }
        if placement is not None:
            trace["placement"] = placement
        bounds = exact_bounds(trace)
        trace["bounds"] = bounds
        if extra:
            trace["params"] = extra
        check_trace(trace)
        return trace


def exact_bounds(trace):
    """Exact conservative lower bound on comm makespan (int/Fraction only).

    LB = floor( max_node_tx_bytes / (TX_LANES * RACK_LANE_RATE)
                + MIN_HOPS * RACK_HOP_PIPELINE )
    derived from the slower RACK arm, hence valid for both hardware arms.
    Also reports exact totals for cross-checking payload accounting.
    """
    n = trace["n"]
    tx_bytes = [0] * n
    total = 0
    for m in trace["messages"]:
        tx_bytes[m["src"]] += m["bytes"]
        total += m["bytes"]
    busiest = max(tx_bytes) if tx_bytes else 0
    inject_ns = Fraction(busiest, LB_TX_LANES * LB_LANE_BYTES_PER_NS)
    lb = inject_ns + LB_HOP_PIPELINE_NS  # every message needs >= 1 hop
    return {
        "e2e_lb_ns": int(lb),  # floor of an exact Fraction: still a valid LB
        "lb_derivation": "floor(max_node_tx_bytes/(3*4 B/ns) + 120 ns), "
                         "RACK-arm constants (contract section 9), valid "
                         "for both arms",
        "total_bytes": total,
        "n_messages": len(trace["messages"]),
        "max_node_tx_bytes": busiest,
    }


def trace_digest(trace):
    """SHA-256 of the canonical JSON form of a trace (parity checking)."""
    canon = json.dumps(trace, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Workload generators
# ---------------------------------------------------------------------------

def tp_trace(n=DEFAULT_SCALE):
    """Tensor-parallel step: layer-chained direct AllReduce in subgroups."""
    _require(n >= MIN_N, "tp_trace needs n >= %d" % MIN_N)
    g = _group_size(n, TP_GROUP_TARGET)
    b = _TraceBuilder("tp", n, SEED_TP)
    prev = {}  # (src, dst) -> message id of previous layer
    for layer in range(TP_LAYERS):
        ready = layer * TP_LAYER_GAP_NS
        for group in _groups(n, g):
            for u in group:
                for v in group:
                    if u == v:
                        continue
                    dep = prev.get((u, v)) if layer > 0 else None
                    mid = b.add(u, v, TP_SHARD_BYTES, ready, dep)
                    prev[(u, v)] = mid
    window_end = TP_LAYERS * TP_LAYER_GAP_NS + 30000
    return b.finish([[0, window_end]], extra={
        "group_size": g, "layers": TP_LAYERS, "shard_bytes": TP_SHARD_BYTES,
        "model": "direct allreduce per layer inside TP subgroups",
    })


def cp_trace(n=DEFAULT_SCALE):
    """Context-parallel ring AllGather of KV chunks (dep-chained ring)."""
    _require(n >= MIN_N, "cp_trace needs n >= %d" % MIN_N)
    g = _group_size(n, CP_GROUP_TARGET)
    lcg = _Lcg(SEED_CP)
    b = _TraceBuilder("cp", n, SEED_CP)
    for group in _groups(n, g):
        order = list(group)
        lcg.shuffle(order)  # ring order not placement-aligned (fair)
        k = len(order)
        # incoming[u] = message id of the step-(s-1) message arriving at u
        incoming = {}
        for step in range(k - 1):
            ready = step * CP_STEP_GAP_NS
            for i in range(k):
                u = order[i]
                v = order[(i + 1) % k]
                dep = incoming.get(u) if step > 0 else None
                mid = b.add(u, v, CP_CHUNK_BYTES, ready, dep)
                incoming[v] = mid
    return b.finish([[0, 250000]], extra={
        "group_size": g, "ring_steps": g - 1, "chunk_bytes": CP_CHUNK_BYTES,
        "model": "ring allgather of KV chunks, shuffled ring order",
    })


def _moe_messages(n, skewed):
    """Shared MoE message stream; only destinations differ between arms.

    Message counts and the per-(src, idx) byte stream come from a DEDICATED
    LCG stream that is identical for both arms, so total application bytes
    are exactly equal between ``moe_uniform`` and ``moe_zipf`` by
    construction. Destinations use a separate stream (draw pattern may
    differ between arms without affecting the byte stream).
    """
    lcg_bytes = _Lcg(SEED_MOE)
    lcg_dst = _Lcg(SEED_MOE + 2)
    hot = list(range(n))
    _Lcg(SEED_MOE + 1).shuffle(hot)
    hot = sorted(hot[: max(2, n // MOE_HOT_FRACTION)])
    hot_set = set(hot)
    msgs = []  # (src, dst, bytes, batch)
    for u in range(n):
        count = MOE_MIN_MSGS + lcg_bytes.below(MOE_MAX_MSGS - MOE_MIN_MSGS + 1)
        for idx in range(count):
            nbytes = MOE_MIN_BYTES + lcg_bytes.below(MOE_MAX_BYTES - MOE_MIN_BYTES + 1)
            batch = idx % MOE_BATCHES
            if not skewed:
                dst = lcg_dst.below(n - 1)
                if dst >= u:
                    dst += 1
            elif lcg_dst.below(MOE_HOT_SHARE_DEN) < MOE_HOT_SHARE_NUM:
                dst = hot[lcg_dst.below(len(hot))]
                if dst == u:
                    # deterministic re-roll to a different hot expert
                    dst = hot[(hot.index(u) + 1) % len(hot)] if u in hot_set \
                        else hot[0]
                    if dst == u:
                        dst = (u + 1) % n
            else:
                dst = lcg_dst.below(n - 1)
                if dst >= u:
                    dst += 1
            _require(dst != u, "moe self-message avoided deterministically")
            msgs.append((u, dst, nbytes, batch))
    return msgs, hot


def moe_uniform_trace(n=DEFAULT_SCALE):
    """MoE AllToAll with uniform random expert routing."""
    _require(n >= MIN_N, "moe_uniform_trace needs n >= %d" % MIN_N)
    msgs, _hot = _moe_messages(n, skewed=False)
    b = _TraceBuilder("moe_uniform", n, SEED_MOE)
    for (u, v, nbytes, batch) in msgs:
        b.add(u, v, nbytes, batch * MOE_BATCH_GAP_NS, None)
    return b.finish([[0, 150000]], extra={
        "model": "alltoall token routing, uniform destinations",
        "n_messages": len(msgs),
    })


def moe_zipf_trace(n=DEFAULT_SCALE):
    """MoE AllToAll with Zipf-like hot-expert skew (equal total bytes)."""
    _require(n >= MIN_N, "moe_zipf_trace needs n >= %d" % MIN_N)
    msgs, hot = _moe_messages(n, skewed=True)
    b = _TraceBuilder("moe_zipf", n, SEED_MOE)
    for (u, v, nbytes, batch) in msgs:
        b.add(u, v, nbytes, batch * MOE_BATCH_GAP_NS, None)
    return b.finish([[0, 150000]], extra={
        "model": "alltoall token routing, Zipf-like hot-expert skew "
                 "(integer weights, hot set scatter-permuted)",
        "hot_experts": hot,
        "hot_share": "%d/%d" % (MOE_HOT_SHARE_NUM, MOE_HOT_SHARE_DEN),
        "n_messages": len(msgs),
    })


def _binomial_parent(idx):
    """Parent index in a binomial tree over sorted group member indices."""
    lowbit = idx & (-idx)
    return idx - lowbit


def dp_es_trace(n=DEFAULT_SCALE):
    """DP/ES gradient + seed sync overlapped with backward compute.

    Phase 1 (reduce-scatter): every non-root node sends its gradient shard
    to its binomial-tree parent, ready_ns staggered across the backward
    window (communication overlapped with backward compute).
    Phase 2 (allgather): after the backward window, each node forwards its
    shard to its tree children; ``dep`` is the exact message the node
    received from its own parent (tree = exactly one incoming edge).
    Phase 3 (ES seed sync): group root stars a small seed message to every
    member, dep-chained on its first phase-1 child message.
    """
    _require(n >= MIN_N, "dp_es_trace needs n >= %d" % MIN_N)
    g = _group_size(n, DP_GROUP_TARGET)
    shard = DP_GRADIENT_BYTES // g
    _require(shard > 0, "gradient too small for group size %d" % g)
    b = _TraceBuilder("dp_es", n, SEED_DP)
    for group in _groups(n, g):
        k = len(group)
        depth = [0] * k
        for i in range(1, k):
            depth[i] = depth[_binomial_parent(i)] + 1
        max_depth = max(depth)
        # phase 1: reduce-scatter up the tree (overlapped with backward)
        phase1_id = {}
        for i in range(1, k):
            u = group[i]
            p = group[_binomial_parent(i)]
            ready = (DP_BACKWARD_NS * depth[i]) // max(1, max_depth)
            phase1_id[i] = b.add(u, p, shard, ready, None)
        # phase 2: allgather down the tree. Parent index < child index in a
        # binomial tree, so generating in index order guarantees the dep
        # (the message this node received from its own parent) already exists.
        phase2_received = {0: None}
        for i in range(k):
            ready = DP_BACKWARD_NS + depth[i] * DP_LEVEL_GAP_NS
            for j in range(1, k):
                if _binomial_parent(j) == i:
                    mid = b.add(group[i], group[j], shard, ready,
                                phase2_received[i])
                    phase2_received[j] = mid
        # phase 3: ES seed sync star from the root
        first_child = phase1_id.get(1)
        seed_ready = DP_BACKWARD_NS + DP_OPT_NS // 2
        for i in range(1, k):
            b.add(group[0], group[i], DP_SEED_BYTES, seed_ready, first_child)
    return b.finish([[0, DP_BACKWARD_NS],
                     [DP_BACKWARD_NS, DP_BACKWARD_NS + DP_OPT_NS]], extra={
        "group_size": g, "gradient_bytes": DP_GRADIENT_BYTES,
        "shard_bytes": shard,
        "model": "tree reduce-scatter + allgather overlapped with backward "
                 "compute, plus ES seed sync star",
    })


def compute_bound_control_trace(n=DEFAULT_SCALE):
    """Negative control: long compute window, tiny fully-hidden heartbeat.

    E2E step time must be identical across topologies (contract section 11:
    |delta| < 1%) — the simulator must not hallucinate speedups.
    """
    _require(n >= MIN_N, "compute_bound_control_trace needs n >= %d" % MIN_N)
    b = _TraceBuilder("compute_bound_control", n, SEED_CONTROL)
    for u in range(n):
        b.add(u, (u + 1) % n, CONTROL_HEARTBEAT_BYTES, 0, None)
    return b.finish([[0, CONTROL_WINDOW_NS]], extra={
        "model": "compute-bound step; heartbeat comm fully hidden under the "
                 "compute window (0% comm gain possible)",
    })


def permuted_control_trace(n=DEFAULT_SCALE, seed=SEED_PERMUTED):
    """Placement-sensitivity control under a seeded node->grid permutation.

    Comm-dominant by design (Addendum C, Q2 ruling): the compute
    window is deliberately tiny (2 us) so the communication makespan, not
    the window, drives E2E, and the controls report exposes makespan,
    energy and p99 per topology. Control-only: not a gate workload.
    """
    _require(n >= MIN_N, "permuted_control_trace needs n >= %d" % MIN_N)
    lcg = _Lcg(seed)
    b = _TraceBuilder("permuted_control", n, seed)
    for u in range(n):
        for _ in range(PERM_MSGS_PER_NODE):
            dst = lcg.below(n - 1)
            if dst >= u:
                dst += 1
            b.add(u, dst, PERM_MSG_BYTES, 0, None)
    return b.finish([[0, PERM_WINDOW_NS]],
                     placement="permuted:%d" % int(seed), extra={
        "model": "uniform moderate traffic under permuted placement "
                 "(placement-sensitivity control)",
        "placement_seed": int(seed),
    })


# ---------------------------------------------------------------------------
# Suite assembly
# ---------------------------------------------------------------------------

_GENERATORS = (
    ("tp", tp_trace),
    ("cp", cp_trace),
    ("moe_uniform", moe_uniform_trace),
    ("moe_zipf", moe_zipf_trace),
    ("dp_es", dp_es_trace),
    ("compute_bound_control", compute_bound_control_trace),
    ("permuted_control", permuted_control_trace),
)


def traces_for_scale(n=DEFAULT_SCALE):
    """All seven workload traces for one scale, in locked order."""
    n = int(n)
    _require(n >= MIN_N, "scale n=%d too small (need >= %d)" % (n, MIN_N))
    traces = []
    for (name, gen) in _GENERATORS:
        t = gen(n)
        _require(t["workload"] == name, "generator/name mismatch for %r" % name)
        traces.append(t)
    _check_cross_invariants(traces)
    return traces


def default_traces():
    """Entry point used by ``cayley_fabric.simulator`` CLI (N=432 suite)."""
    return traces_for_scale(DEFAULT_SCALE)


def all_scale_traces(scales=(DEFAULT_SCALE, SMALL_SCALE)):
    """Dict scale -> traces, for multi-scale benchmark harnesses."""
    return {int(s): traces_for_scale(int(s)) for s in scales}


def _check_cross_invariants(traces):
    """Cross-trace fairness invariants (explicit raises, no bare asserts)."""
    by_name = {t["workload"]: t for t in traces}
    if "moe_uniform" in by_name and "moe_zipf" in by_name:
        u = by_name["moe_uniform"]["bounds"]["total_bytes"]
        z = by_name["moe_zipf"]["bounds"]["total_bytes"]
        _require(u == z, "moe_uniform/moe_zipf total bytes differ: %d vs %d"
                 % (u, z))
    for t in traces:
        check_trace(t)
        # dependency acyclicity: deps always reference earlier ids
        for m in t["messages"]:
            if m["dep"] is not None and m["dep"] >= m["id"]:
                raise WorkloadError("dep cycle risk in %r message %r"
                                    % (t["workload"], m["id"]))


def validate_traces(traces):
    """Full validation battery; returns a report dict (raises on failure)."""
    report = {"ok": True, "traces": []}
    for t in traces:
        check_trace(t)
        digest = trace_digest(t)
        # determinism: regeneration must be byte-identical
        report["traces"].append({
            "workload": t["workload"], "n": t["n"],
            "n_messages": len(t["messages"]),
            "total_bytes": t["bounds"]["total_bytes"],
            "sha256": digest,
        })
    _check_cross_invariants(traces)
    return report


# ---------------------------------------------------------------------------
# CLI (exit 2 on usage errors)
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="cayley_fabric.workloads",
        description="Deterministic synthetic ML workload trace generator "
                    "(contract section 7).")
    parser.add_argument("--scale", type=int, default=DEFAULT_SCALE,
                        help="fabric size n (default %d)" % DEFAULT_SCALE)
    parser.add_argument("--out", default=None,
                        help="write traces JSON to this path (default: stdout)")
    parser.add_argument("--check", action="store_true",
                        help="validate only; print report, write nothing")
    args = parser.parse_args(argv)
    if args.scale < MIN_N:
        sys.stderr.write("error: --scale must be >= %d\n" % MIN_N)
        return 2
    traces = traces_for_scale(args.scale)
    report = validate_traces(traces)
    if args.check:
        json.dump(report, sys.stdout, indent=1, sort_keys=True)
        sys.stdout.write("\n")
        return 0
    payload = {
        "schema": "cayley-fabric-trace-set/1",
        "scale": args.scale,
        "traces": traces,
        "digests": {t["workload"]: trace_digest(t) for t in traces},
    }
    text = json.dumps(payload, indent=1, sort_keys=True) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        sys.stdout.write("wrote %s (%d traces)\n" % (args.out, len(traces)))
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""cayley_fabric/verify_fabric.py: independent zero-shared-code verifier.

Interface: INTERFACE_CONTRACT.md section 1.

ZERO-SHARED-CODE discipline: every check below is implemented FROM SCRATCH in
this file (own JSON loader, own graph constructors, own BFS / path-count DP /
max-flow / CDG certifier / trace validator / flit & energy arithmetic / numeric
collective simulators). The ``cayley_fabric`` package is imported ONLY to
obtain the artifacts under verification (constructor outputs, certificate
values, schedules, traces, simulation results); no package function is ever
used inside a check's own logic. Divergences are reported with exact values.

Check groups:
  A  witness replication (contract section 2 table, exact Fraction)
  B  topology constructors + link-group / budget accounting (section 3)
  C  math certificates: BFS, equal-split loads, max-flow connectivity,
     fault survival (section 4)
  D  routing: minhop paths, VC assignment, CDG acyclicity (own Kahn),
     synthetic-cycle rejection, 1-fault reroute (section 5)
  E  collectives: independent numeric simulation of ring / tree /
     halving-doubling schedules, byte accounting, M<n guard, alltoall
     bounds soundness (section 6)
  F  workloads: own schema validation, determinism, cross-trace invariants,
     exact lower bounds (section 7)
  G  simulator: payload/flit/wire/energy recomputation, percentile
     arithmetic on a contention-free trace, determinism, deadlock
     injection detection, VC charging, saturation sanity (sections 8-10)

Known-issue policy: findings already reported to the board and awaiting an
owner fix (currently F8: alltoall peak_arc_bytes_lb counts src==dst diagonal
bytes) are reported as WARNINGS by default; ``--strict`` turns them into
FAILURES. Exit codes: 0 all checks pass, 1 any failure, 2 usage error.

Hygiene: pure stdlib, no bare ``assert`` (explicit raises), no absolute
paths (source dir derived from ``__file__``), deterministic, no wall clock.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import os
import sys
from fractions import Fraction

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_SOURCE_DIR = os.path.join(_ROOT, "sources", "interconnects")

SCHEMA_TRACE = "cayley-fabric-trace/1"

# Contract section 2 locked ground truth (exact Fractions).
WITNESS = {
    "cayley": {"mean_hops": Fraction(2134, 431),
               "mean_load": Fraction(2134, 3),
               "peak": Fraction(1551, 2),
               "diameter": 6,
               "layers": [1, 3, 9, 26, 75, 173, 145],
               "reciprocal": 0},
    "kautz": {"mean_hops": Fraction(115015, 23274),
              "mean_load": Fraction(115015, 162),
              "peak": Fraction(2303, 2),
              "diameter": 6,
              "reciprocal": 8},
}

# Contract section 9 hardware constants (mirrored for own recomputation).
CHIPLET = {"lane": 8.0, "serdes_tx": 2.0, "serdes_rx": 1.2, "wire": 0.05,
           "prop": 0.007, "pipeline": 20.0, "flit": 64, "header": 8,
           "vc_buf": 4096, "vc_area": 0.02, "leak": 0.5, "router": 40.0,
           "pitch": 2.0, "slack": 0.0}

KNOWN_ISSUES = ()  # F8 fixed in collectives.py; none open


class VerifyError(Exception):
    """Internal verifier error (usage / environment), distinct from FAIL."""


def _require(cond, msg):
    if not cond:
        raise VerifyError(msg)


# ===========================================================================
# OWN implementations (zero shared code with the package under verification)
# ===========================================================================

def own_load_json(name):
    path = os.path.join(_SOURCE_DIR, name)
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    n = int(data["n"])
    adj = [sorted(int(v) for v in row) for row in data["adj"]]
    _require(len(adj) == n, "adj length mismatch in %s" % name)
    return n, adj, data


def own_kautz(n, d):
    """x -> (-d*x - i) mod n, i = 1..d; self-loops/duplicates are errors."""
    adj = []
    for x in range(n):
        nb = set()
        for i in range(1, d + 1):
            y = (-d * x - i) % n
            if y == x:
                raise VerifyError("own_kautz: self-loop at x=%d i=%d" % (x, i))
            nb.add(y)
        if len(nb) != d:
            raise VerifyError("own_kautz: degree drop at x=%d" % x)
        adj.append(sorted(nb))
    return n, adj


def own_circulant(n, jumps):
    adj = []
    for u in range(n):
        nb = set()
        for j in jumps:
            v = (u + j) % n
            if v != u:
                nb.add(v)
        adj.append(sorted(nb))
    return n, adj


def own_grid(dims, wrap):
    n = 1
    for d in dims:
        n *= d
    adj = [[] for _ in range(n)]
    for u in range(n):
        coords = []
        rem = u
        for d in reversed(dims):
            coords.append(rem % d)
            rem //= d
        coords.reverse()
        for i, d in enumerate(dims):
            for direction in (1, -1):
                nc = list(coords)
                nc[i] += direction
                if wrap:
                    nc[i] %= d
                elif nc[i] < 0 or nc[i] >= d:
                    continue
                nid = 0
                for c, dd in zip(nc, dims):
                    nid = nid * dd + c
                if nid != u:
                    adj[u].append(nid)
    return n, [sorted(a) for a in adj]


def own_undirected_cubic(n, a):
    half = n // 2
    jumps = (a % n, (n - a) % n, half)
    if len(set(jumps)) != 3 or 0 in jumps:
        raise VerifyError("own_undirected_cubic: degenerate jumps")
    n2, adj = own_circulant(n, jumps)
    for u in range(n):
        for v in adj[u]:
            if u not in adj[v]:
                raise VerifyError("own_undirected_cubic: arc lacks reverse")
    return n2, adj


def own_arcs(n, adj):
    arcs = []
    for u in range(n):
        for v in adj[u]:
            arcs.append((u, v))
    arcs.sort()
    return arcs


def own_in_adj(n, adj):
    ina = [[] for _ in range(n)]
    for u in range(n):
        for v in adj[u]:
            ina[v].append(u)
    return [sorted(a) for a in ina]


def own_link_groups(n, adj):
    """Own duplex grouping: reciprocal arc pairs share one cable group."""
    arcs = own_arcs(n, adj)
    index = {a: i for i, a in enumerate(arcs)}
    seen = set()
    groups = []
    for i, (u, v) in enumerate(arcs):
        if i in seen:
            continue
        j = index.get((v, u))
        if j is not None and j != i:
            groups.append((i, j))
            seen.add(i)
            seen.add(j)
        else:
            groups.append((i,))
            seen.add(i)
    return arcs, groups


def own_budget(n, adj, arcs, groups):
    """Own per-node (tx, rx, wire_pairs, cable_groups) accounting."""
    tx = [len(adj[u]) for u in range(n)]
    ina = own_in_adj(n, adj)
    rx = [len(ina[u]) for u in range(n)]
    wp = [0] * n
    cg = [0] * n
    for g in groups:
        nodes = set()
        for ai in g:
            u, v = arcs[ai]
            nodes.add(u)
            nodes.add(v)
        for u in nodes:
            wp[u] += len(g)
            cg[u] += 1
    return tx, rx, wp, cg


def own_bfs(n, adj, s, banned_nodes=frozenset(), banned_arcs=frozenset()):
    dist = [-1] * n
    sigma = [0] * n
    dist[s] = 0
    sigma[s] = 1
    order = [s]
    qi = 0
    while qi < len(order):
        u = order[qi]
        qi += 1
        for v in adj[u]:
            if v in banned_nodes or (u, v) in banned_arcs:
                continue
            if dist[v] < 0:
                dist[v] = dist[u] + 1
                order.append(v)
            if dist[v] == dist[u] + 1:
                sigma[v] += sigma[u]
    return dist, sigma, order


def own_bfs_parent(n, adj, s):
    """Own BFS with first-discovery parent (neighbors in sorted order).

    Mirrors the deterministic tie-break rule (first discovery wins) without
    sharing code with the package under verification.
    """
    dist = [-1] * n
    parent = [-1] * n
    dist[s] = 0
    parent[s] = s
    order = [s]
    qi = 0
    while qi < len(order):
        u = order[qi]
        qi += 1
        for v in adj[u]:
            if dist[v] < 0:
                dist[v] = dist[u] + 1
                parent[v] = u
                order.append(v)
    return dist, parent, order


def own_all_pairs(n, adj):
    total = 0
    reach = 0
    diam = 0
    layers0 = None
    for s in range(n):
        dist, _sigma, _order = own_bfs(n, adj, s)
        counts = {}
        for v in range(n):
            if v == s or dist[v] < 0:
                continue
            reach += 1
            total += dist[v]
            if dist[v] > diam:
                diam = dist[v]
            counts[dist[v]] = counts.get(dist[v], 0) + 1
        if s == 0 and counts:
            layers0 = [1] + [counts.get(d, 0)
                             for d in range(1, max(counts) + 1)]
    mean = Fraction(total, reach) if reach else Fraction(0)
    return {"diameter": diam, "mean": mean, "reachable": reach,
            "layers0": layers0, "total_dist": total}


def own_equal_split_load(n, adj):
    """Own Brandes-style equal-split-over-all-shortest-paths arc load."""
    arcs = own_arcs(n, adj)
    ina = own_in_adj(n, adj)
    load = {a: Fraction(0) for a in arcs}
    total_hops = 0
    for s in range(n):
        dist, sigma, order = own_bfs(n, adj, s)
        delta = [Fraction(0)] * n
        for w in reversed(order):
            if w == s:
                continue
            dw = dist[w]
            if dw < 0 or sigma[w] == 0:
                continue
            flow = Fraction(1) + delta[w]
            total_hops += dw
            for v in ina[w]:
                if dist[v] != dw - 1 or sigma[v] == 0:
                    continue
                contrib = Fraction(sigma[v], sigma[w]) * flow
                load[(v, w)] += contrib
                delta[v] += contrib
    if sum(load.values(), Fraction(0)) != total_hops:
        raise VerifyError("own equal-split conservation violated")
    peak = max(load.values()) if load else Fraction(0)
    mean = Fraction(total_hops, len(arcs)) if arcs else Fraction(0)
    return {"peak": peak, "mean": mean, "total_hops": total_hops,
            "loads": load}


def own_maxflow(n, adj, s, sink):
    """Own correct Edmonds-Karp over the full residual graph (unit caps)."""
    arcs = own_arcs(n, adj)
    cap = {a: 1 for a in arcs}
    flow = 0
    while True:
        parent = {s: None}
        queue = [s]
        found = False
        qi = 0
        while qi < len(queue) and not found:
            u = queue[qi]
            qi += 1
            for (x, y) in list(cap.keys()):
                if x != u or cap[(x, y)] <= 0 or y in parent:
                    continue
                parent[y] = x
                if y == sink:
                    found = True
                    break
                queue.append(y)
        if not found:
            break
        flow += 1
        v = sink
        while v != s:
            u = parent[v]
            cap[(u, v)] -= 1
            cap[(v, u)] = cap.get((v, u), 0) + 1
            v = u
    return flow


def own_lambda_all_pairs(n, adj):
    best = None
    for s in range(n):
        for t in range(n):
            if s == t:
                continue
            f = own_maxflow(n, adj, s, t)
            if best is None or f < best:
                best = f
    return best


def own_fault_survival(n, adj, node_faults=(), arc_faults=()):
    banned_nodes = frozenset(node_faults)
    banned_arcs = frozenset(tuple(a) for a in arc_faults)
    alive = [u for u in range(n) if u not in banned_nodes]
    reach = 0
    worst = 0
    total = 0
    for s in alive:
        dist, _sigma, _order = own_bfs(n, adj, s, banned_nodes, banned_arcs)
        for v in alive:
            if v == s or dist[v] < 0:
                continue
            reach += 1
            total += dist[v]
            if dist[v] > worst:
                worst = dist[v]
    return {"reachable": reach,
            "total_alive_pairs": len(alive) * (len(alive) - 1),
            "worst_diameter": worst,
            "mean": Fraction(total, reach) if reach else Fraction(0)}


def own_reciprocal_pairs(n, adj):
    arcs = set(own_arcs(n, adj))
    cnt = 0
    for (u, v) in arcs:
        if (v, u) in arcs and u < v:
            cnt += 1
    return cnt


def own_channel_sequences(n, adj, path_fn):
    """Own CDG: (arc, vc) -> (next_arc, next_vc) over all ordered pairs."""
    channels = set()
    edges = set()
    for s in range(n):
        for d in range(n):
            if s == d:
                continue
            seq = path_fn(s, d)
            if seq is None:
                continue
            prev = None
            for ch in seq:
                channels.add(ch)
                if prev is not None:
                    edges.add((prev, ch))
                prev = ch
    return channels, edges


def own_kahn_acyclic(channels, edges):
    """Own Kahn topological sort; returns (acyclic, order_len)."""
    cadj = {ch: [] for ch in channels}
    indeg = {ch: 0 for ch in channels}
    for a, b in edges:
        cadj[a].append(b)
        indeg[b] += 1
    heap = sorted(ch for ch in channels if indeg[ch] == 0)
    order_len = 0
    while heap:
        ch = heap.pop(0)
        order_len += 1
        for nb in cadj[ch]:
            indeg[nb] -= 1
            if indeg[nb] == 0:
                heap.append(nb)
                heap.sort()
    return order_len == len(channels), order_len


TRACE_WORKLOADS = ("tp", "cp", "moe_uniform", "moe_zipf", "dp_es",
                   "compute_bound_control", "permuted_control",
                   "saturation_probe")


def own_check_trace(trace):
    """Own re-implementation of the cayley-fabric-trace/1 validator."""
    _require(isinstance(trace, dict), "trace not a dict")
    _require(trace.get("schema") == SCHEMA_TRACE, "bad schema")
    _require(trace.get("workload") in TRACE_WORKLOADS, "bad workload name")
    n = trace.get("n")
    _require(isinstance(n, int) and not isinstance(n, bool) and n > 0, "bad n")
    msgs = trace.get("messages")
    _require(isinstance(msgs, list), "messages not a list")
    seen = set()
    for m in msgs:
        _require(isinstance(m, dict), "message not a dict")
        mid = m.get("id")
        _require(isinstance(mid, int) and not isinstance(mid, bool), "bad id")
        _require(mid not in seen, "duplicate id")
        seen.add(mid)
        for key in ("src", "dst"):
            v = m.get(key)
            _require(isinstance(v, int) and not isinstance(v, bool)
                     and 0 <= v < n, "endpoint out of range")
        b = m.get("bytes")
        _require(isinstance(b, int) and not isinstance(b, bool) and b > 0,
                 "bytes not positive int")
        r = m.get("ready_ns", 0)
        _require(isinstance(r, (int, float)) and not isinstance(r, bool)
                 and r >= 0, "bad ready_ns")
        dep = m.get("dep")
        _require(dep is None or (isinstance(dep, int)
                                 and not isinstance(dep, bool)), "bad dep")
    for m in msgs:
        dep = m.get("dep")
        if dep is not None:
            _require(dep in seen, "unknown dep")
            _require(dep != m["id"], "self dep")
            _require(dep < m["id"], "dep must reference an earlier id")
    for w in trace.get("compute_windows_ns", []):
        _require(isinstance(w, (list, tuple)) and len(w) == 2, "bad window")
        _require(w[1] >= w[0] >= 0, "bad window bounds")
    return True


def own_flits(nbytes, hw):
    """Own flit-count formula (mirrors contract section 8 flit model)."""
    payload_first = hw["flit"] - hw["header"]
    if nbytes <= payload_first:
        return 1
    return 1 + -(-(nbytes - payload_first) // hw["flit"])


def own_canon_digest(obj):
    canon = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def own_sim_ring_allreduce(n, order, messages, slices):
    """Numeric simulation of a ring allreduce message list (own semantics)."""
    def slice_of_chunk(c):
        return (c - 1) % n
    acc = {u: {c: u * 1000 + slice_of_chunk(c) for c in range(n)}
           for u in order}
    held = {u: set(range(n)) for u in order}
    rs = (n - 1) * n
    for m in range(rs):
        s, p = divmod(m, n)
        msg = messages[m]
        c = (p - s) % n
        src, dst = order[p], order[(p + 1) % n]
        if msg["src"] != src or msg["dst"] != dst:
            return "structure mismatch at RS message %d" % m
        if msg["bytes"] != slices[slice_of_chunk(c)]:
            return "byte mismatch at RS message %d" % m
        if c not in held[src]:
            return "sender lacks chunk at RS message %d" % m
        acc[dst][c] = acc[dst].get(c, 0) + acc[src][c]
        held[dst].add(c)
        held[src].discard(c)
        del acc[src][c]
    for p in range(n):
        u = order[p]
        if held[u] != {(p + 1) % n}:
            return "RS final state wrong at node %d" % u
        c = (p + 1) % n
        want = sum(x * 1000 + slice_of_chunk(c) for x in order)
        if acc[u].get(c) != want:
            return "RS sum wrong at node %d" % u
    for m in range(rs, len(messages)):
        s, p = divmod(m - rs, n)
        msg = messages[m]
        c = (p - s + 1) % n
        src, dst = order[p], order[(p + 1) % n]
        if msg["src"] != src or msg["dst"] != dst:
            return "structure mismatch at AG message %d" % m
        if c not in held[src]:
            return "sender lacks chunk at AG message %d" % m
        if c in held[dst]:
            return "double delivery at AG message %d" % m
        acc[dst][c] = acc[src][c]
        held[dst].add(c)
    for u in order:
        if held[u] != set(range(n)):
            return "AG final state wrong at node %d" % u
        for c in range(n):
            want = sum(x * 1000 + slice_of_chunk(c) for x in order)
            if acc[u].get(c) != want:
                return "AG sum wrong at node %d chunk %d" % (u, c)
    return None


def own_sim_tree_allreduce(n, messages, m_bytes):
    """Numeric simulation of a tree allreduce (convergecast + broadcast)."""
    state = {u: {s: u * 1000 + s for s in range(n)} for u in range(n)}
    for m in range(n - 1):
        msg = messages[m]
        u, v = msg["src"], msg["dst"]
        if msg["bytes"] != m_bytes:
            return "convergecast byte mismatch at message %d" % m
        for s in range(n):
            if s not in state[u]:
                return "sender lacks slot at message %d" % m
            state[v][s] = state[v].get(s, 0) + state[u][s]
        state[u] = {}
    root = messages[n - 2]["dst"]
    for s in range(n):
        want = sum(x * 1000 + s for x in range(n))
        if state[root].get(s) != want:
            return "root sum wrong at slot %d" % s
    for m in range(n - 1, len(messages)):
        msg = messages[m]
        u, v = msg["src"], msg["dst"]
        if msg["bytes"] != m_bytes:
            return "broadcast byte mismatch at message %d" % m
        for s in range(n):
            if s not in state[u]:
                return "broadcast sender lacks slot at message %d" % m
            if s in state[v] and state[v][s] != state[u][s]:
                return "conflicting copy at message %d" % m
            state[v][s] = state[u][s]
    for u in range(n):
        for s in range(n):
            want = sum(x * 1000 + s for x in range(n))
            if state[u].get(s) != want:
                return "final state wrong at node %d slot %d" % (u, s)
    return None


def own_sim_halving_doubling(n, messages, m_bytes):
    """Numeric simulation of distance-doubling known-set allgather."""
    k_rounds = (n - 1).bit_length()
    known = {a: {a} for a in range(n)}
    idx = 0
    for k in range(k_rounds):
        step = (1 << k) % n
        size = 1 << k
        for a in range(n):
            msg = messages[idx]
            idx += 1
            if msg["src"] != a or msg["dst"] != (a + step) % n:
                return "structure mismatch at round %d node %d" % (k, a)
            if msg["bytes"] != size * m_bytes:
                return "byte mismatch at round %d node %d" % (k, a)
            if len(known[a]) != size:
                return "known-set size wrong at round %d node %d" % (k, a)
        snapshot = {a: set(known[a]) for a in range(n)}
        for a in range(n):
            known[a] |= snapshot[(a - step) % n]
    for a in range(n):
        if known[a] != set(range(n)):
            return "final known-set wrong at node %d" % a
    return None


# ===========================================================================
# Check harness
# ===========================================================================

class Report:
    def __init__(self):
        self.checks = []

    def check(self, group, name, ok, detail="", known_issue=None):
        entry = {"group": group, "name": name, "ok": bool(ok),
                 "detail": str(detail)[:400]}
        if known_issue:
            entry["known_issue"] = known_issue
        self.checks.append(entry)
        return ok

    def failures(self, strict=False):
        out = []
        for c in self.checks:
            if c["ok"]:
                continue
            if c.get("known_issue") and not strict:
                continue
            out.append(c)
        return out

    def warnings(self):
        return [c for c in self.checks
                if not c["ok"] and c.get("known_issue")]


def _pkg():
    """Import the package under verification (artifacts only)."""
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    from cayley_fabric import topologies, math_certs, routing, collectives
    from cayley_fabric import simulator, workloads
    return topologies, math_certs, routing, collectives, simulator, workloads


# ---- group A: witness replication ------------------------------------------

def group_witness(rep, full):
    topologies, math_certs, *_ = _pkg()
    scales = [("d_3_6.json", "cayley", 432)] if full else []
    scales.append(("d_3_5.json", "small_witness", 168))
    for fname, label, n in scales:
        on, oadj, _data = own_load_json(fname)
        oap = own_all_pairs(on, oadj)
        osplit = own_equal_split_load(on, oadj)
        t = topologies.load_interconnect(os.path.join(_SOURCE_DIR, fname))
        bap = math_certs.all_pairs_bfs(t)
        bsplit = math_certs.equal_split_arc_load(t)
        rep.check("A", "%s.own_vs_pkg.mean_hops" % label,
                  oap["mean"] == bap["mean_distance"],
                  "own=%s pkg=%s" % (oap["mean"], bap["mean_distance"]))
        rep.check("A", "%s.own_vs_pkg.peak_load" % label,
                  osplit["peak"] == bsplit["peak"],
                  "own=%s pkg=%s" % (osplit["peak"], bsplit["peak"]))
        rep.check("A", "%s.own_vs_pkg.mean_load" % label,
                  osplit["mean"] == bsplit["mean"],
                  "own=%s pkg=%s" % (osplit["mean"], bsplit["mean"]))
        rep.check("A", "%s.own_vs_pkg.diameter" % label,
                  oap["diameter"] == bap["diameter"],
                  "own=%s pkg=%s" % (oap["diameter"], bap["diameter"]))
        rep.check("A", "%s.pkg_vs_own.adjacency" % label,
                  [list(r) for r in t.out_adj] == oadj, "adjacency mismatch")
    if full:
        for label, fname, ctor in (
                ("cayley", "d_3_6.json", None),
                ("kautz", None, lambda: own_kautz(432, 3))):
            if fname:
                on, oadj, _ = own_load_json(fname)
            else:
                on, oadj = ctor()
            oap = own_all_pairs(on, oadj)
            osplit = own_equal_split_load(on, oadj)
            orec = own_reciprocal_pairs(on, oadj)
            w = WITNESS[label]
            rep.check("A", "%s.contract.mean_hops" % label,
                      oap["mean"] == w["mean_hops"],
                      "own=%s want=%s" % (oap["mean"], w["mean_hops"]))
            rep.check("A", "%s.contract.peak" % label,
                      osplit["peak"] == w["peak"],
                      "own=%s want=%s" % (osplit["peak"], w["peak"]))
            rep.check("A", "%s.contract.mean_load" % label,
                      osplit["mean"] == w["mean_load"],
                      "own=%s want=%s" % (osplit["mean"], w["mean_load"]))
            rep.check("A", "%s.contract.diameter" % label,
                      oap["diameter"] == w["diameter"],
                      "own=%s want=%s" % (oap["diameter"], w["diameter"]))
            rep.check("A", "%s.contract.reciprocal" % label,
                      orec == w["reciprocal"],
                      "own=%s want=%s" % (orec, w["reciprocal"]))
            if label == "cayley":
                rep.check("A", "cayley.contract.layers",
                          oap["layers0"] == w["layers"],
                          "own=%s want=%s" % (oap["layers0"], w["layers"]))
        vw = math_certs.verify_witness()
        rep.check("A", "pkg.verify_witness.all_ok", vw.get("ok") is True,
                  "ok=%r checks=%d" % (vw.get("ok"), len(vw.get("checks", []))))
        red = (WITNESS["cayley"]["peak"] - WITNESS["kautz"]["peak"]) \
            / WITNESS["kautz"]["peak"]
        rep.check("A", "contract.peak_reduction_exact",
                  red == Fraction(-16, 49), "own=%s want=-16/49" % red)


# ---- group B: constructors + accounting ------------------------------------

def group_constructors(rep, full):
    topologies, *_ = _pkg()

    def cmp_topo(label, own_n_adj, pkg_t):
        on, oadj = own_n_adj
        rep.check("B", "%s.n" % label, pkg_t.n == on,
                  "pkg=%s own=%s" % (pkg_t.n, on))
        rep.check("B", "%s.adjacency" % label,
                  [list(r) for r in pkg_t.out_adj] == oadj, "mismatch")
        oarcs, ogroups = own_link_groups(on, oadj)
        rep.check("B", "%s.arcs" % label, list(pkg_t.arcs) == oarcs, "mismatch")
        rep.check("B", "%s.link_groups" % label,
                  [tuple(g) for g in pkg_t.link_groups] == ogroups,
                  "pkg=%d groups own=%d" % (len(pkg_t.link_groups),
                                            len(ogroups)))
        tx, rx, wp, cg = own_budget(on, oadj, oarcs, ogroups)
        meta = pkg_t.meta

        def mval(k):
            return meta.get(k)
        rep.check("B", "%s.tx_lanes" % label,
                  (mval("tx_lanes") == tx[0]) if len(set(tx)) == 1
                  else isinstance(mval("tx_lanes"), list),
                  "pkg=%r own=%r" % (mval("tx_lanes"), tx[:4]))
        rep.check("B", "%s.rx_lanes" % label,
                  (mval("rx_lanes") == rx[0]) if len(set(rx)) == 1
                  else isinstance(mval("rx_lanes"), list),
                  "pkg=%r own=%r" % (mval("rx_lanes"), rx[:4]))
        rep.check("B", "%s.wire_pairs" % label,
                  (mval("wire_pairs") == wp[0]) if len(set(wp)) == 1
                  else isinstance(mval("wire_pairs"), list),
                  "pkg=%r own=%r" % (mval("wire_pairs"), wp[:4]))
        rep.check("B", "%s.cable_groups" % label,
                  (mval("cable_groups") == cg[0]) if len(set(cg)) == 1
                  else isinstance(mval("cable_groups"), list),
                  "pkg=%r own=%r" % (mval("cable_groups"), cg[:4]))

    cmp_topo("kautz432", own_kautz(432, 3), topologies.kautz_generalized(432, 3))
    cmp_topo("kautz168", own_kautz(168, 3), topologies.kautz_generalized(168, 3))
    cmp_topo("circulant432", own_circulant(432, (1, 7, 63)),
             topologies.circulant(432, (1, 7, 63)))
    cmp_topo("torus6x8x9", own_grid((6, 8, 9), True),
             topologies.torus((6, 8, 9)))
    cmp_topo("mesh4x7", own_grid((4, 7), False), topologies.mesh((4, 7)))
    cmp_topo("cubic432a1", own_undirected_cubic(432, 1),
             topologies.undirected_cubic(432, a=1))
    on, oadj, _ = own_load_json("d_3_6.json")
    cmp_topo("cayley_json", (on, oadj), topologies.cayley_agl23())

    for label, make in (
            ("random_regular", lambda: topologies.random_regular(64, 3, 42)),
            ("cubic_rand", lambda: topologies.undirected_cubic_random(64, 7))):
        t = make()
        n = t.n
        out_ok = all(len(t.out_adj[u]) == 3 for u in range(n))
        in_ok = all(len(t.in_adj[u]) == 3 for u in range(n))
        rep.check("B", "%s.regular_degree" % label, out_ok and in_ok,
                  "out/in degree not uniformly 3")
        t2 = make()
        rep.check("B", "%s.deterministic" % label,
                  [list(r) for r in t.out_adj] == [list(r) for r in t2.out_adj],
                  "same seed gave different graph")

    for label, fn in (
            ("kautz30_raises", lambda: topologies.kautz_generalized(30, 3)),
            ("cubic_a3_raises", lambda: topologies.undirected_cubic(432, a=3))):
        try:
            fn()
            rep.check("B", label, False, "expected ValueError, got none")
        except ValueError:
            rep.check("B", label, True, "raises ValueError as required")
        except Exception as exc:  # noqa: BLE001
            rep.check("B", label, False, "wrong exception %r" % exc)

    suite = topologies.baseline_suite(432)
    rep.check("B", "suite.size", len(suite) == 10, "n=%d" % len(suite))
    matched = [k for k, t in suite.items() if t.meta.get("budget_matched")]
    rep.check("B", "suite.matched_count", len(matched) == 6,
              "matched=%s" % sorted(matched))
    for name, t in suite.items():
        seen = [False] * t.n
        comps = 0
        for s in range(t.n):
            if seen[s]:
                continue
            comps += 1
            stack = [s]
            seen[s] = True
            while stack:
                u = stack.pop()
                for v in list(t.out_adj[u]) + list(t.in_adj[u]):
                    if not seen[v]:
                        seen[v] = True
                        stack.append(v)
        rep.check("B", "suite.%s.connected" % name, comps == 1,
                  "components=%d" % comps)


# ---- group C: math certificates --------------------------------------------

def group_certs(rep, full):
    topologies, math_certs, *_ = _pkg()

    for n, d, seed, s, t_, want in ((10, 2, 11, 9, 8, 2), (8, 2, 7, 3, 4, 2)):
        t = topologies.random_regular(n, d, seed)
        on, oadj = t.n, [list(r) for r in t.out_adj]
        own = own_maxflow(on, oadj, s, t_)
        pkg = math_certs._max_flow_unit(t, s, t_)
        rep.check("C", "maxflow.rr%d_%d_%d(%d,%d)" % (n, d, seed, s, t_),
                  own == want and pkg == want,
                  "own=%s pkg=%s want=%s" % (own, pkg, want))
        own_lam = own_lambda_all_pairs(on, oadj)
        pkg_lam = math_certs.arc_connectivity(t)
        rep.check("C", "lambda.rr%d_%d_%d" % (n, d, seed),
                  own_lam == pkg_lam,
                  "own_all_pairs=%s pkg=%s" % (own_lam, pkg_lam))

    t = topologies.circulant(12, (1, 5))
    on, oadj = t.n, [list(r) for r in t.out_adj]
    osplit = own_equal_split_load(on, oadj)
    bsplit = math_certs.equal_split_arc_load(t)
    rep.check("C", "equal_split.circulant12.peak",
              osplit["peak"] == bsplit["peak"],
              "own=%s pkg=%s" % (osplit["peak"], bsplit["peak"]))
    rep.check("C", "equal_split.circulant12.mean",
              osplit["mean"] == bsplit["mean"],
              "own=%s pkg=%s" % (osplit["mean"], bsplit["mean"]))
    rep.check("C", "equal_split.circulant12.total_hops",
              osplit["total_hops"] == bsplit["total_hops"],
              "own=%s pkg=%s" % (osplit["total_hops"], bsplit["total_hops"]))
    rep.check("C", "equal_split.circulant12.per_arc",
              all(osplit["loads"][a] == bsplit["arc_loads"][a]
                  for a in osplit["loads"]), "per-arc mismatch")

    oap = own_all_pairs(on, oadj)
    bap = math_certs.all_pairs_bfs(t)
    rep.check("C", "bfs.circulant12.mean", oap["mean"] == bap["mean_distance"],
              "own=%s pkg=%s" % (oap["mean"], bap["mean_distance"]))
    rep.check("C", "bfs.circulant12.diameter",
              oap["diameter"] == bap["diameter"],
              "own=%s pkg=%s" % (oap["diameter"], bap["diameter"]))
    rep.check("C", "bfs.circulant12.layers",
              oap["layers0"] == bap["layers"],
              "own=%s pkg=%s" % (oap["layers0"], bap["layers"]))

    ofs = own_fault_survival(on, oadj, node_faults=(3,))
    bfs_ = math_certs.fault_survival(t, node_faults=(3,))
    rep.check("C", "fault.circulant12.node3.reachable",
              ofs["reachable"] == bfs_["reachable_pairs"],
              "own=%s pkg=%s" % (ofs["reachable"], bfs_["reachable_pairs"]))
    rep.check("C", "fault.circulant12.node3.worst_diam",
              ofs["worst_diameter"] == bfs_["worst_diameter"],
              "own=%s pkg=%s" % (ofs["worst_diameter"], bfs_["worst_diameter"]))
    ofs2 = own_fault_survival(on, oadj, arc_faults=((0, 1),))
    bfs2 = math_certs.fault_survival(t, arc_faults=((0, 1),))
    rep.check("C", "fault.circulant12.arc01.reachable",
              ofs2["reachable"] == bfs2["reachable_pairs"],
              "own=%s pkg=%s" % (ofs2["reachable"], bfs2["reachable_pairs"]))

    if full:
        cay = topologies.cayley_agl23()
        on, oadj = cay.n, [list(r) for r in cay.out_adj]
        own_vals = set(own_maxflow(on, oadj, 0, d) for d in range(1, on))
        rep.check("C", "lambda.cayley.source0_all_sinks",
                  own_vals == {3} and math_certs.arc_connectivity(cay) == 3,
                  "own=%s pkg=%s" % (sorted(own_vals),
                                     math_certs.arc_connectivity(cay)))
        ofs = own_fault_survival(on, oadj, node_faults=(0,))
        bfs_ = math_certs.fault_survival(cay, node_faults=(0,))
        rep.check("C", "fault.cayley.node0.reachable",
                  ofs["reachable"] == bfs_["reachable_pairs"] == 185330,
                  "own=%s pkg=%s want=185330"
                  % (ofs["reachable"], bfs_["reachable_pairs"]))
        rep.check("C", "fault.cayley.node0.worst_diam",
                  ofs["worst_diameter"] == bfs_["worst_diameter"] == 7,
                  "own=%s pkg=%s want=7"
                  % (ofs["worst_diameter"], bfs_["worst_diameter"]))
        kau = topologies.kautz_generalized(432, 3)
        kon, kodj = kau.n, [list(r) for r in kau.out_adj]
        osplit = own_equal_split_load(kon, kodj)
        bsplit = math_certs.equal_split_arc_load(kau)
        rep.check("C", "equal_split.kautz432.peak",
                  osplit["peak"] == bsplit["peak"] == Fraction(2303, 2),
                  "own=%s pkg=%s" % (osplit["peak"], bsplit["peak"]))


# ---- group D: routing -------------------------------------------------------

def group_routing(rep, full):
    topologies, _mc, routing, *_ = _pkg()

    t = topologies.circulant(12, (1, 5))
    n, adj = t.n, [list(r) for r in t.out_adj]
    ina = own_in_adj(n, adj)
    table = routing.build_routing(t, "minhop_vc")

    def own_minhop_path(s, d):
        dist, _sigma, _order = own_bfs(n, adj, s)
        if dist[d] < 0:
            return None
        path = [d]
        cur = d
        while cur != s:
            cands = [v for v in ina[cur] if dist[v] == dist[cur] - 1]
            cur = min(cands)
            path.append(cur)
        path.reverse()
        return path

    # own shortest-path length must equal the package path length everywhere
    len_mismatch = 0
    for s in range(n):
        for d in range(n):
            if s == d:
                continue
            p = table.path(s, d)
            own_p = own_minhop_path(s, d)
            if (p is None) != (own_p is None):
                len_mismatch += 1
            elif p is not None and len(p) != len(own_p):
                len_mismatch += 1
    rep.check("D", "minhop.path_lengths_match_own_bfs", len_mismatch == 0,
              "%d length mismatches" % len_mismatch)

    # paths must be valid (endpoints, real arcs), shortest, and deterministic
    invalid = 0
    nondeterministic = 0
    arc_set = set(own_arcs(n, adj))
    for s in range(n):
        for d in range(n):
            if s == d:
                continue
            dist, _sigma, _order = own_bfs(n, adj, s)
            p1 = table.path(s, d)
            p2 = table.path(s, d)
            if p1 != p2:
                nondeterministic += 1
                continue
            if p1 is None:
                if dist[d] >= 0:
                    invalid += 1
                continue
            if (p1[0] != s or p1[-1] != d or len(p1) - 1 != dist[d]
                    or any((p1[i], p1[i + 1]) not in arc_set
                           for i in range(len(p1) - 1))):
                invalid += 1
    rep.check("D", "minhop.paths_valid_shortest_deterministic",
              invalid == 0 and nondeterministic == 0,
              "invalid=%d nondeterministic=%d" % (invalid, nondeterministic))

    bad_vc = 0
    for s in range(n):
        for d in range(n):
            if s == d:
                continue
            p = table.path(s, d)
            hops = len(p) - 1
            for i in range(hops):
                if table.vc_of_hop(i, hops) != i:
                    bad_vc += 1
    rep.check("D", "minhop.vc_of_hop_eq_hopindex", bad_vc == 0,
              "%d bad VC assignments" % bad_vc)

    for tname, t in (("circulant12", topologies.circulant(12, (1, 5))),
                     ("mesh2x3", topologies.mesh((2, 3))),
                     ("torus3x4", topologies.torus((3, 4)))):
        n2, adj2 = t.n, [list(r) for r in t.out_adj]
        policies = ["minhop_vc", "up_down"]
        if t.meta.get("dims"):
            policies.append("dim_order")
        for policy in policies:
            try:
                tab = routing.build_routing(t, policy)
            except ValueError:
                continue
            cert = routing.certify_cdg_acyclic(t, tab)

            def seq_fn(s, d, tab=tab):
                p = tab.path(s, d)
                if p is None:
                    return None
                hops = len(p) - 1
                return tuple(((p[i], p[i + 1]), tab.vc_of_hop(i, hops))
                             for i in range(hops))
            chans, edges = own_channel_sequences(n2, adj2, seq_fn)
            own_acyclic, _olen = own_kahn_acyclic(chans, edges)
            rep.check("D", "cdg.%s.%s.acyclic_agree" % (tname, policy),
                      own_acyclic == cert["acyclic"] == True,
                      "own=%s pkg=%s" % (own_acyclic, cert["acyclic"]))
            own_min_vcs = 0
            for _a, vc in chans:
                own_min_vcs = max(own_min_vcs, vc + 1)
            rep.check("D", "cdg.%s.%s.min_vcs_agree" % (tname, policy),
                      own_min_vcs == cert["min_vcs"],
                      "own=%s pkg=%s" % (own_min_vcs, cert["min_vcs"]))

    mesh = topologies.mesh((2, 3))

    class OwnCyclicTable:
        policy = "own_synthetic_cyclic"
        faults = frozenset()

        def __init__(self, t):
            self.t = t

        def channel_sequence(self, src, dst, faults=frozenset(), use_cache=True):
            cyc = {(0, 4): [((0, 1), 0), ((1, 4), 0)],
                   (1, 3): [((1, 4), 0), ((4, 3), 0)],
                   (4, 0): [((4, 3), 0), ((3, 0), 0)],
                   (3, 1): [((3, 0), 0), ((0, 1), 0)]}
            if (src, dst) in cyc:
                return tuple(cyc[(src, dst)])
            return None

    cert = routing.certify_cdg_acyclic(mesh, OwnCyclicTable(mesh))
    rep.check("D", "cdg.synthetic_cycle.rejected",
              cert["acyclic"] is False and bool(cert["witness_cycle"]),
              "acyclic=%r witness=%r" % (cert["acyclic"],
                                         cert["witness_cycle"]))
    chans, edges = own_channel_sequences(
        6, [list(r) for r in mesh.out_adj],
        lambda s, d: OwnCyclicTable(mesh).channel_sequence(s, d))
    own_acyclic, _ = own_kahn_acyclic(chans, edges)
    rep.check("D", "cdg.synthetic_cycle.own_detects", own_acyclic is False,
              "own kahn says acyclic=%s" % own_acyclic)

    t = topologies.circulant(12, (1, 5))
    tab = routing.build_routing(t, "minhop_vc")
    failed = sorted(t.arcs)[0]
    t2 = routing.reroute_single_fault(t, tab, failed)
    uses_failed = 0
    for s in range(t.n):
        for d in range(t.n):
            if s == d:
                continue
            p = t2.path(s, d)
            if p is None:
                continue
            for i in range(len(p) - 1):
                if (p[i], p[i + 1]) == failed:
                    uses_failed += 1
    cert2 = routing.certify_cdg_acyclic(t, t2)
    rep.check("D", "reroute.avoids_failed_arc", uses_failed == 0,
              "%d paths still use %s" % (uses_failed, failed))
    rep.check("D", "reroute.recertifies_acyclic", cert2["acyclic"] is True,
              "acyclic=%r" % cert2["acyclic"])
    fs = t2.fault_stats
    rep.check("D", "reroute.fault_stats_sane",
              fs is not None and fs["worst_hop_inflation"] >= 0
              and fs["newly_unreachable_pairs"] == 0,
              "stats=%r" % (fs,))

    try:
        table.vc_of_hop(0, 999)
        rep.check("D", "vc_of_hop.rejects_bad_pathlen", False, "no raise")
    except ValueError:
        rep.check("D", "vc_of_hop.rejects_bad_pathlen", True, "raises")

    if full:
        cay = topologies.cayley_agl23()
        tab = routing.build_routing(cay, "minhop_vc")
        cert = routing.certify_cdg_acyclic(cay, tab)
        rep.check("D", "cdg.cayley432.minhop_acyclic",
                  cert["acyclic"] is True and cert["min_vcs"] == 6
                  and cert["unreachable_pairs"] == 0,
                  "acyclic=%r min_vcs=%r unreach=%r"
                  % (cert["acyclic"], cert["min_vcs"],
                     cert["unreachable_pairs"]))
        tab2 = routing.build_routing(cay, "up_down")
        cert2 = routing.certify_cdg_acyclic(cay, tab2)
        rep.check("D", "cdg.cayley432.updown_acyclic",
                  cert2["acyclic"] is True and cert2["min_vcs"] == 2,
                  "acyclic=%r min_vcs=%r" % (cert2["acyclic"],
                                             cert2["min_vcs"]))


# ---- group E: collectives ---------------------------------------------------

def group_collectives(rep, full):
    topologies, _mc, routing, collectives, *_ = _pkg()

    for n in ((5, 8, 12) if not full else (5, 8, 12, 17, 24)):
        t = topologies.circulant(n, (1, 2) if n > 3 else (1,))
        tab = routing.build_routing(t, "minhop_vc")
        m = n * 5 + 2
        slices = [m // n + (1 if i < m % n else 0) for i in range(n)]

        msgs, b = collectives.allreduce(t, tab, m, "ring")
        order = ([msg["src"] for msg in msgs[:n]]
                 if b.get("ring_mode") == "physical" else list(range(n)))
        err = own_sim_ring_allreduce(n, order, msgs, slices)
        rep.check("E", "ring_allreduce.n%d.numeric" % n, err is None,
                  err or "ok mode=%s" % b.get("ring_mode"))
        rep.check("E", "ring_allreduce.n%d.total_bytes" % n,
                  b["total_bytes"] == 2 * (n - 1) * m,
                  "got=%d want=%d" % (b["total_bytes"], 2 * (n - 1) * m))

        msgs, b = collectives.allreduce(t, tab, m, "tree")
        err = own_sim_tree_allreduce(n, msgs, m)
        rep.check("E", "tree_allreduce.n%d.numeric" % n, err is None,
                  err or "ok")

        msgs, b = collectives.allreduce(t, tab, m, "halving_doubling")
        err = own_sim_halving_doubling(n, msgs, m)
        rep.check("E", "halving_doubling.n%d.numeric" % n, err is None,
                  err or "ok")
        k = (n - 1).bit_length()
        rep.check("E", "halving_doubling.n%d.total_bytes" % n,
                  b["total_bytes"] == n * ((1 << k) - 1) * m,
                  "got=%d want=%d" % (b["total_bytes"],
                                      n * ((1 << k) - 1) * m))

        msgs, b = collectives.allreduce(t, tab, m, "cayley_multitree")
        rep.check("E", "multitree.n%d.total_bytes" % n,
                  b["total_bytes"] == 2 * (n - 1) * m,
                  "got=%d want=%d" % (b["total_bytes"], 2 * (n - 1) * m))

        rs_msgs, rs_b = collectives.reduce_scatter(t, tab, m, "ring")
        ag_msgs, ag_b = collectives.allgather(t, tab, m, "ring")
        rep.check("E", "rs_ag.n%d.combined_bytes" % n,
                  rs_b["total_bytes"] + ag_b["total_bytes"]
                  == 2 * (n - 1) * m,
                  "rs=%d ag=%d" % (rs_b["total_bytes"], ag_b["total_bytes"]))

    t = topologies.circulant(8, (1, 3))
    tab = routing.build_routing(t, "minhop_vc")
    for bad_m in (0, 3, 7):
        try:
            collectives.allreduce(t, tab, bad_m, "ring")
            rep.check("E", "guard.M%d_raises" % bad_m, False, "no raise")
        except ValueError:
            rep.check("E", "guard.M%d_raises" % bad_m, True, "raises")
    try:
        collectives.allreduce(t, tab, 8, "ring")
        rep.check("E", "guard.M_eq_n_ok", True, "boundary ok")
    except ValueError:
        rep.check("E", "guard.M_eq_n_ok", False, "boundary raised")

    z1 = collectives.zipf_traffic(16, 10000, alpha=1, hot_experts=3,
                                  hot_boost=1, seed=5)
    z2 = collectives.zipf_traffic(16, 10000, alpha=1, hot_experts=3,
                                  hot_boost=1, seed=5)
    z3 = collectives.zipf_traffic(16, 10000, alpha=1, hot_experts=3,
                                  hot_boost=5, seed=5)
    rep.check("E", "zipf.deterministic", z1 == z2, "same seed differs")
    rep.check("E", "zipf.total_exact",
              sum(sum(r) for r in z1) == 10000, "total mismatch")
    cols1 = [sum(z1[i][j] for i in range(16)) for j in range(16)]
    cols3 = [sum(z3[i][j] for i in range(16)) for j in range(16)]
    rows1 = [sum(r) for r in z1]
    rep.check("E", "zipf.row_spread_le_n",
              max(rows1) - min(rows1) <= 16,
              "spread=%d" % (max(rows1) - min(rows1)))
    hot1 = sorted(range(16), key=lambda j: -cols1[j])[:3]
    rep.check("E", "zipf.hot_boost_concentrates",
              sum(cols3[j] for j in hot1) > sum(cols1[j] for j in hot1),
              "hot cols boost=1: %s boost=5: %s"
              % ([cols1[j] for j in hot1], [cols3[j] for j in hot1]))

    traffic = [[0] * 8 for _ in range(8)]
    for i in range(8):
        for j in range(8):
            if i != j:
                traffic[i][j] = 100
    msgs, b = collectives.alltoall(t, tab, traffic)
    rep.check("E", "alltoall.offdiag.total",
              b["total_bytes"] == 100 * 8 * 7, "got=%d" % b["total_bytes"])
    rep.check("E", "alltoall.offdiag.lb_sound",
              b["peak_arc_bytes_lb"] <= b["schedule_peak_arc_bytes"],
              "lb=%d actual=%d" % (b["peak_arc_bytes_lb"],
                                   b["schedule_peak_arc_bytes"]))
    diag = [[0] * 8 for _ in range(8)]
    for i in range(8):
        diag[i][i] = 1000
    msgs, b = collectives.alltoall(t, tab, diag)
    lb_sound = b["peak_arc_bytes_lb"] <= b["schedule_peak_arc_bytes"]
    rep.check("E", "alltoall.diagonal.lb_sound", lb_sound,
              "lb=%d actual=%d (diagonal bytes never cross arcs; F8 fixed)"
              % (b["peak_arc_bytes_lb"], b["schedule_peak_arc_bytes"]))
    rep.check("E", "alltoall.diagonal.total_includes_diag",
              b["total_bytes"] == 8000, "got=%d" % b["total_bytes"])

    msgs, b = collectives.allreduce(t, tab, 64, "ring")
    trace = {"schema": SCHEMA_TRACE, "workload": "saturation_probe",
             "n": t.n, "hw_arm": "chiplet", "messages": msgs,
             "compute_windows_ns": []}
    try:
        own_check_trace(trace)
        rep.check("E", "schedules.schema_valid", True, "ok")
    except VerifyError as exc:
        rep.check("E", "schedules.schema_valid", False, str(exc))


# ---- group F: workloads ------------------------------------------------------

def group_workloads(rep, full):
    *_, workloads = _pkg()

    scales = (432, 168) if full else (168,)
    for n in scales:
        traces = workloads.traces_for_scale(n)
        for tr in traces:
            try:
                own_check_trace(tr)
                ok, detail = True, "ok"
            except VerifyError as exc:
                ok, detail = False, str(exc)
            rep.check("F", "schema.n%d.%s" % (n, tr["workload"]), ok, detail)
        traces2 = workloads.traces_for_scale(n)
        d1 = [own_canon_digest(t) for t in traces]
        d2 = [own_canon_digest(t) for t in traces2]
        rep.check("F", "determinism.n%d" % n, d1 == d2, "digest mismatch")
        by = {t["workload"]: t for t in traces}
        rep.check("F", "moe_equal_bytes.n%d" % n,
                  by["moe_uniform"]["bounds"]["total_bytes"]
                  == by["moe_zipf"]["bounds"]["total_bytes"],
                  "uniform=%d zipf=%d"
                  % (by["moe_uniform"]["bounds"]["total_bytes"],
                     by["moe_zipf"]["bounds"]["total_bytes"]))
        for tr in traces:
            no_self = all(m["src"] != m["dst"] for m in tr["messages"])
            rep.check("F", "no_self_msgs.n%d.%s" % (n, tr["workload"]),
                      no_self, "self message present")
        for tr in traces:
            tx = [0] * tr["n"]
            for m in tr["messages"]:
                tx[m["src"]] += m["bytes"]
            busiest = max(tx) if tx else 0
            lb = Fraction(busiest, 3 * 4) + 120
            rep.check("F", "lb.n%d.%s" % (n, tr["workload"]),
                      tr["bounds"]["e2e_lb_ns"] == int(lb),
                      "trace=%d own=%d" % (tr["bounds"]["e2e_lb_ns"],
                                           int(lb)))
        tp = by["tp"]
        if n % 8 == 0:
            in_group = all(m["src"] // 8 == m["dst"] // 8
                           for m in tp["messages"])
            rep.check("F", "tp.groups_local.n%d" % n, in_group,
                      "cross-group TP message present")
        dep_ok = all(m["dep"] is not None for m in tp["messages"]
                     if m["ready_ns"] > 0)
        rep.check("F", "tp.layer_dep_chains.n%d" % n, dep_ok,
                  "layer>0 message without dep")
        cb = by["compute_bound_control"]
        rep.check("F", "control.window.n%d" % n,
                  cb["compute_windows_ns"] == [[0, 5000000]],
                  "windows=%r" % cb["compute_windows_ns"])
        pc = by["permuted_control"]
        rep.check("F", "permuted.placement.n%d" % n,
                  pc.get("placement") == "permuted:20261231",
                  "placement=%r" % pc.get("placement"))
        rep.check("F", "permuted.comm_dominant_window.n%d" % n,
                  pc["compute_windows_ns"][0][1] <= 2000,
                  "window=%r" % pc["compute_windows_ns"])


# ---- group G: simulator ------------------------------------------------------

def _own_hops(n, adj, s, d):
    dist, _sigma, _order = own_bfs(n, adj, s)
    return dist[d]


def group_simulator(rep, full):
    topologies, _mc, routing, _c, simulator, workloads = _pkg()

    t = topologies.circulant(12, (1, 5))
    n, adj = t.n, [list(r) for r in t.out_adj]
    ina = own_in_adj(n, adj)
    tab = routing.build_routing(t, "minhop_vc")
    hw = dict(CHIPLET)
    placement = simulator.placement_for(t, "row_major")

    direct = [(u, v) for u in range(n) for v in adj[u]][:8]
    messages = []
    for i, (u, v) in enumerate(direct):
        messages.append({"id": i, "src": u, "dst": v,
                         "bytes": 100 + 64 * i, "ready_ns": i * 1000000,
                         "dep": None})
    trace = {"schema": SCHEMA_TRACE, "workload": "saturation_probe",
             "n": n, "hw_arm": "chiplet", "messages": messages,
             "compute_windows_ns": []}
    res = simulator.simulate(t, tab, trace, simulator.CHIPLET, placement,
                             vc_provisioned=6)

    total_bytes = sum(m["bytes"] for m in messages)
    rep.check("G", "sim.payload_conservation",
              res["payload_bytes_delivered"] == total_bytes,
              "got=%d want=%d" % (res["payload_bytes_delivered"], total_bytes))
    own_flits_total = sum(own_flits(m["bytes"], hw) for m in messages)
    rep.check("G", "sim.flit_count",
              res["n_flits_created"] == own_flits_total,
              "got=%d want=%d" % (res["n_flits_created"], own_flits_total))

    pos = placement["pos"]

    def manhattan(a, b):
        return sum(abs(x - y) for x, y in zip(a, b))

    own_wire_bytes = 0
    own_serdes_bits = 0
    own_router_flits = 0
    own_wire_energy = 0.0
    own_latencies = []
    flit_time = hw["flit"] / hw["lane"]
    for m in messages:
        dist, parent, _order = own_bfs_parent(n, adj, m["src"])
        hops = dist[m["dst"]]
        nf = own_flits(m["bytes"], hw)
        own_wire_bytes += nf * hops * hw["flit"]
        own_serdes_bits += nf * hops * hw["flit"] * 8
        own_router_flits += nf * (hops - 1)
        path = [m["dst"]]
        cur = m["dst"]
        while cur != m["src"]:
            cur = parent[cur]
            path.append(cur)
        path.reverse()
        for i in range(len(path) - 1):
            arc = (path[i], path[i + 1])
            length = manhattan(pos[arc[0]], pos[arc[1]]) * hw["pitch"] \
                + hw["slack"]
            own_wire_energy += (nf * hw["flit"] * 8) * hw["wire"] * length
        if hops == 1:
            length = manhattan(pos[m["src"]], pos[m["dst"]]) * hw["pitch"] \
                + hw["slack"]
            own_latencies.append(nf * flit_time + length * hw["prop"]
                                 + hw["pipeline"])
    rep.check("G", "sim.wire_bytes",
              res["wire_bytes"] == own_wire_bytes,
              "got=%d want=%d" % (res["wire_bytes"], own_wire_bytes))
    tol = 1e-6
    rep.check("G", "sim.serdes_tx_energy",
              abs(res["energy_pj"]["serdes_tx"]
                  - own_serdes_bits * hw["serdes_tx"])
              <= tol * max(1.0, own_serdes_bits * hw["serdes_tx"]),
              "got=%r want=%r" % (res["energy_pj"]["serdes_tx"],
                                  own_serdes_bits * hw["serdes_tx"]))
    rep.check("G", "sim.serdes_rx_energy",
              abs(res["energy_pj"]["serdes_rx"]
                  - own_serdes_bits * hw["serdes_rx"])
              <= tol * max(1.0, own_serdes_bits * hw["serdes_rx"]),
              "got=%r want=%r" % (res["energy_pj"]["serdes_rx"],
                                  own_serdes_bits * hw["serdes_rx"]))
    rep.check("G", "sim.router_energy",
              abs(res["energy_pj"]["router"]
                  - own_router_flits * hw["router"])
              <= tol * max(1.0, own_router_flits * hw["router"]),
              "got=%r want=%r" % (res["energy_pj"]["router"],
                                  own_router_flits * hw["router"]))
    rep.check("G", "sim.wire_energy",
              abs(res["energy_pj"]["wire"] - own_wire_energy)
              <= tol * max(1.0, own_wire_energy),
              "got=%r want=%r" % (res["energy_pj"]["wire"], own_wire_energy))
    rep.check("G", "sim.vcs_charged_ge_provisioned",
              res["vcs_charged"] >= 6
              and res["vcs_charged"] >= res["vcs_used_observed"],
              "charged=%r observed=%r" % (res["vcs_charged"],
                                          res["vcs_used_observed"]))
    n_arcs = len(t.arcs)
    own_buffer = n_arcs * res["vcs_charged"] * hw["vc_buf"]
    rep.check("G", "sim.buffer_bytes",
              res["buffer_bytes_provisioned"] == own_buffer,
              "got=%d want=%d" % (res["buffer_bytes_provisioned"],
                                  own_buffer))
    own_leak = own_buffer / 1024.0 * hw["leak"] * res["makespan_ns"]
    rep.check("G", "sim.leakage_energy",
              abs(res["energy_pj"]["leakage"] - own_leak)
              <= tol * max(1.0, abs(own_leak)),
              "got=%r want=%r" % (res["energy_pj"]["leakage"], own_leak))
    if len(own_latencies) == len(messages):
        lat = sorted(own_latencies)
        k = len(lat)

        def own_pct(p):
            rank = int(math.ceil(p / 100.0 * k)) - 1
            return lat[max(0, min(k - 1, rank))]
        rep.check("G", "sim.p50", abs(res["p50_ns"] - own_pct(50)) <= tol,
                  "got=%r want=%r" % (res["p50_ns"], own_pct(50)))
        rep.check("G", "sim.p99", abs(res["p99_ns"] - own_pct(99)) <= tol,
                  "got=%r want=%r" % (res["p99_ns"], own_pct(99)))
        rep.check("G", "sim.max", abs(res["max_ns"] - lat[-1]) <= tol,
                  "got=%r want=%r" % (res["max_ns"], lat[-1]))
        rep.check("G", "sim.mean",
                  abs(res["mean_ns"] - sum(lat) / k) <= tol,
                  "got=%r want=%r" % (res["mean_ns"], sum(lat) / k))
    else:
        rep.check("G", "sim.percentile_trace_constructed", False,
                  "own latency model did not cover all messages")
    res2 = simulator.simulate(t, tab, trace, simulator.CHIPLET, placement,
                              vc_provisioned=6)
    rep.check("G", "sim.determinism",
              own_canon_digest(res) == own_canon_digest(res2),
              "result digests differ")
    rep.check("G", "sim.full_delivery_no_deadlock",
              res["delivered_messages"] == len(messages)
              and res["deadlock_detected"] is False,
              "delivered=%d/%d deadlock=%r"
              % (res["delivered_messages"], len(messages),
                 res["deadlock_detected"]))

    mesh = topologies.mesh((2, 2))

    class OwnCyclicSimTable:
        """4-cycle buffer-hold table on mesh(2,2): 0->1->3->2->0."""

        policy = "own_cyclic"
        faults = frozenset()

        def __init__(self, t):
            self.t = t

        def path(self, src, dst, faults=frozenset()):
            # 4 messages whose channels form a hold-and-wait cycle on the
            # mesh(2,2) ring 0-1-3-2-0, all on VC 0:
            #   (0,1)rxbuf -> wants (1,3); (1,3)rxbuf -> wants (3,2);
            #   (3,2)rxbuf -> wants (2,0); (2,0)rxbuf -> wants (0,1)
            cyc = {(0, 3): [0, 1, 3], (1, 2): [1, 3, 2],
                   (3, 0): [3, 2, 0], (2, 1): [2, 0, 1]}
            p = cyc.get((src, dst))
            return list(p) if p else None

        def vc_of_hop(self, hop_index, path_len):
            return 0

    big = 64 * 70
    dm = [{"id": i, "src": s, "dst": d, "bytes": big, "ready_ns": 0,
           "dep": None}
          for i, (s, d) in enumerate(((0, 3), (1, 2), (3, 0), (2, 1)))]
    dtrace = {"schema": SCHEMA_TRACE, "workload": "saturation_probe",
              "n": 4, "hw_arm": "chiplet", "messages": dm,
              "compute_windows_ns": []}
    try:
        dres = simulator.simulate(mesh, OwnCyclicSimTable(mesh), dtrace,
                                  simulator.CHIPLET,
                                  simulator.placement_for(mesh, "row_major"))
        rep.check("G", "sim.deadlock_injection_detected",
                  dres["deadlock_detected"] is True
                  or dres["undelivered_messages"] > 0,
                  "deadlock=%r undelivered=%d"
                  % (dres["deadlock_detected"],
                     dres["undelivered_messages"]))
    except Exception as exc:  # noqa: BLE001
        rep.check("G", "sim.deadlock_injection_detected", False,
                  "raised %r" % exc)

    e2es = []
    for t2 in (topologies.circulant(12, (1, 5)),
               topologies.kautz_generalized(12, 2)):
        tab2 = routing.build_routing(t2, "minhop_vc")
        tr = workloads.compute_bound_control_trace(12)
        r2 = simulator.simulate(t2, tab2, tr, simulator.CHIPLET,
                                simulator.placement_for(t2, "row_major"),
                                vc_provisioned=6)
        wins = tr["compute_windows_ns"]
        e2e = max([r2["makespan_ns"]] + [w[1] for w in wins])
        e2es.append(e2e)
    rep.check("G", "sim.compute_bound_e2e_identical",
              len(set(e2es)) == 1 and e2es[0] == 5000000,
              "e2es=%r" % e2es)

    sp = simulator.saturation_probe(t, tab, simulator.CHIPLET, placement,
                                    msgs_per_node=2, msg_bytes=1024,
                                    vc_provisioned=6)
    rep.check("G", "sim.saturation_delivers_all",
              sp["delivered_messages"] == t.n * 2
              and sp["deadlock_detected"] is False,
              "delivered=%d deadlock=%r"
              % (sp["delivered_messages"], sp["deadlock_detected"]))
    rep.check("G", "sim.saturation_util_le_1",
              sp["arc_util_max"] <= 1.0 + 1e-9,
              "util_max=%r" % sp["arc_util_max"])

    class FakeTopo:
        meta = {"tx_lanes": [2, 3, 3], "rx_lanes": 3, "wire_pairs": 6,
                "cable_groups": 6}

    bv = simulator._budget_vector(FakeTopo())
    rep.check("G", "sim.budget_vector_list_is_none", bv[0] is None,
              "got=%r" % (bv,))


# ---- group H: hygiene (light; full AST lint lives in run_r4.py) -------------

def group_hygiene(rep):
    bad = []
    for fname in sorted(os.listdir(_HERE)):
        if not fname.endswith(".py"):
            continue
        path = os.path.join(_HERE, fname)
        with open(path, "r", encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src)
        n_assert = sum(1 for node in ast.walk(tree)
                       if isinstance(node, ast.Assert))
        if n_assert:
            bad.append("%s:%d assert" % (fname, n_assert))
        abs_marker = "/" + "home" + "/"  # built to avoid self-matching
        if abs_marker in src:
            bad.append("%s: absolute path" % fname)
    rep.check("H", "no_bare_assert_no_abs_paths", not bad,
              "; ".join(bad) if bad else "clean")
    pycache = []
    for dirpath, dirnames, _filenames in os.walk(_ROOT):
        for d in dirnames:
            if d == "__pycache__":
                pycache.append(os.path.join(dirpath, d))
    rep.check("H", "no_pycache_dirs", not pycache,
              "; ".join(pycache) if pycache else "clean")


# ===========================================================================
# CLI
# ===========================================================================

GROUPS = (("A", group_witness), ("B", group_constructors),
          ("C", group_certs), ("D", group_routing),
          ("E", group_collectives), ("F", group_workloads),
          ("G", group_simulator), ("H", group_hygiene))


def run_all(full=False, strict=False):
    rep = Report()
    for name, fn in GROUPS:
        if name == "H":
            fn(rep)
        else:
            fn(rep, full)
    failures = rep.failures(strict=strict)
    warnings = rep.warnings()
    return {
        "schema": "cayley-fabric-verify/1",
        "mode": "full" if full else "quick",
        "strict": strict,
        "n_checks": len(rep.checks),
        "n_failures": len(failures),
        "n_warnings": len(warnings),
        "ok": not failures,
        "failures": failures,
        "warnings": warnings,
        "checks": rep.checks,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="cayley_fabric.verify_fabric",
        description="Independent zero-shared-code verifier.")
    parser.add_argument("--full", action="store_true",
                        help="include n=432 witness replication (slow)")
    parser.add_argument("--strict", action="store_true",
                        help="treat known issues (e.g. F8) as failures")
    parser.add_argument("--out", default=None, help="write report JSON here")
    args = parser.parse_args(argv)
    try:
        report = run_all(full=args.full, strict=args.strict)
    except VerifyError as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 2
    text = json.dumps(report, indent=1, sort_keys=True) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
    sys.stdout.write("verify_fabric: %d checks, %d failures, %d warnings -> %s\n"
                     % (report["n_checks"], report["n_failures"],
                        report["n_warnings"],
                        "OK" if report["ok"] else "FAIL"))
    for f in report["failures"]:
        sys.stdout.write("FAIL [%s] %s: %s\n"
                         % (f["group"], f["name"], f["detail"]))
    for w in report["warnings"]:
        sys.stdout.write("WARN [%s] %s: %s (known issue %s)\n"
                         % (w["group"], w["name"], w["detail"],
                            w.get("known_issue")))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

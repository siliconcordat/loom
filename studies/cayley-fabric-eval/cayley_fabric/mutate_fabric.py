"""cayley_fabric/mutate_fabric.py: in-memory mutation testing suite.

Interface: INTERFACE_CONTRACT.md section 1.

Discipline: ``0`` temp files, ``0`` source mutation, ``>=50``
mutants, ``0`` survivors, ``0`` misattributed. Every mutant is applied to the
source TEXT in memory, compiled and exec'd into a throwaway module object
registered under a synthetic name in ``sys.modules`` — the files on disk are
never touched and no bytecode is written (compile+exec from string). Real
sibling modules are imported normally, so each mutant isolates exactly one
file's behavior.

Kill logic: each mutant declares the test ids intended to kill it. The full
applicable test battery runs against (a) the REAL module once (baseline
sanity — a failing baseline test is a verifier bug, not a kill) and (b) the
mutant module. A mutant is KILLED iff at least one applicable test fails on
it; MISATTRIBUTED iff it is killed but none of the killing tests is in its
intended set. Exit codes: 0 = (>=50 mutants AND 0 survivors AND 0
misattributed AND baseline clean), 1 = otherwise, 2 = usage error.

Mutant classes include the adversarial regressions found during this
audit: F1 (max-flow reverse-residual traversal), F2 (VT inferred from
degree), F3 (kautz silent degree drop), F5 (VC charging ignores certified
min_vcs), F7 (disconnected cubic jump), E1 (M<n guard removed), and the
identity-vs-equality channel-key comparison class.

Hygiene: pure stdlib, no bare ``assert``, no absolute paths, deterministic.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import types
from fractions import Fraction

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)

if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from .verify_fabric import (  # own zero-shared-code helpers (my own file)
    CHIPLET,
    own_all_pairs,
    own_arcs,
    own_bfs,
    own_bfs_parent,
    own_canon_digest,
    own_check_trace,
    own_circulant,
    own_equal_split_load,
    own_fault_survival,
    own_flits,
    own_grid,
    own_in_adj,
    own_kahn_acyclic,
    own_kautz,
    own_link_groups,
    own_maxflow,
    own_sim_halving_doubling,
    own_sim_ring_allreduce,
    own_sim_tree_allreduce,
    own_undirected_cubic,
)

SCHEMA_TRACE = "cayley-fabric-trace/1"


class MutantError(Exception):
    """Mutation machinery error (bad target string, load failure)."""


class TestFailure(Exception):
    """A kill test detected the mutant (or a baseline misbehavior)."""


def expect(cond, msg):
    if not cond:
        raise TestFailure(msg)


# ---------------------------------------------------------------------------
# In-memory mutant loading (0 temp files, 0 source mutation)
# ---------------------------------------------------------------------------

def load_mutant(idx, filename, old, new):
    path = os.path.join(_HERE, filename)
    with open(path, "r", encoding="utf-8") as fh:
        src = fh.read()
    count = src.count(old)
    if count != 1:
        raise MutantError("mutant %d: target string occurs %d times in %s"
                          % (idx, count, filename))
    mutated = src.replace(old, new)
    if mutated == src:
        raise MutantError("mutant %d: replacement is a no-op" % idx)
    name = "cayley_fabric._mut_%03d" % idx
    mod = types.ModuleType(name)
    mod.__package__ = "cayley_fabric"
    mod.__file__ = path
    sys.modules[name] = mod
    try:
        code = compile(mutated, path, "exec")
        exec(code, mod.__dict__)  # in-memory only; no bytecode written
    except Exception:
        del sys.modules[name]
        raise
    return mod, name


def unload_mutant(name):
    sys.modules.pop(name, None)


# ---------------------------------------------------------------------------
# Context: real package modules (oracles) + own helpers
# ---------------------------------------------------------------------------

class Ctx:
    def __init__(self):
        from cayley_fabric import topologies, math_certs, routing
        from cayley_fabric import collectives, simulator, workloads
        self.topologies = topologies
        self.math_certs = math_certs
        self.routing = routing
        self.collectives = collectives
        self.simulator = simulator
        self.workloads = workloads


CTX = None


def ctx():
    global CTX
    if CTX is None:
        CTX = Ctx()
    return CTX


# ---------------------------------------------------------------------------
# Test registry
# ---------------------------------------------------------------------------

TESTS = []


def test(test_id, *files):
    def deco(fn):
        TESTS.append({"id": test_id, "files": set(files), "fn": fn})
        return fn
    return deco


# ===========================================================================
# topologies.py tests
# ===========================================================================

@test("T_topo_kautz_adj", "topologies.py")
def _t_topo_kautz_adj(mod, c):
    for n in (64, 168):
        on, oadj = own_kautz(n, 3)
        t = mod.kautz_generalized(n, 3)
        expect([list(r) for r in t.out_adj] == oadj,
               "kautz(%d) adjacency differs from own formula" % n)


@test("T_topo_kautz30_raises", "topologies.py")
def _t_topo_kautz30(mod, c):
    try:
        mod.kautz_generalized(30, 3)
    except ValueError:
        return
    raise TestFailure("kautz_generalized(30,3) did not raise (F3)")


@test("T_topo_kautz_dup_guard", "topologies.py")
def _t_topo_kautz_dup(mod, c):
    try:
        mod.kautz_generalized(2, 3)
    except ValueError:
        return
    raise TestFailure("kautz_generalized(2,3) did not raise on duplicates")


@test("T_topo_kautz_groups", "topologies.py")
def _t_topo_kautz_groups(mod, c):
    t = mod.kautz_generalized(432, 3)
    on, oadj = own_kautz(432, 3)
    oarcs, ogroups = own_link_groups(on, oadj)
    expect([tuple(g) for g in t.link_groups] == ogroups,
           "kautz-432 link groups differ from own duplex computation")
    expect(len(t.link_groups) == 1288, "groups=%d want 1288"
           % len(t.link_groups))
    t2 = mod.circulant(432, (1, 7, 63))
    on2, oadj2 = own_circulant(432, (1, 7, 63))
    _a2, og2 = own_link_groups(on2, oadj2)
    expect([tuple(g) for g in t2.link_groups] == og2,
           "circulant link groups differ from own computation")


@test("T_topo_torus_duplex", "topologies.py")
def _t_topo_torus(mod, c):
    on, oadj = own_grid((4, 4), True)
    t = mod.torus((4, 4))
    expect([list(r) for r in t.out_adj] == oadj, "torus adjacency mismatch")
    oarcs, ogroups = own_link_groups(on, oadj)
    expect([tuple(g) for g in t.link_groups] == ogroups,
           "torus link groups differ from own duplex computation")
    expect(all(len(g) == 2 for g in t.link_groups),
           "torus groups not all duplex")
    expect(t.meta.get("wire_pairs") == 8, "torus(4,4) wire_pairs=%r want 8"
           % t.meta.get("wire_pairs"))


@test("T_topo_cubic", "topologies.py")
def _t_topo_cubic(mod, c):
    on, oadj = own_undirected_cubic(432, 1)
    t = mod.undirected_cubic(432, a=1)
    expect([list(r) for r in t.out_adj] == oadj, "cubic adjacency mismatch")
    oarcs, ogroups = own_link_groups(on, oadj)
    expect([tuple(g) for g in t.link_groups] == ogroups,
           "cubic link groups differ from own computation")
    expect(len(t.link_groups) == 648, "cubic groups=%d want 648"
           % len(t.link_groups))
    try:
        mod.undirected_cubic(432, a=3)
    except ValueError:
        return
    raise TestFailure("undirected_cubic(432,a=3) did not raise (F7)")


@test("T_topo_rr_degree", "topologies.py")
def _t_topo_rr(mod, c):
    t = mod.random_regular(32, 3, 5)
    expect(all(len(t.out_adj[u]) == 3 for u in range(32)),
           "random_regular out-degree not 3")
    expect(all(len(t.in_adj[u]) == 3 for u in range(32)),
           "random_regular in-degree not 3")
    t2 = mod.random_regular(32, 3, 5)
    expect([list(r) for r in t.out_adj] == [list(r) for r in t2.out_adj],
           "random_regular not deterministic")


@test("T_topo_budget", "topologies.py")
def _t_topo_budget(mod, c):
    cay = mod.cayley_agl23()
    expect((cay.meta.get("tx_lanes"), cay.meta.get("rx_lanes"),
            cay.meta.get("wire_pairs"), cay.meta.get("cable_groups"))
           == (3, 3, 6, 6), "cayley budget meta %r"
           % ([cay.meta.get(k) for k in
               ("tx_lanes", "rx_lanes", "wire_pairs", "cable_groups")],))
    cub = mod.undirected_cubic(432, a=1)
    expect((cub.meta.get("tx_lanes"), cub.meta.get("rx_lanes"),
            cub.meta.get("wire_pairs"), cub.meta.get("cable_groups"))
           == (3, 3, 6, 3), "cubic budget meta wrong")
    tor = mod.torus((6, 8, 9))
    expect((tor.meta.get("tx_lanes"), tor.meta.get("rx_lanes"),
            tor.meta.get("wire_pairs")) == (6, 6, 12),
           "torus3d budget meta wrong")


@test("T_topo_suite", "topologies.py")
def _t_topo_suite(mod, c):
    suite = mod.baseline_suite(64)
    for name, t in suite.items():
        m = t.meta
        if m.get("budget_matched"):
            for k in ("tx_lanes", "rx_lanes", "wire_pairs"):
                v = m.get(k)
                expect(not isinstance(v, list),
                       "%s.%s is a list (irregular) but marked matched"
                       % (name, k))
            expect((m.get("tx_lanes"), m.get("rx_lanes"),
                    m.get("wire_pairs")) == (3, 3, 6),
                   "%s matched budget != (3,3,6)" % name)
        if "torus" in name or "mesh" in name:
            expect(m.get("reference_unmatched") is True
                   and not m.get("budget_matched"),
                   "%s not marked reference_unmatched" % name)


@test("T_topo_json_duplex", "topologies.py")
def _t_topo_json(mod, c):
    import json as _json
    path = os.path.join(_ROOT, "sources", "interconnects", "u_9_3.json")
    with open(path, "r", encoding="utf-8") as fh:
        data = _json.load(fh)
    n = int(data["n"])
    oadj = [sorted(int(v) for v in row) for row in data["adj"]]
    _oarcs, ogroups = own_link_groups(n, oadj)
    t = mod.load_interconnect(path)
    expect([tuple(g) for g in t.link_groups] == ogroups,
           "u_9_3.json link groups differ from own duplex computation")
    expect(t.directed is False, "undirected JSON loaded as directed")
    expect(t.meta.get("undirected") is True, "meta undirected flag wrong")


@test("T_topo_oracle", "topologies.py")
def _t_topo_oracle(mod, c):
    real = c.topologies
    for make in (lambda m: m.kautz_generalized(64, 3),
                 lambda m: m.circulant(64, (1, 7, 63)),
                 lambda m: m.torus((4, 4)),
                 lambda m: m.mesh((4, 4)),
                 lambda m: m.undirected_cubic(64, a=1),
                 lambda m: m.random_regular(32, 3, 5),
                 lambda m: m.undirected_cubic_random(32, 7)):
        a, b = make(mod), make(real)
        expect([list(r) for r in a.out_adj] == [list(r) for r in b.out_adj]
               and [tuple(g) for g in a.link_groups]
               == [tuple(g) for g in b.link_groups],
               "constructor output differs from real module")


# ===========================================================================
# math_certs.py tests
# ===========================================================================

def _rr(c, n, d, seed):
    return c.topologies.random_regular(n, d, seed)


@test("T_mc_maxflow_own", "math_certs.py")
def _t_mc_maxflow(mod, c):
    for t in (_rr(c, 10, 2, 11), _rr(c, 8, 2, 7),
              c.topologies.circulant(12, (1, 5))):
        n, adj = t.n, [list(r) for r in t.out_adj]
        for s in range(n):
            for d in range(n):
                if s == d:
                    continue
                own = own_maxflow(n, adj, s, d)
                got = mod._max_flow_unit(t, s, d)
                expect(got == own, "maxflow(%d,%d) on %s: got=%d own=%d"
                       % (s, d, t.name, got, own))


@test("T_mc_lambda_own", "math_certs.py")
def _t_mc_lambda(mod, c):
    for t in (_rr(c, 10, 2, 11), _rr(c, 8, 2, 7)):
        n, adj = t.n, [list(r) for r in t.out_adj]
        best = None
        for s in range(n):
            for d in range(n):
                if s == d:
                    continue
                f = own_maxflow(n, adj, s, d)
                if best is None or f < best:
                    best = f
        got = mod.arc_connectivity(t)
        expect(got == best, "arc_connectivity(%s): got=%d own=%d"
               % (t.name, got, best))


@test("T_mc_arcconn_sources", "math_certs.py")
def _t_mc_arcconn_sources(mod, c):
    # F2: a degree-regular graph WITHOUT an explicit vertex_transitive flag
    # must NOT take the source-0-only shortcut.
    t = _rr(c, 10, 2, 11)
    t.meta.pop("vertex_transitive", None)
    calls = []

    orig = mod._max_flow_unit

    def spy(t_, s, sink, banned_arcs=frozenset()):
        calls.append(s)
        return orig(t_, s, sink, banned_arcs)

    mod._max_flow_unit = spy
    try:
        mod.arc_connectivity(t)
    finally:
        mod._max_flow_unit = orig
    expect(len(set(calls)) > 1,
           "arc_connectivity used only source(s) %s on a regular graph "
           "without explicit VT flag (F2)" % sorted(set(calls)))


@test("T_mc_equal_split_own", "math_certs.py")
def _t_mc_equal_split(mod, c):
    for t in (c.topologies.circulant(12, (1, 5)),
              c.topologies.mesh((2, 3))):
        n, adj = t.n, [list(r) for r in t.out_adj]
        own = own_equal_split_load(n, adj)
        got = mod.equal_split_arc_load(t)
        expect(got["peak"] == own["peak"], "%s peak got=%s own=%s"
               % (t.name, got["peak"], own["peak"]))
        expect(got["mean"] == own["mean"], "%s mean got=%s own=%s"
               % (t.name, got["mean"], own["mean"]))
        expect(got["total_hops"] == own["total_hops"],
               "%s total_hops got=%s own=%s"
               % (t.name, got["total_hops"], own["total_hops"]))
        expect(all(got["arc_loads"][a] == own["loads"][a]
                   for a in own["loads"]), "%s per-arc loads differ" % t.name)
        # own Gini recomputation
        vals = sorted(own["loads"].values())
        k = len(vals)
        total = sum(vals, Fraction(0))
        abs_sum = Fraction(0)
        for i in range(k):
            for j in range(k):
                d = vals[i] - vals[j]
                abs_sum += d if d >= 0 else -d
        own_gini = abs_sum / (2 * k * total) if total > 0 else Fraction(0)
        expect(got["gini"] == own_gini, "%s gini got=%s own=%s"
               % (t.name, got["gini"], own_gini))


@test("T_mc_bfs_own", "math_certs.py")
def _t_mc_bfs(mod, c):
    for t in (c.topologies.circulant(12, (1, 5)),
              c.topologies.mesh((2, 3))):
        n, adj = t.n, [list(r) for r in t.out_adj]
        own = own_all_pairs(n, adj)
        got = mod.all_pairs_bfs(t)
        expect(got["mean_distance"] == own["mean"],
               "%s mean got=%s own=%s" % (t.name, got["mean_distance"],
                                          own["mean"]))
        expect(got["diameter"] == own["diameter"], "%s diameter" % t.name)
        expect(got["layers"] == own["layers0"], "%s layers got=%s own=%s"
               % (t.name, got["layers"], own["layers0"]))


@test("T_mc_fault_own", "math_certs.py")
def _t_mc_fault(mod, c):
    t = c.topologies.circulant(12, (1, 5))
    n, adj = t.n, [list(r) for r in t.out_adj]
    for kwargs in ({"node_faults": (3,)}, {"arc_faults": ((0, 1),)},
                   {"node_faults": (0,), "arc_faults": ((1, 2),)}):
        own = own_fault_survival(n, adj, **kwargs)
        got = mod.fault_survival(t, **kwargs)
        expect(got["reachable_pairs"] == own["reachable"],
               "fault %r reachable got=%d own=%d"
               % (kwargs, got["reachable_pairs"], own["reachable"]))
        expect(got["worst_diameter"] == own["worst_diameter"],
               "fault %r worst diameter" % (kwargs,))


@test("T_mc_witness_constants", "math_certs.py")
def _t_mc_witness_const(mod, c):
    expect(mod.WITNESS_CAYLEY["peak_arc_load"] == Fraction(1551, 2),
           "WITNESS_CAYLEY peak tampered: %r"
           % mod.WITNESS_CAYLEY["peak_arc_load"])
    expect(mod.WITNESS_CAYLEY["mean_hops"] == Fraction(2134, 431),
           "WITNESS_CAYLEY mean_hops tampered")
    expect(mod.WITNESS_KAUTZ["peak_arc_load"] == Fraction(2303, 2),
           "WITNESS_KAUTZ peak tampered")
    expect(mod.WITNESS_KAUTZ["mean_hops"] == Fraction(115015, 23274),
           "WITNESS_KAUTZ mean_hops tampered")


@test("T_mc_oracle", "math_certs.py")
def _t_mc_oracle(mod, c):
    real = c.math_certs
    t = c.topologies.circulant(12, (1, 5))
    a, b = mod.equal_split_arc_load(t), real.equal_split_arc_load(t)
    expect(a["peak"] == b["peak"] and a["mean"] == b["mean"]
           and a["gini"] == b["gini"], "equal_split differs from real")
    a, b = mod.all_pairs_bfs(t), real.all_pairs_bfs(t)
    expect(a["mean_distance"] == b["mean_distance"]
           and a["layers"] == b["layers"], "bfs differs from real")


# ===========================================================================
# routing.py tests
# ===========================================================================

def _own_cdg_check(mod, t, policy):
    """Own CDG acyclicity + min_vcs for mod's table on topology t."""
    tab = mod.build_routing(t, policy)
    n, adj = t.n, [list(r) for r in t.out_adj]

    def seq_fn(s, d):
        p = tab.path(s, d)
        if p is None:
            return None
        hops = len(p) - 1
        return tuple(((p[i], p[i + 1]), tab.vc_of_hop(i, hops))
                     for i in range(hops))
    from .verify_fabric import own_channel_sequences
    chans, edges = own_channel_sequences(n, adj, seq_fn)
    acyclic, _olen = own_kahn_acyclic(chans, edges)
    min_vcs = 0
    for _a, vc in chans:
        min_vcs = max(min_vcs, vc + 1)
    cert = mod.certify_cdg_acyclic(t, tab)
    return acyclic, min_vcs, cert


@test("T_rt_paths_own", "routing.py")
def _t_rt_paths(mod, c):
    t = c.topologies.circulant(12, (1, 5))
    n, adj = t.n, [list(r) for r in t.out_adj]
    arc_set = set(own_arcs(n, adj))
    tab = mod.build_routing(t, "minhop_vc")
    for s in range(n):
        for d in range(n):
            if s == d:
                continue
            dist, _sigma, _order = own_bfs(n, adj, s)
            p1 = tab.path(s, d)
            expect(p1 == tab.path(s, d), "path(%d,%d) not deterministic"
                   % (s, d))
            if dist[d] < 0:
                expect(p1 is None, "path(%d,%d) should be None" % (s, d))
                continue
            expect(p1 is not None, "path(%d,%d) unexpectedly None" % (s, d))
            expect(p1[0] == s and p1[-1] == d and len(p1) - 1 == dist[d]
                   and all((p1[i], p1[i + 1]) in arc_set
                           for i in range(len(p1) - 1)),
                   "path(%d,%d) invalid or non-shortest: %r" % (s, d, p1))


@test("T_rt_paths_oracle", "routing.py")
def _t_rt_paths_oracle(mod, c):
    t = c.topologies.circulant(12, (1, 5))
    a = mod.build_routing(t, "minhop_vc")
    b = c.routing.build_routing(t, "minhop_vc")
    for s in range(t.n):
        for d in range(t.n):
            if s == d:
                continue
            expect(a.path(s, d) == b.path(s, d),
                   "path(%d,%d) differs from real module" % (s, d))


@test("T_rt_vc_hopindex", "routing.py")
def _t_rt_vc(mod, c):
    t = c.topologies.circulant(12, (1, 5))
    tab = mod.build_routing(t, "minhop_vc")
    for s in range(t.n):
        for d in range(t.n):
            if s == d:
                continue
            p = tab.path(s, d)
            hops = len(p) - 1
            for i in range(hops):
                expect(tab.vc_of_hop(i, hops) == i,
                       "vc_of_hop(%d,%d) != %d" % (i, hops, i))


@test("T_rt_cdg_own", "routing.py")
def _t_rt_cdg(mod, c):
    cases = [(c.topologies.circulant(12, (1, 5)), ["minhop_vc", "up_down"]),
             (c.topologies.circulant(3, (1,)), ["minhop_vc"]),
             (c.topologies.mesh((2, 3)), ["minhop_vc", "up_down"]),
             (c.topologies.torus((3, 4)), ["minhop_vc", "up_down",
                                           "dim_order"])]
    for t, policies in cases:
        for policy in policies:
            acyclic, min_vcs, cert = _own_cdg_check(mod, t, policy)
            expect(acyclic is True and cert["acyclic"] is True,
                   "cdg %s/%s not acyclic (own=%s cert=%s)"
                   % (t.name, policy, acyclic, cert["acyclic"]))
            expect(cert["min_vcs"] == min_vcs,
                   "cdg %s/%s min_vcs cert=%d own=%d"
                   % (t.name, policy, cert["min_vcs"], min_vcs))


@test("T_rt_cdg_rejects_cycle", "routing.py")
def _t_rt_cycle(mod, c):
    mesh = c.topologies.mesh((2, 3))

    class Cyclic:
        policy = "synthetic"
        faults = frozenset()

        def __init__(self, t):
            self.t = t

        def channel_sequence(self, src, dst, faults=frozenset(),
                             use_cache=True):
            cyc = {(0, 4): [((0, 1), 0), ((1, 4), 0)],
                   (1, 3): [((1, 4), 0), ((4, 3), 0)],
                   (4, 0): [((4, 3), 0), ((3, 0), 0)],
                   (3, 1): [((3, 0), 0), ((0, 1), 0)]}
            if (src, dst) in cyc:
                return tuple(cyc[(src, dst)])
            return None

    cert = mod.certify_cdg_acyclic(mesh, Cyclic(mesh))
    expect(cert["acyclic"] is False, "synthetic cycle not rejected")
    expect(bool(cert["witness_cycle"]), "no witness cycle returned")


@test("T_rt_reroute", "routing.py")
def _t_rt_reroute(mod, c):
    t = c.topologies.circulant(12, (1, 5))
    tab = mod.build_routing(t, "minhop_vc")
    failed = sorted(t.arcs)[0]
    t2 = mod.reroute_single_fault(t, tab, failed)
    for s in range(t.n):
        for d in range(t.n):
            if s == d:
                continue
            p = t2.path(s, d)
            if p is None:
                continue
            for i in range(len(p) - 1):
                expect((p[i], p[i + 1]) != failed,
                       "rerouted path still uses failed arc")
    cert = mod.certify_cdg_acyclic(t, t2)
    expect(cert["acyclic"] is True, "rerouted table not acyclic")
    expect(t2.fault_stats is not None
           and t2.fault_stats["newly_unreachable_pairs"] == 0,
           "fault stats insane")


@test("T_rt_vc_raises", "routing.py")
def _t_rt_vc_raises(mod, c):
    t = c.topologies.circulant(12, (1, 5))
    tab = mod.build_routing(t, "minhop_vc")
    tab.path(0, 5)
    try:
        tab.vc_of_hop(0, 999)
    except ValueError:
        return
    raise TestFailure("vc_of_hop accepted mismatched path_len")


@test("T_rt_unreachable_none", "routing.py")
def _t_rt_unreach(mod, c):
    t = c.topologies.circulant(4, (1,))
    tab = mod.build_routing(t, "minhop_vc")
    p = tab.path(1, 3, faults=frozenset({(1, 2)}))
    expect(p is None, "unreachable pair returned %r instead of None" % (p,))


@test("T_rt_arc_loads_own", "routing.py")
def _t_rt_loads(mod, c):
    t = c.topologies.circulant(12, (1, 5))
    n, adj = t.n, [list(r) for r in t.out_adj]
    ina = own_in_adj(n, adj)
    tab = mod.build_routing(t, "minhop_vc")
    pair_bytes = {(s, d): (s * 7 + d) % 13 + 1
                  for s in range(n) for d in range(n) if s != d}
    got = mod.arc_byte_loads(t, tab, pair_bytes)
    # own computation: walk own first-discovery BFS paths (minhop routing)
    own = {}
    for (s, d), b in pair_bytes.items():
        dist, parent, _order = own_bfs_parent(n, adj, s)
        path = [d]
        cur = d
        while cur != s:
            cur = parent[cur]
            path.append(cur)
        path.reverse()
        for i in range(len(path) - 1):
            arc = (path[i], path[i + 1])
            own[arc] = own.get(arc, 0) + b
    expect(got == own, "arc_byte_loads differs from own path-walk computation")


@test("T_rt_oracle", "routing.py")
def _t_rt_oracle(mod, c):
    t = c.topologies.circulant(12, (1, 5))
    for policy in ("minhop_vc", "up_down"):
        a = mod.build_routing(t, policy)
        b = c.routing.build_routing(t, policy)
        ca = mod.certify_cdg_acyclic(t, a)
        cb = c.routing.certify_cdg_acyclic(t, b)
        expect(ca["acyclic"] == cb["acyclic"]
               and ca["min_vcs"] == cb["min_vcs"],
               "certify(%s) differs from real module" % policy)


# ===========================================================================
# collectives.py tests
# ===========================================================================

@test("T_col_ring_numeric", "collectives.py")
def _t_col_ring(mod, c):
    for n in (5, 8, 12):
        t = c.topologies.circulant(n, (1, 2) if n > 3 else (1,))
        tab = c.routing.build_routing(t, "minhop_vc")
        m = n * 5 + 2
        slices = [m // n + (1 if i < m % n else 0) for i in range(n)]
        msgs, b = mod.allreduce(t, tab, m, "ring")
        order = ([msg["src"] for msg in msgs[:n]]
                 if b.get("ring_mode") == "physical" else list(range(n)))
        err = own_sim_ring_allreduce(n, order, msgs, slices)
        expect(err is None, "ring allreduce n=%d: %s" % (n, err))


@test("T_col_tree_numeric", "collectives.py")
def _t_col_tree(mod, c):
    for n in (5, 8, 12):
        t = c.topologies.circulant(n, (1, 2) if n > 3 else (1,))
        tab = c.routing.build_routing(t, "minhop_vc")
        m = n * 5 + 2
        msgs, b = mod.allreduce(t, tab, m, "tree")
        err = own_sim_tree_allreduce(n, msgs, m)
        expect(err is None, "tree allreduce n=%d: %s" % (n, err))


@test("T_col_halving_numeric", "collectives.py")
def _t_col_halving(mod, c):
    for n in (5, 8, 12):
        t = c.topologies.circulant(n, (1, 2) if n > 3 else (1,))
        tab = c.routing.build_routing(t, "minhop_vc")
        m = n * 5 + 2
        msgs, b = mod.allreduce(t, tab, m, "halving_doubling")
        err = own_sim_halving_doubling(n, msgs, m)
        expect(err is None, "halving_doubling n=%d: %s" % (n, err))


@test("T_col_verify_battery", "collectives.py")
def _t_col_verify(mod, c):
    for n in (5, 8, 12):
        t = c.topologies.circulant(n, (1, 2) if n > 3 else (1,))
        tab = c.routing.build_routing(t, "minhop_vc")
        m = n * 5 + 2
        for algo in mod.ALLREDUCE_ALGOS:
            mod.allreduce(t, tab, m, algo, verify=True)
        for algo in mod.RS_AG_ALGOS:
            mod.reduce_scatter(t, tab, m, algo, verify=True)
            mod.allgather(t, tab, m, algo, verify=True)


@test("T_col_M_guard", "collectives.py")
def _t_col_guard(mod, c):
    t = c.topologies.circulant(8, (1, 3))
    tab = c.routing.build_routing(t, "minhop_vc")
    for bad in (0, 3, 7):
        try:
            mod.allreduce(t, tab, bad, "ring")
        except ValueError:
            continue
        raise TestFailure("allreduce M=%d did not raise (E1)" % bad)
    mod.allreduce(t, tab, 8, "ring")  # boundary must work


@test("T_col_alltoall", "collectives.py")
def _t_col_alltoall(mod, c):
    t = c.topologies.circulant(8, (1, 3))
    tab = c.routing.build_routing(t, "minhop_vc")
    traffic = [[0] * 8 for _ in range(8)]
    for i in range(8):
        for j in range(8):
            traffic[i][j] = 100 if i != j else 50
    msgs, b = mod.alltoall(t, tab, traffic)
    expect(b["total_bytes"] == 100 * 56 + 50 * 8,
           "alltoall total %d excludes diagonal" % b["total_bytes"])
    off = [[0] * 8 for _ in range(8)]
    for i in range(8):
        for j in range(8):
            if i != j:
                off[i][j] = 100
    _m, b2 = mod.alltoall(t, tab, off)
    expect(b2["peak_arc_bytes_lb"] <= b2["schedule_peak_arc_bytes"],
           "off-diagonal LB unsound")


@test("T_col_zipf", "collectives.py")
def _t_col_zipf(mod, c):
    z1 = mod.zipf_traffic(16, 10000, alpha=1, hot_experts=3, hot_boost=1,
                          seed=5)
    z2 = mod.zipf_traffic(16, 10000, alpha=1, hot_experts=3, hot_boost=1,
                          seed=5)
    expect(z1 == z2, "zipf_traffic not deterministic")
    expect(sum(sum(r) for r in z1) == 10000, "zipf total != 10000")
    rows = [sum(r) for r in z1]
    expect(max(rows) - min(rows) <= 16, "zipf row spread > n")


@test("T_col_totals", "collectives.py")
def _t_col_totals(mod, c):
    for n in (5, 8, 12):
        t = c.topologies.circulant(n, (1, 2) if n > 3 else (1,))
        tab = c.routing.build_routing(t, "minhop_vc")
        m = n * 5 + 2
        _m, b = mod.allreduce(t, tab, m, "ring")
        expect(b["total_bytes"] == 2 * (n - 1) * m, "ring total wrong")
        _m, b = mod.allreduce(t, tab, m, "tree")
        expect(b["total_bytes"] == 2 * (n - 1) * m, "tree total wrong")
        _m, b = mod.allreduce(t, tab, m, "cayley_multitree")
        expect(b["total_bytes"] == 2 * (n - 1) * m, "multitree total wrong")
        k = (n - 1).bit_length()
        _m, b = mod.allreduce(t, tab, m, "halving_doubling")
        expect(b["total_bytes"] == n * ((1 << k) - 1) * m,
               "halving total wrong")
        _m, rb = mod.reduce_scatter(t, tab, m, "ring")
        _m, ab = mod.allgather(t, tab, m, "ring")
        expect(rb["total_bytes"] + ab["total_bytes"] == 2 * (n - 1) * m,
               "RS+AG combined bytes wrong")


@test("T_col_dep_depth", "collectives.py")
def _t_col_dep(mod, c):
    n = 8
    t = c.topologies.circulant(n, (1, 2))
    tab = c.routing.build_routing(t, "minhop_vc")
    m = n * 5 + 2
    msgs, b = mod.allreduce(t, tab, m, "ring")
    depth = [0] * len(msgs)
    by_id = {msg["id"]: i for i, msg in enumerate(msgs)}
    for i, msg in enumerate(msgs):
        d = msg["dep"]
        depth[i] = 1 + (depth[by_id[d]] if d is not None else 0)
    expect(max(depth) == b["schedule_steps"],
           "schedule_steps %d != own dep depth %d"
           % (b["schedule_steps"], max(depth)))
    expect(max(depth) == 2 * (n - 1),
           "ring dep chain depth %d != 2(n-1)" % max(depth))


@test("T_col_oracle", "collectives.py")
def _t_col_oracle(mod, c):
    t = c.topologies.circulant(8, (1, 2))
    tab = c.routing.build_routing(t, "minhop_vc")
    m = 8 * 5 + 2
    for algo in mod.ALLREDUCE_ALGOS:
        ma, ba = mod.allreduce(t, tab, m, algo)
        mb, bb = c.collectives.allreduce(t, tab, m, algo)
        expect(ma == mb and ba["total_bytes"] == bb["total_bytes"],
               "allreduce/%s differs from real module" % algo)


# ===========================================================================
# workloads.py tests
# ===========================================================================

@test("T_wl_schema", "workloads.py")
def _t_wl_schema(mod, c):
    for tr in mod.traces_for_scale(64):
        own_check_trace(tr)


@test("T_wl_determinism", "workloads.py")
def _t_wl_det(mod, c):
    a = [own_canon_digest(t) for t in mod.traces_for_scale(64)]
    b = [own_canon_digest(t) for t in mod.traces_for_scale(64)]
    expect(a == b, "trace generation not deterministic")


@test("T_wl_moe_equal", "workloads.py")
def _t_wl_moe(mod, c):
    by = {t["workload"]: t for t in mod.traces_for_scale(64)}
    expect(by["moe_uniform"]["bounds"]["total_bytes"]
           == by["moe_zipf"]["bounds"]["total_bytes"],
           "moe_uniform/moe_zipf total bytes differ")


@test("T_wl_lb_own", "workloads.py")
def _t_wl_lb(mod, c):
    for tr in mod.traces_for_scale(64):
        tx = [0] * tr["n"]
        for m in tr["messages"]:
            tx[m["src"]] += m["bytes"]
        busiest = max(tx) if tx else 0
        lb = Fraction(busiest, 3 * 4) + 120
        expect(tr["bounds"]["e2e_lb_ns"] == int(lb),
               "%s LB %d != own %d"
               % (tr["workload"], tr["bounds"]["e2e_lb_ns"], int(lb)))


@test("T_wl_tp_structure", "workloads.py")
def _t_wl_tp(mod, c):
    by = {t["workload"]: t for t in mod.traces_for_scale(64)}
    tp = by["tp"]
    expect(tp["params"]["group_size"] == 8,
           "tp group_size %r != 8" % tp["params"]["group_size"])
    for m in tp["messages"]:
        expect(m["src"] // 8 == m["dst"] // 8, "cross-group TP message")
        if m["ready_ns"] > 0:
            expect(m["dep"] is not None, "layer>0 TP message without dep")


@test("T_wl_control", "workloads.py")
def _t_wl_control(mod, c):
    by = {t["workload"]: t for t in mod.traces_for_scale(64)}
    expect(by["compute_bound_control"]["compute_windows_ns"] == [[0, 5000000]],
           "compute_bound window changed")
    pc = by["permuted_control"]
    expect(pc.get("placement") == "permuted:20261231",
           "permuted placement %r" % pc.get("placement"))
    expect(pc["compute_windows_ns"][0][1] <= 2000,
           "permuted window not comm-dominant")


@test("T_wl_cp_ring", "workloads.py")
def _t_wl_cp(mod, c):
    by = {t["workload"]: t for t in mod.traces_for_scale(64)}
    cp = by["cp"]
    # ring order within the first group must be shuffled (not identity)
    first_group = sorted({m["src"] for m in cp["messages"]
                          if m["src"] < 8})
    step0 = [m for m in cp["messages"] if m["ready_ns"] == 0]
    order = [m["src"] for m in step0[:8]]
    expect(order != sorted(order), "CP ring order not shuffled")


@test("T_wl_digest_own", "workloads.py")
def _t_wl_digest(mod, c):
    tr = mod.traces_for_scale(64)[0]
    expect(mod.trace_digest(tr) == own_canon_digest(tr),
           "trace_digest != own canonical digest")


@test("T_wl_oracle", "workloads.py")
def _t_wl_oracle(mod, c):
    a = [own_canon_digest(t) for t in mod.traces_for_scale(64)]
    b = [own_canon_digest(t) for t in c.workloads.traces_for_scale(64)]
    expect(a == b, "trace digests differ from real module")


# ===========================================================================
# simulator.py tests
# ===========================================================================

def _sim_trace(c, n=12):
    """Contention-free trace on circulant(12,(1,5)): direct-arc pairs,
    staggered ready times, NON-monotonic sizes (own-computable latencies
    whose sorted order differs from message-id order)."""
    t = c.topologies.circulant(n, (1, 5))
    adj = [list(r) for r in t.out_adj]
    direct = [(u, v) for u in range(n) for v in adj[u]][:8]
    sizes = [100, 900, 200, 800, 300, 700, 400, 600]
    messages = [{"id": i, "src": u, "dst": v, "bytes": sizes[i],
                 "ready_ns": i * 1000000, "dep": None}
                for i, (u, v) in enumerate(direct)]
    return t, {"schema": SCHEMA_TRACE, "workload": "saturation_probe",
               "n": n, "hw_arm": "chiplet", "messages": messages,
               "compute_windows_ns": []}


@test("T_sim_payload_flits", "simulator.py")
def _t_sim_payload(mod, c):
    t, trace = _sim_trace(c)
    tab = c.routing.build_routing(t, "minhop_vc")
    pl = mod.placement_for(t, "row_major")
    res = mod.simulate(t, tab, trace, mod.CHIPLET, pl, vc_provisioned=6)
    total = sum(m["bytes"] for m in trace["messages"])
    expect(res["payload_bytes_delivered"] == total, "payload conservation")
    own_nf = sum(own_flits(m["bytes"], CHIPLET) for m in trace["messages"])
    expect(res["n_flits_created"] == own_nf, "flit count %d != own %d"
           % (res["n_flits_created"], own_nf))
    # own wire bytes: own BFS hops x flits x flit size
    n, adj = t.n, [list(r) for r in t.out_adj]
    own_wire = 0
    for m in trace["messages"]:
        dist, _s, _o = own_bfs(n, adj, m["src"])
        own_wire += (own_flits(m["bytes"], CHIPLET) * dist[m["dst"]]
                     * CHIPLET["flit"])
    expect(res["wire_bytes"] == own_wire, "wire_bytes %d != own %d"
           % (res["wire_bytes"], own_wire))
    expect(res["delivered_messages"] == len(trace["messages"])
           and res["deadlock_detected"] is False, "delivery/deadlock")
    # buffer-saturating trace: credits MUST return or delivery stalls
    n2 = t.n
    sat = [{"id": i, "src": i % n2, "dst": (i * 5 + 1) % n2,
            "bytes": 64 * 100, "ready_ns": 0, "dep": None}
           for i in range(3 * n2) if (i % n2) != ((i * 5 + 1) % n2)]
    for i, m in enumerate(sat):
        m["id"] = i
    trace2 = {"schema": SCHEMA_TRACE, "workload": "saturation_probe",
              "n": n2, "hw_arm": "chiplet", "messages": sat,
              "compute_windows_ns": []}
    res2 = mod.simulate(t, tab, trace2, mod.CHIPLET, pl, vc_provisioned=6)
    expect(res2["delivered_messages"] == len(sat)
           and res2["deadlock_detected"] is False,
           "buffer-saturating trace stalled: delivered=%d/%d deadlock=%r "
           "(credit return broken?)"
           % (res2["delivered_messages"], len(sat),
              res2["deadlock_detected"]))


@test("T_sim_energy_own", "simulator.py")
def _t_sim_energy(mod, c):
    t, trace = _sim_trace(c)
    tab = c.routing.build_routing(t, "minhop_vc")
    pl = mod.placement_for(t, "row_major")
    res = mod.simulate(t, tab, trace, mod.CHIPLET, pl, vc_provisioned=6)
    n, adj = t.n, [list(r) for r in t.out_adj]
    pos = pl["pos"]

    def manhattan(a, b):
        return sum(abs(x - y) for x, y in zip(a, b))
    bits = 0
    router_flits = 0
    wire_e = 0.0
    ina = own_in_adj(n, adj)
    for m in trace["messages"]:
        dist, parent, _o = own_bfs_parent(n, adj, m["src"])
        nf = own_flits(m["bytes"], CHIPLET)
        hops = dist[m["dst"]]
        bits += nf * hops * CHIPLET["flit"] * 8
        router_flits += nf * (hops - 1)
        path = [m["dst"]]
        cur = m["dst"]
        while cur != m["src"]:
            cur = parent[cur]
            path.append(cur)
        path.reverse()
        for i in range(len(path) - 1):
            length = (manhattan(pos[path[i]], pos[path[i + 1]])
                      * CHIPLET["pitch"] + CHIPLET["slack"])
            wire_e += (nf * CHIPLET["flit"] * 8) * CHIPLET["wire"] * length
    tol = 1e-6
    expect(abs(res["energy_pj"]["serdes_tx"] - bits * CHIPLET["serdes_tx"])
           <= tol * max(1.0, bits * CHIPLET["serdes_tx"]), "serdes_tx energy")
    expect(abs(res["energy_pj"]["serdes_rx"] - bits * CHIPLET["serdes_rx"])
           <= tol * max(1.0, bits * CHIPLET["serdes_rx"]), "serdes_rx energy")
    expect(abs(res["energy_pj"]["router"] - router_flits * CHIPLET["router"])
           <= tol * max(1.0, router_flits * CHIPLET["router"]),
           "router energy")
    expect(abs(res["energy_pj"]["wire"] - wire_e) <= tol * max(1.0, wire_e),
           "wire energy")


@test("T_sim_percentiles", "simulator.py")
def _t_sim_pct(mod, c):
    t, trace = _sim_trace(c)
    tab = c.routing.build_routing(t, "minhop_vc")
    pl = mod.placement_for(t, "row_major")
    res = mod.simulate(t, tab, trace, mod.CHIPLET, pl, vc_provisioned=6)
    n, adj = t.n, [list(r) for r in t.out_adj]
    pos = pl["pos"]

    def manhattan(a, b):
        return sum(abs(x - y) for x, y in zip(a, b))
    flit_time = CHIPLET["flit"] / CHIPLET["lane"]
    lats = []
    for m in trace["messages"]:
        dist, _s, _o = own_bfs(n, adj, m["src"])
        if dist[m["dst"]] != 1:
            continue
        nf = own_flits(m["bytes"], CHIPLET)
        length = (manhattan(pos[m["src"]], pos[m["dst"]])
                  * CHIPLET["pitch"] + CHIPLET["slack"])
        lats.append(nf * flit_time + length * CHIPLET["prop"]
                    + CHIPLET["pipeline"])
    expect(len(lats) == len(trace["messages"]), "latency model incomplete")
    lats.sort()
    k = len(lats)

    def pct(p):
        rank = int(-(-p * k // 100)) - 1
        return lats[max(0, min(k - 1, rank))]
    tol = 1e-6
    expect(abs(res["p50_ns"] - pct(50)) <= tol, "p50 %r != own %r"
           % (res["p50_ns"], pct(50)))
    expect(abs(res["p99_ns"] - pct(99)) <= tol, "p99 %r != own %r"
           % (res["p99_ns"], pct(99)))
    expect(abs(res["max_ns"] - lats[-1]) <= tol, "max latency")
    expect(abs(res["mean_ns"] - sum(lats) / k) <= tol, "mean latency")


@test("T_sim_determinism", "simulator.py")
def _t_sim_det(mod, c):
    t, trace = _sim_trace(c)
    tab = c.routing.build_routing(t, "minhop_vc")
    pl = mod.placement_for(t, "row_major")
    r1 = mod.simulate(t, tab, trace, mod.CHIPLET, pl, vc_provisioned=6)
    r2 = mod.simulate(t, tab, trace, mod.CHIPLET, pl, vc_provisioned=6)
    expect(own_canon_digest(r1) == own_canon_digest(r2),
           "simulate not deterministic")


@test("T_sim_deadlock_injection", "simulator.py")
def _t_sim_deadlock(mod, c):
    mesh = c.topologies.mesh((2, 2))

    class Cyclic:
        policy = "synthetic"
        faults = frozenset()

        def __init__(self, t):
            self.t = t

        def path(self, src, dst, faults=frozenset()):
            cyc = {(0, 3): [0, 1, 3], (1, 2): [1, 3, 2],
                   (3, 0): [3, 2, 0], (2, 1): [2, 0, 1]}
            p = cyc.get((src, dst))
            return list(p) if p else None

        def vc_of_hop(self, hop_index, path_len):
            return 0

    big = 64 * 70
    msgs = [{"id": i, "src": s, "dst": d, "bytes": big, "ready_ns": 0,
             "dep": None}
            for i, (s, d) in enumerate(((0, 3), (1, 2), (3, 0), (2, 1)))]
    trace = {"schema": SCHEMA_TRACE, "workload": "saturation_probe",
             "n": 4, "hw_arm": "chiplet", "messages": msgs,
             "compute_windows_ns": []}
    res = mod.simulate(mesh, Cyclic(mesh), trace, mod.CHIPLET,
                       mod.placement_for(mesh, "row_major"))
    expect(res["deadlock_detected"] is True,
           "injected deadlock not flagged (deadlock=%r undelivered=%d)"
           % (res["deadlock_detected"], res["undelivered_messages"]))
    expect(res["undelivered_messages"] > 0,
           "injected deadlock delivered everything")


@test("T_sim_vcs_charged", "simulator.py")
def _t_sim_vcs(mod, c):
    t, trace = _sim_trace(c)
    tab = c.routing.build_routing(t, "minhop_vc")
    pl = mod.placement_for(t, "row_major")
    res = mod.simulate(t, tab, trace, mod.CHIPLET, pl, vc_provisioned=6)
    expect(res["vcs_charged"] >= 6, "vcs_charged %r < provisioned 6 (F5)"
           % res["vcs_charged"])
    expect(res["vcs_charged"] >= res["vcs_used_observed"],
           "vcs_charged < observed")


@test("T_sim_budget_vector_list", "simulator.py")
def _t_sim_bv(mod, c):
    class Fake:
        meta = {"tx_lanes": [2, 3, 3], "rx_lanes": 3, "wire_pairs": 6,
                "cable_groups": 6}
    bv = mod._budget_vector(Fake())
    expect(bv[0] is None, "list tx_lanes max-reduced to %r (F3)" % (bv[0],))


@test("T_sim_saturation", "simulator.py")
def _t_sim_sat(mod, c):
    t = c.topologies.circulant(12, (1, 5))
    tab = c.routing.build_routing(t, "minhop_vc")
    pl = mod.placement_for(t, "row_major")
    sp = mod.saturation_probe(t, tab, mod.CHIPLET, pl, msgs_per_node=2,
                              msg_bytes=1024, vc_provisioned=6)
    expect(sp["delivered_messages"] == t.n * 2
           and sp["deadlock_detected"] is False, "saturation delivery")
    expect(sp["arc_util_max"] <= 1.0 + 1e-9,
           "arc_util_max %r > 1 (serializer sharing broken)"
           % sp["arc_util_max"])


@test("T_sim_compute_bound_e2e", "simulator.py")
def _t_sim_cb(mod, c):
    import os as _os
    # exercise run_benchmark's own e2e computation (window-aware max)
    suite = {"circ12": c.topologies.circulant(12, (1, 5)),
             "kautz12": c.topologies.kautz_generalized(12, 2)}
    traces = [c.workloads.compute_bound_control_trace(12)]
    res = mod.run_benchmark(suite, traces, out_path=_os.devnull,
                            arms=("chiplet",), fault_samples=1,
                            saturation=False)
    for tname in sorted(suite):
        w = res["arms"]["chiplet"][tname]["workloads"]
        expect("compute_bound_control" in w, "control trace missing")
        expect(w["compute_bound_control"]["e2e_step_ns"] == 5000000,
               "%s compute-bound e2e %r != window end 5000000 "
               "(e2e ignores compute windows?)"
               % (tname, w["compute_bound_control"]["e2e_step_ns"]))
    e2es = [res["arms"]["chiplet"][t]["workloads"]["compute_bound_control"]
            ["e2e_step_ns"] for t in sorted(suite)]
    expect(len(set(e2es)) == 1, "compute-bound E2E differs across topologies")


@test("T_sim_permuted_placement", "simulator.py")
def _t_sim_perm(mod, c):
    t = c.topologies.circulant(12, (1, 5))
    a = mod.placement_for(t, "permuted:5")
    b = mod.placement_row_major(t)
    expect(a["pos"] != b["pos"], "permuted placement == row-major")
    a2 = mod.placement_for(t, "permuted:5")
    expect(a["pos"] == a2["pos"], "permuted placement not deterministic")


@test("T_sim_identity_wakeup", "simulator.py")
def _t_sim_identity(mod, c):
    """Identity-vs-equality channel-key class.

    Congested run on a small topology with the up_down policy (heavy
    channel sharing across pairs => equal-but-distinct key tuple objects).
    A missed wakeup from an `is not` comparison shows up as undelivered
    messages, a deadlock flag, or a result digest different from the real
    module.
    """
    t = c.topologies.mesh((2, 3))
    tab = c.routing.build_routing(t, "up_down")
    pl = mod.placement_for(t, "row_major")
    n = t.n
    msgs = []
    mid = 0
    for s in range(n):
        for d in range(n):
            if s == d:
                continue
            for rep in range(3):
                msgs.append({"id": mid, "src": s, "dst": d,
                             "bytes": 64 * 40, "ready_ns": 0, "dep": None})
                mid += 1
    trace = {"schema": SCHEMA_TRACE, "workload": "saturation_probe",
             "n": n, "hw_arm": "chiplet", "messages": msgs,
             "compute_windows_ns": []}
    res = mod.simulate(t, tab, trace, mod.CHIPLET, pl, vc_provisioned=2)
    expect(res["delivered_messages"] == len(msgs)
           and res["deadlock_detected"] is False,
           "congested shared-channel run: delivered=%d/%d deadlock=%r "
           "(missed wakeup from identity comparison?)"
           % (res["delivered_messages"], len(msgs),
              res["deadlock_detected"]))
    real = c.simulator.simulate(t, tab, trace, c.simulator.CHIPLET, pl,
                                vc_provisioned=2)
    expect(own_canon_digest(res) == own_canon_digest(real),
           "congested run digest differs from real module")


@test("T_sim_behavior_oracle", "simulator.py")
def _t_sim_oracle(mod, c):
    t, trace = _sim_trace(c)
    tab = c.routing.build_routing(t, "minhop_vc")
    pl = mod.placement_for(t, "row_major")
    a = mod.simulate(t, tab, trace, mod.CHIPLET, pl, vc_provisioned=6)
    b = c.simulator.simulate(t, tab, trace, c.simulator.CHIPLET, pl,
                             vc_provisioned=6)
    expect(own_canon_digest(a) == own_canon_digest(b),
           "simulate result differs from real module")
    # congested trace (backpressure behavior)
    n = t.n
    msgs = [{"id": i, "src": i % n, "dst": (i * 7 + 3) % n,
             "bytes": 64 * 30, "ready_ns": 0, "dep": None}
            for i in range(4 * n) if (i % n) != ((i * 7 + 3) % n)]
    for i, m in enumerate(msgs):
        m["id"] = i
    trace2 = {"schema": SCHEMA_TRACE, "workload": "saturation_probe",
              "n": n, "hw_arm": "chiplet", "messages": msgs,
              "compute_windows_ns": []}
    a = mod.simulate(t, tab, trace2, mod.CHIPLET, pl, vc_provisioned=6)
    b = c.simulator.simulate(t, tab, trace2, c.simulator.CHIPLET, pl,
                             vc_provisioned=6)
    expect(own_canon_digest(a) == own_canon_digest(b),
           "congested simulate result differs from real module")


# ===========================================================================
# Mutant definitions: (name, file, old, new, intended kill tests)
# All `old` strings verified to occur EXACTLY ONCE in the current sources.
# ===========================================================================

_AUTO_OLD = (
    'Wire pairs unchanged at 1 per arc.\n    """\n    arcs = []\n'
    '    for u in range(n):\n        for v in sorted(out_adj[u]):\n'
    '            arcs.append((u, v))\n    arcs.sort()\n'
    '    arc_index = {a: i for i, a in enumerate(arcs)}\n    seen = set()\n'
    '    groups = []\n    for i, (u, v) in enumerate(arcs):\n'
    '        if i in seen:\n            continue\n'
    '        j = arc_index.get((v, u))')
_AUTO_NEW = _AUTO_OLD.replace('j = arc_index.get((v, u))', 'j = None')

_DUP_OLD = (
    'Arcs without a reverse (should not happen for torus/mesh) become'
    ' singletons.\n    """\n    arcs = []\n    for u in range(n):\n'
    '        for v in sorted(out_adj[u]):\n            arcs.append((u, v))\n'
    '    arcs.sort()\n    arc_index = {a: i for i, a in enumerate(arcs)}\n'
    '    seen = set()\n    groups = []\n    for i, (u, v) in enumerate(arcs):\n'
    '        if i in seen:\n            continue\n'
    '        j = arc_index.get((v, u))')
_DUP_NEW = _DUP_OLD.replace('j = arc_index.get((v, u))', 'j = None')

_AG_DEP_OLD = (
    '            if s > 0:\n'
    '                dep = base_id + (s - 1) * n + (p - 1) % n\n'
    '            elif dep0 is not None:\n                dep = dep0[p]\n'
    '            else:\n                dep = None')
_AG_DEP_NEW = (
    '            if s > 0:\n                dep = None\n'
    '            elif dep0 is not None:\n                dep = dep0[p]\n'
    '            else:\n                dep = None')

_TREE_SUM_OLD = (
    '        all_slots = list(range(n))\n'
    '        m1, o1, mid, last = _tree_convergecast(\n'
    '            t, trees, lambda u: M, lambda u: all_slots, 0, mode="sum")')
_TREE_SUM_NEW = _TREE_SUM_OLD.replace('mode="sum")', 'mode="copy")')

_RING_ANALYTIC_OLD = (
    '        analytic = 2 * (n - 1) * M if n > 1 else 0\n'
    '        extra["ideal_steps"] = 2 * (n - 1) if n > 1 else 0')
_RING_ANALYTIC_NEW = (
    '        analytic = (n - 1) * M if n > 1 else 0\n'
    '        extra["ideal_steps"] = 2 * (n - 1) if n > 1 else 0')

_VT_OLD = (
    '    vt = t.meta.get("vertex_transitive")\n'
    '    if vt is True:\n        sources = [0]')
_VT_NEW = (
    '    vt = t.meta.get("vertex_transitive")\n'
    '    if vt is True or (len(set(len(t.out_adj[u]) for u in range(n))) == 1\n'
    '                      and len(set(len(t.in_adj[u]) for u in range(n))) == 1):\n'
    '        sources = [0]')

_PCT_OLD = (
    '        def pct(p):\n            if k == 0:\n                return 0.0\n'
    '            rank = int(math.ceil(p / 100.0 * k)) - 1')
_PCT_NEW = (
    '        def pct(p):\n            if k == 0:\n                return 0.0\n'
    '            rank = int(math.ceil(p / 100.0 * k))')

_DEADLOCK_OLD = (
    '        deadlock = any(m["injected"] and m["completion"] is None'
    ' and not m["no_path"]\n                       for m in self.messages)')
_DEADLOCK_NEW = '        deadlock = False'

MUTANTS = [
    # ---- topologies.py ----
    ("topo_kautz_sign", "topologies.py",
     "y = (-d * x - i) % n", "y = (d * x - i) % n",
     ["T_topo_kautz_adj", "T_topo_oracle"]),
    ("topo_kautz_no_selfloop_guard", "topologies.py",
     "            if y == x:\n                raise ValueError(",
     "            if False:\n                raise ValueError(",
     ["T_topo_kautz30_raises"]),
    ("topo_kautz_degree_drop", "topologies.py",
     '                "(duplicate neighbors); parameters invalid" % (n, d, x, len(nbrs), d))\n        out_adj.append(sorted(nbrs))',
     '                "(duplicate neighbors); parameters invalid" % (n, d, x, len(nbrs), d))\n        out_adj.append(sorted(nbrs)[:-1])',
     ["T_topo_kautz_adj", "T_topo_oracle"]),
    ("topo_auto_groups_no_pairing", "topologies.py",
     _AUTO_OLD, _AUTO_NEW, ["T_topo_kautz_groups"]),
    ("topo_duplex_groups_no_pairing", "topologies.py",
     _DUP_OLD, _DUP_NEW,
     ["T_topo_torus_duplex", "T_topo_cubic", "T_topo_json_duplex"]),
    ("topo_cubic_half_off", "topologies.py",
     "    half = n // 2", "    half = n // 2 + 1",
     ["T_topo_cubic"]),
    ("topo_rr_no_indeg_cap", "topologies.py",
     "                if in_deg[v] >= d:", "                if False:",
     ["T_topo_rr_degree"]),
    ("topo_torus_no_wrap", "topologies.py",
     "for nid, _dim, _dir in _grid_neighbors(u, dims, wrap=True):",
     "for nid, _dim, _dir in _grid_neighbors(u, dims, wrap=False):",
     ["T_topo_torus_duplex", "T_topo_oracle"]),
    ("topo_wp_len1", "topologies.py",
     "wp = len(g)", "wp = 1", ["T_topo_budget"]),
    ("topo_torus3d_marked_matched", "topologies.py",
     '        t.meta["reference_unmatched"] = True\n        suite["torus3d"] = t',
     '        t.meta["reference_unmatched"] = False\n        suite["torus3d"] = t',
     ["T_topo_suite"]),
    ("topo_json_undirected_flag", "topologies.py",
     'undirected = bool(data.get("undirected", False))',
     "undirected = False",
     ["T_topo_json_duplex"]),

    # ---- math_certs.py ----
    ("mc_maxflow_real_arcs_only_F1", "math_certs.py",
     "for v in residual_adj[u]:", "for v in t.out_adj[u]:",
     ["T_mc_maxflow_own"]),
    ("mc_flow_increment_double", "math_certs.py",
     "        flow += 1", "        flow += 2",
     ["T_mc_maxflow_own"]),
    ("mc_arcconn_vt_from_degree_F2", "math_certs.py",
     _VT_OLD, _VT_NEW, ["T_mc_arcconn_sources"]),
    ("mc_equal_split_frac_inverted", "math_certs.py",
     "frac = Fraction(sigma[v], sigma_w)",
     "frac = Fraction(sigma_w, sigma[v])", ["T_mc_equal_split_own"]),
    ("mc_equal_split_no_unit", "math_certs.py",
     "flow_into_w = Fraction(1) + delta[w]", "flow_into_w = delta[w]",
     ["T_mc_equal_split_own"]),
    ("mc_total_hops_one", "math_certs.py",
     "total_hops += dw", "total_hops += 1", ["T_mc_equal_split_own"]),
    ("mc_layers_offbyone", "math_certs.py",
     "layers0 = [1] + [layer_counts.get(d, 0) for d in range(1, max_d + 1)]",
     "layers0 = [layer_counts.get(d, 0) for d in range(1, max_d + 1)]",
     ["T_mc_bfs_own"]),
    ("mc_fault_ignores_nodes", "math_certs.py",
     "if v in banned_nodes:", "if False:", ["T_mc_fault_own"]),
    ("mc_witness_peak_tamper", "math_certs.py",
     '"peak_arc_load": Fraction(1551, 2),',
     '"peak_arc_load": Fraction(1551, 3),', ["T_mc_witness_constants"]),
    ("mc_gini_denominator", "math_certs.py",
     "gini = abs_sum / (2 * k * load_sum)", "gini = abs_sum / (k * load_sum)",
     ["T_mc_equal_split_own"]),

    # ---- routing.py ----
    ("rt_minhop_vc_zero", "routing.py",
     "return (p, tuple(range(len(p) - 1)))",
     "return (p, tuple([0] * (len(p) - 1)))",
     ["T_rt_vc_hopindex", "T_rt_cdg_own"]),
    ("rt_path_not_reversed", "routing.py",
     "        path.reverse()\n        p = tuple(path)",
     "        p = tuple(path)", ["T_rt_paths_own"]),
    ("rt_updown_vcs_zero", "routing.py",
     "vcs = (0,) * i + (1,) * (hops - i)", "vcs = (0,) * hops",
     ["T_rt_oracle"]),
    ("rt_kahn_indeg_sign", "routing.py",
     "indeg[nb] -= 1", "indeg[nb] += 1", ["T_rt_cdg_own"]),
    ("rt_witness_disabled", "routing.py",
     "witness = _find_witness_cycle(channels, adj, indeg)",
     "witness = None", ["T_rt_cdg_rejects_cycle"]),
    ("rt_reroute_ignores_fault", "routing.py",
     "new_faults = frozenset(set(table.faults) | {failed_arc})",
     "new_faults = frozenset(table.faults)", ["T_rt_reroute"]),
    ("rt_vc_no_pathlen_check", "routing.py",
     "if path_len != len(path) - 1:", "if False:", ["T_rt_vc_raises"]),
    ("rt_unreachable_empty", "routing.py",
     "        if ent is None:\n            return None\n        return list(ent[0])",
     "        if ent is None:\n            return []\n        return list(ent[0])",
     ["T_rt_unreachable_none"]),
    ("rt_bfs_order_reversed", "routing.py",
     "for v in t.out_adj[u]:", "for v in reversed(t.out_adj[u]):",
     ["T_rt_paths_oracle"]),
    ("rt_loads_subtree", "routing.py",
     "s += sub[c]", "s = sub[c]", ["T_rt_arc_loads_own"]),

    # ---- collectives.py ----
    ("col_M_guard_removed_E1", "collectives.py",
     "if M < n:", "if False:", ["T_col_M_guard"]),
    ("col_ring_chunk_sign", "collectives.py",
     "c = (p - s) % n", "c = (p + s) % n", ["T_col_ring_numeric"]),
    ("col_ring_ag_dep_broken", "collectives.py",
     _AG_DEP_OLD, _AG_DEP_NEW, ["T_col_dep_depth"]),
    ("col_tree_convergecast_copy", "collectives.py",
     _TREE_SUM_OLD, _TREE_SUM_NEW, ["T_col_verify_battery"]),
    ("col_halving_known_size", "collectives.py",
     "known = 1 << k", "known = 1 << (k + 1)", ["T_col_halving_numeric"]),
    ("col_alltoall_skips_diag", "collectives.py",
     "if b > 0:", "if b > 0 and i != j:", ["T_col_alltoall"]),
    ("col_zipf_remainder_off", "collectives.py",
     "for j in fracs[:remainder]:", "for j in fracs[:remainder + 1]:",
     ["T_col_zipf"]),
    ("col_slice_remainder_last", "collectives.py",
     "return [base + (1 if i < rem else 0) for i in range(n)]",
     "return [base + (1 if i >= n - rem else 0) for i in range(n)]",
     ["T_col_ring_numeric", "T_col_totals"]),
    ("col_ring_analytic_half", "collectives.py",
     _RING_ANALYTIC_OLD, _RING_ANALYTIC_NEW, ["T_col_totals"]),

    # ---- workloads.py ----
    ("wl_tp_dep_removed", "workloads.py",
     "dep = prev.get((u, v)) if layer > 0 else None", "dep = None",
     ["T_wl_tp_structure"]),
    ("wl_moe_shared_lcg", "workloads.py",
     "lcg_dst = _Lcg(SEED_MOE + 2)", "lcg_dst = lcg_bytes",
     ["T_wl_moe_equal"]),
    ("wl_group_size_min", "workloads.py",
     "return max(fitting) if fitting else min(divisors)",
     "return min(fitting) if fitting else min(divisors)",
     ["T_wl_tp_structure"]),
    ("wl_control_window_shrunk", "workloads.py",
     "CONTROL_WINDOW_NS = 5000000", "CONTROL_WINDOW_NS = 5000",
     ["T_wl_control"]),
    ("wl_permuted_seed_fixed", "workloads.py",
     'placement="permuted:%d" % int(seed)', 'placement="permuted:0"',
     ["T_wl_control"]),
    ("wl_lb_lane_rate", "workloads.py",
     "inject_ns = Fraction(busiest, LB_TX_LANES * LB_LANE_BYTES_PER_NS)",
     "inject_ns = Fraction(busiest, LB_TX_LANES * 8)", ["T_wl_lb_own"]),
    ("wl_cp_ring_unshuffled", "workloads.py",
     "lcg.shuffle(order)  # ring order not placement-aligned (fair)",
     "order = list(order)  # unshuffled mutant", ["T_wl_cp_ring"]),
    ("wl_digest_noncanonical", "workloads.py",
     'canon = json.dumps(trace, sort_keys=True, separators=(",", ":"))',
     "canon = json.dumps(trace)", ["T_wl_digest_own"]),

    # ---- simulator.py ----
    ("sim_identity_vs_equality", "simulator.py",
     "if flit.waiter_of != ch.key:  # value equality, NOT identity",
     "if flit.waiter_of is not ch.key:  # value equality, NOT identity",
     ["T_sim_identity_wakeup"]),
    ("sim_serializer_per_channel", "simulator.py",
     "self.arc_ser[arc] = start + self.flit_time",
     "self.arc_ser[ch.key] = start + self.flit_time",
     ["T_sim_saturation", "T_sim_behavior_oracle"]),
    ("sim_credit_leak", "simulator.py",
     "        ch.occ -= 1\n        self._schedule(_EV_CREDIT, ch, now)",
     "        self._schedule(_EV_CREDIT, ch, now)", ["T_sim_payload_flits"]),
    ("sim_cap_flits_doubled", "simulator.py",
     "self.cap_flits = max(1, hw.vc_buffer_bytes // hw.flit_bytes)",
     "self.cap_flits = max(1, 2 * (hw.vc_buffer_bytes // hw.flit_bytes))",
     ["T_sim_behavior_oracle"]),
    ("sim_vcs_ignores_provisioned_F5", "simulator.py",
     "vcs_charged = max(vcs_observed, int(self.vc_provisioned))",
     "vcs_charged = vcs_observed", ["T_sim_vcs_charged"]),
    ("sim_budget_vector_max_F3", "simulator.py",
     "        if isinstance(v, list):\n            return None",
     "        if isinstance(v, list):\n            return max(v) if v else None",
     ["T_sim_budget_vector_list"]),
    ("sim_serdes_tx_uses_rx_rate", "simulator.py",
     "self.e_serdes_tx += bits * self.hw.serdes_tx_pj_per_bit",
     "self.e_serdes_tx += bits * self.hw.serdes_rx_pj_per_bit",
     ["T_sim_energy_own"]),
    ("sim_pct_rank_offbyone", "simulator.py",
     _PCT_OLD, _PCT_NEW, ["T_sim_percentiles"]),
    ("sim_latencies_unsorted", "simulator.py",
     'latencies = sorted(m["completion"] - m["eff_ready"] for m in completed)',
     'latencies = [m["completion"] - m["eff_ready"] for m in completed]',
     ["T_sim_percentiles"]),
    ("sim_deadlock_disabled", "simulator.py",
     _DEADLOCK_OLD, _DEADLOCK_NEW, ["T_sim_deadlock_injection"]),
    ("sim_e2e_ignores_windows", "simulator.py",
     'e2e = max([res["makespan_ns"]] + [w[1] for w in wins])',
     'e2e = res["makespan_ns"]', ["T_sim_compute_bound_e2e"]),
    ("sim_permuted_identity", "simulator.py",
     "pos[i], pos[j] = pos[j], pos[i]", "pass",
     ["T_sim_permuted_placement"]),
    ("sim_nflits_plus_one", "simulator.py",
     "return 1 + -(-(nbytes - payload_first) // hw.flit_bytes)",
     "return 2 + -(-(nbytes - payload_first) // hw.flit_bytes)",
     ["T_sim_payload_flits"]),
]


# ===========================================================================
# Runner
# ===========================================================================

def _real_module(filename):
    import importlib
    return importlib.import_module("cayley_fabric." + filename[:-3])


def run_suite(min_mutants=50, verbose=False):
    c = ctx()
    files = sorted({f for (_n, f, _o, _w, _i) in MUTANTS})
    real = {f: _real_module(f) for f in files}

    # baseline sanity: every test must pass against the REAL module
    baseline_failures = []
    for t in TESTS:
        for f in t["files"]:
            try:
                t["fn"](real[f], c)
            except Exception as exc:  # noqa: BLE001
                baseline_failures.append("%s on %s: %r"
                                         % (t["id"], f, exc))
    if baseline_failures:
        return {
            "schema": "cayley-fabric-mutate/1",
            "ok": False,
            "error": "baseline test failures (verifier bug, not mutants)",
            "baseline_failures": baseline_failures,
        }

    results = []
    for idx, (name, fname, old, new, intended) in enumerate(MUTANTS):
        entry = {"idx": idx, "name": name, "file": fname,
                 "intended": list(intended)}
        try:
            mod, modname = load_mutant(idx, fname, old, new)
        except Exception as exc:  # noqa: BLE001
            entry["error"] = "load failed: %r" % exc
            results.append(entry)
            continue
        kills = []
        try:
            for t in TESTS:
                if fname not in t["files"]:
                    continue
                try:
                    t["fn"](mod, c)
                except Exception:  # noqa: BLE001
                    kills.append(t["id"])
        finally:
            unload_mutant(modname)
        entry["killed"] = bool(kills)
        entry["killed_by"] = kills
        entry["misattributed"] = bool(kills) and not (
            set(kills) & set(intended))
        results.append(entry)
        if verbose:
            sys.stdout.write("mutant %-36s killed=%s by=%s%s\n"
                             % (name, entry["killed"], kills,
                                " MISATTRIBUTED" if entry["misattributed"]
                                else ""))

    survivors = [r for r in results if r.get("killed") is False
                 and "error" not in r]
    errors = [r for r in results if "error" in r]
    misattributed = [r for r in results if r.get("misattributed")]
    ok = (len(MUTANTS) >= min_mutants and not survivors and not errors
          and not misattributed)
    return {
        "schema": "cayley-fabric-mutate/1",
        "ok": ok,
        "n_mutants": len(MUTANTS),
        "n_tests": len(TESTS),
        "n_killed": sum(1 for r in results if r.get("killed")),
        "n_survivors": len(survivors),
        "n_misattributed": len(misattributed),
        "n_errors": len(errors),
        "survivors": [r["name"] for r in survivors],
        "misattributed": [r["name"] for r in misattributed],
        "errors": [{"name": r["name"], "error": r["error"]}
                   for r in errors],
        "results": results,
    }


# ===========================================================================
# CLI
# ===========================================================================

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="cayley_fabric.mutate_fabric",
        description="In-memory mutation testing suite: >=50 mutants, "
                    "0 survivors, 0 misattributed, 0 temp files.")
    parser.add_argument("--min-mutants", type=int, default=50,
                        help="required mutant count (default 50)")
    parser.add_argument("--out", default=None, help="write report JSON here")
    parser.add_argument("--verbose", action="store_true",
                        help="per-mutant progress on stdout")
    args = parser.parse_args(argv)
    if args.min_mutants < 1:
        sys.stderr.write("error: --min-mutants must be >= 1\n")
        return 2
    report = run_suite(min_mutants=args.min_mutants, verbose=args.verbose)
    text = json.dumps(report, indent=1, sort_keys=True) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
    if "error" in report:
        sys.stderr.write("error: %s\n%s\n"
                         % (report["error"],
                            "\n".join(report.get("baseline_failures", []))))
        return 1
    sys.stdout.write(
        "mutate_fabric: %d mutants, %d killed, %d survivors, "
        "%d misattributed, %d errors -> %s\n"
        % (report["n_mutants"], report["n_killed"], report["n_survivors"],
           report["n_misattributed"], report["n_errors"],
           "OK" if report["ok"] else "FAIL"))
    for name in report["survivors"]:
        sys.stdout.write("SURVIVOR: %s\n" % name)
    for name in report["misattributed"]:
        sys.stdout.write("MISATTRIBUTED: %s\n" % name)
    for e in report["errors"]:
        sys.stdout.write("ERROR: %s: %s\n" % (e["name"], e["error"]))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())


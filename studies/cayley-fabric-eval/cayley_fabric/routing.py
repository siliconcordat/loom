"""cayley_fabric/routing.py: deterministic deadlock-free routing + CDG certificates.

Interface: INTERFACE_CONTRACT.md section 5. Pure Python
stdlib, fully deterministic, exact arithmetic only (int / Fraction, no floats
anywhere in this module).

Policies (``build_routing(t, policy)``):

``minhop_vc``
    BFS shortest paths (deterministic: neighbors visited in sorted order, so
    ties break toward the smallest node id). VC of hop ``i`` is ``i``
    (``vc = hop_index``). The channel dependency graph (CDG) is acyclic by
    construction: every CDG edge strictly increases the VC, so no directed
    cycle can exist. Cost: ``min_vcs`` = diameter (max hops over all pairs).

``up_down``
    up*/down* routing through a fixed root (node 0): an in-arborescence
    (arcs directed toward the root) phase on VC 0, then an out-arborescence
    (arcs directed away from the root) phase on VC 1, joined at the
    lowest-common-ancestor of src and dst. Works on any strongly connected
    digraph (directed arcs respected). Acyclic: the VC never decreases along
    any path, and within one VC the tree depth is strictly monotone.
    Cost: exactly 2 VCs, but paths are longer than minimal (bounded by
    2 * diameter).

``dim_order``
    Dimension-ordered (XY / XYZ) routing for torus/mesh topologies
    (``meta["dims"]``). Torus uses the dateline VC scheme: VC 0 before the
    wrap-around arc of the current dimension, VC 1 from the wrap arc onward,
    reset to VC 0 on entering the next dimension -> 2 VCs. Mesh (no wrap)
    needs 1 VC. Acyclic: (dimension, VC) is lexicographically non-decreasing
    along every CDG edge, and within one (dimension, VC) class the channels
    form disjoint directed paths (minimal dimension-order routing never
    reverses direction inside a dimension).

``certify_cdg_acyclic(t, table)`` builds the EXACT channel dependency graph
``(arc, vc) -> (next_arc, next_vc)`` over all ordered node pairs and proves
zero directed cycles with Kahn's topological sort. On failure it returns a
concrete witness cycle. It also reports the minimum VC count the table
actually requires (``min_vcs`` = max VC used + 1) so the simulator can charge
VC buffer area honestly (contract section 9).

``reroute_single_fault(t, table, failed_arc)`` returns a new routing table
that avoids the failed arc while preserving CDG acyclicity (re-certified by
``certify_cdg_acyclic``), with exact worst-case hop inflation and peak arc
congestion statistics attached as ``.fault_stats``.

Call pattern (locked by simulator.py section 8): ``path(src, dst, faults=..)``
immediately followed by ``vc_of_hop(0..hops-1, hops)`` for the same pair.
``vc_of_hop`` raises ``ValueError`` on any contract violation — never a
silent wrong VC. ``path`` returns ``None`` when the destination is
unreachable under the effective faults (contract section 5 / lead turn 2).

Fault model: ``path(src, dst, faults)`` routes on the graph minus
``(table faults Union passed faults)``; passing no faults uses the table's own
fault set. Pairs that cannot use the table's native policy under extra faults
fall back to BFS min-hop with ``vc = hop_index`` for the whole pair (each
pair's path is single-discipline, so CDG edges never mix disciplines; the
certifier still verifies the whole table concretely).
"""
from __future__ import annotations

import heapq
from fractions import Fraction

POLICIES = ("minhop_vc", "up_down", "dim_order")

_MISS = object()


def ceil_log2(n):
    """Smallest k with 2**k >= n, exact integer arithmetic."""
    if n <= 1:
        return 0
    return (n - 1).bit_length()


def _coords(u, dims):
    """Row-major node id -> coordinate tuple (matches topologies.py)."""
    coords = []
    rem = u
    for d in reversed(dims):
        coords.append(rem % d)
        rem //= d
    coords.reverse()
    return coords


def _node_id(coords, dims):
    nid = 0
    for c, d in zip(coords, dims):
        nid = nid * d + c
    return nid


def _bfs_full(t, src, faults):
    """Deterministic BFS from src on graph minus faults.

    Returns (parent, dist, order). parent[src] == src; unreachable nodes have
    parent -1 / dist -1. Neighbors are visited in sorted order (out_adj is
    sorted), so parent choices are deterministic.
    """
    n = t.n
    parent = [-1] * n
    dist = [-1] * n
    parent[src] = src
    dist[src] = 0
    order = [src]
    qi = 0
    while qi < len(order):
        u = order[qi]
        qi += 1
        du = dist[u] + 1
        for v in t.out_adj[u]:
            if (u, v) in faults:
                continue
            if parent[v] == -1:
                parent[v] = u
                dist[v] = du
                order.append(v)
    return parent, dist, order


def build_spanning_trees(t, root=0, faults=frozenset(), rotate=0):
    """Deterministic in-arborescence + out-arborescence pair rooted at ``root``.

    Works on directed graphs: the out-tree follows arc directions away from
    the root (BFS on out_adj); the in-tree follows arc directions toward the
    root (BFS on in_adj, i.e. the reversed graph). ``rotate`` cyclically
    rotates the neighbor visit order (used by collectives.py to build
    diversified tree pairs for multi-tree schedules).

    Returns (in_parent, out_parent, in_depth, out_depth, root). Nodes that
    cannot reach / be reached from the root under ``faults`` have depth -1.
    """
    n = t.n
    faults = frozenset(tuple(a) for a in faults)
    root = int(root)
    if not 0 <= root < n:
        raise ValueError("build_spanning_trees: root %r out of range" % (root,))

    def rotated(seq):
        if not seq or rotate % len(seq) == 0:
            return seq
        r = rotate % len(seq)
        return seq[r:] + seq[:r]

    out_parent = [-1] * n
    out_depth = [-1] * n
    out_parent[root] = root
    out_depth[root] = 0
    order = [root]
    qi = 0
    while qi < len(order):
        u = order[qi]
        qi += 1
        for v in rotated(t.out_adj[u]):
            if (u, v) in faults:
                continue
            if out_parent[v] == -1:
                out_parent[v] = u
                out_depth[v] = out_depth[u] + 1
                order.append(v)

    in_parent = [-1] * n
    in_depth = [-1] * n
    in_parent[root] = root
    in_depth[root] = 0
    order = [root]
    qi = 0
    while qi < len(order):
        u = order[qi]
        qi += 1
        for v in rotated(t.in_adj[u]):
            # arc (v, u) exists; v routes toward the root via u
            if (v, u) in faults:
                continue
            if in_parent[v] == -1:
                in_parent[v] = u
                in_depth[v] = in_depth[u] + 1
                order.append(v)
    return in_parent, out_parent, in_depth, out_depth, root


class RoutingTable:
    """Deterministic routing table for one topology + policy + fault set.

    See module docstring for the policy semantics and the locked
    path()/vc_of_hop() call pattern.
    """

    def __init__(self, t, policy, faults=frozenset()):
        if policy not in POLICIES:
            raise ValueError("unknown routing policy %r; expected one of %r"
                             % (policy, POLICIES))
        self.t = t
        self.policy = policy
        faults = frozenset(tuple(a) for a in faults)
        arc_set = set(t.arcs)
        for a in faults:
            if a not in arc_set:
                raise ValueError("fault arc %r not in topology %r"
                                 % (a, t.name))
        self.faults = faults
        self._arc_set = set(t.arcs)
        self._cache = {}       # (src, dst, eff_faults) -> (path_tuple, vc_tuple) | None
        self._bfs_cache = {}   # (src, eff_faults) -> (parent, dist, order)
        self._last_key = None
        self._trees = None
        self._dims = None
        if policy == "up_down":
            self._trees = build_spanning_trees(t, root=0, faults=self.faults)
        elif policy == "dim_order":
            dims = t.meta.get("dims")
            if not dims:
                raise ValueError(
                    "dim_order policy requires meta['dims'] (torus/mesh); "
                    "topology %r has construction %r"
                    % (t.name, t.meta.get("construction")))
            wrap = t.meta.get("construction") == "torus"
            self._dims = (tuple(int(d) for d in dims), bool(wrap))
        # populated by reroute_single_fault
        self.fault_stats = None
        self.rerouted_from_policy = None

    # -- BFS helpers ------------------------------------------------------

    def bfs_tree(self, src, faults=frozenset()):
        """Public: deterministic BFS parent array from src under faults.

        Used by collectives.py for exact arc-load aggregation on minhop
        tables. Returns (parent, dist, order).
        """
        faults = frozenset(tuple(a) for a in faults)
        eff = self.faults | faults
        key = (src, eff)
        ent = self._bfs_cache.get(key)
        if ent is None:
            ent = _bfs_full(self.t, src, eff)
            self._bfs_cache[key] = ent
        return ent

    # -- path computation -------------------------------------------------

    def _compute_minhop(self, src, dst, faults):
        parent, _dist, _order = self.bfs_tree(src, faults)
        if parent[dst] == -1:
            return None
        path = [dst]
        cur = dst
        while cur != src:
            cur = parent[cur]
            path.append(cur)
        path.reverse()
        p = tuple(path)
        return (p, tuple(range(len(p) - 1)))

    def _compute_updown(self, src, dst):
        in_parent, out_parent, in_depth, out_depth, root = self._trees
        if in_depth[src] == -1 or out_depth[dst] == -1:
            return None
        up = [src]
        cur = src
        while cur != root:
            cur = in_parent[cur]
            up.append(cur)
        dn = [dst]
        cur = dst
        while cur != root:
            cur = out_parent[cur]
            dn.append(cur)
        pos_dn = {node: i for i, node in enumerate(dn)}
        best = None
        for i, node in enumerate(up):
            j = pos_dn.get(node)
            if j is None:
                continue
            cost = i + j
            if best is None or cost < best[0] or (cost == best[0] and node < best[1]):
                best = (cost, node, i, j)
        if best is None:
            return None
        _cost, _lca, i, j = best
        path = up[:i + 1] + list(reversed(dn[:j + 1]))[1:]
        p = tuple(path)
        hops = len(p) - 1
        vcs = (0,) * i + (1,) * (hops - i)
        return (p, vcs)

    def _compute_dimorder(self, src, dst, faults):
        dims, wrap = self._dims
        t = self.t
        cur = _coords(src, dims)
        target = _coords(dst, dims)
        path = [src]
        vcs = []
        for dim in range(len(dims)):
            d = dims[dim]
            if cur[dim] == target[dim]:
                continue
            if wrap:
                delta = (target[dim] - cur[dim]) % d
                if delta <= d - delta:
                    direction = 1
                    steps = delta
                else:
                    direction = -1
                    steps = d - delta
            else:
                diff = target[dim] - cur[dim]
                direction = 1 if diff > 0 else -1
                steps = abs(diff)
            vc = 0
            for _s in range(steps):
                nxt = list(cur)
                if wrap:
                    nxt[dim] = (cur[dim] + direction) % d
                    crosses = ((direction == 1 and cur[dim] == d - 1)
                               or (direction == -1 and cur[dim] == 0))
                else:
                    nxt[dim] = cur[dim] + direction
                    crosses = False
                arc = (_node_id(cur, dims), _node_id(nxt, dims))
                if arc in faults or arc not in self._arc_set:
                    # per-pair fallback: whole pair switches to minhop
                    # discipline (single discipline per pair; see module
                    # docstring)
                    return self._compute_minhop(src, dst, faults)
                if crosses:
                    vc = 1  # dateline arc and the rest of this dimension
                path.append(arc[1])
                vcs.append(vc)
                cur = nxt
        return (tuple(path), tuple(vcs))

    def _compute_dispatch(self, src, dst, eff):
        if src == dst:
            return ((src,), ())
        native = (eff == self.faults)
        if native and self.policy == "up_down":
            return self._compute_updown(src, dst)
        if native and self.policy == "dim_order":
            return self._compute_dimorder(src, dst, eff)
        return self._compute_minhop(src, dst, eff)

    # -- locked public interface (contract section 5) ----------------------

    def path(self, src, dst, faults=frozenset()):
        """Node-id path src..dst, or None if unreachable under faults."""
        src = int(src)
        dst = int(dst)
        if not (0 <= src < self.t.n and 0 <= dst < self.t.n):
            raise ValueError("path: node out of range (%r, %r)" % (src, dst))
        faults = frozenset(tuple(a) for a in faults)
        eff = self.faults | faults
        key = (src, dst, eff)
        ent = self._cache.get(key, _MISS)
        if ent is _MISS:
            ent = self._compute_dispatch(src, dst, eff)
            self._cache[key] = ent
        self._last_key = key
        if ent is None:
            return None
        return list(ent[0])

    def vc_of_hop(self, hop_index, path_len):
        """VC for hop ``hop_index`` of the most recent ``path()`` result.

        Raises ValueError on any contract violation (called before path(),
        path_len mismatch, hop index out of range).
        """
        key = self._last_key
        if key is None:
            raise ValueError("vc_of_hop called before any path() call")
        ent = self._cache.get(key, _MISS)
        if ent is _MISS or ent is None:
            raise ValueError("vc_of_hop called after an unreachable path()")
        path, vcs = ent
        if path_len != len(path) - 1:
            raise ValueError("vc_of_hop path_len %r does not match the last "
                             "path() result (%d hops)" % (path_len, len(path) - 1))
        if (not isinstance(hop_index, int) or isinstance(hop_index, bool)
                or hop_index < 0 or hop_index >= len(vcs)):
            raise ValueError("vc_of_hop hop_index %r out of range [0, %d)"
                             % (hop_index, len(vcs)))
        return vcs[hop_index]

    def channel_sequence(self, src, dst, faults=frozenset(), use_cache=True):
        """((arc, vc), ...) channel sequence for src->dst, or None.

        Public helper used by certify_cdg_acyclic and collectives.py.
        """
        faults = frozenset(tuple(a) for a in faults)
        eff = self.faults | faults
        key = (int(src), int(dst), eff)
        if use_cache:
            ent = self._cache.get(key, _MISS)
            if ent is _MISS:
                ent = self._compute_dispatch(key[0], key[1], eff)
                self._cache[key] = ent
        else:
            ent = self._compute_dispatch(key[0], key[1], eff)
        if ent is None:
            return None
        path, vcs = ent
        return tuple(((path[i], path[i + 1]), vcs[i]) for i in range(len(vcs)))


def build_routing(t, policy):
    """Contract section 5 entry point."""
    return RoutingTable(t, policy)


# --------------------------------------------------------------------------
# CDG acyclicity certifier
# --------------------------------------------------------------------------

def _find_witness_cycle(channels, adj, indeg):
    """DFS on the post-Kahn remainder; returns a concrete directed cycle."""
    remaining = {ch for ch in channels if indeg[ch] > 0}
    if not remaining:
        return None
    start = min(remaining)
    # iterative DFS with explicit path stack
    color = {}           # node -> 0 unvisited, 1 in-stack, 2 done
    stack = [(start, iter(adj[start]))]
    color[start] = 1
    path = [start]
    while stack:
        node, it = stack[-1]
        advanced = False
        for nb in it:
            if nb not in remaining:
                continue
            if color.get(nb) == 1:
                # found a back edge: cycle = path from nb to current + nb
                idx = path.index(nb)
                return path[idx:] + [nb]
            if color.get(nb) is None:
                color[nb] = 1
                path.append(nb)
                stack.append((nb, iter(adj[nb])))
                advanced = True
                break
        if advanced:
            continue
        stack.pop()
        color[node] = 2
        path.pop()
    return None


def certify_cdg_acyclic(t, table):
    """Exact CDG acyclicity certificate (contract section 5).

    Builds the full (arc, vc) -> (next_arc, next_vc) dependency graph over
    ALL ordered pairs and proves zero directed cycles via Kahn topological
    sort. Returns a dict with at least:
      acyclic        bool
      min_vcs        int  (max VC used + 1 — the VC count the simulator must
                           charge buffer area for)
      witness_cycle  None or a concrete list of channels forming a cycle
    plus diagnostics (n_channels, n_deps, reachable/unreachable pairs,
    topo_order_len, policy, faults).
    """
    if table.t is not t:
        raise ValueError("certify_cdg_acyclic: table belongs to a different "
                         "topology object")
    n = t.n
    channels = set()
    edges = set()
    reachable = 0
    unreachable = 0
    for src in range(n):
        for dst in range(n):
            if src == dst:
                continue
            seq = table.channel_sequence(src, dst, use_cache=False)
            if seq is None:
                unreachable += 1
                continue
            reachable += 1
            prev = None
            for ch in seq:
                channels.add(ch)
                if prev is not None:
                    edges.add((prev, ch))
                prev = ch
    adj = {ch: [] for ch in channels}
    indeg = {ch: 0 for ch in channels}
    for a, b in edges:
        adj[a].append(b)
        indeg[b] += 1
    heap = [ch for ch in channels if indeg[ch] == 0]
    heapq.heapify(heap)
    order_len = 0
    while heap:
        ch = heapq.heappop(heap)
        order_len += 1
        for nb in adj[ch]:
            indeg[nb] -= 1
            if indeg[nb] == 0:
                heapq.heappush(heap, nb)
    acyclic = (order_len == len(channels))
    witness = None
    if not acyclic:
        witness = _find_witness_cycle(channels, adj, indeg)
    min_vcs = 0
    for _arc, vc in channels:
        if vc + 1 > min_vcs:
            min_vcs = vc + 1
    return {
        "acyclic": acyclic,
        "min_vcs": min_vcs,
        "witness_cycle": witness,
        "n_channels": len(channels),
        "n_deps": len(edges),
        "reachable_pairs": reachable,
        "unreachable_pairs": unreachable,
        "topo_order_len": order_len,
        "policy": table.policy,
        "faults": sorted(tuple(a) for a in table.faults),
        "topology": t.name,
    }


# --------------------------------------------------------------------------
# Single-arc-fault reroute
# --------------------------------------------------------------------------

def arc_byte_loads(t, table, pair_bytes):
    """Exact per-arc byte loads when each ordered pair (src, dst) sends
    ``pair_bytes[(src, dst)]`` bytes along the table's path.

    Fast BFS-subtree aggregation for minhop-discipline tables (O(n * (n +
    arcs))); per-pair path walk otherwise. Returns dict arc -> int bytes.
    """
    n = t.n
    loads = {}
    if table.policy == "minhop_vc":
        for src in range(n):
            parent, _dist, order = table.bfs_tree(src)
            children = [[] for _ in range(n)]
            for v in range(n):
                if v != src and parent[v] != -1:
                    children[parent[v]].append(v)
            sub = [0] * n
            for v in reversed(order):
                s = pair_bytes.get((src, v), 0)
                for c in children[v]:
                    s += sub[c]
                sub[v] = s
            for v in range(n):
                if v != src and parent[v] != -1:
                    arc = (parent[v], v)
                    if sub[v]:
                        loads[arc] = loads.get(arc, 0) + sub[v]
        return loads
    for (src, dst), nbytes in pair_bytes.items():
        if not nbytes:
            continue
        seq = table.channel_sequence(src, dst, use_cache=False)
        if seq is None:
            raise ValueError("arc_byte_loads: no path for pair (%r, %r)"
                             % (src, dst))
        for arc, _vc in seq:
            loads[arc] = loads.get(arc, 0) + nbytes
    return loads


def _fault_stats(t, old_table, new_table, failed_arc):
    """Exact hop-inflation and congestion statistics for a rerouted table."""
    n = t.n
    fast = (old_table.policy == "minhop_vc" and new_table.policy == "minhop_vc")
    worst_inflation = 0
    sum_inflation = 0
    counted = 0
    newly_unreachable = 0
    still_unreachable = 0
    recovered = 0
    max_new_hops = 0
    sum_new_hops = 0
    if fast:
        dist_old = {}
        dist_new = {}
        for src in range(n):
            dist_old[src] = old_table.bfs_tree(src)[1]
            dist_new[src] = new_table.bfs_tree(src)[1]
        for src in range(n):
            do = dist_old[src]
            dn = dist_new[src]
            for dst in range(n):
                if src == dst:
                    continue
                o = do[dst]
                w = dn[dst]
                if o == -1 and w == -1:
                    still_unreachable += 1
                    continue
                if w == -1:
                    newly_unreachable += 1
                    continue
                if o == -1:
                    recovered += 1
                    continue
                infl = w - o
                sum_inflation += infl
                counted += 1
                if infl > worst_inflation:
                    worst_inflation = infl
                if w > max_new_hops:
                    max_new_hops = w
                sum_new_hops += w
        pair_bytes = {(s, d): 1 for s in range(n) for d in range(n) if s != d}
        loads_old = arc_byte_loads(t, old_table, pair_bytes)
        loads_new = arc_byte_loads(t, new_table, pair_bytes)
    else:
        pair_bytes = {}
        loads_old = {}
        loads_new = {}
        for src in range(n):
            for dst in range(n):
                if src == dst:
                    continue
                old = old_table.channel_sequence(src, dst, use_cache=False)
                new = new_table.channel_sequence(src, dst, use_cache=False)
                if old is None and new is None:
                    still_unreachable += 1
                    continue
                if new is None:
                    newly_unreachable += 1
                    continue
                if old is None:
                    recovered += 1
                    pair_bytes[(src, dst)] = 1
                    continue
                infl = len(new) - len(old)
                sum_inflation += infl
                counted += 1
                if infl > worst_inflation:
                    worst_inflation = infl
                if len(new) > max_new_hops:
                    max_new_hops = len(new)
                sum_new_hops += len(new)
                pair_bytes[(src, dst)] = 1
        loads_old = arc_byte_loads(t, old_table, pair_bytes)
        loads_new = arc_byte_loads(t, new_table, pair_bytes)
    peak_old = max(loads_old.values()) if loads_old else 0
    peak_new = max(loads_new.values()) if loads_new else 0
    total_old = sum(loads_old.values())
    total_new = sum(loads_new.values())
    n_arcs = len(t.arcs)
    return {
        "failed_arc": tuple(failed_arc),
        "old_policy": old_table.policy,
        "new_policy": new_table.policy,
        "worst_hop_inflation": worst_inflation,
        "mean_hop_inflation": (Fraction(sum_inflation, counted)
                               if counted else Fraction(0)),
        "pairs_compared": counted,
        "newly_unreachable_pairs": newly_unreachable,
        "still_unreachable_pairs": still_unreachable,
        "recovered_pairs": recovered,
        "max_new_hops": max_new_hops,
        "mean_new_hops": (Fraction(sum_new_hops, counted) if counted
                          else Fraction(0)),
        "peak_arc_load_old": peak_old,
        "peak_arc_load_new": peak_new,
        "mean_arc_load_old": (Fraction(total_old, n_arcs) if n_arcs
                              else Fraction(0)),
        "mean_arc_load_new": (Fraction(total_new, n_arcs) if n_arcs
                              else Fraction(0)),
        "n_arcs": n_arcs,
    }


def reroute_single_fault(t, table, failed_arc):
    """Deterministic 1-arc-fault reroute preserving CDG acyclicity.

    Returns a new RoutingTable that avoids ``failed_arc`` (union with the
    table's existing faults). minhop_vc and up_down tables are rebuilt on the
    faulted graph with the same policy (both are acyclic by construction on
    any graph); dim_order tables degrade to minhop_vc discipline under faults
    (dimension-order detours around a failed arc cannot keep the dateline VC
    invariant, so the provably-acyclic minhop discipline is used instead —
    recorded in ``.rerouted_from_policy``).

    Exact worst-case hop inflation and peak arc congestion under the failure
    are attached as ``.fault_stats`` (see ``_fault_stats``).
    """
    failed_arc = tuple(failed_arc)
    if failed_arc not in set(t.arcs):
        raise ValueError("reroute_single_fault: arc %r not in topology %r"
                         % (failed_arc, t.name))
    if table.t is not t:
        raise ValueError("reroute_single_fault: table belongs to a different "
                         "topology object")
    new_faults = frozenset(set(table.faults) | {failed_arc})
    if table.policy == "dim_order":
        new_policy = "minhop_vc"
    else:
        new_policy = table.policy
    new_table = RoutingTable(t, new_policy, faults=new_faults)
    new_table.rerouted_from_policy = table.policy
    new_table.fault_stats = _fault_stats(t, table, new_table, failed_arc)
    return new_table


def fault_reroute_report(t, table, failed_arc):
    """Convenience: reroute + re-certify + full statistics dict."""
    t2 = reroute_single_fault(t, table, failed_arc)
    cert = certify_cdg_acyclic(t, t2)
    rep = dict(t2.fault_stats)
    rep["cdg_acyclic"] = cert["acyclic"]
    rep["cdg_min_vcs"] = cert["min_vcs"]
    rep["cdg_witness_cycle"] = cert["witness_cycle"]
    rep["reachable_pairs_after"] = cert["reachable_pairs"]
    rep["unreachable_pairs_after"] = cert["unreachable_pairs"]
    return rep

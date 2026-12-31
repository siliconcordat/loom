"""cayley_fabric/collectives.py: topology-aware collective schedules + exact bounds.

Interface: INTERFACE_CONTRACT.md section 6. Pure Python
stdlib, fully deterministic, exact arithmetic only (int / Fraction — no floats
in exact paths).

Data model (matched byte volume across collectives)
---------------------------------------------------
``nbytes_per_node`` = M = the per-node vector size in bytes. The vector is
split into n slices; slice i has size ``M // n + (1 if i < M % n else 0)``
(exact integer split, deterministic). PRECONDITION: ``M >= n`` so every
slice carries at least 1 byte (the trace schema requires positive message
bytes); ``M < n`` raises ValueError at the API boundary (ruling on
finding E1).

* ``allreduce(t, table, M, algo)``: every node holds an M-byte vector; every
  node ends with the element-wise sum of all n vectors (M bytes).
* ``reduce_scatter(t, table, M)``: input M-byte vector per node; node i ends
  with slice i of the sum (slice-size(i) bytes). RS(M) + AG(M) together move
  exactly the application data of one allreduce(M).
* ``allgather(t, table, M)``: node i starts with slice i; every node ends
  with the full M-byte vector.
* ``alltoall(t, table, traffic)``: ``traffic[src][dst]`` = bytes from src to
  dst (MoE expert exchange); uniform and Zipf/hot-expert matrices provided by
  ``uniform_traffic`` / ``zipf_traffic``.

Each function returns ``(messages, bounds)``. ``messages`` conform to the
trace schema (contract section 7): dicts with id/src/dst/bytes/ready_ns/dep.
``dep`` chains encode the step structure. NOTE on the single-dep schema:
fan-in phases (tree convergecast) are chained in a deterministic order —
sound, but serializing; bounds report both ``schedule_steps`` (actual dep
chain depth) and ``ideal_steps`` (the algorithm's parallel step count).

Algorithms
----------
allreduce algos: ``ring`` (logical ring over a deterministic node order; uses
a physical directed Hamiltonian cycle when the bounded deterministic DFS finds
one, else ring-neighbor messages are routed through the table — recorded as
``ring_mode``), ``tree`` (in-arborescence convergecast + out-arborescence
broadcast through root 0), ``halving_doubling`` (distance-doubling
(Bruck-family) allgather of contribution vectors + local element-wise sum:
node a's known-set window [a-2^k+1, a] mod n doubles each round and covers
all n nodes after ceil(log2 n) rounds; correct for ARBITRARY n — a plain
mod-n full-buffer exchange double-counts when n is not a power of two;
byte-heavy: (2^ceil(log2 n)-1)*M sent per node, reported honestly in
bounds),
``cayley_multitree`` (vector split into d = out-degree strips; strip j runs a
tree allreduce on its own diversified tree pair — root j, neighbor order
rotated by j), ``shortest_path`` (naive all-pairs direct exchange — baseline
for small n). reduce_scatter / allgather algos: ``ring`` (default), ``tree``,
``shortest_path``.

Bounds (exact int/Fraction; contract section 6 keys)
----------------------------------------------------
* ``total_bytes`` — sum of all message bytes; cross-checked against the
  closed-form analytic total for the algo (raises on mismatch).
* ``min_hops`` — lower bound on hops: smallest k with sum_{i<=k} d^i >= n
  (d = max out-degree) for allreduce/RS/AG; for alltoall, the ACTUAL max
  table-path hops over off-diagonal active pairs of the returned schedule
  (not a theoretical LB — see ``min_hops_note``).
* ``min_steps`` — lower bound on dependency-chain steps: ceil(log2 n)
  (classic doubling bound) for chain algorithms, 1 for alltoall /
  shortest_path.
* ``peak_arc_bytes_lb`` — rigorous last-hop averaging lower bound:
  ceil(total bytes that must be RECEIVED over arcs / n_arcs). allreduce:
  every node must receive >= M bytes (result entropy given own input) ->
  ceil(n*M/n_arcs). RS: ceil(M/n_arcs). AG: ceil((n-1)*M/n_arcs). alltoall:
  ceil(off-diagonal traffic / n_arcs) — src==dst diagonal bytes are delivered
  locally and never cross an arc (excluded; finding F8).
* ``injection_bw_lb`` — per-node must-inject bytes (max over nodes): M for
  allreduce/RS, max slice size for AG, max off-diagonal row sum for alltoall.
* extras: ``schedule_peak_arc_bytes`` / ``schedule_max_hops`` /
  ``schedule_mean_hops`` / ``schedule_byte_hops`` (exact ACTUAL stats of the
  returned schedule routed on the table — for simulator cross-check),
  ``schedule_steps`` (actual dep-chain depth), ``ideal_steps``, ``n_messages``,
  ``ring_mode``, algo-specific notes.

Optional ``verify=True`` runs a build-time bitset symbolic execution of the
schedule (every contribution tracked as an n-bit mask; double-counts and
conflicts raise) and checks the exact final state — a self-certifying
correctness proof for the specific n. Off by default (cost); used in the
delivery test battery.
"""
from __future__ import annotations

from fractions import Fraction

from .routing import arc_byte_loads, build_spanning_trees, ceil_log2

ALLREDUCE_ALGOS = ("ring", "tree", "halving_doubling", "cayley_multitree",
                   "shortest_path")
RS_AG_ALGOS = ("ring", "tree", "shortest_path")


class ScheduleError(ValueError):
    """Raised when a schedule fails its own byte accounting or verification."""


class VerificationError(ScheduleError):
    """Raised when symbolic execution of a schedule finds a data error."""


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _slice_sizes(n, M):
    base = M // n
    rem = M % n
    return [base + (1 if i < rem else 0) for i in range(n)]


def _msg(mid, src, dst, nbytes, dep=None):
    return {"id": mid, "src": src, "dst": dst, "bytes": int(nbytes),
            "ready_ns": 0, "dep": dep}


def _check_M(n, M):
    if not isinstance(M, int) or isinstance(M, bool) or M < 0:
        raise ValueError("nbytes_per_node must be a non-negative int, got %r" % (M,))
    if n < 1:
        raise ValueError("topology must have n >= 1")
    if M < n:
        # Fail loud at the API boundary (ruling on finding E1): with
        # M < n some slices have size 0 and slice-carrying schedules would
        # emit zero-byte messages, which the trace schema (contract section 7)
        # rejects ("bytes must be a positive int").
        raise ValueError(
            "nbytes_per_node (%d) must be >= n (%d): the per-node vector is "
            "split into n slices and every message must carry a positive "
            "byte count" % (M, n))


def _find_physical_ring(t, step_budget=20000):
    """Deterministic bounded DFS for a directed Hamiltonian cycle.

    Fixed step budget (no wall clock) => fully deterministic. Returns the
    cycle as a node list, or None if the budget is exhausted.
    """
    n = t.n
    if n < 2:
        return None
    out = t.out_adj
    start = 0
    path = [start]
    visited = bytearray(n)
    visited[start] = 1
    stack = [iter(out[start])]
    steps = 0
    while stack:
        steps += 1
        if steps > step_budget:
            return None
        advanced = False
        for nb in stack[-1]:
            if not visited[nb]:
                visited[nb] = 1
                path.append(nb)
                stack.append(iter(out[nb]))
                advanced = True
                break
        if advanced:
            if len(path) == n:
                if start in out[path[-1]]:
                    return list(path)
                visited[path[-1]] = 0
                path.pop()
                stack.pop()
            continue
        stack.pop()
        if path:
            visited[path[-1]] = 0
            path.pop()
    return None


def _ring_order(t):
    """(order, physical) — physical Hamiltonian cycle if found, else identity."""
    cyc = _find_physical_ring(t)
    if cyc is not None:
        return cyc, True
    return list(range(t.n)), False


# --------------------------------------------------------------------------
# exact schedule statistics + bounds assembly
# --------------------------------------------------------------------------

def _pair_hops(table, pairs):
    """Exact hop count per (src, dst) pair on the table."""
    hops = {}
    if table.policy == "minhop_vc":
        dist_cache = {}
        for (s, d) in pairs:
            if s not in dist_cache:
                dist_cache[s] = table.bfs_tree(s)[1]
            h = dist_cache[s][d]
            if h < 0:
                raise ScheduleError("no path for pair (%r, %r)" % (s, d))
            hops[(s, d)] = h
        return hops
    for (s, d) in pairs:
        seq = table.channel_sequence(s, d, use_cache=False)
        if seq is None:
            raise ScheduleError("no path for pair (%r, %r)" % (s, d))
        hops[(s, d)] = len(seq)
    return hops


def _schedule_stats(t, table, messages):
    """Exact ACTUAL stats of a schedule routed on the table."""
    pair_bytes = {}
    for m in messages:
        if m["src"] == m["dst"]:
            continue
        key = (m["src"], m["dst"])
        pair_bytes[key] = pair_bytes.get(key, 0) + m["bytes"]
    loads = arc_byte_loads(t, table, pair_bytes)
    peak = max(loads.values()) if loads else 0
    hops = _pair_hops(table, list(pair_bytes))
    total_msg_hops = 0
    max_hops = 0
    byte_hops = 0
    for key, b in pair_bytes.items():
        h = hops[key]
        total_msg_hops += h
        byte_hops += h * b
        if h > max_hops:
            max_hops = h
    n_pairs = len(pair_bytes)
    mean_hops = Fraction(total_msg_hops, n_pairs) if n_pairs else Fraction(0)
    # dep-chain depth (ids are emitted in dependency order: dep < id)
    depth = [0] * len(messages)
    by_id = {m["id"]: i for i, m in enumerate(messages)}
    max_depth = 0
    for i, m in enumerate(messages):
        d = m["dep"]
        depth[i] = 1 + (depth[by_id[d]] if d is not None else 0)
        if depth[i] > max_depth:
            max_depth = depth[i]
    return {
        "peak_arc_bytes": peak,
        "max_hops": max_hops,
        "mean_hops": mean_hops,
        "byte_hops": byte_hops,
        "steps": max_depth,
    }


def _min_hops_lb(t):
    """Smallest k with sum_{i=0..k} d^i >= n (d = max out-degree)."""
    n = t.n
    if n <= 1:
        return 0
    d = max(len(t.out_adj[u]) for u in range(n))
    if d < 1:
        raise ScheduleError("topology %r has a node with out-degree 0" % t.name)
    total = 1
    k = 0
    power = 1
    while total < n:
        power *= d
        total += power
        k += 1
    return k


def _bounds(t, table, messages, collective, algo, M, analytic_total,
            min_steps, injection_lb, peak_lb_num, extra=None):
    """Assemble the bounds dict; cross-check total_bytes exactly."""
    n = t.n
    total_bytes = sum(m["bytes"] for m in messages)
    if total_bytes != analytic_total:
        raise ScheduleError(
            "%s/%s: payload accounting mismatch: messages sum to %d bytes, "
            "analytic total is %d" % (collective, algo, total_bytes, analytic_total))
    stats = _schedule_stats(t, table, messages)
    n_arcs = len(t.arcs)
    if collective == "alltoall":
        min_hops = stats["max_hops"]
    else:
        min_hops = _min_hops_lb(t)
    peak_lb = -(-peak_lb_num // n_arcs) if n_arcs else 0  # exact ceil
    bounds = {
        "collective": collective,
        "algo": algo,
        "n": n,
        "total_bytes": total_bytes,
        "min_hops": min_hops,
        "min_steps": min_steps,
        "peak_arc_bytes_lb": peak_lb,
        "injection_bw_lb": injection_lb,
        "n_messages": len(messages),
        "schedule_peak_arc_bytes": stats["peak_arc_bytes"],
        "schedule_max_hops": stats["max_hops"],
        "schedule_mean_hops": stats["mean_hops"],
        "schedule_byte_hops": stats["byte_hops"],
        "schedule_steps": stats["steps"],
        "n_arcs": n_arcs,
    }
    if M is not None:
        bounds["nbytes_per_node"] = M
    if extra:
        bounds.update(extra)
    return bounds


# --------------------------------------------------------------------------
# bitset symbolic verification (verify=True)
# --------------------------------------------------------------------------

def _verify(n, messages, ops, init_state, final_check, groups=None):
    """Symbolic execution. ops[i] = (mode, slots, drop) for messages[i].

    mode "sum": receiver adds payload into existing slots (double-count =
    error). mode "copy": receiver sets slots (conflicting non-equal existing
    value = error). drop: slots removed from the sender after sending.
    Slot values are n-bit contribution masks (int).

    groups: optional list mapping message index -> group id. Messages in the
    same group are SIMULTANEOUS (e.g. one halving-doubling round): payloads
    are computed from the group-start snapshot, then all applied. None =>
    fully sequential (each message its own group).
    """
    state = init_state()
    if groups is None:
        groups = list(range(len(messages)))
    order = sorted(range(len(messages)), key=lambda i: (groups[i], i))
    gi = 0
    while gi < len(order):
        g = groups[order[gi]]
        gj = gi
        while gj < len(order) and groups[order[gj]] == g:
            gj += 1
        batch = order[gi:gj]
        # snapshot payloads from group-start state
        payloads = {}
        for i in batch:
            m = messages[i]
            mode, slots, drop = ops[i]
            src, dst = m["src"], m["dst"]
            if src == dst:
                continue
            pay = {}
            for s in slots:
                if mode == "own":
                    # sender's OWN contribution only (not accumulated state)
                    pay[s] = 1 << src
                    continue
                if s not in state[src]:
                    raise VerificationError(
                        "msg %d: sender %d does not hold slot %d"
                        % (m["id"], src, s))
                pay[s] = state[src][s]
            payloads[i] = pay
        # apply
        for i in batch:
            m = messages[i]
            mode, slots, drop = ops[i]
            src, dst = m["src"], m["dst"]
            if src == dst:
                continue
            pay = payloads[i]
            for s in slots:
                cur = state[dst].get(s)
                if mode in ("sum", "own"):
                    if cur is not None and (cur & pay[s]):
                        raise VerificationError(
                            "msg %d: double-count at node %d slot %d"
                            % (m["id"], dst, s))
                    state[dst][s] = (cur if cur is not None else 0) | pay[s]
                elif mode == "union":
                    # set-union semantics (idempotent; used by the
                    # distance-doubling known-set allgather)
                    state[dst][s] = (cur if cur is not None else 0) | pay[s]
                else:
                    if cur is not None and cur != pay[s]:
                        raise VerificationError(
                            "msg %d: conflicting copy at node %d slot %d"
                            % (m["id"], dst, s))
                    state[dst][s] = pay[s]
            for s in drop:
                state[src].pop(s, None)
        gi = gj
    final_check(state)


def _full_mask(n):
    return (1 << n) - 1


# --------------------------------------------------------------------------
# RING schedules
# --------------------------------------------------------------------------
# Ring positions p = 0..n-1 hold node order[p]. Chunk c carries the slice of
# node order[(c-1) % n], so the classic ring-RS invariant "position p ends
# holding chunk (p+1)%n" means node order[p] ends with its OWN slice.

def _ring_chunk_bytes(order, slices):
    n = len(order)
    return [slices[order[(c - 1) % n]] for c in range(n)]


def _ring_rs_messages(order, chunk_bytes, base_id, dep0=None):
    """Ring reduce-scatter: step s, position p sends chunk (p-s)%n to the next
    position and receives chunk (p-1-s)%n from the previous one.

    Returns (messages, ops, next_id, last_recv_id_per_position).
    """
    n = len(order)
    messages = []
    ops = []
    mid = base_id
    last_recv = [None] * n
    for s in range(n - 1):
        for p in range(n):
            c = (p - s) % n
            slice_idx = order[(c - 1) % n]
            dep = None
            if s > 0:
                dep = base_id + (s - 1) * n + (p - 1) % n
            elif dep0 is not None:
                dep = dep0[p]
            messages.append(_msg(mid, order[p], order[(p + 1) % n],
                                 chunk_bytes[c], dep))
            ops.append(("sum", (slice_idx,), (slice_idx,)))
            last_recv[p] = base_id + s * n + (p - 1) % n
            mid += 1
    return messages, ops, mid, last_recv


def _ring_ag_messages(order, chunk_bytes, base_id, dep0=None):
    """Ring allgather: position p starts holding chunk (p+1)%n; step s sends
    chunk (p-s+1)%n and receives chunk (p-s)%n."""
    n = len(order)
    messages = []
    ops = []
    mid = base_id
    for s in range(n - 1):
        for p in range(n):
            c = (p - s + 1) % n
            slice_idx = order[(c - 1) % n]
            if s > 0:
                dep = base_id + (s - 1) * n + (p - 1) % n
            elif dep0 is not None:
                dep = dep0[p]
            else:
                dep = None
            messages.append(_msg(mid, order[p], order[(p + 1) % n],
                                 chunk_bytes[c], dep))
            ops.append(("copy", (slice_idx,), ()))
            mid += 1
    return messages, ops, mid


# --------------------------------------------------------------------------
# TREE schedules
# --------------------------------------------------------------------------

def _tree_lists(t, trees):
    """Validated children lists + subtree node lists for both trees."""
    in_parent, out_parent, in_depth, out_depth, root = trees
    n = t.n
    in_kids = [[] for _ in range(n)]
    out_kids = [[] for _ in range(n)]
    for v in range(n):
        if v == root:
            continue
        if in_parent[v] == -1 or out_parent[v] == -1:
            raise ScheduleError(
                "spanning trees do not cover node %d (disconnected topology %r?)"
                % (v, t.name))
        in_kids[in_parent[v]].append(v)
        out_kids[out_parent[v]].append(v)
    for kids in in_kids:
        kids.sort()
    for kids in out_kids:
        kids.sort()
    out_subtree = [None] * n
    for u in sorted(range(n), key=lambda x: (-out_depth[x], x)):
        if u == root:
            continue
        sub = [u]
        for c in out_kids[u]:
            sub.extend(out_subtree[c])
        out_subtree[u] = sub
    out_subtree[root] = [root] + [x for c in out_kids[root]
                                  for x in out_subtree[c]]
    in_subtree = [None] * n
    for u in sorted(range(n), key=lambda x: (-in_depth[x], x)):
        if u == root:
            continue
        sub = [u]
        for c in in_kids[u]:
            sub.extend(in_subtree[c])
        in_subtree[u] = sub
    in_subtree[root] = [root] + [x for c in in_kids[root]
                                 for x in in_subtree[c]]
    return in_kids, out_kids, in_subtree, out_subtree


def _tree_convergecast(t, trees, payload_bytes, slots_of, base_id, mode="sum"):
    """Convergecast up the in-tree; one message per non-root node.

    Processing order: decreasing in_depth, tie by node id; each message deps
    on the previously emitted message (single-dep schema => sound chain that
    serializes fan-in; see module docstring). mode "sum" drops the sender's
    slots after sending; mode "copy" keeps them.
    Returns (messages, ops, next_id, last_id).
    """
    in_parent, out_parent, in_depth, out_depth, root = trees
    n = t.n
    order = sorted((u for u in range(n) if u != root),
                   key=lambda u: (-in_depth[u], u))
    for u in order:
        if in_parent[u] == -1:
            raise ScheduleError(
                "in-tree does not cover node %d (disconnected topology %r?)"
                % (u, t.name))
    messages = []
    ops = []
    mid = base_id
    prev = None
    for u in order:
        slots = tuple(slots_of(u))
        messages.append(_msg(mid, u, in_parent[u], payload_bytes(u), prev))
        drop = slots if mode == "sum" else ()
        ops.append((mode, slots, drop))
        prev = mid
        mid += 1
    return messages, ops, mid, prev


def _tree_broadcast(t, trees, payload_bytes, slots_of, base_id, dep0,
                    drop_forwarded):
    """Broadcast down the out-tree.

    Root sends to its out-children with dep=dep0; every other node forwards
    to its out-children with dep = its own receive message id (fan-out needs
    no chaining — fully parallel). payload_bytes(u, c) / slots_of(u, c) give
    the message u->c. drop_forwarded: whether the sender drops the forwarded
    slots after sending (True for RS slice distribution, False for
    allreduce/allgather result broadcast).
    Returns (messages, ops, next_id).
    """
    in_parent, out_parent, in_depth, out_depth, root = trees
    n = t.n
    _in_kids, out_kids, _in_sub, _out_sub = _tree_lists(t, trees)
    messages = []
    ops = []
    mid = base_id
    recv_id = {root: dep0}
    for u in sorted(range(n), key=lambda x: (out_depth[x], x)):
        dep = recv_id[u]
        for c in out_kids[u]:
            slots = tuple(slots_of(u, c))
            messages.append(_msg(mid, u, c, payload_bytes(u, c), dep))
            ops.append(("copy", slots, slots if drop_forwarded else ()))
            recv_id[c] = mid
            mid += 1
    return messages, ops, mid


# --------------------------------------------------------------------------
# public: allreduce
# --------------------------------------------------------------------------

def allreduce(t, table, nbytes_per_node, algo="ring", verify=False):
    """AllReduce schedule + exact bounds (contract section 6)."""
    n = t.n
    M = nbytes_per_node
    _check_M(n, M)
    if algo not in ALLREDUCE_ALGOS:
        raise ValueError("unknown allreduce algo %r; expected one of %r"
                         % (algo, ALLREDUCE_ALGOS))
    slices = _slice_sizes(n, M)
    messages = []
    ops = []
    extra = {}

    if algo == "ring":
        order, physical = _ring_order(t)
        chunk_bytes = _ring_chunk_bytes(order, slices)
        extra["ring_mode"] = "physical" if physical else "logical_routed"
        m1, o1, mid, last_recv = _ring_rs_messages(order, chunk_bytes, 0)
        m2, o2, mid = _ring_ag_messages(order, chunk_bytes, mid, dep0=last_recv)
        messages = m1 + m2
        ops = o1 + o2
        analytic = 2 * (n - 1) * M if n > 1 else 0
        extra["ideal_steps"] = 2 * (n - 1) if n > 1 else 0
        min_steps = ceil_log2(n)
        inj = M
        peak_num = n * M
        if verify and n <= 64:
            _verify(n, messages, ops, _init_allreduce_state(n),
                    _check_allreduce_final(n))

    elif algo == "tree":
        trees = build_spanning_trees(t, root=0)
        in_depth, out_depth = trees[2], trees[3]
        all_slots = list(range(n))
        m1, o1, mid, last = _tree_convergecast(
            t, trees, lambda u: M, lambda u: all_slots, 0, mode="sum")
        m2, o2, mid = _tree_broadcast(
            t, trees, lambda u, c: M, lambda u, c: all_slots, mid,
            dep0=last, drop_forwarded=False)
        messages = m1 + m2
        ops = o1 + o2
        analytic = 2 * (n - 1) * M if n > 1 else 0
        extra["ideal_steps"] = (max(in_depth) + max(out_depth)) if n > 1 else 0
        extra["tree_root"] = 0
        min_steps = ceil_log2(n)
        inj = M
        peak_num = n * M
        if verify and n <= 64:
            _verify(n, messages, ops, _init_allreduce_state(n),
                    _check_allreduce_final(n))

    elif algo == "halving_doubling":
        # Distance-doubling (Bruck-family) allgather of contribution vectors
        # + local element-wise sum. Correct for ARBITRARY n (a plain mod-n
        # full-buffer exchange double-counts when n is not a power of two;
        # the set-union semantics of the known-set window scheme does not).
        # Node a starts knowing only its own vector; round k sends its known
        # set (window [a-2^k+1, a] mod n, size 2^k) to (a+2^k) mod n and
        # unions the set received from (a-2^k) mod n. After K=ceil(log2 n)
        # rounds every node knows all n vectors (window covers >= n
        # consecutive residues) and sums locally. Cost: ceil(log2 n) steps,
        # (2^K - 1) * M bytes sent per node (byte-heavy — reported honestly
        # in bounds).
        K = ceil_log2(n)
        mid = 0
        recv_id = {}
        all_slots = tuple(range(n))
        groups = []
        for k in range(K):
            step = (1 << k) % n
            known = 1 << k  # known-set size before round k (2^k < n for k<K)
            for a in range(n):
                dst = (a + step) % n
                if dst == a:
                    raise ScheduleError("halving_doubling: self-partner at "
                                        "round %d node %d" % (k, a))
                dep = recv_id.get((k - 1, a)) if k > 0 else None
                messages.append(_msg(mid, a, dst, known * M, dep))
                ops.append(("union", all_slots, ()))
                groups.append(k)
                recv_id[(k, dst)] = mid
                mid += 1
        analytic = n * ((1 << K) - 1) * M
        extra["ideal_steps"] = K
        extra["rounds"] = K
        extra["note"] = ("distance-doubling allgather of contribution vectors "
                         "+ local sum; correct for arbitrary n; byte-heavy: "
                         "(2^ceil(log2 n)-1)*M sent per node")
        min_steps = K
        inj = M
        peak_num = n * M
        if verify and n <= 64:
            _verify(n, messages, ops, _init_allreduce_state(n),
                    _check_allreduce_final(n), groups=groups)

    elif algo == "cayley_multitree":
        d = max(1, max(len(t.out_adj[u]) for u in range(n)))
        d = min(d, n)
        strip = [M // d + (1 if j < M % d else 0) for j in range(d)]
        mid = 0
        all_slots = list(range(n))
        max_depth = 0
        strip_msgs = []
        strip_ops = []
        for j in range(d):
            trees = build_spanning_trees(t, root=j % n, rotate=j)
            in_depth, out_depth = trees[2], trees[3]
            max_depth = max(max_depth, max(in_depth), max(out_depth))
            m1, o1, mid, last = _tree_convergecast(
                t, trees, lambda u, sb=strip[j]: sb, lambda u: all_slots,
                mid, mode="sum")
            m2, o2, mid = _tree_broadcast(
                t, trees, lambda u, c, sb=strip[j]: sb,
                lambda u, c: all_slots, mid, dep0=last, drop_forwarded=False)
            messages.extend(m1)
            messages.extend(m2)
            ops.extend(o1)
            ops.extend(o2)
            strip_msgs.append(m1 + m2)
            strip_ops.append(o1 + o2)
        analytic = 2 * (n - 1) * M if n > 1 else 0
        extra["ideal_steps"] = 2 * max_depth if n > 1 else 0
        extra["strips"] = d
        extra["strip_bytes"] = strip
        min_steps = ceil_log2(n)
        inj = M
        peak_num = n * M
        if verify and n <= 64:
            # strips are disjoint byte ranges => independent allreduces;
            # verify each strip with fresh state
            for j in range(d):
                _verify(n, strip_msgs[j], strip_ops[j],
                        _init_allreduce_state(n), _check_allreduce_final(n))

    else:  # shortest_path
        mid = 0
        all_slots = tuple(range(n))
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                messages.append(_msg(mid, i, j, M, None))
                ops.append(("own", all_slots, ()))
                mid += 1
        analytic = n * (n - 1) * M
        extra["ideal_steps"] = 1 if n > 1 else 0
        extra["note"] = "naive all-pairs direct exchange; intended for small n"
        min_steps = 1
        inj = M
        peak_num = n * M
        if verify and n <= 24:
            _verify(n, messages, ops, _init_allreduce_state(n),
                    _check_allreduce_final(n))

    bounds = _bounds(t, table, messages, "allreduce", algo, M, analytic,
                     min_steps, inj, peak_num, extra)
    return messages, bounds


# --------------------------------------------------------------------------
# public: reduce_scatter
# --------------------------------------------------------------------------

def reduce_scatter(t, table, nbytes_per_node, algo="auto", verify=False):
    """ReduceScatter schedule + exact bounds."""
    n = t.n
    M = nbytes_per_node
    _check_M(n, M)
    if algo == "auto":
        algo = "ring"
    if algo not in RS_AG_ALGOS:
        raise ValueError("unknown reduce_scatter algo %r; expected one of %r"
                         % (algo, RS_AG_ALGOS))
    slices = _slice_sizes(n, M)
    messages = []
    ops = []
    extra = {}

    if algo == "ring":
        order, physical = _ring_order(t)
        chunk_bytes = _ring_chunk_bytes(order, slices)
        extra["ring_mode"] = "physical" if physical else "logical_routed"
        messages, ops, mid, _last = _ring_rs_messages(order, chunk_bytes, 0)
        analytic = (n - 1) * M if n > 1 else 0
        extra["ideal_steps"] = n - 1 if n > 1 else 0
        extra["result_note"] = ("position p ends with chunk (p+1)%n, which maps "
                                "to the slice of node order[p] (its own slice)")
        if verify and n <= 64:
            _verify_ring_rs(n, order, messages, ops)

    elif algo == "tree":
        trees = build_spanning_trees(t, root=0)
        in_depth, out_depth, root = trees[2], trees[3], trees[4]
        _in_kids, out_kids, _in_sub, out_subtree = _tree_lists(t, trees)
        all_slots = list(range(n))
        out_sub_bytes = [sum(slices[x] for x in out_subtree[u])
                         for u in range(n)]
        # phase 1: convergecast full vectors to the root
        m1, o1, mid, last = _tree_convergecast(
            t, trees, lambda u: M, lambda u: all_slots, 0, mode="sum")
        # phase 2: distribute reduced slices down the out-tree; message u->c
        # carries the slices of subtree(c); each node keeps its own slice
        m2, o2, mid = _tree_broadcast(
            t, trees,
            lambda u, c: out_sub_bytes[c],
            lambda u, c: out_subtree[c],
            mid, dep0=last, drop_forwarded=True)
        messages = m1 + m2
        ops = o1 + o2
        analytic = ((n - 1) * M
                    + sum(out_sub_bytes[u] for u in range(n) if u != root)
                    if n > 1 else 0)
        extra["ideal_steps"] = (max(in_depth) + max(out_depth)) if n > 1 else 0
        if verify and n <= 64:
            _verify_tree_rs(n, messages, ops)

    else:  # shortest_path
        mid = 0
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                messages.append(_msg(mid, i, j, slices[j], None))
                ops.append(("sum", (j,), (j,)))
                mid += 1
        analytic = (n - 1) * M if n > 1 else 0
        extra["ideal_steps"] = 1 if n > 1 else 0
        extra["note"] = "direct per-slice exchange; intended for small n"
        if verify and n <= 24:
            _verify_tree_rs(n, messages, ops)

    min_steps = ceil_log2(n) if algo != "shortest_path" else 1
    inj = M
    peak_num = M  # receive-LB: node i must receive >= slice_i bytes; sum = M
    bounds = _bounds(t, table, messages, "reduce_scatter", algo, M, analytic,
                     min_steps, inj, peak_num, extra)
    return messages, bounds


# --------------------------------------------------------------------------
# public: allgather
# --------------------------------------------------------------------------

def allgather(t, table, nbytes_per_node, algo="auto", verify=False):
    """AllGather schedule + exact bounds."""
    n = t.n
    M = nbytes_per_node
    _check_M(n, M)
    if algo == "auto":
        algo = "ring"
    if algo not in RS_AG_ALGOS:
        raise ValueError("unknown allgather algo %r; expected one of %r"
                         % (algo, RS_AG_ALGOS))
    slices = _slice_sizes(n, M)
    messages = []
    ops = []
    extra = {}

    if algo == "ring":
        order, physical = _ring_order(t)
        chunk_bytes = _ring_chunk_bytes(order, slices)
        extra["ring_mode"] = "physical" if physical else "logical_routed"
        messages, ops, mid = _ring_ag_messages(order, chunk_bytes, 0)
        analytic = (n - 1) * M if n > 1 else 0
        extra["ideal_steps"] = n - 1 if n > 1 else 0
        if verify and n <= 64:
            _verify_ring_ag(n, order, messages, ops)

    elif algo == "tree":
        trees = build_spanning_trees(t, root=0)
        in_depth, out_depth, root = trees[2], trees[3], trees[4]
        _in_kids, _out_kids, in_subtree, _out_sub = _tree_lists(t, trees)
        in_sub_bytes = [sum(slices[x] for x in in_subtree[u])
                        for u in range(n)]
        all_slots = list(range(n))
        # phase 1: gather slices up the in-tree (copy semantics, keep)
        m1, o1, mid, last = _tree_convergecast(
            t, trees, lambda u: in_sub_bytes[u],
            lambda u: in_subtree[u], 0, mode="copy")
        # phase 2: broadcast the full vector down the out-tree (keep)
        m2, o2, mid = _tree_broadcast(
            t, trees, lambda u, c: M, lambda u, c: all_slots, mid,
            dep0=last, drop_forwarded=False)
        messages = m1 + m2
        ops = o1 + o2
        analytic = (sum(in_sub_bytes[u] for u in range(n) if u != root)
                    + (n - 1) * M if n > 1 else 0)
        extra["ideal_steps"] = (max(in_depth) + max(out_depth)) if n > 1 else 0
        if verify and n <= 64:
            _verify_tree_ag(n, messages, ops)

    else:  # shortest_path
        mid = 0
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                messages.append(_msg(mid, i, j, slices[i], None))
                ops.append(("copy", (i,), ()))
                mid += 1
        analytic = (n - 1) * M if n > 1 else 0
        extra["ideal_steps"] = 1 if n > 1 else 0
        extra["note"] = "direct slice exchange; intended for small n"
        if verify and n <= 24:
            _verify_tree_ag(n, messages, ops)

    min_steps = ceil_log2(n) if algo != "shortest_path" else 1
    inj = max(slices) if n else 0
    peak_num = (n - 1) * M if n > 1 else 0  # every node receives all other slices
    bounds = _bounds(t, table, messages, "allgather", algo, M, analytic,
                     min_steps, inj, peak_num, extra)
    return messages, bounds


# --------------------------------------------------------------------------
# public: alltoall + traffic matrices
# --------------------------------------------------------------------------

def alltoall(t, table, traffic, verify=False):
    """MoE AllToAll schedule + exact bounds.

    ``traffic[src][dst]`` = bytes from src to dst (n x n non-negative ints).
    One message per positive entry (including src == dst, which the simulator
    delivers locally at ready_ns — kept so total_bytes equals the full traffic
    sum exactly).
    """
    n = t.n
    if len(traffic) != n:
        raise ValueError("traffic must be %d rows, got %d" % (n, len(traffic)))
    messages = []
    mid = 0
    total = 0
    diag_total = 0
    row_sums = [0] * n          # off-diagonal only (bytes that leave the node)
    active_pairs = 0
    for i in range(n):
        row = traffic[i]
        if len(row) != n:
            raise ValueError("traffic row %d must have %d entries" % (i, n))
        for j in range(n):
            b = row[j]
            if not isinstance(b, int) or isinstance(b, bool) or b < 0:
                raise ValueError("traffic[%d][%d] must be a non-negative int"
                                 % (i, j))
            if b > 0:
                messages.append(_msg(mid, i, j, b, None))
                mid += 1
                total += b
                if i == j:
                    # local delivery: never crosses an arc (findings F8) —
                    # kept as a message so total_bytes equals the full
                    # traffic sum, but excluded from arc-crossing LBs
                    diag_total += b
                else:
                    row_sums[i] += b
                    active_pairs += 1
    offdiag_total = total - diag_total
    extra = {
        "ideal_steps": 1 if active_pairs else 0,
        "active_pairs": active_pairs,
        "traffic_total_bytes": total,
        "diagonal_bytes": diag_total,
        "offdiag_total_bytes": offdiag_total,
        "max_row_bytes_offdiag": max(row_sums) if row_sums else 0,
        "min_hops_note": ("actual max table-path hops over off-diagonal active "
                          "pairs of this schedule, not a theoretical LB"),
    }
    min_steps = 1 if active_pairs else 0
    inj = max(row_sums) if row_sums else 0
    # last-hop averaging LB over ARC-CROSSING bytes only (F8): diagonal
    # (src==dst) bytes are delivered locally and never cross an arc
    peak_num = offdiag_total
    bounds = _bounds(t, table, messages, "alltoall", "direct", None, total,
                     min_steps, inj, peak_num, extra)
    return messages, bounds


def uniform_traffic(n, bytes_per_pair):
    """Uniform MoE alltoall matrix: every ordered off-diagonal pair sends
    ``bytes_per_pair`` bytes; diagonal 0."""
    if (not isinstance(bytes_per_pair, int) or isinstance(bytes_per_pair, bool)
            or bytes_per_pair < 0):
        raise ValueError("bytes_per_pair must be a non-negative int")
    return [[bytes_per_pair if i != j else 0 for j in range(n)]
            for i in range(n)]


def zipf_traffic(n, total_bytes, alpha=1, hot_experts=0, hot_boost=1, seed=17):
    """Deterministic Zipf / hot-expert skewed MoE alltoall matrix.

    Node popularity follows a Zipf law over a seeded deterministic
    permutation: the r-th ranked node (r = 0..n-1) gets weight
    ``1 / (r+1)**alpha`` (exact Fraction; ``alpha`` must be integral), and the
    top ``hot_experts`` ranked nodes get weight multiplied by ``hot_boost``.
    Column totals (bytes received per expert node) are allocated from
    ``total_bytes`` by exact largest-remainder rounding; each source row
    splits its column share deterministically (``col // n`` plus one extra
    byte for the first ``col % n`` sources), so column sums are exact and
    row sums differ by at most n bytes (deterministic split).
    """
    if (not isinstance(total_bytes, int) or isinstance(total_bytes, bool)
            or total_bytes < 0):
        raise ValueError("total_bytes must be a non-negative int")
    if isinstance(alpha, float):
        alpha = Fraction(alpha).limit_denominator(10 ** 6)
    if not isinstance(alpha, (int, Fraction)) or isinstance(alpha, bool):
        raise ValueError("alpha must be an int or Fraction")
    alpha = Fraction(alpha)
    if alpha.denominator != 1:
        raise ValueError("alpha must be integral for exact arithmetic, got %r"
                         % (alpha,))
    alpha = alpha.numerator
    if alpha < 0:
        raise ValueError("alpha must be >= 0")
    hot_experts = int(hot_experts)
    hot_boost = int(hot_boost)
    if not 0 <= hot_experts <= n:
        raise ValueError("hot_experts out of range")
    if hot_boost < 1:
        raise ValueError("hot_boost must be >= 1")
    # deterministic LCG Fisher-Yates permutation -> popularity ranks
    state = (int(seed) * 2654435761 + 12345) & 0x7FFFFFFF

    def rnd(mod):
        nonlocal state
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        return state % mod

    perm = list(range(n))
    for i in range(n - 1, 0, -1):
        j = rnd(i + 1)
        perm[i], perm[j] = perm[j], perm[i]
    weights = [Fraction(0)] * n
    for r in range(n):
        w = Fraction(1, (r + 1) ** alpha) if alpha > 0 else Fraction(1)
        if r < hot_experts:
            w *= hot_boost
        weights[perm[r]] = w
    total_w = sum(weights)
    if total_w == 0:
        raise ValueError("degenerate weights")
    exact = [Fraction(total_bytes) * w / total_w for w in weights]
    floors = [e.numerator // e.denominator for e in exact]
    remainder = total_bytes - sum(floors)
    fracs = sorted(range(n), key=lambda j: (-(exact[j] - floors[j]), j))
    cols = list(floors)
    for j in fracs[:remainder]:
        cols[j] += 1
    traffic = [[0] * n for _ in range(n)]
    for j in range(n):
        c = cols[j]
        base = c // n
        rem = c % n
        for i in range(n):
            traffic[i][j] = base + (1 if i < rem else 0)
    return traffic


# --------------------------------------------------------------------------
# verification helpers (verify=True)
# --------------------------------------------------------------------------

def _init_allreduce_state(n):
    def init():
        return [{s: (1 << i) for s in range(n)} for i in range(n)]
    return init


def _check_allreduce_final(n):
    full = _full_mask(n)

    def check(state):
        for j in range(n):
            if len(state[j]) != n:
                raise VerificationError(
                    "node %d holds %d slots, expected %d" % (j, len(state[j]), n))
            for s in range(n):
                if state[j].get(s) != full:
                    raise VerificationError("node %d slot %d incomplete" % (j, s))
    return check


def _verify_ring_rs(n, order, messages, ops):
    full = _full_mask(n)

    def init():
        return [{s: (1 << i) for s in range(n)} for i in range(n)]

    def check(state):
        for p in range(n):
            node = order[p]
            if set(state[node].keys()) != {node}:
                raise VerificationError(
                    "RS: node %d holds slots %r, expected {%d}"
                    % (node, sorted(state[node]), node))
            if state[node][node] != full:
                raise VerificationError("RS: node %d slice incomplete" % node)
    _verify(n, messages, ops, init, check)


def _verify_tree_rs(n, messages, ops):
    full = _full_mask(n)

    def init():
        return [{s: (1 << i) for s in range(n)} for i in range(n)]

    def check(state):
        for j in range(n):
            if set(state[j].keys()) != {j}:
                raise VerificationError(
                    "RS: node %d holds %r, expected {%d}"
                    % (j, sorted(state[j]), j))
            if state[j][j] != full:
                raise VerificationError("RS: node %d slice incomplete" % j)
    _verify(n, messages, ops, init, check)


def _verify_ring_ag(n, order, messages, ops):
    def init():
        # node order[p] starts with its own slice (chunk (p+1)%n -> slice order[p]);
        # state must be indexed by NODE id, not by ring position
        state = [None] * n
        for p in range(n):
            state[order[p]] = {order[p]: (1 << order[p])}
        return state

    def check(state):
        for j in range(n):
            if len(state[j]) != n:
                raise VerificationError(
                    "AG: node %d holds %d slots" % (j, len(state[j])))
            for s in range(n):
                if state[j].get(s) != (1 << s):
                    raise VerificationError("AG: node %d slot %d wrong" % (j, s))
    _verify(n, messages, ops, init, check)


def _verify_tree_ag(n, messages, ops):
    def init():
        return [{i: (1 << i)} for i in range(n)]

    def check(state):
        for j in range(n):
            if len(state[j]) != n:
                raise VerificationError(
                    "AG: node %d holds %d slots" % (j, len(state[j])))
            for s in range(n):
                if state[j].get(s) != (1 << s):
                    raise VerificationError("AG: node %d slot %d wrong" % (j, s))
    _verify(n, messages, ops, init, check)

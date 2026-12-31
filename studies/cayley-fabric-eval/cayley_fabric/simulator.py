"""Deterministic finite-queue flit-level discrete-event fabric simulator.

Interface: INTERFACE_CONTRACT.md sections 8-10. Pure stdlib.

Model (documented assumptions, identical for every topology):
- Flit-level wormhole switching. Each message is split into flits of
  ``hw.flit_bytes`` (first flit carries ``hw.header_bytes`` of header).
- Per-(arc, VC) finite receiver buffers with credit-based flow control;
  a flit holds its receiver slot from transmission start until the next hop
  accepts it (backpressure). All VCs of one physical arc share a SINGLE
  serializer at lane rate — extra VCs buy buffer space, never bandwidth.
- Head-of-line blocking inside each VC buffer (realistic, congestion-visible).
- Router traversal adds ``hw.hop_pipeline_ns`` per hop, pipelined.
- Wire propagation delay = wire_length * ``hw.prop_ns_per_unit``; wire length
  from the deterministic placement (Manhattan distance * pitch + slack).
- Energy: serdes TX/RX per bit on the wire, wire/cable energy per bit per
  unit length, router energy per flit-hop, VC buffer leakage over makespan
  (mW * ns = pJ exactly). VC buffer area and cable-group connector area are
  charged from the routing table's VC count and ``Topology.link_groups``.
- Determinism: events ordered by (time, monotonic seq); all scans in sorted
  or insertion order; no wall clock, no unseeded randomness.
- Deadlock detection: if the event heap empties while flits remain
  undelivered, the run is flagged ``deadlock_detected`` (routing fault).

Hardware arms (contract section 9, LOCKED, identical for all topologies):
CHIPLET (on-package die-to-die) and RACK (cabled rack switch). Matched budget
= equal n, TX lanes, RX lanes, wire pairs; cable-group count is charged
honestly via connector area (6 unidirectional vs 3 full-duplex fairness).
"""
from __future__ import annotations

import argparse
import heapq
import json
import math
import sys
from collections import deque
from dataclasses import dataclass
from itertools import count

from . import (
    CONTROL_MAX_ABS_DELTA_PCT,
    GATE_MAX_P99_REGRESSION_PCT,
    GATE_MIN_REDUCTION_PCT,
    GATE_MIN_WORKLOADS,
    GATE_WORKLOADS,
    SCHEMA_RESULTS,
    SCHEMA_TRACE,
    check_results,
    check_trace,
)


@dataclass(frozen=True)
class HWModel:
    """Frozen hardware cost model. Two instances: CHIPLET and RACK."""

    name: str
    lane_bytes_per_ns: float          # per lane, per direction (1 byte/ns = 1 GB/s)
    serdes_tx_pj_per_bit: float
    serdes_rx_pj_per_bit: float
    wire_pj_per_bit_per_unit: float   # per wire unit (mm chiplet / m rack)
    prop_ns_per_unit: float           # propagation delay per wire unit
    wire_unit: str                    # "mm" or "m"
    hop_pipeline_ns: float            # router traversal latency per hop
    flit_bytes: int
    header_bytes: int
    vc_buffer_bytes: int              # per (arc, VC) receiver buffer
    vc_area_mm2: float                # per (arc, VC) buffer area
    vc_leakage_mw_per_kib: float      # buffer leakage power
    router_pj_per_flit: float         # router traversal energy per flit-hop
    pitch: float                      # wire units per placement grid slot
    slack: float                      # wire units added per physical cable
    connector_area_mm2: float         # per physical cable group (link_groups)


CHIPLET = HWModel(
    name="chiplet", lane_bytes_per_ns=8.0,
    serdes_tx_pj_per_bit=2.0, serdes_rx_pj_per_bit=1.2,
    wire_pj_per_bit_per_unit=0.05, prop_ns_per_unit=0.007, wire_unit="mm",
    hop_pipeline_ns=20.0, flit_bytes=64, header_bytes=8,
    vc_buffer_bytes=4096, vc_area_mm2=0.02, vc_leakage_mw_per_kib=0.5,
    router_pj_per_flit=40.0, pitch=2.0, slack=0.0, connector_area_mm2=0.5,
)
RACK = HWModel(
    name="rack", lane_bytes_per_ns=4.0,
    serdes_tx_pj_per_bit=7.0, serdes_rx_pj_per_bit=5.0,
    wire_pj_per_bit_per_unit=0.4, prop_ns_per_unit=0.005, wire_unit="m",
    hop_pipeline_ns=120.0, flit_bytes=64, header_bytes=8,
    vc_buffer_bytes=16384, vc_area_mm2=0.08, vc_leakage_mw_per_kib=1.0,
    router_pj_per_flit=150.0, pitch=0.5, slack=0.5, connector_area_mm2=2.0,
)
ARMS = {"chiplet": CHIPLET, "rack": RACK}


# --------------------------------------------------------------------------
# Placement (deterministic) and wire lengths
# --------------------------------------------------------------------------

def _grid_side(n):
    return int(math.ceil(math.sqrt(n)))


def placement_row_major(t):
    """Node u -> (u // side, u % side) on a ceil(sqrt(n)) grid."""
    side = _grid_side(t.n)
    return {"mode": "row_major", "side": side,
            "pos": [(u // side, u % side) for u in range(t.n)]}


def _unravel(u, dims):
    coord = []
    for d in reversed(dims):
        coord.append(u % d)
        u //= d
    return tuple(reversed(coord))


def placement_dim_order(t):
    """Locality placement for torus/mesh: decode node id into grid coords.

    Uses ``meta['coords']`` when the constructor provides it, else decodes
    the id with ``meta['dims']`` (row-major ravel convention). Falls back to
    row-major when neither is available (recorded in the placement dict).
    """
    coords = t.meta.get("coords")
    if isinstance(coords, list) and len(coords) == t.n:
        return {"mode": "dim_order", "pos": [tuple(c) for c in coords]}
    dims = t.meta.get("dims")
    if dims and math.prod(int(d) for d in dims) == t.n:
        dims = tuple(int(d) for d in dims)
        return {"mode": "dim_order", "dims": list(dims),
                "pos": [_unravel(u, dims) for u in range(t.n)]}
    base = placement_row_major(t)
    base["mode"] = "row_major_fallback"
    return base


def placement_permutation(t, seed):
    """Deterministic LCG permutation of row-major positions (control arm)."""
    base = placement_row_major(t)
    pos = list(base["pos"])
    state = (int(seed) * 2654435761 + 12345) & 0x7FFFFFFF
    for i in range(len(pos) - 1, 0, -1):
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        j = state % (i + 1)
        pos[i], pos[j] = pos[j], pos[i]
    return {"mode": "permuted", "seed": int(seed), "side": base["side"], "pos": pos}


def placement_for(t, mode="auto"):
    """Resolve a placement mode string to a placement dict."""
    if mode == "auto":
        mode = "dim_order" if (t.meta.get("dims") or t.meta.get("coords")) else "row_major"
    if mode == "row_major":
        return placement_row_major(t)
    if mode == "dim_order":
        return placement_dim_order(t)
    if mode.startswith("permuted:"):
        return placement_permutation(t, int(mode.split(":", 1)[1]))
    raise ValueError("unknown placement mode %r" % mode)


def _manhattan(a, b):
    return sum(abs(x - y) for x, y in zip(a, b))


def arc_wire_lengths(t, placement, hw):
    """Wire length per directed arc from placement (Manhattan * pitch + slack)."""
    pos = placement["pos"]
    lengths = {}
    for (u, v) in t.arcs:
        lengths[(u, v)] = _manhattan(pos[u], pos[v]) * hw.pitch + hw.slack
    return lengths


# --------------------------------------------------------------------------
# Discrete-event simulator core
# --------------------------------------------------------------------------

_EV_INJECT = 0
_EV_ARRIVE = 1
_EV_READY = 2
_EV_DELIVER = 3
_EV_CREDIT = 4
_EV_SERFREE = 5


class _Flit:
    __slots__ = ("msg", "idx", "chans", "hop", "cur", "ready_at", "seq", "waiter_of")

    def __init__(self, msg, idx, chans, seq):
        self.msg = msg            # message index
        self.idx = idx            # flit index within message
        self.chans = chans        # tuple of (u, v, vc) per hop
        self.hop = 0              # index of current channel in chans
        self.cur = None           # current _Chan
        self.ready_at = 0.0       # router pipeline done
        self.seq = seq
        self.waiter_of = None     # channel key this flit is registered in


class _Chan:
    __slots__ = ("key", "arc", "cap", "txq", "rxbuf", "occ", "waiters")

    def __init__(self, key, arc, cap):
        self.key = key            # (u, v, vc)
        self.arc = arc            # (u, v)
        self.cap = cap            # receiver buffer capacity in flits
        self.txq = deque()        # flits at sender waiting to transmit
        self.rxbuf = deque()      # flits arrived at receiver, awaiting next hop
        self.occ = 0              # receiver slots held (in-flight + rxbuf + delivering)
        self.waiters = deque()    # rxbuf heads waiting to transmit on this channel


class _Sim:
    def __init__(self, t, table, trace, hw, placement, n_flits_fn,
                 vc_provisioned=None):
        self.t = t
        self.table = table
        self.hw = hw
        self.vc_provisioned = vc_provisioned  # certified min_vcs (contract §9)
        self.n = t.n
        self.flit_time = hw.flit_bytes / hw.lane_bytes_per_ns
        self.cap_flits = max(1, hw.vc_buffer_bytes // hw.flit_bytes)
        self.lengths = arc_wire_lengths(t, placement, hw)
        self.prop = {a: self.lengths[a] * hw.prop_ns_per_unit for a in self.lengths}
        self.arc_set = set(t.arcs)

        # faults: node faults expanded to incident arcs; arcs as (u, v) tuples
        self.failed_arcs = set()
        faults = trace.get("faults") or {}
        for a in faults.get("arcs", []):
            self.failed_arcs.add((int(a[0]), int(a[1])))
        for u in faults.get("nodes", []):
            u = int(u)
            for v in t.out_adj[u]:
                self.failed_arcs.add((u, v))
            for v in t.in_adj[u]:
                self.failed_arcs.add((v, u))

        # messages
        self.messages = []
        self.dependents = {}
        for m in trace["messages"]:
            rec = {
                "id": m["id"], "src": m["src"], "dst": m["dst"],
                "bytes": m["bytes"], "ready_ns": float(m.get("ready_ns", 0)),
                "dep": m.get("dep"), "n_flits": n_flits_fn(m["bytes"]),
                "delivered": 0, "completion": None, "eff_ready": None,
                "injected": False, "no_path": False,
            }
            self.messages.append(rec)
            if rec["dep"] is not None:
                self.dependents.setdefault(rec["dep"], []).append(len(self.messages) - 1)
        self.msg_by_id = {m["id"]: i for i, m in enumerate(self.messages)}

        self.chans = {}
        self.arc_chans = {}       # arc -> list of channel keys (VCs share ONE serializer)
        self.arc_ser = {}         # arc -> serializer free time (per physical link!)
        self.ser_wakeup = {}      # arc -> time of scheduled serializer wakeup
        self.path_cache = {}
        self.events = []
        self.ev_seq = count()
        self.flit_seq = count()
        self.now = 0.0

        self.e_serdes_tx = 0.0
        self.e_serdes_rx = 0.0
        self.e_wire = 0.0
        self.e_router = 0.0
        self.arc_tx_bytes = {}
        self.flits_created = 0
        self.flits_delivered = 0
        self.payload_delivered = 0
        self.tx_end_max = 0.0

    def _get_chan(self, key):
        ch = self.chans.get(key)
        if ch is None:
            arc = (key[0], key[1])
            cap = 0 if arc in self.failed_arcs else self.cap_flits
            ch = _Chan(key, arc, cap)
            self.chans[key] = ch
            self.arc_chans.setdefault(arc, []).append(key)
        return ch

    def _get_chans(self, src, dst):
        """Channel sequence for src->dst under current faults (cached)."""
        key = (src, dst)
        cached = self.path_cache.get(key)
        if cached is not None:
            return cached
        try:
            path = self.table.path(src, dst, faults=frozenset(self.failed_arcs))
        except TypeError:
            path = self.table.path(src, dst)
        if path is None:
            self.path_cache[key] = False
            return False
        path = list(path)
        if len(path) < 2 or path[0] != src or path[-1] != dst:
            raise ValueError("routing table returned invalid path %r for %d->%d"
                             % (path, src, dst))
        hops = len(path) - 1
        chans = []
        for i in range(hops):
            arc = (path[i], path[i + 1])
            if arc not in self.arc_set:
                raise ValueError("routing table path uses non-existent arc %r" % (arc,))
            vc = self.table.vc_of_hop(i, hops)
            if not isinstance(vc, int) or isinstance(vc, bool) or vc < 0:
                raise ValueError("routing table returned invalid vc %r" % (vc,))
            chans.append((path[i], path[i + 1], vc))
        out = tuple(chans)
        self.path_cache[key] = out
        return out

    # -- flow control primitives ------------------------------------------

    def _schedule(self, kind, payload, when):
        heapq.heappush(self.events, (when, next(self.ev_seq), kind, payload))

    def _ser_free(self, arc):
        return self.arc_ser.get(arc, 0.0)

    def _ensure_ser_wakeup(self, arc, now):
        """Schedule a serializer-free wakeup ONLY when something is actually
        blocked on the serializer (lazy wakeup; avoids one event per flit)."""
        free = self.arc_ser.get(arc, 0.0)
        if free > now and self.ser_wakeup.get(arc, 0.0) < free:
            self.ser_wakeup[arc] = free
            self._schedule(_EV_SERFREE, arc, free)

    def _start_tx(self, flit, ch, now):
        # VCs of one physical arc share a SINGLE serializer at lane rate:
        # extra VCs buy buffer space, never extra bandwidth (fairness rule).
        arc = ch.arc
        free = self._ser_free(arc)
        start = now if now > free else free
        self.arc_ser[arc] = start + self.flit_time
        if self.arc_ser[arc] > self.tx_end_max:
            self.tx_end_max = self.arc_ser[arc]
        ch.occ += 1
        flit.cur = ch
        flit.waiter_of = None
        arrive = start + self.flit_time + self.prop[arc]
        self._schedule(_EV_ARRIVE, (flit, ch), arrive)
        bits = self.hw.flit_bytes * 8.0
        self.e_serdes_tx += bits * self.hw.serdes_tx_pj_per_bit
        self.e_serdes_rx += bits * self.hw.serdes_rx_pj_per_bit
        self.e_wire += bits * self.hw.wire_pj_per_bit_per_unit * self.lengths[arc]
        self.arc_tx_bytes[arc] = self.arc_tx_bytes.get(arc, 0) + self.hw.flit_bytes

    def _try_txq(self, ch, now):
        while ch.txq:
            if ch.occ >= ch.cap:
                return  # a CREDIT event from the freeing hop will retry
            if now < self._ser_free(ch.arc):
                self._ensure_ser_wakeup(ch.arc, now)
                return
            flit = ch.txq.popleft()
            self._start_tx(flit, ch, now)

    def _register_waiter(self, flit):
        nxt_key = flit.chans[flit.hop + 1]
        nxt = self._get_chan(nxt_key)
        nxt.waiters.append(flit)
        flit.waiter_of = nxt_key

    def _try_move(self, flit, now):
        """Move rxbuf head flit to its next channel. Returns True if moved."""
        if flit.ready_at > now:
            return False
        cur = flit.cur
        if not cur.rxbuf or cur.rxbuf[0] is not flit:
            return False
        nxt = self._get_chan(flit.chans[flit.hop + 1])
        if nxt.occ >= nxt.cap:
            return False  # CREDIT event from nxt's freeing hop will retry
        if now < self._ser_free(nxt.arc):
            self._ensure_ser_wakeup(nxt.arc, now)
            return False
        cur.rxbuf.popleft()
        cur.occ -= 1
        self._schedule(_EV_CREDIT, cur, now)
        flit.hop += 1
        self.e_router += self.hw.router_pj_per_flit
        self._start_tx(flit, nxt, now)
        if cur.rxbuf:
            head = cur.rxbuf[0]
            if head.waiter_of is None:
                self._register_waiter(head)
            if head.ready_at <= now:
                self._try_move(head, now)
        return True

    def _scan_waiters(self, ch, now):
        for flit in list(ch.waiters):
            if flit.waiter_of != ch.key:  # value equality, NOT identity
                continue
            cur = flit.cur
            if cur is None or not cur.rxbuf or cur.rxbuf[0] is not flit:
                continue
            if flit.ready_at > now:
                continue
            self._try_move(flit, now)
        while ch.waiters and ch.waiters[0].waiter_of != ch.key:
            ch.waiters.popleft()

    def _retry(self, ch, now):
        if ch.txq:
            self._try_txq(ch, now)
        if ch.waiters:
            self._scan_waiters(ch, now)

    # -- event handlers ----------------------------------------------------

    def _on_inject(self, mi, now):
        m = self.messages[mi]
        if m["injected"]:
            return
        if m["dep"] is not None:
            dep = self.messages[self.msg_by_id[m["dep"]]]
            if dep["completion"] is None:
                return  # re-scheduled when the dependency completes
        m["injected"] = True
        m["eff_ready"] = now
        if m["src"] == m["dst"]:
            m["n_flits"] = 0
            m["completion"] = now
            self.payload_delivered += m["bytes"]
            self._on_message_complete(mi, now)
            return
        chans = self._get_chans(m["src"], m["dst"])
        if chans is False:
            m["no_path"] = True
            return
        first = self._get_chan(chans[0])
        for i in range(m["n_flits"]):
            flit = _Flit(mi, i, chans, next(self.flit_seq))
            first.txq.append(flit)
            self.flits_created += 1
        self._try_txq(first, now)

    def _on_arrive(self, flit, ch, now):
        if flit.hop == len(flit.chans) - 1:
            self._schedule(_EV_DELIVER, flit, now + self.hw.hop_pipeline_ns)
            return
        ch.rxbuf.append(flit)
        flit.ready_at = now + self.hw.hop_pipeline_ns
        self._schedule(_EV_READY, flit, flit.ready_at)
        if len(ch.rxbuf) == 1:
            self._register_waiter(flit)

    def _on_ready(self, flit, now):
        cur = flit.cur
        if flit.waiter_of is not None and cur is not None and cur.rxbuf \
                and cur.rxbuf[0] is flit:
            self._try_move(flit, now)

    def _on_deliver(self, flit, now):
        ch = flit.cur
        ch.occ -= 1
        self._schedule(_EV_CREDIT, ch, now)
        self.flits_delivered += 1
        m = self.messages[flit.msg]
        m["delivered"] += 1
        if m["delivered"] == m["n_flits"]:
            m["completion"] = now
            self.payload_delivered += m["bytes"]
            self._on_message_complete(flit.msg, now)

    def _on_message_complete(self, mi, now):
        m = self.messages[mi]
        for di in self.dependents.get(m["id"], []):
            d = self.messages[di]
            if not d["injected"]:
                self._schedule(_EV_INJECT, di, max(d["ready_ns"], now))

    # -- main loop ----------------------------------------------------------

    def run(self):
        for mi, m in enumerate(self.messages):
            self._schedule(_EV_INJECT, mi, m["ready_ns"])
        pop = heapq.heappop
        events = self.events
        while events:
            when, _, kind, payload = pop(events)
            self.now = when
            if kind == _EV_INJECT:
                self._on_inject(payload, when)
            elif kind == _EV_ARRIVE:
                self._on_arrive(payload[0], payload[1], when)
            elif kind == _EV_READY:
                self._on_ready(payload, when)
            elif kind == _EV_DELIVER:
                self._on_deliver(payload, when)
            elif kind == _EV_CREDIT:
                self._retry(payload, when)
            elif kind == _EV_SERFREE:
                # serializer of one physical arc freed: retry all its VCs
                for key in self.arc_chans.get(payload, ()):
                    self._retry(self.chans[key], when)
            else:
                raise ValueError("unknown event kind %r" % kind)
        return self._result()

    # -- results ------------------------------------------------------------

    def _result(self):
        hw = self.hw
        completed = [m for m in self.messages if m["completion"] is not None]
        undelivered = [m for m in self.messages if m["completion"] is None]
        # event heap is empty here; injected-but-incomplete traffic means the
        # network deadlocked (routing/VC fault) rather than merely queued.
        deadlock = any(m["injected"] and m["completion"] is None and not m["no_path"]
                       for m in self.messages)
        latencies = sorted(m["completion"] - m["eff_ready"] for m in completed)
        k = len(latencies)

        def pct(p):
            if k == 0:
                return 0.0
            rank = int(math.ceil(p / 100.0 * k)) - 1
            return latencies[max(0, min(k - 1, rank))]

        makespan = max((m["completion"] for m in completed), default=0.0)
        vcs_observed = 1 + max((key[2] for key in self.chans), default=0)
        # Addendum C / finding F5 ruling: buffer area + leakage are charged per
        # max(observed VCs, certified min_vcs from certify_cdg_acyclic) — the
        # provisioned VC count, never less (contract §9).
        vcs_charged = vcs_observed
        if self.vc_provisioned is not None:
            vcs_charged = max(vcs_observed, int(self.vc_provisioned))
        n_arcs = len(self.t.arcs)
        buffer_bytes = n_arcs * vcs_charged * hw.vc_buffer_bytes
        e_leakage = buffer_bytes / 1024.0 * hw.vc_leakage_mw_per_kib * makespan
        energy = {
            "serdes_tx": self.e_serdes_tx,
            "serdes_rx": self.e_serdes_rx,
            "wire": self.e_wire,
            "router": self.e_router,
            "leakage": e_leakage,
        }
        energy["total"] = sum(energy.values())
        wire_bytes = sum(self.arc_tx_bytes.values())
        # utilization window covers all transmission activity, including
        # flits stuck in a deadlock (which may outlive the last delivery)
        util_window = max(makespan, self.tx_end_max)
        utils = []
        for arc in self.t.arcs:
            if util_window > 0:
                utils.append(self.arc_tx_bytes.get(arc, 0)
                             / (hw.lane_bytes_per_ns * util_window))
            else:
                utils.append(0.0)
        # integrity checks (explicit raises, no bare asserts)
        for m in completed:
            if m["completion"] < m["eff_ready"]:
                raise ValueError("negative latency for message %r" % m["id"])
        if self.flits_delivered > self.flits_created:
            raise ValueError("delivered more flits than created")
        if not undelivered and self.payload_delivered != sum(
                m["bytes"] for m in self.messages):
            raise ValueError("payload byte conservation violated")
        area = {
            "vc_buffer_mm2": n_arcs * vcs_charged * hw.vc_area_mm2,
            "connector_mm2": len(self.t.link_groups) * hw.connector_area_mm2,
        }
        area["total_mm2"] = area["vc_buffer_mm2"] + area["connector_mm2"]
        return {
            "workload": None,  # filled by caller
            "n_messages": len(self.messages),
            "n_flits_created": self.flits_created,
            "delivered_messages": len(completed),
            "undelivered_messages": len(undelivered),
            "no_path_messages": sum(1 for m in self.messages if m["no_path"]),
            "deadlock_detected": deadlock,
            "makespan_ns": makespan,
            "p50_ns": pct(50),
            "p99_ns": pct(99),
            "max_ns": latencies[-1] if k else 0.0,
            "mean_ns": (sum(latencies) / k) if k else 0.0,
            "energy_pj": energy,
            "energy_per_payload_byte_pj": (
                energy["total"] / self.payload_delivered
                if self.payload_delivered > 0 else 0.0),
            "payload_bytes_delivered": self.payload_delivered,
            "wire_bytes": wire_bytes,
            "arc_util_max": max(utils) if utils else 0.0,
            "arc_util_mean": (sum(utils) / len(utils)) if utils else 0.0,
            "util_window_ns": util_window,
            "vcs_used_observed": vcs_observed,
            "vcs_charged": vcs_charged,
            "area_mm2": area,
            "buffer_bytes_provisioned": buffer_bytes,
            "hw_arm": hw.name,
            "wire_unit": hw.wire_unit,
        }


def _make_n_flits(hw):
    payload_first = hw.flit_bytes - hw.header_bytes

    def n_flits(nbytes):
        if nbytes <= payload_first:
            return 1
        return 1 + -(-(nbytes - payload_first) // hw.flit_bytes)
    return n_flits


def simulate(t, table, trace, hw, placement, vc_provisioned=None):
    """Run one deterministic simulation. Returns a result dict (contract §8).

    ``t``: Topology (contract §3). ``table``: RoutingTable (§5).
    ``trace``: cayley-fabric-trace/1 dict (§7). ``hw``: HWModel (§9).
    ``placement``: dict from placement_for(). ``vc_provisioned``: certified
    min_vcs from certify_cdg_acyclic; buffer area/leakage are charged per
    max(observed, provisioned) (Addendum C / F5 ruling).
    """
    check_trace(trace)
    sim = _Sim(t, table, trace, hw, placement, _make_n_flits(hw),
               vc_provisioned=vc_provisioned)
    res = sim.run()
    res["workload"] = trace["workload"]
    res["topology"] = getattr(t, "name", "unknown")
    res["n"] = t.n
    return res


# --------------------------------------------------------------------------
# Saturation probe (measured) and analytical bound
# --------------------------------------------------------------------------

def saturation_probe(t, table, hw, placement, msgs_per_node=2, msg_bytes=1024,
                     seed=17, vc_provisioned=None):
    """Measured saturation throughput: every node injects deterministically.

    Returns per-node and aggregate goodput in GB/s (1 byte/ns = 1 GB/s).
    """
    state = (seed * 2654435761 + 12345) & 0x7FFFFFFF

    def rnd(mod):
        nonlocal state
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        return state % mod

    messages = []
    mid = 0
    for u in range(t.n):
        for _ in range(msgs_per_node):
            dst = rnd(t.n - 1)
            if dst >= u:
                dst += 1
            messages.append({"id": mid, "src": u, "dst": dst,
                             "bytes": msg_bytes, "ready_ns": 0, "dep": None})
            mid += 1
    trace = {"schema": SCHEMA_TRACE, "workload": "saturation_probe", "n": t.n,
             "hw_arm": hw.name, "messages": messages, "compute_windows_ns": []}
    res = simulate(t, table, trace, hw, placement, vc_provisioned=vc_provisioned)
    window = res["util_window_ns"]
    per_node = (res["payload_bytes_delivered"] / window / t.n) if window > 0 else 0.0
    return {
        "workload": "saturation_probe",
        "per_node_gbps": per_node,
        "aggregate_gbps": per_node * t.n,
        "makespan_ns": res["makespan_ns"],
        "util_window_ns": window,
        "delivered_messages": res["delivered_messages"],
        "deadlock_detected": res["deadlock_detected"],
        "arc_util_max": res["arc_util_max"],
    }


def saturation_bound(t, hw, equal_split_loads):
    """Analytical per-node saturation bound from exact equal-split arc loads.

    ``equal_split_loads``: dict arc -> Fraction load for unit traffic per
    ordered pair (math_certs.equal_split_arc_load). r_max = (n-1) *
    min_a(lane_capacity / load_a) bytes/ns per node.
    """
    best = None
    for arc, load in equal_split_loads.items():
        if load <= 0:
            continue
        r = float(hw.lane_bytes_per_ns / load)
        if best is None or r < best:
            best = r
    if best is None:
        return None
    return (t.n - 1) * best


# --------------------------------------------------------------------------
# Benchmark runner -> RESULTS.json (contract sections 8-11)
# --------------------------------------------------------------------------

def _lazy_module(name):
    import importlib
    return importlib.import_module("." + name, package=__package__)


def _default_policy(t):
    return "dim_order" if (t.meta.get("dims") or t.meta.get("coords")) else "minhop_vc"


def _nearest_rank(sorted_vals, p):
    k = len(sorted_vals)
    if k == 0:
        return 0.0
    rank = int(math.ceil(p / 100.0 * k)) - 1
    return sorted_vals[max(0, min(k - 1, rank))]


def _count_components(t):
    """Weak connectivity components (out + in adjacency), deterministic BFS."""
    from collections import deque
    n = t.n
    adj = [set(t.out_adj[u]) | set(t.in_adj[u]) for u in range(n)]
    seen = [False] * n
    comps = 0
    for s in range(n):
        if seen[s]:
            continue
        comps += 1
        seen[s] = True
        q = deque([s])
        while q:
            u = q.popleft()
            for v in adj[u]:
                if not seen[v]:
                    seen[v] = True
                    q.append(v)
    return comps


def _candidate_policies(t, routing):
    """Fixed pre-registered policy candidate set (Addendum D), same for all
    topologies: dim_order when grid coords exist, else minhop_vc + up_down."""
    pols = []
    if t.meta.get("dims") or t.meta.get("coords"):
        pols.append("dim_order")
    pols.extend(["minhop_vc", "up_down"])
    advertised = getattr(routing, "POLICIES", None)
    if advertised:
        pols = [p for p in pols if p in advertised]
    seen = set()
    out = []
    for p in pols:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def run_benchmark(suite, traces, out_path="RESULTS.json", arms=("chiplet", "rack"),
                  routing_policies=None, fault_samples=4, saturation=True,
                  saturation_msgs_per_node=2, saturation_msg_bytes=1024):
    """Run the full matched-budget matrix and write RESULTS.json.

    ``suite``: dict name -> Topology (contract §3). ``traces``: list of
    trace dicts (§7); each trace runs on every topology with matching n.
    Gate evaluation follows the pre-registered thresholds (contract §11).

    Addendum D (pre-registered, disclosed before any full-suite results):
    - every topology is checked for connectivity; disconnected topologies are
      flagged and excluded from gate comparisons;
    - each topology runs its LOWEST-certified-min_vcs deadlock-free policy from
      the fixed candidate set (dim_order / minhop_vc / up_down), chosen
      uniformly for Cayley and baselines alike; all candidates and their
      certified VC counts are recorded in RESULTS.json for transparency;
    - routing tables and certificates are computed once per topology and
      reused across hardware arms.
    """
    routing_policies = routing_policies or {}
    try:
        routing = _lazy_module("routing")
    except ImportError:
        routing = None
    try:
        math_certs = _lazy_module("math_certs")
    except ImportError:
        math_certs = None

    results = {"schema": SCHEMA_RESULTS, "arms": {}, "controls": {}, "gate": {}}

    # ---- phase 1: per-topology routing, certificates, connectivity ----------
    topo_info = {}
    for topo_name in sorted(suite):
        t = suite[topo_name]
        info = {"n": t.n}
        topo_info[topo_name] = info
        if routing is None:
            info["error"] = "cayley_fabric.routing unavailable"
            continue
        info["components"] = _count_components(t)
        info["connected"] = info["components"] == 1
        if topo_name in routing_policies:
            cands = [routing_policies[topo_name]]
        else:
            cands = _candidate_policies(t, routing)
        info["policy_candidates"] = []
        best = None
        for pol in cands:
            try:
                tab = routing.build_routing(t, pol)
                if hasattr(routing, "certify_cdg_acyclic"):
                    cdg = routing.certify_cdg_acyclic(t, tab)
                else:
                    cdg = {"acyclic": None, "min_vcs": None}
                info["policy_candidates"].append({
                    "policy": pol,
                    "acyclic": cdg.get("acyclic"),
                    "min_vcs": cdg.get("min_vcs"),
                    "reachable_pairs": cdg.get("reachable_pairs"),
                    "unreachable_pairs": cdg.get("unreachable_pairs"),
                })
                mv = cdg.get("min_vcs")
                if cdg.get("acyclic") and \
                        (best is None or (mv if mv is not None else 10 ** 9)
                         < (best[2] if best[2] is not None else 10 ** 9)):
                    best = (pol, tab, mv, cdg)
            except Exception as exc:  # noqa: BLE001 - recorded, not hidden
                info["policy_candidates"].append({
                    "policy": pol, "error": "%s: %s" % (type(exc).__name__, exc)})
        if best is None:
            info["error"] = "no certified deadlock-free policy available"
            continue
        info["routing_policy"] = best[0]
        info["table"] = best[1]
        info["min_vcs"] = best[2]
        info["cdg_acyclic"] = bool(best[3].get("acyclic"))
        info["cdg_reachable_pairs"] = best[3].get("reachable_pairs")
        info["cdg_unreachable_pairs"] = best[3].get("unreachable_pairs")
        if info["cdg_unreachable_pairs"]:
            info["connected"] = False
        placement = placement_for(t, "auto")
        info["placement_mode"] = placement["mode"]
        info["placement"] = placement

        # 1-fault survival certificate (gate criterion 4)
        cert = {"cdg_acyclic": info["cdg_acyclic"], "min_vcs": info["min_vcs"],
                "fault_ok": None}
        if hasattr(routing, "reroute_single_fault") and t.arcs:
            sample_arcs = sorted(t.arcs)[: max(1, fault_samples)]
            ok = True
            for arc in sample_arcs:
                try:
                    table2 = routing.reroute_single_fault(t, best[1], arc)
                    if hasattr(routing, "certify_cdg_acyclic"):
                        cdg2 = routing.certify_cdg_acyclic(t, table2)
                        if not cdg2.get("acyclic"):
                            ok = False
                        if cdg2.get("unreachable_pairs"):
                            ok = False
                    if math_certs is not None and hasattr(math_certs, "fault_survival"):
                        fs = math_certs.fault_survival(t, arc_faults=[arc])
                        if fs.get("reachable_pairs", 0) < t.n * (t.n - 1):
                            ok = False
                except Exception as exc:  # noqa: BLE001 - recorded, not hidden
                    ok = False
                    cert["fault_error"] = "%s: %s" % (type(exc).__name__, exc)
            cert["fault_ok"] = ok
            cert["fault_arcs_sampled"] = len(sample_arcs)
        info["certificates"] = cert

    # ---- phase 2: arms x topologies simulation -------------------------------
    for arm_name in arms:
        hw = ARMS[arm_name]
        arm_res = {}
        for topo_name in sorted(suite):
            t = suite[topo_name]
            info = topo_info[topo_name]
            entry = {"n": t.n, "workloads": {}}
            arm_res[topo_name] = entry
            for k in ("routing_policy", "policy_candidates", "components",
                      "connected", "min_vcs", "cdg_acyclic",
                      "cdg_reachable_pairs", "cdg_unreachable_pairs",
                      "placement_mode", "certificates", "error"):
                if k in info:
                    entry[k] = info[k]
            if "error" in info:
                continue
            table = info["table"]
            placement = info["placement"]
            min_vcs = info["min_vcs"]
            for trace in traces:
                if trace.get("n") != t.n:
                    continue
                tr = dict(trace)
                pl = placement_for(t, tr.get("placement", "auto"))
                res = simulate(t, table, tr, hw, pl, vc_provisioned=min_vcs)
                wins = tr.get("compute_windows_ns") or []
                e2e = max([res["makespan_ns"]] + [w[1] for w in wins])
                res["e2e_step_ns"] = e2e
                bounds = tr.get("bounds") or {}
                if bounds.get("e2e_lb_ns"):
                    res["lb_ratio"] = res["makespan_ns"] / bounds["e2e_lb_ns"]
                entry["workloads"][tr["workload"]] = res

            if saturation:
                entry["workloads"]["saturation_probe"] = saturation_probe(
                    t, table, hw, placement,
                    msgs_per_node=saturation_msgs_per_node,
                    msg_bytes=saturation_msg_bytes,
                    vc_provisioned=min_vcs)
                if math_certs is not None and hasattr(math_certs, "equal_split_arc_load") \
                        and t.n <= 512:
                    try:
                        loads = math_certs.equal_split_arc_load(t)
                        arc_loads = loads.get("arc_loads") or loads
                        bound = saturation_bound(t, hw, arc_loads)
                        if bound is not None:
                            entry["workloads"]["saturation_probe"]["analytical_bound_gbps"] = bound
                    except Exception as exc:  # noqa: BLE001
                        entry["workloads"]["saturation_probe"]["bound_error"] = \
                            "%s: %s" % (type(exc).__name__, exc)
        results["arms"][arm_name] = arm_res

    results["gate"] = evaluate_gate(results, suite)
    results["controls"] = evaluate_controls(results, suite)
    check_results(results)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=1, sort_keys=True)
        fh.write("\n")
    return results


def _cayley_names(suite):
    return sorted(name for name in suite if "cayley" in name.lower())


def _budget_vector(t):
    """Per-node hardware budget vector (tx_lanes, rx_lanes, wire_pairs, cable_groups).

    Reads Topology.meta filled by the constructors (contract §3). Per-node
    LIST values mean an irregular-degree topology: they are returned as None
    so the topology can never be labeled budget-matched (Addendum C, finding
    F3 — max-reducing a list would mask irregular degrees).
    """
    meta = getattr(t, "meta", None) or {}

    def val(key):
        v = meta.get(key)
        if isinstance(v, list):
            return None
        return v
    return (val("tx_lanes"), val("rx_lanes"), val("wire_pairs"), val("cable_groups"))


def _budget_matched(t, ref):
    """Matched budget = equal TX lanes, RX lanes and wire pairs (contract §9).

    Cable-group count is deliberately NOT equalized: it is charged honestly
    via connector area (6-unidirectional vs 3-full-duplex fairness).
    """
    a = _budget_vector(t)
    b = _budget_vector(ref)
    if any(x is None for x in a[:3]) or any(x is None for x in b[:3]):
        return False
    return a[0] == b[0] and a[1] == b[1] and a[2] == b[2]


def evaluate_gate(results, suite):
    """Pre-registered promotion gate (contract §11). HONEST: no tuning."""
    cayley = _cayley_names(suite)
    gate = {"verdict": "NO_PROMOTION", "per_arm": {}, "criteria": {
        "min_reduction_pct": GATE_MIN_REDUCTION_PCT,
        "min_workloads": GATE_MIN_WORKLOADS,
        "max_p99_regression_pct": GATE_MAX_P99_REGRESSION_PCT,
        "note": "overall PROMOTE requires every hardware arm to pass; "
                "per-arm verdicts reported for honesty"}}
    if not cayley:
        gate["bottleneck"] = "no cayley topology in suite"
        return gate
    ref = suite[cayley[0]]
    ref_budget = _budget_vector(ref)
    gate["criteria"]["reference_budget"] = {
        "topology": cayley[0], "tx_lanes": ref_budget[0], "rx_lanes": ref_budget[1],
        "wire_pairs": ref_budget[2], "cable_groups": ref_budget[3]}
    all_pass = True
    for arm_name in sorted(results["arms"]):
        arm = results["arms"][arm_name]
        # a disconnected cayley candidate cannot pass the gate (Addendum D)
        cay_disconnected = [cn for cn in cayley
                            if arm.get(cn, {}).get("connected") is False]
        matched_names = sorted(
            b for b in arm
            if b not in cayley and "cayley" not in b.lower()
            and arm.get(b, {}).get("connected") is not False
            and _budget_matched(suite[b], ref))
        per_workload = {}
        unmatched_refs = {}
        wins = 0
        p99_ok = True
        evaluated = 0
        for w in GATE_WORKLOADS:
            cay_r = None
            for cn in cayley:
                if cn in arm and w in arm[cn].get("workloads", {}):
                    cay_r = arm[cn]["workloads"][w]
                    break
            if cay_r is None:
                continue
            bases = []
            disconnected_excluded = []
            for bname in sorted(arm):
                if bname in cayley or "cayley" in bname.lower():
                    continue
                bent = arm[bname]
                if bent.get("connected") is False:
                    disconnected_excluded.append(bname)
                    continue
                bw = bent.get("workloads", {}).get(w)
                if bw is None or bw.get("delivered_messages", 0) == 0:
                    continue
                if _budget_matched(suite[bname], ref):
                    bases.append((bname, bw))
                else:
                    # unmatched-budget reference: reported honestly, never
                    # counted for the verdict (contract §9, addendum A)
                    unmatched_refs.setdefault(bname, {})[w] = {
                        "e2e_step_ns": bw["e2e_step_ns"],
                        "energy_total_pj": bw["energy_pj"]["total"],
                        "p99_ns": bw["p99_ns"],
                        "budget": _budget_vector(suite[bname]),
                    }
            if disconnected_excluded:
                gate.setdefault("disconnected_excluded", {}).setdefault(
                    arm_name, sorted(set(disconnected_excluded)))
            if not bases:
                continue
            evaluated += 1
            base_e = min(b[1]["energy_pj"]["total"] for b in bases)
            base_t = min(b[1]["e2e_step_ns"] for b in bases)
            base_p99 = min(b[1]["p99_ns"] for b in bases)
            cay_e = cay_r["energy_pj"]["total"]
            cay_t = cay_r["e2e_step_ns"]
            cay_p99 = cay_r["p99_ns"]
            e_red = (base_e - cay_e) / base_e * 100.0 if base_e > 0 else 0.0
            t_red = (base_t - cay_t) / base_t * 100.0 if base_t > 0 else 0.0
            p99_reg = (cay_p99 - base_p99) / base_p99 * 100.0 if base_p99 > 0 else 0.0
            win = (e_red >= GATE_MIN_REDUCTION_PCT) or (t_red >= GATE_MIN_REDUCTION_PCT)
            if win:
                wins += 1
            if p99_reg > GATE_MAX_P99_REGRESSION_PCT:
                p99_ok = False
            per_workload[w] = {
                "energy_reduction_pct": e_red,
                "e2e_reduction_pct": t_red,
                "p99_regression_pct": p99_reg,
                "win": win,
                "best_baseline_energy": min(bases, key=lambda b: b[1]["energy_pj"]["total"])[0],
                "best_baseline_e2e": min(bases, key=lambda b: b[1]["e2e_step_ns"])[0],
            }
        cert_ok = True
        cert_detail = {}
        for cn in cayley:
            c = arm.get(cn, {}).get("certificates", {})
            cert_detail[cn] = c
            if c.get("cdg_acyclic") is not True:
                cert_ok = False
            if c.get("fault_ok") is not True:
                cert_ok = False
        arm_pass = ((wins >= GATE_MIN_WORKLOADS) and p99_ok and cert_ok
                    and evaluated > 0 and not cay_disconnected)
        if cay_disconnected:
            gate.setdefault("cayley_disconnected", {})[arm_name] = cay_disconnected
        if not arm_pass:
            all_pass = False
        gate["per_arm"][arm_name] = {
            "verdict": "PROMOTE" if arm_pass else "NO_PROMOTION",
            "workloads_won": wins,
            "workloads_evaluated": evaluated,
            "matched_baselines": matched_names,
            "p99_ok": p99_ok,
            "certificates_ok": cert_ok,
            "per_workload": per_workload,
            "certificates": cert_detail,
            "reference_unmatched": unmatched_refs,
        }
        if evaluated == 0:
            gate["per_arm"][arm_name]["warning"] = \
                "no budget-matched baseline available for gate comparison"
    gate["verdict"] = "PROMOTE" if all_pass and gate["per_arm"] else "NO_PROMOTION"
    results["gate"] = gate
    if gate["verdict"] == "NO_PROMOTION":
        gate["bottleneck"] = _isolate_bottleneck(results, suite, cayley)
    return gate


def _isolate_bottleneck(results, suite, cayley):
    """Isolate the exact structural bottleneck for an honest NO_PROMOTION."""
    notes = []
    for arm_name in sorted(results["arms"]):
        arm = results["arms"][arm_name]
        pa = results["gate"]["per_arm"].get(arm_name, {})
        if pa.get("verdict") == "PROMOTE":
            continue
        if not pa.get("p99_ok", True):
            worst = max((w.get("p99_regression_pct", 0.0)
                         for w in pa.get("per_workload", {}).values()), default=0.0)
            notes.append("%s: p99 tail regression up to %.2f%% (> %.0f%% allowed)"
                         % (arm_name, worst, GATE_MAX_P99_REGRESSION_PCT))
        if pa.get("workloads_won", 0) < GATE_MIN_WORKLOADS:
            deltas = {w: (round(v["energy_reduction_pct"], 2), round(v["e2e_reduction_pct"], 2))
                      for w, v in pa.get("per_workload", {}).items()}
            notes.append("%s: only %d/%d workloads won (energy%%,e2e%% per workload: %s)"
                         % (arm_name, pa.get("workloads_won", 0),
                            pa.get("workloads_evaluated", 0), deltas))
        if not pa.get("certificates_ok", True):
            notes.append("%s: routing certificates failed (CDG acyclicity / 1-fault)"
                         % arm_name)
        # structural diagnostics: wire energy share and VC overhead
        for cn in cayley:
            cw = arm.get(cn, {}).get("workloads", {})
            for w, r in sorted(cw.items()):
                if w == "saturation_probe" or r.get("delivered_messages", 0) == 0:
                    continue
                e = r["energy_pj"]
                if e["total"] > 0:
                    notes.append(
                        "%s/%s/%s: wire share %.1f%%, vcs_charged %d, arc_util_max %.3f"
                        % (arm_name, cn, w, 100.0 * e["wire"] / e["total"],
                           r["vcs_charged"], r["arc_util_max"]))
                break
    return " | ".join(notes) if notes else "no winning workload at matched budget"


def evaluate_controls(results, suite):
    """Negative controls: compute-bound anti-hallucination + placement sensitivity.

    Addendum C ruling (question 2): the permuted control must expose
    communication, so we record makespan, energy and p99 in addition to E2E
    (an E2E masked by a long compute window is a vacuous control).
    """
    controls = {}
    for arm_name in sorted(results["arms"]):
        arm = results["arms"][arm_name]
        # compute-bound control: E2E and energy must be ~identical across topologies
        e2es = {}
        energies = {}
        for tname in sorted(arm):
            r = arm[tname].get("workloads", {}).get("compute_bound_control")
            if r is not None:
                e2es[tname] = r["e2e_step_ns"]
                energies[tname] = r["energy_pj"]["total"]
        if len(e2es) >= 2:
            vals = list(e2es.values())
            lo, hi = min(vals), max(vals)
            delta = (hi - lo) / lo * 100.0 if lo > 0 else 0.0
            evals = list(energies.values())
            elo, ehi = min(evals), max(evals)
            edelta = (ehi - elo) / elo * 100.0 if elo > 0 else 0.0
            controls.setdefault(arm_name, {})["compute_bound_max_abs_delta_pct"] = delta
            # Contract §11 pre-registers the control criterion as |dE2E| < 1%
            # (anti-hallucination). The energy delta is real modeled physics of
            # the control trace's small messages, NOT a hallucination signal,
            # so it is recorded as informational only (Addendum E).
            controls[arm_name]["compute_bound_energy_max_abs_delta_pct"] = edelta
            controls[arm_name]["compute_bound_energy_note"] = (
                "informational: real comm energy of the control trace's small "
                "messages; contract §11 gates the control on |dE2E| only")
            controls[arm_name]["compute_bound_ok"] = delta < CONTROL_MAX_ABS_DELTA_PCT
        # permuted control: placement sensitivity, comm exposed (makespan+energy)
        perm = {}
        for tname in sorted(arm):
            r = arm[tname].get("workloads", {}).get("permuted_control")
            if r is not None:
                perm[tname] = {
                    "e2e_step_ns": r["e2e_step_ns"],
                    "makespan_ns": r["makespan_ns"],
                    "energy_total_pj": r["energy_pj"]["total"],
                    "p99_ns": r["p99_ns"],
                }
        if perm:
            controls.setdefault(arm_name, {})["permuted_control"] = perm
    return controls


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="cayley_fabric.simulator",
        description="Deterministic Cayley fabric benchmark runner (contract §8-§11).")
    parser.add_argument("--out", default="RESULTS.json", help="output path")
    parser.add_argument("--no-saturation", action="store_true",
                        help="skip saturation probes")
    parser.add_argument("--saturation-msgs", type=int, default=2,
                        help="messages per node in saturation probe")
    parser.add_argument("--fault-samples", type=int, default=4,
                        help="single-arc faults sampled per topology")
    args = parser.parse_args(argv)

    try:
        topologies = _lazy_module("topologies")
        workloads = _lazy_module("workloads")
    except ImportError as exc:
        sys.stderr.write("error: teammate module unavailable: %s\n" % exc)
        return 2
    suite = topologies.baseline_suite(432)
    traces = workloads.default_traces()
    run_benchmark(suite, traces, out_path=args.out,
                  fault_samples=args.fault_samples,
                  saturation=not args.no_saturation,
                  saturation_msgs_per_node=args.saturation_msgs)
    sys.stdout.write("wrote %s\n" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

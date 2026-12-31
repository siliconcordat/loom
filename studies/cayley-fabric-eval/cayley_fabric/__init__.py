"""cayley_fabric: shared pure-stdlib package for the Cayley-432 fabric evaluation.

Self-contained package: graph constructors, exact combinatorial certificates,
deterministic routing and collective schedules, workload traces, a flit-level
simulator, an independent zero-shared-code verifier, an in-memory mutation
suite and the R4 sealing harness. Interfaces are documented in
INTERFACE_CONTRACT.md.

Hard rules (contract section 0): pure Python stdlib only; no network; no
subprocesses in runtime libs; exact certificates use int/Fraction only;
deterministic outputs; no bare ``assert``; no absolute paths in code.
"""
from __future__ import annotations

__version__ = "0.1.0"

SCHEMA_TRACE = "cayley-fabric-trace/1"
SCHEMA_RESULTS = "cayley-fabric-results/1"

TRACE_WORKLOADS = (
    "tp",
    "cp",
    "moe_uniform",
    "moe_zipf",
    "dp_es",
    "compute_bound_control",
    "permuted_control",
    "saturation_probe",
)
GATE_WORKLOADS = ("tp", "cp", "moe_uniform", "moe_zipf", "dp_es")

# Pre-registered promotion gate thresholds (contract section 11). LOCKED.
GATE_MIN_REDUCTION_PCT = 10.0
GATE_MIN_WORKLOADS = 2
GATE_MAX_P99_REGRESSION_PCT = 5.0
CONTROL_MAX_ABS_DELTA_PCT = 1.0


class SchemaError(ValueError):
    """Raised when a trace or results document violates the locked schema."""


def _require(cond, msg):
    if not cond:
        raise SchemaError(msg)


def check_trace(trace):
    """Validate a ``cayley-fabric-trace/1`` document. Raises SchemaError."""
    _require(isinstance(trace, dict), "trace must be a dict")
    _require(trace.get("schema") == SCHEMA_TRACE,
             "trace.schema must be %r" % SCHEMA_TRACE)
    _require(trace.get("workload") in TRACE_WORKLOADS,
             "trace.workload %r not in %r" % (trace.get("workload"), TRACE_WORKLOADS))
    n = trace.get("n")
    _require(isinstance(n, int) and not isinstance(n, bool) and n > 0,
             "trace.n must be a positive int")
    msgs = trace.get("messages")
    _require(isinstance(msgs, list), "trace.messages must be a list")
    seen = set()
    for m in msgs:
        _require(isinstance(m, dict), "each message must be a dict")
        mid = m.get("id")
        _require(isinstance(mid, int) and not isinstance(mid, bool), "message id must be int")
        _require(mid not in seen, "duplicate message id %r" % mid)
        seen.add(mid)
        for key in ("src", "dst"):
            v = m.get(key)
            _require(isinstance(v, int) and not isinstance(v, bool) and 0 <= v < n,
                     "message %r.%s out of range" % (mid, key))
        b = m.get("bytes")
        _require(isinstance(b, int) and not isinstance(b, bool) and b > 0,
                 "message %r.bytes must be a positive int" % mid)
        r = m.get("ready_ns", 0)
        _require(isinstance(r, (int, float)) and not isinstance(r, bool) and r >= 0,
                 "message %r.ready_ns must be >= 0" % mid)
        dep = m.get("dep")
        _require(dep is None or (isinstance(dep, int) and not isinstance(dep, bool)),
                 "message %r.dep must be null or int" % mid)
    for m in msgs:
        dep = m.get("dep")
        if dep is not None:
            _require(dep in seen, "message %r.dep %r unknown" % (m["id"], dep))
            _require(dep != m["id"], "message %r depends on itself" % m["id"])
    wins = trace.get("compute_windows_ns", [])
    _require(isinstance(wins, list), "compute_windows_ns must be a list")
    for w in wins:
        _require(isinstance(w, (list, tuple)) and len(w) == 2,
                 "compute window must be [start, end]")
        _require(all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in w),
                 "compute window bounds must be numbers")
        _require(w[1] >= w[0] >= 0, "compute window end must be >= start >= 0")
    faults = trace.get("faults")
    if faults is not None:
        _require(isinstance(faults, dict), "trace.faults must be a dict")
        for a in faults.get("arcs", []):
            _require(isinstance(a, (list, tuple)) and len(a) == 2,
                     "fault arc must be [u, v]")
        for u in faults.get("nodes", []):
            _require(isinstance(u, int) and not isinstance(u, bool) and 0 <= u < n,
                     "fault node out of range")
    return True


def check_results(results):
    """Validate a ``cayley-fabric-results/1`` document. Raises SchemaError."""
    _require(isinstance(results, dict), "results must be a dict")
    _require(results.get("schema") == SCHEMA_RESULTS,
             "results.schema must be %r" % SCHEMA_RESULTS)
    _require(isinstance(results.get("arms"), dict), "results.arms must be a dict")
    gate = results.get("gate")
    _require(isinstance(gate, dict), "results.gate must be a dict")
    _require(gate.get("verdict") in ("PROMOTE", "NO_PROMOTION"),
             "gate.verdict must be PROMOTE or NO_PROMOTION")
    return True

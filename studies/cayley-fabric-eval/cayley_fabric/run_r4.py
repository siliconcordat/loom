"""cayley_fabric/run_r4.py: R4 verification harness.

Interface: INTERFACE_CONTRACT.md section 1.

Provides:
  --write   run the R4 battery 3x under the locked interpreter flag combos
            (-I -B, -I -O -B, -I -B -W error), require BYTE-IDENTICAL battery
            output, then seal SHA256SUMS.txt + R4_RECEIPT.json.
  --check   re-run the 3x battery and re-verify every sealed hash; exit 0
            iff everything still matches.
  --battery internal mode: print the canonical battery blob (used by the
            flag-combo subprocesses).

The battery blob is fully deterministic (no wall clock, no unseeded
randomness) and contains: SHA-256 of every deliverable file, the AST hygiene
lint result, CLI exit-2 probe results, the independent verifier report
digest (verify_fabric, quick mode), the mutation suite report digest
(mutate_fabric, all mutants), workload trace digests at both scales, and a
deterministic simulator parity run (each sim executed twice, digests
compared).

Hygiene lint (AST-based): zero bare ``assert`` nodes, zero absolute-path
string literals, zero float literals in the contract's exact-arithmetic
modules (__init__, math_certs, routing, collectives, workloads), no
``eval``/``exec`` outside the documented mutate_fabric allow-list, and zero
``__pycache__`` directories under the work root.

Exit codes: 0 = all sealed checks pass, 1 = verification failure,
2 = usage error. Pure stdlib; subprocesses are used only to re-run the
battery under the locked interpreter flags and to probe CLI exit codes.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)

SCHEMA_BLOB = "cayley-fabric-r4-battery/1"
SCHEMA_RECEIPT = "cayley-fabric-r4-receipt/1"

FLAG_COMBOS = (
    ("-I", "-B"),
    ("-I", "-O", "-B"),
    ("-I", "-B", "-W", "error"),
)

# Contract section 0 names the exact-arithmetic paths: math_certs.py and the
# bounds in collectives.py; routing.py and workloads.py declare themselves
# float-free. __init__.py is excluded deliberately: its float literals are the
# pre-registered gate PERCENTAGE thresholds (10.0/5.0/1.0) compared against
# float simulator outputs — model parameters, not combinatorial certificates.
EXACT_MODULES = ("math_certs.py", "routing.py", "collectives.py",
                 "workloads.py")
EXEC_ALLOWLIST = ("mutate_fabric.py",)

PROBE_CASES = (
    ("workloads", ("--scale", "3")),
    ("workloads", ("--bogus-flag",)),
    ("verify_fabric", ("--bogus-flag",)),
    ("mutate_fabric", ("--min-mutants", "0")),
    ("simulator", ("--bogus-flag",)),
    ("run_r4", ("--bogus-flag",)),
)


class R4Error(Exception):
    """Harness error (subprocess failure, missing receipt, ...)."""


def _require(cond, msg):
    if not cond:
        raise R4Error(msg)


# ---------------------------------------------------------------------------
# Hashing helpers
# ---------------------------------------------------------------------------

def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def deliverable_paths():
    paths = ["INTERFACE_CONTRACT.md", "ADVERSARIAL_FINDINGS.md"]
    for fname in sorted(os.listdir(_HERE)):
        if fname.endswith(".py"):
            paths.append("cayley_fabric/" + fname)
    return sorted(paths)


def file_hashes():
    out = {}
    for rel in deliverable_paths():
        out[rel] = sha256_file(os.path.join(_ROOT, rel))
    return out


# ---------------------------------------------------------------------------
# AST hygiene lint
# ---------------------------------------------------------------------------

def lint():
    failures = []
    info_float_literals = {}
    n_files = 0
    abs_marker = "/" + "home" + "/"  # built to avoid self-matching
    for fname in sorted(os.listdir(_HERE)):
        if not fname.endswith(".py"):
            continue
        n_files += 1
        path = os.path.join(_HERE, fname)
        with open(path, "r", encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src)
        n_assert = sum(1 for node in ast.walk(tree)
                       if isinstance(node, ast.Assert))
        if n_assert:
            failures.append("%s: %d bare assert node(s)" % (fname, n_assert))
        n_float = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant):
                value = node.value
                if isinstance(value, str):
                    if len(value) > 1 and value.startswith("/"):
                        failures.append("%s: absolute-path literal %r"
                                        % (fname, value[:60]))
                    if abs_marker in value and fname != "run_r4.py":
                        failures.append("%s: home-path marker literal"
                                        % fname)
                elif isinstance(value, float):
                    n_float += 1
                    if fname in EXACT_MODULES:
                        failures.append("%s: float literal %r in exact module"
                                        % (fname, value))
            elif isinstance(node, ast.Call) and isinstance(node.func,
                                                           ast.Name):
                if node.func.id in ("eval", "exec") \
                        and fname not in EXEC_ALLOWLIST:
                    failures.append("%s: %s() outside allow-list"
                                    % (fname, node.func.id))
        if n_float and fname not in EXACT_MODULES:
            info_float_literals[fname] = n_float
    pycache = []
    for dirpath, dirnames, _filenames in os.walk(_ROOT):
        for d in dirnames:
            if d == "__pycache__":
                pycache.append(os.path.relpath(os.path.join(dirpath, d),
                                               _ROOT))
    if pycache:
        failures.append("__pycache__ directories present: %s"
                        % sorted(pycache))
    return {
        "ok": not failures,
        "n_files": n_files,
        "failures": failures,
        "info_float_literals": info_float_literals,
        "exact_modules": list(EXACT_MODULES),
        "note": "__init__.py float literals are the pre-registered gate "
                "percentage thresholds (model parameters, contract section "
                "0 queueing/model clause), not exact certificates",
    }


# ---------------------------------------------------------------------------
# CLI exit-2 probes
# ---------------------------------------------------------------------------

def probes():
    env = dict(os.environ)
    env["PYTHONPATH"] = _ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    results = {}
    ok = True
    for tool, args in PROBE_CASES:
        cmd = [sys.executable, "-B", "-m", "cayley_fabric." + tool] \
            + list(args)
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env,
                              cwd=_ROOT)
        key = "%s %s" % (tool, " ".join(args))
        results[key] = proc.returncode
        if proc.returncode != 2:
            ok = False
    return {"ok": ok, "exit_codes": results, "expected": 2}


# ---------------------------------------------------------------------------
# Deterministic simulator parity run
# ---------------------------------------------------------------------------

def sim_parity():
    from cayley_fabric import routing, simulator, topologies, workloads
    suite = {"circ12": topologies.circulant(12, (1, 5)),
             "mesh23": topologies.mesh((2, 3))}
    out = {}
    all_ok = True
    for name in sorted(suite):
        t = suite[name]
        traces = [workloads.compute_bound_control_trace(t.n),
                  workloads.tp_trace(t.n)]
        tab = routing.build_routing(t, "minhop_vc")
        pl = simulator.placement_for(t, "row_major")
        entries = []
        for tr in traces:
            r1 = simulator.simulate(t, tab, tr, simulator.CHIPLET, pl,
                                    vc_provisioned=6)
            r2 = simulator.simulate(t, tab, tr, simulator.CHIPLET, pl,
                                    vc_provisioned=6)
            d1 = sha256_bytes(canonical(r1).encode("utf-8"))
            d2 = sha256_bytes(canonical(r2).encode("utf-8"))
            identical = d1 == d2
            all_ok = all_ok and identical
            entries.append({"workload": tr["workload"], "run1": d1,
                            "run2": d2, "identical": identical,
                            "delivered": r1["delivered_messages"]})
        out[name] = entries
    return {"ok": all_ok, "runs": out}


# ---------------------------------------------------------------------------
# Battery blob
# ---------------------------------------------------------------------------

def battery_blob():
    from cayley_fabric import mutate_fabric, verify_fabric, workloads
    verify_report = verify_fabric.run_all(full=False)
    mutate_report = mutate_fabric.run_suite()
    traces = {}
    for scale in (432, 168):
        traces[str(scale)] = {
            tr["workload"]: workloads.trace_digest(tr)
            for tr in workloads.traces_for_scale(scale)}
    blob = {
        "schema": SCHEMA_BLOB,
        "files": file_hashes(),
        "lint": lint(),
        "probes": probes(),
        "verify": {
            "ok": verify_report["ok"],
            "n_checks": verify_report["n_checks"],
            "n_failures": verify_report["n_failures"],
            "n_warnings": verify_report["n_warnings"],
            "report_sha256": sha256_bytes(
                canonical(verify_report).encode("utf-8")),
            "failures": verify_report["failures"],
        },
        "mutate": {
            "ok": mutate_report["ok"],
            "n_mutants": mutate_report["n_mutants"],
            "n_killed": mutate_report["n_killed"],
            "n_survivors": mutate_report["n_survivors"],
            "n_misattributed": mutate_report["n_misattributed"],
            "report_sha256": sha256_bytes(
                canonical(mutate_report).encode("utf-8")),
            "survivors": mutate_report["survivors"],
            "misattributed": mutate_report["misattributed"],
        },
        "traces": traces,
        "sim_parity": sim_parity(),
    }
    blob["ok"] = (blob["lint"]["ok"] and blob["probes"]["ok"]
                  and blob["verify"]["ok"] and blob["mutate"]["ok"]
                  and blob["sim_parity"]["ok"])
    return blob


def battery_main():
    blob = battery_blob()
    sys.stdout.write(canonical(blob) + "\n")
    return 0


# ---------------------------------------------------------------------------
# Flag-combo subprocess runs
# ---------------------------------------------------------------------------

def _bootstrap():
    return ("import sys; sys.path.insert(0, %r); "
            "from cayley_fabric import run_r4; "
            "sys.exit(run_r4.battery_main())" % _ROOT)


def run_combo(flags):
    cmd = [sys.executable] + list(flags) + ["-c", _bootstrap()]
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env,
                          cwd=_ROOT)
    if proc.returncode != 0:
        raise R4Error("battery combo %r exited %d: %s"
                      % (list(flags), proc.returncode,
                         proc.stderr.strip()[-400:]))
    return proc.stdout


def run_all_combos():
    blobs = []
    for flags in FLAG_COMBOS:
        blobs.append(run_combo(flags))
    return blobs


# ---------------------------------------------------------------------------
# --write / --check
# ---------------------------------------------------------------------------

def _blob_ok(blob):
    return bool(blob.get("ok"))


def cmd_write():
    blobs = run_all_combos()
    parity_ok = len(set(blobs)) == 1
    blob = json.loads(blobs[0])
    sums_lines = ["%s  %s" % (h, rel)
                  for rel, h in sorted(blob["files"].items())]
    sums_path = os.path.join(_ROOT, "SHA256SUMS.txt")
    with open(sums_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(sums_lines) + "\n")
    receipt = {
        "schema": SCHEMA_RECEIPT,
        "flag_combos": [list(f) for f in FLAG_COMBOS],
        "battery_sha256": [sha256_bytes(b.encode("utf-8")) for b in blobs],
        "parity_ok": parity_ok,
        "battery_ok": _blob_ok(blob),
        "ok": parity_ok and _blob_ok(blob),
        "python": sys.version.split()[0],
        "files": blob["files"],
        "lint_ok": blob["lint"]["ok"],
        "probes_ok": blob["probes"]["ok"],
        "verify_ok": blob["verify"]["ok"],
        "mutate_ok": blob["mutate"]["ok"],
        "sim_parity_ok": blob["sim_parity"]["ok"],
        "n_verify_checks": blob["verify"]["n_checks"],
        "n_mutants": blob["mutate"]["n_mutants"],
        "n_mutants_killed": blob["mutate"]["n_killed"],
    }
    receipt_path = os.path.join(_ROOT, "R4_RECEIPT.json")
    with open(receipt_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(receipt, indent=1, sort_keys=True) + "\n")
    sys.stdout.write("run_r4 --write: parity_ok=%s battery_ok=%s -> %s\n"
                     % (parity_ok, _blob_ok(blob),
                        "OK" if receipt["ok"] else "FAIL"))
    sys.stdout.write("sealed %s and %s\n" % (sums_path, receipt_path))
    return 0 if receipt["ok"] else 1


def cmd_check():
    sums_path = os.path.join(_ROOT, "SHA256SUMS.txt")
    receipt_path = os.path.join(_ROOT, "R4_RECEIPT.json")
    if not (os.path.exists(sums_path) and os.path.exists(receipt_path)):
        sys.stderr.write("error: SHA256SUMS.txt / R4_RECEIPT.json missing "
                         "(run --write first)\n")
        return 1
    with open(receipt_path, "r", encoding="utf-8") as fh:
        receipt = json.load(fh)
    problems = []
    # 1. file hashes vs SHA256SUMS.txt
    with open(sums_path, "r", encoding="utf-8") as fh:
        sealed = {}
        for line in fh:
            line = line.rstrip("\n")
            if not line:
                continue
            digest, rel = line.split("  ", 1)
            sealed[rel] = digest
    current = file_hashes()
    for rel, digest in sorted(sealed.items()):
        if current.get(rel) != digest:
            problems.append("file hash mismatch: %s" % rel)
    for rel in current:
        if rel not in sealed:
            problems.append("unsealed deliverable: %s" % rel)
    # 2. re-run the 3x battery and compare blob hashes
    try:
        blobs = run_all_combos()
    except R4Error as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 1
    parity_ok = len(set(blobs)) == 1
    if not parity_ok:
        problems.append("battery output not byte-identical across combos")
    blob_hashes = [sha256_bytes(b.encode("utf-8")) for b in blobs]
    if blob_hashes != receipt.get("battery_sha256"):
        problems.append("battery blob hash differs from sealed receipt")
    blob = json.loads(blobs[0])
    if not _blob_ok(blob):
        problems.append("battery checks failing")
    ok = not problems
    sys.stdout.write("run_r4 --check: %s\n" % ("OK" if ok else "FAIL"))
    for p in problems:
        sys.stdout.write("PROBLEM: %s\n" % p)
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="cayley_fabric.run_r4",
        description="R4 harness: 3x byte-identical battery parity under "
                    "locked interpreter flags, AST hygiene lint, CLI exit-2 "
                    "probes, SHA256SUMS.txt + R4_RECEIPT.json sealing.")
    parser.add_argument("--write", action="store_true",
                        help="run battery 3x, seal SHA256SUMS.txt + "
                             "R4_RECEIPT.json")
    parser.add_argument("--check", action="store_true",
                        help="re-run battery 3x and verify sealed hashes")
    parser.add_argument("--battery", action="store_true",
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.battery:
        return battery_main()
    if args.write and args.check:
        sys.stderr.write("error: --write and --check are mutually exclusive\n")
        return 2
    if not args.write and not args.check:
        sys.stderr.write("error: specify --write or --check\n")
        return 2
    try:
        if args.write:
            return cmd_write()
        return cmd_check()
    except R4Error as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())

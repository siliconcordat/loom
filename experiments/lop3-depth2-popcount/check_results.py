"""Validate the reported comparisons and integrate the saved power samples."""

import itertools
import json
from hashlib import sha256
from math import isclose
from pathlib import Path
from statistics import median

R = Path("receipts")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def compare(a, b):
    require(isclose(a, b, rel_tol=1e-10), (a, b))


def status(test):
    return "PASS" if test else "FAIL"


def main(folder):
    report = json.loads((folder / "STAGE1_VERDICT.json").read_text())
    traces = json.loads((folder / R / "nvml.json").read_text())["traces"]
    exact = json.loads((R / "exact.json").read_text())
    digests = {
        sha256((R / (name + ".json")).read_bytes()).hexdigest()
        for name in ("exact", "strict", "optimized")
    }
    require(len(digests) == 1 and exact["faults_caught"] >= 5, "integer checks")
    k1, k2, k3, k4 = (report[k] for k in ("K1", "K2", "K3", "K4"))
    require(
        k1["L2"] == exact["L2"]
        and k1["L3"] == exact["L3"]
        and k1["mismatches"] == k1["spill_bytes"] == k1["local_bytes"] == 0,
        "GPU checks",
    )
    require(
        report["allocated_exit"] == 0 and report["peak_nvml_sampled"] < 6656 * 2**20, "memory"
    )
    require(
        int((folder / R / "post.csv").read_text().splitlines()[-1].split(",")[-1].split()[0])
        < 50,
        "exit",
    )

    require(k1["status"] == k4["status"] == "PASS" and report["WEIGHTS"] == 0, "status")
    listing = (R / "sass.txt").read_text()
    compiler = (R / "ptxas.txt").read_text()
    require(
        compiler.count("0 bytes stack frame, 0 bytes spill stores, 0 bytes spill loads")
        == compiler.count("Function properties for")
        >= 12,
        "spill log",
    )
    require(len(k1["kernels"]) == 12, "entry count")
    for symbol, attributes in k1["kernels"].items():
        block = listing.split("Function : " + symbol + "\n")[1].split("Function :")[0]
        require(block.count("LOP3.LUT") == attributes["lop3"], symbol)
    require(k1["kernels"]["_Z12count_planesILb1EEvPKjPji"]["lop3"] == 5, "five instructions")

    def timing(name, row, times, unit, scale):
        samples = traces.pop(name)
        require(samples[0][0] == 0 and samples[-1][0] >= 1_500_000_000, name)
        require(all(b[0] > a[0] and a[1] > 0 for a, b in itertools.pairwise(samples)), name)
        joules = (
            sum((b[0] - a[0]) * (b[1] + a[1]) for a, b in itertools.pairwise(samples)) / 2e12
        )
        energy = row["energy"]
        compare(energy["joules"], joules)
        compare(energy["watts"], joules * 1e9 / samples[-1][0])
        compare(row[unit], scale * energy["replays"] / joules)
        compare(row["us"], median(row[times]))

    require(len(traces) == 27, "power trace count")
    sweep = True
    for p in range(20, 25):
        rows = k2["sizes"][str(p)]
        for name in ("five", "adder", "uint8", "fp16"):
            row = rows[name]
            timing(f"{p}/{name}", row, "event_us", "Gcounts_J", 32 * (1 << p) / 1e9)
            compare(row["Gcounts_s"], (1 << p) / row["us"] / 1000)
            compare(row["speedup_of_five"], row["us"] / rows["five"]["us"])
            if name != "five":
                sweep &= row["speedup_of_five"] > 1
    require(k2["status"] == status(sweep), "K2")
    paths = k3["paths"]
    for name, row in paths.items():
        timing(name, row, "wall_us", "imgs_J", 1024)
    require(not traces, "unassigned power samples")
    d1, d2, d3, bridge, fp32 = [
        paths[n]["us"]
        for n in (
            "persistent_lop3_d1",
            "persistent_lop3_d2_L2_4",
            "persistent_lop3_d3_shannon",
            "loom13_unpack_per_layer",
            "pytorch_fp32_linear",
        )
    ]
    require(k3["status"] == status(max(d1, d2) < min(bridge, fp32) and d2 < d3), "K3")
    for budget in ("features_768", "instructions_1536"):
        for i in range(3):
            compare(
                k4["means"][budget][i],
                sum(k4["seeds"][s][budget][i] for s in ("17", "29", "43")) / 3,
            )
    require(
        exact["best_correct_of_16"]["K4"] == [12, 14, 16]
        and exact["best_correct_of_16"]["threshold3"] == [13, 15, 16],
        "separation",
    )
    print("Verified three CPU modes, 27 power traces, timings, ratios and accuracy means.")


if __name__ == "__main__":
    main(Path("."))
    if (R / "repeat").exists():
        main(R / "repeat")

"""Run from this directory under the host guard. Inputs stay on the GPU."""

import ctypes as C
import gc
import hashlib
import itertools
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

import numpy as np
import torch

import verify_lop3_depth2_exact as exact
from quality import evaluate

R = Path("receipts")
P = C.c_void_p
I = C.c_int
cuda = torch.cuda
clock = time.perf_counter_ns
median = statistics.median
check = exact.check
LIB = C.CDLL("./kernels.so")
LIB.launch.argtypes = [I, P, P, P, I, P]
LIB.exhaustive.argtypes = [P, P, P, I, I, P]


def save(path, data):
    raw = json.dumps(data, indent=2, sort_keys=True)
    # Keep short numeric arrays such as each NVML reading on one line.
    raw = re.sub(r"\[\s*([0-9]+),\s*([0-9]+),\s*([0-9]+)\s*\]", r"[\1, \2, \3]", raw)
    Path(path).write_text(raw + "\n")


class Meter:
    """NVML milliwatts and whole-device memory. Retain each sample."""

    def __init__(self):
        self.lib = C.CDLL("libnvidia-ml.so.1")
        self.handle = P()
        check(self.lib.nvmlInit_v2() == 0, "NVML init")
        check(self.lib.nvmlDeviceGetHandleByIndex_v2(0, C.byref(self.handle)) == 0, "NVML GPU")
        self.peak = 0
        self.trace = {}

    def sample(self):
        power = C.c_uint()
        memory = (C.c_ulonglong * 3)()
        check(self.lib.nvmlDeviceGetPowerUsage(self.handle, C.byref(power)) == 0, "power")
        check(self.lib.nvmlDeviceGetMemoryInfo(self.handle, C.byref(memory)) == 0, "memory")
        self.peak = max(self.peak, memory[2])
        check(self.peak < 6656 * 2**20, "VRAM limit")
        return clock(), power.value, memory[2]

    def energy(self, name, run, repeats, items):
        # Integrate board power while replaying synchronised groups.
        def group():
            for _ in range(repeats):
                run()
            cuda.synchronize()

        start = clock()
        while clock() - start < 1_100_000_000:
            group()
        samples = [self.sample()]
        count = 0
        while samples[-1][0] - samples[0][0] < 1_500_000_000:
            group()
            count += repeats
            if clock() - samples[-1][0] >= 20_000_000:
                samples.append(self.sample())
        start = samples[0][0]
        self.trace[name] = [[t - start, p, m] for t, p, m in samples]
        joules = (
            sum((b[0] - a[0]) * (a[1] + b[1]) for a, b in itertools.pairwise(samples)) / 2e12
        )
        seconds = (samples[-1][0] - start) / 1e9
        return {
            "replays": count,
            "joules": joules,
            "watts": joules / seconds,
            "seconds": seconds,
            "per_J": count * items / joules,
        }


def launch(mode, x, y, n, routes=None):
    check(n % 256 == 0 and x.is_contiguous() and y.is_contiguous(), "layout")
    check(
        LIB.launch(
            mode,
            x.data_ptr(),
            y.data_ptr(),
            routes.data_ptr() if routes is not None else None,
            n,
            cuda.current_stream().cuda_stream,
        )
        == 0,
        "launch",
    )


def graph(fn, copies=1):
    for _ in range(8):
        fn()
    g = cuda.CUDAGraph()
    with cuda.graph(g, stream=cuda.current_stream()):
        for _ in range(copies):
            fn()
    for _ in range(10):
        g.replay()
    cuda.synchronize()
    return g


def assembly():
    resources = (R / "resources.txt").read_text()
    sass = (R / "sass.txt").read_text()
    report = (R / "ptxas.txt").read_text()
    check("arch = sm_86" in sass and not re.search(r"\b(?:LDL|STL)\b", sass), "SASS")
    frames = re.findall(
        r"(\d+) bytes stack frame, (\d+) bytes spill stores, (\d+) bytes spill loads", report
    )
    check(len(frames) >= 12 and all(t == ("0", "0", "0") for t in frames), "spills")
    kernels = {}
    for symbol, reg, stack, local in re.findall(
        r"Function (\S+):\s+REG:(\d+) STACK:(\d+) SHARED:\d+ LOCAL:(\d+)", resources
    ):
        check(stack == local == "0", "local")
        body = sass.split("Function : " + symbol + "\n")[1].split("Function :")[0]
        kernels[symbol] = {"registers": int(reg), "lop3": body.count("LOP3.LUT")}
    check(len(kernels) == 12 and kernels["_Z12count_planesILb1EEvPKjPji"]["lop3"] == 5, "count")
    return {"kernels": kernels, "spill_bytes": 0, "local_bytes": 0, "stack_bytes": 0}


def exhaustive(table, two):
    rng = np.random.default_rng(43)
    fs = np.array(sorted(table) if two else range(65536), dtype=np.uint32)
    if two:
        codes = [table[f] for f in fs.tolist()]
        cuts = np.array([v[0] for v in codes])
        ops = np.array([v[1:] for v in codes], dtype=np.uint32)
    else:
        cuts = np.tile([2, 1, 0, 3], (len(fs), 1))
        ops = np.stack((fs & 255, fs >> 8), axis=1)
    # First word covers all 16 states twice. Other words are random.
    words = rng.integers(0, 2**32, (len(fs), 32, 4), dtype=np.uint32)
    words[:, 0] = np.array(exact.X, dtype=np.uint32) * 65537
    ref = np.zeros(words.shape[:2], dtype=np.uint32)
    for bit in range(32):
        index = sum(((words[:, :, k] >> bit) & 1) << k for k in range(4))
        ref |= ((fs[:, None] >> index) & 1) << bit
    x = torch.from_numpy(np.take_along_axis(words, cuts[:, None, :], axis=2)).cuda()
    code = torch.from_numpy(ops).cuda()
    y = torch.empty_like(x[:, :, 0], memory_format=torch.contiguous_format)
    check(
        LIB.exhaustive(
            x.data_ptr(),
            code.data_ptr(),
            y.data_ptr(),
            int(two),
            len(fs),
            cuda.current_stream().cuda_stream,
        )
        == 0,
        "tables",
    )
    np.testing.assert_array_equal(y.cpu().numpy(), ref)
    return len(fs)


def micro(meter, power):
    n = 1 << power
    x = np.random.default_rng(power).integers(0, 2, (4, n), dtype=np.uint8)
    x[:, :32] = (np.arange(32) >> np.arange(4)[:, None]) & 1
    ref = x.sum(axis=0, dtype=np.uint8)
    planes = np.packbits(x, axis=1, bitorder="little").view(np.uint32)
    results = {}
    for mode, name in enumerate(["five", "adder", "uint8", "fp16"]):
        a = torch.from_numpy(planes if mode < 2 else x).cuda()
        if mode == 3:
            a = a.half()
        b = torch.empty((3, n // 32) if mode < 2 else (n,), device="cuda", dtype=a.dtype)

        def execute(mode=mode, a=a, b=b):
            launch(mode, a, b, a.shape[1])

        execute()
        out = b.cpu().numpy()
        if mode < 2:
            hi, mid, lo = np.unpackbits(out.view(np.uint8), axis=1, bitorder="little")
            out = hi * 4 + mid * 2 + lo
        np.testing.assert_array_equal(out, ref)
        g = graph(execute, 32)
        energy = meter.energy(f"{power}/{name}", g.replay, 16, n * 32 / 1e9)
        times = []
        start, end = cuda.Event(enable_timing=True), cuda.Event(enable_timing=True)
        for _ in range(31):
            start.record()
            for _ in range(8):
                g.replay()
            end.record()
            end.synchronize()
            times.append(start.elapsed_time(end) * 1000 / 256)
        us = median(times)
        results[name] = {
            "us": us,
            "event_us": times,
            "Gcounts_s": n / us / 1000,
            "Gcounts_J": energy["per_J"],
            "energy": energy,
            "speedup_of_five": us / results.get("five", {"us": us})["us"],
        }
        del g
    print(power, [(k, round(v["us"], 3)) for k, v in results.items()], flush=True)
    return results


NAMES = [
    "pytorch_fp16_linear",
    "pytorch_fp32_linear",
    "loom13_unpack_per_layer",
    "persistent_lop3_d1",
    "persistent_lop3_d2_L2_4",
    "persistent_lop3_d3_shannon",
    "shannon_same_as_d2",
]


def network(mode, images, routes):
    # Keep all graph inputs, outputs and intermediate buffers alive.
    src = torch.from_numpy(images).cuda()
    if mode < 2:
        if mode == 0:
            src = src.half()
        weights = [
            torch.randn((b, a), device="cuda", dtype=src.dtype) / a**0.5
            for a, b in [(784, 1024), (1024, 1024), (1024, 1024), (1024, 10)]
        ]
        tmp = [torch.empty((w.shape[0], 1024), device="cuda", dtype=src.dtype) for w in weights]

        def run():
            x = src
            for i, w in enumerate(weights):
                x = torch.mm(w, x, out=tmp[i])
                if i < 3:
                    x.relu_()
            torch.argmax(x, dim=0, out=pred)
    else:
        routing = [torch.from_numpy(r).cuda() for r in routes]
        packed = [
            torch.empty((k, 32), device="cuda", dtype=torch.uint32)
            for k in [784, 1024, 1024, 1024]
        ]
        scratch = torch.empty((1024, 1024), device="cuda")
        score = torch.empty((10, 1024), device="cuda", dtype=torch.int32)
        op = max(mode + 3, 6)

        def run():
            launch(4, src, packed[0], src.numel())
            for i, r in enumerate(routing):
                out = packed[i + 1]
                launch(op, packed[i], out, out.numel(), r)
                if mode == 2 and i < 2:
                    launch(5, out, scratch, scratch.numel())
                    launch(4, scratch, out, scratch.numel())
            launch(10, packed[-1], score, score.numel())
            torch.argmax(score, dim=0, out=pred)

    pred = torch.empty(1024, device="cuda", dtype=torch.long)
    g = graph(run)
    if mode >= 2:
        x = (images > 0.5).astype(np.uint8)
        for i, r in enumerate(routes):
            a, b, c, d = x[r.T]
            if op == 6:
                x = ((a + b + c) >= 2).astype(np.uint8)
            elif op == 8:
                x = ((a + b + c + d) >> 1) & 1
            else:
                x = (a & b) ^ (c & d)
            ref = np.packbits(x, axis=1, bitorder="little").view(np.uint32)
            np.testing.assert_array_equal(packed[i + 1].cpu().numpy(), ref)
        expected = x[np.arange(1040) % 1024].reshape(10, 104, 1024).sum(1)
        np.testing.assert_array_equal(score.cpu().numpy(), expected)
        np.testing.assert_array_equal(pred.cpu().numpy(), expected.argmax(0))
    else:
        check(bool(torch.isfinite(tmp[-1]).all()), "linear")
    return g, run


def pipeline(meter, images):
    rng = np.random.default_rng(17)
    routes = [
        np.array([rng.choice(k, 4, replace=False) for _ in range(1024)], dtype=np.int32)
        for k in (784, 1024, 1024)
    ]
    nets = [network(i, images, routes) for i in range(len(NAMES))]
    times = {k: [] for k in NAMES}
    for _ in range(11):
        for i in rng.permutation(len(nets)):
            replay = nets[i][0].replay
            for _ in range(50):
                replay()
            cuda.synchronize()
            start = clock()
            for _ in range(101):
                replay()
                cuda.synchronize()
            times[NAMES[i]].append((clock() - start) / 101000)
    result = {}
    for name, (g, _) in zip(NAMES, nets):
        energy = meter.energy(name, g.replay, 64, 1024)
        result[name] = {
            "us": median(times[name]),
            "wall_us": times[name],
            "imgs_J": energy["per_J"],
            "energy": energy,
        }
        print(name, result[name]["us"], result[name]["imgs_J"], flush=True)
    fp16, fp32, bridge, d1, d2, d3, control = [result[k]["us"] for k in NAMES]
    passed = max(d1, d2) < min(fp32, bridge) and d2 < d3
    return {
        "status": "PASS" if passed else "FAIL",
        "paths": result,
        "d2_faster_same_function": d2 < control,
        "both_beat_fp16": max(d1, d2) < fp16,
    }


def run(meter):
    from quality import dataset

    data, hashes = dataset(Path(sys.argv[1]))
    table = exact.circuits()
    k1 = assembly()
    k1.update(L2=exhaustive(table, True), L3=exhaustive(table, False), words_per_function=32)
    print("Truth tables passed", flush=True)
    k2 = {p: micro(meter, p) for p in range(20, 25)}
    k2pass = all(
        row[k]["speedup_of_five"] > 1 for row in k2.values() for k in ("adder", "uint8", "fp16")
    )
    images = np.ascontiguousarray(data[2][:1024].T, dtype=np.float32) / 255
    k3 = pipeline(meter, images)
    k1.update(
        status="PASS",
        mismatches=0,
        pop_states=16,
        pop_counts=sum(1 << p for p in k2),
        hidden_words_checked=5 * 3 * 1024 * 32,
        scores_checked=5 * 1024 * 10,
    )
    k4 = evaluate(data, table, meter)
    return {
        "K1": k1,
        "K2": {"status": "PASS" if k2pass else "FAIL", "sizes": k2},
        "K3": k3,
        "K4": k4,
        "dataset_sha256": hashes,
        "WEIGHTS": 0,
    }


if __name__ == "__main__":
    check(os.environ.get("ALETHEIA_RESOURCE_GUARD_ACTIVE") == "1", "host guard required")
    check(cuda.device_count() == 1 and cuda.get_device_capability() == (8, 6), "single sm_86")
    torch.set_num_threads(1)
    torch.manual_seed(17)
    torch.set_float32_matmul_precision("highest")
    cuda.set_per_process_memory_fraction(0.64)
    meter = Meter()
    meter.sample()
    with torch.inference_mode(), cuda.stream(cuda.Stream()):
        outcome = run(meter)
    cuda.synchronize()
    gc.collect()
    cuda.empty_cache()
    meter.sample()
    check(cuda.memory_allocated() == 0, "allocated on exit")
    outcome.update(
        device=cuda.get_device_name(),
        torch=torch.__version__,
        numpy=np.__version__,
        torch_cuda=torch.version.cuda,
        allocated_exit=cuda.memory_allocated(),
        peak_allocated=cuda.max_memory_allocated(),
        peak_reserved=cuda.max_memory_reserved(),
        peak_nvml_sampled=meter.peak,
        guard=True,
        library_sha256=hashlib.sha256(Path("kernels.so").read_bytes()).hexdigest(),
    )
    save(R / "nvml.json", {"columns": ["ns", "mW", "used_bytes"], "traces": meter.trace})
    save("STAGE1_VERDICT.json", outcome)
    print({k: outcome[k]["status"] for k in ("K1", "K2", "K3", "K4")})

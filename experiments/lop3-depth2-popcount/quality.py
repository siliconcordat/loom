"""Train binary features and a ridge classifier on the offline IDX files."""

import gzip
import hashlib
import itertools

import numpy as np
import torch

from verify_lop3_depth2_exact import check


def dataset(root):
    arrays, hashes = [], {}
    for split, n in [("train", 60000), ("t10k", 10000)]:
        for part, offset in [("images-idx3", 16), ("labels-idx1", 8)]:
            path = root / f"{split}-{part}-ubyte.gz"
            raw = path.read_bytes()
            hashes[path.name] = hashlib.sha256(raw).hexdigest()
            values = np.frombuffer(gzip.decompress(raw), dtype=np.uint8, offset=offset).copy()
            arrays.append(values.reshape(n, 784) if offset == 16 else values.reshape(n))
    return arrays, hashes


def nearest(table):
    # Visit masks by weight, then in fixed order to break ties.
    proj = np.full(65536, -1, dtype=np.int32)
    fs = np.array(sorted(table))
    for weight in range(3):
        for bits in itertools.combinations(range(16), weight):
            dst = fs ^ sum(1 << i for i in bits)
            empty = proj[dst] < 0
            proj[dst[empty]] = fs[empty]
    check(proj.min() >= 0, "projection")
    return torch.from_numpy(proj).cuda()


def learn(codes, labels, target, size):
    # A table marks codes that occur more often in the chosen class
    # than among the other nine (the train set is balanced).
    hits = (labels[None, :] == target[:, None]).int() * 10 - 1
    totals = torch.zeros((len(target), size), device="cuda", dtype=torch.int32)
    totals.scatter_add_(1, codes[:, :60000], hits)
    return (
        ((totals > 0).int() << torch.arange(size, device="cuda", dtype=torch.int32))
        .sum(1)
        .int()
    )


def features(images, labels, proj, rng, meter):
    widths = [1536, 768, 768]
    banks = [torch.empty((70000, w), device="cuda") for w in widths]
    projected = 0
    for i in range(0, 1536, 64):
        pixels = np.array([rng.choice(784, 4, replace=False) for _ in range(64)])
        threshold = torch.from_numpy(rng.integers(32, 224, (64, 1), dtype=np.uint8)).cuda()
        target = torch.arange(i, i + 64, device="cuda") % 10
        code = sum(
            (images[torch.from_numpy(p).cuda()] >= threshold).long() << k
            for k, p in enumerate(pixels.T)
        )
        three = code & 7
        one = learn(three, labels, target, 8)
        banks[0][:, i : i + 64] = ((one[:, None] >> three) & 1).T
        if i < 768:
            full = learn(code, labels, target, 16)
            two = proj[full.long()]
            projected += int((two != full).sum())
            for bank, truth in zip(banks[1:], (two, full)):
                bank[:, i : i + 64] = ((truth[:, None] >> code) & 1).T
        meter.sample()
    return banks, projected


def classify(x, y, test):
    mean = x[:60000].mean(0)
    train = x[:60000] - mean
    gram = train.T @ train
    gram.diagonal().add_(100)
    weights = torch.linalg.solve(gram, train.T @ y)
    prediction = ((x[60000:] - mean) @ weights).argmax(1)
    return int((prediction == test).sum()) / len(test)


def evaluate(data, table, meter):
    train, labels, test, truth = data
    images = torch.from_numpy(np.concatenate((train, test)).T.copy()).cuda()
    labels = torch.from_numpy(labels).cuda().long()
    truth = torch.from_numpy(truth).cuda().long()
    y = torch.nn.functional.one_hot(labels, 10).float()
    proj = nearest(table)
    rows = {}
    for seed in (17, 29, 43):
        banks, changed = features(images, labels, proj, np.random.default_rng(seed), meter)
        same = [classify(x[:, :768], y, truth) for x in banks]
        budget = [classify(banks[0], y, truth), same[1], classify(banks[2][:, :512], y, truth)]
        meter.sample()
        rows[seed] = {"features_768": same, "instructions_1536": budget, "projected": changed}
        print(seed, rows[seed], flush=True)
        del banks
    means = {
        k: np.mean([r[k] for r in rows.values()], axis=0).tolist()
        for k in ("features_768", "instructions_1536")
    }
    return {"status": "PASS", "family": ["D1", "D2", "D3"], "means": means, "seeds": rows}

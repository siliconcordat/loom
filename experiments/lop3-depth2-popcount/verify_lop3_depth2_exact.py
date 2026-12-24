"""Integer truth tables. Bit i records the output on nibble i, x0 first."""

import hashlib
import itertools
import json
import random

X = (0xAAAA, 0xCCCC, 0xF0F0, 0xFF00)
CUTS = [(a, b, c, d) for a, b, c, d in itertools.permutations(range(4)) if a < b]
MASK = (1 << 32) - 1
POP = (0x17, 0x66, 0x96, 0x63, 0x10)


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def lut(a, b, c, imm, mask=65535):
    # PTX table index 4*a + 2*b + c at each bit position.
    return sum(
        (a if i & 4 else ~a) & (b if i & 2 else ~b) & (c if i & 1 else ~c) & mask
        for i in range(8)
        if imm >> i & 1
    )


def outputs(a, b, c):
    values = [0]
    for i in range(8):
        term = lut(a, b, c, 1 << i)
        values += [v | term for v in values]
    return values


def circuits():
    table = {}
    for cut in CUTS:
        a, b, c, d = (X[i] for i in cut)
        for j, t in enumerate(outputs(a, b, c)):
            for k, f in enumerate(outputs(t, c, d)):
                table.setdefault(f, (cut, j, k))
    return table


def cut_test(f):
    # For fixed c one bit t must identify the entire pair (y[d=0], y[d=1]).
    for a, b, c, d in CUTS:
        if all(
            len(
                {
                    (f >> i & 1, f >> (i | 1 << d) & 1)
                    for ab in range(4)
                    for i in [((ab & 1) << a) | ((ab >> 1) << b) | (s << c)]
                }
            )
            <= 2
            for s in (0, 1)
        ):
            return True
    return False


def verify_two(f, code):
    cut, j, k = code
    a, b, c, d = (X[i] for i in cut)
    check(lut(lut(a, b, c, j), c, d, k) == f, "two gates")


def shannon(f, mux=0xCA):
    a, b, c, d = X
    return lut(d, lut(c, b, a, f >> 8), lut(c, b, a, f & 255), mux)


def pop(words, ops=POP):
    a, b, c, d = words
    h = lut(b, c, d, ops[0], MASK)
    t = lut(b, c, d, ops[1], MASK)
    low = lut(a, b, t, ops[2], MASK)
    return (lut(a, h, low, ops[4], MASK), lut(a, h, low, ops[3], MASK), low)


def verify_pop(words, ops=POP):
    planes = pop(words, ops)
    for i in range(32):
        check(
            sum(x >> i & 1 for x in words)
            == sum((v >> i & 1) << (2 - j) for j, v in enumerate(planes)),
            "popcount",
        )


def reachable(pool, f):
    for triple in itertools.combinations(pool, 3):
        seen = {}
        for i in range(16):
            key = tuple(x >> i & 1 for x in triple)
            if seen.setdefault(key, f >> i & 1) != f >> i & 1:
                break
        else:
            return True
    return False


def lower_bound(single):
    # Four gates allow only one helper. Every output depends on four
    # inputs, so that helper must come first. Try every output order.
    for h in single:
        pool = X + (h,)
        pending = {0x8000, 0x7EE8, 0x6996}
        while pending:
            available = {f for f in pending if reachable(pool, f)}
            if not available:
                break
            pending -= available
            pool += tuple(sorted(available))
        check(pending, "four-gate solution")


def distance(f, family):
    return min((f ^ g).bit_count() for g in family)


def main():
    for imm in range(256):
        check(lut(0xF0, 0xCC, 0xAA, imm, 255) == imm, "PTX basis")
    table = circuits()
    single = {f for triple in itertools.combinations(X, 3) for f in outputs(*triple)}
    lower_bound(single)
    check(single <= table.keys(), "one gate inclusion")
    linear = [sum(((i & j).bit_count() & 1) << i for i in range(16)) for j in range(16)]
    bent = set()
    digest = hashlib.sha256()
    for f in range(65536):
        check((f in table) == cut_test(f), "membership")
        if f in table:
            verify_two(f, table[f])
            cut, j, k = table[f]
            digest.update(f.to_bytes(2, "little") + bytes((*cut, j, k)))
        check(shannon(f) == f, "Shannon")
        if all((f ^ l).bit_count() in (6, 10) for l in linear):
            bent.add(f)
    complete = sum(((i.bit_count() * (i.bit_count() - 1) // 2) & 1) << i for i in range(16))
    outside = {complete ^ l ^ bias for l in linear for bias in (0, 65535)}
    check(
        len(table) == 35192
        and len(bent) == 896
        and len(outside) == 32
        and bent - table.keys() == outside,
        "coverage",
    )
    tasks = {}
    for name, f in (
        ("threshold2", 0xFEE8),
        ("threshold3", 0xE880),
        ("K4", complete),
        ("pair_products_xor", (X[0] & X[1]) ^ (X[2] & X[3])),
    ):
        tasks[name] = [16 - distance(f, single), 16 - distance(f, table), 16]
    check(
        not single & bent
        and tasks["K4"] == [12, 14, 16]
        and tasks["threshold3"] == [13, 15, 16],
        "separation",
    )
    check(pop(X) == (0x8000, 0x7EE8, 0x6996), "nibbles")
    check((lut(*X[1:], POP[0]), lut(*X[1:], POP[1])) == (0x033F, 0x0FF0), "helpers")
    states = tuple(x | x << 16 for x in X)
    verify_pop(states)
    rng = random.Random(17)
    for _ in range(10000):
        verify_pop(tuple(rng.getrandbits(32) for _ in X))
    faults = 0
    for i in range(5):
        try:
            verify_pop(states, tuple(op ^ (255 if j == i else 0) for j, op in enumerate(POP)))
        except ValueError:
            faults += 1
    cut, j, k = table[0x6996]
    for action in (
        lambda: verify_two(0x6996, (cut, j, k ^ 255)),
        lambda: check(shannon(0x6996, 0xAC) == 0x6996, "selector"),
    ):
        try:
            action()
        except ValueError:
            faults += 1
    check(faults == 7, "fault escaped")
    print(
        json.dumps(
            {
                "L2": len(table),
                "requires_two": len(table) - len(single),
                "L3": 65536,
                "false_positive": 0,
                "false_negative": 0,
                "bent_inside": 864,
                "bent_outside_K4": len(outside),
                "bent_single": 0,
                "table_sha256": digest.hexdigest(),
                "min_popcount": 5,
                "states": 16,
                "vectors": 10000,
                "lanes": 32,
                "best_correct_of_16": tasks,
                "faults_caught": faults,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()

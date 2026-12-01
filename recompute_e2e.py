"""Recompute the end-to-end results of a finished scaling study without running the exes.

    python recompute_e2e.py experiments/scaling_count.yaml [--out results/scaling_count]
    python scaling_study.py experiments/scaling_count.yaml --plot-only [--out ...]

Every seed file (seeds/seed_N.json) keeps R^p, R^N and R^s of every transaction at every step
where the exes ran. This script sets R = R^p + R^N + R^s again for every transaction (the
current formula in subscriber_rta.analyse_e2e) and redoes everything that depends on R:

  - per step and queue policy: mean, max and R/T, the deadline check and its reasons;
  - per seed and policy: the first deadline miss (limits) and its reasons;
  - steps after a policy's new first miss lose that policy's R^s and R (as in a real run),
    and steps after the last policy's new miss keep only the utilizations, as a run would.

R^p, R^N, J' and R^s do not depend on the formula, so the result is the same as a new run,
as long as the new first misses come no later than the old ones (R can only grow here).
The seed files before the change are copied once to seeds_before_recompute/.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
from fractions import Fraction

import scaling_study as ss

UTIL_KEYS = ("seed", "x", "n_wgs", "network", "U_pub_max", "U_sub_max", "pub_util_ok", "sub_util_ok")


def recompute_seed(r: dict, d: Fraction) -> dict:
    pols = r.get("policies") or ["priority"]
    rows_at: dict[int, list[dict]] = {}
    for w in r["wgs"]:
        rows_at.setdefault(w["x"], []).append(w)
    new_lim = {}
    for p in pols:
        sf = ss.SUF[p]
        old_lim = r["limits"].get("deadline" + sf)
        lim, reason_at_lim = None, ""
        for step in r["steps"]:
            x = step["x"]
            rows = rows_at.get(x, [])
            if lim is not None and x > lim:              # this policy has missed before: no R^s, R
                for w in rows:
                    w["Rs" + sf] = w["R" + sf] = None
                for k in ("Rs{}_mean", "R{}_mean", "Rs{}_max", "R{}_max", "Rs{}_T_max", "R{}_T_max",
                          "deadline_ok{}"):
                    if k.format(sf) in step:
                        step[k.format(sf)] = None
                if "deadline_reason" + sf in step:
                    step["deadline_reason" + sf] = ""
                continue
            if step.get("deadline_ok" + sf) is None:     # policy not analysed at this step
                continue
            for w in rows:
                if None not in (w.get("Rp"), w.get("RN"), w.get("Rs" + sf)):
                    w["R" + sf] = ss._f(Fraction(str(w["Rp"])) + Fraction(str(w["RN"])) + Fraction(str(w["Rs" + sf])))
            reasons = {s for s in step.get("deadline_reason" + sf, "").split(", ") if s and s != "end-to-end"}
            if any(w.get("R" + sf) is not None and Fraction(str(w["R" + sf])) > d * Fraction(str(w["T"]))
                   for w in rows):
                reasons.add("end-to-end")
            vals = [w["R" + sf] for w in rows if w.get("R" + sf) is not None]
            ratios = [w["R" + sf] / w["T"] for w in rows if w.get("R" + sf) is not None]
            step["R" + sf + "_mean"] = ss._f(statistics.fmean(vals)) if vals else None
            step["R" + sf + "_max"] = ss._f(max(vals)) if vals else None
            step["R" + sf + "_T_max"] = ss._f(max(ratios), 4) if ratios else None
            step["deadline_ok" + sf] = int(not reasons)
            step["deadline_reason" + sf] = ", ".join(sorted(reasons))
            if reasons and lim is None:
                lim, reason_at_lim = x, ", ".join(sorted(reasons))
        if old_lim is not None and lim is not None and lim > old_lim:
            raise SystemExit(f"seed {r['seed']}, {p}: new first miss at {lim} after the old one ({old_lim}); "
                             "the exes would have to run again")
        r["limits"]["deadline" + sf] = lim
        r["deadline_reason" + sf] = reason_at_lim
        new_lim[p] = lim
    if all(v is not None for v in new_lim.values()):
        last_net = max(new_lim.values())               # after this step, a run computes utilizations only
        for i, step in enumerate(r["steps"]):
            if step["x"] > last_net and step.get("network"):
                r["steps"][i] = {**{k: step[k] for k in UTIL_KEYS if k in step}, "network": 0}
        r["wgs"] = [w for w in r["wgs"] if w["x"] <= last_net]
    return r


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec")
    ap.add_argument("--out", help="results folder (default results/<name>)")
    args = ap.parse_args(argv)
    sp = ss.load_spec(args.spec)
    out = os.path.abspath(args.out or os.path.join("results", sp["name"]))
    seeds = os.path.join(out, "seeds")
    backup = os.path.join(out, "seeds_before_recompute")
    if not os.path.isdir(backup):
        shutil.copytree(seeds, backup)
    d = Fraction(str(sp.get("deadline_factor", 1)))
    n = 0
    for name in sorted(os.listdir(seeds)):
        if not (name.startswith("seed_") and name.endswith(".json")):
            continue
        path = os.path.join(seeds, name)
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
        if not r.get("wgs"):
            raise SystemExit(f"{name}: no per-transaction rows (wgs); cannot recompute")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(recompute_seed(r, d), f)
        n += 1
    print(f"recomputed {n} seeds in {seeds} (originals in {backup})")
    print(f"now: python scaling_study.py {args.spec} --plot-only --out {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

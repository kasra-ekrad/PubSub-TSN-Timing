"""Packing study: one publisher, the same variables packed into WriterGroups in three ways.

    python packing_study.py experiments/packing.yaml [--out results/packing] [--plot-only]

Publisher analysis only (publisher_rta.analyse_system): no network, no subscriber, no exes.

Per seed: a stream of variables, each with a required period drawn from the spec's
`periods`, and one draw of the publisher's WCET costs from the scenario's ranges
(wcet.publisher): collect (psi, once per data type), DSW, WG and transport. The costs are the
same for every packing of the seed, so only the packing differs. For every N in `variables`,
the first N variables of the stream are packed as
    one           one WG with all N variables, at the shortest required period of the N
    per_period    one WG per required period, holding the variables of that period
    per_variable  one WG per variable, at its own period
One DSM per WG. Priorities are rate monotonic: shorter period first, then smaller WG id.

Per (seed, N, packing): utilization, every WG's R^p, and whether every WG meets R^p <= T.
An overloaded packing (utilization >= 1) has no finite R^p; once a packing is overloaded for a
seed, it stays overloaded for every larger N (each step only adds work) and is not analysed again.

Writes into --out (default results/<name>):
    packing_results.csv          one row per (seed, N, packing)
    packing_schedulability.pdf   Figure 1: schedulability ratio (%) of each packing against N
    packing_worst_R.pdf          Figure 2: worst R^p over the seeds (and WGs) of each packing
                                 against N; a line ends where a seed has no finite R^p
"""
from __future__ import annotations

import argparse
import csv
import os
import random
from fractions import Fraction

import yaml

import generate_system as gen
import plot_style as ps
import uadp
from plot_style import plt
from publisher_rta import analyse_system
from system import _parse_system

PACKINGS = ("one", "per_period", "per_variable")
NAME = {"one": "One WriterGroup", "per_period": "One WriterGroup per period",
        "per_variable": "One WriterGroup per variable"}
COLOR = {"one": ps.SLOT[0], "per_period": ps.SLOT[2], "per_variable": ps.SLOT[1]}
DASH = {"one": (0, (4, 2)), "per_period": (0, (1.5, 1.5)), "per_variable": (0, (6, 2, 1, 2))}
MARK = {"one": "x", "per_period": "+", "per_variable": "1"}
MARK_COLOR = "#919191"                                   # light gray data points


def _F(x) -> Fraction:
    return Fraction(str(x))


# ------------------------------------------------------------------ spec, draws

def load_spec(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        sp = yaml.safe_load(f)
    for key in ("name", "scenario", "seeds", "periods", "variables"):
        if key not in sp:
            raise SystemExit(f"{path}: missing '{key}'")
    sp["_scenario"] = gen.load_scenario(os.path.join(os.path.dirname(os.path.abspath(path)), sp["scenario"]))
    sp.setdefault("type", "Float")
    sp.setdefault("packings", list(PACKINGS))
    bad = [p for p in sp["packings"] if p not in PACKINGS]
    if bad:
        raise SystemExit(f"{path}: unknown packing(s) {bad}; use {list(PACKINGS)}")
    return sp


def n_values(sp: dict) -> list[int]:
    v = sp["variables"]
    if isinstance(v, list):
        return [int(x) for x in v]
    ns = list(range(int(v["from"]), int(v["to"]) + 1, int(v.get("step", 1))))
    return ns if ns[-1] == int(v["to"]) else ns + [int(v["to"])]          # the last value always


def seed_list(sp: dict) -> list[int]:
    s = sp["seeds"]
    return list(range(int(s[0]), int(s[1]) + 1)) if len(s) == 2 else [int(x) for x in s]


def draw(sp: dict, seed: int, n_max: int) -> dict:
    """The variables' periods and the publisher's WCET costs of one seed."""
    rng = random.Random(seed)
    w = sp["_scenario"]["wcet"]["publisher"]
    scale = float(sp["_scenario"].get("wcet_scale", 1.0))
    typ = sp["type"]
    psi = gen.type_costs(random.Random(f"{seed}:types"), w["collect"], [typ], "publisher.collect")[typ]
    cost = {"psi": psi * scale,
            "dsw": (gen._frange(rng, w["dsw"]["base"]) * scale, gen._frange(rng, w["dsw"]["per_field"]) * scale),
            "wg": (gen._frange(rng, w["wg"]["base"]) * scale, gen._frange(rng, w["wg"]["per_dsm"]) * scale),
            "tr": (gen._frange(rng, w["transport"]["base"]) * scale,
                   gen._frange(rng, w["transport"]["per_byte"]) * scale)}
    periods = [int(rng.choice(sp["periods"])) for _ in range(n_max)]
    return {"seed": seed, "periods": periods, "cost": cost}


# ------------------------------------------------------------------ packings

def groups(periods: list[int], packing: str) -> list[tuple[int, int]]:
    """(period, number of variables) of every WG of a packing of these variables."""
    if packing == "one":
        return [(min(periods), len(periods))]
    if packing == "per_period":
        return [(T, periods.count(T)) for T in sorted(set(periods))]
    return [(T, 1) for T in periods]


def system_dict(sp: dict, dr: dict, N: int, packing: str) -> dict:
    net = sp["_scenario"].get("network", {})
    pid, ph = net.get("publisher_id_type", "UInt16"), bool(net.get("payload_header", False))
    vlan = net.get("vlan_tag", True)
    c, typ = dr["cost"], sp["type"]
    gs = groups(dr["periods"][:N], packing)
    order = sorted(range(len(gs)), key=lambda i: (gs[i][0], i))           # rate monotonic, then id
    rho = {i: len(gs) - r for r, i in enumerate(order)}
    wgs = []
    for i, (T, v) in enumerate(gs):
        types = [typ] * v
        nm = uadp.nm_size(types, 1, pid, ph)
        uadp.frame_size(nm, vlan)                                         # raises above the MTU
        wgs.append({"n": i + 1, "writer_group_id": i + 1, "T": T, "rho": rho[i], "types": types,
                    "psi": [gen._us(c["psi"])] * v,
                    "phi": [gen._us(c["dsw"][0] + c["dsw"][1] * v)],
                    "C3": gen._us(c["wg"][0] + c["wg"][1] * 1),
                    "C4": gen._us(c["tr"][0] + c["tr"][1] * nm)})
    return {"name": sp["name"], "publishers": [{"p": 1, "writer_groups": wgs}]}


def analyse(sp: dict, dr: dict, N: int, packing: str) -> dict:
    d = system_dict(sp, dr, N, packing)
    system = _parse_system(d, sp["name"])
    res = analyse_system(system)[1]
    U = sum((r.W / r.T for r in res), Fraction(0))
    Rs = [r.R for r in res]
    fin = None not in Rs
    short = min(res, key=lambda r: (r.T, r.writer_group_id))
    return {"n_wgs": len(res), "U": round(float(U), 4),
            "R_max": round(float(max(Rs)), 3) if fin else None,
            "R_T_max": round(float(max(r.R / r.T for r in res)), 4) if fin else None,
            "R_shortest": None if short.R is None else round(float(short.R), 3),
            "T_shortest": short.T,
            "schedulable": int(all(r.status == "ok" for r in res)),
            "status": "ok" if all(r.status == "ok" for r in res) else
                      ("overload" if any(r.status == "overload" for r in res) else "deadline_miss")}


def run(sp: dict) -> list[dict]:
    Ns = n_values(sp)
    rows = []
    for seed in seed_list(sp):
        dr = draw(sp, seed, max(Ns))
        stopped = {p: None for p in sp["packings"]}       # status after the first miss
        for N in Ns:
            for p in sp["packings"]:
                if stopped[p] == "overload":
                    r = {"n_wgs": None, "U": None, "R_max": None, "R_T_max": None, "R_shortest": None,
                         "T_shortest": None, "schedulable": 0, "status": "overload"}
                else:
                    r = analyse(sp, dr, N, p)
                    if r["status"] == "overload":
                        stopped[p] = "overload"
                rows.append({"seed": seed, "N": N, "packing": p, **r})
    return rows


# ------------------------------------------------------------------ output

def write_csv(rows: list[dict], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def read_csv(path: str) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            for k in ("seed", "N", "schedulable"):
                r[k] = int(r[k])
            for k in ("U", "R_max", "R_T_max", "R_shortest"):
                r[k] = float(r[k]) if r[k] not in ("", None) else None
            out.append(r)
    return out


def _mesh(ax, dx, dy):
    from matplotlib.ticker import AutoMinorLocator
    ax.xaxis.set_minor_locator(AutoMinorLocator(dx))
    ax.yaxis.set_minor_locator(AutoMinorLocator(dy))
    ax.grid(True, which="both", axis="both", color="#dddddd", linewidth=0.5)
    ax.set_axisbelow(True)
    ax.tick_params(which="minor", length=0)


def _line(ax, xs, ys, p, n_marks=25):
    every = max(1, len(xs) // n_marks)
    ax.plot(xs, ys, color=COLOR[p], linewidth=1.0, linestyle=DASH[p], marker=MARK[p], markersize=3,
            markeredgewidth=0.5, markeredgecolor=MARK_COLOR, markerfacecolor=MARK_COLOR, markevery=every,
            label=NAME[p])


def schedulability_plot(sp: dict, rows: list[dict], path: str) -> str:
    """Figure 1: share of the seeds in which every WG of the packing meets R^p <= T."""
    Ns = sorted({r["N"] for r in rows})
    fig, ax = plt.subplots(figsize=(3.5, 2.3))
    for p in sp["packings"]:
        ys = []
        for N in Ns:
            rs = [r for r in rows if r["N"] == N and r["packing"] == p]
            ys.append(100 * sum(r["schedulable"] for r in rs) / len(rs))
        _line(ax, Ns, ys, p)
    ax.set_ylim(0, 104)
    ax.set_xlim(0, max(Ns))
    _mesh(ax, 2, 4)
    ax.set_xlabel("Number of variables")
    ax.set_ylabel("Schedulability ratio (%)")
    ax.legend(loc="center", bbox_to_anchor=(0.55, 0.45), fontsize=6.5, handlelength=2.8, frameon=True,
              facecolor="white", edgecolor="none", framealpha=1)
    return ps.save(fig, path)


def worst_r_plot(sp: dict, rows: list[dict], path: str) -> str:
    """Figure 2: worst R^p over the seeds (largest R^p of any WG) of each packing against N.
    A line ends at the first N where a seed of that packing is overloaded (no finite R^p)."""
    Ns = sorted({r["N"] for r in rows})
    fig, ax = plt.subplots(figsize=(3.5, 2.3))
    for p in sp["packings"]:
        xs, ys = [], []
        for N in Ns:
            rs = [r for r in rows if r["N"] == N and r["packing"] == p]
            if any(r["R_max"] is None for r in rs):
                break
            xs.append(N)
            ys.append(max(r["R_max"] for r in rs))
        if xs:
            _line(ax, xs, ys, p)
    ax.set_ylim(0, None)
    ax.set_xlim(0, max(Ns))
    _mesh(ax, 2, 2)
    ax.set_xlabel("Number of variables")
    ax.set_ylabel("Worst response time $R^p$ (µs)")
    ax.legend(loc="upper right", fontsize=6.5, handlelength=2.8, frameon=True, facecolor="white",
              edgecolor="none", framealpha=1)
    return ps.save(fig, path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec")
    ap.add_argument("--out", help="output folder (default results/<name>)")
    ap.add_argument("--plot-only", action="store_true", help="redraw from packing_results.csv")
    args = ap.parse_args(argv)
    sp = load_spec(args.spec)
    out = os.path.abspath(args.out or os.path.join("results", sp["name"]))
    os.makedirs(out, exist_ok=True)
    ps.paper()
    csv_path = os.path.join(out, "packing_results.csv")
    if args.plot_only:
        rows = read_csv(csv_path)
    else:
        rows = run(sp)
        write_csv(rows, csv_path)
        print(f"wrote {csv_path}")
        rows = read_csv(csv_path)
    for f in (schedulability_plot(sp, rows, os.path.join(out, "packing_schedulability.pdf")),
              worst_r_plot(sp, rows, os.path.join(out, "packing_worst_R.pdf"))):
        print(f"wrote {f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

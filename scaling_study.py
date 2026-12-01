"""Scaling study on one fixed topology, over many seeds (automated).

    python scaling_study.py experiments/scaling_data.yaml    [--seeds 1 5] [--jobs 4] [--resume]
    python scaling_study.py experiments/scaling_count.yaml   [--tools-dir .] [--runner ...]
    python scaling_study.py experiments/scaling_count.yaml --plot-only

Two modes (`mode:` in the spec):

  data   Every seed draws a system on the topology (WGs per publisher, periods, data types and
         WCETs from the scenario's ranges; every WG goes to one of the subscribers, in turn).
         Then every WG of every publisher gets one more variable per step, from
         `start_variables` until the NetworkMessage of a WG no longer fits the MTU.
         x = variables per WG.
  count  Transactions (WGs) with the same data are added one at a time, round robin over
         the publishers (WG 1 on publisher 1, WG 2 on publisher 2, ...) and in turn over the
         subscribers. Periods and WCETs are drawn per WG from the scenario's ranges.
         x = number of transactions.

At every step: the utilization of every publisher and subscriber (sum W/T), the publisher
response times, and, through run_all.py and the exes, R^N, R^s and the end-to-end R of every
transaction. `subscriber_policies: [priority, fifo]` in the spec analyses the subscribers with
both queue policies on the same systems (R^s and R per policy, columns with suffix _fifo; the
network results are shared); the default is the priority queue only.
Three limits are tracked per seed (the deadline once per policy), each at the first step it
is crossed:
    pub_util   a publisher with sum W/T >= max_cpu_utilization
    sub_util   a subscriber with sum W'/T >= max_cpu_utilization
    deadline   a transaction misses its deadline: R^p > T, the AVB analysis reports a miss,
               J' > T, R^s > T, or the end-to-end R > deadline_factor * T
After the first deadline miss (of every policy) the exes are no longer run (no later step can
be schedulable);
only the utilizations are computed, until both utilization limits are crossed or the last
step is reached. The response times of every transaction are kept for every step up to and
including the first deadline miss. All WGs are AVB; no ST, no best-effort traffic.

Writes into results/<name>/:
    seeds/seed_<n>.json          everything of one seed (used by --resume and --plot-only)
    logs/                        run_all.py output per step
    <name>_limits.csv            one row per seed: where each limit is crossed
    <name>_steps.csv             one row per seed and step: max utilizations, response times
    <name>_wgs.csv               one row per seed, step and transaction: W, W', R^p, R^N, J', R^s, R
    <name>_nodes.csv             one row per seed, step and node: utilization
    <name>_survival.pdf          success rate: share of systems that pass each check, against x
    <name>_utilization.pdf       utilization (%) of the busiest publisher and subscriber
    <name>_response.pdf          R^p, R^N and R^s averaged over the transactions of each system
    <name>_e2e.pdf               end-to-end R averaged over the transactions of each system
    <name>_limits.pdf            (data mode) utilizations at the last step where every check passes
    <name>_size.pdf              (data mode) the limit against the number of WGs in the system
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import copy
import csv
import json
import os
import random
import shutil
import statistics
import sys
from dataclasses import replace
from fractions import Fraction

import yaml

import generate_system as gen
import link_report
import plot_style as ps
import run_all
import uadp
from network_results import apply_network_results
from plot_style import plt
from publisher_rta import analyse_system
from run_sweep import seed_list
from subscriber_rta import analyse_all
from system import ConfigError, _parse_system

LIMITS = ("pub_util", "sub_util", "deadline")          # with the priority queue
SUF = {"priority": "", "fifo": "_fifo"}                 # column suffix per subscriber queue policy
QUEUE_NAME = {"priority": "priority queue", "fifo": "FIFO queue"}
LIMIT_NAME = {"pub_util": "Every publisher: utilization < 1",
              "sub_util": "Every subscriber: utilization < 1",
              "deadline": "Every transaction: deadline met ($R^p$, $R^s$, $R \\leq T$)",
              "all": "All three checks"}


def policies(sp: dict) -> list[str]:
    """Subscriber queue policies analysed (`subscriber_policies` in the spec; default: priority)."""
    ps_ = list(sp.get("subscriber_policies") or ["priority"])
    bad = [p for p in ps_ if p not in SUF]
    if bad:
        raise SystemExit(f"subscriber_policies: unknown {bad}; use priority and/or fifo")
    return ps_


def policy_keys(p: str) -> tuple[str, str, str]:
    """The three limits of a system whose subscribers use queue policy p."""
    return ("pub_util", "sub_util", "deadline" + SUF[p])


def limit_keys(sp: dict) -> tuple[str, ...]:
    return ("pub_util", "sub_util") + tuple("deadline" + SUF[p] for p in policies(sp))
V_CAP = 2000          # longest list of variable types drawn per WG (data mode)


# ------------------------------------------------------------------ spec

def load_spec(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        sp = yaml.safe_load(f)
    for key in ("name", "mode", "scenario", "seeds", "topology"):
        if key not in sp:
            raise SystemExit(f"{path}: missing '{key}'")
    if sp["mode"] not in ("data", "count"):
        raise SystemExit(f"{path}: mode must be 'data' or 'count'")
    sc = gen.load_scenario(os.path.join(os.path.dirname(os.path.abspath(path)), sp["scenario"]))
    sc["topology"] = sp["topology"]
    sc["traffic"] = {**sc.get("traffic", {}), "st_share": 0}
    sc["best_effort"] = {"flows": 0}
    for key in ("wgs_per_publisher", "dsms_per_wg", "periods", "period_weights", "types"):
        if key in sp:
            sc[key] = sp[key]
    sp["_scenario"] = sc
    return sp


# ------------------------------------------------------------------ drawing

def _coef(rng, spec: dict, slope_key: str | None) -> tuple[float, float]:
    return gen._frange(rng, spec["base"]), (gen._frange(rng, spec[slope_key]) if slope_key else 0.0)


def _cost(c: tuple[float, float], size: float) -> float:
    return gen._us(c[0] + c[1] * size)


def _draw_wg(rng, sc: dict, wgid: int, p: int, sub: int, types: list[str], delta: int) -> dict:
    """One WG with its period and the coefficients of all its WCETs (fixed for the seed)."""
    Wp, Ws = sc["wcet"]["publisher"], sc["wcet"]["subscriber"]
    periods, weights = sc["periods"], sc.get("period_weights")
    return {"id": wgid, "p": p, "sub": sub,
            "T": rng.choices(periods, weights=weights)[0] if weights else rng.choice(periods),
            "types": types, "delta": delta,
            "dsw": [_coef(rng, Wp["dsw"], "per_field") for _ in range(delta)],
            "wg": _coef(rng, Wp["wg"], "per_dsm"),
            "tr": _coef(rng, Wp["transport"], "per_byte"),
            "rec": _coef(rng, Ws["reception"], "per_byte"),
            "fil": _coef(rng, Ws["filter"], None),
            "dec": [_coef(rng, Ws["decode"], "per_field") for _ in range(delta)]}


def draw(sp: dict, seed: int) -> dict:
    """Everything random of one seed: the per-type costs and the WGs (data mode: the
    system; count mode: the stream of transactions, of which the first x are used)."""
    sc = sp["_scenario"]
    topo = gen.build_topology(sc, seed)
    P, S = len(topo.pub_nodes), len(topo.sub_nodes)
    trng = random.Random(f"{seed}:types")
    types = list(sc["types"])
    psi_pub = gen.type_costs(trng, sc["wcet"]["publisher"]["collect"], types, "publisher.collect")
    psi_sub = gen.type_costs(trng, sc["wcet"]["subscriber"]["dispatch"], types, "subscriber.dispatch")
    rng = random.Random(seed)
    wgs = []
    if sp["mode"] == "data":
        tw = list(sc["types"].values())
        for p in range(1, P + 1):
            for _ in range(gen._irange(rng, sc["wgs_per_publisher"], "wgs_per_publisher")):
                wgid = len(wgs) + 1
                delta = gen._irange(rng, sc["dsms_per_wg"], "dsms_per_wg")
                wgs.append(_draw_wg(rng, sc, wgid, p, (wgid - 1) % S, rng.choices(types, weights=tw, k=V_CAP),
                                    delta))
    else:
        w = sp["wg"]
        if w["type"] not in psi_pub:
            psi_pub[w["type"]] = gen.type_costs(random.Random(f"{seed}:types"),
                                                sc["wcet"]["publisher"]["collect"], [w["type"]], "collect")[w["type"]]
            psi_sub[w["type"]] = gen.type_costs(random.Random(f"{seed}:types"),
                                                sc["wcet"]["subscriber"]["dispatch"], [w["type"]], "dispatch")[w["type"]]
        for k in range(1, int(sp["max_wgs"]) + 1):
            wgs.append(_draw_wg(rng, sc, k, (k - 1) % P + 1, (k - 1) % S, [w["type"]] * int(w["v"]),
                                int(w.get("dsms", 1))))
    return {"seed": seed, "psi_pub": psi_pub, "psi_sub": psi_sub, "wgs": wgs, "topo": topo}


def _groups(v: int, delta: int) -> list[int]:
    d = min(delta, v)
    return [v // d + (1 if i < v % d else 0) for i in range(d)]


def system_dict(sp: dict, dr: dict, x: int) -> dict:
    """The system of one step: data mode, every WG with x variables; count mode, the first
    x transactions. Priorities: shorter period first (then smaller WG id), all AVB."""
    sc, topo = sp["_scenario"], dr["topo"]
    net = dict(sc["network"])
    pid = net["publisher_id_type"]
    if sp["mode"] == "data":
        wgs = [{**w, "v": x} for w in dr["wgs"]]
    else:
        wgs = [{**w, "v": len(w["types"])} for w in dr["wgs"][:x]]
    order = sorted(wgs, key=lambda w: (w["T"], w["id"]))
    rho = {w["id"]: len(wgs) - r for r, w in enumerate(order)}
    pubs, subs = {}, {}
    for w in wgs:
        types = w["types"][:w["v"]]
        groups = _groups(w["v"], w["delta"])
        nm = uadp.nm_size(types, len(groups), pid, net.get("payload_header", False))
        uadp.frame_size(nm, net.get("vlan_tag", True))                    # raises above the MTU
        pubs.setdefault(w["p"], []).append({
            "n": len(pubs.get(w["p"], [])) + 1, "writer_group_id": w["id"], "T": w["T"], "rho": rho[w["id"]],
            "types": types, "psi": [dr["psi_pub"][t] for t in types],
            "phi": [_cost(c, g) for c, g in zip(w["dsw"], groups)],
            "C3": _cost(w["wg"], len(groups)), "C4": _cost(w["tr"], nm)})
        subs.setdefault(w["sub"], []).append({
            "m": len(subs.get(w["sub"], [])) + 1, "writer_group_id": w["id"],
            "C1": _cost(w["rec"], nm), "C2": _cost(w["fil"], 0),
            "phi": [_cost(c, g) for c, g in zip(w["dec"], groups)],
            "psi": [dr["psi_sub"][t] for t in types]})
    return {"name": sp["name"],
            "publishers": [{"p": p, "node": topo.pub_nodes[p - 1], "writer_groups": pubs[p]} for p in sorted(pubs)],
            "subscribers": [{"k": k + 1, "node": topo.sub_nodes[k], "transactions": subs[k]} for k in sorted(subs)],
            "network": {"links": topo.links, "full_duplex": True, **net,
                        "messages": [{"writer_group_id": w["id"], "hard_real_time": False} for w in wgs]}}


def steps(sp: dict) -> list[int]:
    if sp["mode"] == "data":
        a, b = int(sp.get("start_variables", 1)), sp.get("max_variables", "max")
        b = V_CAP if b in (None, "max") else int(b)
    else:
        a, b = int(sp.get("start_wgs", 1)), int(sp["max_wgs"])
    return list(range(a, b + 1, int(sp.get("step", 1))))


# ------------------------------------------------------------------ one step

def _f(x, nd=3):
    return None if x is None else round(float(x), nd)


def evaluate(sp: dict, d: dict, system, folder: str | None, alive: list[str]):
    """Analysis of one step. With `folder` (network results there): everything, once per
    subscriber queue policy in `alive`; without: the publishers only.
    Returns (wg rows, {policy: deadline reasons})."""
    lim_d = Fraction(str(sp.get("deadline_factor", 1)))
    T = {w.writer_group_id: w.T for p in system.publishers for w in p.wgs}
    Ws = {t.writer_group_id: t.W for s in system.subscribers for t in s.transactions}
    sub_of = {t.writer_group_id: s.node for s in system.subscribers for t in s.transactions}
    pub_of = {w.writer_group_id: p.node for p in system.publishers for w in p.wgs}
    rows = {g: {} for g in T}
    reasons = {p: set() for p in alive}
    pub = analyse_system(system)
    for rs in pub.values():
        for r in rs:
            rows[r.writer_group_id].update(Rp=r.R, pub_status=r.status)
            if r.status != "ok":
                for p in alive:
                    reasons[p].add("publisher")
    if folder is not None:
        try:
            network = apply_network_results(system, folder, None,
                                            os.path.join(folder, "final_new_results.txt")).network
        except (ConfigError, ValueError) as e:
            for p in alive:
                reasons[p].add("network (J' > T)" if "jitter" in str(e) else "network")
            network = None
        if network is not None:
            for pol in alive:
                sf = SUF[pol]
                _, _, e2e = analyse_all(replace(system, network=network), pol)
                for e in e2e:
                    rows[e.writer_group_id].update({"RN": e.R_max, "J": e.J, "net_status": e.net_status,
                                                    "Rs" + sf: e.R_s, "R" + sf: e.R,
                                                    "sub_status" + sf: e.sub_status})
                    if e.net_status == "deadline_miss":
                        reasons[pol].add("network")
                    if e.sub_status != "ok":
                        reasons[pol].add("subscriber")
                    if e.R is not None and e.R > lim_d * T[e.writer_group_id]:
                        reasons[pol].add("end-to-end")
    out = []
    for g in sorted(T):
        r = rows[g]
        _, wg = system.writer_groups()[g]
        row = {"wg": g, "publisher": pub_of[g], "subscriber": sub_of.get(g), "T": _f(T[g]),
               "W": _f(wg.W), "Ws": _f(Ws.get(g)), "Rp": _f(r.get("Rp")), "RN": _f(r.get("RN")),
               "J": _f(r.get("J"))}
        for pol in policies(sp):
            sf = SUF[pol]
            row["Rs" + sf], row["R" + sf] = _f(r.get("Rs" + sf)), _f(r.get("R" + sf))
        row.update(pub_status=r.get("pub_status", ""), net_status=r.get("net_status", ""))
        for pol in policies(sp):
            row["sub_status" + SUF[pol]] = r.get("sub_status" + SUF[pol], "")
        out.append(row)
    return out, reasons


def dict_utilizations(d: dict) -> tuple[dict, dict]:
    """sum W/T per publisher node and sum W'/T per subscriber node, straight from the dict."""
    F = lambda x: Fraction(str(x))
    T = {}
    pu, su = {}, {}
    for p in d["publishers"]:
        for w in p["writer_groups"]:
            T[w["writer_group_id"]] = F(w["T"])
            W = sum(map(F, w["psi"])) + sum(map(F, w["phi"])) + F(w["C3"]) + F(w["C4"])
            pu[p["node"]] = pu.get(p["node"], Fraction(0)) + W / T[w["writer_group_id"]]
    for sb in d["subscribers"]:
        for t in sb["transactions"]:
            W = F(t["C1"]) + F(t["C2"]) + sum(map(F, t["phi"])) + sum(map(F, t["psi"]))
            su[sb["node"]] = su.get(sb["node"], Fraction(0)) + W / T[t["writer_group_id"]]
    return pu, su


def run_network(sp: dict, d: dict, out: str, exp_id: int, args) -> str | None:
    """run_all.py for one step (the exes run); the Experiment folder, or None on failure."""
    sys_path = os.path.join(out, "systems", f"exp{exp_id}.yaml")
    gen.write_yaml(d, sys_path, [f"{sp['name']}: experiment {exp_id}"])
    folder = os.path.join(out, f"Experiment{exp_id}")
    argv = [sys_path, "--system", sp["name"], "--exp-id", str(exp_id), "--work-dir", out,
            "--tools-dir", args.tools_dir, "--num-queues", str(args.num_queues), "--folder-arg", args.folder_arg]
    if args.runner is not None:
        argv += ["--runner", args.runner]
    with open(os.path.join(out, "logs", f"run_{exp_id}.log"), "w", encoding="utf-8") as f, \
            contextlib.redirect_stdout(f), contextlib.redirect_stderr(f):
        try:
            run_all.main(argv)
        except BaseException as e:                        # SystemExit included
            print(f"run_all: {type(e).__name__}: {e}")
    return folder if os.path.isfile(os.path.join(folder, "final_new_results.txt")) else None


# ------------------------------------------------------------------ one seed

def run_seed(sp: dict, seed: int, out: str, args) -> dict:
    lim = Fraction(str(sp.get("max_cpu_utilization", 1)))
    xs = steps(sp)
    dr, attempts = None, 0
    for attempts in range(1, int(sp.get("attempts", 200)) + 1):    # data mode: a valid start
        cand = draw(sp, seed * 1000 + attempts - 1 if attempts > 1 else seed)
        try:
            system = _parse_system(copy.deepcopy(system_dict(sp, cand, xs[0])), "start")
        except (ConfigError, uadp.SizeError):
            continue
        pu, su = gen.utilizations(system)
        if sp["mode"] == "count" or (max(pu.values()) < lim and max(su.values()) < lim):
            dr = cand
            break
    pols, keys = policies(sp), limit_keys(sp)
    res = {"seed": seed, "attempts": attempts, "steps": [], "wgs": [], "nodes": [],
           "policies": pols, "limits": {k: None for k in keys},
           **{"deadline_reason" + SUF[p]: "" for p in pols}, "stop": ""}
    if dr is None:
        res["stop"] = "no valid start"
        return res
    res["n_wgs"] = len(dr["wgs"]) if sp["mode"] == "data" else None
    res["wgs_per_publisher"] = (" ".join(str(sum(w["p"] == p for w in dr["wgs"]))
                                         for p in range(1, len(dr["topo"].pub_nodes) + 1))
                                if sp["mode"] == "data" else "")
    for i, x in enumerate(xs):
        alive = [p for p in pols if res["limits"]["deadline" + SUF[p]] is None]
        net_on = bool(alive)          # the exes run until every policy has missed a deadline
        try:
            d = system_dict(sp, dr, x)
            if not net_on:                    # after the last first deadline miss: utilizations only
                pu, su = dict_utilizations(d)
                up, us = max(pu.values()), max(su.values())
                for key, u in (("pub_util", up), ("sub_util", us)):
                    if u >= lim and res["limits"][key] is None:
                        res["limits"][key] = x
                res["steps"].append({"seed": seed, "x": x, "n_wgs": sum(len(p["writer_groups"])
                                                                       for p in d["publishers"]),
                                     "network": 0, "U_pub_max": _f(up, 4), "U_sub_max": _f(us, 4),
                                     "pub_util_ok": int(up < lim), "sub_util_ok": int(us < lim)})
                res["nodes"] += [{"seed": seed, "x": x, "kind": kind, "node": node, "U": _f(u, 4)}
                                 for kind, uu in (("publisher", pu), ("subscriber", su)) for node, u in uu.items()]
                if all(res["limits"][k] is not None for k in keys):
                    res["stop"] = "all limits crossed"
                    break
                continue
            system = _parse_system(copy.deepcopy(d), sp["name"])
        except uadp.SizeError:
            res["stop"] = "MTU reached"
            break
        except ConfigError as e:
            res["stop"] = "link load above max_link_load" if "max_link_load" in str(e) else f"config: {e}"
            break
        pu, su = gen.utilizations(system)
        up, us = max(pu.values()), max(su.values())
        if up >= lim and res["limits"]["pub_util"] is None:
            res["limits"]["pub_util"] = x
        if us >= lim and res["limits"]["sub_util"] is None:
            res["limits"]["sub_util"] = x
        folder = None
        if net_on:
            exp_id = seed * 10000 + i + 1
            folder = run_network(sp, d, out, exp_id, args)
            if folder is None:
                res["stop"] = f"network tools failed (logs/run_{exp_id}.log)"
                break
        rows, reasons = evaluate(sp, d, system, folder, alive)
        if folder and not args.keep:
            shutil.rmtree(folder, ignore_errors=True)
            with contextlib.suppress(OSError):
                os.remove(os.path.join(out, "systems", f"exp{exp_id}.yaml"))
        for p in alive:
            if reasons[p]:
                res["limits"]["deadline" + SUF[p]] = x
                res["deadline_reason" + SUF[p]] = ", ".join(sorted(reasons[p]))
        lu = max((l["utilization"] for l in link_report.link_utilization(system)), default=0)

        def stat(key, fn):
            vals = [r[key] for r in rows if r[key] is not None]
            return _f(fn(vals)) if vals else None

        def ratio(key):
            vals = [r[key] / r["T"] for r in rows if r[key] is not None]
            return _f(max(vals), 4) if vals else None

        row = {"seed": seed, "x": x, "n_wgs": len(rows), "network": int(folder is not None),
               "U_pub_max": _f(up, 4), "U_sub_max": _f(us, 4), "link_util_max": _f(lu, 4),
               **{f"{k}_mean": stat(k, statistics.fmean) for k in ("Rp", "RN")},
               **{f"{k}_max": stat(k, max) for k in ("Rp", "RN")},
               "Rp_T_max": ratio("Rp"),
               "pub_util_ok": int(up < lim), "sub_util_ok": int(us < lim)}
        for p in pols:                     # per policy, only while it has not missed before
            sf, on = SUF[p], p in alive and folder is not None
            row.update({f"Rs{sf}_mean": stat("Rs" + sf, statistics.fmean) if on else None,
                        f"R{sf}_mean": stat("R" + sf, statistics.fmean) if on else None,
                        f"Rs{sf}_max": stat("Rs" + sf, max) if on else None,
                        f"R{sf}_max": stat("R" + sf, max) if on else None,
                        f"Rs{sf}_T_max": ratio("Rs" + sf) if on else None,
                        f"R{sf}_T_max": ratio("R" + sf) if on else None,
                        f"deadline_ok{sf}": int(not reasons[p]) if on else None,
                        f"deadline_reason{sf}": ", ".join(sorted(reasons[p])) if on else ""})
            if not on:
                for r in rows:
                    r["Rs" + sf] = r["R" + sf] = None
        res["steps"].append(row)
        res["wgs"] += [{"seed": seed, "x": x, **r} for r in rows]
        res["nodes"] += [{"seed": seed, "x": x, "kind": "publisher", "node": p.node, "U": _f(pu[p.p], 4)}
                         for p in system.publishers]
        res["nodes"] += [{"seed": seed, "x": x, "kind": "subscriber", "node": sb.node, "U": _f(su[sb.k], 4)}
                         for sb in system.subscribers]
        if all(res["limits"][k] is not None for k in keys):
            res["stop"] = "all limits crossed"
            break
    else:
        res["stop"] = res["stop"] or "last step"
    res["last_x"] = res["steps"][-1]["x"] if res["steps"] else None
    return res


def _seed_job(args_tuple):
    sp, seed, out, args = args_tuple
    res = run_seed(sp, seed, out, args)
    with open(os.path.join(out, "seeds", f"seed_{seed}.json"), "w", encoding="utf-8") as f:
        json.dump(res, f)
    return seed, res["stop"], res["limits"]


# ------------------------------------------------------------------ collecting

def read_seeds(out: str) -> list[dict]:
    folder = os.path.join(out, "seeds")
    res = []
    for name in sorted(os.listdir(folder), key=lambda n: int(n[5:-5]) if n[5:-5].isdigit() else 0):
        if name.startswith("seed_") and name.endswith(".json"):
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                res.append(json.load(f))
    return res


def _pols(r: dict) -> list[str]:
    return r.get("policies") or ["priority"]


def first_break(r: dict, p: str = "priority"):
    lims = [r["limits"].get(k) for k in policy_keys(p)]
    lims = [v for v in lims if v is not None]
    return min(lims) if lims else None


def first_limit(r: dict, p: str = "priority") -> str:
    """Which limit a system whose subscribers use queue policy p reaches first."""
    lims = {k: r["limits"].get(k) for k in policy_keys(p) if r["limits"].get(k) is not None}
    if not lims:
        return "none"
    m = min(lims.values())
    return " + ".join(k.replace(SUF[p], "") if SUF[p] else k for k in policy_keys(p) if lims.get(k) == m)


def last_ok(r: dict, p: str = "priority") -> dict | None:
    """The last step before the first limit of policy p (every limit met), or None."""
    brk = first_break(r, p)
    ok = [s for s in r["steps"] if brk is None or s["x"] < brk]
    return ok[-1] if ok else None


def limit_rows(sp: dict, res: list[dict]) -> list[dict]:
    rows = []
    for r in res:
        row = {"seed": r["seed"], "attempts": r["attempts"], "n_wgs": r.get("n_wgs"),
               "wgs_per_publisher": r.get("wgs_per_publisher", "")}
        for p in _pols(r):
            sf, ok = SUF[p], last_ok(r, p)
            row.update({f"last_all_ok{sf}": ok["x"] if ok else None,
                        f"U_pub_last_ok{sf}": ok["U_pub_max"] if ok else None,
                        f"U_sub_last_ok{sf}": ok["U_sub_max"] if ok else None,
                        f"R_T_last_ok{sf}": ok.get(f"R{sf}_T_max") if ok else None,
                        f"first_break{sf}": first_break(r, p), f"first_limit{sf}": first_limit(r, p)})
        row.update({f"break_{k}": v for k, v in r["limits"].items()})
        for p in _pols(r):
            row["deadline_reason" + SUF[p]] = r.get("deadline_reason" + SUF[p], "")
        row.update(last_x=r.get("last_x"), stop=r["stop"])
        rows.append(row)
    return rows


def write_csv(rows: list[dict], path: str) -> None:
    if not rows:
        return
    fields = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


# ------------------------------------------------------------------ plots

XLABEL = {"data": "Variables per WG", "count": "Number of transactions"}


def _xscale(sp: dict, ax) -> None:
    """`x_scale: log` in the spec: log x-axis (useful when the limits lie far apart)."""
    if sp.get("x_scale") == "log":
        from matplotlib.ticker import FixedLocator, FuncFormatter, NullFormatter
        ax.set_xscale("log")
        ax.xaxis.set_major_locator(FixedLocator([1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000]))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
        ax.xaxis.set_minor_formatter(NullFormatter())
COLOR = {"pub_util": ps.SLOT[0], "sub_util": ps.SLOT[1], "deadline": ps.SLOT[2], "all": "#000000"}
DASH = {"priority": (0, (4, 2)), "fifo": (0, (1.5, 1.5))}   # all lines dashed; FIFO shorter dashes
MARK = {"priority": "x", "fifo": "+"}                         # thin line markers, one point per x
MS = 2.3
MEW = 0.4                                                      # marker line width


def _x_end(res: list[dict]):
    """Last x to show: where every system has crossed the subscriber utilization limit
    (or the last step analysed)."""
    subs = [r["limits"].get("sub_util") for r in res]
    if subs and all(v is not None for v in subs):
        return max(subs)
    return max((r.get("last_x") or 0) for r in res)


def _series(res, key, min_share=0.25, scale=1.0, x_max=None):
    """x, median, 25 % and 75 % of `key` over the systems, where enough systems have a value."""
    xs = sorted({s["x"] for r in res for s in r["steps"]})
    out = ([], [], [], [])
    for x in xs:
        if x_max is not None and x > x_max:
            break
        vals = [s[key] * scale for r in res for s in r["steps"] if s["x"] == x and s.get(key) is not None]
        if len(vals) >= max(1, int(min_share * len(res))):
            q = statistics.quantiles(vals, n=4) if len(vals) > 1 else [vals[0]] * 3
            for lst, v in zip(out, (x, statistics.median(vals), q[0], q[2])):
                lst.append(v)
    return out


def _dashed(ax, xx, yy, color, label, p="priority", lo=None, hi=None, mark_at=None):
    """Dashed line with one marker per point, or only at the x values in `mark_at`."""
    if lo is not None:
        ax.fill_between(xx, lo, hi, color=color, alpha=0.12, linewidth=0)
    every = None if mark_at is None else [i for i, x in enumerate(xx) if x in mark_at]
    ax.plot(xx, yy, color=color, linewidth=1.0, linestyle=DASH[p], marker=MARK[p], markersize=MS,
            markeredgewidth=MEW,markeredgecolor="#949494" , markevery=every, label=label)


def _mesh(ax, dx, dy, x_major=None, y_major=None):
    """Light grid lines every dx on x and every dy on y (minor ticks without marks); optional
    spacing of the labelled major ticks."""
    from matplotlib.ticker import MultipleLocator
    if x_major:
        ax.xaxis.set_major_locator(MultipleLocator(x_major))
    if y_major:
        ax.yaxis.set_major_locator(MultipleLocator(y_major))
    ax.xaxis.set_minor_locator(MultipleLocator(dx))
    ax.yaxis.set_minor_locator(MultipleLocator(dy))
    ax.grid(True, which="both", axis="both", color="#dddddd", linewidth=0.5)
    ax.set_axisbelow(True)
    ax.tick_params(which="minor", length=0)


def _ok_at(r: dict, crit: str, x: int, p: str = "priority"):
    """True / False / None (not known: the seed stopped before x). crit: pub_util, sub_util,
    deadline (of policy p) or all (the three limits of policy p)."""
    keys = policy_keys(p) if crit == "all" else (("deadline" + SUF[p]) if crit == "deadline" else crit,)
    lims = [r["limits"].get(k) for k in keys]
    if any(v is not None and x >= v for v in lims):
        return False
    return True if r.get("last_x") is not None and x <= r["last_x"] else None


def _split_scale(a: float, b: float, log_width: float, tail_factor: float):
    """x axis that is linear on [0, a], logarithmic on [a, b] (drawn `log_width` units wide)
    and linear again above b, compressed by `tail_factor`."""
    import numpy as np
    k = log_width / np.log(b / a)

    def fwd(x):
        x = np.asarray(x, dtype=float)
        xl = np.clip(x, a, b)
        return np.where(x <= a, x, np.where(x <= b, a + k * np.log(xl / a), a + log_width + (x - b) * tail_factor))

    def inv(y):
        y = np.asarray(y, dtype=float)
        yl = np.clip(y, a, a + log_width)
        return np.where(y <= a, y, np.where(y <= a + log_width, a * np.exp((yl - a) / k),
                                            b + (y - a - log_width) / tail_factor))
    return fwd, inv


def survival(sp: dict, res: list[dict], path: str) -> str:
    """Success rate: share of the systems that pass each check, against x; the deadline check
    once per subscriber queue policy. The x axis is linear up to `survival_linear_to` (70),
    logarithmic up to just before the first publisher reaches full load, and linear again (compressed)
    until every publisher has: so the publisher limit is shown as well. All lines dashed."""
    import math
    from matplotlib.ticker import FixedLocator, FuncFormatter, NullFormatter
    pub = [r["limits"].get("pub_util") for r in res if r["limits"].get("pub_util") is not None]
    a = float(sp.get("survival_linear_to", 70))
    split = bool(pub) and sp["mode"] == "count" and min(pub) > a + 50
    if split:
        b = float(50 * math.floor((min(pub) - 1) / 50))            # log part ends before the first publisher fails
        x_end = 10 * math.ceil((max(pub) + 1) / 10)
    else:
        x_end = _x_end(res)
    xs = [x for x in sorted({s["x"] for r in res for s in r["steps"]}) if x <= x_end]
    pols = policies(sp)
    fig, ax = plt.subplots(figsize=(3.5, 2.5))
    if split:
        log_marks = {100, 150, 200, 250, 300}
        marks = {x for x in xs if x <= a or (x <= b and x in log_marks) or (x > b and x % 10 == 0)}
    else:
        marks = None

    def curve(crit, p="priority"):
        xx, ys = [], []
        for x in xs:
            known = [v for v in (_ok_at(r, crit, x, p) for r in res) if v is not None]
            if len(known) >= max(1, len(res) // 10):
                xx.append(x)
                ys.append(100 * sum(known) / len(known))
        return xx, ys

    for crit in ("pub_util", "sub_util"):
        _dashed(ax, *curve(crit), COLOR[crit], LIMIT_NAME[crit], mark_at=marks)
    for p in pols:
        name = LIMIT_NAME["deadline"] + (f", {QUEUE_NAME[p]}" if len(pols) > 1 else "")
        dl, al = curve("deadline", p), curve("all", p)
        _dashed(ax, *dl, COLOR["deadline"], name, p, mark_at=marks)
        if al != dl:
            _dashed(ax, *al, "#000000", LIMIT_NAME["all"] + (f", {QUEUE_NAME[p]}" if len(pols) > 1 else ""), p,
                    mark_at=marks)
    if sp["mode"] == "data":                              # seeds stop when a WG reaches the MTU
        _dashed(ax, xs, [100 * sum(1 for r in res if r.get("last_x") is not None and r["last_x"] >= x) / len(res)
                         for x in xs], "#888888", "Every NetworkMessage fits in one frame (MTU)")
    ax.set_ylim(0, 104)
    if split:
        fwd, inv = _split_scale(a, b, log_width=0.2 * a, tail_factor=0.65 * a / (x_end - b))
        ax.set_xscale("function", functions=(fwd, inv))
        ax.set_xlim(0, x_end)
        major = [x for x in range(0, int(a) + 1, 10)] + list(range(int(b), int(x_end) + 1, 50))
        minor = list(range(0, int(a) + 1, 5)) + list(range(int(b), int(x_end) + 1, 10))
        ax.xaxis.set_major_locator(FixedLocator(major))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
        ax.xaxis.set_minor_locator(FixedLocator(minor))
        ax.xaxis.set_minor_formatter(NullFormatter())
        from matplotlib.ticker import MultipleLocator
        ax.yaxis.set_major_locator(MultipleLocator(20))
        ax.yaxis.set_minor_locator(MultipleLocator(5))
        ax.grid(True, which="both", axis="both", color="#dddddd", linewidth=0.5)
        ax.set_axisbelow(True)
        ax.tick_params(which="minor", length=0)
        ax.axvspan(a, b, color="#000000", alpha=0.05, linewidth=0)
        ax.text(math.sqrt(a * b), 52, "scaled", ha="center", va="center", fontsize=6, color="#666666")
        for t in ax.get_xticklabels():
            t.set_fontsize(6.5)
    else:
        ax.set_xlim(0, x_end + 1)
        _mesh(ax, 5, 5, x_major=10, y_major=20)
    ax.set_xlabel(XLABEL[sp["mode"]])
    ax.set_ylabel("Success rate (%)")
    ax.legend(loc="upper left", bbox_to_anchor=(-0.02, -0.22), ncols=1, handlelength=2.6, labelspacing=0.3)
    return ps.save(fig, path)


def _censored_series(res: list[dict], key: str, scale: float = 1.0):
    """x, median, 25 % and 75 % of `key` over all systems. A system whose run has stopped
    (it reached 100 % publisher utilization at a smaller x) is counted as above every running
    system, which is exact for the publisher utilization. A quantile that falls on a stopped
    system is unknown and returned as NaN, so the line ends there."""
    import math
    xs = sorted({s["x"] for r in res for s in r["steps"]})
    by_seed = [{s["x"]: s.get(key) for s in r["steps"]} for r in res]
    out = ([], [], [], [])
    for x in xs:
        vals = [d[x] * scale if d.get(x) is not None else math.inf for d in by_seed]
        vals.sort()
        q = []
        for f in (0.5, 0.25, 0.75):
            pos = f * (len(vals) - 1)
            i, w = int(pos), pos - int(pos)
            hi_v = vals[min(i + 1, len(vals) - 1)]
            v = vals[i] if w == 0 else (math.inf if math.isinf(hi_v) or math.isinf(vals[i]) else vals[i] * (1 - w) + hi_v * w)
            q.append(math.nan if math.isinf(v) else v)
        if all(math.isnan(v) for v in q):
            break
        for lst, v in zip(out, (x, *q)):
            lst.append(v)
    return out


def _busiest_per_node(sp: dict, res: list[dict], key: str, n_nodes: int, scale: float = 100.0):
    """Utilization of the busiest node of each system against the number of transactions per
    node c: the step x = n_nodes * c, where every node of the kind carries c transactions.
    Each system is followed until its busiest node reaches 100 % (that point included);
    afterwards it only counts as >= 100 %, so a quantile that falls there is unknown (NaN)
    and the line ends at the 100 % line. Returns c, median, 25 %, 75 %."""
    import math
    curves = []
    for r in res:
        u = {s["x"]: s.get(key) for s in r["steps"]}
        cur, c = [], 1
        while n_nodes * c in u and u[n_nodes * c] is not None:
            cur.append(u[n_nodes * c] * scale)
            if u[n_nodes * c] >= 1:
                break
            c += 1
        curves.append(cur)
    out = ([], [], [], [])
    c = 1
    while True:
        vals = sorted(cur[c - 1] if c <= len(cur) else math.inf for cur in curves)
        q = []
        for f in (0.5, 0.25, 0.75):
            pos = f * (len(vals) - 1)
            i, w = int(pos), pos - int(pos)
            lo_v, hi_v = vals[i], vals[min(i + 1, len(vals) - 1)]
            v = lo_v if w == 0 else (math.inf if math.isinf(lo_v) or math.isinf(hi_v) else lo_v * (1 - w) + hi_v * w)
            q.append(math.nan if math.isinf(v) else v)
        if all(math.isnan(v) for v in q):
            break
        for lst, v in zip(out, (c, *q)):
            lst.append(v)
        c += 1
    return out


def utilization_plot(sp: dict, res: list[dict], path: str) -> str:
    """Utilization (%) of the busiest publisher and the busiest subscriber of each system
    against the number of transactions per node (median and 25-75 % over the systems); each
    line ends where it reaches 100 %. The utilization does not depend on the queue policy."""
    topo = sp.get("topology") or {}
    n_pub, n_sub = len(topo.get("publishers") or [1]), len(topo.get("subscribers") or [1])
    fig, ax = plt.subplots(figsize=(3.5, 2.2))
    x_last = 0
    for key, n, k, name in (("U_pub_max", n_pub, "pub_util", "Busiest publisher"),
                            ("U_sub_max", n_sub, "sub_util", "Busiest subscriber")):
        xx, med, lo, hi = _busiest_per_node(sp, res, key, n)
        if xx:
            _dashed(ax, xx, med, COLOR[k], name, lo=lo, hi=hi)
            x_last = max(x_last, xx[-1])
    ax.axhline(100, color="#000000", linewidth=0.8)
    ax.set_xlim(0, x_last + 1)
    ax.set_ylim(0, 110)
    _mesh(ax, 2.5, 5, x_major=10, y_major=20)
    ax.set_xlabel("Transactions per node")
    ax.set_ylabel("Utilization (%)")
    ax.legend(loc="lower right", fontsize=6.5, handlelength=2.6, frameon=True,
              facecolor="white", edgecolor="none", framealpha=1)
    return ps.save(fig, path)


def response_plot(sp: dict, res: list[dict], path: str) -> str:
    """R^p, R^N and R^s averaged over the transactions of each system (median over the
    systems and 25-75 %), per queue policy for R^s; up to where data exist."""
    pols = policies(sp)
    fig, ax = plt.subplots(figsize=(3.5, 2.6))
    x_last = 0
    lines = [("Rp_mean", ps.SLOT[0], "$R^p$", "priority"), ("RN_mean", ps.SLOT[3], "$R^N$", "priority")]
    for p in pols:
        tag = f" ({'FIFO' if p == 'fifo' else 'priority'})" if len(pols) > 1 else ""
        lines.append((f"Rs{SUF[p]}_mean", ps.SLOT[1], "$R^s$" + tag, p))
    for key, col, name, p in lines:
        xx, med, lo, hi = _series(res, key)
        if xx:
            _dashed(ax, xx, med, col, name, p, lo, hi)
            x_last = max(x_last, xx[-1])
    ax.set_xlim(0, x_last + 1)
    ax.set_ylim(0, 13000)
    ax.set_xlabel(XLABEL[sp["mode"]])
    ax.set_ylabel("Response time (µs)")
    _mesh(ax, 1.25, 500, x_major=5, y_major=2000)
    ax.legend(loc="upper left", bbox_to_anchor=(0.33, 1.0), fontsize=7, handlelength=2.6, frameon=True, facecolor="white", edgecolor="none", framealpha=1)
    return ps.save(fig, path)


def e2e_plot(sp: dict, res: list[dict], path: str) -> str:
    """End-to-end R averaged over the transactions of each system (median over the systems
    and 25-75 %), per queue policy; up to where data exist."""
    pols = policies(sp)
    fig, ax = plt.subplots(figsize=(3.5, 2.4))
    x_last = 0
    for p in pols:
        tag = f", {QUEUE_NAME[p]}" if len(pols) > 1 else ""
        xx, med, lo, hi = _series(res, f"R{SUF[p]}_mean")
        if xx:
            _dashed(ax, xx, med, COLOR["deadline"], "$R$ (end-to-end)" + tag, p, lo, hi)
            x_last = max(x_last, xx[-1])
    ax.set_xlim(0, x_last + 1)
    ax.set_ylim(0, 14000)
    ax.set_xlabel(XLABEL[sp["mode"]])
    ax.set_ylabel("End-to-end response time (µs)")
    _mesh(ax, 1.25, 500, x_major=5, y_major=2000)
    ax.legend(loc="lower right", fontsize=7, handlelength=2.6, frameon=True, facecolor="white", edgecolor="none", framealpha=1)
    return ps.save(fig, path)


def _horizontal() -> dict:
    import matplotlib
    major, minor = (int(x) for x in matplotlib.__version__.split(".")[:2])
    return {"orientation": "horizontal"} if (major, minor) >= (3, 10) else {"vert": False}


def limits_plot(sp: dict, res: list[dict], path: str) -> str:
    """Utilization of the busiest publisher and subscriber of each system at the last step at
    which every check passes, once per subscriber queue policy."""
    pols = policies(sp)
    data, colors, names, hatches = [], [], [], []
    for p in pols:
        oks = [o for o in (last_ok(r, p) for r in res) if o]
        tag = f", {'FIFO' if p == 'fifo' else 'priority'}" if len(pols) > 1 else ""
        for key, k, who in (("U_pub_max", "pub_util", "publisher"), ("U_sub_max", "sub_util", "subscriber")):
            data.append([o[key] for o in oks] or [float("nan")])
            colors.append(COLOR[k])
            names.append(f"Busiest\n{who}{tag}" if len(pols) == 1 else f"Busiest {who}\n{tag[2:]} queue")
            hatches.append("////" if p == "fifo" else None)
    data, colors, names, hatches = data[::-1], colors[::-1], names[::-1], hatches[::-1]   # first on top
    fig, ax = plt.subplots(figsize=(3.5, 1.5 if len(pols) == 1 else 2.6))
    bp = ax.boxplot(data, widths=0.5, patch_artist=True, showfliers=True, **_horizontal(),
                    medianprops={"color": "#000000", "linewidth": 1},
                    flierprops={"marker": ".", "markersize": 3, "markeredgecolor": "#555555"})
    for patch, c, h in zip(bp["boxes"], colors, hatches):
        patch.set(facecolor=c, alpha=0.6, linewidth=0.6)
        if h:
            patch.set_hatch(h)
    ax.set_yticks(range(1, len(names) + 1), names)
    ax.set_xlim(0, 1.02)
    ax.set_xlabel(f"Utilization at the last step where every check passes ({len(res)} systems)")
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", visible=True)
    return ps.save(fig, path)


def size_plot(sp: dict, res: list[dict], path: str) -> str | None:
    pts = [(r.get("n_wgs"), first_break(r)) for r in res if r.get("n_wgs") and first_break(r) is not None]
    if not pts:
        return None
    fig, ax = plt.subplots(figsize=(3.5, 2.3))
    rng = random.Random(0)
    ax.scatter([n + rng.uniform(-0.25, 0.25) for n, _ in pts], [b for _, b in pts], s=10, color=ps.SLOT[0],
               alpha=0.7, linewidth=0)
    by = {}
    for n, b in pts:
        by.setdefault(n, []).append(b)
    ns = sorted(by)
    ax.plot(ns, [statistics.median(by[n]) for n in ns], color="#000000", linewidth=1,
            label="median over the systems")
    ax.set_xlabel("Number of WGs in the system")
    ax.set_ylabel("Variables per WG when\nthe system first fails a check")
    ax.legend(loc="upper right")
    ax.grid(axis="x", visible=False)
    return ps.save(fig, path)


# ------------------------------------------------------------------ summary

def summary(sp: dict, res: list[dict]) -> None:
    unit = "variables per WG" if sp["mode"] == "data" else "transactions"
    pols = policies(sp)
    print(f"\n{sp['name']}: {len(res)} seeds, x = {unit}; subscriber queue: {', '.join(pols)}")
    print(f"  {'limit':>16} {'crossed':>8} {'min':>6} {'p10':>6} {'median':>7} {'p90':>6} {'max':>6}")
    rows = [(k, [r["limits"].get(k) for r in res]) for k in limit_keys(sp)]
    rows += [("first" + SUF[p], [first_break(r, p) for r in res]) for p in pols]
    for k, vals in rows:
        vals = sorted(v for v in vals if v is not None)
        if not vals:
            print(f"  {k:>16} {0:>8}")
            continue
        q = statistics.quantiles(vals, n=10) if len(vals) > 1 else [vals[0]] * 9
        print(f"  {k:>16} {len(vals):>8} {vals[0]:>6g} {q[0]:>6.1f} {statistics.median(vals):>7.1f} "
              f"{q[8]:>6.1f} {vals[-1]:>6g}")
    for p in pols:
        print(f"  {QUEUE_NAME[p]}:")
        oks = [o for o in (last_ok(r, p) for r in res) if o]
        for key, name in (("U_pub_max", "publisher"), ("U_sub_max", "subscriber")):
            vals = sorted(o[key] for o in oks)
            if vals:
                print(f"    highest {name} utilization at the last step with every limit met: "
                      f"min {vals[0]:.3f}, median {statistics.median(vals):.3f}, max {vals[-1]:.3f}")
        dk = "deadline" + SUF[p]
        gaps = [r["limits"]["sub_util"] - r["limits"][dk] for r in res
                if r["limits"].get("sub_util") is not None and r["limits"].get(dk) is not None]
        if gaps:
            print(f"    steps between the first deadline miss and subscriber utilization 1: "
                  f"median {statistics.median(gaps):g}, range {min(gaps)}..{max(gaps)}")
        counts = {}
        for r in res:
            counts[first_limit(r, p)] = counts.get(first_limit(r, p), 0) + 1
        print("    first limit reached: " + ", ".join(f"{k} {v}" for k, v in
                                                     sorted(counts.items(), key=lambda kv: -kv[1])))
    stops = {}
    for r in res:
        stops[r["stop"]] = stops.get(r["stop"], 0) + 1
    print("  stopped: " + ", ".join(f"{k} {v}" for k, v in stops.items()))


# ------------------------------------------------------------------ main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Scaling study on a fixed topology over many seeds")
    ap.add_argument("spec", help="experiments/scaling_data.yaml or experiments/scaling_count.yaml")
    ap.add_argument("--out", help="output folder (default results/<name>)")
    ap.add_argument("--seeds", type=int, nargs="+", help="override the seeds: a b (= a..b) or a list")
    ap.add_argument("--tools-dir", default=".", help="folder with the two exes (default: current folder)")
    ap.add_argument("--num-queues", type=int, default=4)
    ap.add_argument("--folder-arg", default="Experiment{id}\\")
    ap.add_argument("--runner", default=None, help="see run_all.py (default: none on Windows, wine elsewhere)")
    ap.add_argument("--jobs", type=int, default=1, help="seeds run in parallel (default 1)")
    ap.add_argument("--resume", action="store_true", help="skip seeds that are already finished")
    ap.add_argument("--keep", action="store_true", help="keep every Experiment folder (large)")
    ap.add_argument("--plot-only", action="store_true", help="only rebuild the CSV files and plots")
    args = ap.parse_args(argv)
    args.tools_dir = os.path.abspath(args.tools_dir)
    sp = load_spec(args.spec)
    out = os.path.abspath(args.out or os.path.join("results", sp["name"]))
    for sub in ("seeds", "logs", "systems"):
        os.makedirs(os.path.join(out, sub), exist_ok=True)
    seeds = seed_list(args.seeds if args.seeds else sp["seeds"])

    if not args.plot_only:
        todo = [s for s in seeds
                if not (args.resume and os.path.isfile(os.path.join(out, "seeds", f"seed_{s}.json")))]
        print(f"{sp['name']} ({sp['mode']}): {len(todo)} of {len(seeds)} seeds to run")
        jobs = [(sp, s, out, args) for s in todo]
        if args.jobs > 1:
            with concurrent.futures.ProcessPoolExecutor(max_workers=args.jobs) as ex:
                for seed, stop, lims in ex.map(_seed_job, jobs):
                    print(f"  seed {seed}: {stop}; limits {lims}", flush=True)
        else:
            for job in jobs:
                seed, stop, lims = _seed_job(job)
                print(f"  seed {seed}: {stop}; limits {lims}", flush=True)

    res = [r for r in read_seeds(out) if r["seed"] in seeds]
    if not res:
        raise SystemExit("no finished seeds")
    n = sp["name"]
    paths = [os.path.join(out, f"{n}_{k}.csv") for k in ("limits", "steps", "wgs", "nodes")]
    write_csv(limit_rows(sp, res), paths[0])
    write_csv([s for r in res for s in r["steps"]], paths[1])
    write_csv([w for r in res for w in r["wgs"]], paths[2])
    write_csv([x for r in res for x in r["nodes"]], paths[3])
    ps.paper()
    paths += [survival(sp, res, os.path.join(out, f"{n}_survival.pdf")),
              utilization_plot(sp, res, os.path.join(out, f"{n}_utilization.pdf")),
              response_plot(sp, res, os.path.join(out, f"{n}_response.pdf")),
              e2e_plot(sp, res, os.path.join(out, f"{n}_e2e.pdf"))]
    if sp["mode"] == "data":
        paths.append(limits_plot(sp, res, os.path.join(out, f"{n}_limits.pdf")))
        paths.append(size_plot(sp, res, os.path.join(out, f"{n}_size.pdf")))
    summary(sp, res)
    for p in paths:
        if p:
            print("wrote", p)
    return 0


if __name__ == "__main__":
    sys.exit(main())

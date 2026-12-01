import os

import packing_study as pk


def test_groups():
    per = [2000, 5000, 2000, 20000]
    assert pk.groups(per, "one") == [(2000, 4)]
    assert pk.groups(per, "per_period") == [(2000, 2), (5000, 1), (20000, 1)]
    assert pk.groups(per, "per_variable") == [(2000, 1), (5000, 1), (2000, 1), (20000, 1)]


def test_run_and_plots(tmp_path):
    spec = tmp_path / "p.yaml"
    spec.write_text(f"name: p\nscenario: {os.path.abspath('scenario.yaml')}\nseeds: [1, 3]\n"
                    "periods: [2000, 5000, 10000, 20000]\ntype: Float\nvariables: {from: 4, to: 40, step: 12}\n")
    out = tmp_path / "out"
    assert pk.main([str(spec), "--out", str(out)]) == 0
    rows = pk.read_csv(str(out / "packing_results.csv"))
    assert len(rows) == 3 * 4 * 3                              # seeds x N x packings
    for r in rows:
        if r["packing"] == "one":
            assert r["n_wgs"] in ("1", 1)
    for f in ("packing_schedulability.pdf", "packing_worst_R.pdf"):
        assert (out / f).is_file()
    # same seed and N: the same variables, so per_variable has the most WGs
    at = {(r["seed"], r["N"], r["packing"]): r for r in rows}
    for s in (1, 2, 3):
        assert int(at[(s, 40, "per_variable")]["n_wgs"] or 40) >= int(at[(s, 40, "per_period")]["n_wgs"])
    assert pk.main([str(spec), "--out", str(out), "--plot-only"]) == 0

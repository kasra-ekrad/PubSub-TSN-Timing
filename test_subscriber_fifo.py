"""FIFO-based subscriber queue:
omega' = sum_{n != m} (floor((T'_m + J'_n) / T'_n) + 1) W'_n + floor((T'_m + J'_m) / T'_m) W'_m,
R^s = omega' + J'_m + W'_m."""
from fractions import Fraction
from types import SimpleNamespace as NS

import subscriber_rta as sr


def _sub(txs):
    return NS(k=1, transactions=[NS(m=i + 1, writer_group_id=g, p=1, rho=0, T=T, W=W)
                                 for i, (g, T, W) in enumerate(txs)])


def test_fifo_formula_by_hand():
    sub = _sub([(1, 10, 2), (2, 4, 1)])
    J = {1: 1, 2: 3}
    r1, r2 = sr.analyse_subscriber(sub, J, "fifo")
    # m = 1: (floor(13/4) + 1) * 1 + floor(11/10) * 2 = 4 + 2 = 6; R = 6 + 1 + 2 = 9
    assert r1.omega == [6] and r1.R == 9 and r1.status == "ok"
    # m = 2: (floor(5/10) + 1) * 2 + floor(7/4) * 1 = 2 + 1 = 3; R = 3 + 3 + 1 = 7 > 4
    assert r2.omega == [3] and r2.R == 7 and r2.status == "deadline_miss"


def test_fifo_overload_and_policy_check():
    sub = _sub([(1, 4, 3), (2, 4, 2)])
    assert all(r.status == "overload" for r in sr.analyse_subscriber(sub, {1: 0, 2: 0}, "fifo"))
    try:
        sr.analyse_subscriber(sub, {1: 0, 2: 0}, "edf")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown policy accepted")


def test_priority_is_the_default():
    sub = _sub([(1, 10, 2), (2, 4, 1)])
    J = {1: 0, 2: 0}
    assert [r.R for r in sr.analyse_subscriber(sub, J)] == [r.R for r in sr.analyse_subscriber(sub, J, "priority")]

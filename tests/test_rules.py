from datetime import date, datetime, timedelta

from amlinv.investigate import activity, graph
from amlinv.rules import RuleEngine, Tx
from amlinv.sample import CUSTOMERS, NAMES, internal_accounts, transactions
from amlinv.store import Store

T0 = datetime(2026, 1, 5, 9)


def tx(i, days, src, dst, amount, channel="ach", country=None, hours=0):
    return Tx(f"T{i}", T0 + timedelta(days=days, hours=hours), src, dst, int(amount * 100), channel, country)


def rules_for(events, internal=("A",)):
    e = RuleEngine(set(internal))
    return [a for t in events for a in e.on_event(t)]


def test_structuring_needs_three_deposits_in_ten_days():
    near = [tx(i, d, "CASH", "A", 9500, "cash_deposit") for i, d in enumerate((0, 3, 6))]
    assert [a.rule for a in rules_for(near)] == ["R1"]
    spread = [tx(i, d, "CASH", "A", 9500, "cash_deposit") for i, d in enumerate((0, 6, 12))]
    assert rules_for(spread) == []
    over = [tx(i, d, "CASH", "A", 10500, "cash_deposit") for i, d in enumerate((0, 1, 2))]
    assert rules_for(over) == []  # reported anyway; not structuring


def test_funnel_and_rapid_movement():
    ins = [tx(i, 0, f"P{i}", "A", 4500, hours=i) for i in range(6)]
    out = [tx(99, 1, "A", "X", 22000, "wire", "DE")]
    rules = [a.rule for a in rules_for(ins + out)]
    assert rules == ["R3", "R2"]


def test_round_trip_needs_three_hops_and_comparable_amounts():
    loop = [
        tx(1, 0, "A", "S1", 50000, "wire"),
        tx(2, 2, "S1", "S2", 49000, "wire"),
        tx(3, 4, "S2", "A", 48000, "wire"),
    ]
    a = rules_for(loop)
    assert [x.rule for x in a] == ["R5"] and a[0].facts["path"] == ["A", "S1", "S2", "A"]
    refund = [tx(1, 0, "A", "M", 500, "card"), tx(2, 1, "M", "A", 500, "card")]
    assert rules_for(refund) == []
    leak = [
        tx(1, 0, "A", "S1", 50000, "wire"),
        tx(2, 2, "S1", "S2", 10000, "wire"),
        tx(3, 4, "S2", "A", 9000, "wire"),
    ]
    assert rules_for(leak) == []


def test_high_risk_and_dormant():
    hr = [tx(1, 0, "A", "X", 6000, "wire", "IR"), tx(2, 20, "A", "X", 6000, "wire", "IR")]
    assert [a.rule for a in rules_for(hr)] == ["R4"]
    dormant = [tx(1, 0, "X", "A", 100), tx(2, 200, "X", "A", 60000, "wire", "US")]
    assert [a.rule for a in rules_for(dormant)] == ["R6"]


def test_alerts_fire_once_per_window():
    deposits = [tx(i, i, "CASH", "A", 9500, "cash_deposit") for i in range(6)]
    assert len(rules_for(deposits)) == 1


def test_sample_detection_precision():
    e = RuleEngine(internal_accounts())
    alerts = [a for t in transactions() for a in e.on_event(Tx.from_dict(t))]
    assert {a.account for a in alerts} == {"A-101", "A-202", "A-303", "A-404", "A-505", "A-606"}
    assert sorted(a.rule for a in alerts if a.account == "A-202") == ["R2", "R3", "R4"]


def test_activity_and_graph(tmp_path):
    s = Store(tmp_path / "x.db")
    s.load_reference(CUSTOMERS, NAMES)
    for t in transactions():
        s.add_tx(Tx.from_dict(t))
    a = activity(s, "A-202", date(2026, 12, 1), 30)
    assert a["ratio_to_expected"] > 10 and a["expected_monthly_minor"] == 200_000
    g = graph(s, "A-404", date(2026, 12, 1), 30, 2)
    pairs = {(e["from"], e["to"]) for e in g["edges"]}
    assert {("A-404", "EXT-SHELL1"), ("EXT-SHELL1", "EXT-SHELL2"), ("EXT-SHELL2", "A-404")} <= pairs

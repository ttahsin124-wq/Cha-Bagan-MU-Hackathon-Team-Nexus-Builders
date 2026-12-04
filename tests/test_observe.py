"""R1 checks on synthetic request sets shaped like scenarios A-D (statement Appendix A.3/A.5).
Numbers here are test inputs, not values the core knows about."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.adapters.config import load_policy
from tests.test_feature1 import CONFIG
from app.core.model import Request
from app.core.slo.compute import evaluate

START = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)  # 02:00 BST
END = START + timedelta(minutes=5)


def make(groups):
    """groups: list of (count, dict of Request field overrides). Spread evenly over 5 minutes."""
    rows = []
    for count, fields in groups:
        rows += [fields] * count
    n = len(rows)
    return [
        Request(id=f"R{i}", timestamp=START + timedelta(seconds=300 * i / n), route="/v1/payments/charge",
                service="payments-api", latency_ms=50,
                **{"outcome": "success", "attempt_number": 1, "is_canary": False, "mesh_rejected": False, **f})
        for i, f in enumerate(rows)
    ]


ERR = {"outcome": "error"}


@pytest.fixture
def policy():
    return load_policy("payments-api", CONFIG)


def test_pool_collapse_burns_142x_on_short_window(policy):  # scenario A
    ev = evaluate(make([(4260, ERR), (25740, {})]), policy, START, END)
    assert ev.error_rate == pytest.approx(0.142)
    assert ev.burn_rate == pytest.approx(142)
    t1 = ev.tiers[0]
    assert t1.short_burn == pytest.approx(142)
    assert t1.long_burn == pytest.approx(11.83, abs=0.01)  # errata #5: clean prior 55 min
    assert t1.long_coverage == pytest.approx(5 / 60)
    assert not t1.fires
    assert ev.budget_consumed == pytest.approx(4260 / 259200)  # Appendix C: 1.64%


def test_clean_history_flag_changes_the_page_decision(policy):
    reqs = make([(4260, ERR), (25740, {})])
    ev = evaluate(reqs, replace(policy, assume_clean_history=False), START, END)
    assert ev.tiers[0].long_burn == pytest.approx(142)
    assert ev.pages


def test_failing_canary_is_excluded_and_reported(policy):  # scenario B
    reqs = make([(4080, {**ERR, "is_canary": True}), (181, ERR), (25739, {})])
    ev = evaluate(reqs, policy, START, END)
    assert ev.error_rate == pytest.approx(181 / 25920)
    assert ev.burn_rate == pytest.approx(6.98, abs=0.01)
    assert not ev.pages
    canary = next(e for e in ev.exclusions if e.rule == "canary")
    assert canary.removed == 4080
    assert canary.error_rate_without_rule == pytest.approx(4261 / 30000)


def test_rate_limited_sheds_are_not_app_failures(policy):  # scenario C
    reqs = make([(9000, {"outcome": "rate_limited", "mesh_rejected": True}), (21000, {})])
    ev = evaluate(reqs, policy, START, END)
    assert ev.error_rate == 0
    shed = next(e for e in ev.exclusions if e.rule == "rate_limited")
    assert shed.removed == 9000
    assert shed.error_rate_without_rule == pytest.approx(0.3)


def test_retries_are_not_charged_twice(policy):  # scenario D
    reqs = make([(1200, ERR), (1200, {**ERR, "attempt_number": 2}),
                 (1200, {**ERR, "attempt_number": 3}), (28800, {})])
    ev = evaluate(reqs, policy, START, END)
    assert ev.total == 30000
    assert ev.error_rate == pytest.approx(0.04)
    retry = next(e for e in ev.exclusions if e.rule == "retry_attempt")
    assert retry.removed == 2400
    assert retry.error_rate_without_rule == pytest.approx(3600 / 32400)


def test_objective_change_recomputes_from_same_data(policy):
    reqs = make([(4260, ERR), (25740, {})])
    ev = evaluate(reqs, replace(policy, objective=0.99), START, END)
    assert ev.burn_rate == pytest.approx(14.2)


def test_unknown_exclusion_rule_is_rejected(policy):
    with pytest.raises(ValueError, match="unknown exclusion"):
        evaluate(make([(10, {})]), replace(policy, exclusions=("canry",)), START, END)


def test_unknown_service_is_not_mapped_to_a_near_name():
    with pytest.raises(KeyError, match="fx-rates-cache"):
        load_policy("fx-rates-cache", CONFIG)

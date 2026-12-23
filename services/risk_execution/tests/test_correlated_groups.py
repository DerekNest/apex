import csv

from risk_execution.correlated_groups import (
    DEFAULT_PAIRS_CSV,
    PAIR_BLACKLIST,
    CorrelatedGroupTracker,
    build_correlated_group_limits,
    is_blacklisted,
)


def test_blacklist_contains_real_curated_pairs():
    assert "O/AVB" in PAIR_BLACKLIST
    assert "EQR/ESS" in PAIR_BLACKLIST
    assert "C/PNC" in PAIR_BLACKLIST
    assert is_blacklisted("O/AVB")
    assert not is_blacklisted("GS/C")


def test_build_correlated_group_limits_covers_universe():
    limits = build_correlated_group_limits()
    scope_keys = {limit.scope_key for limit in limits}
    assert "GS" in scope_keys
    assert "PSX" in scope_keys
    assert all(limit.threshold == 2 for limit in limits)


def test_tracker_allows_within_cap():
    tracker = CorrelatedGroupTracker()
    assert tracker.would_breach(["GS", "C"]) is None
    tracker.record_open(["GS", "C"])
    assert tracker.current_utilization("GS") == 1


def test_tracker_blocks_beyond_cap():
    tracker = CorrelatedGroupTracker()
    tracker.record_open(["GS", "C"])  # GS/C pair
    tracker.record_open(["GS", "WFC"])  # GS/WFC pair -- GS now at 2, still ok to open
    assert tracker.current_utilization("GS") == 2

    # a third pair touching GS should breach the cap
    reason = tracker.would_breach(["GS", "BAC"])
    assert reason is not None
    assert "GS" in reason


def test_tracker_close_frees_up_capacity():
    tracker = CorrelatedGroupTracker()
    tracker.record_open(["GS", "C"])
    tracker.record_open(["GS", "WFC"])
    assert tracker.would_breach(["GS", "BAC"]) is not None

    tracker.record_close(["GS", "C"])
    assert tracker.current_utilization("GS") == 1
    assert tracker.would_breach(["GS", "BAC"]) is None


def test_tracker_ignores_tickers_outside_configured_universe():
    tracker = CorrelatedGroupTracker()
    # a ticker not in live_ranked_pairs.csv has no configured cap
    assert tracker.would_breach(["NOTATICKER", "ALSO_NOT"]) is None


def test_no_blacklisted_pair_in_the_traded_universe():
    with open(DEFAULT_PAIRS_CSV, newline="") as f:
        pairs = [row["pair"] for row in csv.DictReader(f)]
    assert pairs
    assert [p for p in pairs if is_blacklisted(p)] == []

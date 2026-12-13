from datetime import date

import pytest

from tools.backfill_dragon_king import build_plan, parse_args


def winner(day, user=1, group=-1, streak=None):
    return dict(
        group_id=group,
        stat_date=date(2026, 1, day),
        user_id=user,
        display_name="Alice",
        total=17,
        streak_days=streak,
    )


def test_bridge_gap_only_repairs_contiguous_wins():
    existing = [
        winner(1, streak=3),
        winner(4, streak=1),
        winner(5, streak=2),
        winner(6, user=2, streak=1),
        winner(7, streak=1),
    ]
    inserts, repairs = build_plan([winner(3), winner(2)], existing)
    assert [row[-1] for row in inserts] == [4, 5]
    assert repairs == [(-1, date(2026, 1, 4), 1, 6), (-1, date(2026, 1, 5), 1, 7)]


def test_gap_and_group_boundary_break_streak():
    inserts, repairs = build_plan(
        [winner(3), winner(4, user=2), winner(5, user=2, group=-2)],
        [winner(1, streak=3), winner(7, user=2, group=-2, streak=1)],
    )
    assert [row[-1] for row in inserts] == [1, 1, 1]
    assert not repairs


def test_backfill_defaults_and_filters():
    args = parse_args([])
    assert not args.apply and not args.repair_streaks
    args = parse_args(
        ["--group-id", "-1", "--group-id", "-2", "--apply", "--repair-streaks"]
    )
    assert args.group_id == [-1, -2] and args.apply and args.repair_streaks
    with pytest.raises(SystemExit):
        parse_args(["--from-date", "2026-01-02", "--to-date", "2026-01-01"])
    with pytest.raises(SystemExit):
        parse_args(["--apply", "--dry-run"])

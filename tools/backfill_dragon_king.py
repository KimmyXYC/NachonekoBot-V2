"""一次性补齐已结束统计日的龙王记录。默认只读，不触发机器人推送。"""

import argparse
import asyncio
from collections import Counter
import datetime as dt
from pathlib import Path

import asyncpg
import yaml


# 不按当前开关过滤：即使群已关闭统计，也可以补齐以前采集的发言。
# 使用当前群分界小时和龙王时区。旧库未记录历次分界设置，缺省为北京时间 04:00。
WINNERS_SQL = """
WITH groups AS (
    SELECT DISTINCT group_id FROM speech_stats
    WHERE group_id < 0 AND ($1::bigint[] IS NULL OR group_id = ANY($1))
), config AS (
    SELECT g.group_id, COALESCE(s.stats_cutoff_hour, 4) * INTERVAL '1 hour' AS cutoff,
           COALESCE(tz.name, 'Asia/Shanghai') AS zone
    FROM groups g LEFT JOIN setting s USING (group_id)
    LEFT JOIN scheduled_jobs j
      ON j.group_id = g.group_id AND j.job_name = 'stats.dragon_king'
    LEFT JOIN pg_timezone_names tz ON tz.name = j.timezone
), periods AS (
    SELECT ss.group_id, ss.user_id, ss.display_name, ss.count,
           ((ss.hour AT TIME ZONE c.zone) - c.cutoff)::date AS stat_date,
           (($4::timestamptz AT TIME ZONE c.zone) - c.cutoff)::date AS current_day
    FROM speech_stats ss JOIN config c USING (group_id)
), totals AS (
    SELECT p.group_id, p.stat_date, p.user_id,
           MAX(p.display_name) AS display_name, SUM(p.count)::int AS total
    FROM periods p
    WHERE p.stat_date < p.current_day
      AND ($2::date IS NULL OR p.stat_date >= $2)
      AND ($3::date IS NULL OR p.stat_date <= $3)
      AND NOT EXISTS (
          SELECT 1 FROM dragon_king_daily d
          WHERE d.group_id = p.group_id AND d.stat_date = p.stat_date
      )
    GROUP BY p.group_id, p.stat_date, p.user_id
)
SELECT DISTINCT ON (group_id, stat_date)
       group_id, stat_date, user_id, display_name, total
FROM totals WHERE total > 0
ORDER BY group_id, stat_date, total DESC, display_name, user_id
"""

INSERT_MISSING_SQL = """
INSERT INTO dragon_king_daily (group_id, stat_date, user_id, display_name, total, streak_days)
VALUES ($1, $2, $3, $4, $5, $6)
ON CONFLICT (group_id, stat_date) DO NOTHING
"""

REPAIR_SQL = """
UPDATE dragon_king_daily SET streak_days = $4
WHERE group_id = $1 AND stat_date = $2 AND user_id = $3
"""


def build_plan(winners, existing):
    """沿用已有赢家，只有补入的日期及其连续后继需要重新计算。"""
    inserts, repairs = [], []
    previous = {}
    for row in sorted(
        [*existing, *winners], key=lambda r: (r["group_id"], r["stat_date"])
    ):
        gid, day, uid = row["group_id"], row["stat_date"], row["user_id"]
        old = row.get("streak_days")
        prior = previous.get(gid)
        consecutive = (
            prior and prior[0] == day - dt.timedelta(days=1) and prior[1] == uid
        )
        affected = old is None or (consecutive and prior[3])
        if affected:
            streak = prior[2] + 1 if consecutive else 1
            if old is None:
                inserts.append(
                    (gid, day, uid, row["display_name"], row["total"], streak)
                )
            elif old != streak:
                repairs.append((gid, day, uid, streak))
        else:
            streak = old
        previous[gid] = (day, uid, streak, affected)
    return inserts, repairs


async def backfill(conn, args):
    async with conn.transaction(isolation="repeatable_read", readonly=not args.apply):
        now = await conn.fetchval("SELECT CURRENT_TIMESTAMP")
        winners = await conn.fetch(
            WINNERS_SQL, args.group_id, args.from_date, args.to_date, now
        )
        groups = Counter(r["group_id"] for r in winners)
        if not groups:
            print("没有需要补算的已结束统计日。")
            return
        existing = await conn.fetch(
            """SELECT group_id, stat_date, user_id, streak_days
               FROM dragon_king_daily WHERE group_id = ANY($1::bigint[])""",
            list(groups),
        )
        inserts, repairs = build_plan(winners, existing)
        changes = Counter(r[0] for r in repairs)
        for gid, count in groups.items():
            print(f"群 {gid}：缺失 {count} 天，影响后续连任 {changes[gid]} 条")
        print(
            f"共 {len(groups)} 个群，待新增 {len(inserts)} 条，关联连任修正 {len(repairs)} 条。"
        )
        if repairs and not args.repair_streaks:
            print(
                "未选择修正。若需同步更新后续连任，请在首次写入时加 --repair-streaks。"
            )
        if not args.apply:
            print("仅预览，未写入。确认后添加 --apply 执行。")
            return
        await conn.executemany(INSERT_MISSING_SQL, inserts)
        if args.repair_streaks and repairs:
            await conn.executemany(REPAIR_SQL, repairs)
    print(
        f"已提交：新增 {len(inserts)} 条，修正连任 {len(repairs) if args.repair_streaks else 0} 条。"
    )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--group-id",
        action="append",
        type=int,
        help="指定群 ID，可重复。默认所有有历史发言的群",
    )
    parser.add_argument(
        "--from-date", type=dt.date.fromisoformat, help="起始统计日（含），YYYY-MM-DD"
    )
    parser.add_argument(
        "--to-date", type=dt.date.fromisoformat, help="结束统计日（含），YYYY-MM-DD"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="提交写入，默认仅预览")
    mode.add_argument("--dry-run", action="store_true", help="只读预览（默认）")
    policy = parser.add_mutually_exclusive_group()
    policy.add_argument(
        "--missing-only", action="store_true", help="只插入缺失记录（默认）"
    )
    policy.add_argument(
        "--repair-streaks",
        action="store_true",
        help="同时修正缺口后同一人连续获胜的连任天数，可能延伸到结束日期之后",
    )
    args = parser.parse_args(argv)
    if args.from_date and args.to_date and args.from_date > args.to_date:
        parser.error("--from-date 不能晚于 --to-date")
    return args


async def main():
    args = parse_args()
    config = Path(__file__).resolve().parents[1] / "conf_dir" / "config.yaml"
    db = yaml.safe_load(config.read_text(encoding="utf-8"))["database"]
    conn = await asyncpg.connect(
        host=db["host"],
        port=int(db["port"]),
        user=db["user"],
        password=db["password"],
        database=db["dbname"],
    )
    try:
        await backfill(conn, args)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())

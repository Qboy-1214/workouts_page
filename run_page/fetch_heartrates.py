#!/usr/bin/env python3
"""Fetch heart-rate streams for activities and cache them in the repo.

Strava 的逐点心率需要按活动单独调用 streams API——本脚本只为 data.db 里
有平均心率且尚未缓存的活动拉取 time + heartrate + moving 三条 stream，
结果 gzip 压缩后写入 run_page/heartrate_cache.json.gz（随 "Push new runs"
提交进仓库，和 elevation_cache.json 一样）。首次运行要补全部历史活动，
之后每次只补新活动；中途失败或触发限流时会先保存已抓到的部分，
下一次运行从缓存继续。

缓存格式:
    {"version": 1, "activities": {"<run_id>": {"time": [...],
     "heartrate": [...], "moving": [...]}}}
没有心率 stream 的活动记为 {"missing": true}，避免每次重复请求。

Usage:
    python run_page/fetch_heartrates.py <client_id> <client_secret> <refresh_token>
    python run_page/fetch_heartrates.py <client_id> <client_secret> <refresh_token> --limit 5
"""

import argparse
import gzip
import json
import os
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

CACHE_FILE = os.path.join(HERE, "heartrate_cache.json.gz")
DB_FILE = os.path.join(HERE, "data.db")
STREAM_TYPES = ["time", "heartrate", "moving"]
SAVE_EVERY = 20


def load_cache(path=CACHE_FILE):
    """Return the {run_id: entry} dict, empty when no usable cache exists."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return {}
    if isinstance(payload, dict):
        activities = payload.get("activities")
        if isinstance(activities, dict):
            return activities
    return {}


def save_cache(cache, path=CACHE_FILE):
    payload = {"version": 1, "activities": cache}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    tmp_path = path + ".tmp"
    with open(tmp_path, "wb") as f:
        # mtime=0 keeps the bytes deterministic for identical content,
        # so git only sees a change when the data actually changed.
        f.write(gzip.compress(raw, mtime=0))
    os.replace(tmp_path, path)


def _stream_data(streams, name):
    """兼容 stravalib 0.10（dict）与 2.x（StreamSet 属性访问）两种返回形态"""
    if streams is None:
        return None
    if isinstance(streams, dict):
        stream = streams.get(name)
    else:
        stream = getattr(streams, name, None)
    if stream is None:
        return None
    data = getattr(stream, "data", stream)
    return list(data) if data is not None else None


def extract_heartrate(streams):
    """Normalize one activity's streams into a cache entry, or None.

    Returns None when the activity has no heartrate stream. The time and
    moving series are truncated to the heartrate length when present, so
    all series in an entry line up point for point.
    """
    heartrate = _stream_data(streams, "heartrate")
    if not heartrate:
        return None
    try:
        heartrate = [int(round(float(v))) for v in heartrate]
    except (TypeError, ValueError):
        return None
    entry = {"heartrate": heartrate}

    time_series = _stream_data(streams, "time")
    if time_series:
        try:
            entry["time"] = [int(round(float(v))) for v in time_series][
                : len(heartrate)
            ]
        except (TypeError, ValueError):
            pass

    moving = _stream_data(streams, "moving")
    if moving:
        entry["moving"] = [1 if v else 0 for v in moving][: len(heartrate)]

    # Keep a stable key order in the cache file.
    return {key: entry[key] for key in ("time", "heartrate", "moving") if key in entry}


def load_activity_rows(db_path=DB_FILE):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT run_id, name FROM activities "
            "WHERE average_heartrate IS NOT NULL AND average_heartrate > 0 "
            "ORDER BY start_date_local DESC"
        ).fetchall()
    finally:
        conn.close()


def _is_rate_limit(error):
    return type(error).__name__ == "RateLimitExceeded" or getattr(
        error, "status_code", None
    ) == 429


def fetch_missing(client, rows, cache, limit=None, sleep_seconds=0.4, save=None):
    """Fetch streams for rows not yet in cache. Returns a stats dict.

    Progress is saved through the optional save callback every SAVE_EVERY
    activities and once more before returning, including after a rate
    limit stops the run early.
    """
    todo = [row for row in rows if str(row[0]) not in cache]
    if limit is not None:
        todo = todo[:limit]
    stats = {"todo": len(todo), "fetched": 0, "missing": 0, "failed": 0,
             "rate_limited": False}

    for i, (run_id, name) in enumerate(todo):
        try:
            streams = client.get_activity_streams(
                int(run_id), types=STREAM_TYPES
            )
        except Exception as e:  # noqa: BLE001
            if _is_rate_limit(e):
                stats["rate_limited"] = True
                print(f"[heartrate] 触发 Strava 限流，先保存进度，下次继续: {e}")
                break
            stats["failed"] += 1
            print(f"[heartrate] {run_id} 失败: {type(e).__name__}: {e}")
        else:
            entry = extract_heartrate(streams)
            if entry is None:
                cache[str(run_id)] = {"missing": True}
                stats["missing"] += 1
            else:
                cache[str(run_id)] = entry
                stats["fetched"] += 1
        if save is not None and (i + 1) % SAVE_EVERY == 0:
            save(cache)
            print(
                f"[heartrate] 进度 {i + 1}/{len(todo)}, "
                f"成功 {stats['fetched']}, 无心率 {stats['missing']}, "
                f"失败 {stats['failed']}"
            )
        if sleep_seconds:
            time.sleep(sleep_seconds)

    if save is not None and (stats["fetched"] or stats["missing"]):
        save(cache)
    return stats


def main():
    parser = argparse.ArgumentParser(
        description="Cache Strava heart-rate streams into heartrate_cache.json.gz"
    )
    parser.add_argument("client_id")
    parser.add_argument("client_secret")
    parser.add_argument("refresh_token")
    parser.add_argument(
        "--limit", type=int, default=None,
        help="only fetch this many uncached activities (for testing)",
    )
    parser.add_argument("--sleep", type=float, default=0.4,
                        help="seconds to wait between API calls")
    args = parser.parse_args()

    from utils import make_strava_client

    cache = load_cache()
    rows = load_activity_rows()
    todo_count = sum(1 for row in rows if str(row[0]) not in cache)
    print(
        f"[heartrate] 有心率活动 {len(rows)} 条, 已缓存 {len(cache)} 条, "
        f"待抓取 {todo_count} 条"
    )
    if todo_count == 0:
        print("[heartrate] 缓存已完整，无需抓取")
        return 0

    client = make_strava_client(args.client_id, args.client_secret, args.refresh_token)
    stats = fetch_missing(
        client, rows, cache,
        limit=args.limit, sleep_seconds=args.sleep, save=save_cache,
    )
    print(
        f"[heartrate] 完成: 新增 {stats['fetched']}, 无心率 {stats['missing']}, "
        f"失败 {stats['failed']}, 缓存共 {len(cache)} 条 -> {CACHE_FILE}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

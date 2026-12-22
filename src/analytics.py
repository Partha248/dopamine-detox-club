"""Job 6: Performance Tracker & Self-Learning Loop for Dopamine Detox Club.

Every 24h and 72h after publishing, pulls KPIs from official APIs:
- YouTube Data API v3 + YouTube Analytics API
- Meta Graph API (Instagram Reels Insights + Facebook Reels)

Applies viral strategist rules:
- Retention at 3s < 50%  -> Flag HOOK FAILED (penalized in future trend selection)
- Share rate >= 2% or Save rate >= 3% -> Flag DOUBLE DOWN (boosted in learnings.md)

Outputs:
- /data/analytics_history.json
- /data/learnings.md (live feedback loop read by trend_hunter.py & script_writer.py)
- /reports/YYYY-Www_weekly.md (when invoked with --mode weekly)
"""

from __future__ import annotations

import argparse
import os
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from src.utils import (
    DATA_DIR,
    REPORTS_DIR,
    ensure_dirs,
    get_logger,
    load_config,
    notify_discord,
    now_eastern,
    now_utc,
    read_json,
    write_json,
)

logger = get_logger("analytics")
GRAPH_BASE = "https://graph.facebook.com/v21.0"


def _build_yt_clients():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    client_id = os.getenv("YT_CLIENT_ID", "").strip()
    client_secret = os.getenv("YT_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("YT_REFRESH_TOKEN", "").strip()
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError("Missing YouTube OAuth secrets.")

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=[
            "https://www.googleapis.com/auth/youtube.readonly",
            "https://www.googleapis.com/auth/yt-analytics.readonly",
        ],
    )
    creds.refresh(Request())
    yt_data = build("youtube", "v3", credentials=creds, cache_discovery=False)
    yt_analytics = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
    return yt_data, yt_analytics


def fetch_youtube_metrics(post: dict[str, Any]) -> dict[str, Any]:
    """Fetch core video metrics + Analytics API retention/shares/subscribers."""
    yt_data, yt_analytics = _build_yt_clients()
    video_id = post["post_id"]
    metrics: dict[str, Any] = {
        "views": 0, "likes": 0, "comments": 0, "shares": 0, "saves": 0,
        "subscribers_gained": 0, "avg_view_duration_s": 0.0,
        "retention_avg_pct": 0.0, "retention_3s_pct": None, "ctr_pct": None,
    }

    stats_resp = yt_data.videos().list(part="statistics", id=video_id).execute()
    items = stats_resp.get("items", [])
    if items:
        s = items[0].get("statistics", {})
        metrics["views"] = int(s.get("viewCount", 0))
        metrics["likes"] = int(s.get("likeCount", 0))
        metrics["comments"] = int(s.get("commentCount", 0))

    # YouTube Analytics API query (may lag ~24-48h behind Data API)
    start_date = post.get("published_at", "2024-01-01")[:10]
    end_date = now_utc().strftime("%Y-%m-%d")
    try:
        rep = yt_analytics.reports().query(
            ids="channel==MINE",
            startDate=start_date,
            endDate=end_date,
            filters=f"video=={video_id}",
            metrics="views,averageViewDuration,averageViewPercentage,shares,subscribersGained",
        ).execute()
        rows = rep.get("rows", [])
        if rows:
            row = rows[0]
            metrics["views"] = max(metrics["views"], int(row[0] or 0))
            metrics["avg_view_duration_s"] = round(float(row[1] or 0.0), 1)
            metrics["retention_avg_pct"] = round(float(row[2] or 0.0), 1)
            metrics["shares"] = int(row[3] or 0)
            metrics["subscribers_gained"] = int(row[4] or 0)
    except Exception as exc:
        logger.warning("YT Analytics query lagged/unavailable for %s: %s", video_id, exc)

    # Attempt 3-second retention curve lookup
    try:
        curve = yt_analytics.reports().query(
            ids="channel==MINE",
            startDate=start_date,
            endDate=end_date,
            dimensions="elapsedVideoTimeRatio",
            filters=f"video=={video_id}",
            metrics="audienceWatchRatio",
        ).execute()
        rows = curve.get("rows", [])
        if rows:
            # First bucket (~1-5% into a 30-60s Short) approximates the 3s hold
            metrics["retention_3s_pct"] = round(float(rows[0][1]) * 100.0, 1)
    except Exception:
        pass

    return metrics


def fetch_instagram_metrics(post: dict[str, Any]) -> dict[str, Any]:
    """Fetch Instagram Reel Insights via official Meta Graph API."""
    token = os.getenv("META_ACCESS_TOKEN", "").strip()
    media_id = post["post_id"]
    if not token:
        raise RuntimeError("Missing META_ACCESS_TOKEN.")

    metrics: dict[str, Any] = {
        "views": 0, "likes": 0, "comments": 0, "shares": 0, "saves": 0,
        "subscribers_gained": 0, "avg_view_duration_s": 0.0,
        "retention_avg_pct": 0.0, "retention_3s_pct": None, "ctr_pct": None,
    }
    resp = requests.get(
        f"{GRAPH_BASE}/{media_id}/insights",
        params={
            "metric": "plays,reach,likes,comments,shares,saved,ig_reels_avg_watch_time",
            "access_token": token,
        },
        timeout=20,
    )
    resp.raise_for_status()
    for item in resp.json().get("data", []):
        name = item.get("name")
        val = (item.get("values") or [{}])[0].get("value", 0)
        if name == "plays":
            metrics["views"] = int(val or 0)
        elif name == "likes":
            metrics["likes"] = int(val or 0)
        elif name == "comments":
            metrics["comments"] = int(val or 0)
        elif name == "shares":
            metrics["shares"] = int(val or 0)
        elif name == "saved":
            metrics["saves"] = int(val or 0)
        elif name == "ig_reels_avg_watch_time":
            metrics["avg_view_duration_s"] = round(float(val or 0) / 1000.0, 1)
    return metrics


def evaluate_performance(metrics: dict[str, Any], cfg: dict[str, Any]) -> list[str]:
    """Classify each video snapshot with actionable strategist flags."""
    a_cfg = cfg["analytics"]
    flags: list[str] = []
    views = max(int(metrics.get("views", 0)), 1)
    share_rate = (metrics.get("shares", 0) / views) * 100.0
    save_rate = (metrics.get("saves", 0) / views) * 100.0
    ret_3s = metrics.get("retention_3s_pct")
    ret_avg = metrics.get("retention_avg_pct", 0.0)

    if ret_3s is not None and ret_3s < float(a_cfg["hook_fail_retention_3s_pct"]):
        flags.append("HOOK_FAILED")
    if share_rate >= float(a_cfg["high_share_rate_pct"]):
        flags.append("HIGH_SHARE_WINNER")
    if save_rate >= float(a_cfg["high_save_rate_pct"]):
        flags.append("HIGH_SAVE_WINNER")
    if ret_avg >= float(a_cfg["high_retention_avg_pct"]):
        flags.append("STRONG_RETENTION")
    if not flags:
        flags.append("MONITORING")
    return flags


def update_learnings_md(history: list[dict[str, Any]]) -> None:
    """Refresh /data/learnings.md so future topic hunting & scripts improve automatically."""
    path = DATA_DIR / "learnings.md"
    winners: list[str] = []
    failures: list[str] = []
    notes: list[str] = []

    for snap in history[-40:]:
        topic = snap.get("topic", "Unknown")
        flags = snap.get("flags", [])
        m = snap.get("metrics", {})
        platform = snap.get("platform", "")
        window = snap.get("window_hours", 0)

        if "HIGH_SHARE_WINNER" in flags or "HIGH_SAVE_WINNER" in flags or "STRONG_RETENTION" in flags:
            winners.append(f"- **{topic}** ({platform}, {window}h — {m.get('views', 0)} views, {m.get('shares', 0)} shares, {m.get('saves', 0)} saves)")
        if "HOOK_FAILED" in flags:
            failures.append(f"- **{topic}** ({platform}, {window}h — 3s retention `{m.get('retention_3s_pct')}%` — rewrite opening hook)")
        notes.append(f"- `{snap.get('checked_at', '')[:10]}` [{platform} {window}h] {topic}: `{m.get('views', 0)}` views | flags: `{', '.join(flags)}`")

    content = [
        "# Dopamine Detox Club — Self-Learning Playbook",
        "",
        "> Updated automatically by `src/analytics.py`. Read by `src/trend_hunter.py` and `src/script_writer.py`.",
        "",
        "### Winning Pillars (Boost Weight)",
        *(list(dict.fromkeys(winners))[-10:] or [
            "- **Phone / Doomscroll Detox:** Concrete damage + short challenge (7 days, 30 days)",
            "- **Brain Reset & Signs:** Self-diagnosis hooks (3 signs your brain is fried)",
            "- **Monk Mode / 5AM Reset:** Actionable protocol for students & remote workers",
        ]),
        "",
        "### Failed Patterns (Penalize / Avoid)",
        *(list(dict.fromkeys(failures))[-10:] or [
            "- _No data yet — will auto-populate once 3s retention < 50% events are recorded._"
        ]),
        "",
        "## Recent Performance Notes",
        *(notes[-12:] or ["- _No live snapshots logged yet._"]),
        "",
    ]
    path.write_text("\n".join(content), encoding="utf-8")


def write_weekly_report(history: list[dict[str, Any]], tz_name: str) -> Path:
    """Create /reports/YYYY-Www_weekly.md summarizing winners, flops, and next pillars."""
    week_label = now_eastern(tz_name).strftime("%Y-W%W")
    report_path = REPORTS_DIR / f"{week_label}_weekly.md"

    recent = history[-30:]
    ranked = sorted(recent, key=lambda s: s.get("metrics", {}).get("views", 0), reverse=True)
    winners = [s for s in ranked if any(f in s.get("flags", []) for f in ("HIGH_SHARE_WINNER", "HIGH_SAVE_WINNER", "STRONG_RETENTION"))]
    flops = [s for s in ranked if "HOOK_FAILED" in s.get("flags", [])]

    voice_counts = Counter(s.get("voice", "unknown") for s in winners if s.get("voice"))
    dur_counts = Counter(s.get("duration_label", "unknown") for s in winners if s.get("duration_label"))

    # Extract top recurring keywords from winning topics for next week's pillars
    stop = {"your", "this", "that", "with", "from", "into", "what", "days", "here", "the", "and", "for"}
    kw_counts: Counter[str] = Counter()
    for w in winners:
        for tok in re.findall(r"[a-z]+", w.get("topic", "").lower()):
            if len(tok) >= 4 and tok not in stop:
                kw_counts[tok] += 1

    lines = [
        f"# Weekly Growth Strategy Report — {week_label}",
        "",
        f"**Snapshots Analyzed:** {len(recent)}",
        f"**Top Performing Voice:** `{voice_counts.most_common(1)[0][0] if voice_counts else 'gathering data'}`",
        f"**Top Performing Cut Length:** `{dur_counts.most_common(1)[0][0] if dur_counts else 'gathering data'}`",
        "",
        "## What Worked (Double Down)",
        *([f"- {s['topic']} (`{s['platform']}`, `{s['metrics'].get('views', 0)}` views, `{', '.join(s['flags'])}`)" for s in winners[:5]] or ["- _Not enough live winner data yet._"]),
        "",
        "## What Flopped (Hook Audit)",
        *([f"- {s['topic']} (`{s['platform']}`, 3s retention `{s['metrics'].get('retention_3s_pct')}%`)" for s in flops[:5]] or ["- _Zero hook failures logged this week._"]),
        "",
        "## Next Week's Recommended Content Pillars",
        *(
            [f"- Expand on **{kw.title()}** angles (appeared in `{cnt}` winning posts)" for kw, cnt in kw_counts.most_common(4)]
            if kw_counts
            else [
                "- **Phone & Doomscroll Detox** (high share potential in US/UK)",
                "- **3 Signs / Self-Diagnosis Hooks** (save + comment magnet)",
                "- **Monk Mode / 24h Reset Protocols** (deep watch-time anchor)",
            ]
        ),
        "",
    ]
    report_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Saved weekly report -> %s", report_path)
    return report_path


def run(mode: str = "daily", dry_run: bool = False) -> dict[str, Any]:
    ensure_dirs()
    cfg = load_config()
    tz_name = cfg.get("timezone", "America/New_York")
    posts = read_json(DATA_DIR / "posts_log.json", default=[])
    history = read_json(DATA_DIR / "analytics_history.json", default=[])
    windows = [int(w) for w in cfg["analytics"]["check_windows_hours"]]

    already_checked = {(h.get("post_id"), h.get("window_hours")) for h in history}
    new_snapshots = 0

    if not dry_run:
        now = now_utc()
        for post in posts:
            if post.get("status") != "published":
                continue
            try:
                pub_dt = datetime.fromisoformat(post["published_at"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            age_hours = (now - pub_dt).total_seconds() / 3600.0
            for w in windows:
                if age_hours < w or (post["post_id"], w) in already_checked:
                    continue
                platform = post.get("platform")
                try:
                    if platform == "youtube":
                        metrics = fetch_youtube_metrics(post)
                    elif platform == "instagram":
                        metrics = fetch_instagram_metrics(post)
                    else:
                        continue
                except Exception as exc:
                    logger.warning("Metrics fetch failed for %s %s: %s", platform, post["post_id"], exc)
                    continue

                flags = evaluate_performance(metrics, cfg)
                snap = {
                    "post_id": post["post_id"],
                    "platform": platform,
                    "window_hours": w,
                    "topic": post.get("topic", ""),
                    "voice": post.get("voice", ""),
                    "duration_label": post.get("duration_label", ""),
                    "checked_at": now.isoformat(),
                    "metrics": metrics,
                    "flags": flags,
                }
                history.append(snap)
                already_checked.add((post["post_id"], w))
                new_snapshots += 1

        if new_snapshots:
            write_json(DATA_DIR / "analytics_history.json", history[-500:])
            update_learnings_md(history)
    else:
        logger.info("[DRY RUN] Skipping live API analytics calls. Posts tracked: %d", len(posts))

    weekly_path = None
    if mode == "weekly":
        weekly_path = str(write_weekly_report(history, tz_name))
        if not dry_run:
            notify_discord(f"Weekly report ready: `{weekly_path}`", title="Job 6: Weekly Growth Report")

    logger.info("Analytics run complete (mode=%s, new_snapshots=%d).", mode, new_snapshots)
    return {"mode": mode, "new_snapshots": new_snapshots, "weekly_report": weekly_path}


def main() -> None:
    parser = argparse.ArgumentParser(description="Job 6: Performance Tracker & Self-Learning Loop")
    parser.add_argument("--mode", choices=["daily", "weekly"], default="daily")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(mode=args.mode, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

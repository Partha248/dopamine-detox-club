"""Job 1: Viral Topic Hunter for Dopamine Detox Club.

Scans:
1. YouTube Data API v3 — mostPopular (US & GB, 1 quota unit each)
2. YouTube Data API v3 — niche search last 48h (US & GB, capped at max_yt_search_calls)
3. Google Trends US & GB via pytrends (interest_over_time + rising related queries)

Scores every candidate 0-100 across:
- Curiosity Gap (25%)
- Pain Point (25%)
- Shareability (20%)
- Search Volume (15%)
- Low Competition (15%)

Applies self-learning boosts/penalties from /data/learnings.md and 30-day
deduplication from /data/seen_topics.json.

Outputs:
- /reports/YYYY-MM-DD_topics.md
- /data/today_topics.json (consumed by script_writer.py)
"""

from __future__ import annotations

import argparse
import math
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.utils import (
    DATA_DIR,
    REPORTS_DIR,
    ensure_dirs,
    get_logger,
    load_config,
    notify_discord,
    now_utc,
    read_json,
    retry,
    today_str,
    write_json,
)

logger = get_logger("trend_hunter")

# High-converting keyword lexicons tuned for USA (70%) + UK (30%), ages 18-34
CURIOSITY_WORDS = {
    "secret", "truth", "actually", "quietly", "shocking", "nobody", "why",
    "happens", "results", "before", "after", "real", "tested", "tried", "quit",
    "days", "hours", "mistake", "ruining", "rewire", "science", "signs", "hidden",
    "stop", "never", "rule", "protocol", "reset", "experiment", "changed",
}
PAIN_WORDS = {
    "addiction", "addicted", "destroyed", "destroying", "fried", "brain", "fog",
    "burnout", "lazy", "procrastination", "distracted", "scroll", "scrolling",
    "doomscroll", "shorts", "reels", "tiktok", "phone", "tired", "numb", "anxious",
    "focus", "attention", "span", "cant", "can't", "motivation", "dopamine",
    "exhausted", "overstimulated", "lonely", "stressed", "insomnia", "bedtime",
}
SHARE_WORDS = {
    "sign", "signs", "reset", "challenge", "detox", "monk", "mode", "5am",
    "routine", "guide", "step", "steps", "fix", "hack", "habit", "habits",
    "students", "remote", "creators", "protocol", "test", "quiz", "pov",
    "checklist", "framework", "rules", "30", "7", "24", "hour", "day",
}

# Niche relevance filter so generic YouTube Trending videos don't hijack the channel
NICHE_TERMS = {
    "dopamine", "focus", "discipline", "phone", "screen", "scroll", "shorts",
    "reels", "attention", "monk", "deep work", "brain", "reset", "detox",
    "productivity", "study", "procrastination", "habit", "morning", "5am",
    "burnout", "anxiety", "sleep", "boredom", "social media", "tiktok", "mind",
}

# Curated high-retention evergreen backlog (used only when live APIs return too few >=80 topics)
EVERGREEN_BACKLOG = [
    {
        "topic": "Your Phone Is Destroying Your Dopamine in 7 Days",
        "source": "evergreen_backlog",
        "region": "US/GB",
        "search_momentum": 78,
        "competition_ratio": 0.35,
    },
    {
        "topic": "I Quit Shorts and Reels for 30 Days — Honest Brain Results",
        "source": "evergreen_backlog",
        "region": "US/GB",
        "search_momentum": 84,
        "competition_ratio": 0.30,
    },
    {
        "topic": "3 Signs Your Brain Is Fried From Doomscrolling",
        "source": "evergreen_backlog",
        "region": "US/GB",
        "search_momentum": 82,
        "competition_ratio": 0.28,
    },
    {
        "topic": "US Students Are Doing This 5AM Brain Reset to Fix Focus",
        "source": "evergreen_backlog",
        "region": "US",
        "search_momentum": 76,
        "competition_ratio": 0.25,
    },
    {
        "topic": "The 24-Hour Monk Mode Reset That Fixes Procrastination",
        "source": "evergreen_backlog",
        "region": "US/GB",
        "search_momentum": 80,
        "competition_ratio": 0.32,
    },
    {
        "topic": "Why You Feel Exhausted After Doing Nothing All Day",
        "source": "evergreen_backlog",
        "region": "US/GB",
        "search_momentum": 86,
        "competition_ratio": 0.29,
    },
    {
        "topic": "How 10 Minutes of Boredom Rewires Your Attention Span",
        "source": "evergreen_backlog",
        "region": "US/GB",
        "search_momentum": 72,
        "competition_ratio": 0.22,
    },
    {
        "topic": "Stop Checking Your Phone First Thing — Do This 3-Step Fix",
        "source": "evergreen_backlog",
        "region": "US/GB",
        "search_momentum": 79,
        "competition_ratio": 0.30,
    },
]


@dataclass
class ScoredTopic:
    topic: str
    total_score: float
    curiosity_gap: float
    pain_point: float
    shareability: float
    search_volume: float
    low_competition: float
    learning_adjustment: float
    source: str
    region: str
    viral_angle: str
    hook: str
    us_uk_rationale: str
    reference_urls: list[str] = field(default_factory=list)


def _tokenize(text: str) -> set[str]:
    """Lowercase alphanumeric word tokens for scoring and dedup."""
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _is_duplicate(topic: str, seen_entries: list[dict[str, Any]], dedup_days: int) -> bool:
    """Return True if a very similar topic was used within `dedup_days`."""
    cutoff = now_utc() - timedelta(days=dedup_days)
    t_tokens = _tokenize(topic)
    if not t_tokens:
        return True
    for entry in seen_entries:
        try:
            ts = datetime.fromisoformat(entry["date"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if ts < cutoff:
            continue
        s_tokens = _tokenize(entry.get("topic", ""))
        if not s_tokens:
            continue
        overlap = len(t_tokens & s_tokens) / max(len(t_tokens | s_tokens), 1)
        if overlap >= 0.60:
            return True
    return False


def _load_learning_signals(learnings_path: Path) -> tuple[set[str], set[str]]:
    """Extract boost and penalty keyword hints from data/learnings.md."""
    boost_terms: set[str] = set()
    penalty_terms: set[str] = set()
    if not learnings_path.exists():
        return boost_terms, penalty_terms

    text = learnings_path.read_text(encoding="utf-8")
    section = ""
    for line in text.splitlines():
        lower = line.lower().strip()
        if lower.startswith("### winning pillars") or lower.startswith("## winning"):
            section = "boost"
            continue
        if lower.startswith("### failed patterns") or lower.startswith("## failed"):
            section = "penalty"
            continue
        if lower.startswith("## ") or lower.startswith("### "):
            section = ""
            continue
        if not lower.startswith("-") or "_no data yet" in lower:
            continue
        words = {w for w in _tokenize(lower) if len(w) >= 4}
        if section == "boost":
            boost_terms.update(words)
        elif section == "penalty":
            penalty_terms.update(words)
    return boost_terms, penalty_terms


def _is_niche_relevant(text: str) -> bool:
    """Check if a trend title aligns with Dopamine Detox / Focus / Discipline."""
    lower = text.lower()
    return any(term in lower for term in NICHE_TERMS)


def fetch_youtube_signals(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull YouTube US/GB trending + last-48h high-velocity niche videos.

    Quota budget:
    - mostPopular (US, GB): 2 units total
    - search.list (capped at max_yt_search_calls): <= 600 units total
    - videos.list stats lookup: <= 2 units total
    """
    api_key = os.getenv("YT_API_KEY", "").strip()
    if not api_key:
        logger.warning("YT_API_KEY not set — skipping live YouTube scan.")
        return []

    try:
        from googleapiclient.discovery import build
    except ImportError:
        logger.warning("google-api-python-client not installed — skipping live YouTube scan.")
        return []

    yt = build("youtube", "v3", developerKey=api_key, cache_discovery=False)
    trends_cfg = cfg["trends"]
    lookback = now_utc() - timedelta(hours=int(trends_cfg["lookback_hours"]))
    published_after = lookback.strftime("%Y-%m-%dT%H:%M:%SZ")
    max_calls = int(trends_cfg.get("max_yt_search_calls", 6))
    seeds = trends_cfg["seed_keywords"][:max_calls]

    candidates: list[dict[str, Any]] = []
    video_ids: list[str] = []
    meta_by_id: dict[str, dict[str, Any]] = {}

    @retry(attempts=3, backoff_seconds=2.0, logger=logger)
    def _most_popular(region: str) -> dict[str, Any]:
        return yt.videos().list(
            part="snippet,statistics",
            chart="mostPopular",
            regionCode=region,
            maxResults=25,
        ).execute()

    @retry(attempts=3, backoff_seconds=2.0, logger=logger)
    def _search_recent(query: str, region: str) -> dict[str, Any]:
        return yt.search().list(
            part="snippet",
            q=query,
            type="video",
            order="viewCount",
            publishedAfter=published_after,
            regionCode=region,
            relevanceLanguage="en",
            maxResults=8,
        ).execute()

    # 1. Cheap Trending check (US + GB, 1 unit each)
    for region in ("US", "GB"):
        try:
            resp = _most_popular(region)
            for item in resp.get("items", []):
                title = item["snippet"]["title"]
                if not _is_niche_relevant(title):
                    continue
                views = int(item.get("statistics", {}).get("viewCount", 0))
                candidates.append({
                    "topic": title,
                    "source": "youtube_trending",
                    "region": region,
                    "search_momentum": min(100.0, 50.0 + math.log10(max(views, 100)) * 8.0),
                    "competition_ratio": 0.45,
                    "url": f"https://www.youtube.com/watch?v={item['id']}",
                })
        except Exception as exc:
            logger.warning("YouTube mostPopular (%s) failed: %s", region, exc)

    # 2. Capped niche search (70% US / 30% GB split)
    regions = ["US", "US", "GB", "US", "US", "GB"]
    for idx, query in enumerate(seeds):
        region = regions[idx % len(regions)]
        try:
            resp = _search_recent(query, region)
            for item in resp.get("items", []):
                vid = item.get("id", {}).get("videoId")
                if not vid:
                    continue
                video_ids.append(vid)
                meta_by_id[vid] = {
                    "title": item["snippet"]["title"],
                    "region": region,
                    "query": query,
                }
        except Exception as exc:
            logger.warning("YouTube search (%s, %s) failed: %s", query, region, exc)

    # 3. Single batch stats call (1 unit per 50 IDs)
    unique_ids = list(dict.fromkeys(video_ids))[:50]
    if unique_ids:
        try:
            stats_resp = yt.videos().list(
                part="statistics",
                id=",".join(unique_ids),
            ).execute()
            for item in stats_resp.get("items", []):
                vid = item["id"]
                views = int(item.get("statistics", {}).get("viewCount", 0))
                likes = int(item.get("statistics", {}).get("likeCount", 0))
                meta = meta_by_id[vid]
                engagement = (likes / views) if views > 0 else 0.03
                # Higher engagement ratio with moderate views = low-comp breakout signal
                momentum = min(100.0, 45.0 + math.log10(max(views, 50)) * 9.0 + engagement * 120.0)
                comp_ratio = 0.65 if views > 500_000 else (0.38 if views > 25_000 else 0.25)
                candidates.append({
                    "topic": meta["title"],
                    "source": f"youtube_search:{meta['query']}",
                    "region": meta["region"],
                    "search_momentum": momentum,
                    "competition_ratio": comp_ratio,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                })
        except Exception as exc:
            logger.warning("YouTube stats batch failed: %s", exc)

    logger.info("Collected %d live YouTube niche candidates.", len(candidates))
    return candidates


def fetch_google_trends_signals(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull US & GB rising queries and momentum scores via pytrends."""
    try:
        from pytrends.request import TrendReq
    except ImportError:
        logger.warning("pytrends not installed — skipping Google Trends scan.")
        return []

    seeds = cfg["trends"]["seed_keywords"][:5]
    candidates: list[dict[str, Any]] = []

    for geo in ("US", "GB"):
        try:
            pytrends = TrendReq(hl="en-US" if geo == "US" else "en-GB", tz=300, timeout=(8, 20))
            pytrends.build_payload(seeds, timeframe="now 7-d", geo=geo)
            interest = pytrends.interest_over_time()
            related = pytrends.related_queries()

            for kw in seeds:
                avg_interest = 50.0
                if interest is not None and not interest.empty and kw in interest.columns:
                    avg_interest = float(interest[kw].tail(24).mean())
                candidates.append({
                    "topic": _format_trend_topic(kw, geo),
                    "source": f"google_trends:{geo}",
                    "region": geo,
                    "search_momentum": min(100.0, 40.0 + avg_interest * 0.7),
                    "competition_ratio": 0.30,
                })

                rising = (related.get(kw) or {}).get("rising")
                if rising is not None and not rising.empty:
                    for _, row in rising.head(3).iterrows():
                        q = str(row.get("query", "")).strip()
                        if q and _is_niche_relevant(q):
                            val = float(row.get("value", 100))
                            candidates.append({
                                "topic": _format_trend_topic(q, geo),
                                "source": f"google_trends_rising:{geo}",
                                "region": geo,
                                "search_momentum": min(100.0, 62.0 + math.log10(max(val, 10)) * 12.0),
                                "competition_ratio": 0.22,
                            })
        except Exception as exc:
            # Google frequently rate-limits cloud runners; treat as non-fatal
            logger.warning("Google Trends (%s) failed (non-fatal): %s", geo, exc)

    logger.info("Collected %d Google Trends candidates.", len(candidates))
    return candidates


def _format_trend_topic(keyword: str, geo: str) -> str:
    """Turn a raw search query into a high-curiosity US/UK Short topic."""
    clean = keyword.strip().title()
    lower = keyword.lower()
    if "how" in lower or "why" in lower or "sign" in lower:
        return clean
    if "detox" in lower or "reset" in lower:
        return f"7-Day {clean} Challenge: What Actually Happens to Your Brain"
    if "phone" in lower or "scroll" in lower or "shorts" in lower:
        return f"How {clean} Is Quietly Destroying Your Focus (3-Step Fix)"
    if "monk mode" in lower:
        return f"The {clean} Protocol {'US' if geo == 'US' else 'UK'} Creators Use to Reset Focus"
    return f"3 Signs You Need a {clean} Reset Today"


def _build_angle_and_hook(topic: str, region: str) -> tuple[str, str, str]:
    """Generate a distinct, strategist-grade viral angle, 0-3s hook, and US/UK rationale."""
    lower = topic.lower()
    if "sign" in lower or "fried" in lower or "exhausted" in lower:
        angle = "Self-diagnosis checklist that makes viewers mentally count how many symptoms they have."
        hook = "If you feel exhausted after doing nothing all day, check these 3 signs."
        rationale = "Diagnostic '3 signs' formats spike saves and comments ('I'm 3 for 3') — massive algorithm signals on Shorts & Reels."
    elif "30 days" in lower or "quit shorts" in lower or "quit reels" in lower:
        angle = "Time-boxed experiment showing day-by-day withdrawal vs. the focus breakthrough."
        hook = "I quit short-form video for 30 days. Here's what broke in my brain first."
        rationale = "Before/after transformation arcs hold watch time past 45 seconds and create a natural loop back to the hook."
    elif "5am" in lower or "monk mode" in lower or "protocol" in lower or "routine" in lower:
        angle = "Actionable, zero-fluff morning or 24-hour reset blueprint tailored for students and remote workers."
        hook = "Remote workers are ditching caffeine for this 24-hour brain reset."
        rationale = "Save-heavy blueprint content thrives on Instagram Reels and YouTube Shorts among ambitious US (70%) / UK (30%) young adults."
    elif "phone" in lower or "scroll" in lower or "7 days" in lower or "first thing" in lower:
        angle = "Call out the hidden daily damage, then give a 3-step friction reset viewers can do right now."
        hook = "Stop scrolling. Your phone is quietly draining your dopamine in 7 days."
        rationale = "Meta-scroll hooks interrupt US/UK 18-34 commuters and students right inside the feed, driving high 3s hold + shares to friends."
    else:
        angle = "Contrarian psychology insight paired with a dead-simple 3-step fix."
        hook = f"Nobody tells you the real truth about {topic.lower().rstrip('?.!')}."
        rationale = "Curiosity-gap framing outperforms generic advice with Gen Z/Millennial audiences across both US and UK feeds."
    if region == "GB":
        rationale += " Strong crossover angle for UK university students and London remote workers."
    return angle, hook, rationale


def score_candidate(
    raw: dict[str, Any],
    weights: dict[str, float],
    boost_terms: set[str],
    penalty_terms: set[str],
) -> ScoredTopic:
    """Score a candidate topic 0-100 across the 5 viral engineering pillars."""
    title = re.sub(r"\s+", " ", raw["topic"]).strip()
    # Strip trailing clickbait hashtags or channel pipes from YT titles
    title = re.split(r"\s*\|\s*|\s*#\w+", title)[0].strip() or title
    tokens = _tokenize(title)

    curiosity_hits = len(tokens & CURIOSITY_WORDS)
    pain_hits = len(tokens & PAIN_WORDS)
    share_hits = len(tokens & SHARE_WORDS)
    has_number = bool(re.search(r"\b\d+\b", title))

    curiosity_gap = min(100.0, 52.0 + curiosity_hits * 15.0 + (12.0 if has_number else 0.0) + (8.0 if "?" in title else 0.0))
    pain_point = min(100.0, 50.0 + pain_hits * 16.0)
    shareability = min(100.0, 50.0 + share_hits * 15.0 + (10.0 if has_number else 0.0))
    search_volume = max(0.0, min(100.0, float(raw.get("search_momentum", 65.0))))
    comp_ratio = max(0.0, min(1.0, float(raw.get("competition_ratio", 0.35))))
    low_competition = (1.0 - comp_ratio) * 100.0

    # Apply self-learning adjustment from data/learnings.md (+/- 8 pts max)
    boost_hits = len(tokens & boost_terms)
    penalty_hits = len(tokens & penalty_terms)
    learning_adj = max(-8.0, min(8.0, (boost_hits * 2.0) - (penalty_hits * 3.0)))

    weighted = (
        curiosity_gap * float(weights["curiosity_gap"])
        + pain_point * float(weights["pain_point"])
        + shareability * float(weights["shareability"])
        + search_volume * float(weights["search_volume"])
        + low_competition * float(weights["low_competition"])
    )
    total = round(max(0.0, min(100.0, weighted + learning_adj)), 1)

    region = str(raw.get("region", "US/GB"))
    angle, hook, rationale = _build_angle_and_hook(title, region)
    refs = [raw["url"]] if raw.get("url") else []

    return ScoredTopic(
        topic=title,
        total_score=total,
        curiosity_gap=round(curiosity_gap, 1),
        pain_point=round(pain_point, 1),
        shareability=round(shareability, 1),
        search_volume=round(search_volume, 1),
        low_competition=round(low_competition, 1),
        learning_adjustment=round(learning_adj, 1),
        source=str(raw.get("source", "unknown")),
        region=region,
        viral_angle=angle,
        hook=hook,
        us_uk_rationale=rationale,
        reference_urls=refs,
    )


def write_topics_report(date_str: str, top_topics: list[ScoredTopic], min_score: int) -> Path:
    """Write the daily strategic markdown report to /reports/YYYY-MM-DD_topics.md."""
    report_path = REPORTS_DIR / f"{date_str}_topics.md"
    lines = [
        f"# Daily Viral Topic Report — {date_str}",
        "",
        f"**Channel:** Dopamine Detox Club (USA 70% / UK 30%, Ages 18–34)",
        f"**Selection Threshold:** Score ≥ {min_score}/100",
        f"**Midday Slot (#1):** {top_topics[0].topic if top_topics else 'None'}",
        f"**Evening Slot (#2):** {top_topics[1].topic if len(top_topics) > 1 else 'None'}",
        "",
        "---",
        "",
    ]

    for idx, t in enumerate(top_topics, start=1):
        lines.extend([
            f"## #{idx} — {t.topic} (`{t.total_score}/100`)",
            f"- **Region / Source:** {t.region} | `{t.source}`",
            f"- **Breakdown:** Curiosity `{t.curiosity_gap}` · Pain `{t.pain_point}` · Shareability `{t.shareability}` · Search `{t.search_volume}` · Low Comp `{t.low_competition}` · Learn Adj `{t.learning_adjustment:+.1f}`",
            f"- **Viral Angle:** {t.viral_angle}",
            f"- **0–3s Hook:** \"{t.hook}\"",
            f"- **Why It Works (USA/UK):** {t.us_uk_rationale}",
        ])
        if t.reference_urls:
            lines.append(f"- **Reference:** {t.reference_urls[0]}")
        lines.append("")

    report_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    return report_path


def run(dry_run: bool = False, commit_seen: bool = False) -> dict[str, Any]:
    """Execute Job 1 end-to-end and return the daily topic payload."""
    ensure_dirs()
    cfg = load_config()
    trends_cfg = cfg["trends"]
    tz_name = cfg.get("timezone", "America/New_York")
    date_str = today_str(tz_name)
    min_score = int(trends_cfg["min_score_to_publish"])
    top_n = int(trends_cfg["top_n_report"])
    dedup_days = int(trends_cfg["dedup_days"])
    weights = trends_cfg["scoring_weights"]

    seen_data = read_json(DATA_DIR / "seen_topics.json", default={"topics": []})
    seen_entries = seen_data.get("topics", [])
    boost_terms, penalty_terms = _load_learning_signals(DATA_DIR / "learnings.md")

    raw_candidates: list[dict[str, Any]] = []
    if not dry_run:
        raw_candidates.extend(fetch_youtube_signals(cfg))
        raw_candidates.extend(fetch_google_trends_signals(cfg))
    else:
        logger.info("Running in --dry-run mode using curated evergreen US/UK backlog.")

    # Always allow evergreen backlog as safety net so the channel never skips a day
    raw_candidates.extend(EVERGREEN_BACKLOG)

    # Deduplicate within current run and against 30-day seen history
    scored_pool: list[ScoredTopic] = []
    local_seen: list[str] = []
    for raw in raw_candidates:
        title = raw.get("topic", "").strip()
        if not title or len(title) < 12:
            continue
        if _is_duplicate(title, seen_entries, dedup_days):
            continue
        temp_seen = [{"topic": s, "date": now_utc().isoformat()} for s in local_seen]
        if _is_duplicate(title, temp_seen, dedup_days):
            continue
        local_seen.append(title)
        scored_pool.append(score_candidate(raw, weights, boost_terms, penalty_terms))

    # Prioritize topics >= min_score; backfill with top remaining ONLY if fewer than 2 clear 80
    qualified = sorted([t for t in scored_pool if t.total_score >= min_score], key=lambda x: x.total_score, reverse=True)
    if len(qualified) < top_n:
        remainder = sorted([t for t in scored_pool if t.total_score < min_score], key=lambda x: x.total_score, reverse=True)
        logger.warning(
            "Only %d topics scored >= %d; including top runners-up to populate Top %d report.",
            len(qualified),
            min_score,
            top_n,
        )
        top_topics = (qualified + remainder)[:top_n]
    else:
        top_topics = qualified[:top_n]

    report_path = write_topics_report(date_str, top_topics, min_score)
    payload = {
        "date": date_str,
        "generated_at": now_utc().isoformat(),
        "min_score": min_score,
        "qualified_count": len(qualified),
        "selected_midday": asdict(top_topics[0]) if top_topics else None,
        "selected_evening": asdict(top_topics[1]) if len(top_topics) > 1 else None,
        "top_topics": [asdict(t) for t in top_topics],
        "report_path": str(report_path.relative_to(report_path.parent.parent)),
    }
    write_json(DATA_DIR / "today_topics.json", payload)

    if commit_seen and not dry_run and top_topics:
        for chosen in top_topics[:2]:
            seen_entries.append({"topic": chosen.topic, "date": now_utc().isoformat(), "score": chosen.total_score})
        seen_data["topics"] = seen_entries[-200:]  # Keep file compact
        write_json(DATA_DIR / "seen_topics.json", seen_data)

    logger.info("Saved daily topic report -> %s (qualified >=%d: %d)", report_path, min_score, len(qualified))
    if top_topics and not dry_run:
        notify_discord(
            f"**Daily Topics Ready ({date_str})**\n"
            f"1. {top_topics[0].topic} (`{top_topics[0].total_score}`)\n"
            f"2. {top_topics[1].topic if len(top_topics) > 1 else 'N/A'}",
            title="Job 1: Viral Topic Hunter",
        )
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Job 1: Viral Topic Hunter for Dopamine Detox Club")
    parser.add_argument("--dry-run", action="store_true", help="Score curated backlog without live API calls")
    parser.add_argument("--commit-seen", action="store_true", help="Record selected top 2 topics in seen_topics.json")
    args = parser.parse_args()
    run(dry_run=args.dry_run, commit_seen=args.commit_seen)


if __name__ == "__main__":
    main()

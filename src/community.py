"""Job 7: Community Manager — Safe Mode for Dopamine Detox Club.

Algorithm-safe engagement rules:
- NEVER spam, NEVER buy/fake engagement, NEVER reply identically in bulk.
- Auto-replies ONLY to safe categories (thank_you, poll_answer), capped at
  `auto_reply_max_per_run` (default 5 per run).
- All negative, critical, medical, or complex comments go into
  /reports/replies_draft.md for human approval.
- Generates daily Instagram Story Poll + YouTube Community Poll copy tied to
  today's video topic (official APIs don't support publishing interactive polls
  directly, so copy is formatted for 10-second manual posting).
"""

from __future__ import annotations

import argparse
import os
import random
import re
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
    read_json,
    today_str,
)

logger = get_logger("community")
GRAPH_BASE = "https://graph.facebook.com/v21.0"

THANK_YOU_TERMS = {"thanks", "thank you", "needed this", "helpful", "great video", "love this", "facts", "so true", "real"}
POLL_SHORT_TERMS = {"yes", "no", "impossible", "day 1", "day one", "me", "guilty", "1", "2", "3", "all 3", "3/3"}
NEGATIVE_TERMS = {"fake", "bs", "bullshit", "scam", "trash", "stupid", "boring", "wrong", "ai slop", "unsubscribe"}
MEDICAL_TERMS = {"adhd", "depression", "depressed", "meds", "medication", "doctor", "therapy", "diagnosis", "suicidal"}

SAFE_THANK_YOU_REPLIES = [
    "Appreciate you! Stay locked in this week.",
    "Glad this hit — one small reset at a time.",
    "Thanks for watching! You've got this.",
    "Appreciate you being part of the club.",
]
SAFE_POLL_REPLIES = [
    "Love the honesty — day 1 starts now.",
    "Respect for checking in! Keep us posted on day 7.",
    "You're not alone on that one — small wins stack fast.",
]


def classify_comment(text: str) -> str:
    """Safely classify a comment to decide auto-reply vs manual approval."""
    lower = text.lower().strip()
    if any(term in lower for term in MEDICAL_TERMS):
        return "medical_advice"
    if any(term in lower for term in NEGATIVE_TERMS):
        return "negative"
    if "?" in lower or len(lower.split()) > 16:
        return "complex_question"
    if any(term in lower for term in THANK_YOU_TERMS):
        return "thank_you"
    if lower in POLL_SHORT_TERMS or re.fullmatch(r"(day\s*\d+|#?\d\s*(/|out of)?\s*3?)", lower):
        return "poll_answer"
    return "complex_question"


def _draft_reply(category: str, comment_text: str) -> str:
    if category == "thank_you":
        return random.choice(SAFE_THANK_YOU_REPLIES)
    if category == "poll_answer":
        return random.choice(SAFE_POLL_REPLIES)
    if category == "medical_advice":
        return "Thank you for sharing that. I'm not a medical professional, so checking in with a doctor or licensed specialist is always the best move alongside small daily habits."
    if category == "negative":
        return "Fair take — appreciate you watching anyway. Everyone resets differently; this protocol is just one approach that helps a lot of people cut distractions."
    if "?" in comment_text:
        return "Great question! Start with the smallest friction change first and stick with it for 7 days. Happy to break this down further in a future video."
    return "Appreciate you sharing that — even small daily resets compound fast over 7 days."


def _build_yt_client():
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
        scopes=["https://www.googleapis.com/auth/youtube.force-ssl"],
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def _generate_daily_polls(topic: str) -> dict[str, Any]:
    """Generate IG Story Poll + YouTube Community Poll tied to today's topic."""
    lower = topic.lower()
    if "30 days" in lower or "quit" in lower:
        ig_q = "Could you quit Shorts & Reels for 7 days?"
        ig_opts = ["YES, I'M IN", "IMPOSSIBLE"]
        yt_post = (
            "Quick honesty check for the club:\n"
            "If you deleted Shorts/Reels/TikTok for just 7 days, how would your focus change?\n"
            "Vote below — I'll pin the top comment in tomorrow's video."
        )
        yt_opts = ["I'd lock in immediately", "Days 1-2 would wreck me", "I already quit scrolling", "Not ready yet"]
    elif "sign" in lower or "fried" in lower:
        ig_q = "Do you check your phone in the first 5 min awake?"
        ig_opts = ["EVERY DAY", "NEVER"]
        yt_post = (
            "Brain check: What's your #1 symptom of dopamine overload right now?"
        )
        yt_opts = ["Can't focus for 10 min", "Tired after doing nothing", "Reaching for phone on reflex", "Feeling sharp today"]
    else:
        ig_q = "Can you go 1 hour without your phone?"
        ig_opts = ["YES", "IMPOSSIBLE"]
        yt_post = (
            "Weekend challenge check: Would you join a 24-hour Dopamine Detox starting tomorrow morning?"
        )
        yt_opts = ["I'm doing it", "Give me a 12-hour version", "Only if coffee is allowed", "Watching from the sidelines"]

    return {
        "ig_story_question": ig_q,
        "ig_story_options": ig_opts,
        "yt_community_post": yt_post,
        "yt_community_options": yt_opts,
    }


def run(dry_run: bool = False) -> dict[str, Any]:
    ensure_dirs()
    cfg = load_config()
    c_cfg = cfg["community"]
    date_str = today_str(cfg.get("timezone", "America/New_York"))
    safe_cats = set(c_cfg.get("auto_reply_safe_categories", ["thank_you", "poll_answer"]))
    max_auto = int(c_cfg.get("auto_reply_max_per_run", 5))
    auto_enabled = bool(c_cfg.get("auto_reply_enabled", True)) and not dry_run

    topics_payload = read_json(DATA_DIR / "today_topics.json", default={})
    topic = (topics_payload.get("selected_midday") or {}).get("topic", "Your Phone Is Destroying Your Dopamine")
    posts = read_json(DATA_DIR / "posts_log.json", default=[])
    recent_posts = [p for p in posts if p.get("status") == "published"][-6:]

    auto_replied: list[dict[str, str]] = []
    approval_queue: list[dict[str, str]] = []

    if dry_run:
        sample_comments = [
            {"platform": "youtube", "author": "@alex_us", "text": "Needed this today, thanks!"},
            {"platform": "instagram", "author": "@sam_ldn", "text": "IMPOSSIBLE honestly"},
            {"platform": "youtube", "author": "@chris_dev", "text": "Does this work if I have ADHD and take meds?"},
            {"platform": "instagram", "author": "@mike99", "text": "This feels fake, cold turkey never works."},
        ]
        for sc in sample_comments:
            cat = classify_comment(sc["text"])
            draft = _draft_reply(cat, sc["text"])
            entry = {**sc, "category": cat, "reply": draft}
            if cat in safe_cats and len(auto_replied) < max_auto:
                auto_replied.append(entry)
            else:
                approval_queue.append(entry)
        logger.info("[DRY RUN] Classified %d sample comments (%d safe, %d approval queue).", len(sample_comments), len(auto_replied), len(approval_queue))
    else:
        # 1. YouTube comments (official API)
        yt_posts = [p for p in recent_posts if p.get("platform") == "youtube"]
        if yt_posts:
            try:
                yt = _build_yt_client()
                for post in yt_posts:
                    resp = yt.commentThreads().list(
                        part="snippet",
                        videoId=post["post_id"],
                        maxResults=int(c_cfg.get("max_comments_per_video", 25)),
                        order="time",
                    ).execute()
                    for item in resp.get("items", []):
                        snip = item["snippet"]["topLevelComment"]["snippet"]
                        parent_id = item["id"]
                        text = snip.get("textOriginal", "")
                        author = snip.get("authorDisplayName", "viewer")
                        if item["snippet"].get("totalReplyCount", 0) > 0:
                            continue
                        cat = classify_comment(text)
                        draft = _draft_reply(cat, text)
                        entry = {"platform": "youtube", "author": author, "text": text, "category": cat, "reply": draft}
                        if auto_enabled and cat in safe_cats and len(auto_replied) < max_auto:
                            try:
                                yt.comments().insert(
                                    part="snippet",
                                    body={"snippet": {"parentId": parent_id, "textOriginal": draft}},
                                ).execute()
                                auto_replied.append(entry)
                            except Exception as exc:
                                logger.warning("YT safe reply failed: %s", exc)
                                approval_queue.append(entry)
                        else:
                            approval_queue.append(entry)
            except Exception as exc:
                logger.warning("YouTube comment fetch skipped: %s", exc)

        # 2. Instagram comments (official Meta Graph API)
        ig_token = os.getenv("META_ACCESS_TOKEN", "").strip()
        ig_posts = [p for p in recent_posts if p.get("platform") == "instagram"]
        if ig_token and ig_posts:
            for post in ig_posts:
                try:
                    resp = requests.get(
                        f"{GRAPH_BASE}/{post['post_id']}/comments",
                        params={"fields": "id,text,username,replies{id}", "access_token": ig_token},
                        timeout=20,
                    )
                    resp.raise_for_status()
                    for c in resp.json().get("data", []):
                        if c.get("replies", {}).get("data"):
                            continue
                        text = c.get("text", "")
                        cat = classify_comment(text)
                        draft = _draft_reply(cat, text)
                        entry = {"platform": "instagram", "author": c.get("username", "viewer"), "text": text, "category": cat, "reply": draft}
                        if auto_enabled and cat in safe_cats and len(auto_replied) < max_auto:
                            try:
                                requests.post(
                                    f"{GRAPH_BASE}/{c['id']}/replies",
                                    data={"message": draft, "access_token": ig_token},
                                    timeout=20,
                                ).raise_for_status()
                                auto_replied.append(entry)
                            except Exception as exc:
                                logger.warning("IG safe reply failed: %s", exc)
                                approval_queue.append(entry)
                        else:
                            approval_queue.append(entry)
                except Exception as exc:
                    logger.warning("IG comment fetch skipped for %s: %s", post["post_id"], exc)

    polls = _generate_daily_polls(topic)
    report_path = REPORTS_DIR / "replies_draft.md"
    lines = [
        f"# Community Manager Drafts & Daily Polls — {date_str}",
        "",
        f"**Today's Topic:** {topic}",
        "",
        "## Daily Instagram Story Poll (Copy-Paste — 10s)",
        f"- **Question:** {polls['ig_story_question']}",
        f"- **Sticker Options:** `{polls['ig_story_options'][0]}` / `{polls['ig_story_options'][1]}`",
        "",
        "## Daily YouTube Community Poll (Copy-Paste — 10s)",
        f"> {polls['yt_community_post']}",
        "",
        *[f"- [ ] {opt}" for opt in polls["yt_community_options"]],
        "",
        "---",
        "",
        f"## Safe Auto-Replies Sent ({len(auto_replied)})",
        *([f"- **[{r['platform']}] {r['author']}** (`{r['category']}`): \"{r['text']}\" → *\"{r['reply']}\"* " for r in auto_replied] or ["- _None sent in this run._"]),
        "",
        f"## Waiting for Your Approval ({len(approval_queue)})",
        *([f"- **[{r['platform']}] {r['author']}** (`{r['category']}`): \"{r['text']}\"\n  - Suggested reply: *\"{r['reply']}\"*" for r in approval_queue] or ["- _All clear — zero complex/negative comments waiting._"]),
        "",
    ]
    report_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Saved community drafts & polls -> %s", report_path)

    if not dry_run and approval_queue:
        notify_discord(
            f"{len(approval_queue)} comment(s) waiting for approval in `reports/replies_draft.md`.\n"
            f"Daily IG Poll: **{polls['ig_story_question']}** ({' / '.join(polls['ig_story_options'])})",
            title="Job 7: Community Manager",
        )
    return {"auto_replied": len(auto_replied), "approval_queue": len(approval_queue), "report_path": str(report_path)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Job 7: Community Manager (Safe Mode)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(dry_run=args.dry_run)


if __name__ == "__main__":
    main()

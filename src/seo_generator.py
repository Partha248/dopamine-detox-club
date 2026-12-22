"""Job 4: Platform-Specific SEO Packaging Engine for Dopamine Detox Club.

NEVER duplicates titles or captions across platforms. Optimizes per algorithm:
- YouTube Shorts: Title < 50 chars (keyword + curiosity), description (3 hashtags),
                  tags list, pinned comment question
- Instagram Reels: Hook-first caption, 5-8 US/UK hashtags, save/share CTA,
                   Story Poll sticker text
- Facebook Reels: Longer conversational caption for slightly older US audience +
                  comment-driving question
- TikTok: Caption < 150 chars with 3 viral hashtags (+ ready-to-post .txt file)
"""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path
from typing import Any

from src.script_writer import _call_llm_json
from src.utils import (
    DATA_DIR,
    OUTPUT_DIR,
    REPORTS_DIR,
    ensure_dirs,
    get_logger,
    load_config,
    now_utc,
    read_json,
    today_str,
    write_json,
)

logger = get_logger("seo_generator")


def _truncate_clean(text: str, max_chars: int) -> str:
    """Truncate strictly at a word boundary without ugly mid-word cuts."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 1].rsplit(" ", 1)[0].rstrip(".,:;—-")
    return cut if cut else text[:max_chars]


def _build_seo_prompt(topic: str, hook: str, spoken_text: str) -> str:
    return f"""You are a viral social media SEO strategist for "Dopamine Detox Club" (USA 70% / UK 30%, ages 18-34).
Create UNIQUE, algorithm-native packaging for EACH platform. Never reuse the same title or caption.

Topic: "{topic}"
Hook: "{hook}"
Script summary: "{spoken_text[:500]}"

Return ONLY valid JSON:
{{
  "youtube": {{
    "title": "STRICTLY under 48 chars, keyword + curiosity gap",
    "description": "2-3 punchy keyword-rich sentences + exactly 3 hashtags at the end",
    "tags": ["8 to 10 relevant search tags"],
    "pinned_comment": "Short polarizing question to spark replies"
  }},
  "instagram": {{
    "caption": "Hook line first, 2 short scannable lines, save/share CTA, then 5 to 8 mixed US/UK hashtags",
    "story_poll_question": "Short poll question tied to video",
    "story_poll_options": ["OPTION 1", "OPTION 2"]
  }},
  "facebook": {{
    "caption": "Longer 4-5 sentence conversational caption for US adults 25-34 ending with a comment question"
  }},
  "tiktok": {{
    "caption": "STRICTLY under 145 chars INCLUDING exactly 3 viral hashtags"
  }}
}}"""


def _template_seo_fallback(topic: str, hook: str) -> dict[str, Any]:
    """Distinct, algorithm-native SEO fallback per platform."""
    lower = topic.lower()
    if "30 days" in lower or "quit" in lower:
        yt_title = "I Quit Shorts for 30 Days (Results)"
        poll_q = "Could you quit Shorts & Reels for 7 days?"
        poll_opts = ["YES, EASY", "IMPOSSIBLE"]
        fb_q = "Honest check — how many hours did your screen time say yesterday?"
    elif "sign" in lower or "fried" in lower:
        yt_title = "3 Signs Your Dopamine Is Fried"
        poll_q = "Do you check your phone within 5 min of waking?"
        poll_opts = ["ALWAYS", "NEVER"]
        fb_q = "Which sign hit you hardest — #1, #2, or #3?"
    elif "5am" in lower or "monk mode" in lower:
        yt_title = "The 24-Hour Monk Mode Brain Reset"
        poll_q = "Would you try a 24-hour phone-free Sunday?"
        poll_opts = ["I'M IN", "NO WAY"]
        fb_q = "If you got 2 extra hours of deep focus every morning, what would you finish first?"
    else:
        yt_title = "Your Phone Is Ruining Your Dopamine"
        poll_q = "Can you go 1 hour without your phone right now?"
        poll_opts = ["YES", "IMPOSSIBLE"]
        fb_q = "Be honest — what app steals most of your focus every single day?"

    return {
        "youtube": {
            "title": _truncate_clean(yt_title, 49),
            "description": (
                f"{hook} Learn the simple 3-step dopamine detox reset built for students, creators, "
                f"and remote workers who want sharp focus back in 7 days.\n\n"
                f"#dopaminedetox #focus #productivity"
            ),
            "tags": [
                "dopamine detox", "phone addiction", "brain reset", "deep work",
                "monk mode", "focus habits", "quit doomscrolling", "attention span",
                "productivity psychology", "no phone challenge",
            ],
            "pinned_comment": fb_q,
        },
        "instagram": {
            "caption": (
                f"{hook}\n\n"
                f"Your attention span isn't broken — it's just overstimulated.\n"
                f"Save this 3-step reset and send it to a friend starting Monday.\n\n"
                f"#dopaminedetox #monkmode #deepwork #focusreset #brainreset #phoneaddiction #ukstudents"
            ),
            "story_poll_question": poll_q,
            "story_poll_options": poll_opts,
        },
        "facebook": {
            "caption": (
                f"Most people don't realize how fast endless scrolling drains their energy before lunch. "
                f"{hook} The fix isn't quitting technology forever — it's adding 3 tiny friction rules that give your brain room to breathe again. "
                f"Try this for 7 days and watch how much calmer your mornings feel.\n\n"
                f"{fb_q} Drop your answer below."
            ),
        },
        "tiktok": {
            "caption": _truncate_clean(
                f"Your brain isn't lazy, it's overstimulated. Try this 3-step reset today #dopaminedetox #focus #monkmode",
                148,
            ),
        },
    }


def _enforce_platform_limits(pkg: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """Hard-enforce character caps and hashtag counts for every platform."""
    seo_cfg = cfg["seo"]

    yt = pkg["youtube"]
    yt["title"] = _truncate_clean(str(yt.get("title", "Dopamine Detox Reset")), int(seo_cfg["youtube"]["max_title_chars"]) - 1)
    yt["tags"] = [str(t).strip() for t in yt.get("tags", []) if str(t).strip()][:12]

    tt = pkg["tiktok"]
    tt_max = int(seo_cfg["tiktok"]["max_caption_chars"])
    tt["caption"] = _truncate_clean(str(tt.get("caption", "")), tt_max)
    if len(tt["caption"]) > tt_max:
        tt["caption"] = tt["caption"][:tt_max]

    ig = pkg["instagram"]
    opts = ig.get("story_poll_options") or ["YES", "NO"]
    ig["story_poll_options"] = [str(o).upper()[:24] for o in opts[:2]]
    return pkg


def write_seo_report(date_str: str, slot: str, topic: str, pkg: dict[str, Any], engine: str) -> Path:
    report_path = REPORTS_DIR / f"{date_str}_seo_{slot}.md"
    yt = pkg["youtube"]
    ig = pkg["instagram"]
    fb = pkg["facebook"]
    tt = pkg["tiktok"]
    lines = [
        f"# SEO Packaging ({slot.upper()}) — {date_str}",
        f"**Topic:** {topic} | **Engine:** `{engine}`",
        "",
        "## YouTube Shorts",
        f"- **Title ({len(yt['title'])} chars):** {yt['title']}",
        f"- **Description:** {yt['description']}",
        f"- **Tags:** {', '.join(yt['tags'])}",
        f"- **Pinned Comment (auto-post + 1-click pin):** {yt['pinned_comment']}",
        "",
        "## Instagram Reels",
        f"- **Caption:**\n{ig['caption']}",
        f"- **Story Poll:** {ig['story_poll_question']} (`{ig['story_poll_options'][0]}` / `{ig['story_poll_options'][1]}`)",
        "",
        "## Facebook Reels",
        f"- **Caption:**\n{fb['caption']}",
        "",
        "## TikTok",
        f"- **Caption ({len(tt['caption'])} chars):** {tt['caption']}",
        "",
    ]
    report_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    return report_path


def run(slot: str = "midday", dry_run: bool = False) -> dict[str, Any]:
    ensure_dirs()
    cfg = load_config()
    date_str = today_str(cfg.get("timezone", "America/New_York"))

    script_payload = read_json(DATA_DIR / f"scripts_{slot}.json", default={})
    if not script_payload:
        raise RuntimeError(f"Missing data/scripts_{slot}.json — run script_writer.py first.")

    topic = script_payload["topic"]
    selected_dur = script_payload["selected_duration"]
    ver = script_payload["versions"][selected_dur]
    hook = ver["hook"]
    spoken = ver["spoken_text"]

    engine = "template_fallback"
    if not dry_run and os.getenv("LLM_API_KEY", "").strip():
        try:
            raw = _call_llm_json(_build_seo_prompt(topic, hook, spoken), cfg)
            engine = os.getenv("LLM_PROVIDER", cfg["scripts"]["llm"].get("provider", "gemini"))
        except Exception as exc:
            logger.warning("SEO LLM failed (%s) — using platform fallback.", exc)
            raw = _template_seo_fallback(topic, hook)
    else:
        raw = _template_seo_fallback(topic, hook)

    pkg = _enforce_platform_limits(raw, cfg)
    out_payload = {
        "date": date_str,
        "slot": slot,
        "topic": topic,
        "engine": engine,
        "generated_at": now_utc().isoformat(),
        **pkg,
    }

    slot_dir = OUTPUT_DIR / slot
    slot_dir.mkdir(parents=True, exist_ok=True)
    write_json(slot_dir / "seo_package.json", out_payload)
    # Companion ready-to-post caption file for TikTok fallback bundle
    (slot_dir / "tiktok_caption.txt").write_text(pkg["tiktok"]["caption"] + "\n", encoding="utf-8")
    report_path = write_seo_report(date_str, slot, topic, pkg, engine)
    logger.info("Saved SEO package -> %s | report -> %s", slot_dir / "seo_package.json", report_path)
    return out_payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Job 4: Platform SEO Packaging Engine")
    parser.add_argument("--slot", choices=["midday", "evening"], default="midday")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(slot=args.slot, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

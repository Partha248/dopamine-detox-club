"""Job 2: Viral Script Engine for Dopamine Detox Club.

For a selected topic, writes 3 high-retention versions:
- 30s Short (~75–85 words)
- 45s Short (~110–125 words)
- 60s Short (~145–165 words)

Mandatory retention structure:
- 0-3s:  Pattern Interrupt Hook (question / shocking claim)
- 3-15s: Pain + Agitation
- 15-40s: 3-Step Solution (simple, actionable)
- 40-55s: Proof / What happens in 7 days
- Last 5s: CTA + Loop back to hook for rewatch

Uses free-tier Gemini or Groq REST API (via lightweight `requests`) when
LLM_API_KEY is present. Falls back cleanly to strategist-crafted templates
so production never halts on rate limits or missing keys.
"""

from __future__ import annotations

import argparse
import json
import os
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
    now_utc,
    read_json,
    retry,
    today_str,
    write_json,
)

logger = get_logger("script_writer")

# Guardrail against non-US phrasing slipping into LLM output
BANNED_PHRASES = {
    "do the needful": "take care of it",
    "revert back": "reply",
    "prepone": "move up",
    "kindly": "please",
    "out of station": "out of town",
    "good name": "name",
    "pass out from": "graduate from",
    "lakh": "100,000",
    "crore": "10 million",
}

DEFAULT_HIGHLIGHT_WORDS = [
    "dopamine", "phone", "brain", "fried", "focus", "quit", "reset",
    "scroll", "scrolling", "monk", "3", "7", "30", "days", "stop",
    "bored", "attention", "addiction", "never", "secret", "proof",
]


def _sanitize_us_english(text: str) -> str:
    """Replace any non-US idioms and clean stray whitespace/markdown."""
    cleaned = re.sub(r"\*{1,2}|_{1,2}", "", text)
    for bad, good in BANNED_PHRASES.items():
        cleaned = re.sub(rf"\b{re.escape(bad)}\b", good, cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _extract_json_block(raw: str) -> dict[str, Any]:
    """Extract JSON object even if the LLM wraps it in markdown fences."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL)
    candidate = fenced.group(1) if fenced else raw
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("LLM response did not contain a valid JSON object.")
    return json.loads(candidate[start : end + 1])


def _read_learnings_summary() -> str:
    """Grab concise performance insights from data/learnings.md."""
    path = DATA_DIR / "learnings.md"
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")[:1500]


def _call_llm_json(prompt: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """Call free-tier Gemini or Groq REST API and return parsed JSON."""
    llm_cfg = cfg["scripts"]["llm"]
    provider = os.getenv("LLM_PROVIDER", llm_cfg.get("provider", "gemini")).lower().strip()
    api_key = os.getenv("LLM_API_KEY", "").strip()
    timeout = int(llm_cfg.get("timeout_seconds", 45))
    temperature = float(llm_cfg.get("temperature", 0.8))

    if not api_key or provider == "template":
        raise RuntimeError("No LLM_API_KEY configured — using template fallback.")

    @retry(attempts=2, backoff_seconds=2.0, logger=logger)
    def _post() -> str:
        if provider == "gemini":
            model = llm_cfg.get("gemini_model", "gemini-2.5-flash")
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={api_key}"
            )
            body = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": temperature,
                    "responseMimeType": "application/json",
                },
            }
            resp = requests.post(url, json=body, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            return data["candidates"][0]["content"]["parts"][0]["text"]

        if provider == "groq":
            url = "https://api.groq.com/openai/v1/chat/completions"
            body = {
                "model": llm_cfg.get("groq_model", "llama-3.3-70b-versatile"),
                "temperature": temperature,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": "Return strict JSON only."},
                    {"role": "user", "content": prompt},
                ],
            }
            resp = requests.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json=body,
                timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]

        raise ValueError(f"Unsupported LLM_PROVIDER: {provider}")

    return _extract_json_block(_post())


def _build_llm_prompt(topic: str, hook_hint: str, angle: str, learnings: str) -> str:
    """Strategist-engineered prompt producing 30s, 45s, and 60s scripts in one call."""
    return f"""You are a senior viral Shorts scriptwriter for "Dopamine Detox Club".
Audience: USA (70%) and UK (30%), ages 18-34 (students, creators, remote workers).
Language: Crisp, simple, spoken American English. Short punchy sentences (5-11 words).
STRICTLY avoid robotic phrasing, fluff intros ("Hey guys"), or Indian English phrases.

Topic: "{topic}"
Suggested angle: "{angle}"
Suggested hook seed: "{hook_hint}"

Channel learnings to respect:
{learnings}

Write THREE complete versions: "30s" (~75 words), "45s" (~115 words), "60s" (~155 words).
EVERY version MUST follow this exact structure:
- hook (0-3s): Pattern interrupt hook (question or shocking claim).
- pain (3-15s): Visceral pain + agitation they feel right now.
- steps (15-40s): 3 dead-simple, actionable steps.
- proof (40-55s): Realistic payoff / what changes in 7 days.
- cta_loop (last 5s): Save/follow CTA + seamless sentence that loops grammatically back into the hook.

Return ONLY valid JSON with this exact schema:
{{
  "hook_overlay": "MAX 6 WORDS ALL CAPS FOR SCREEN",
  "stock_queries": ["6 to 8 short Pexels vertical video search phrases"],
  "highlight_keywords": ["10 single power words to highlight yellow"],
  "versions": {{
    "30s": {{
      "hook": "...",
      "pain": "...",
      "steps": "...",
      "proof": "...",
      "cta_loop": "...",
      "spoken_text": "All 5 parts joined cleanly for TTS voiceover"
    }},
    "45s": {{ "hook": "...", "pain": "...", "steps": "...", "proof": "...", "cta_loop": "...", "spoken_text": "..." }},
    "60s": {{ "hook": "...", "pain": "...", "steps": "...", "proof": "...", "cta_loop": "...", "spoken_text": "..." }}
  }}
}}"""


def _template_fallback(topic: str, hook_hint: str) -> dict[str, Any]:
    """High-retention strategist-written fallback when no LLM API key is available."""
    short_topic = re.sub(r"[—\-|].*$", "", topic).strip()
    lower = short_topic.lower()

    if "sign" in lower or "fried" in lower:
        overlay = "3 SIGNS YOUR BRAIN IS FRIED"
        hook = "If you feel exhausted after doing nothing, your brain might be fried."
        pain_30 = "You open your phone for one minute. Suddenly an hour is gone. You hate yourself, yet you keep scrolling."
        steps_30 = "Here's the 3-step reset. One: grayscale your phone right now. Two: keep it in another room for 45 minutes. Three: take a ten-minute walk with zero audio."
        proof_30 = "In 7 days, boredom stops hurting. Focus comes back fast."
        cta_30 = "Save this for tomorrow morning. Because..."

        pain_45 = (
            "You sit down to study or work. Two minutes in, your hand grabs your phone automatically. "
            "You don't even enjoy the videos anymore. You're just numbing your brain and wondering why your motivation vanished."
        )
        steps_45 = (
            "Try this 3-step fix tonight. One: switch your screen to black and white. It kills the dopamine hit instantly. "
            "Two: charge your phone outside your bedroom before 10 PM. "
            "Three: spend your first 20 minutes awake in silence. No feed, no news, no podcasts."
        )
        proof_45 = (
            "By day seven, the brain fog lifts. Deep work feels weirdly easy again. "
            "Your energy stops crashing at 2 PM."
        )
        cta_45 = "Save this so you actually try it. And remember..."

        pain_60 = (
            "You wake up tired even after eight hours of sleep. You open a tab, forget why, and drift back into short videos. "
            "Every time you chase a tiny hit of novelty, your baseline dopamine drops lower. "
            "That's why normal life feels painfully slow. Studying feels impossible. Even watching a movie feels like work."
        )
        steps_60 = (
            "Reset it in three simple moves starting today. "
            "Step one: turn on grayscale mode in accessibility settings. Colors are engineered to keep you tapped in. "
            "Step two: add a 10-second delay before opening social apps, or log out on your phone completely. "
            "Step three: schedule one daily 30-minute block of pure boredom. Walk, stare out the window, or write on paper. No headphones."
        )
        proof_60 = (
            "Here's what happens in seven days. Days one and two feel itchy and restless. "
            "By day four, your mind gets quieter. By day seven, you can read for an hour, finish hard tasks, and actually feel calm again."
        )
        cta_60 = "Follow for daily resets and send this to a friend who needs it. Because..."

        queries = [
            "tired person looking at phone bed",
            "late night doomscrolling dark room",
            "black and white smartphone hand",
            "walking outside without headphones",
            "focused student desk night",
            "morning sunlight window minimal",
            "writing notebook coffee morning",
            "calm person deep breath park",
        ]
    elif "30 days" in lower or "quit" in lower:
        overlay = "I QUIT SHORTS FOR 30 DAYS"
        hook = hook_hint or "I quit short-form video for 30 days. Here's what broke first."
        pain_30 = "Your thumb scrolls before your brain even decides. One week turns into a month of brain fog."
        steps_30 = "Three rules saved me. One: delete the apps, use desktop only. Two: grayscale the screen. Three: replace morning scrolling with ten minutes outside."
        proof_30 = "In 7 days, my focus doubled. In 30 days, anxiety dropped."
        cta_30 = "Save this challenge and start tonight. Because..."

        pain_45 = (
            "At first, you don't even realize you're hooked. You just feel scattered, irritable, and weirdly behind in life. "
            "Every tiny pause — waiting for coffee, sitting at a desk, lying in bed — becomes an excuse to escape into a feed."
        )
        steps_45 = (
            "Here's the exact 3-step protocol. One: delete short-form apps for seven days straight. "
            "Two: lock your phone away during your first two work hours. "
            "Three: track every urge on paper instead of obeying it."
        )
        proof_45 = (
            "By day three, the phantom thumb urge fades. By day seven, your sleep deepens and real conversations feel sharp again. "
            "Your attention span literally grows back."
        )
        cta_45 = "Follow for day-by-day dopamine resets. And if you're ready..."

        pain_60 = (
            "I used to swear I wasn't addicted. Then I checked my screen time and felt sick. "
            "Three hours a day vanishing into clips I couldn't even remember ten seconds later. "
            "My attention span was shredded. Books felt boring. Real work felt heavy. Every night ended with quiet regret."
        )
        steps_60 = (
            "So I ran a ruthless 3-step experiment. "
            "Step one: remove every endless-scroll app from my home screen and disable notifications. "
            "Step two: no phone for the first 30 minutes of the morning and last 60 minutes before sleep. "
            "Step three: swap quick dopamine for slow wins — lifting, deep work sprints, and real walks outside."
        )
        proof_60 = (
            "Here's the honest seven-day timeline. Days one and two feel strangely boring. "
            "Day four brings crazy mental clarity. By day seven, I finished projects I had stalled on for months. "
            "After 30 days, I felt like I got my old brain back."
        )
        cta_60 = "Save this to start your own 7-day test tomorrow. Because..."

        queries = [
            "scrolling smartphone close up hand",
            "deleting app phone screen",
            "alarm clock sunrise bedroom",
            "person working focused laptop",
            "running morning city street",
            "reading book quiet cafe",
            "journal writing pen close up",
            "peaceful sunset skyline reflection",
        ]
    else:
        overlay = "FIX YOUR DOPAMINE IN 7 DAYS"
        hook = hook_hint or "Stop scrolling. Your phone is draining your dopamine in 7 days."
        pain_30 = "You know what to do, but your brain keeps begging for cheap hits instead of real work."
        steps_30 = "Do these 3 things today. One: no phone first 30 minutes awake. Two: one 45-minute deep work sprint. Three: grayscale your screen at night."
        proof_30 = "Give it 7 days. Focus locks in and brain fog clears."
        cta_30 = "Save this reset for tomorrow morning. Because..."

        pain_45 = (
            "Most people think they're lazy. They're not. They're just overstimulated before breakfast. "
            "When you flood your brain with high-speed content at 8 AM, every normal task feels like dragging a boulder uphill."
        )
        steps_45 = (
            "Here's the 3-step reset anyone can do. One: leave your phone across the room overnight. "
            "Two: finish your single hardest task before checking a single message. "
            "Three: kill all non-human notifications forever."
        )
        proof_45 = (
            "In 7 days, mornings feel quiet again. You start getting more done before lunch than you used to in a whole day."
        )
        cta_45 = "Follow Dopamine Detox Club to lock in your focus. And remember..."

        pain_60 = (
            "You're not lacking willpower. Your environment is hijacking your chemistry every single hour. "
            "Check your phone the second you wake up, and you tell your brain that cheap novelty beats everything else. "
            "Suddenly studying feels painful, creative work stalls, and you crash on the couch wondering where the day went."
        )
        steps_60 = (
            "Run this 3-step protocol for the next seven days. "
            "Step one: charge your phone outside your bedroom and use a cheap alarm clock. "
            "Step two: block your first 60 minutes for deep work with airplane mode turned on. "
            "Step three: take a daily 15-minute walk without earbuds so your mind can finally breathe and reset."
        )
        proof_60 = (
            "What happens in seven days? Your cravings drop dramatically. "
            "Tasks that used to take three hours suddenly take forty-five minutes. "
            "You feel calm, sharp, and back in control of your own time."
        )
        cta_60 = "Save this post and share it with one friend starting Monday. Because..."

        queries = [
            "stressed person desk laptop",
            "phone notification screen glow",
            "alarm clock morning light",
            "deep work typing keyboard",
            "airplane mode smartphone hand",
            "coffee minimal desk workspace",
            "walking park morning light",
            "confident student smiling campus",
        ]

    def _pack(hook_s: str, pain_s: str, steps_s: str, proof_s: str, cta_s: str) -> dict[str, str]:
        spoken = _sanitize_us_english(f"{hook_s} {pain_s} {steps_s} {proof_s} {cta_s}")
        return {
            "hook": _sanitize_us_english(hook_s),
            "pain": _sanitize_us_english(pain_s),
            "steps": _sanitize_us_english(steps_s),
            "proof": _sanitize_us_english(proof_s),
            "cta_loop": _sanitize_us_english(cta_s),
            "spoken_text": spoken,
        }

    return {
        "hook_overlay": overlay,
        "stock_queries": queries,
        "highlight_keywords": DEFAULT_HIGHLIGHT_WORDS[:12],
        "versions": {
            "30s": _pack(hook, pain_30, steps_30, proof_30, cta_30),
            "45s": _pack(hook, pain_45, steps_45, proof_45, cta_45),
            "60s": _pack(hook, pain_60, steps_60, proof_60, cta_60),
        },
        "engine": "template_fallback",
    }


def _normalize_output(raw: dict[str, Any], engine_name: str) -> dict[str, Any]:
    """Validate and sanitize all 3 versions before handing off to video_maker.py."""
    versions: dict[str, dict[str, Any]] = {}
    for dur in ("30s", "45s", "60s"):
        v = raw.get("versions", {}).get(dur)
        if not v:
            raise ValueError(f"Missing required script version: {dur}")
        parts = {
            k: _sanitize_us_english(str(v.get(k, "")))
            for k in ("hook", "pain", "steps", "proof", "cta_loop")
        }
        spoken = _sanitize_us_english(str(v.get("spoken_text", "")))
        if not spoken:
            spoken = " ".join(parts[k] for k in ("hook", "pain", "steps", "proof", "cta_loop"))
        parts["spoken_text"] = spoken
        parts["word_count"] = len(spoken.split())
        parts["est_seconds"] = round(len(spoken.split()) / 2.6, 1)
        versions[dur] = parts

    queries = [str(q).strip() for q in raw.get("stock_queries", []) if str(q).strip()][:8]
    highlights = [str(w).strip().lower() for w in raw.get("highlight_keywords", []) if str(w).strip()]
    overlay = _sanitize_us_english(str(raw.get("hook_overlay", "STOP SCROLLING"))).upper()[:42]

    return {
        "engine": engine_name,
        "hook_overlay": overlay,
        "stock_queries": queries or ["focused student desk night", "morning sunlight coffee"],
        "highlight_keywords": highlights or DEFAULT_HIGHLIGHT_WORDS[:12],
        "versions": versions,
    }


def write_scripts_report(date_str: str, slot: str, topic: str, selected_dur: str, data: dict[str, Any]) -> Path:
    """Save human-readable scripts report to /reports/YYYY-MM-DD_scripts_<slot>.md."""
    report_path = REPORTS_DIR / f"{date_str}_scripts_{slot}.md"
    lines = [
        f"# Viral Scripts ({slot.upper()}) — {date_str}",
        "",
        f"**Topic:** {topic}",
        f"**Engine:** `{data['engine']}`",
        f"**Hook Overlay (0–3s):** `{data['hook_overlay']}`",
        f"**Auto-Selected Cut for Publishing:** `{selected_dur}`",
        f"**Stock Queries:** {', '.join(data['stock_queries'])}",
        "",
        "---",
        "",
    ]
    for dur in ("30s", "45s", "60s"):
        v = data["versions"][dur]
        lines.extend([
            f"## {dur} Version (`{v['word_count']} words` · ~`{v['est_seconds']}s`)",
            f"- **0–3s Hook:** {v['hook']}",
            f"- **3–15s Pain + Agitation:** {v['pain']}",
            f"- **15–40s 3-Step Solution:** {v['steps']}",
            f"- **40–55s Proof / 7-Day Payoff:** {v['proof']}",
            f"- **Last 5s CTA + Loop:** {v['cta_loop']}",
            "",
            "**Full Spoken Text:**",
            f"> {v['spoken_text']}",
            "",
        ])
    report_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    return report_path


def run(slot: str = "midday", dry_run: bool = False) -> dict[str, Any]:
    """Generate 30s/45s/60s scripts for the given publishing slot."""
    ensure_dirs()
    cfg = load_config()
    tz_name = cfg.get("timezone", "America/New_York")
    date_str = today_str(tz_name)

    topics_payload = read_json(DATA_DIR / "today_topics.json", default={})
    key = "selected_midday" if slot == "midday" else "selected_evening"
    chosen = topics_payload.get(key) or topics_payload.get("selected_midday")
    if not chosen:
        raise RuntimeError("No topic found in data/today_topics.json — run trend_hunter.py first.")

    topic = chosen["topic"]
    hook_hint = chosen.get("hook", "")
    angle = chosen.get("viral_angle", "")
    selected_dur = f"{cfg['scripts']['slot_duration_map'].get(slot, 45)}s"

    raw_data: dict[str, Any]
    engine_name = "template_fallback"
    if not dry_run and os.getenv("LLM_API_KEY", "").strip():
        try:
            prompt = _build_llm_prompt(topic, hook_hint, angle, _read_learnings_summary())
            raw_data = _call_llm_json(prompt, cfg)
            engine_name = os.getenv("LLM_PROVIDER", cfg["scripts"]["llm"].get("provider", "gemini"))
            logger.info("Generated scripts via LLM (%s) for topic: %s", engine_name, topic)
        except Exception as exc:
            logger.warning("LLM generation failed (%s) — falling back to template engine.", exc)
            raw_data = _template_fallback(topic, hook_hint)
    else:
        raw_data = _template_fallback(topic, hook_hint)
        logger.info("Generated scripts via strategist template fallback for topic: %s", topic)

    normalized = _normalize_output(raw_data, engine_name)
    out_payload = {
        "date": date_str,
        "slot": slot,
        "generated_at": now_utc().isoformat(),
        "topic": topic,
        "topic_score": chosen.get("total_score", 0),
        "region": chosen.get("region", "US/GB"),
        "selected_duration": selected_dur,
        **normalized,
    }

    out_path = DATA_DIR / f"scripts_{slot}.json"
    write_json(out_path, out_payload)
    report_path = write_scripts_report(date_str, slot, topic, selected_dur, normalized)
    logger.info("Saved scripts JSON -> %s | report -> %s", out_path, report_path)
    return out_payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Job 2: Viral Script Engine")
    parser.add_argument("--slot", choices=["midday", "evening"], default="midday")
    parser.add_argument("--dry-run", action="store_true", help="Skip LLM API calls and test fallback")
    args = parser.parse_args()
    run(slot=args.slot, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

"""Job 3: Auto Video Production Engine for Dopamine Detox Club.

Pipeline (100% cloud-friendly for GitHub Actions Ubuntu runners):
1. Rotate free edge-tts voices (en-US-GuyNeural, en-US-AriaNeural, en-GB-RyanNeural)
2. Fetch free vertical stock clips from Pexels API (primary) / Pixabay API (backup)
3. Transcribe voiceover word-by-word via faster-whisper (tiny/base, CPU int8)
4. Generate Hormozi-style ASS captions (bold white + yellow active word + 0-3s hook)
5. Edit with FFmpeg: 1080x1920, 2-3s fast cuts, subtle zoom, BGM at -25dB, burned captions
6. Export output/<slot>/final.mp4 + output/<slot>/thumbnail.jpg
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import random
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageDraw, ImageFont

from src.utils import (
    ASSETS_DIR,
    DATA_DIR,
    OUTPUT_DIR,
    ensure_dirs,
    get_logger,
    load_config,
    now_eastern,
    now_utc,
    read_json,
    retry,
    write_json,
)

logger = get_logger("video_maker")


def _pick_voice(voices: list[str], slot: str, tz_name: str) -> str:
    """Deterministically rotate US/UK voices across days and slots."""
    day_num = now_eastern(tz_name).timetuple().tm_yday
    offset = 0 if slot == "midday" else 1
    return voices[(day_num + offset) % len(voices)]


def _ass_time(seconds: float) -> str:
    """Format seconds into ASS timestamp H:MM:SS.cc."""
    seconds = max(0.0, seconds)
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    cs = int(round((seconds - math.floor(seconds)) * 100))
    if cs == 100:
        secs += 1
        cs = 0
    return f"{hrs}:{mins:02d}:{secs:02d}.{cs:02d}"


def _hex_to_ass_bgr(hex_color: str) -> str:
    """Convert #RRGGBB to ASS &H00BBGGRR& color code."""
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return "&H00FFFFFF&"
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H00{b}{g}{r}&".upper()


def _escape_ass(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").strip()


def _find_font(preferred: Path, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load custom brand font if bundled, else fall back to common system bold fonts."""
    candidates = [
        preferred,
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        Path("C:/Windows/Fonts/arialbd.ttf"),
        Path("C:/Windows/Fonts/impact.ttf"),
    ]
    for path in candidates:
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size)
            except OSError:
                continue
    return ImageFont.load_default()


async def _synthesize_edge_tts(text: str, voice: str, rate: str, out_mp3: Path) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    await communicate.save(str(out_mp3))


def generate_voiceover(text: str, voice: str, rate: str, out_mp3: Path) -> Path:
    """Generate crisp US/UK narration MP3 with free edge-tts."""
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    logger.info("Synthesizing voiceover with edge-tts voice=%s rate=%s", voice, rate)
    asyncio.run(_synthesize_edge_tts(text, voice, rate, out_mp3))
    if not out_mp3.exists() or out_mp3.stat().st_size == 0:
        raise RuntimeError("edge-tts produced an empty audio file.")
    return out_mp3


def get_audio_duration(audio_path: Path) -> float:
    """Return exact duration in seconds using ffprobe."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe is not installed on PATH.")
    cmd = [
        ffprobe, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(res.stdout.strip())


def transcribe_word_timestamps(audio_path: Path, model_size: str = "base") -> list[dict[str, Any]]:
    """Run faster-whisper (CPU int8) to obtain accurate word-level timings."""
    from faster_whisper import WhisperModel

    logger.info("Transcribing captions with faster-whisper (%s, cpu int8)...", model_size)
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(audio_path), word_timestamps=True, language="en")

    words: list[dict[str, Any]] = []
    for seg in segments:
        for w in seg.words or []:
            token = w.word.strip()
            if token:
                words.append({"word": token, "start": float(w.start), "end": float(w.end)})
    logger.info("Extracted %d word timestamps.", len(words))
    return words


def build_hormozi_ass(
    words: list[dict[str, Any]],
    hook_overlay: str,
    highlight_keywords: list[str],
    video_cfg: dict[str, Any],
    total_duration: float,
    out_ass: Path,
) -> Path:
    """Build Hormozi-style ASS subtitles: big bold white, yellow active word + 0-3s hook."""
    w = int(video_cfg["width"])
    h = int(video_cfg["height"])
    cap = video_cfg["captions"]
    font_size = int(cap.get("font_size", 72))
    white = _hex_to_ass_bgr(cap.get("text_color", "#FFFFFF"))
    yellow = _hex_to_ass_bgr(cap.get("highlight_color", "#FFD400"))
    black = _hex_to_ass_bgr(cap.get("stroke_color", "#000000"))
    stroke = int(cap.get("stroke_width", 6))
    chunk_size = int(cap.get("words_per_chunk", 3))
    margin_v = int(h * (1.0 - float(cap.get("vertical_position_pct", 62)) / 100.0))
    hook_secs = min(total_duration, float(video_cfg.get("hook_overlay_seconds", 3.0)))
    kw_set = {k.lower().strip() for k in highlight_keywords}

    # Use bundled font name if present, else Arial/DejaVu fallback that libass finds cleanly
    font_family = "Montserrat ExtraBold" if Path(cap.get("font_path", "")).exists() else "DejaVu Sans"

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font_family},{font_size},{white},{yellow},{black},&H80000000&,-1,0,0,0,100,100,1,0,1,{stroke},3,2,60,60,{margin_v},1
Style: Hook,{font_family},{max(56, font_size - 8)},{yellow},{white},{black},&HA0000000&,-1,0,0,0,100,100,1,0,3,18,0,8,70,70,220,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []

    # 0-3s attention-grabbing hook banner in top safe zone
    if hook_overlay:
        events.append(
            f"Dialogue: 2,{_ass_time(0.0)},{_ass_time(hook_secs)},Hook,,0,0,0,,"
            f"{{\\fad(80,180)}}{_escape_ass(hook_overlay.upper())}"
        )

    # Word-by-word active highlight inside compact 3-word chunks
    for i in range(0, len(words), chunk_size):
        chunk = words[i : i + chunk_size]
        for active_idx, active_word in enumerate(chunk):
            start_t = active_word["start"]
            end_t = (
                chunk[active_idx + 1]["start"]
                if active_idx + 1 < len(chunk)
                else max(active_word["end"], start_t + 0.12)
            )
            rendered_tokens: list[str] = []
            for j, item in enumerate(chunk):
                raw_txt = _escape_ass(item["word"]).upper()
                norm = re.sub(r"[^a-z0-9]", "", raw_txt.lower())
                if j == active_idx:
                    rendered_tokens.append(f"{{\\c{yellow}\\fscx112\\fscy112}}{raw_txt}{{\\c{white}\\fscx100\\fscy100}}")
                elif norm in kw_set:
                    rendered_tokens.append(f"{{\\c{yellow}}}{raw_txt}{{\\c{white}}}")
                else:
                    rendered_tokens.append(raw_txt)
            line_text = " ".join(rendered_tokens)
            events.append(
                f"Dialogue: 1,{_ass_time(start_t)},{_ass_time(end_t)},Caption,,0,0,0,,{line_text}"
            )

    out_ass.parent.mkdir(parents=True, exist_ok=True)
    out_ass.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return out_ass


@retry(attempts=2, backoff_seconds=2.0, logger=logger)
def _fetch_pexels_clips(query: str, api_key: str, per_page: int = 3) -> list[str]:
    resp = requests.get(
        "https://api.pexels.com/videos/search",
        headers={"Authorization": api_key},
        params={"query": query, "orientation": "portrait", "size": "medium", "per_page": per_page},
        timeout=20,
    )
    resp.raise_for_status()
    urls: list[str] = []
    for vid in resp.json().get("videos", []):
        files = sorted(
            vid.get("video_files", []),
            key=lambda f: abs(int(f.get("height", 0)) - 1920),
        )
        mp4s = [f["link"] for f in files if f.get("file_type") == "video/mp4" and f.get("link")]
        if mp4s:
            urls.append(mp4s[0])
    return urls


@retry(attempts=2, backoff_seconds=2.0, logger=logger)
def _fetch_pixabay_clips(query: str, api_key: str, per_page: int = 3) -> list[str]:
    resp = requests.get(
        "https://pixabay.com/api/videos/",
        params={"key": api_key, "q": query, "per_page": per_page, "safesearch": "true"},
        timeout=20,
    )
    resp.raise_for_status()
    urls: list[str] = []
    for hit in resp.json().get("hits", []):
        vids = hit.get("videos", {})
        choice = vids.get("medium") or vids.get("large") or vids.get("small")
        if choice and choice.get("url"):
            urls.append(choice["url"])
    return urls


def download_stock_clips(
    queries: list[str],
    work_dir: Path,
    needed_clips: int,
) -> list[Path]:
    """Download free vertical stock clips from Pexels (primary) and Pixabay (backup)."""
    pexels_key = os.getenv("PEXELS_API_KEY", "").strip()
    pixabay_key = os.getenv("PIXABAY_API_KEY", "").strip()
    clips_dir = work_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    urls: list[str] = []
    for q in queries:
        if len(urls) >= needed_clips:
            break
        if pexels_key:
            try:
                urls.extend(_fetch_pexels_clips(q, pexels_key, per_page=2))
            except Exception as exc:
                logger.warning("Pexels query '%s' failed: %s", q, exc)
        if len(urls) < needed_clips and pixabay_key:
            try:
                urls.extend(_fetch_pixabay_clips(q, pixabay_key, per_page=2))
            except Exception as exc:
                logger.warning("Pixabay query '%s' failed: %s", q, exc)

    unique_urls = list(dict.fromkeys(urls))[:needed_clips]
    saved: list[Path] = []
    for idx, url in enumerate(unique_urls):
        dest = clips_dir / f"raw_{idx:02d}.mp4"
        try:
            with requests.get(url, stream=True, timeout=40) as resp:
                resp.raise_for_status()
                with dest.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=1 << 16):
                        fh.write(chunk)
            if dest.stat().st_size > 10_000:
                saved.append(dest)
        except Exception as exc:
            logger.warning("Failed downloading clip %s: %s", url, exc)

    logger.info("Downloaded %d stock video clips (target: %d).", len(saved), needed_clips)
    return saved


def _make_moody_fallback_clip(dest: Path, duration: float, w: int, h: int, fps: int, color_hex: str) -> Path:
    """Create a sleek dark fallback background clip if stock APIs fail."""
    cmd = [
        "ffmpeg", "-y", "-f", "lavfi",
        "-i", f"color=c={color_hex}:s={w}x{h}:r={fps}:d={duration:.2f}",
        "-vf", "vignette=PI/4",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-an",
        str(dest),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return dest


def _prepare_segment(src: Path, dest: Path, duration: float, video_cfg: dict[str, Any]) -> Path:
    """Crop/scale to 9:16 1080x1920 with subtle zoom-in momentum and fast-cut duration."""
    w = int(video_cfg["width"])
    h = int(video_cfg["height"])
    fps = int(video_cfg["fps"])
    zoom = float(video_cfg.get("zoom_factor", 1.08))
    frames = max(1, int(round(duration * fps)))
    step = (zoom - 1.0) / frames

    vf = (
        f"scale={w}:{h}:force_original_aspect_ratio=increase,"
        f"crop={w}:{h},"
        f"zoompan=z='min(1+{step:.6f}*on,{zoom:.3f})':d=1:"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps},"
        f"eq=contrast=1.06:brightness=-0.06:saturation=0.92,"
        f"format=yuv420p"
    )
    cmd = [
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(src),
        "-t", f"{duration:.2f}", "-vf", vf,
        "-r", str(fps), "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-an",
        str(dest),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return dest


def _pick_bgm_track() -> Path | None:
    music_dir = ASSETS_DIR / "music"
    if not music_dir.exists():
        return None
    tracks = list(music_dir.glob("*.mp3")) + list(music_dir.glob("*.wav"))
    return random.choice(tracks) if tracks else None


def render_final_video(
    segments: list[Path],
    voice_mp3: Path,
    ass_path: Path,
    out_mp4: Path,
    duration: float,
    video_cfg: dict[str, Any],
) -> Path:
    """Concatenate fast-cut clips, duck BGM to -25dB, burn Hormozi captions."""
    concat_file = out_mp4.parent / "concat.txt"
    lines = [f"file '{seg.resolve().as_posix()}'" for seg in segments]
    concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Escape ASS path cleanly for FFmpeg subtitles filter
    ass_escaped = ass_path.resolve().as_posix().replace(":", r"\:")
    bgm = _pick_bgm_track()
    bgm_db = float(video_cfg.get("bgm_volume_db", -25))

    if bgm:
        logger.info("Mixing background music track: %s at %.1f dB", bgm.name, bgm_db)
        filter_complex = (
            f"[0:v]ass='{ass_escaped}'[v];"
            f"[2:a]volume={bgm_db}dB,afade=t=out:st={max(0.0, duration - 1.5):.2f}:d=1.5[bgm];"
            f"[1:a][bgm]amix=inputs=2:duration=first:dropout_transition=2[a]"
        )
        cmd = [
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat_file),
            "-i", str(voice_mp3),
            "-stream_loop", "-1", "-i", str(bgm),
            "-filter_complex", filter_complex,
            "-map", "[v]", "-map", "[a]",
            "-t", f"{duration:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_mp4),
        ]
    else:
        logger.warning("No royalty-free track found in assets/music/ — rendering voiceover only.")
        cmd = [
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat_file),
            "-i", str(voice_mp3),
            "-vf", f"ass='{ass_escaped}'",
            "-map", "0:v", "-map", "1:a",
            "-t", f"{duration:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_mp4),
        ]

    subprocess.run(cmd, check=True)
    return out_mp4


def generate_thumbnail(hook_overlay: str, topic: str, out_jpg: Path, video_cfg: dict[str, Any]) -> Path:
    """Create a crisp 1080x1920 high-contrast thumbnail using Pillow."""
    w = int(video_cfg["width"])
    h = int(video_cfg["height"])
    img = Image.new("RGB", (w, h), (12, 14, 18))
    draw = ImageDraw.Draw(img)

    # Subtle vertical gradient for premium dark-psychology vibe
    for y in range(h):
        ratio = y / h
        r = int(12 + 16 * (1.0 - ratio))
        g = int(14 + 10 * (1.0 - ratio))
        b = int(20 + 22 * ratio)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    # Top accent bar + channel badge
    draw.rectangle([80, 180, w - 80, 192], fill=(255, 212, 0))
    badge_font = _find_font(ASSETS_DIR / "fonts" / "Montserrat-ExtraBold.ttf", 40)
    draw.text((w // 2, 260), "DOPAMINE DETOX CLUB", font=badge_font, fill=(255, 212, 0), anchor="mm")

    # Huge wrapped hook text (white + yellow punch)
    title_font = _find_font(ASSETS_DIR / "fonts" / "Montserrat-ExtraBold.ttf", 108)
    words = (hook_overlay or topic).upper().split()
    lines: list[str] = []
    cur: list[str] = []
    for word in words:
        trial = " ".join(cur + [word])
        if len(trial) <= 13:
            cur.append(word)
        else:
            if cur:
                lines.append(" ".join(cur))
            cur = [word]
    if cur:
        lines.append(" ".join(cur))

    y_start = h // 2 - (len(lines) * 130) // 2
    for idx, line in enumerate(lines[:5]):
        color = (255, 212, 0) if idx == len(lines) - 1 else (255, 255, 255)
        draw.text(
            (w // 2, y_start + idx * 132),
            line,
            font=title_font,
            fill=color,
            anchor="mm",
            stroke_width=8,
            stroke_fill=(0, 0, 0),
        )

    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out_jpg), format="JPEG", quality=92)
    return out_jpg


def run(slot: str = "midday", dry_run: bool = False) -> dict[str, Any]:
    """Produce final.mp4 + thumbnail.jpg for the selected script slot."""
    ensure_dirs()
    cfg = load_config()
    video_cfg = cfg["video"]
    tz_name = cfg.get("timezone", "America/New_York")

    script_payload = read_json(DATA_DIR / f"scripts_{slot}.json", default={})
    if not script_payload:
        raise RuntimeError(f"Missing data/scripts_{slot}.json — run script_writer.py first.")

    selected_dur = script_payload["selected_duration"]
    version = script_payload["versions"][selected_dur]
    spoken_text = version["spoken_text"]
    hook_overlay = script_payload["hook_overlay"]
    highlight_keywords = script_payload.get("highlight_keywords", [])
    queries = script_payload.get("stock_queries", video_cfg["stock_queries_fallback"])
    voice = _pick_voice(video_cfg["voices"], slot, tz_name)

    slot_dir = OUTPUT_DIR / slot
    slot_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = slot_dir / "final.mp4"
    out_jpg = slot_dir / "thumbnail.jpg"
    out_ass = slot_dir / "captions.ass"
    voice_mp3 = slot_dir / "voice.mp3"

    # Always generate thumbnail so Pillow pipeline is verified even in dry-run
    generate_thumbnail(hook_overlay, script_payload["topic"], out_jpg, video_cfg)

    if dry_run or not shutil.which("ffmpeg"):
        if not shutil.which("ffmpeg"):
            logger.warning("FFmpeg not found on this machine — generated thumbnail + metadata manifest only.")
        else:
            logger.info("Dry-run mode: skipping heavy TTS/Whisper/FFmpeg render.")
        manifest = {
            "slot": slot,
            "voice": voice,
            "duration_label": selected_dur,
            "thumbnail_path": str(out_jpg),
            "video_path": str(out_mp4),
            "rendered": False,
            "generated_at": now_utc().isoformat(),
        }
        write_json(slot_dir / "render_manifest.json", manifest)
        return manifest

    # Full production pipeline (GitHub Actions Ubuntu runner)
    generate_voiceover(spoken_text, voice, video_cfg.get("voice_rate", "+6%"), voice_mp3)
    duration = get_audio_duration(voice_mp3)
    logger.info("Voiceover duration: %.2fs", duration)

    words = transcribe_word_timestamps(voice_mp3, model_size=video_cfg.get("whisper_model", "base"))
    build_hormozi_ass(words, hook_overlay, highlight_keywords, video_cfg, duration, out_ass)

    clip_len = (float(video_cfg["clip_min_seconds"]) + float(video_cfg["clip_max_seconds"])) / 2.0
    needed = max(4, math.ceil(duration / clip_len))
    raw_clips = download_stock_clips(queries, slot_dir, needed)

    fallback_colors = ["0x10131A", "0x151A22", "0x0D1117", "0x181B24"]
    if not raw_clips:
        logger.warning("No stock clips downloaded — generating moody dark gradient fallback clips.")
        raw_clips = [
            _make_moody_fallback_clip(
                slot_dir / f"fallback_{i}.mp4",
                clip_len + 0.5,
                int(video_cfg["width"]),
                int(video_cfg["height"]),
                int(video_cfg["fps"]),
                fallback_colors[i % len(fallback_colors)],
            )
            for i in range(4)
        ]

    segments: list[Path] = []
    remaining = duration
    idx = 0
    while remaining > 0.1:
        seg_dur = min(remaining, random.uniform(float(video_cfg["clip_min_seconds"]), float(video_cfg["clip_max_seconds"])))
        src_clip = raw_clips[idx % len(raw_clips)]
        seg_path = slot_dir / f"seg_{idx:03d}.mp4"
        _prepare_segment(src_clip, seg_path, seg_dur, video_cfg)
        segments.append(seg_path)
        remaining -= seg_dur
        idx += 1

    render_final_video(segments, voice_mp3, out_ass, out_mp4, duration, video_cfg)

    manifest = {
        "slot": slot,
        "topic": script_payload["topic"],
        "voice": voice,
        "duration_label": selected_dur,
        "actual_seconds": round(duration, 2),
        "video_path": str(out_mp4),
        "thumbnail_path": str(out_jpg),
        "rendered": True,
        "size_mb": round(out_mp4.stat().st_size / (1024 * 1024), 2),
        "generated_at": now_utc().isoformat(),
    }
    write_json(slot_dir / "render_manifest.json", manifest)
    logger.info("Rendered %s (%.2fs, %.2f MB) + thumbnail.", out_mp4, duration, manifest["size_mb"])
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Job 3: Auto Video Production Engine")
    parser.add_argument("--slot", choices=["midday", "evening"], default="midday")
    parser.add_argument("--dry-run", action="store_true", help="Generate thumbnail + manifest only")
    args = parser.parse_args()
    run(slot=args.slot, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

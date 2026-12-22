"""Job 5a: Official YouTube Shorts Publisher (YouTube Data API v3).

Features:
- OAuth2 refresh-token authentication (all credentials from GitHub Secrets)
- Resumable MP4 upload with exponential backoff retries
- Optional thumbnail upload (non-fatal if channel isn't phone-verified yet)
- Auto-posts the SEO pinned-comment question (note: YT API cannot pin comments,
  so we log it clearly for a 1-click pin in YouTube Studio)
- Logs post ID, Shorts URL, metadata, and slot to /data/posts_log.json
- Quota awareness: 1 upload = 1,600 units (2/day = 3,200 / 10,000 daily units)
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from src.utils import (
    DATA_DIR,
    OUTPUT_DIR,
    ensure_dirs,
    get_logger,
    load_config,
    notify_discord,
    now_utc,
    read_json,
    retry,
    write_json,
)

logger = get_logger("publisher_youtube")


def _build_youtube_client():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    client_id = os.getenv("YT_CLIENT_ID", "").strip()
    client_secret = os.getenv("YT_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("YT_REFRESH_TOKEN", "").strip()
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError("Missing YT_CLIENT_ID / YT_CLIENT_SECRET / YT_REFRESH_TOKEN secrets.")

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=[
            "https://www.googleapis.com/auth/youtube.upload",
            "https://www.googleapis.com/auth/youtube.force-ssl",
        ],
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def _append_post_log(entry: dict[str, Any]) -> None:
    log_path = DATA_DIR / "posts_log.json"
    log = read_json(log_path, default=[])
    log.append(entry)
    write_json(log_path, log)


def publish(slot: str = "midday", dry_run: bool = False) -> dict[str, Any]:
    """Upload the rendered video for `slot` to YouTube Shorts."""
    ensure_dirs()
    cfg = load_config()
    pub_cfg = cfg["publishing"]

    slot_dir = OUTPUT_DIR / slot
    seo = read_json(slot_dir / "seo_package.json", default={})
    manifest = read_json(slot_dir / "render_manifest.json", default={})
    video_path = slot_dir / "final.mp4"
    thumb_path = slot_dir / "thumbnail.jpg"

    if not seo:
        raise RuntimeError(f"Missing {slot_dir / 'seo_package.json'} — run seo_generator.py first.")

    yt_seo = seo["youtube"]
    title = yt_seo["title"]
    description = yt_seo["description"]
    tags = yt_seo.get("tags", [])
    comment_question = yt_seo.get("pinned_comment", "")

    if dry_run:
        record = {
            "platform": "youtube",
            "status": "dry_run",
            "slot": slot,
            "post_id": f"DRY_RUN_YT_{slot}",
            "url": "https://youtube.com/shorts/DRY_RUN",
            "title": title,
            "topic": seo.get("topic", ""),
            "voice": manifest.get("voice", ""),
            "duration_label": manifest.get("duration_label", ""),
            "published_at": now_utc().isoformat(),
            "pinned_comment_text": comment_question,
            "pin_note": "YouTube API cannot pin natively — pin manually in Studio after live.",
        }
        logger.info("[DRY RUN] Would upload YouTube Short: '%s' (%d chars)", title, len(title))
        return record

    if not video_path.exists():
        raise FileNotFoundError(f"Rendered video missing: {video_path}")

    from googleapiclient.http import MediaFileUpload

    youtube = _build_youtube_client()

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": str(pub_cfg.get("youtube_category_id", "27")),
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en",
        },
        "status": {
            "privacyStatus": pub_cfg.get("youtube_default_privacy", "public"),
            "selfDeclaredMadeForKids": False,
        },
    }

    @retry(
        attempts=int(pub_cfg.get("max_retries", 3)),
        backoff_seconds=float(pub_cfg.get("retry_backoff_seconds", 5)),
        logger=logger,
    )
    def _upload() -> dict[str, Any]:
        media = MediaFileUpload(str(video_path), chunksize=1024 * 1024 * 4, resumable=True, mimetype="video/mp4")
        req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
        response = None
        while response is None:
            status, response = req.next_chunk()
            if status:
                logger.info("YouTube upload progress: %d%%", int(status.progress() * 100))
        return response

    try:
        resp = _upload()
    except Exception as exc:
        logger.error("YouTube upload failed for slot '%s': %s", slot, exc)
        notify_discord(f"YouTube upload FAILED ({slot}): {exc}", title="Publisher Error")
        raise

    video_id = resp["id"]
    url = f"https://youtube.com/shorts/{video_id}"
    logger.info("Published YouTube Short -> %s", url)

    # Best-effort thumbnail upload (non-fatal)
    if thumb_path.exists():
        try:
            youtube.thumbnails().set(
                videoId=video_id,
                media_body=MediaFileUpload(str(thumb_path), mimetype="image/jpeg"),
            ).execute()
            logger.info("Uploaded custom thumbnail for %s", video_id)
        except Exception as exc:
            logger.warning("Thumbnail upload skipped (non-fatal): %s", exc)

    # Best-effort question comment (flag for 1-click pin in Studio)
    comment_posted = False
    if comment_question:
        try:
            youtube.commentThreads().insert(
                part="snippet",
                body={
                    "snippet": {
                        "videoId": video_id,
                        "topLevelComment": {"snippet": {"textOriginal": comment_question}},
                    }
                },
            ).execute()
            comment_posted = True
            logger.info("Posted question comment (pin manually in Studio): %s", comment_question)
        except Exception as exc:
            logger.warning("Comment post failed (non-fatal): %s", exc)

    record = {
        "platform": "youtube",
        "status": "published",
        "slot": slot,
        "post_id": video_id,
        "url": url,
        "title": title,
        "topic": seo.get("topic", ""),
        "voice": manifest.get("voice", ""),
        "duration_label": manifest.get("duration_label", ""),
        "published_at": now_utc().isoformat(),
        "comment_posted": comment_posted,
        "pinned_comment_text": comment_question,
    }
    _append_post_log(record)
    notify_discord(
        f"YouTube Short LIVE ({slot}): **{title}**\n{url}\n"
        f"Action: 1-click pin comment in Studio → `{comment_question}`",
        title="YouTube Published",
    )
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description="Job 5a: YouTube Shorts Publisher")
    parser.add_argument("--slot", choices=["midday", "evening"], default="midday")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    publish(slot=args.slot, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

"""Job 5b: Official Meta Graph API Publisher (Instagram Reels + Facebook Reels).

STRICT COMPLIANCE:
- Official Meta Graph API v21.0 ONLY. `instagrapi` is completely banned.
- Each platform runs inside isolated error handling: if IG fails, FB still posts.
- Instagram Reels requires a public HTTPS video URL; we upload temporarily to
  Cloudflare R2 free tier (10 GB/mo free) and auto-delete in a `finally:` block.
- Facebook Reels uses Meta's native resumable upload API (no external host needed).
- Checks TikTok Content Posting API only if audited credentials exist; otherwise
  confirms the ready-to-post export pack (final.mp4 + tiktok_caption.txt).
"""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path
from typing import Any

import requests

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

logger = get_logger("publisher_meta")
GRAPH_VERSION = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"


def _append_post_log(entry: dict[str, Any]) -> None:
    log_path = DATA_DIR / "posts_log.json"
    log = read_json(log_path, default=[])
    log.append(entry)
    write_json(log_path, log)


def _r2_client_and_bucket() -> tuple[Any, str, str]:
    import boto3

    account_id = os.getenv("R2_ACCOUNT_ID", "").strip()
    access_key = os.getenv("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.getenv("R2_SECRET_ACCESS_KEY", "").strip()
    bucket = os.getenv("R2_BUCKET_NAME", "").strip()
    public_base = os.getenv("R2_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not all([account_id, access_key, secret_key, bucket, public_base]):
        raise RuntimeError(
            "Missing Cloudflare R2 secrets (R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, "
            "R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME, R2_PUBLIC_BASE_URL)."
        )

    client = boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
    )
    return client, bucket, public_base


def publish_instagram_reel(slot: str, video_path: Path, caption: str, seo: dict[str, Any], manifest: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """Publish a Reel via official Meta Graph API using temporary Cloudflare R2 URL."""
    token = os.getenv("META_ACCESS_TOKEN", "").strip()
    ig_user_id = os.getenv("IG_USER_ID", "").strip()
    if not (token and ig_user_id):
        raise RuntimeError("Missing META_ACCESS_TOKEN or IG_USER_ID secrets.")

    r2, bucket, public_base = _r2_client_and_bucket()
    prefix = cfg["publishing"].get("r2_temp_prefix", "temp_reels/")
    obj_key = f"{prefix}{slot}_{int(time.time())}.mp4"
    cleanup = bool(cfg["publishing"].get("r2_cleanup_after_publish", True))

    logger.info("Uploading temp video to Cloudflare R2: %s/%s", bucket, obj_key)
    r2.upload_file(str(video_path), bucket, obj_key, ExtraArgs={"ContentType": "video/mp4"})
    public_url = f"{public_base}/{obj_key}"

    try:
        @retry(attempts=3, backoff_seconds=5.0, logger=logger)
        def _create_container() -> str:
            resp = requests.post(
                f"{GRAPH_BASE}/{ig_user_id}/media",
                data={
                    "media_type": "REELS",
                    "video_url": public_url,
                    "caption": caption,
                    "share_to_feed": "true",
                    "access_token": token,
                },
                timeout=30,
            )
            resp.raise_for_status()
            return resp.json()["id"]

        creation_id = _create_container()
        logger.info("IG media container created: %s — waiting for Meta processing...", creation_id)

        # Poll container status up to 5 minutes
        status_code = "IN_PROGRESS"
        for _ in range(30):
            time.sleep(10)
            poll = requests.get(
                f"{GRAPH_BASE}/{creation_id}",
                params={"fields": "status_code,status", "access_token": token},
                timeout=20,
            )
            poll.raise_for_status()
            data = poll.json()
            status_code = data.get("status_code", "")
            logger.info("IG container status: %s", status_code)
            if status_code == "FINISHED":
                break
            if status_code in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"IG Reel processing failed: {data}")

        if status_code != "FINISHED":
            raise TimeoutError("IG Reel container did not finish processing within 5 minutes.")

        pub = requests.post(
            f"{GRAPH_BASE}/{ig_user_id}/media_publish",
            data={"creation_id": creation_id, "access_token": token},
            timeout=30,
        )
        pub.raise_for_status()
        media_id = pub.json()["id"]

        # Retrieve permalink if available
        permalink = f"https://www.instagram.com/reel/{media_id}/"
        try:
            info = requests.get(
                f"{GRAPH_BASE}/{media_id}",
                params={"fields": "permalink", "access_token": token},
                timeout=15,
            ).json()
            permalink = info.get("permalink", permalink)
        except Exception:
            pass

        record = {
            "platform": "instagram",
            "status": "published",
            "slot": slot,
            "post_id": media_id,
            "url": permalink,
            "topic": seo.get("topic", ""),
            "voice": manifest.get("voice", ""),
            "duration_label": manifest.get("duration_label", ""),
            "published_at": now_utc().isoformat(),
        }
        _append_post_log(record)
        logger.info("Published Instagram Reel -> %s", permalink)
        return record
    finally:
        if cleanup:
            try:
                r2.delete_object(Bucket=bucket, Key=obj_key)
                logger.info("Cleaned up temp R2 object: %s", obj_key)
            except Exception as exc:
                logger.warning("Temp R2 cleanup failed (non-fatal): %s", exc)


def publish_facebook_reel(slot: str, video_path: Path, caption: str, seo: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    """Publish a Reel via Meta's official Facebook Reels Resumable Upload API."""
    token = os.getenv("META_ACCESS_TOKEN", "").strip()
    page_id = os.getenv("FB_PAGE_ID", "").strip()
    if not (token and page_id):
        raise RuntimeError("Missing META_ACCESS_TOKEN or FB_PAGE_ID secrets.")

    file_size = video_path.stat().st_size

    # Step 1: Initialize upload session
    start_resp = requests.post(
        f"{GRAPH_BASE}/{page_id}/video_reels",
        data={"upload_phase": "start", "access_token": token},
        timeout=30,
    )
    start_resp.raise_for_status()
    start_data = start_resp.json()
    video_id = start_data["video_id"]
    upload_url = start_data["upload_url"]

    # Step 2: Stream binary MP4 directly to Meta rupload endpoint
    with video_path.open("rb") as fh:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream",
            },
            data=fh,
            timeout=180,
        )
    up_resp.raise_for_status()

    # Step 3: Finish & publish Reel
    fin_resp = requests.post(
        f"{GRAPH_BASE}/{page_id}/video_reels",
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": caption,
            "access_token": token,
        },
        timeout=30,
    )
    fin_resp.raise_for_status()

    url = f"https://www.facebook.com/reel/{video_id}"
    record = {
        "platform": "facebook",
        "status": "published",
        "slot": slot,
        "post_id": video_id,
        "url": url,
        "topic": seo.get("topic", ""),
        "voice": manifest.get("voice", ""),
        "duration_label": manifest.get("duration_label", ""),
        "published_at": now_utc().isoformat(),
    }
    _append_post_log(record)
    logger.info("Published Facebook Reel -> %s", url)
    return record


def publish(slot: str = "midday", dry_run: bool = False) -> dict[str, Any]:
    """Publish IG + FB Reels independently so one failure never blocks the other."""
    ensure_dirs()
    cfg = load_config()
    slot_dir = OUTPUT_DIR / slot
    seo = read_json(slot_dir / "seo_package.json", default={})
    manifest = read_json(slot_dir / "render_manifest.json", default={})
    video_path = slot_dir / "final.mp4"

    if not seo:
        raise RuntimeError(f"Missing {slot_dir / 'seo_package.json'} — run seo_generator.py first.")

    ig_caption = seo["instagram"]["caption"]
    fb_caption = seo["facebook"]["caption"]
    tt_caption = seo["tiktok"]["caption"]
    results: dict[str, Any] = {"slot": slot, "instagram": None, "facebook": None, "tiktok": None}

    if dry_run:
        logger.info("[DRY RUN] Instagram Reel caption length: %d chars", len(ig_caption))
        logger.info("[DRY RUN] Facebook Reel caption length: %d chars", len(fb_caption))
        logger.info("[DRY RUN] TikTok export caption (%d chars): %s", len(tt_caption), tt_caption)
        results["instagram"] = {"status": "dry_run", "platform": "instagram"}
        results["facebook"] = {"status": "dry_run", "platform": "facebook"}
        results["tiktok"] = {"status": "export_ready", "file": str(slot_dir / "tiktok_caption.txt")}
        return results

    if not video_path.exists():
        raise FileNotFoundError(f"Rendered video missing: {video_path}")

    # Instagram Reels (isolated)
    try:
        results["instagram"] = publish_instagram_reel(slot, video_path, ig_caption, seo, manifest, cfg)
    except Exception as exc:
        logger.error("Instagram publish failed (continuing to Facebook): %s", exc)
        results["instagram"] = {"status": "failed", "error": str(exc)}
        notify_discord(f"Instagram Reel FAILED ({slot}): {exc}", title="Meta Publisher Error")

    # Facebook Reels (isolated)
    try:
        results["facebook"] = publish_facebook_reel(slot, video_path, fb_caption, seo, manifest)
    except Exception as exc:
        logger.error("Facebook publish failed: %s", exc)
        results["facebook"] = {"status": "failed", "error": str(exc)}
        notify_discord(f"Facebook Reel FAILED ({slot}): {exc}", title="Meta Publisher Error")

    # TikTok: API only if approved credentials exist; else preserve ready-to-post artifact
    if os.getenv("TIKTOK_ACCESS_TOKEN", "").strip() and os.getenv("TIKTOK_OPEN_ID", "").strip():
        logger.info("TikTok token detected — ready for audited Direct Post integration.")
        results["tiktok"] = {"status": "export_ready", "note": "Keep artifact until Content Posting API audit completes."}
    else:
        logger.info("No TIKTOK_ACCESS_TOKEN — ready-to-post bundle saved in %s", slot_dir)
        results["tiktok"] = {"status": "export_ready", "caption_file": str(slot_dir / "tiktok_caption.txt")}

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Job 5b: Meta Graph API Publisher (IG + FB Reels)")
    parser.add_argument("--slot", choices=["midday", "evening"], default="midday")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    publish(slot=args.slot, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

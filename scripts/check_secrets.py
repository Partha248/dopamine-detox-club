"""Lightweight preflight checker for Dopamine Detox Club GitHub Secrets.

Prints a clear matrix showing which secrets are present (never prints values!)
and which autopilot jobs will run live vs use safe fallback/skip modes.
"""

from __future__ import annotations

import os
from dotenv import load_dotenv
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if (ROOT_DIR / ".env").exists():
    load_dotenv(ROOT_DIR / ".env")

GROUPS = {
    "Job 1 — Trend Hunter (Live YouTube)": ["YT_API_KEY"],
    "Job 2/4 — LLM Script & SEO (Optional)": ["LLM_API_KEY"],
    "Job 3 — Stock Video (Pexels/Pixabay)": ["PEXELS_API_KEY", "PIXABAY_API_KEY"],
    "Job 5a/6/7 — YouTube OAuth + Analytics": ["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"],
    "Job 5b/6/7 — Meta Graph API (IG + FB)": ["META_ACCESS_TOKEN", "IG_USER_ID", "FB_PAGE_ID"],
    "Job 5b — Cloudflare R2 Temp Host (IG Reels)": [
        "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME", "R2_PUBLIC_BASE_URL"
    ],
    "Optional — TikTok Direct Post (Post-Audit)": ["TIKTOK_ACCESS_TOKEN", "TIKTOK_OPEN_ID"],
    "Optional — Discord Alerts": ["DISCORD_WEBHOOK_URL"],
}


def main() -> None:
    print("Dopamine Detox Club — Secrets Readiness Check\n")
    for label, keys in GROUPS.items():
        present = [k for k in keys if os.getenv(k, "").strip()]
        missing = [k for k in keys if k not in present]
        status = "READY" if len(present) == len(keys) else ("PARTIAL" if present else "MISSING")
        icon = {"READY": "[OK]", "PARTIAL": "[~]", "MISSING": "[--]"}[status]
        print(f"{icon} {label}: {len(present)}/{len(keys)}")
        if missing:
            print(f"      Missing: {', '.join(missing)}")
    print("\nNote: Never print or commit secret values. Add missing keys in GitHub -> Settings -> Secrets.")


if __name__ == "__main__":
    main()

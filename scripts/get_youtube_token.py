"""One-time helper to generate YT_REFRESH_TOKEN for GitHub Secrets.

Usage:
1. In Google Cloud Console -> APIs & Services -> Credentials:
   - Enable "YouTube Data API v3" and "YouTube Analytics API".
   - Create an OAuth 2.0 Client ID (Application type: Desktop app).
   - Download the JSON file and save it temporarily as client_secret.json
     (ignored by .gitignore — delete it after copying the token!).
2. Install the tiny auth helper if needed:
     python -m pip install google-auth-oauthlib
3. Run:
     python scripts/get_youtube_token.py client_secret.json
4. Copy the printed YT_CLIENT_ID, YT_CLIENT_SECRET, and YT_REFRESH_TOKEN
   into GitHub Repo -> Settings -> Secrets and variables -> Actions.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python scripts/get_youtube_token.py <path/to/client_secret.json>")
        sys.exit(1)

    secret_path = Path(sys.argv[1]).expanduser().resolve()
    if not secret_path.exists():
        print(f"Error: file not found -> {secret_path}")
        sys.exit(1)

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        print("Missing package. Run: python -m pip install google-auth-oauthlib")
        sys.exit(1)

    flow = InstalledAppFlow.from_client_secrets_file(str(secret_path), scopes=SCOPES)
    # access_type='offline' + prompt='consent' guarantees a refresh_token is returned
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

    raw = json.loads(secret_path.read_text(encoding="utf-8"))
    info = raw.get("installed") or raw.get("web") or {}

    print("\n=== COPY THESE INTO GITHUB ACTIONS SECRETS ===")
    print(f"YT_CLIENT_ID={info.get('client_id', '')}")
    print(f"YT_CLIENT_SECRET={info.get('client_secret', '')}")
    print(f"YT_REFRESH_TOKEN={creds.refresh_token or ''}")
    print("==============================================\n")
    if not creds.refresh_token:
        print("WARNING: No refresh_token returned. Revoke app access in your Google Account and rerun.")
    else:
        print("Reminder: Delete client_secret.json once you have saved the 3 secrets in GitHub.")


if __name__ == "__main__":
    main()

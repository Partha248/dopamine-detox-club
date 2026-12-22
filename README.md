# Dopamine Detox Club — 100% GitHub Actions Autopilot

A zero-paid-API, cloud-only short-form content engine built for **USA (70%) & UK (30%), ages 18–34** in the Dopamine Detox, Focus, Discipline, and Deep Work niche.

Everything — trend research, scripting, voiceover, word-timed captions, 9:16 FFmpeg rendering, SEO packaging, staggered publishing, analytics, self-learning, and safe community management — runs **100% on GitHub Actions**. Zero local GPU/CPU needed.

---

## Architecture Overview

| Workflow | Schedule (US EST) | Jobs Covered |
| :--- | :--- | :--- |
| `.github/workflows/daily_content.yml` | **6:00 AM EST** (`0 11 * * *`) | **Job 1** Viral Topic Hunter · **Job 2** Script Engine (30s/45s/60s) · **Job 3** Video Production · **Job 4** Per-Platform SEO |
| `.github/workflows/publish.yml` | **12:30 PM / 1:00 PM / 7:30 PM / 8:00 PM EST** | **Job 5** YouTube Shorts (`12:30` & `7:30`), IG + FB Reels (`1:00` & `8:00`), TikTok export pack |
| `.github/workflows/analytics.yml` | **10:00 PM EST** daily + **Sundays 11:00 PM EST** | **Job 6** 24h/72h KPIs, hook failure detection, `learnings.md` · **Job 7** Safe replies & daily polls |

> **Daylight Saving Time (EDT) Note:** GitHub Actions cron uses **UTC**. During US Daylight Saving Time (approx. 2nd Sunday of March → 1st Sunday of November), shift every cron UTC hour **earlier by 1 hour** so posts continue hitting exact US Eastern peak times.

---

## Quick Setup (15–20 Minutes)

### 1. Push This Repo to GitHub
Create a **private** GitHub repository (recommended so `/data` and `/reports` stay private). GitHub gives **2,000 free Linux minutes/month**; this pipeline uses roughly **300–450 minutes/month** for 2 videos/day.

```bash
git init
git add .
git commit -m "feat: initial Dopamine Detox Club autopilot"
git branch -M main
git remote add origin https://github.com/<your-username>/dopamine-detox-club.git
git push -u origin main
```

### 2. Add GitHub Secrets
Go to **Repo → Settings → Secrets and variables → Actions → New repository secret**.

#### Core (Required)
| Secret | How to Get It (Free) |
| :--- | :--- |
| `YT_API_KEY` | Google Cloud Console → Enable **YouTube Data API v3** → Credentials → Create API Key |
| `YT_CLIENT_ID` | Google Cloud Console → OAuth Consent Screen → Create OAuth Client ID (**Desktop app**) |
| `YT_CLIENT_SECRET` | From the same OAuth Client JSON |
| `YT_REFRESH_TOKEN` | Run a one-time OAuth flow with scopes `youtube.upload`, `youtube.force-ssl`, `yt-analytics.readonly` |
| `PEXELS_API_KEY` | [pexels.com/api](https://www.pexels.com/api/) (free, 200 req/hr) |
| `PIXABAY_API_KEY` | [pixabay.com/api/docs](https://pixabay.com/api/docs/) (free backup stock video API) |

#### Meta Graph API (Instagram Reels + Facebook Reels/Pages)
> `instagrapi` is **strictly banned** here. We use official Meta Graph API v21.0 only.

| Secret | How to Get It (Free) |
| :--- | :--- |
| `META_ACCESS_TOKEN` | Meta Business Manager → **System Users** → Generate permanent token with `instagram_basic`, `instagram_content_publish`, `instagram_manage_insights`, `instagram_manage_comments`, `pages_show_list`, `pages_read_engagement`, `pages_manage_posts` |
| `IG_USER_ID` | Must be an Instagram **Professional (Creator/Business)** account linked to your Facebook Page (`GET /me/accounts?fields=instagram_business_account`) |
| `FB_PAGE_ID` | Your Facebook Page numeric ID |

#### Cloudflare R2 Free Tier (Temp Public URL for Instagram Reels)
Instagram's API fetches Reels from a public HTTPS URL (it does not accept direct file upload). Free tier includes **10 GB/month storage + zero egress**. Every temp MP4 is **auto-deleted right after publishing**.

| Secret | Value |
| :--- | :--- |
| `R2_ACCOUNT_ID` | Cloudflare Dashboard → R2 → Account ID |
| `R2_ACCESS_KEY_ID` | R2 → Manage API Tokens (Object Read & Write) |
| `R2_SECRET_ACCESS_KEY` | R2 → Manage API Tokens |
| `R2_BUCKET_NAME` | Temp bucket name (e.g., `dopamine-detox-temp`) |
| `R2_PUBLIC_BASE_URL` | Bucket's public `r2.dev` URL (no trailing slash) |

#### Optional (Highly Recommended)
| Secret | Purpose |
| :--- | :--- |
| `LLM_PROVIDER` | `gemini` (default) or `groq` |
| `LLM_API_KEY` | Free-tier API key from [Google AI Studio](https://aistudio.google.com/apikey) or Groq — dramatically upgrades script & SEO hooks. Falls back to built-in strategist templates if unset. |
| `DISCORD_WEBHOOK_URL` | Free Discord alert channel for daily topics, failure alerts, 1-click comment pin reminders, and poll prompts |
| `TIKTOK_ACCESS_TOKEN` / `TIKTOK_OPEN_ID` | Only after TikTok Content Posting API audit approval (until then, ready-to-post MP4 + `tiktok_caption.txt` artifacts are exported automatically) |

### 3. Add Music & Font (Optional, 2 Minutes)
* Drop 3–8 royalty-free ambient/lo-fi MP3 tracks into `assets/music/` (mixed at `-25 dB`).
* Drop `Montserrat-ExtraBold.ttf` into `assets/fonts/` (otherwise falls back to `DejaVu Sans Bold`).

### 4. Test Safely With Dry Run
1. Go to **Actions → Daily Content Production → Run workflow**.
2. Check **`dry_run = true`** to test without spending quota.
3. Uncheck `dry_run` to produce real videos and inspect the downloaded `content-midday` / `content-evening` artifacts before enabling live publishing.

---

## Known Official API Limits & Built-In Workarounds

1. **YouTube Quota (10,000 units/day):** 2 uploads cost `3,200` units. `trend_hunter.py` caps `search.list` calls at 6/day (`600` units), leaving ~6,200 units for stats, comments, and replies.
2. **YouTube API Upload Lock on Unaudited Projects:** New Google Cloud projects can lock API-uploaded videos as `private` until passing YouTube's free compliance audit. Set `youtube_default_privacy: "unlisted"` in `config/settings.yaml` until approved.
3. **YouTube Comment Pinning & Interactive Polls:** Neither YouTube Data API v3 nor Meta Graph API lets bots pin comments or publish interactive Story/Community Poll stickers. The system auto-posts the question comment on YouTube and prints 10-second copy-paste poll copy in `reports/replies_draft.md` (+ Discord ping).
4. **TikTok Direct Post Audit:** Unaudited apps can only upload privately (`SELF_ONLY`). Until approved, grab `final.mp4` + `tiktok_caption.txt` from the `content-midday` / `content-evening` GitHub Artifact.
5. **X (Twitter) Free Tier:** Write-only with tight limits — intentionally skipped to keep the system lean and ban-safe.

---

## Local Verification Commands (No Heavy Rendering Needed)

```bash
python -m src.trend_hunter --dry-run
python -m src.script_writer --slot midday --dry-run
python -m src.video_maker --slot midday --dry-run
python -m src.seo_generator --slot midday --dry-run
python -m src.publisher_youtube --slot midday --dry-run
python -m src.publisher_meta --slot midday --dry-run
python -m src.analytics --mode weekly --dry-run
python -m src.community --dry-run
```

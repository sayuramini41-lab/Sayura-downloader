# Sayura Downloader

TikTok downloader web app for Vercel (static page + Flask API using yt-dlp).

## Features
- Videos from TikTok and Facebook: choose quality, with or without watermark (TikTok only)
- Photo posts: save each photo or all as ZIP
- Download the song (audio) of a video or photo post

## Structure
- `public/index.html` - UI
- `app.py` - Flask app: `/api/info` (title, thumbnail) and `/api/download` (streams MP4)
- `requirements.txt` - `yt-dlp`

## Deploy
```
npm i -g vercel
vercel login
vercel --prod
```

Personal use only. Respect creators' rights and TikTok's Terms of Service.

## Login-only posts (cookies)
Some posts say "log in for access". On Vercel, add an env var:
- Name: `TIKTOK_COOKIES`
- Value: the full contents of a Netscape-format `cookies.txt` exported from a browser where you are logged into TikTok (e.g. "Get cookies.txt LOCALLY" extension). Use only your own account.

Then redeploy.

### Facebook login-only posts
Same as above, but use the env var `FB_COOKIES` with cookies exported while logged into Facebook.

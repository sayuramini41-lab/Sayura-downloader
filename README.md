# Sayura Downloader

Simple TikTok downloader web app for Vercel (static page + Python API using yt-dlp).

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

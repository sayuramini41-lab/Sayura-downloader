# Sayura Downloader

Simple TikTok downloader web app for Vercel (static page + Python API using yt-dlp).

## Structure
- `public/index.html` - UI
- `api/info.py` - video info (title, thumbnail)
- `api/download.py` - streams the MP4 as a download
- `requirements.txt` - `yt-dlp`

## Deploy
```
npm i -g vercel
vercel login
vercel --prod
```

Personal use only. Respect creators' rights and TikTok's Terms of Service.

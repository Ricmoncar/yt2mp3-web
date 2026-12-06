# YT to MP3

Paste a YouTube link, get an MP3 (320/256/192/128 kbps, with cover art and tags). One video at a time, up to 3 hours.
Files are deleted after 15 minutes. No ads.

Runs as a Docker web service (Render free plan, see `render.yaml`). Locally: `python app.py` with ffmpeg on PATH
(or `FFMPEG_DIR`), then open http://localhost:7860.

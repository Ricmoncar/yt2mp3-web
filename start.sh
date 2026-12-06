# keep yt-dlp current: YouTube changes often and old versions stop working
pip install --no-cache-dir --user -q -U "yt-dlp[default]" || true
exec python app.py

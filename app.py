"""YT to MP3, web version. One video link in, one MP3 out. Runs on a Hugging Face Docker Space (port 7860).

Plain standard-library HTTP server plus yt-dlp. Jobs live in memory and their files in a temp folder; both are
dropped after KEEP_SECONDS.
"""
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlparse

import yt_dlp

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(tempfile.gettempdir(), "yt2mp3")
os.makedirs(WORK, exist_ok=True)
PORT = int(os.environ.get("PORT", "7860"))
FFMPEG = os.environ.get("FFMPEG_DIR") or None
KEEP_SECONDS = 15 * 60
MAX_SECONDS = {"mp3": 3 * 60 * 60, "mp4": 60 * 60}  # longest video we take, per kind
MAX_RUNNING = 4
PER_IP_PER_HOUR = 60  # the page starts a job as soon as a link is pasted
QUALITIES = {"mp3": ["320", "256", "192", "128"], "mp4": ["1080", "720", "480", "360"]}

jobs = {}
lock = threading.Lock()
slots = threading.Semaphore(MAX_RUNNING)
recent = {}  # ip -> [timestamps]
by_video = {}  # (video id, kind, quality) -> job id, so the same request reuses a running or finished job

# YouTube often asks cloud servers to "sign in to confirm you're not a bot"; some player clients get past it
CLIENT_TRIES = [[], ["tv_simply"], ["web_embedded"], ["mweb"], ["android_vr"], ["tv"], ["ios"]]
BOT_RE = re.compile(r"not a bot|sign in to confirm|429|po token", re.I)

YT_HOSTS = ("youtube.com", "youtu.be", "music.youtube.com", "m.youtube.com", "www.youtube.com")


def js_runtimes():
    for name in ("deno", "node", "bun"):
        if shutil.which(name):
            return {name: {}}
    return None


def video_id(link):
    m = re.search(r"(?:v=|youtu\.be/|shorts/|live/|embed/)([A-Za-z0-9_-]{11})", link)
    return m.group(1) if m else None


def clean_link(link):
    link = (link or "").strip()
    if not re.match(r"^https?://", link):
        link = "https://" + link
    host = (urlparse(link).hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in YT_HOSTS):
        return None
    return link


def allowed(ip):
    now = time.time()
    with lock:
        times = [t for t in recent.get(ip, []) if now - t < 3600]
        if len(times) >= PER_IP_PER_HOUR:
            recent[ip] = times
            return False
        times.append(now)
        recent[ip] = times
        return True


def short_error(err):
    text = str(err)
    low = text.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return "YouTube is blocking this server right now. Try again later."
    if "private video" in low:
        return "That video is private."
    if "video unavailable" in low or "not available" in low:
        return "That video isn't available."
    if "too long" in low or "duration" in low:
        return "That video is too long (3 hours max for MP3, 1 hour for MP4)."
    text = re.sub(r"\x1b\[[0-9;]*m", "", text).replace("ERROR: ", "")
    return text[:220]


def run(job_id, link, kind, q):
    job = jobs[job_id]
    folder = os.path.join(WORK, job_id)
    os.makedirs(folder, exist_ok=True)

    parts = []  # files downloaded so far; an MP4 is a video stream then an audio stream

    def hook(d):
        name = d.get("filename") or ""
        if name not in parts:
            parts.append(name)
        # video stream = 0..88 %, audio stream = 88..100 %
        lo, hi = (0, 100) if kind == "mp3" else ((0, 88) if parts.index(name) == 0 else (88, 100))
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total:
                job["progress"] = round(lo + (hi - lo) * d.get("downloaded_bytes", 0) / total)
            job["state"] = "downloading"
        elif d.get("status") == "finished":
            job["progress"] = hi
            if hi == 100:
                job["state"] = "converting"

    def pp_hook(d):
        if d.get("status") == "started" and d.get("postprocessor") in ("Merger", "ExtractAudio"):
            job["state"] = "converting"

    def too_long(info, *, incomplete):
        dur = info.get("duration")
        if dur and dur > MAX_SECONDS[kind]:
            return "The video is too long"
        return None

    opts = {
        "outtmpl": os.path.join(folder, "%(title).150B.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "progress_hooks": [hook],
        "postprocessor_hooks": [pp_hook],
        "match_filter": too_long,
        "writethumbnail": True,
    }
    if kind == "mp3":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": q},
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
            {"key": "FFmpegMetadata"},
            {"key": "EmbedThumbnail"},
        ]
        # LAME quality 7 encodes about twice as fast; at these bitrates it sounds the same
        opts["postprocessor_args"] = {"extractaudio": ["-compression_level", "7"]}
    else:
        # H.264 + AAC so it plays anywhere, and joining them is a copy, not a re-encode
        opts["format"] = "bv*+ba/b"
        opts["format_sort"] = ["vcodec:h264", f"res:{q}", "acodec:m4a"]
        opts["merge_output_format"] = "mp4"
        # no cover image inside videos: some players and sites read it as a second video track
        opts["writethumbnail"] = False
        opts["postprocessors"] = [{"key": "FFmpegMetadata"}]
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    rt = js_runtimes()
    if rt:
        opts["js_runtimes"] = rt

    with slots:
        job["state"] = "starting"
        try:
            info, last = None, None
            for clients in CLIENT_TRIES:
                o = dict(opts)
                if clients:
                    o["extractor_args"] = {"youtube": {"player_client": clients}}
                try:
                    with yt_dlp.YoutubeDL(o) as ydl:
                        info = ydl.extract_info(link, download=True)
                    job["client"] = ",".join(clients) or "default"
                    break
                except yt_dlp.utils.DownloadError as e:
                    last = e
                    job.setdefault("tries", []).append((",".join(clients) or "default") + ": " + str(e)[:160])
                    print("try failed", clients, str(e)[:300], flush=True)
                    if not BOT_RE.search(str(e)):
                        raise
            if info is None:
                raise last
            job["title"] = info.get("title") or kind
            outs = [f for f in os.listdir(folder) if f.lower().endswith("." + kind)]
            if not outs:
                raise RuntimeError("too long" if (info.get("duration") or 0) > MAX_SECONDS[kind] else f"No {kind.upper()} came out.")
            job["file"] = os.path.join(folder, outs[0])
            job["name"] = outs[0]
            job["state"] = "done"
        except Exception as e:  # noqa: BLE001
            job["state"] = "error"
            job["error"] = short_error(e)


def sweeper():
    while True:
        time.sleep(60)
        now = time.time()
        with lock:
            old = [k for k, j in jobs.items() if now - j["made"] > KEEP_SECONDS]
            for k in old:
                jobs.pop(k, None)
            for key in [key for key, jid in by_video.items() if jid not in jobs]:
                by_video.pop(key, None)
        for k in old:
            shutil.rmtree(os.path.join(WORK, k), ignore_errors=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "yt2mp3"

    def log_message(self, fmt, *args):
        pass

    def ip(self):
        real = self.headers.get("X-Real-Client")  # set by the Cloudflare Worker in front
        if real:
            return real.strip()
        fwd = self.headers.get("X-Forwarded-For")
        return (fwd.split(",")[0].strip() if fwd else self.client_address[0])

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        m = re.match(r"^/api/job/([0-9a-f]{32})$", path)
        if m:
            job = jobs.get(m.group(1))
            if not job:
                return self.send_json(404, {"error": "That job expired. Convert it again."})
            return self.send_json(200, {k: job.get(k) for k in ("state", "progress", "title", "error", "name", "client", "tries")})
        m = re.match(r"^/api/file/([0-9a-f]{32})$", path)
        if m:
            job = jobs.get(m.group(1))
            if not job or job.get("state") != "done" or not os.path.exists(job.get("file", "")):
                return self.send_json(404, {"error": "That file expired. Convert it again."})
            size = os.path.getsize(job["file"])
            name = job["name"]
            ascii_name = re.sub(r"[^A-Za-z0-9 ._()-]", "_", name)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4" if name.lower().endswith(".mp4") else "audio/mpeg")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}")
            self.end_headers()
            with open(job["file"], "rb") as f:
                shutil.copyfileobj(f, self.wfile)
            return
        if path in ("/health", "/api/health"):
            return self.send_json(200, {"ok": True})
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if urlparse(self.path).path != "/api/convert":
            return self.send_json(404, {"error": "not found"})
        try:
            length = min(int(self.headers.get("Content-Length", "0")), 4096)
            data = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self.send_json(400, {"error": "Bad request."})
        link = clean_link(data.get("url"))
        if not link:
            return self.send_json(400, {"error": "That isn't a YouTube link."})
        kind = data.get("kind") if data.get("kind") in QUALITIES else "mp3"
        q = str(data.get("q") or data.get("kbps") or QUALITIES[kind][0])
        if q not in QUALITIES[kind]:
            q = QUALITIES[kind][0]
        vid = video_id(link)
        key = (vid, kind, q)
        old = by_video.get(key) if vid else None
        if old and old in jobs and jobs[old].get("state") != "error":
            return self.send_json(200, {"id": old})
        if not allowed(self.ip()):
            return self.send_json(429, {"error": "Too many conversions this hour. Try again later."})
        job_id = uuid.uuid4().hex
        jobs[job_id] = {"state": "queued", "progress": 0, "made": time.time()}
        if vid:
            by_video[key] = job_id
        threading.Thread(target=run, args=(job_id, link, kind, q), daemon=True).start()
        self.send_json(200, {"id": job_id})


def serve(host="0.0.0.0", port=PORT):
    threading.Thread(target=sweeper, daemon=True).start()
    print(f"listening on {host}:{port}", flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    serve(os.environ.get("HOST", "0.0.0.0"))

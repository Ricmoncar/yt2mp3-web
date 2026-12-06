"""Runs the web converter on this PC and puts it online.

1. updates yt-dlp, 2. starts app.py's server on 127.0.0.1:8790, 3. opens a Cloudflare quick tunnel to it,
4. tells the Worker at WORKER which tunnel address to forward to (it changes every time the tunnel starts).
Started with Windows from the Startup folder (shortcut "YT2MP3 web host"). Log: host.log next to this file.
"""
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
PORT = 8790
WORKER = "https://yt2mp3.detachment-helper.workers.dev"
KEY = open(os.path.join(HERE, "host_key.txt"), encoding="utf-8").read().strip()
LOG = os.path.join(HERE, "host.log")
NO_WINDOW = subprocess.CREATE_NO_WINDOW


def log(*parts):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(p) for p in parts)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 2_000_000:
            os.replace(LOG, LOG + ".old")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# one copy only: if the port is taken, another host is already running
probe = socket.socket()
try:
    probe.bind(("127.0.0.1", PORT))
    probe.close()
except OSError:
    sys.exit(0)

log("starting")
subprocess.run([sys.executable, "-m", "pip", "install", "-U", "-q", "yt-dlp[default]"],
               creationflags=NO_WINDOW, capture_output=True)

os.environ["FFMPEG_DIR"] = BIN
os.environ["PORT"] = str(PORT)
sys.path.insert(0, HERE)
import app  # noqa: E402

threading.Thread(target=app.serve, args=("127.0.0.1", PORT), daemon=True).start()

current = {"url": None}


def tell_worker(url):
    for attempt in range(30):
        try:
            req = urllib.request.Request(WORKER + "/__origin", data=url.encode(), method="POST",
                                         headers={"X-Key": KEY, "User-Agent": "yt2mp3-host"})
            with urllib.request.urlopen(req, timeout=20) as r:
                if r.status == 200:
                    log("worker now points at", url)
                    return True
        except Exception as e:  # noqa: BLE001
            log("telling worker failed:", e)
        time.sleep(min(60, 5 * (attempt + 1)))
    return False


def refresher():
    # say it again now and then, in case the Worker's memory of it was lost
    while True:
        time.sleep(30 * 60)
        if current["url"]:
            tell_worker(current["url"])


threading.Thread(target=refresher, daemon=True).start()

while True:
    cmd = [os.path.join(BIN, "cloudflared.exe"), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{PORT}"]
    log("opening tunnel")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    for line in p.stdout:
        m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
        if m and m.group(0) != current["url"]:
            current["url"] = m.group(0)
            threading.Thread(target=tell_worker, args=(current["url"],), daemon=True).start()
        if "ERR" in line:
            log("cloudflared:", line.strip()[:300])
    log("tunnel closed with code", p.wait())
    current["url"] = None
    time.sleep(10)

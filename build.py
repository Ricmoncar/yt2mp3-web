"""index.src.html + the Pix font -> index.html (the page app.py and the Worker serve)."""
import base64
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "tools"))
import make_font  # noqa: E402

src = open(os.path.join(HERE, "index.src.html"), encoding="utf-8").read()
font = base64.b64encode(make_font.build()).decode()
out = src.replace("/*FONT*/", font)
open(os.path.join(HERE, "index.html"), "w", encoding="utf-8", newline="\n").write(out)
print("index.html", len(out.encode()), "bytes")

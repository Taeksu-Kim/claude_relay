"""Fill the static mockups with demo data and capture them at 1280 wide.

  python tools/render_mockups.py <overview.json> <out_dir> [--only <name>] [--suffix <tag>]
Writes <out_dir>/<name>.html (data inlined) and <out_dir>/<name>-1280<tag>.png for each docs/design/mockups/*.html.
"""
import argparse
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
ap = argparse.ArgumentParser()
ap.add_argument("data")
ap.add_argument("out")
ap.add_argument("--only")
ap.add_argument("--suffix", default="")
a = ap.parse_args()
data = Path(a.data).read_text()
out = Path(a.out)
out.mkdir(parents=True, exist_ok=True)
fonts = (ROOT / "claude_relay" / "static" / "fonts").as_uri()
with sync_playwright() as p:
    b = p.chromium.launch()
    for src in sorted((ROOT / "docs" / "design" / "mockups").glob("*.html")):
        if a.only and src.stem != a.only:
            continue
        html = src.read_text().replace("/*DATA*/null", data).replace("../../../claude_relay/static/fonts", fonts)
        dst = out / f"{src.stem}{a.suffix}.html"
        dst.write_text(html)
        pg = b.new_page(viewport={"width": 1280, "height": 860}, timezone_id="Asia/Seoul", locale="ko-KR")
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.on("console", lambda m: m.type == "error" and errs.append(m.text))
        pg.goto(dst.as_uri())
        pg.wait_for_timeout(400)
        pg.screenshot(path=str(out / f"{src.stem}-1280{a.suffix}.png"), full_page=True)
        print(json.dumps({"mockup": src.stem, "errors": errs}, ensure_ascii=False))
    b.close()

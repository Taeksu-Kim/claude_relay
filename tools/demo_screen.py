"""Serve the receiver screen over a demo data folder (from tools/demo_data.py) — no relay, no daemon, no model.

  python tools/demo_screen.py <data_dir> [--port 8791] [--daemon connected|reconnecting|off]
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import uvicorn  # noqa: E402

from claude_relay.daemon import ReceiverStore  # noqa: E402
from claude_relay.screen import create_app  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("data_dir")
ap.add_argument("--port", type=int, default=8791)
ap.add_argument("--daemon", default="connected", choices=["connected", "reconnecting", "off"])
ap.add_argument("--token")
a = ap.parse_args()
d = Path(a.data_dir)
store = ReceiverStore(d / "receiver.sqlite")
if a.daemon != "off":
    store.beat(a.daemon)
    store.daemon_state = lambda stale_after=15.0, _s=a.daemon: {"state": _s, "at": None}   # demo: no real daemon beating
app = create_app(store, d / "receivers" / "me.toml", port=a.port, me="me", token=a.token)
uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")

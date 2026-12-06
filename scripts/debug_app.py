"""Standalone debug page for airport_board: no full Tesserae needed.

Serves a single page that renders airport_board/client.js in a shadow root
(like Tesserae's composer does), using Tesserae's real stylesheets from a
checkout, and feeds it from the live feed, the plugin.json sample, or JSON
you paste.

Usage (from the repo root, using the Tesserae venv for Flask):

    cd tesserae && uv run python ../scripts/debug_app.py [--port 8778] [--tesserae .]

Enter an OpenSky client ID / secret in the page to see the aircraft Type column.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import tempfile
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "airport_board"
PAGE = Path(__file__).with_name("debug_app.html")


def load_server():
    spec = importlib.util.spec_from_file_location("ab_server", PLUGIN / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def create_app(tesserae: Path) -> Flask:
    app = Flask(__name__, static_folder=None)
    data_dir = tempfile.mkdtemp(prefix="airport_board_debug_")

    @app.get("/")
    def index():
        return PAGE.read_text(encoding="utf-8")

    # Tesserae's own static tree, at the same URL the widget expects.
    @app.get("/static/<path:p>")
    def tess_static(p):
        return send_from_directory(tesserae / "static", p)

    @app.get("/plugin/<path:p>")
    def plugin_file(p):
        # no-cache so client.js edits show on reload
        r = send_from_directory(PLUGIN, p)
        r.headers["Cache-Control"] = "no-store"
        return r

    @app.get("/api/meta")
    def meta():
        manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
        srv = load_server()
        airports = srv.choices("airports")
        strings = {
            f.stem: json.loads(f.read_text(encoding="utf-8"))
            for f in (PLUGIN / "strings").glob("*.json")
        }
        return jsonify(
            options=manifest["cell_options"],
            airports=airports,
            sample=manifest["data_schema"]["sample"],
            strings=strings,
        )

    @app.post("/api/fetch")
    def live_fetch():
        body = request.get_json(silent=True) or {}
        srv = load_server()  # reload so server.py edits apply without restart
        out = srv.fetch(
            body.get("options") or {},
            # Plugin settings typed into the page (OpenSky client -> Type column).
            {
                k: str(v)
                for k, v in (body.get("settings") or {}).items()
                if k.startswith("opensky_")
            },
            ctx={"data_dir": data_dir, "fresh": bool(body.get("fresh"))},
        )
        return jsonify(out)

    return app


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8778)
    ap.add_argument("--tesserae", type=Path, default=ROOT / "tesserae")
    a = ap.parse_args()
    if not (a.tesserae / "static/style/spectra-widgets.css").exists():
        raise SystemExit(f"No Tesserae checkout at {a.tesserae} (use --tesserae)")
    create_app(a.tesserae.resolve()).run("127.0.0.1", a.port, debug=False)

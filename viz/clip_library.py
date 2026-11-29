"""Read-only HTTP interface to the skate retrieval tables and their video catalog."""

from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, urlencode

from learning import retrieval
from viz.http_media import serve_file


ASSETS = Path(__file__).with_name("clip_library")
FILES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/library.css": ("library.css", "text/css"), "/library.js": ("library.js", "text/javascript"),
         "/imu.js": ("imu.js", "text/javascript")}
FILTERS = ("session_id", "trick", "outcome", "activity")


def acceleration_trace(samples):
    """Keep the maximum magnitude in each time bin so short impacts remain visible."""
    if not samples:
        return None
    start, end = samples[0]["relative_s"], samples[-1]["relative_s"]
    peaks = {}
    for sample in samples:
        time = sample["relative_s"]
        magnitude = math.hypot(sample["ax"], sample["ay"], sample["az"]) / 9.80665
        index = min(159, int(160 * (time - start) / (end - start))) if end > start else 0
        if index not in peaks or magnitude > peaks[index][1]:
            peaks[index] = (time, magnitude)
    return dict(start=start, end=end, points=list(peaks.values()))


class Library:
    def __init__(self, db, snapshot, r2, media_root):
        self.db, self.r2, self.media_root = db, r2, media_root
        self.snapshots = retrieval.snapshot_names(db)
        self.default = snapshot or self.snapshots[0]
        if self.default not in self.snapshots:
            raise ValueError(f"unknown snapshot: {self.default}")

    @lru_cache(maxsize=16)
    def table(self, snapshot):
        if snapshot not in self.snapshots:
            raise ValueError("Unknown snapshot.")
        return self.db.open_table(snapshot)

    @lru_cache(maxsize=16)
    def index(self, snapshot):
        table = self.table(snapshot)
        count = table.count_rows("eligible = true")
        rows = retrieval.search(table, limit=count) if count else []
        # Show recent attempts first within each session, followed by its reviewed background.
        rows.sort(key=lambda r: (r["outcome"] == "background", r["video_start_s"] is None,
                                 -(r["video_start_s"] or 0), r["example_id"]))
        rows.sort(key=lambda r: r["session_id"], reverse=True)
        return {row["example_id"]: row for row in rows}

    def browse(self, snapshot, params):
        index = self.index(snapshot)
        text, like = params.get("q", "").strip(), params.get("like")
        filters = {key: params[key] for key in FILTERS if params.get(key)}
        if text and like:
            raise ValueError("Choose text search or similar motion.")
        if like and like not in index:
            raise ValueError("Unknown motion example.")
        if (text or like) and index:
            rows = retrieval.search(self.table(snapshot), text=text or None, like=like, filters=filters,
                                    limit=len(index))
        else:
            rows = [r for r in index.values() if all(r[k] == v for k, v in filters.items())]
        facets = {key: sorted({r[key] for r in index.values() if r[key]}) for key in FILTERS}
        return dict(rows=rows, facets=facets)

    @lru_cache(maxsize=1024)
    def clip(self, snapshot, example_id):
        if example_id not in self.index(snapshot):
            raise ValueError("Unknown example.")
        record = {"example_id": example_id}
        retrieval.attach_clips(self.db, snapshot, [record])
        clip = record.get("clip")
        if clip and re.fullmatch(r"clips/[0-9a-f]{64}\.mp4", clip["object_key"]):
            return clip
        return None

    def detail(self, snapshot, example_id):
        clip = self.clip(snapshot, example_id)
        data = retrieval.lookup(self.table(snapshot), example_id, ["manifest_json", "samples"])
        label = json.loads(data["manifest_json"])["label"]
        media = None
        if clip and (self.r2 or (self.media_root / clip["object_key"]).is_file()):
            media = {k: clip[k] for k in ("duration_s", "label_start_in_clip_s", "label_end_in_clip_s")}
            media["url"] = "/media?" + urlencode(dict(snapshot=snapshot, id=example_id))
        return dict(media=media, note=label.get("note"), signal=acceleration_trace(data["samples"]),
                    samples=data["samples"], window_duration_s=label["end_s"] - label["start_s"])


def make_server(library, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def json(self, status, value):
            body = json.dumps(value, allow_nan=False, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def end_headers(self):
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            super().end_headers()

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            host = self.headers.get("Host")
            if host not in (f"localhost:{self.server.server_port}", f"127.0.0.1:{self.server.server_port}"):
                self.send_error(403)
                return
            try:
                path, _, query = self.path.partition("?")
                if path in FILES:
                    asset, mime = FILES[path]
                    serve_file(self, ASSETS / asset, mime)
                    return
                if (self.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin")
                        or self.headers.get("Origin") not in (None, f"http://{host}")):
                    self.send_error(403)
                    return
                params = {k: v[0] for k, v in parse_qs(query, max_num_fields=12).items()}
                snapshot = params.get("snapshot", library.default)
                if path == "/api/library":
                    self.json(200, dict(snapshots=library.snapshots, selected=library.default,
                                        source="Cloudflare R2" if library.r2 else "Local"))
                elif path == "/api/search":
                    self.json(200, library.browse(snapshot, params))
                elif path == "/api/clip":
                    self.json(200, library.detail(snapshot, params.get("id")))
                elif path == "/media":
                    clip = library.clip(snapshot, params.get("id"))
                    if not clip:
                        self.send_error(404)
                    elif library.r2:
                        if self.command == "HEAD":
                            self.send_response(200)
                            self.send_header("Content-Type", "video/mp4")
                            self.send_header("Content-Length", str(clip["size_bytes"]))
                            self.send_header("Accept-Ranges", "bytes")
                        else:
                            self.send_response(307)
                            self.send_header("Location", library.r2.playback_url(clip["object_key"]))
                            self.send_header("Content-Length", "0")
                        self.send_header("Cache-Control", "private, no-store")
                        self.end_headers()
                    else:
                        serve_file(self, library.media_root / clip["object_key"], "video/mp4")
                else:
                    self.send_error(404)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except FileNotFoundError:
                self.send_error(404)
            except ValueError as error:
                self.json(400, {"error": str(error)})
            except Exception as error:
                # Storage errors can include signed request details. Keep them out of the response and logs.
                print(f"Library read failed ({type(error).__name__})", file=sys.stderr)
                self.json(503, {"error": "Could not read the dataset. Check the connection and try again."})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(db, snapshot, r2, media_root, port):
    library = Library(db, snapshot, r2, media_root)
    with make_server(library, port) as server:
        print(f"Clip library at http://127.0.0.1:{server.server_port}/ ({library.default})", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

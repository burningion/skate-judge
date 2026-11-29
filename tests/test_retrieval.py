import csv
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

try:
    import lancedb
except ModuleNotFoundError as error:
    if error.name != "lancedb":
        raise
    raise unittest.SkipTest("requires the optional LanceDB retrieval dependencies")

from learning import retrieval
from learning.retrieval_video import clip_bounds
from viz.clip_library import Library, make_server


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.database = self.root / "db"
        self.db = lancedb.connect(self.database)

    def snapshot(self, version, with_events=False):
        path = self.root / f"skate-v{version}"
        path.mkdir()
        report = dict(unique_labels=4, created_utc=f"2026-01-0{version}T00:00:00+00:00",
                      sessions=[dict(session_id="session", source=str(path))])
        if with_events:
            report["board_motion_schema"] = 1
        manifest, samples = [], []
        for i, name in enumerate(["seed", "same", "different", "excluded"]):
            key = f"session/{name}"
            label = dict(id=name, trick="rider's trick", outcome="bail" if version == 1 else "make",
                         start_s=i, end_s=i + .02, video="test.mp4", note="pivot")
            eligible = name != "excluded"
            if not eligible:
                label["video_start_s"] = "invalid"
            row = dict(example_id=key, session_id="session", label=label, eligible=eligible,
                       sample_count=2, outcome_training=eligible)
            if with_events:
                row["board_motion"] = {"observed_packets": int(name == "seed") if eligible else None}
            manifest.append(row)
            if eligible:
                for offset in (0, .01):
                    samples.append((key, offset, i + offset, 0, 0, 9.8, 0, -3 if name == "different" else 3, 0))
        (path / "report.json").write_text(json.dumps(report))
        (path / "manifest.jsonl").write_text("\n".join(map(json.dumps, manifest)))
        with (path / "samples.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("example_id", *retrieval.SAMPLE_FIELDS))
            writer.writerows(samples)
        if with_events:
            event = dict(example_id="session/seed", session_id="session", event_id="1", free_fall=True)
            (path / "motion_events.jsonl").write_text(json.dumps(event))
        return path

    def test_snapshot_scope_round_trip_and_filtered_search(self):
        old = retrieval.import_snapshot(self.db, self.snapshot(1))
        new = retrieval.import_snapshot(self.db, self.snapshot(2, with_events=True))
        self.assertEqual(retrieval.open_snapshot(self.database).name, new.name)
        self.assertEqual(retrieval.open_snapshot(self.database, old.name).name, old.name)
        matches = retrieval.search(new, text="pivot", filters={"trick": "rider's trick", "outcome": "make"})
        self.assertEqual({r["example_id"] for r in matches}, {"session/seed", "session/same", "session/different"})
        self.assertEqual(retrieval.search(old, text="pivot", filters={"outcome": "make"}), [])
        similar = retrieval.search(new, like="session/seed")
        self.assertEqual([r["example_id"] for r in similar], ["session/same", "session/different"])
        self.assertAlmostEqual(similar[0]["_distance"], 0)
        row = retrieval.lookup(new, "session/seed", ["manifest_json", "motion_events_json", "samples"])
        self.assertEqual(json.loads(row["manifest_json"])["label"]["outcome"], "make")
        self.assertTrue(json.loads(row["motion_events_json"])[0]["free_fall"])
        self.assertEqual(row["samples"][1], dict(relative_s=.01, t_s=.01, ax=0, ay=0, az=9.8, gx=0, gy=3, gz=0))
        self.assertIsNone(retrieval.lookup(old, "session/seed", ["motion_events_json"])["motion_events_json"])
        excluded = retrieval.lookup(new, "session/excluded", ["samples", "vector", "sample_count", "manifest_json"])
        self.assertEqual(json.loads(excluded.pop("manifest_json"))["label"]["video_start_s"], "invalid")
        self.assertEqual(excluded, dict(samples=None, vector=None, sample_count=2))
        with self.assertRaisesRegex(ValueError, "no eligible"):
            retrieval.search(new, like="session/excluded")

    def test_retry_and_changed_snapshot(self):
        path = self.snapshot(1)
        table = retrieval.import_snapshot(self.db, path)
        version = table.version
        self.assertEqual(retrieval.import_snapshot(self.db, path).version, version)
        table.drop_index("text_idx")
        recovered = retrieval.import_snapshot(self.db, path)
        self.assertEqual(len(retrieval.search(recovered, text="pivot")), 3)
        manifest = path / "manifest.jsonl"
        manifest.write_text(manifest.read_text().replace('"bail"', '"fall"'))
        with self.assertRaisesRegex(ValueError, "different source"):
            retrieval.import_snapshot(self.db, path)
        self.assertEqual(recovered.count_rows(), 4)
        self.assertEqual(retrieval.lookup(recovered, "session/seed", ["outcome"])["outcome"], "bail")

    def test_clip_padding_on_original_pts_and_source_bounds(self):
        label = dict(video_start_s=12.25, video_end_s=13.75, source_pts_origin_s=10.)
        self.assertEqual(clip_bounds(label, (10., 10., 16.), 1), (11.25, 14.75))
        self.assertEqual(clip_bounds(label, (10., 12., 14.), 1), (12., 14.))
        for pad in (-1, float("nan")):
            with self.assertRaisesRegex(ValueError, "padding"):
                clip_bounds(label, (10., 10., 16.), pad)
        with self.assertRaisesRegex(ValueError, "outside"):
            clip_bounds(label, (10., 13., 16.), 1)

    def test_clip_link_is_scoped_to_snapshot_and_example(self):
        old = retrieval.import_snapshot(self.db, self.snapshot(1))
        new = retrieval.import_snapshot(self.db, self.snapshot(2))
        clip = dict(local_path="/test/clip.mp4", object_key="clips/test.mp4", sha256="test", size_bytes=100,
                    source_start_s=2., source_end_s=7., duration_s=5., label_start_in_clip_s=1., label_end_in_clip_s=4.)
        with patch.object(retrieval, "render_clip", return_value=clip) as render:
            with self.assertRaisesRegex(ValueError, "no eligible"):
                retrieval.export_clip(self.db, new, "session/excluded", 1., self.root)
            render.assert_not_called()
            for _ in range(2):
                retrieval.export_clip(self.db, new, "session/seed", 1., self.root)
        self.assertEqual(self.db.open_table(retrieval.CLIP_TABLE).count_rows(), 1)
        rows = [dict(example_id="session/seed"), dict(example_id="session/same")]
        retrieval.attach_clips(self.db, old.name, rows)
        self.assertNotIn("clip", rows[0])
        retrieval.attach_clips(self.db, new.name, rows)
        self.assertEqual(rows[0]["clip"], clip)
        self.assertNotIn("clip", rows[1])
        self.assertEqual(retrieval.open_snapshot(self.database).name, new.name)

    def test_library_filters_and_motion_stay_within_snapshot(self):
        old = retrieval.import_snapshot(self.db, self.snapshot(1)).name
        new = retrieval.import_snapshot(self.db, self.snapshot(2)).name
        library = Library(self.db, None, None, self.root)
        self.assertEqual(library.default, new)
        self.assertEqual(library.snapshots, [new, old])
        self.assertEqual(library.browse(new, {})["facets"]["outcome"], ["make"])
        self.assertEqual(library.browse(old, {"outcome": "make"})["rows"], [])
        self.assertEqual(len(library.browse(new, {"q": "pivot", "trick": "rider's trick"})["rows"]), 3)
        neighbors = library.browse(new, {"like": "session/seed", "outcome": "make"})["rows"]
        self.assertEqual([r["example_id"] for r in neighbors], ["session/same", "session/different"])
        detail = library.detail(old, "session/seed")
        self.assertIsNone(detail["media"])
        self.assertAlmostEqual(detail["signal"]["points"][0][1], 9.8 / 9.80665)
        detail = library.detail(old, "session/different")
        self.assertEqual(detail["samples"], retrieval.lookup(library.table(old), "session/different", ["samples"])["samples"])
        self.assertEqual(detail["samples"][0], dict(relative_s=0, t_s=2, ax=0, ay=0, az=9.8, gx=0, gy=-3, gz=0))
        self.assertAlmostEqual(detail["window_duration_s"], .02)
        with self.assertRaises(ValueError):
            library.detail(old, "session/excluded")

    def test_library_serves_only_cataloged_clips_and_signs_on_playback(self):
        name = retrieval.import_snapshot(self.db, self.snapshot(1)).name
        key = "clips/" + "a" * 64 + ".mp4"
        file = self.root / key
        file.parent.mkdir()
        file.write_bytes(b"0123456789")
        retrieval.save_clips(self.db, [dict(snapshot=name, example_id="session/seed", object_key=key,
                                           local_path="/private/machine/path.mp4", size_bytes=10, duration_s=5.0,
                                           label_start_in_clip_s=1.0, label_end_in_clip_s=4.0)])
        library = Library(self.db, name, None, self.root)
        server = make_server(library, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def get(path, **headers):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("GET", path, headers=headers)
                response = conn.getresponse()
                return response.status, response.headers, response.read()
            finally:
                conn.close()

        status, _, body = get("/api/clip?" + urlencode(dict(snapshot=name, id="session/seed")))
        self.assertEqual(status, 200)
        self.assertNotIn(b"/private/machine/", body)
        media = json.loads(body)["media"]["url"]
        status, headers, body = get(media, Range="bytes=2-5")
        self.assertEqual((status, headers["Content-Range"], body), (206, "bytes 2-5/10", b"2345"))
        store = Mock()
        store.playback_url.return_value = "https://example.invalid/temporary"
        library.r2 = store
        self.assertEqual(get(media, Host="example.invalid")[0], 403)
        self.assertEqual(get(media, **{"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(get("/media?id=session%2Fsame")[0], 404)
        store.playback_url.assert_not_called()
        status, headers, _ = get(media)
        self.assertEqual((status, headers["Location"]), (307, store.playback_url.return_value))
        self.assertIn("no-store", headers["Cache-Control"])
        store.playback_url.assert_called_once_with(key)

    def test_batch_reuses_cuts_but_preserves_revised_video_bounds(self):
        (self.root / "test.mp4").write_bytes(b"fixture")
        for version in (1, 2):
            directory = self.snapshot(version)
            (directory / "report.json").write_text(json.dumps(
                dict(unique_labels=4, created_utc=f"2026-01-0{version}T00:00:00+00:00",
                     sessions=[dict(session_id="session", source=str(self.root))])))
            path = directory / "manifest.jsonl"
            rows = list(map(json.loads, path.read_text().splitlines()))
            for i, row in enumerate(rows):
                row["label"].update(video_start_s=10 + i, video_end_s=11 + i + (version == 2 and i == 1) * .25)
            path.write_text("\n".join(map(json.dumps, rows)))
            retrieval.import_snapshot(self.db, directory)
        media = self.root / "media"
        (media / "clips").mkdir(parents=True)

        def render(directory, label, padding, media_root):
            start, end = label["video_start_s"] - padding, label["video_end_s"] + padding
            data = f"{start} {end}".encode()
            digest = hashlib.sha256(data).hexdigest()
            key = f"clips/{digest}.mp4"
            path = media_root / key
            path.write_bytes(data)
            return dict(local_path=str(path), object_key=key, sha256=digest, size_bytes=len(data),
                        source_start_s=start, source_end_s=end, duration_s=end-start,
                        label_start_in_clip_s=padding, label_end_in_clip_s=end-start-padding)

        with patch.object(retrieval, "video_bounds", return_value=(0, 0, 20)), \
                patch.object(retrieval, "render_clip", side_effect=render) as renderer:
            retrieval.export_all_clips(self.db, 1, media, 2)
            self.assertEqual(renderer.call_count, 4)
            retrieval.export_all_clips(self.db, 1, media, 2)
            self.assertEqual(renderer.call_count, 4)
        self.assertEqual(self.db.open_table(retrieval.CLIP_TABLE).count_rows(), 6)

    def test_rejects_incomplete_input_before_publishing(self):
        path = self.snapshot(1, with_events=True)
        events = path / "motion_events.jsonl"
        events.write_text("")
        with self.assertRaisesRegex(ValueError, "motion events disagree"):
            retrieval.import_snapshot(self.db, path)
        self.assertEqual(list(retrieval.table_names(self.db)), [])
        events.write_text(json.dumps(dict(example_id="orphan", session_id="session")))
        with self.assertRaisesRegex(ValueError, "unknown example ID"):
            retrieval.import_snapshot(self.db, path)
        other = self.snapshot(2)
        samples = other / "samples.csv"
        lines = samples.read_text().splitlines()
        samples.write_text("\n".join(lines[:-1]))
        with self.assertRaisesRegex(ValueError, "sample count"):
            retrieval.import_snapshot(self.db, other)
        self.assertEqual(list(retrieval.table_names(self.db)), [])

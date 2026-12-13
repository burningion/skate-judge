import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from viz.trick_review import (
    attempt_context, audio_features, byte_range, cached_video_timing, extract_audio, make_server, motion_features, probe, sensor_context, validate_review, video_timing,
)

HAS_SCIENCE = all(importlib.util.find_spec(name) for name in ("numpy", "scipy"))


@unittest.skipUnless(HAS_SCIENCE and importlib.util.find_spec("sklearn"), "attempt inference requires scientific dependencies")
class LearnedAttemptReviewTests(unittest.TestCase):
    def setUp(self):
        from learning import attempts
        self.detector = attempts
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.session = Path(temporary.name)
        self.model_path = self.session / "model.json"
        self.cache = self.session / "attempts.json"
        self.samples = self.session / "samples.csv"
        (self.session / "metadata.json").write_text('{"closed_utc":"2026-10-24"}')
        self.rows = [[i / 100, 0, 0, 9.80665, 8 if 2.8 < i / 100 < 3.2 else 0, 0, 0]
                     for i in range(701)]
        self.write_samples()
        self.model = dict(schema=1, feature_version=attempts.VERSION, feature_names=attempts.FEATURE_NAMES,
                          scan=attempts.SCAN_CONFIG, threshold=attempts.THRESHOLD, classes=["background", "attempt"],
                          score_note="Uncalibrated score", provenance=dict(source_sha256={}), trees=[dict(
                              left=[1, -1, -1], right=[2, -1, -1], feature=[2, -2, -2],
                              threshold=[4, -2, -2], positive_fraction=[.5, .1, .9])])
        self.write_model()

    def write_samples(self):
        self.samples.write_text("t_s,ax,ay,az,gx,gy,gz\n" + "".join(
            ",".join(map(str, row)) + "\n" for row in self.rows))

    def write_model(self):
        self.model_path.write_text(json.dumps(self.model))

    def scan(self):
        return attempt_context(self.session, self.model_path, self.cache)

    def test_review_uses_trained_decisions_without_interrupts_audio_or_labels(self):
        original = self.samples.read_bytes()
        result = self.scan()
        self.assertEqual(result["availability"], "ready")
        self.assertTrue(result["events"])
        self.assertTrue(all(row["score"] == .9 for row in result["events"]))
        self.assertFalse(result["training_session_overlap"])
        self.assertEqual(self.samples.read_bytes(), original)
        self.assertFalse((self.session / "labels.jsonl").exists())
        with patch.object(self.detector, "scan_file", side_effect=AssertionError("cache should be reused")):
            self.assertEqual(self.scan(), result)
        # Same motion, different learned tree threshold: no potential attempts.
        self.model["trees"][0]["threshold"][0] = 20
        self.write_model()
        updated = self.scan()
        self.assertEqual(updated["availability"], "ready")
        self.assertEqual(updated["events"], [])
        self.assertNotEqual(updated["model_sha256"], result["model_sha256"])

    def test_sensor_changes_invalidate_cache_and_bad_coverage_is_unknown(self):
        result = self.scan()
        for row in self.rows:
            row[4] = 0
        self.write_samples()
        quiet = self.scan()
        self.assertEqual(quiet["events"], [])
        self.assertNotEqual(quiet["samples_sha256"], result["samples_sha256"])
        for row in self.rows:
            row[3] = 0
        self.write_samples()
        unknown = self.scan()
        self.assertEqual(unknown["availability"], "unknown")
        self.assertEqual(unknown["quality"]["valid_windows"], 0)
        self.assertIn("No usable", unknown["message"])
        self.assertEqual(unknown["scored_center_ranges_s"], [])

    def test_filter_coverage_excludes_sensor_faults_and_upgrades_old_cache(self):
        result = self.scan()
        self.assertEqual(result["scored_center_ranges_s"], [[1, 6]])
        cached = json.loads(self.cache.read_text())
        cached["identity"]["schema"] = 1
        del cached["scan"]["scored_center_ranges_s"]
        self.cache.write_text(json.dumps(cached))
        self.assertEqual(self.scan()["scored_center_ranges_s"], [[1, 6]])
        self.rows[350][3] = 0
        self.write_samples()
        ranges = self.scan()["scored_center_ranges_s"]
        self.assertEqual(len(ranges), 2)
        self.assertTrue(all(not (lo <= 3.5 <= hi) for lo, hi in ranges))
        self.assertLessEqual(ranges[0][1], 2.5)
        self.assertGreater(ranges[1][0], 4.5)

    def test_missing_invalid_and_unfinished_inputs_never_fall_back_to_raw_events(self):
        self.model_path.unlink()
        self.assertIn("model is missing", self.scan()["message"])
        self.write_model()
        self.model["schema"] = 99
        self.write_model()
        self.assertEqual(self.scan()["availability"], "unavailable")
        self.assertEqual(self.scan()["events"], [])
        (self.session / "metadata.json").write_text('{}')
        self.assertIn("Stop recording", self.scan()["message"])
        self.samples.unlink()
        self.assertIn("samples.csv", self.scan()["message"])

    def test_v2_model_populates_pipeline_version_and_validate_review_accepts_model_attempts(self):
        bundled = Path("ios/SkateJudgeCore/Sources/SkateJudgeCore/Resources/live_model.json")
        if not bundled.is_file():
            self.skipTest("bundled live_model.json not present")
        validated = validate_review(dict(
            intervals=[dict(id="model-1.0-1.4", start_s=1.0, end_s=1.4, status="reviewed", note="")],
            settings=dict(threshold=0.65, min_gap=0.18, max_gap=0.9, offset=0.0, scale=1.0,
                          candidate_mode="model_attempts", motion_threshold=0.65,
                          filter_threshold=0.4, attempt_threshold=0.5, show_filtered=False),
        ), 20.0)
        self.assertEqual(validated["settings"]["candidate_mode"], "model_attempts")
        res = attempt_context(self.session, bundled, self.session / "v2_attempts.json")
        self.assertEqual(res["availability"], "ready")
        self.assertEqual(res.get("pipeline_version"), "live-pipeline-v2")


@unittest.skipUnless(HAS_SCIENCE, "motion detection requires numpy/scipy")
class MotionFeatureTests(unittest.TestCase):
    def samples(self):
        return [[i / 200, 9.81, 0.] for i in range(600)]

    def test_impacts_and_rotation_are_separate_timestamped_hints(self):
        samples = self.samples()
        samples[200][1] = 80
        samples[220][2] = 12
        samples[280][1] = 140
        result = motion_features(samples)
        self.assertEqual([(e["time_s"], e["kind"]) for e in result["events"]],
                         [(1., "accel"), (1.1, "gyro"), (1.4, "accel")])
        self.assertFalse(result["unavailable_reason"])
        self.assertNotIn("outcome", result)

    def test_stationary_noise_and_gap_edges_do_not_become_impacts(self):
        samples = self.samples()
        for i, row in enumerate(samples):
            row[1] += .1 * (i % 3)
            row[2] = .01 * (i % 4)
        self.assertEqual(motion_features(samples)["events"], [])
        # A changed level on the far side of missing acquisition is not a pop.
        for row in samples[300:]:
            row[0] += 1
            row[1] += 60
        result = motion_features(samples)
        self.assertEqual(result["events"], [])
        self.assertEqual(result["gaps"], [[1.495, 2.5]])

    def test_invalid_and_sparse_samples_disable_motion_suggestions(self):
        for rows in ([], [[0, 9.8, 0]] * 3, [[i, 9.8, 0] for i in range(10)],
                     [[i / 200, 0, 0] for i in range(100)], [[0, 9.8, 0], [.01, float("nan"), 0], [.02, 9.8, 0]]):
            result = motion_features(rows)
            self.assertEqual(result["events"], [])
            self.assertTrue(result["unavailable_reason"])

    def test_motion_coverage_marks_local_zero_readings_as_unreliable(self):
        samples = self.samples()
        samples[200][1] = 0
        result = motion_features(samples)
        self.assertEqual(result["coverage"], [0, 2.995])
        self.assertIn([.995, 1.005], result["gaps"])
        self.assertFalse(result["unavailable_reason"])


@unittest.skipUnless(HAS_SCIENCE, "sensor inspection requires numpy")
class SensorContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.session = Path(temporary.name)
        self.source = self.session / "clip.mp4"
        self.meta = dict(onboard_id="recording", boot_id="board", device_origin_us=1000000,
                         onboard_stop_error="storage_flush_failed")

    def context(self):
        (self.session / "metadata.json").write_text(json.dumps(self.meta))
        return sensor_context(self.source)

    def test_phone_clock_estimate_is_loaded_without_led_matches_and_bad_evidence_is_optional(self):
        from test_clock_alignment import clock_fixture
        self.meta, evidence = clock_fixture(self.source.name)
        sidecar = self.source.with_suffix(".json")
        sidecar.write_text(json.dumps(dict(clock_alignment=evidence)))
        result = self.context()
        self.assertEqual(result["mapping"]["source"], "phone_clock")
        self.assertEqual(result["clock_estimate"], result["mapping"])
        self.assertFalse((self.session / "video_sync.jsonl").exists())
        evidence["bootID"] = "another-boot"
        sidecar.write_text(json.dumps(dict(clock_alignment=evidence)))
        result = self.context()
        self.assertIsNone(result["mapping"])
        self.assertTrue(any("Phone clock estimate unavailable" in warning for warning in result["warnings"]))

    def test_failed_download_explains_missing_files_and_preserves_board_error(self):
        result = self.context()
        self.assertEqual(result["samples"], [])
        self.assertEqual(result["syncs"], [])
        self.assertIn("samples.csv is missing", result["samples_message"])
        self.assertIn("Download or import", result["samples_message"])
        self.assertIn("events.jsonl is missing", result["sync_unavailable_reason"])
        self.assertIn("storage_flush_failed", result["warnings"][0])

    def test_recovered_samples_and_flashes_are_available_with_quality_warning(self):
        self.meta.update(closed_utc="2026-09-24", onboard_quality=dict(issues=["missing_footer", "storage_flush_failed"]))
        (self.session / "samples.csv").write_text("t_s,ax,ay,az,gx,gy,gz\n0,0,0,9.81,0,0,0\n0.005,0,0,9.81,1,0,0\n")
        (self.session / "events.jsonl").write_text(json.dumps(dict(
            kind="sync", edge=1, led_enabled=True, boot_id="board", device_us=2000000, sync_id=1)))
        result = self.context()
        self.assertEqual(result["samples"], [[0, 9.81, 0], [.005, 9.81, 1]])
        self.assertEqual(result["syncs"], [dict(id=1, session_s=1)])
        self.assertEqual(result["samples_message"], "")
        self.assertEqual(result["sync_unavailable_reason"], "")
        self.assertIn("missing_footer, storage_flush_failed", result["warnings"][0])
        del self.meta["closed_utc"]
        self.assertIn("Stop recording", self.context()["sync_unavailable_reason"])

    def test_empty_import_and_events_from_another_boot_are_explained(self):
        (self.session / "samples.csv").write_text("t_s,ax,ay,az,gx,gy,gz\n")
        (self.session / "events.jsonl").write_text(json.dumps(dict(
            kind="sync", edge=1, led_enabled=True, boot_id="other", device_us=2000000, sync_id=1)))
        result = self.context()
        self.assertIn("no usable sensor samples", result["samples_message"])
        self.assertIn("no enabled LED flashes", result["sync_unavailable_reason"])

    def test_recorded_events_use_device_origin_and_leave_sync_and_motion_peaks_separate(self):
        from test_board_motion import motion_event, motion_metadata
        self.meta = motion_metadata()
        rows = [dict(kind="sync", edge=1, led_enabled=True, boot_id="boot", device_us=2000000, sync_id=1),
                motion_event(), motion_event(boot_id="other")]
        (self.session / "events.jsonl").write_text("\n".join(map(json.dumps, rows)))
        result = self.context()
        self.assertEqual(result["syncs"], [dict(id=1, session_s=1)])
        self.assertEqual(result["board_motion"]["events"][0]["earliest_s"], .49)
        self.assertEqual(result["board_motion"]["observed_packets"], 1)
        self.assertEqual(result["motion"]["events"], [])
        self.assertIn("another device boot", result["warnings"][0])
        (self.session / "events.jsonl").write_text(json.dumps(motion_event(wake_up=True)))
        self.assertEqual(self.context()["board_motion"]["availability"], "invalid")


class FrameTimingTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_indexes_120fps_media_with_its_actual_timestamp_origin(self):
        with tempfile.TemporaryDirectory() as directory:
            media = Path(directory) / "120fps.mp4"
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=16x16:rate=120000/1001",
                "-frames:v", "60", "-c:v", "libx264", "-output_ts_offset", "0.125", str(media),
            ], check=True, capture_output=True)
            info = probe(media)["format"]
            duration = float(info["start_time"]) + float(info["duration"])
            timing = video_timing(media, duration)
            self.assertAlmostEqual(timing["fps"], 120000 / 1001)
            self.assertEqual(len(timing["frame_times_s"]), 60)
            self.assertAlmostEqual(timing["frame_times_s"][0], .125, delta=.001)
            self.assertAlmostEqual(timing["frame_times_s"][2] - timing["frame_times_s"][1],
                                   1001 / 120000, delta=1e-6)

    def test_preserves_variable_frame_intervals_and_rejects_empty_index(self):
        stream = dict(streams=[dict(codec_type="video", avg_frame_rate="0/0")])
        frames = dict(frames=[dict(best_effort_timestamp_time=t) for t in
                             (".031", "-.01", ".008", ".016342", ".031", "N/A", "nan", "1.1")])
        with patch("viz.trick_review.probe", return_value=stream), patch("viz.trick_review.run", return_value=json.dumps(frames).encode()):
            result = video_timing(Path("clip.webm"), 1)
        self.assertEqual(result, dict(fps=None, frame_times_s=[.008, .016342, .031]))
        with patch("viz.trick_review.probe", return_value=stream), patch("viz.trick_review.run", return_value=b'{"frames":[]}'):
            with self.assertRaisesRegex(ValueError, "No video frame timestamps"):
                video_timing(Path("clip.webm"), 1)

    def test_cached_index_is_rebuilt_only_when_review_media_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            media = directory / "media.mp4"
            media.write_bytes(b"first")
            timing = dict(fps=120, frame_times_s=[0, 1 / 120])
            with patch("viz.trick_review.video_timing", return_value=timing) as index:
                self.assertEqual(cached_video_timing(directory, media, 1), timing)
                self.assertEqual(cached_video_timing(directory, media, 1), timing)
                self.assertEqual(index.call_count, 1)
                media.write_bytes(b"replacement")
                cached_video_timing(directory, media, 1)
                self.assertEqual(index.call_count, 2)


class ReviewValidationTests(unittest.TestCase):
    def valid(self):
        return dict(revision=0, intervals=[dict(id="one", start_s=1., end_s=1.5,
                    status="reviewed", note="pop/contact")], settings=dict(
                    threshold=.65, min_gap=.18, max_gap=.9, offset=334., scale=1.))

    def test_review_rejects_bad_bounds_and_nonfinite_settings(self):
        for start, end in [(-1, 1), (2, 1), (1, 11), (float("nan"), 2), (True, 2)]:
            value = self.valid()
            value["intervals"][0].update(start_s=start, end_s=end)
            with self.assertRaises(ValueError):
                validate_review(value, 10)
        value = self.valid()
        value["settings"]["offset"] = float("inf")
        with self.assertRaises(ValueError):
            validate_review(value, 10)

    def test_review_rejects_duplicate_ids_and_inverted_gap(self):
        value = self.valid()
        value["intervals"] *= 2
        with self.assertRaises(ValueError):
            validate_review(value, 10)
        value = self.valid()
        value["settings"]["min_gap"] = 2
        with self.assertRaises(ValueError):
            validate_review(value, 10)

    def test_byte_ranges_for_seeking(self):
        self.assertEqual(byte_range(None, 100), (0, 99, False))
        self.assertEqual(byte_range("bytes=10-19", 100), (10, 19, True))
        self.assertEqual(byte_range("bytes=95-", 100), (95, 99, True))
        self.assertEqual(byte_range("bytes=-7", 100), (93, 99, True))
        self.assertEqual(byte_range("bytes=95-999", 100), (95, 99, True))
        for value in ("bytes=100-", "bytes=5-3", "bytes=-0", "bytes=0-1,4-5", "bytes=-"):
            with self.assertRaises(ValueError):
                byte_range(value, 100)


@unittest.skipUnless(HAS_SCIENCE, "audio analysis requires numpy/scipy (use uv run --with)")
class AudioTests(unittest.TestCase):
    def test_detects_two_impacts_and_preserves_silence(self):
        import numpy as np

        rate = 16000
        audio = np.zeros(rate * 4, dtype=np.float32)
        rng = np.random.default_rng(42)
        for time in (1.0, 1.45, 3.0):
            impact = rng.normal(size=640) * np.exp(-np.arange(640) / 50)
            start = round(time * rate)
            audio[start:start + len(impact)] = impact
        features = audio_features(audio)
        detected = [row["time_s"] for row in features["onsets"] if row["strength"] >= .65]
        for expected in (1.0, 1.45, 3.0):
            self.assertTrue(any(abs(actual - expected) <= .02 for actual in detected), detected)
        self.assertFalse(any(1.7 < actual < 2.8 for actual in detected))

    def test_silence_does_not_produce_onsets_or_nan(self):
        import numpy as np

        features = audio_features(np.zeros(16000))
        self.assertEqual(features["onsets"], [])
        self.assertEqual(max(features["strength"]), 0)
        json.dumps(features, allow_nan=False)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_delayed_audio_keeps_media_clock(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as directory:
            media = Path(directory) / "delayed.mkv"
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=16x16:rate=10:duration=2",
                "-itsoffset", "0.6", "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=16000:duration=1",
                "-c:v", "ffv1", "-c:a", "pcm_s16le", str(media),
            ], check=True, capture_output=True)
            audio = extract_audio(media)
            active = np.flatnonzero(np.abs(audio) > .01)
            self.assertAlmostEqual(active[0] / 16000, .6, delta=.01)
            self.assertGreater(len(audio) / 16000, 1.59)


class ReviewHttpTests(unittest.TestCase):
    valid = ReviewValidationTests.valid
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.session = Path(self.temporary.name)
        self.directory = self.session / "review" / "example"
        self.directory.mkdir(parents=True)
        self.media = self.directory / "media.webm"
        self.media.write_bytes(bytes(range(100)))
        self.data = dict(duration_s=10, source=dict(name="example.webm", bytes=100, mtime_ns=1),
                         video="example.webm", source_pts_origin_s=0, algorithm="test",
                         media_url="/media.webm", sensor=dict(syncs=[
                             dict(id=1, session_s=11), dict(id=2, session_s=19)]))
        self.server = make_server(self.directory, self.media, self.data, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temporary.cleanup()

    def request(self, path, value=None, headers=None, method=None):
        headers = dict(headers or {})
        if value is not None:
            headers["Content-Type"] = "application/json"
        return urlopen(Request(self.url + path, data=json.dumps(value).encode() if value else None,
                               headers=headers, method=method), timeout=5)

    def test_save_reload_and_stale_revision(self):
        with self.request("/api/review", self.valid()) as response:
            self.assertEqual(json.load(response)["revision"], 1)
        with self.request("/api/review") as response:
            self.assertEqual(json.load(response)["intervals"][0]["start_s"], 1)
        with self.assertRaises(HTTPError) as caught:
            self.request("/api/review", self.valid())
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(json.loads((self.directory / "review.json").read_text())["revision"], 1)

    def test_range_and_head(self):
        with self.request("/api/data") as response:
            self.assertEqual(json.load(response)["api_version"], 9)
        with self.request("/media.webm", headers={"Range": "bytes=10-19"}) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), bytes(range(10, 20)))
            self.assertEqual(response.headers["Content-Range"], "bytes 10-19/100")
        with self.request("/media.webm", method="HEAD") as response:
            self.assertEqual(response.headers["Content-Length"], "100")
            self.assertEqual(response.read(), b"")

    def test_forbidden_origins_hosts_and_arbitrary_paths(self):
        for path, headers in [("/api/review", {"Origin": "https://example.com"}),
                              ("/api/data", {"Host": "example.com"}),
                              ("/../metadata.json", {})]:
            with self.assertRaises(HTTPError) as caught:
                self.request(path, headers=headers)
            self.assertIn(caught.exception.code, (403, 404))

    def test_invalid_save_does_not_create_sidecar(self):
        value = self.valid()
        value["intervals"][0]["end_s"] = 11
        with self.assertRaises(HTTPError) as caught:
            self.request("/api/review", value)
        self.assertEqual(caught.exception.code, 400)
        self.assertFalse((self.directory / "review.json").exists())

    def test_flash_matches_preserve_source_clock_and_reject_bad_fit_before_writing(self):
        self.data["source_pts_origin_s"] = -.25
        (self.session / "metadata.json").write_text(json.dumps(dict(
            closed_utc="2026-09-09", boot_id="abcd1234", device_origin_us=1000000)))
        (self.session / "events.jsonl").write_text("\n".join(json.dumps(dict(
            kind="sync", sync_id=identity, edge=1, led_enabled=True,
            boot_id="abcd1234", device_us=stamp)) for identity, stamp in [(1, 12000000), (2, 20000000)]))
        with self.request("/api/sync", dict(sync_id=1, review_s=1)) as response:
            self.assertEqual(json.load(response)["points"], 1)
        with self.request("/api/sync", dict(sync_id=2, review_s=9)) as response:
            mapping = json.load(response)
            self.assertEqual(mapping, dict(scale=1, offset_s=10.25, points=2, source="led"))
        sync_path = self.session / "video_sync.jsonl"
        original = sync_path.read_text()
        self.assertEqual(json.loads(original.splitlines()[0])["video_s"], .75)
        with self.assertRaises(HTTPError) as caught:
            self.request("/api/sync", dict(sync_id=2, review_s=8))
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(sync_path.read_text(), original)

    def test_flash_cannot_use_missing_event_or_open_session(self):
        for value in (dict(sync_id=99, review_s=1), dict(sync_id=1, review_s=1)):
            with self.assertRaises(HTTPError) as caught:
                self.request("/api/sync", value)
            self.assertEqual(caught.exception.code, 400)
        self.assertFalse((self.session / "video_sync.jsonl").exists())

    def test_phone_alignment_labels_and_led_refinement_survive_reload_with_pts_origin(self):
        from test_clock_alignment import clock_fixture
        meta, evidence = clock_fixture("example.webm", offset=10)
        self.data["source_pts_origin_s"] = -.25
        (self.session / "metadata.json").write_text(json.dumps(meta))
        sidecar = self.session / "example.json"
        sidecar.write_text(json.dumps(dict(clock_alignment=evidence)))
        original_timing = sidecar.read_bytes()
        (self.session / "events.jsonl").write_text("\n".join(json.dumps(dict(
            kind="sync", sync_id=i, edge=1, led_enabled=True, boot_id=meta["boot_id"],
            device_us=meta["device_origin_us"] + t * 1e6)) for i, t in [(1, 11), (2, 19)]))
        with self.request("/api/review") as response:
            initial = json.load(response)["label_context"]
        self.assertTrue(initial["available"])
        self.assertEqual(initial["mapping"]["source"], "phone_clock")
        with self.request("/api/label", self.decision()) as response:
            saved = json.load(response)
        self.assertFalse(saved["intervals"][0]["label_stale"])
        label_path = self.session / "labels.jsonl"
        original_labels = label_path.read_bytes()
        label = json.loads(original_labels)
        self.assertAlmostEqual(label["start_s"], 10 + 1.0002 * .75)
        self.assertEqual(label["video_mapping"]["source"], "phone_clock")
        with self.request("/api/sync", dict(sync_id=1, review_s=1)) as response:
            mapping = json.load(response)
        self.assertEqual(mapping["source"], "led_phone_clock")
        self.assertAlmostEqual(mapping["scale"] * .75 + mapping["offset_s"], 11)
        with self.request("/api/review") as response:
            self.assertTrue(json.load(response)["intervals"][0]["label_stale"])
        with self.request("/api/sync", dict(sync_id=2, review_s=9)) as response:
            mapping = json.load(response)
        self.assertEqual(mapping, dict(scale=1, offset_s=10.25, points=2, source="led"))
        self.assertEqual(label_path.read_bytes(), original_labels)
        self.assertEqual(sidecar.read_bytes(), original_timing)
        with self.request("/api/review") as response:
            self.assertEqual(json.load(response)["label_context"]["mapping"], mapping)

    def aligned(self):
        self.data["source_pts_origin_s"] = -.25
        (self.session / "metadata.json").write_text(json.dumps(dict(closed_utc="2026-09-10", duration_s=30)))
        (self.session / "video_sync.jsonl").write_text("\n".join(json.dumps(dict(
            video="example.webm", sync_id=i, video_s=t, t_s=1.001 * t + 10))
            for i, t in [(1, 0), (2, 8)]))

    def decision(self, identity="one", outcome="make", start=1, end=4, decision="label"):
        with self.request("/api/review") as response:
            current = json.load(response)
        return dict(revision=current["revision"], labels_revision=current["labels_revision"],
                    mapping=current["label_context"]["mapping"], settings=self.valid()["settings"],
                    decision=decision, interval=dict(id=identity, start_s=2, end_s=2.5,
                        label_start_s=start, label_end_s=end, status="reviewed", outcome=outcome,
                        trick="ollie", note="watched roll-away"))

    def test_ui_labels_map_full_attempt_and_revise_without_duplicates(self):
        self.aligned()
        with self.request("/api/label", self.decision()) as response:
            saved = json.load(response)
        pair = saved["intervals"][0]
        self.assertEqual((pair["status"], pair["outcome"], pair["start_s"], pair["label_start_s"]),
                         ("labeled", "make", 2, 1))
        self.assertFalse(pair["label_stale"])
        with self.request("/api/label", self.decision(outcome="bail")) as response:
            revised = json.load(response)
        rows = [json.loads(line) for line in (self.session / "labels.jsonl").read_text().splitlines()]
        self.assertEqual([row["outcome"] for row in rows], ["make", "bail"])
        self.assertEqual(rows[0]["id"], rows[1]["id"])
        self.assertAlmostEqual(rows[0]["start_s"], 1.001 * .75 + 10)
        self.assertAlmostEqual(rows[0]["end_s"], 1.001 * 3.75 + 10)
        self.assertEqual(rows[0]["video_start_s"], .75)
        self.assertEqual(rows[0]["review_source"], self.data["source"])
        self.assertEqual(len(revised["intervals"]), 1)
        with self.request("/api/labels") as response:
            exported = json.load(response)["labels"]
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0]["outcome"], "bail")

    def test_not_trick_is_background_and_skip_is_unlabeled(self):
        self.aligned()
        with self.request("/api/label", self.decision(outcome="background")) as response:
            pair = json.load(response)["intervals"][0]
        self.assertEqual((pair["outcome"], pair["trick"]), ("background", ""))
        with self.request("/api/label", self.decision(identity="duplicate", decision="skip")) as response:
            self.assertEqual(len(json.load(response)["intervals"]), 2)
        with self.request("/api/labels") as response:
            self.assertEqual(len(json.load(response)["labels"]), 1)
        with self.assertRaises(HTTPError):
            self.request("/api/label", self.decision(decision="skip"))

    def test_background_activity_round_trips_and_revision_can_clear_it(self):
        self.aligned()
        value = self.decision(outcome="background")
        value["interval"].update(activity="rolling", sources=["audio", "accel", "gyro"])
        with self.request("/api/label", value) as response:
            pair = json.load(response)["intervals"][0]
        self.assertEqual(pair["activity"], "rolling")
        self.assertEqual(pair["sources"], ["audio", "accel", "gyro"])
        with self.request("/api/labels") as response:
            self.assertEqual(json.load(response)["labels"][0]["activity"], "rolling")
        value = self.decision(outcome="background")
        value["interval"]["activity"] = ""
        with self.request("/api/label", value) as response:
            self.assertEqual(json.load(response)["intervals"][0]["activity"], "")
        history = [json.loads(line) for line in (self.session / "labels.jsonl").read_text().splitlines()]
        self.assertEqual(history[0]["activity"], "rolling")
        self.assertNotIn("activity", history[1])
        self.assertEqual(history[0]["id"], history[1]["id"])

    def test_invalid_activity_and_suggestion_settings_do_not_write_labels(self):
        self.aligned()
        for updates in (dict(activity="flying"), dict(activity=["rolling"]), dict(activity="rolling"), dict(sources=["imagined"])):
            value = self.decision()
            value["interval"].update(updates)
            with self.assertRaises(HTTPError) as caught:
                self.request("/api/label", value)
            self.assertEqual(caught.exception.code, 400)
        for updates in (dict(candidate_mode="unknown"), dict(motion_threshold=True), dict(motion_threshold=0),
                        dict(filter_threshold=True), dict(filter_threshold=0), dict(show_filtered="yes"),
                        dict(attempt_threshold=True), dict(attempt_threshold=.49), dict(attempt_threshold=1.01),
                        dict(attempt_threshold=float("nan"))):
            value = self.decision()
            value["settings"].update(updates)
            with self.assertRaises(HTTPError):
                self.request("/api/label", value)
        self.assertFalse((self.session / "labels.jsonl").exists())

    def test_filter_settings_round_trip_without_turning_hidden_suggestions_into_labels(self):
        self.aligned()
        value = self.decision()
        value["settings"].update(candidate_mode="audio_filtered", filter_threshold=.4, show_filtered=True)
        with self.request("/api/label", value) as response:
            saved = json.load(response)
        self.assertEqual(saved["settings"]["candidate_mode"], "audio_filtered")
        self.assertEqual(saved["settings"]["filter_threshold"], .4)
        self.assertTrue(saved["settings"]["show_filtered"])
        with self.request("/api/labels") as response:
            self.assertEqual(len(json.load(response)["labels"]), 1)

    def test_learned_filter_settings_round_trip_without_automatic_labels(self):
        self.aligned()
        value = self.decision()
        value["settings"].update(candidate_mode="audio_attempts", attempt_threshold=.85, show_filtered=True)
        with self.request("/api/label", value) as response:
            saved = json.load(response)
        self.assertEqual(saved["settings"]["candidate_mode"], "audio_attempts")
        self.assertEqual(saved["settings"]["attempt_threshold"], .85)
        self.assertTrue(saved["settings"]["show_filtered"])
        with self.request("/api/review") as response:
            self.assertEqual(json.load(response)["settings"], saved["settings"])
        with self.request("/api/labels") as response:
            self.assertEqual(len(json.load(response)["labels"]), 1)

    def test_background_range_touches_saved_attempt_and_round_trips_as_one_label(self):
        self.aligned()
        with self.request("/api/label", self.decision()):
            pass
        value = self.decision(identity="manual-background", outcome="background", start=4, end=9)
        value["interval"].update(start_s=4, end_s=9)
        with self.request("/api/label", value) as response:
            saved = json.load(response)
        background = next(row for row in saved["intervals"] if row["id"] == "manual-background")
        self.assertEqual((background["start_s"], background["end_s"], background["label_start_s"],
                          background["label_end_s"], background["outcome"], background["trick"]),
                         (4, 9, 4, 9, "background", ""))
        with self.request("/api/review") as response:
            self.assertEqual(len(json.load(response)["intervals"]), 2)
        with self.request("/api/labels") as response:
            labels = json.load(response)["labels"]
        self.assertEqual([row["outcome"] for row in labels], ["make", "background"])
        self.assertAlmostEqual(labels[0]["end_s"], labels[1]["start_s"])
        self.assertEqual(labels[1]["video_end_s"], 8.75)

    def test_legacy_rejections_are_not_automatically_background(self):
        value = self.valid()
        value["intervals"][0]["status"] = "rejected"
        with self.request("/api/review", value):
            pass
        with self.request("/api/labels") as response:
            self.assertEqual(json.load(response)["labels"], [])
        self.assertFalse((self.session / "labels.jsonl").exists())

    def test_label_validation_is_atomic_and_requires_alignment(self):
        with self.assertRaises(HTTPError):
            self.request("/api/label", self.decision())
        self.aligned()
        for changes in (dict(outcome="fail"), dict(outcome=None), dict(label_start_s=True),
                        dict(label_end_s=11), dict(label_start_s=5, label_end_s=4), dict(trick="x" * 201)):
            value = self.decision()
            value["interval"].update(changes)
            with self.assertRaises(HTTPError) as caught:
                self.request("/api/label", value)
            self.assertEqual(caught.exception.code, 400)
            self.assertFalse((self.session / "labels.jsonl").exists())
            self.assertFalse((self.directory / "review.json").exists())
        with self.request("/api/label", self.decision()):
            pass
        before = (self.session / "labels.jsonl").read_bytes()
        with self.assertRaises(HTTPError):
            self.request("/api/label", self.decision(identity="overlap"))
        self.assertEqual((self.session / "labels.jsonl").read_bytes(), before)

    def test_changed_alignment_flags_labels_and_stale_tabs_cannot_save_or_export(self):
        self.aligned()
        stale = self.decision()
        with self.request("/api/label", stale):
            pass
        with self.assertRaises(HTTPError) as caught:
            self.request("/api/label", stale)
        self.assertEqual(caught.exception.code, 409)
        old_mapping = self.decision()
        sync_path = self.session / "video_sync.jsonl"
        points = [json.loads(line) for line in sync_path.read_text().splitlines()]
        for point in points:
            point["t_s"] += .02
        sync_path.write_text("\n".join(json.dumps(point) for point in points))
        with self.assertRaises(HTTPError) as caught:
            self.request("/api/label", old_mapping)
        self.assertEqual(caught.exception.code, 409)
        with self.request("/api/review") as response:
            self.assertTrue(json.load(response)["intervals"][0]["label_stale"])
        with self.assertRaises(HTTPError) as caught:
            self.request("/api/labels")
        self.assertEqual(caught.exception.code, 409)
        with self.request("/api/label", self.decision()) as response:
            self.assertFalse(json.load(response)["intervals"][0]["label_stale"])

    def test_label_file_changes_invalidate_open_tabs(self):
        self.aligned()
        stale = self.decision()
        (self.session / "labels.jsonl").write_text(json.dumps(dict(id="elsewhere", start_s=25, end_s=26,
                                                    video="other.mp4", outcome="background")) + "\n")
        with self.assertRaises(HTTPError) as caught:
            self.request("/api/label", stale)
        self.assertEqual(caught.exception.code, 409)

    def test_failed_sidecar_write_does_not_save_label(self):
        self.aligned()
        value = self.decision()
        with patch("viz.trick_review.write_json", side_effect=OSError("disk full")):
            with self.assertRaises(HTTPError):
                self.request("/api/label", value)
        self.assertFalse((self.session / "labels.jsonl").exists())

    def test_labels_restore_even_if_review_sidecar_is_lost(self):
        self.aligned()
        with self.request("/api/label", self.decision()):
            pass
        (self.directory / "review.json").unlink()
        with self.request("/api/review") as response:
            pair = json.load(response)["intervals"][0]
        self.assertEqual((pair["id"], pair["outcome"], pair["label_start_s"]), ("one", "make", 1))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Inventory reviewed sessions and export immutable, dependency-free IMU datasets."""

from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import tempfile

if __package__:
    from .session import OUTCOMES, resolve_video_mapping
    from .clock_alignment import fit_clock_evidence
    from .motion_events import board_motion_context, overlapping_events
else:
    from session import OUTCOMES, resolve_video_mapping
    from clock_alignment import fit_clock_evidence
    from motion_events import board_motion_context, overlapping_events

CHANNELS = ("t_s", "ax", "ay", "az", "gx", "gy", "gz")
MAX_GAP_S = 0.03


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def jsonl(content):
    return [json.loads(line) for line in content.splitlines() if line.strip()]


def load_samples(content):
    rows = [tuple(float(row[k]) for k in CHANNELS)
            for row in csv.DictReader(io.StringIO(content.decode("utf-8")))]
    if (len(rows) < 2 or any(not all(map(math.isfinite, row)) for row in rows)
            or any(b[0] <= a[0] for a, b in zip(rows, rows[1:]))):
        raise ValueError("Samples need finite channels and strictly increasing timestamps")
    return rows


def inspect_session(path, *, allow_sample_gaps=False):
    """Read one snapshot; latest revision per label ID is authoritative."""
    content = {name: (path / name).read_bytes() if (path / name).exists() else b""
               for name in ("metadata.json", "labels.jsonl", "video_sync.jsonl", "samples.csv", "events.jsonl")}
    events_present = (path / "events.jsonl").exists()
    meta = json.loads(content["metadata.json"])
    board_events = board_motion_context(meta, content["events.jsonl"] if events_present else None)
    history = jsonl(content["labels.jsonl"])
    latest = {row["id"]: row for row in history}
    clock_files = sorted({str(Path(row["video"]).with_suffix(".json")) for row in latest.values()
                          if isinstance(row.get("video"), str) and row["video"]
                          and Path(row["video"]).name == row["video"]})
    for name in clock_files:
        content[name] = (path / name).read_bytes() if (path / name).exists() else b""

    def estimate(video):
        try:
            data = content.get(str(Path(video).with_suffix(".json")), b"")
            evidence = json.loads(data).get("clock_alignment") if data else None
            return fit_clock_evidence(evidence, meta, video) if evidence is not None else None
        except (KeyError, TypeError, AttributeError, ValueError) as error:
            raise ValueError("Invalid phone clock evidence") from error
    if any(not isinstance(identity, str) or not identity for identity in latest):
        raise ValueError("Labels need nonempty string IDs")
    syncs = {(row["video"], row["sync_id"]): row for row in jsonl(content["video_sync.jsonl"])}
    samples = load_samples(content["samples.csv"])
    times = [row[0] for row in samples]
    issues, session_warnings = [], []
    session_warnings.extend(board_events["warnings"])
    if board_events["availability"] in ("missing", "unverified", "incomplete"):
        session_warnings.append(board_events["message"])
    if meta.get("synthetic") is not False:
        issues.append("synthetic or unverified recording")
    if not meta.get("closed_utc"):
        issues.append("recording not closed")
    quality = meta.get("onboard_quality", {})
    if meta.get("transport") in ("onboard_flash", "onboard_sd") and quality.get("usable") is not True:
        if (allow_sample_gaps and quality.get("usable") is False
                and quality.get("complete") is True
                and quality.get("issues") == ["sample_gaps_over_10ms"]):
            session_warnings.append(
                "onboard sample_gaps_over_10ms accepted by explicit session override; "
                "windows still checked for gaps over 30 ms")
        else:
            issues.append("onboard quality: " + ", ".join(quality.get("issues") or ["not verified usable"]))
    rows, windows = [], {}
    for identity, label in sorted(latest.items()):
        reasons, warnings = list(issues), list(session_warnings)
        start, end = label.get("start_s"), label.get("end_s")
        valid_range = finite(start) and finite(end) and 0 <= start < end
        if not valid_range:
            reasons.append("invalid label times")
        if label.get("outcome") not in OUTCOMES:
            reasons.append("invalid outcome")
        if label.get("source") != "video_human" or not label.get("video"):
            reasons.append("needs video review")
        else:
            video = label["video"]
            try:
                mapping = resolve_video_mapping([row for (name, _), row in syncs.items() if name == video], lambda: estimate(video))
                scale, offset, points = mapping["scale"], mapping["offset_s"], mapping["points"]
                if mapping["source"] == "phone_clock":
                    warnings.append("estimated phone clock alignment; no LED matches")
                elif mapping["source"] == "led_phone_clock":
                    warnings.append("one LED match; drift estimated from phone timing")
                elif points == 1:
                    warnings.append("only one flash match; drift is unmeasured")
                if not valid_range or any(
                    not finite(label.get(key)) or not math.isclose(
                        scale * label[key] + offset, sensor, rel_tol=0, abs_tol=1e-6)
                    for key, sensor in (("video_start_s", start), ("video_end_s", end))
                ):
                    reasons.append("stale alignment; review and save label again")
            except (ValueError, KeyError, TypeError, ZeroDivisionError):
                reasons.append("missing or invalid video alignment")
            source = path / video
            if not source.is_file():
                reasons.append("source video missing")
            elif label.get("review_source"):
                stat = source.stat()
                if label["review_source"] != dict(name=source.name, bytes=stat.st_size, mtime_ns=stat.st_mtime_ns):
                    reasons.append("source video changed; review label again")
        window = []
        if valid_range:
            if not times[0] <= start < end <= times[-1]:
                reasons.append("label outside sensor coverage")
            lo, hi = bisect_left(times, start), bisect_left(times, end)
            window = samples[lo:hi]  # Half-open ranges never duplicate touching boundaries.
            if len(window) < 2:
                reasons.append("fewer than two samples")
            # Include gaps crossing either boundary, even if no sample lies inside the gap.
            context = times[max(0, lo - 1):hi + 1]
            gaps = [b - a for a, b in zip(context, context[1:]) if a < end and b > start]
            if gaps and max(gaps) > MAX_GAP_S + 1e-9:
                reasons.append("sensor gap over 30 ms")
            if any(all(v == 0 for v in row[1:4]) for row in window):
                reasons.append("all-zero acceleration sample")
            # Raw full-scale thresholds for this project's LSM6DSO32 configuration.
            accel_limit = 32767 * 0.000976 * 9.80665 * 0.99
            gyro_limit = math.radians(32767 * 0.07) * 0.99
            if any(any(abs(v) >= accel_limit for v in row[1:4])
                   or any(abs(v) >= gyro_limit for v in row[4:]) for row in window):
                reasons.append("sensor clipping near full scale")
            if any(other["id"] != identity and finite(other.get("start_s"))
                   and finite(other.get("end_s")) and start < other["end_s"]
                   and end > other["start_s"] for other in latest.values()):
                reasons.append("overlapping labels")
        if label.get("outcome") not in ("background", "unknown") and not label.get("trick", "").strip():
            warnings.append("trick name missing")
        row = dict(example_id=f"{path.name}/{identity}", session_id=path.name,
                   rider=meta.get("rider"), board=meta.get("board"), label=label,
                   eligible=not reasons, exclusion_reasons=reasons, warnings=warnings,
                   sample_count=len(window),
                   outcome_training=not reasons and label.get("outcome") != "unknown")
        rows.append(row)
        matched = overlapping_events(board_events["events"], start, end) if row["eligible"] else []
        # Missing event recording is not a zero count and does not invalidate
        # an otherwise usable raw IMU example. Observations never assign labels.
        row["board_motion"] = dict(availability=board_events["availability"], profile=board_events["profile"],
                                   poll_interval_us=board_events["poll_interval_us"],
                                   observed_packets=len(matched) if row["eligible"] else None,
                                   count=len(matched) if row["eligible"] and board_events["availability"] == "recorded" else None,
                                   events=matched)
        if row["eligible"]:
            windows[row["example_id"]] = window
    for name, data in content.items():
        current = (path / name).read_bytes() if (path / name).exists() else b""
        if current != data:
            raise ValueError("Session changed during scan; rerun after saving review")
    if (path / "events.jsonl").exists() != events_present:
        raise ValueError("Session event file changed during scan; rerun after saving review")
    info = dict(session_id=path.name, source=str(path.resolve()), issues=issues,
                warnings=session_warnings,
                board_motion={k: v for k, v in board_events.items() if k not in ("events", "warnings")},
                events_file_present=events_present,
                clock_alignment_files=clock_files,
                label_revisions=len(history), unique_labels=len(latest),
                eligible_attempts=sum(r["outcome_training"] and r["label"]["outcome"] != "background" for r in rows),
                background=sum(r["outcome_training"] and r["label"]["outcome"] == "background" for r in rows),
                unknown=sum(r["eligible"] and r["label"]["outcome"] == "unknown" for r in rows),
                excluded=sum(not r["eligible"] for r in rows),
                source_sha256={name: hashlib.sha256(data).hexdigest() for name, data in content.items()})
    return info, rows, windows


def collect(root, pattern="a7s-*", *, labeled_only=False, allow_sample_gaps=()):
    paths = sorted(p for p in root.glob(pattern) if p.is_dir())
    if not paths:
        raise ValueError(f"No sessions match {root / pattern}")
    allowed_gap_sessions = set(allow_sample_gaps)
    unmatched = allowed_gap_sessions - {p.name for p in paths}
    if unmatched:
        raise ValueError("Sample-gap override sessions do not match selection: " + ", ".join(sorted(unmatched)))
    sessions, labels, windows = [], [], {}
    skipped_sessions = []
    for path in paths:
        try:
            if labeled_only:
                label_path = path / "labels.jsonl"
                if not label_path.exists() or not label_path.read_bytes().strip():
                    skipped_sessions.append(path.name)
                    continue
            info, rows, data = inspect_session(path, allow_sample_gaps=path.name in allowed_gap_sessions)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            info = dict(session_id=path.name, issues=[f"cannot read session: {error}"],
                        error=True, unique_labels=None, eligible_attempts=0, background=0, unknown=0, excluded=0)
            rows, data = [], {}
        sessions.append(info)
        labels.extend(rows)
        windows.update(data)
    counts, activities = Counter(), Counter()
    recordings = defaultdict(set)
    background_seconds = defaultdict(Counter)
    for row in labels:
        if not row["outcome_training"]:
            continue
        label, session = row["label"], row["session_id"]
        key = (label.get("trick", ""), label["outcome"])
        counts[key] += 1
        recordings[key].add(session)
        if label["outcome"] == "background":
            activity = label.get("activity") or "unspecified"
            activities[activity] += 1
            background_seconds[activity][session] += label["end_s"] - label["start_s"]
    report = dict(schema=1, created_utc=datetime.now(timezone.utc).isoformat(),
                  board_motion_schema=1,
                  sessions_root=str(root.resolve()), pattern=pattern, sessions=sessions,
                  labeled_only=labeled_only, skipped_unlabeled_sessions=skipped_sessions,
                  allow_sample_gaps=sorted(allowed_gap_sessions),
                  unique_labels=sum(s["unique_labels"] or 0 for s in sessions),
                  eligible_attempts=sum(s["eligible_attempts"] for s in sessions),
                  background=sum(s["background"] for s in sessions),
                  unknown=sum(s["unknown"] for s in sessions),
                  excluded=sum(s["excluded"] for s in sessions),
                  background_activities=dict(sorted(activities.items())),
                  reviewed_background_seconds_by_session=dict(background_seconds),
                  counts=[dict(trick=trick, outcome=outcome, count=count, sessions=sorted(recordings[trick, outcome]))
                          for (trick, outcome), count in sorted(counts.items())])
    return report, labels, windows


def print_report(report):
    if report.get("labeled_only"):
        print(f"Labeled sessions only; skipped {len(report['skipped_unlabeled_sessions'])} unlabeled sessions.")
    print("Session               Saved  Attempts  Background  Unknown  Excluded")
    for row in report["sessions"]:
        saved = "?" if row["unique_labels"] is None else str(row["unique_labels"])
        print(f"{row['session_id']:<21} {saved:>5} {row['eligible_attempts']:>9}"
              f" {row['background']:>11} {row['unknown']:>8} {row['excluded']:>9}")
        for issue in row["issues"]:
            print(f"  {issue}")
        for warning in row.get("warnings", []):
            print(f"  Warning: {warning}")
    print(f"\n{report['eligible_attempts']} eligible labeled attempts; {report['background']} background ranges; "
          f"{report['unknown']} unknown outcomes; {report['excluded']} excluded labels.")
    for row in report["counts"]:
        spread = f" across {len(row['sessions'])} recording(s)" if "sessions" in row else ""
        print(f"  {row['trick'] or '(background / unnamed)'} / {row['outcome']}: {row['count']}{spread}")
    for activity, count in report.get("background_activities", {}).items():
        seconds = report.get("reviewed_background_seconds_by_session", {}).get(activity, {})
        coverage = f", {sum(seconds.values()) / 60:.2f} reviewed min across {len(seconds)} recording(s)" if seconds else ""
        print(f"  Background activity / {activity}: {count} range(s){coverage}")
    event_sessions = [s for s in report["sessions"] if s.get("board_motion", {}).get("availability") == "recorded"]
    print(f"  Board events: {sum(s['board_motion']['observed_packets'] for s in event_sessions)} observed packets "
          f"across {len(event_sessions)} session(s) with complete event recording.")


def build(output, report, labels, windows):
    if output.exists():
        raise ValueError(f"Snapshot already exists: {output}. Choose a new version directory.")
    if any(s.get("error") for s in report["sessions"]):
        raise ValueError("Cannot build with unreadable sessions; fix the reported errors first")
    if not windows:
        raise ValueError("No eligible reviewed windows to export")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".dataset-", dir=output.parent) as temp:
        staging = Path(temp) / "snapshot"
        staging.mkdir()
        (staging / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
        (staging / "manifest.jsonl").write_text(
            "".join(json.dumps(dict(row, board_motion={k: v for k, v in row["board_motion"].items() if k != "events"}),
                               allow_nan=False) + "\n" for row in labels))
        with (staging / "motion_events.jsonl").open("w") as stream:
            for row in labels:
                for event in row["board_motion"]["events"]:
                    stream.write(json.dumps(dict(event, example_id=row["example_id"], session_id=row["session_id"],
                                                 profile=row["board_motion"]["profile"],
                                                 poll_interval_us=row["board_motion"]["poll_interval_us"]), allow_nan=False) + "\n")
        with (staging / "samples.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("example_id", "relative_s", *CHANNELS))
            for row in labels:
                for sample in windows.get(row["example_id"], []):
                    writer.writerow((row["example_id"], sample[0] - row["label"]["start_s"], *sample))
        (staging / "README.txt").write_text(
            "Immutable labeled IMU snapshot. Original video/raw recordings remain in sessions/.\n"
            "manifest.jsonl: latest labels, session/rider groups, eligibility and exclusions.\n"
            "samples.csv: eligible windows joined by example_id; [start_s, end_s), original sampling.\n"
            "motion_events.jsonl: observed board events whose uncertain bounds overlap eligible windows.\n"
            "Join by example_id; event_id identifies the same observation across adjacent windows.\n"
            "earliest/observed/latest_s are session sensor seconds; relative_*_s are relative to label start.\n"
            "Full uncertainty bounds are preserved; fully_contained marks intervals inside the label.\n"
            "available_by_window_end=false means the event was only fully observed after that window.\n"
            "manifest board_motion.count is null if recording was unavailable/incomplete or the label excluded.\n"
            "Count packets, not physical events or tricks; flags may coalesce and polling may miss events.\n"
            "Channels: t_s in sensor seconds, acceleration in m/s^2, gyro in rad/s.\n"
            "Unknown outcomes are preserved; filter outcome_training=true for outcome supervision.\n"
            "report.json: counts and SHA-256 hashes of source annotations, sensors, and events.jsonl.\n"
            "allow_sample_gaps records explicit session overrides; warnings retain their quality flags.\n"
            "Split by whole session (or rider), never random samples from an attempt.\n"
            "Eligibility checks data integrity, not whether a label is semantically correct.\n")
        # Reserve the destination exclusively so concurrent builds cannot replace a snapshot.
        output.mkdir()
        staging.replace(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "build"), nargs="?", default="status")
    parser.add_argument("--sessions", type=Path, default=Path("sessions"))
    parser.add_argument("--pattern", default="a7s-*", help="Session directory glob (default: a7s-*)")
    parser.add_argument("--labeled-only", action="store_true",
                        help="Skip sessions with missing or empty labels.jsonl; keep all checks for labeled sessions")
    parser.add_argument("--allow-sample-gaps", action="append", default=[], metavar="SESSION",
                        help="Accept a named complete session whose only onboard issue is sample_gaps_over_10ms; "
                             "per-window checks still apply (repeat for multiple sessions)")
    parser.add_argument("--output", type=Path, help="New snapshot directory, required for build")
    args = parser.parse_args(argv)
    if args.command == "build" and args.output is None:
        parser.error("build requires --output")
    if args.command == "status" and args.output is not None:
        parser.error("--output is only used by build")
    try:
        report, labels, windows = collect(args.sessions, args.pattern, labeled_only=args.labeled_only,
                                         allow_sample_gaps=args.allow_sample_gaps)
        print_report(report)
        for row in labels:
            for issue in row["exclusion_reasons"] + row["warnings"]:
                print(f"  {row['example_id']}: {issue}")
        if args.command == "build":
            build(args.output, report, labels, windows)
            print(f"\nSaved snapshot: {args.output}")
        return int(any(s.get("error") for s in report["sessions"]))
    except (OSError, ValueError) as error:
        parser.exit(1, f"Dataset error: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())

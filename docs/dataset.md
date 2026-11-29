# Accumulate a labeled dataset

The [multi-task CNN guide](trick-cnn.md) covers matched-session comparisons,
training-only int8 calibration, and the limits of the current trick/outcome labels.

The session directories are the source dataset. Keep each recording's
`samples.csv`, `events.jsonl`, `metadata.json`, raw `.bin`, video, `video_sync.jsonl`, and
`labels.jsonl` together. Saving in the review UI already accumulates labels;
there is no need to download and combine the clip exports manually. Label
corrections append a revision with the same ID. Count the last revision per ID,
not lines in `labels.jsonl`.

## Collection loop

1. Record into a new session directory such as `sessions/a7s-005`.
2. Open its video with `uv run viz/trick_review.py sessions/a7s-005/<video>.MP4`.
   Match the LED flashes, review each attempt, save its trick and outcome, and
   label observed background ranges. Skipped proposals remain unlabeled.
3. Run `python3 capture/dataset.py status` from the repository root. It scans
   every `sessions/a7s-*` directory and reports unique saved labels, eligible
   attempts, background, unknown outcomes, exclusions, and trick/outcome counts.
4. Build a snapshot when you want to train or compare versions:

   ```bash
   python3 capture/dataset.py build --output datasets/a7s-v1
   ```

Continue labeling in the original sessions. Status always reads their current
saved state; exports are frozen. Build `datasets/a7s-v2` after adding data or
correcting labels. Existing snapshot directories cannot be overwritten, so a
model can refer to the exact dataset version it used. No training is implemented
by this command, and export is explicitly run rather than automatic on each save.

Use `--sessions /path/to/sessions --pattern 'pilot-*'` to select another collection.
The default deliberately omits bench recordings outside `a7s-*`. Python 3.10+
is sufficient; no scientific packages or cloud service are required.

To refresh all saved labels when the collection also contains unfinished or
failed unlabeled recordings, use:

```bash
python3 capture/dataset.py status --labeled-only
python3 capture/dataset.py build --labeled-only --output datasets/a7s-v2
```

Choose a new, unused version directory for each build. `--labeled-only` skips
directories with missing or empty `labels.jsonl`; the report records them in
`skipped_unlabeled_sessions`. Malformed label files and missing or unreadable
sensor data in labeled sessions still block the build. All eligibility rules
below remain in effect, so compare saved, eligible, and excluded counts after
every refresh. Excluded labels remain in the manifest but have no exported
sensor samples. Run `status` without the flag to inspect the entire collection.

## Export format and eligibility

| File | Contents |
| --- | --- |
| `manifest.jsonl` | One row per latest saved label, including excluded labels and their reasons; original label/provenance, session ID, rider, board, sample count, eligibility flags, and board-event availability/count |
| `samples.csv` | Original six-axis samples for eligible windows, joined to the manifest by `example_id`, with sensor and window-relative seconds |
| `motion_events.jsonl` | Recorded board observations overlapping eligible windows, joined by `example_id`, with full timing bounds, raw flags, and detector profile |
| `report.json` | Counts, session issues, source paths, and SHA-256 hashes of metadata, labels, alignment, sensor CSV, and source `events.jsonl` |
| `README.txt` | Units, joins, and evaluation reminders |

`example_id` combines session name and label ID. Windows include samples at
`start_s <= t_s < end_s`; adjacent windows do not share an endpoint sample.
Acceleration is m/s² and angular velocity is rad/s. Samples retain their
recorded rate, axes, and variable window lengths; export does not resample,
normalize mounting orientation, extract features, or assign train/test splits.

Only video-reviewed labels with current measured alignment and available source
video qualify. Synthetic/unverified or unclosed recordings and onboard sessions
whose quality check is not usable are excluded by default; the explicit
sample-gap exception below can admit complete recordings with that sole issue.
Other exclusions include stale
video identity, out-of-coverage or overlapping labels, windows with fewer than
two samples, gaps over 30 ms (including boundary gaps), zero acceleration
samples, and channels within 1% of the configured LSM6DSO32 raw full scale.
Nonfinite channels or nonmonotonic timestamps make a session unreadable. These
are conservative integrity checks, not verification that a human label is right.
Clipping thresholds assume the project's ±32 g / ±2000 dps configuration.

Unknown outcomes remain in the manifest and, if eligible, in the sensor export;
they have `outcome_training: false`. For supervised outcome training, select
`outcome_training: true`, then join the samples. Background ranges remain a
separate class. Neither background nor unknown counts toward the attempt total.
Unreviewed time, skipped proposals, and audio suggestions never create examples.

A single flash match is accepted with a warning because drift is unmeasured;
match a second flash when possible. A missing trick name is also reported.
Fix stale labels in the review UI and save again. Session-level quality flags
require investigating the recording; the exporter does not clear them. In
particular, a flash-capacity stop should be reviewed before deciding whether
any recorded portion can be salvaged. Unreadable source files block building a
snapshot rather than silently dropping a session.

Keep and back up original session folders: the export contains labeled IMU
windows, not copies of videos, raw logs, or complete continuous recordings.
Both `sessions/` and `datasets/` are excluded from Git. Capture, snapshot
building and retrieval run locally. The R2 publication command below transfers
the selected labeled dataset.

### Recorded board observations

New snapshots include the LSM6DSO32 free-fall, wake-up, and orientation flags
when the recording firmware enabled them. The importer writes these to the
session's `events.jsonl`; no extra annotation step is needed. The review UI
also [shows these observations alongside video](trick-review.md#recorded-board-events).
Human trick/outcome labels remain authoritative, and the current forest/CNN
training code continues to use raw IMU data without these optional flags.

In `motion_events.jsonl`, `earliest_s`, `observed_s`, and `latest_s` use the
session sensor clock; `relative_*_s` subtract the label's start time. The bounds
cover the previous register read through completion of the current read.
They are not exact contact times. Raw register values, device timestamps,
detector profile, and polling interval are retained for later analysis.

An observation is included when its uncertainty interval overlaps an eligible
label window. It can appear for both adjacent windows with the same `event_id`;
deduplicate by `(session_id, event_id)` when counting across windows.
`fully_contained` identifies intervals entirely inside the window.
`available_by_window_end` is false when the register read did not finish before
the window ended; exclude such observations when evaluating features that must
be available by that time. Bounds are never clipped to make them fit a label.

The manifest's `board_motion.count` is `null` when event recording was disabled,
missing, unverified, incomplete, or the label was excluded. Zero means a complete
enabled recording had no observed packets overlapping that window; it does not
prove no physical motion occurred. Polling can miss events or combine several
into one packet. `observed_packets` retains the number actually found when an
eligible window has only partial event data. Session availability and warnings
appear in `report.json`, including whether the event file existed.

Older recordings cannot acquire these flags retrospectively. Their raw samples
and eligible labels still export normally, and existing snapshots stay frozen.
Build a new snapshot to get the added fields and event file.

### Accepting a session with small sample gaps

The onboard importer flags `sample_gaps_over_10ms` if any interval between
consecutive sensor samples exceeds 10 ms. By default this marks the entire
session unusable, even if most labeled windows are unaffected. The exporter
also checks each window independently, rejecting gaps over 30 ms, including
gaps crossing a window boundary.

After inspecting the recording, use a session-specific exception to accept
the importer gap flag while retaining the window checks:

```bash
python3 capture/dataset.py status --labeled-only --allow-sample-gaps a7s-018
python3 capture/dataset.py build --labeled-only --allow-sample-gaps a7s-018 \
  --output datasets/a7s-v3
```

Use an unused output directory on every refresh and repeat the option to retain
the exception in future snapshots. It applies only if the named session is
complete and its only onboard issue is `sample_gaps_over_10ms`. Other acquisition
or storage faults still exclude the session. All alignment, coverage, clipping,
and per-window gap checks remain active; no samples are interpolated or changed.
The source metadata stays intact, `report.json` records `allow_sample_gaps`, and
session and label warnings identify the exception. Repeat the option for another
reviewed session; unlisted sessions keep the original policy.

For `a7s-018`, ten intervals were approximately 10.1–10.5 ms, compared with a
typical 5.1 ms interval. The recording completed with no reported I/O errors or
FIFO overruns and no gaps over 30 ms. The exception includes its valid windows;
the landed backside 180 remains excluded for sensor clipping near full scale.

## Retrieve windows with LanceDB

From the repository root, import the frozen snapshots into `datasets/retrieval.lancedb`.
Each snapshot gets its own table. Import a new snapshot by passing its directory
to the same command. Repeating an import checks the source hashes and reuses the
table. To keep a different export with the same name, use a separate database
with `--db PATH` before the subcommand.

The examples use a version of `uv` with `--script` support. A Python environment
with the dependencies declared in `learning/retrieval.py` can run the script directly.

```bash
uv run --script learning/retrieval.py import datasets/a7s-v*
uv run --script learning/retrieval.py search --text kickflip --outcome make --limit 3
uv run --script learning/retrieval.py search --snapshot a7s-v8 --session a7s-030 --outcome bail
```

Search defaults to the most recently created imported snapshot and returns
eligible windows with their example ID, label, source video, and clip times.
Use `--text` for keywords in the trick, outcome, background activity, and human
note. The `--trick`, `--outcome`, `--activity`, and `--session` filters match
the saved values exactly.

Use an example ID to find similar motion or retrieve the complete window.
These commands use a reviewed ollie from `a7s-001`.

```bash
uv run --script learning/retrieval.py search --like a7s-001/13fc06b7bca7459983d7fc0042db8278
uv run --script learning/retrieval.py get a7s-001/13fc06b7bca7459983d7fc0042db8278
```

`--like` ranks other windows by exact L2 distance. Each 96-value vector
summarizes the six recorded board axes over eight equal parts of the window.
It uses time-weighted means and RMS, with acceleration in g, rotation in
turns/s, and an inverse hyperbolic sine transform to compress peaks. The
distance reflects motion in the recorded mounting orientation. Human labels
are available for filtering and interpreting the matches.

`get` returns the original manifest entry, timestamped samples in their source
units, and any exported board-event packets. An excluded ID still has its
manifest and exclusion reasons, with `samples: null`. Snapshots predating
board-event export return `motion_events: null`. For snapshots with an event
file, consult the manifest's `board_motion.availability` to interpret an empty
packet list. The Lance table's Arrow schema metadata retains the snapshot
report, source file hashes, and motion vector format.

### Attach a padded video clip

With FFmpeg and ffprobe on your PATH, export one reviewed window to a local MP4.
This example adds one second before and after a made kickflip.

```bash
uv run --script learning/retrieval.py clip --snapshot a7s-v8 --padding 1 \
  a7s-008/0b5a9bf223094c29bb2b32cf17c3abca
```

The exporter clamps padding to the video track boundaries and keeps the source
frame cadence and available audio. The clip record includes the label’s start
and end in clip seconds. Only that interval carries the reviewed label.
`search` and `get` return the `clip` field for the matching snapshot and example.
Exporting another padding for that example updates its link.

Files live under `datasets/retrieval-media/` by default. Each record contains a
local path and a portable `object_key` of the form `clips/<sha256>.mp4`. When
adding a bucket, upload the MP4 under that key and have the playback client
resolve it against the configured storage provider.

### Publish the labeled data to Cloudflare R2

The R2 S3 credentials belong in a named AWS profile on your machine. Run the
following command and enter the **Access Key ID** and **Secret Access Key** from
the R2 token screen. Use `auto` for the region. The token needs Object Read &
Write on the destination bucket. [Cloudflare R2 authentication](https://developers.cloudflare.com/r2/api/tokens/)

```bash
aws configure --profile skate-judge-r2
```

For a new checkout, copy `.r2.example.json` to `.r2.local.json` and fill in the
R2 S3 endpoint, bucket and prefix. The local JSON holds the destination and
profile name. Git ignores this file. Check the destination independently of
video preparation.

```bash
uv run --script learning/publish_r2.py check
```

To include new labels, build a new frozen snapshot with the collection's
existing eligibility options and import it. For the collection through
`a7s-031`, the retrieval snapshot is `datasets/a7s-v9`. Use `a7s-v8` to
reproduce the training run that held out session 031. The batch clip command attaches
one second on each side of every eligible window in every imported snapshot.
It reuses verified files on retry and shares identical cuts across snapshots.

```bash
uv run --script learning/retrieval.py import datasets/a7s-v*
uv run --script learning/retrieval.py clips --padding 1
uv run --script learning/publish_r2.py plan
uv run --script learning/publish_r2.py push
```

`plan` checks the frozen snapshot hashes, LanceDB label coverage and the size
and SHA-256 of every linked MP4 locally. `push` uploads under the configured
prefix and checks the single-part ETag against the local MD5 and byte length.
Run `push` again after an interruption to reuse verified objects. For a long
encode, `stage-clips` uploads the clips already linked in LanceDB.

The publisher writes the release manifest after verifying the files. Its path
is printed on completion. Keys in the manifest are relative to the configured
prefix.

| Object path | Contents |
| --- | --- |
| `clips/<sha256>.mp4` | Playable clips shared across releases |
| `releases/<release-id>/snapshots/a7s-v*/` | Frozen labels, IMU exports, reports and recorded board events |
| `releases/<release-id>/retrieval.lancedb/` | LanceDB tables, indexes and video catalog |
| `releases/<release-id>/manifest.json` | Snapshot counts, object keys, byte lengths and SHA-256 digests |

For playback on another machine, resolve a result's `clip.object_key` under
the bucket prefix. The catalog's `local_path` belongs to the export machine.

### Search and play clips in a browser

From the repository root, start the clip library for the latest published R2 release:

```bash
.build/lance-retrieval-env/bin/python learning/retrieval.py --r2 ui
```

Open **http://127.0.0.1:8766/**. Select a snapshot, search the reviewer’s labels
and notes, or filter by session, trick and outcome. For a first test, choose
`a7s-v9`, search for `kickflip`, and select session `a7s-031` and outcome
`make`. Click a result to play the padded clip. **Jump to label** seeks to the
reviewed start. **Find similar motion** ranks other eligible windows by their
IMU vectors and keeps your filters. Clear a filter to widen the search.

Under the player, **IMU samples** plots the three accelerometer axes in m/s² and
the three gyroscope axes in rad/s. Each trace uses the original sample times.
The playhead moves across the plots during the labeled interval. The extra
video on either side is padding. **Raw sample values** shows both sensor-clock
and label-relative seconds. The table displays times to six decimal places and
axis readings to four. Hover over a value for its full precision, or use
**Download all samples (CSV)** to export the entire window at stored precision.

The server listens on loopback and signs each requested R2 clip for 15 minutes
using the configured AWS profile. To use the local LanceDB and exported media
offline, omit `--r2`. On a fresh checkout,
`uv run --script learning/retrieval.py --r2 ui` installs the declared dependencies.
Use `ui --port 8767` to change
the port, or Ctrl-C in the server terminal to stop it.

### Try the published dataset

From the repository root on the prepared Mac, define a shell shortcut for the
read-only R2 commands. On a fresh checkout with `.r2.local.json` and its AWS
profile configured, use `uv run --script learning/retrieval.py` in place of
`.build/lance-retrieval-env/bin/python learning/retrieval.py`.

```bash
skate_data() { .build/lance-retrieval-env/bin/python learning/retrieval.py --r2 "$@"; }
skate_data search --session a7s-031 --trick kickflip --outcome make --limit 3

example=a7s-031/6e7eae9a96d444148ef41709464a1c6a
skate_data get "$example"
skate_data search --like "$example" --limit 3
open "$(skate_data url "$example")"
```

The search returns clip timing and an `s3_uri`. The example's `get` result
contains its saved label, 653 timestamped IMU samples, and board events.
`--like` finds other windows with similar board motion. `url` generates a
15-minute HTTPS GET link for the padded MP4. On other platforms, open the URL
printed by `skate_data url "$example"` in a browser. Anyone holding that link
can use it until it expires. [Cloudflare presigned URLs](https://developers.cloudflare.com/r2/api/s3/presigned-urls/)

By default the CLI reads the most recently published release manifest and
includes its ID in search and get results. Put `--release RELEASE_ID` before
the subcommand to reproduce a particular release. Use `--snapshot a7s-v8`
after `search` or `get` to query an older frozen dataset within that release.
Omit `--r2` to search the local database offline and play a result's
`clip.local_path` directly.

R2 buckets are private by default. To check direct public access for this
bucket in Cloudflare, open **R2 → skate-dataset → Settings** and inspect both
**Public Development URL** and **Custom Domains**. Each can expose a separate
hostname independently of the authenticated S3 endpoint. [Cloudflare public bucket settings](https://developers.cloudflare.com/r2/buckets/public-buckets/)

## Planning the first model

Treat **100 labeled attempts as a collection milestone**, not a required minimum
or proof that a model is ready. Start building the feature/training pipeline
earlier; use more varied data to evaluate whether it works. For a small pilot,
focus on one or two tricks and collect both makes and natural misses for each
across several sessions. Track trick × outcome counts, not just the grand total.
If every ollie is a make and every kickflip a bail, an outcome classifier may
learn the trick instead of whether it was landed.

Collect observed background such as pushing, rolling, carrying, and waiting.
The review UI's **Background activity** selector saves these as optional
`activity` subtypes of `background`, including handling, mixed, and other.
Old labels remain unspecified until reviewed; nothing is inferred from unlabeled
time. `report.json` includes eligible `background_activities` counts and
`reviewed_background_seconds_by_session`, keyed by activity then recording.
Each trick/outcome count lists its contributing recording IDs. Use the minutes
and recording counts printed by `status` to plan the next outing. The live
validation run measures evaluable exposure after window and quality checks.
[Field collection protocol](live-model-methodology.md#what-to-collect-on-the-next-six-outings)
Keep makes, bails, and falls separate in source labels even if an initial model
combines bail/fall as a miss. Do not stage falls to balance a class.

Hold out whole sessions; use rider groups when testing new-rider generalization.
Randomly splitting sensor samples or neighboring windows would put closely
related motion into both training and test data. See
[scikit-learn's grouped cross-validation guidance](https://scikit-learn.org/stable/modules/cross_validation.html#cross-validation-iterators-for-grouped-data).
Keep continuous held-out recordings to measure false triggers as well as
accuracy on preselected trick windows.

Once several labeled sessions contain the classes you want to predict, compare
a simple feature-based baseline at increasing dataset sizes. Use validation
performance and a [learning curve](https://scikit-learn.org/stable/modules/learning_curve.html)
to decide what more data helps. Board motion may identify a trick while leaving
rider outcome ambiguous; there is no promised dataset size that solves that.

Offline implementations are available. The [attempt detector](attempt-detector.md)
combines makes, bails, and falls into one class and scans continuous recordings
against reviewed background. The [landing baseline](landing-baseline.md) predicts
landed versus not landed for known kickflip contacts. The [raw-signal CNN](landing-cnn.md)
compares a small convolutional model with those feature baselines on the same
windows and sessions. The guides include preprocessing, held-out evaluation,
commands, and initial results.

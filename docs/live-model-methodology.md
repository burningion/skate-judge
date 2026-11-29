# Field validation for live trick detection

Keep the current attempt forest as the reference model. On the same historical
data, holding out whole skating outings more than doubled its measured false
events. Collecting more *minutes of identifiable background on different
outings* is the first priority. Landing judgment and trick naming need different
examples and separate scores.

## What changed when entire outings were held out

We replayed the same 11 continuous v8 recordings with the live 0.8 s hold,
0.5 score threshold and re-arm rule. The detector scored two-second windows
every 0.1 s. Each event could match one video-reviewed attempt. For the new
split we used the recording start date as a proxy for the outing. This keeps
`025/026` and `029/030` together and yields nine groups. Future recordings can
supply their actual outing IDs. [Historical grouping](../learning/splits/a7s-v8-outings.csv)

| Validation and training | Reviewed attempts found | False events | False events / evaluable background min | Events of unknown correctness |
| --- | ---: | ---: | ---: | ---: |
| Hold out one recording, current forest | 162/170 | 12 | 2.27 | 76 |
| Hold out one outing, current forest | 162/170 | 25 | 4.74 | 87 |
| Hold out one outing, double the weight of difficult background ranges | 162/170 | 23 | 4.36 | 87 |

The denominator includes the single held-out hand plant, which every variant
missed. Two additional attempt annotations failed the existing action-marker
checks. Background exposure is **5.27 minutes** in all three rows. The 245
reviewed ranges cover 13.52 minutes before requiring the full detector window
to fit inside a range. Only five outing groups contribute evaluable background.
The last column counts events outside the assessed attempts and background.
Their correctness requires video review.

The extra 13 false events came from `a7s-025/026`. When these adjacent
recordings could train each other's detector, they produced two false events
between them. Holding both out produced 15. The other ten came from `a7s-018`.
These counts measure sensitivity to the split. They cannot establish the rate
a rider would hear over an ordinary hour.

For the weighted forest, we scored each *training* outing with a detector that
had seen neither that outing nor the outer test outing. A confirmed background
range that triggered that detector received twice the usual total weight,
regardless of repeat triggers or overlapping windows. Class weight totals stayed
equal. The change removed three false events on `025/026` and added one on
`018`. Both models missed the same eight attempts. Two fewer events on this
exposure is too little evidence to replace the app model.

## A later recording through the frozen model

`a7s-031` was recorded on November 8, after the v8 training recordings. We
scored it with the saved model whose SHA-256 matches the source recorded in the
iPhone bundle. The field check used the existing policy and both decision
thresholds. We treated this as a retrospective check on existing video labels.

| Measure on a7s-031 | Result |
| --- | ---: |
| Labeled kickflips found | 14/14 |
| Makes called landed | 2/3 |
| Bails and falls called not landed | 11/11 |
| Background false events / evaluable background | 0 / 27.9 s |
| Duplicate / unclassified events | 0 / 0 |
| Median / 90th percentile delay from reviewed contact to required sample | 0.96 / 1.05 s |

The recording lasts 278.6 s. Its 22 background ranges contain 72.3 s before
window and grid checks. The Swift judge on the Mac also replayed the original
board binary with the app's model and returned the same 14 calls. Relative
timestamps have different origins because the live decoder waits for clock
anchors. After alignment on the board clock, every estimated contact agreed
within 0.02 ms between implementations. Agreement checks the implementation.
Measuring audible delay still requires a phone and board during skating.

## What to collect on the next six outings

Six outings is a proposed pilot budget. Choose four development outings and
reserve two future outings for a one-time check. Assign an outing ID before
recording and reuse it across file splits. Log stable rider and deck IDs, stance,
mount orientation and surface. Two v8 mobile recordings list `Flat ground`
in the rider field. Confirm identities before constructing rider-level folds.
Include a second rider if the intended audience extends beyond the current rider.

1. **Record one continuous ten-minute block of normal skating per outing.**
   Include pushing, rolling on rough ground, stepping off, picking up or setting
   down the board, and waiting as they occur. Keep the camera on rider and board
   through roll-away, with sync evidence near both ends. Select the block before
   viewing predictions. Use adjacent files with the same outing ID if storage
   requires it. Keep deliberate repetitions outside these natural blocks.
2. **Use additional development time for the missing examples.** The eligible
   v8 labels contain 21 made and 91 missed kickflips. All 19 ollies are makes.
   Prioritize landed kickflips across several days and record naturally occurring
   ollie misses. Capture the same tricks and outcomes on more than one surface.
   For background, 244 of 245 ranges have unspecified activity. Start with three
   confirmed false-trigger neighborhoods in existing review videos, at 13.66 s
   in `a7s-018/C0703.MP4`, 71.34 s in `a7s-025/C0741.MP4`, and 40.42 s in
   `a7s-026/C0742.MP4`. Watch each before assigning an activity.
3. **Establish ground truth before looking at detections.** Watch the ordinary
   blocks in a plain video player, muting the audio if it captured the model's
   chime. Mark every attempt,
   including quiet makes, and mark obscured intervals. Transfer the times in the
   review tool, set pop and first board-ground contact frame by frame, then judge
   rider control using the roll-away. Preserve ambiguous outcomes as unknown.
   Save continuous watched background ranges with their activity. App corrections
   and high-scoring events can prioritize a second development pass. They sample
   only events that the app noticed. [Video review controls](trick-review.md)
4. **Check label reliability.** Have a second reviewer independently mark one
   preselected continuous block per outing, including quiet periods. Compare
   missed events in each direction, make/bail/fall disagreements, and absolute
   contact-time differences. Adjudicate disagreements from the video before
   freezing the snapshot. Keep uncertain intervals and exclusions visible.

`capture/dataset.py status` now reports how many recordings contribute to
each trick/outcome and how many reviewed minutes contribute to each background
activity. Its JSON report retains those seconds by recording. The training
evaluator computes the smaller sensor-quality-checked background denominator.

## How to decide what improves

- **Attempt detection.** Compare paired models on identical held-out outings at
  fixed settings. Report detected/total attempts, false events per reviewed
  background minute, duplicates, unclassified events and unscored time. On the
  fully watched natural blocks, adjudicate every emitted event and every video
  attempt, including duplicates. Report event precision and false alerts per
  minute of actual skating using the watched, observable block duration. Report
  camera occlusions and live stream gaps alongside it. Use the spread across
  outings and, once enough accumulate, paired uncertainty intervals resampling
  whole outings. Overlapping 0.1 s windows share most of their samples.
- **Landing judgment.** The CNN currently trains on events selected by the
  offline suppression rule. Its input can shift when the live policy fires.
  The next paired experiment should train it on causal proposals from inner
  held-out outings. Keep the CNN, seeds, window and thresholds fixed, then
  compare make recall, false-landed calls and unknowns on the same outer live
  detections. On the v8 recording holdout, only 12 of 21 made kickflips were
  correctly called landed. Track this denominator even when the forest misses.
- **Trick naming.** The app emits an attempt and landing outcome. For a naming
  pilot, start with ollie, kickflip and an explicit other/unknown option.
  Normalize reviewed aliases such as `bs 180` and `backside 180` before splitting.
  Compare signed gyro features spanning the aerial phase to the contact-centered
  CNN. Score per-trick recall and wrong names per outing, including missed
  attempts. The earlier v7 naming head achieved 9.8% macro recall across 15
  labels. Groh et al. used seven skaters and evaluated naming on correctly
  detected events, a useful comparison for the conditional naming stage.
  [v7 naming experiment](trick-cnn.md) · [Groh et al., sections 2.1 and 2.6](https://www.mad.tf.fau.de/files/2017/06/2015-Groh-KDD_LSSA-ITC.pdf)
- **Real-time feedback.** Freeze the model hash, event policy and thresholds
  before opening the reserved outings. Choose an acceptable false-alert rate
  and delay with the rider up front. Compare the phone's live event log with a
  replay of the downloaded binary to locate losses in transport. Film the
  board contact and record the phone's audible cue on the same external clip
  for median and 90th percentile contact-to-sound delay. A model promoted for
  audio feedback should meet that budget as well as the attempt and landing
  targets on new outings. Use a rider-level holdout for cross-rider claims.

## Reproduce the checks

Run from the repository root with the learning scripts' declared dependencies.
Choose unused output paths. The frozen field check rejects training session IDs,
copies with the same sensor-file hash, and duplicate evaluation recordings.
An outing shared under different recordings still needs to be kept on one side
of the split by the operator.

```bash
python3 learning/live_attempt_experiment.py datasets/a7s-v8 \
  --outings learning/splits/a7s-v8-outings.csv --output .build/outing-comparison.json
python3 capture/dataset.py build --pattern a7s-031 --labeled-only \
  --output .build/a7s-031-reviewed
python3 learning/streaming_landing.py field-check .build/a7s-031-reviewed \
  --model .build/automatic-landing-v1/model.json --output .build/a7s-031-field-check.json
```

The outing report lists each fold's members, upweighted annotation IDs, missed
attempt IDs and false-event times. The field report includes individual predictions,
missed attempts, exclusions, valid-window counts, exposure and model/snapshot hashes.

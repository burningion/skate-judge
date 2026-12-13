# December landing classifier experiment

The v10 snapshot adds 47 video-reviewed kickflips across two December 3 recordings. Both recordings count as one outing. Of 11 makes, 35 bails and one fall, the live attempt detector found all 11 makes and 35 of the 36 unsuccessful attempts. For this comparison a bail or fall has the same target, `not_landed`.

The baseline is the seed-0 classifier bundled with the iOS app at the start of the experiment. The first update keeps its original training windows and adds reviewed examples matched to live detections. The second also regenerates the earlier training windows with the live event policy, using forests trained with the source outing held out. Both updates use the baseline CNN architecture, seed, epoch count, contact rule and 0.5 threshold.

Each comparison scores the same live detections. The November test trains the updates with December examples, and the December test trains them with November examples. For earlier outings, both updates train with November and December examples. The earlier baseline is the original saved fold CNN for each recording. Seven earlier outings each fit inside a single recording. The other two earlier outings span multiple recordings and their saved baseline folds include data from the same outing, so they are excluded from the historical test.

## Held-out results

Counts include missed detections in the denominator. Balanced recall gives makes and unsuccessful attempts equal weight.

| Held-out outings | Training | Correct makes | Correct bails/falls | Balanced recall |
|---|---|---:|---:|---:|
| November | Original | 2/3 | 11/11 | 83.3% |
| November | Added data | 3/3 | 10/11 | 95.5% |
| November | Added data and live windows | 3/3 | 10/11 | 95.5% |
| December | Original | 5/11 | 33/36 | 68.6% |
| December | Added data | 5/11 | 33/36 | 68.6% |
| December | Added data and live windows | 5/11 | 32/36 | 67.2% |
| Seven earlier outings | Original | 30/41 | 48/55 | 80.2% |
| Seven earlier outings | Added data | 28/41 | 47/55 | 76.9% |
| Seven earlier outings | Added data and live windows | 28/41 | 46/55 | 76.0% |

## Reproduction

From the repository root, with the dependencies declared in `learning/automatic_landing.py`, run the following command with an unused output path.

```bash
python3 -m learning.update_landing datasets/a7s-v10 .build/automatic-landing-v1 .build/landing-causal-v10
```

The run writes outing-level metrics to `comparison.json`. The saved `model.json` and `landing/` together form the candidate trained using live-selected windows from all training outings. The training script reloads the saved network and checks its scores against the in-memory candidate.

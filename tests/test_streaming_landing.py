"""The live event policy decides from past data only."""

import unittest

import numpy as np

from learning import attempts, landing, landing_cnn as cnn
from learning import streaming_landing as streaming
from test_attempts import clip_fixture


def grid(scores, skip=()):
    indices = np.array([i for i in range(len(scores)) if i not in skip])
    return indices * attempts.STEP_S + 1.0, indices, np.asarray(scores, dtype=float)[indices]


def samples(end_s=10.0, impact_s=4.2):
    t = np.arange(0, end_s + .0001, .005)
    result = np.column_stack([t, np.zeros((len(t), 2)), np.full(len(t), landing.G), np.zeros((len(t), 3))])
    result[np.abs(t - impact_s) < .006, 3] = 8 * landing.G
    return result


class StreamEventsTest(unittest.TestCase):
    def test_latency_uses_emissions_from_each_reported_trick_subset(self):
        clip = clip_fixture()
        clip["attempts"][1]["trick"] = "ollie"
        predictions = []
        for attempt, delay in zip(clip["attempts"], (.8, 1.6)):
            i = int(np.argmin(np.abs(clip["centers"] - attempt["contact_s"])))
            predictions.append(dict(index=i, time_s=float(clip["centers"][i]), score=.9,
                                    estimated_contact_s=attempt["contact_s"], emit_s=attempt["contact_s"] + delay,
                                    landed_score=.7, prediction="landed"))
        result = streaming.assess_replay(clip, predictions, ())
        summary = streaming._summary([clip], {clip["session_id"]: result})
        self.assertAlmostEqual(summary["latency_after_reviewed_contact_s"]["median"], 1.2)
        kickflip = summary["subsets"]["kickflip"]
        self.assertAlmostEqual(kickflip["latency_after_reviewed_contact_s"]["median"], .8)
        self.assertIsNone(kickflip["end_to_end_balanced_recall"])  # Just one outcome in this subset.
        report = streaming.markdown(dict(primary="live", policies={"live": summary}))
        self.assertIn("0.80 / 0.80 s", report)

    def test_strongest_window_within_hold_is_emitted_once(self):
        scores = np.zeros(60)
        scores[20:30] = [.6, .7, .9, .8, .95, .99, .6, .6, .6, .6]
        centers, indices, values = grid(scores)
        events = streaming.stream_events(centers, indices, values)
        self.assertEqual(len(events), 1)
        # Opened at 20; the hold keeps it open through window 28.
        self.assertEqual(events[0]["index"], 25)
        self.assertAlmostEqual(events[0]["decision_s"], centers[28] + attempts.HALF_S)
        early = streaming.stream_events(centers, indices, values, hold_s=.2)
        self.assertEqual(early[0]["index"], 22)

    def test_later_scores_cannot_change_an_earlier_decision(self):
        scores = np.zeros(80)
        scores[20:23] = .7
        centers, indices, values = grid(scores)
        first = streaming.stream_events(centers, indices, values)
        scores[29:] = .99  # Arrives after the candidate closed at window 28.
        later = streaming.stream_events(*grid(scores))
        self.assertEqual(first[0], later[0])
        self.assertEqual(first[0]["index"], 20)  # Earliest wins a tie.

    def test_refractory_blocks_then_releases(self):
        scores = np.zeros(80)
        scores[20] = .9
        scores[27] = .9   # 0.7 s after the event: suppressed.
        scores[40] = .8   # 2.0 s after: a new event.
        events = streaming.stream_events(*grid(scores))
        self.assertEqual([e["index"] for e in events], [20, 40])

    def test_sustained_motion_is_one_event_until_the_score_drops(self):
        scores = np.zeros(120)
        scores[20:70] = .9
        scores[71:75] = .9  # One window below threshold re-arms the detector.
        events = streaming.stream_events(*grid(scores))
        self.assertEqual([e["index"] for e in events], [20, 71])

    def test_unscored_gap_and_end_of_recording_close_a_candidate(self):
        scores = np.zeros(40)
        scores[20:24] = [.6, .7, .8, .99]
        centers, indices, values = grid(scores, skip={22, 23})
        events = streaming.stream_events(centers, indices, values)
        self.assertEqual(events[0]["index"], 21)
        self.assertAlmostEqual(events[0]["decision_s"], centers[21] + attempts.STEP_S + attempts.HALF_S)
        scores = np.zeros(22)
        scores[21] = .9
        centers, indices, values = grid(scores)
        events = streaming.stream_events(centers, indices, values)
        self.assertAlmostEqual(events[0]["decision_s"], centers[21] + attempts.STEP_S + attempts.HALF_S)

    def test_rejects_mismatched_or_nonfinite_scores(self):
        with self.assertRaises(ValueError):
            streaming.stream_events([1.0, 1.1], [0, 1], [.1])
        with self.assertRaises(ValueError):
            streaming.stream_events([1.0], [0], [np.nan])


class CausalInputsTest(unittest.TestCase):
    event = dict(index=0, time_s=4.0, window_start_s=3.0, window_end_s=5.0, score=.9, decision_s=5.0)

    def test_input_ignores_everything_after_emission(self):
        data = samples()
        rows, tensors = streaming.causal_inputs(data, [self.event])
        self.assertAlmostEqual(rows[0]["estimated_contact_s"], 4.2, places=2)
        # Contact + 1.0 s is later than the detector's own decision here.
        self.assertAlmostEqual(rows[0]["emit_s"], 5.2, places=2)
        changed = data.copy()
        changed[data[:, 0] > rows[0]["emit_s"], 1:] = 123.0
        other_rows, other = streaming.causal_inputs(changed, [self.event])
        self.assertEqual(rows, other_rows)
        np.testing.assert_array_equal(tensors, other)
        self.assertEqual(tensors.shape, (1, 6, cnn.N_SAMPLES))

    def test_emission_waits_for_the_decision_when_contact_is_early(self):
        rows, _ = streaming.causal_inputs(samples(impact_s=3.2), [self.event])
        self.assertAlmostEqual(rows[0]["emit_s"], 5.0, places=2)

    def test_recording_that_stops_early_is_unknown(self):
        rows, tensors = streaming.causal_inputs(samples(end_s=5.1), [self.event])
        self.assertIsNone(rows[0]["input_index"])
        self.assertIn("recording ended", rows[0]["unknown_reason"])
        self.assertEqual(len(tensors), 0)
        rows, _ = streaming.causal_inputs(samples(end_s=4.5), [self.event])
        self.assertIn("recording ended before the event decision", rows[0]["unknown_reason"])

    def test_weak_impact_is_unknown(self):
        data = samples()
        data[:, 3] = landing.G
        rows, _ = streaming.causal_inputs(data, [self.event])
        self.assertIn("3g", rows[0]["unknown_reason"])


if __name__ == "__main__":
    unittest.main()

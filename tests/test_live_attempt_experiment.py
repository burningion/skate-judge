"""Split integrity for the outing-level live forest comparison."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from learning import live_attempt_experiment as experiment
from test_attempts import clip_fixture


class OutingExperimentTests(unittest.TestCase):
    def test_requires_an_exact_partition_and_distinct_raw_files(self):
        clips = [dict(session_id=s, source_sha256={"samples.csv": s}) for s in ("a", "b", "c", "d")]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "outings.csv"
            lines = "session_id,outing_id\na,1\nb,1\nc,2\nd,3\n"
            path.write_text(lines)
            self.assertEqual(experiment.read_outings(path, clips)["1"], {"a", "b"})
            for bad in (lines + "a,2\n", lines.replace("d,3\n", ""), lines.replace("d,3", "e,3"),
                        lines.replace("d,3", "d,2"), lines.replace("d,3", "d,")):
                path.write_text(bad)
                with self.assertRaises(ValueError):
                    experiment.read_outings(path, clips)
            path.write_text(lines)
            clips[-1]["source_sha256"] = clips[0]["source_sha256"]
            with self.assertRaisesRegex(ValueError, "duplicate continuous"):
                experiment.read_outings(path, clips)

    def test_only_inner_out_of_outing_reviewed_false_events_supply_weight(self):
        groups = {"outer": {"a", "b"}, "second": {"c", "d"}, "third": {"e"}}
        factory = Mock()
        factory.clips = [clip_fixture(s) for s in "abcde"]
        factory.get.side_effect = frozenset
        evaluated = {}

        def assess(clip, excluded):
            session = clip["session_id"]
            evaluated[session] = excluded
            return {}, [dict(assessment=kind, example_id=f"{session}/{kind}") for kind in
                        ("reviewed_background", "unclassified", "duplicate_attempt", "matched_attempt")], []

        with patch.object(experiment, "assess", side_effect=assess):
            hard = experiment.mine_background(factory, groups, "outer")
        self.assertEqual(evaluated, {"c": set("abcd"), "d": set("abcd"), "e": set("abe")})
        self.assertEqual(hard, {f"{s}/reviewed_background" for s in "cde"})


if __name__ == "__main__":
    unittest.main()

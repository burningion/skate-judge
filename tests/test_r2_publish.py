import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

try:
    from botocore.exceptions import ClientError
    from learning import publish_r2
    from learning import r2_store
except ModuleNotFoundError as error:
    if error.name not in ("boto3", "botocore", "lancedb"):
        raise
    raise unittest.SkipTest("requires the optional R2 publication dependencies")


class R2PublicationTests(unittest.TestCase):
    def test_reader_selects_newest_completed_release_and_uses_profile_credentials(self):
        old, new = "a" * 64, "b" * 64
        session, client = Mock(), Mock()
        creds = session.get_credentials.return_value.get_frozen_credentials.return_value
        creds.access_key, creds.secret_key, creds.token = "test-id", "test-secret", None
        client.meta.endpoint_url = "https://example.r2.cloudflarestorage.com"
        client.get_paginator.return_value.paginate.return_value = [
            {"Contents": [{"Key": f"set/releases/{old}/manifest.json", "LastModified": 1}]},
            {"Contents": [{"Key": f"set/releases/{new}/manifest.json", "LastModified": 2},
                          {"Key": f"set/releases/{'c' * 64}/retrieval.lancedb/data", "LastModified": 3}]}]
        store = r2_store.R2Store(session, client, "bucket", "set/")
        with patch.object(r2_store.lancedb, "connect") as connect:
            for requested, expected in [(None, new), (old, old)]:
                client.get_object.return_value = {"Body": io.BytesIO(json.dumps(
                    dict(format=1, release=expected)).encode())}
                self.assertEqual(store.open_release(requested), (connect.return_value, expected))
                client.get_object.assert_called_with(Bucket="bucket", Key=f"set/releases/{expected}/manifest.json")
                self.assertEqual(connect.call_args.args, (f"s3://bucket/set/releases/{expected}/retrieval.lancedb",))
                self.assertEqual(connect.call_args.kwargs["storage_options"]["aws_access_key_id"], "test-id")
            client.get_paginator.assert_called_once_with("list_objects_v2")
            client.get_object.return_value = {"Body": io.BytesIO(json.dumps(dict(format=1, release=old)).encode())}
            with self.assertRaisesRegex(ValueError, "invalid R2 release manifest"):
                store.open_release(new)

    def test_playback_signs_only_a_clip_get_for_fifteen_minutes(self):
        client = Mock()
        store = r2_store.R2Store(Mock(), client, "bucket", "set/")
        with self.assertRaisesRegex(ValueError, "invalid published clip key"):
            store.playback_url("releases/manifest.json")
        key = f"clips/{'a' * 64}.mp4"
        self.assertEqual(store.playback_url(key), client.generate_presigned_url.return_value)
        client.generate_presigned_url.assert_called_once_with(
            "get_object", Params={"Bucket": "bucket", "Key": "set/" + key}, ExpiresIn=900)

    def test_inventory_requires_every_link_and_matches_the_exported_bytes(self):
        import lancedb
        from learning import retrieval

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = root / "a7s-v1"
            snapshot.mkdir()
            item = dict(example_id="s/1", session_id="s", sample_count=2, eligible=True, outcome_training=True,
                        label=dict(trick="ollie", outcome="make", start_s=0, end_s=1))
            (snapshot / "manifest.jsonl").write_text(json.dumps(item))
            (snapshot / "report.json").write_text(json.dumps(dict(unique_labels=1, created_utc="2026-01-01T00:00:00Z")))
            (snapshot / "README.txt").write_text("dataset")
            (snapshot / "samples.csv").write_text("example_id,relative_s,t_s,ax,ay,az,gx,gy,gz\n"
                                                  "s/1,0,0,0,0,9,0,0,0\ns/1,0.01,0.01,0,0,9,1,0,0\n")
            db = lancedb.connect(root / "retrieval.lancedb")
            retrieval.import_snapshot(db, snapshot)
            db.create_table(retrieval.CLIP_TABLE, schema=retrieval.CLIP_SCHEMA)
            with self.assertRaisesRegex(ValueError, "1 missing"):
                publish_r2.inventory(root)
            digest = hashlib.sha256(b"video").hexdigest()
            key = f"clips/{digest}.mp4"
            clip = root / "retrieval-media" / key
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"video")
            retrieval.save_clips(db, [dict(snapshot=snapshot.name, example_id="s/1", object_key=key,
                                           sha256=digest, size_bytes=5)])
            assets, summaries, clips = publish_r2.inventory(root)
            self.assertEqual((summaries, clips), ({"a7s-v1": {"labels": 1, "eligible": 1}}, 1))
            self.assertIn(key, [a.name for a in assets])
            self.assertTrue(any(a.name.startswith("retrieval.lancedb/") for a in assets))
            clip.write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "differs from the catalog"):
                publish_r2.inventory(root)

    def test_put_is_conditional_and_checks_remote_bytes(self):
        data = b"clip"
        md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
        sha = hashlib.sha256(data).hexdigest()
        missing = ClientError({"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
        head = dict(ContentLength=len(data), ETag=f'"{md5}"')
        client = Mock()
        client.head_object.side_effect = [missing, head, head]
        for _ in range(2):
            publish_r2.ensure_object(client, "bucket", "clips/example.mp4", io.BytesIO(data), len(data), sha, md5)
        client.put_object.assert_called_once()
        kwargs = client.put_object.call_args.kwargs
        self.assertEqual(kwargs["IfNoneMatch"], "*")
        self.assertEqual(kwargs["Metadata"]["sha256"], sha)
        self.assertEqual(kwargs["ContentType"], "video/mp4")
        client.head_object.side_effect = [dict(ContentLength=len(data), ETag='"wrong"')]
        with self.assertRaisesRegex(ValueError, "differs"):
            publish_r2.ensure_object(client, "bucket", "clips/example.mp4", io.BytesIO(data), len(data), sha, md5)
        self.assertEqual(client.put_object.call_count, 1)

    def test_racing_put_verifies_winner_and_forbidden_is_not_absence(self):
        def failure(status):
            return ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, "S3")
        client = Mock()
        md5 = hashlib.md5(b"x", usedforsecurity=False).hexdigest()
        client.head_object.side_effect = [failure(404), dict(ContentLength=1, ETag=md5)]
        client.put_object.side_effect = failure(412)
        publish_r2.ensure_object(client, "bucket", "key", io.BytesIO(b"x"), 1, "sha", md5)
        client.reset_mock()
        client.head_object.side_effect = failure(403)
        with self.assertRaises(ClientError):
            publish_r2.ensure_object(client, "bucket", "key", io.BytesIO(b"x"), 1, "sha", md5)
        client.put_object.assert_not_called()

    def test_release_is_repeatable_and_keeps_clip_keys_stable(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "data"
            path.write_bytes(b"data")
            assets = [publish_r2.Asset.read(path, name) for name in ("clips/hash.mp4", "retrieval.lancedb/t.lance/file")]
            one, body = publish_r2.release(assets, {}, 1)
            self.assertEqual(json.loads(body), one)
            self.assertEqual(publish_r2.release(assets, {}, 1), (one, body))
            self.assertEqual(one["files"][0]["key"], "clips/hash.mp4")
            self.assertEqual(one["files"][1]["key"], f"releases/{one['release']}/retrieval.lancedb/t.lance/file")
            path.write_bytes(b"revision")
            assets[1] = publish_r2.Asset.read(path, assets[1].name)
            two, _ = publish_r2.release(assets, {}, 1)
            self.assertNotEqual(one["release"], two["release"])

"""s3.py: the links the hub signs for the bucket (AWS Signature Version 4, query string)."""
import datetime
import os
import sys
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import s3                                     # noqa: E402

T = datetime.datetime(2013, 5, 24, tzinfo=datetime.timezone.utc)


class Presign(unittest.TestCase):
    def test_aws_s_own_example(self):
        """AWS's documented presigned GET (Authenticating Requests: Using Query Parameters), byte for byte."""
        b = s3.Bucket("https://s3.amazonaws.com", "us-east-1", "examplebucket", "AKIAIOSFODNN7EXAMPLE",
                      "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", path_style=False)
        self.assertEqual(b.presign("GET", "test.txt", 86400, now=T),
                         "https://examplebucket.s3.amazonaws.com/test.txt?X-Amz-Algorithm=AWS4-HMAC-SHA256"
                         "&X-Amz-Credential=AKIAIOSFODNN7EXAMPLE%2F20130524%2Fus-east-1%2Fs3%2Faws4_request"
                         "&X-Amz-Date=20130524T000000Z&X-Amz-Expires=86400&X-Amz-SignedHeaders=host"
                         "&X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404")

    def test_ovh_path_style(self):
        """As OVH is reached (path style, as Longhorn's backups): botocore 1.x gave the same signatures
        for these two links when this was written."""
        b = s3.Bucket("https://s3.de.io.cloud.ovh.net", "de", "team-bucket", "AK", "SK", "teamdash/")
        key = "teamdash/team-1/watkins-glen-boot/2026-12-23/123456-1798018180-abcdef12.ibt.gz"
        t = datetime.datetime(2026, 12, 23, 13, 32, 3, tzinfo=datetime.timezone.utc)
        put = b.presign("PUT", key, 1800, now=t)
        self.assertTrue(put.startswith("https://s3.de.io.cloud.ovh.net/team-bucket/teamdash/team-1/"))
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(put).query))
        self.assertEqual((q["X-Amz-Credential"], q["X-Amz-Expires"]), ("AK/20261223/de/s3/aws4_request", "1800"))
        self.assertEqual(q["X-Amz-Signature"], "9cf0fa0c7d07183012d7e6460d68e6c68f85f06b5d175bed62edac999fa54d2c")
        get = b.presign("GET", key, 300, query={"response-content-disposition": 'attachment; filename="a b.ibt.gz"'}, now=t)
        self.assertIn("response-content-disposition=attachment%3B%20filename%3D%22a%20b.ibt.gz%22", get)
        self.assertTrue(get.endswith("X-Amz-Signature=0b53bd5d56bf1b1d209d7ee8e9c3a999b670627e73270feea79211703dec9bf4"))

    def test_expiry_within_sigv4_s_week(self):
        b = s3.Bucket("https://s3.de.io.cloud.ovh.net", "de", "b", "AK", "SK")
        self.assertIn("X-Amz-Expires=604800&", b.presign("GET", "k", 10 ** 9, now=T))


class FromEnv(unittest.TestCase):
    ENV = {"TEAMDASH_S3_ENDPOINT": "https://s3.de.io.cloud.ovh.net", "TEAMDASH_S3_REGION": "de",
           "TEAMDASH_S3_BUCKET": "team-bucket", "TEAMDASH_S3_ACCESS_KEY": "AK", "TEAMDASH_S3_SECRET_KEY": "SK",
           "TEAMDASH_S3_PREFIX": "/teamdash"}

    def test_the_bucket_from_the_secret(self):
        b = s3.Bucket.from_env(self.ENV)
        self.assertEqual((b.netloc, b.region, b.bucket, b.prefix), ("s3.de.io.cloud.ovh.net", "de", "team-bucket", "teamdash/"))

    def test_none_without_it(self):
        self.assertIsNone(s3.Bucket.from_env({}))
        self.assertIsNone(s3.Bucket.from_env({**self.ENV, "TEAMDASH_S3_SECRET_KEY": ""}))

    def test_a_wrong_endpoint(self):
        with self.assertRaises(ValueError):
            s3.Bucket.from_env({**self.ENV, "TEAMDASH_S3_ENDPOINT": "s3.de.io.cloud.ovh.net"})


if __name__ == "__main__":
    unittest.main()

"""Links the hub signs for the team's S3 bucket (AWS Signature Version 4, in the query string).

The agents upload their .ibt files straight to the bucket with a link the hub signs, and a browser
downloads one the same way: the bucket's key stays on the hub, and the hub itself never talks to
the bucket (on the cluster it has no way out to it). Signing is local arithmetic. Standard library only.

The bucket comes from the environment (the k8s Secret teamdash-s3):

    TEAMDASH_S3_ENDPOINT    https://s3.de.io.cloud.ovh.net      (OVHcloud: https://s3.<region>.io.cloud.ovh.net)
    TEAMDASH_S3_REGION      de
    TEAMDASH_S3_BUCKET      streetman-lab
    TEAMDASH_S3_PREFIX      teamdash/                           (optional: where in the bucket)
    TEAMDASH_S3_ACCESS_KEY, TEAMDASH_S3_SECRET_KEY              (an S3 user that reaches only the prefix)
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import os
import urllib.parse

ENV = ("TEAMDASH_S3_ENDPOINT", "TEAMDASH_S3_REGION", "TEAMDASH_S3_BUCKET", "TEAMDASH_S3_ACCESS_KEY",
       "TEAMDASH_S3_SECRET_KEY")
MAX_EXPIRES = 7 * 86400          # SigV4's limit


def _q(s, safe="-_.~"):
    """URI-encode as SigV4 wants it: everything but A-Z a-z 0-9 - _ . ~ (and / in a path)."""
    return urllib.parse.quote(s, safe=safe)


def _hmac(key, msg):
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


class Bucket:
    """One bucket at an S3 endpoint. path_style: https://<endpoint>/<bucket>/<key> (as Longhorn
    reaches OVH's), else https://<bucket>.<endpoint>/<key>."""

    def __init__(self, endpoint, region, bucket, access_key, secret_key, prefix="", path_style=True):
        u = urllib.parse.urlsplit(endpoint)
        if u.scheme not in ("https", "http") or not u.hostname or u.path not in ("", "/"):
            raise ValueError("endpoint: https://<host>, e.g. https://s3.de.io.cloud.ovh.net")
        if not region or not bucket or not access_key or not secret_key:
            raise ValueError("region, bucket and both keys are needed")
        self.scheme, self.netloc = u.scheme, u.netloc
        self.region, self.bucket = region, bucket
        self.access_key, self.secret_key = access_key, secret_key
        self.prefix = prefix.strip("/") + "/" if prefix and prefix.strip("/") else ""
        self.path_style = path_style

    @classmethod
    def from_env(cls, env=None):
        """The bucket the environment names, or None when it names none (the hub then has no bucket)."""
        env = os.environ if env is None else env
        if not all(env.get(k) for k in ENV):
            return None
        return cls(env["TEAMDASH_S3_ENDPOINT"], env["TEAMDASH_S3_REGION"], env["TEAMDASH_S3_BUCKET"],
                   env["TEAMDASH_S3_ACCESS_KEY"], env["TEAMDASH_S3_SECRET_KEY"], env.get("TEAMDASH_S3_PREFIX", ""))

    def presign(self, method, key, expires=900, query=None, now=None):
        """A link that does `method` on `key` for `expires` seconds, signed for the host alone
        (the body is UNSIGNED-PAYLOAD). query: more parameters, e.g. response-content-disposition."""
        expires = max(1, min(int(expires), MAX_EXPIRES))
        t = now or datetime.datetime.now(datetime.timezone.utc)
        amz_date = t.strftime("%Y%m%dT%H%M%SZ")
        day = amz_date[:8]
        scope = f"{day}/{self.region}/s3/aws4_request"
        host = self.netloc if self.path_style else f"{self.bucket}.{self.netloc}"
        uri = _q((f"/{self.bucket}/" if self.path_style else "/") + key, safe="/-_.~")
        params = {"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f"{self.access_key}/{scope}",
                  "X-Amz-Date": amz_date, "X-Amz-Expires": str(expires), "X-Amz-SignedHeaders": "host",
                  **(query or {})}
        cq = "&".join(f"{k}={v}" for k, v in sorted((_q(k), _q(v)) for k, v in params.items()))
        canonical = "\n".join((method, uri, cq, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"))
        to_sign = "\n".join(("AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode("utf-8")).hexdigest()))
        k = _hmac(("AWS4" + self.secret_key).encode("utf-8"), day)
        for part in (self.region, "s3", "aws4_request"):
            k = _hmac(k, part)
        sig = hmac.new(k, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{self.scheme}://{host}{uri}?{cq}&X-Amz-Signature={sig}"

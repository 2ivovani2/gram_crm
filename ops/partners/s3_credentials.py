"""Build mounted S3Proxy properties in memory; never print credential material."""
import re

S3PROXY_IMAGE = "docker.io/andrewgaul/s3proxy@sha256:c23f0c0b8231038ca333028c18ddcea3914d750459a27f072d178f45936af4ec"
NGINX_IMAGE = "docker.io/library/nginx:1.30.4-alpine@sha256:97d490c12ba55b4946b01546d1c3ed324e8d41ab1c9fcb2a616aa470620e5b46"
ROLES = {"media": "gramly-partners", "backup": "partners-backup-write", "restore": "partners-backup-read", "staging": "gramly-partners-staging"}


def properties(upstream_identity: str, upstream_credential: str, credentials: dict[str, tuple[str, str]],
               *, endpoint: str = "https://ewr1.vultrobjects.com", region: str = "us") -> dict[str, str]:
    if set(credentials) != set(ROLES):
        raise ValueError("Configure exactly media, backup, restore and staging identities")
    values = [upstream_identity, upstream_credential, *(value for pair in credentials.values() for value in pair)]
    if any(not re.fullmatch(r"[A-Za-z0-9_+/=-]{16,256}", value) for value in values):
        raise ValueError("Credentials must be nonempty single-line S3 credentials")
    identities = [pair[0] for pair in credentials.values()]
    secrets = [pair[1] for pair in credentials.values()]
    if len(set(identities + [upstream_identity])) != len(ROLES) + 1 or len(set(secrets + [upstream_credential])) != len(ROLES) + 1:
        raise ValueError("Each downstream identity and secret must be independent of its peers and upstream")
    if any(char in endpoint + region for char in "\r\n\\"):
        raise ValueError("Endpoint and region must be single-line properties")
    result = {}
    for role, bucket in ROLES.items():
        identity, credential = credentials[role]
        lines = [
            "s3proxy.endpoint=http://127.0.0.1:8080", "s3proxy.authorization=aws-v4",
            f"s3proxy.identity={identity}", f"s3proxy.credential={credential}",
            "s3proxy.jetty.max-threads=32", "s3proxy.v4-max-non-chunked-request-size=33554432",
            "s3proxy.max-single-part-object-size=33554432", "s3proxy.ignore-unknown-headers=false",
            f"s3proxy.bucket-locator.1={bucket}", "jclouds.provider=aws-s3",
            f"jclouds.endpoint={endpoint}", f"jclouds.region={region}",
            f"jclouds.identity={upstream_identity}", f"jclouds.credential={upstream_credential}",
        ]
        if role in {"backup", "restore"}:
            lines.append(f"s3proxy.alias-blobstore.{bucket}=gramly-partners-backups")
        if role == "restore":
            lines.append("s3proxy.read-only-blobstore=true")
        result[f"{role}.properties"] = "\n".join(lines) + "\n"
    return result

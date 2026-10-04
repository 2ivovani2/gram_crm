"""Exercise the restricted CI API without credentials or starting containers."""
from __future__ import annotations

import argparse
import io
import json
import tarfile
import urllib.error
import urllib.request
from urllib.parse import urlsplit


def probe(base: str) -> dict:
    parsed = urlsplit(base)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "172.17.0.1"}
            or parsed.port not in {18377, 2377} or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("Explicit isolated CI build proxy required")

    def request(method: str, path: str, data: bytes | None = None) -> tuple[int, bytes]:
        headers = {}
        if data is not None:
            headers["Content-Type"] = (
                "application/x-tar" if path.startswith("/v1.47/build?") else "application/json"
            )
        req = urllib.request.Request(base + path, method=method, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    status, _ = request("HEAD", "/_ping")
    assert status == 200, status
    status, body = request("GET", "/v1.47/version")
    assert status == 200 and json.loads(body)["ApiVersion"], status
    denied = {}
    for method, path in (
        ("GET", "/containers/json"), ("POST", "/v1.47/containers/create"),
        ("POST", "/containers/synthetic/exec"), ("POST", "/exec/synthetic/start"),
        ("POST", "/volumes/create"), ("POST", "/images/create"),
        ("GET", "/images/json"), ("POST", "/session"),
        ("POST", "/version"), ("GET", "/build"),
    ):
        # An empty object cannot create a container even if a broken proxy
        # forwards it. The check must reject it before touching the daemon.
        status, _ = request(method, path, b"{}" if method == "POST" else None)
        assert status in {403, 405}, (method, path, status)
        denied[method + " " + path] = status

    context = io.BytesIO()
    with tarfile.open(fileobj=context, mode="w") as archive:
        for name, content in (("Dockerfile", b"FROM scratch\nCOPY marker /marker\n"),
                              ("marker", b"isolated-build-proxy-probe\n")):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    # The ordinary context must still build. These caller flags would select
    # BuildKit, fetch a remote context, tag an image and change networking if
    # forwarded. The proxy reconstructs its own query and drops all of them.
    path = ("/v1.47/build?dockerfile=Dockerfile&version=2&networkmode=host"
            "&remote=http%3A%2F%2F127.0.0.1%3A1%2Fforbidden"
            "&t=gramly-proxy-forbidden%3Aprobe&%74=gramly-proxy-forbidden%3Aprobe"
            "&extrahosts=%5B%22forbidden%3A127.0.0.1%22%5D")
    status, body = request("POST", path, context.getvalue())
    messages = [json.loads(line) for line in body.splitlines() if line]
    assert status == 200 and not any("error" in msg for msg in messages), (status, messages)
    assert any("Successfully built" in msg.get("stream", "") for msg in messages), messages
    return {"passed": True, "denied": denied, "classic_build_with_untrusted_query": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    args = parser.parse_args()
    print(json.dumps(probe(args.url)))

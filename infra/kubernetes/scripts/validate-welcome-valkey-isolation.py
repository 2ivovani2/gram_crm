"""Reject a runtime URL that shares the other contour's Redis logical DB."""
from __future__ import annotations

import base64
import json
import os
import sys
from urllib.parse import parse_qs, unquote, urlsplit


def redis_identity(url: str) -> tuple[str, int, int]:
    parsed = urlsplit(url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise ValueError("WELCOME_VALKEY_URL must be a Redis TCP URL")
    # redis-py gives the query argument precedence over the URL path.
    query = parse_qs(parsed.query)
    database = int(query.get("db", [unquote(parsed.path).lstrip("/") or "0"])[0])
    if database < 0:
        raise ValueError("Redis database must be nonnegative")
    port = parsed.port or int(unquote(query.get("port", ["6379"])[0]))
    if not 1 <= port <= 65535:
        raise ValueError("Redis port must be a valid TCP port")
    return unquote(parsed.hostname).lower().rstrip("."), port, database


def validate(candidate: str, peer_secret: str, environment: str | None = None) -> None:
    candidate_identity = redis_identity(candidate)
    if environment is not None:
        # Fixed contour indexes also prevent simultaneous read/check/write
        # races and DNS aliases from assigning the same logical DB to both.
        expected_database = {"staging": 2, "production": 1}[environment]
        if candidate_identity[2] != expected_database:
            raise ValueError("Welcome reserves Valkey DB1 for production and DB2 for staging")
    if not peer_secret.strip():
        return  # The other contour has not been provisioned yet.
    peer_data = json.loads(peer_secret).get("data", {})
    peer_url = base64.b64decode(peer_data["WELCOME_VALKEY_URL"], validate=True).decode()
    peer_identity = redis_identity(peer_url)
    if environment is not None and peer_identity[2] != {"staging": 1, "production": 2}[environment]:
        raise ValueError("Existing peer must use its assigned Valkey contour database")
    if candidate_identity == peer_identity:
        raise ValueError("Staging and production must use separate Valkey logical databases")


if __name__ == "__main__":
    try:
        validate(os.environ["WELCOME_VALKEY_URL"], sys.stdin.read(), sys.argv[1])
    except (KeyError, ValueError, UnicodeError):
        # Never echo a URL, JSON document or exception containing credentials.
        sys.exit("Cannot verify separate staging/production Valkey databases; no resources changed.")

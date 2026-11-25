"""Independent webhook counters and latency partitioning without provider/DB I/O."""
from collections.abc import Awaitable, Callable
from typing import cast

import pytest
from fastapi import Request
from prometheus_client import REGISTRY
from starlette.responses import Response

from gramly_partners import main, metrics
from gramly_partners.config import Settings

Dispatch = Callable[[Request, Callable[[Request], Awaitable[Response]]], Awaitable[Response]]


@pytest.fixture
def dispatch(monkeypatch: pytest.MonkeyPatch) -> Dispatch:
    # The session factory is unused: only invoke the middleware with a mock next hop.
    monkeypatch.setattr(main, "build_session_factory", lambda _settings: None)
    app = main.create_app(Settings())
    callback = next(item.kwargs["dispatch"] for item in app.user_middleware
                    if getattr(item.kwargs.get("dispatch"), "__name__", None) == "correlate")
    return cast(Dispatch, callback)


def request(path: str) -> Request:
    return Request({"type": "http", "method": "POST", "path": path, "headers": [],
                    "query_string": b"", "scheme": "https", "server": ("test.invalid", 443)})


def sample(name: str, kind: str, status: str, **extra: str) -> float:
    value = REGISTRY.get_sample_value(name, {"kind": kind, "status": status, **extra})
    return float(value) if value is not None else 0.0


def before(kind: str, status: str) -> dict[str, float]:
    return {suffix: sample(name, kind, status) for suffix, name in {
        "requests": "partners_webhook_requests_total", "count": "partners_webhook_duration_seconds_count",
        "sum": "partners_webhook_duration_seconds_sum",
    }.items()}


def assert_one(kind: str, status: str, prior: dict[str, float]) -> None:
    assert sample("partners_webhook_requests_total", kind, status) == prior["requests"] + 1
    assert sample("partners_webhook_duration_seconds_count", kind, status) == prior["count"] + 1
    assert sample("partners_webhook_duration_seconds_sum", kind, status) == pytest.approx(prior["sum"] + .125)


def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    values = iter([10.0, 10.125])
    monkeypatch.setattr(main, "perf_counter", lambda: next(values))


@pytest.mark.parametrize(("path", "kind"), [
    ("/webhooks/owner", "owner"), ("/webhooks/interfaces/654321", "owner"), ("/webhooks/clients/8675309", "client"),
    ("/webhooks/payments/crypto", "crypto"),
])
@pytest.mark.parametrize("code", [200, 403, 503])
async def test_every_webhook_response_has_independent_matching_counter(
    dispatch: Dispatch, monkeypatch: pytest.MonkeyPatch, path: str, kind: str, code: int,
) -> None:
    clock(monkeypatch)
    previous = before(kind, str(code))
    async def respond(_request: Request) -> Response:
        return Response(status_code=code)
    response = await dispatch(request(path), respond)
    assert response.status_code == code
    assert response.headers["X-Request-ID"]
    assert_one(kind, str(code), previous)
    # A bot identifier in a client path never becomes a metric label.
    for family in [metrics.WEBHOOK_REQUESTS, main.WEBHOOK_DURATION]:
        for group in family.collect():
            for row in group.samples:
                assert set(row.labels) <= {"kind", "status", "le"}
                assert "8675309" not in row.labels.values()


async def test_existing_caught_failure_still_returns503_and_counts_error(
    dispatch: Dispatch, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    clock(monkeypatch)
    previous = before("owner", "503")
    async def fail(_request: Request) -> Response:
        raise RuntimeError("private request payload")
    response = await dispatch(request("/webhooks/owner"), fail)
    assert response.status_code == 503
    assert "private request payload" not in caplog.text
    assert_one("owner", "503", previous)


async def test_unexpected_propagated_failure_is_finalized_as500_without_swallowing(
    dispatch: Dispatch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock(monkeypatch)
    previous = before("owner", "500")
    failure = RuntimeError("response finalization failed")
    class BrokenResponse:
        status_code = 200
        @property
        def headers(self) -> dict[str, str]:
            raise failure
    async def respond(_request: Request) -> Response:
        return cast(Response, BrokenResponse())
    with pytest.raises(RuntimeError) as caught:
        await dispatch(request("/webhooks/owner"), respond)
    assert caught.value is failure
    assert_one("owner", "500", previous)


@pytest.mark.parametrize("code", [99, 600])
async def test_status_labels_are_bounded(
    dispatch: Dispatch, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    clock(monkeypatch)
    previous = before("owner", "other")
    async def respond(_request: Request) -> Response:
        return Response(status_code=code)
    response = await dispatch(request("/webhooks/owner"), respond)
    assert response.status_code == code
    assert_one("owner", "other", previous)


async def test_non_webhook_response_does_not_create_latency_or_request_samples(
    dispatch: Dispatch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden_clock() -> float:
        raise AssertionError("Non-webhook request must not start the webhook timer")
    monkeypatch.setattr(main, "perf_counter", forbidden_clock)
    before_counter = list(metrics.WEBHOOK_REQUESTS.collect())
    before_histogram = list(main.WEBHOOK_DURATION.collect())
    async def respond(_request: Request) -> Response:
        return Response(status_code=200)
    assert (await dispatch(request("/app/cabinet"), respond)).status_code == 200
    assert list(metrics.WEBHOOK_REQUESTS.collect()) == before_counter
    assert list(main.WEBHOOK_DURATION.collect()) == before_histogram

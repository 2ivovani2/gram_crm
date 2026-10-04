from collections import Counter
from typing import Any

import httpx
import pytest

from ops.welcome.chain_load_test import admit_webhook


@pytest.mark.asyncio
@pytest.mark.parametrize("responses,expected,counts", [
    ([503, 503, 200], True, {"503": 2, "200": 1}),
    ([503, 503, 503, 503], False, {"503": 4}),
    ([403], False, {"403": 1}),
])
async def test_admission_retries_identical_update_and_records_failure(
    responses: list[int], expected: bool, counts: dict[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[bytes] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.content)
        return httpx.Response(responses[len(requests) - 1])

    async def no_wait(_seconds: float) -> None:
        pass

    monkeypatch.setattr("ops.welcome.chain_load_test.asyncio.sleep", no_wait)
    payload: dict[str, Any] = {"update_id": 123, "message": {"text": "/start"}}
    statuses: Counter[str] = Counter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://isolated") as client:
        assert await admit_webhook(client, "/webhook/", {"X-Test": "isolated"}, payload, statuses) is expected
    assert dict(statuses) == counts
    assert len(requests) == len(responses)
    assert all(request == requests[0] for request in requests)


@pytest.mark.asyncio
async def test_transport_failure_is_bounded_and_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Isolated failure", request=request)

    async def no_wait(_seconds: float) -> None:
        pass

    monkeypatch.setattr("ops.welcome.chain_load_test.asyncio.sleep", no_wait)
    statuses: Counter[str] = Counter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://isolated") as client:
        assert not await admit_webhook(client, "/webhook/", {}, {"update_id": 123}, statuses)
    assert statuses == Counter(transport_error=4)

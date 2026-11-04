"""Provider-free checks of the Crypto Pay transport's time, body and outcome bounds."""
import asyncio

import httpx
import pytest

from gramly_partners import crypto_pay
from gramly_partners.crypto_pay import CryptoPay, CryptoPayError


class BodyStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, delay=0):
        self.chunks = chunks
        self.delay = delay
        self.read = 0
        self.closed = False
        self.started = asyncio.Event()

    async def __aiter__(self):
        self.started.set()
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            self.read += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("method,ambiguous", [("createInvoice", True), ("transfer", True), ("getBalance", False)])
async def test_total_deadline_stops_drip_without_retry(monkeypatch, method, ambiguous):
    assert crypto_pay._TOTAL_TIMEOUT_SECONDS == 8
    monkeypatch.setattr(crypto_pay, "_TOTAL_TIMEOUT_SECONDS", 0.04)
    stream = BodyStream([b" "] * 100, delay=0.005)
    requests = []

    def respond(request):
        requests.append(request)
        assert set(request.extensions["timeout"].values()) == {8}
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        started = asyncio.get_running_loop().time()
        with pytest.raises(CryptoPayError) as error:
            await asyncio.wait_for(CryptoPay(client, "SECRET", "https://provider.test").call(method), 1)
        assert asyncio.get_running_loop().time() - started < 0.3
    assert error.value.code == "crypto_pay_unavailable"
    assert error.value.ambiguous is ambiguous
    assert "SECRET" not in str(error.value)
    assert len(requests) == 1
    assert stream.read < 100 and stream.closed


async def test_oversized_body_stops_at_existing_cap_and_closes():
    stream = BodyStream([b" " * 65_536] * 100)
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(CryptoPayError) as error:
            await CryptoPay(client, "SECRET", "https://provider.test").call("transfer")
    assert error.value.code == "crypto_pay_unavailable" and error.value.ambiguous
    assert stream.read == 17  # Only the first chunk beyond the original 1MiB limit is consumed.
    assert stream.closed and len(calls) == 1


async def test_exact_response_cap_still_accepts_valid_json():
    body = b'{"ok":true,"result":{"invoice_id":1}}'
    body += b" " * (1_048_576 - len(body))
    stream = BodyStream([body[i:i + 65_536] for i in range(0, len(body), 65_536)])
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream))) as client:
        result = await CryptoPay(client, "SECRET", "https://provider.test").create_invoice("1", "fixed", "title", 60)
    assert result == {"invoice_id": 1} and stream.closed


@pytest.mark.parametrize("method", ["createInvoice", "transfer", "getBalance"])
@pytest.mark.parametrize("failure,definitely_unsent", [
    (httpx.ConnectError, True), (httpx.ConnectTimeout, True), (httpx.PoolTimeout, True),
    (httpx.WriteTimeout, False), (httpx.ReadTimeout, False), (httpx.ReadError, False),
])
async def test_transport_failure_keeps_write_outcome_unknown(method, failure, definitely_unsent):
    requests = []

    def fail(request):
        requests.append(request)
        raise failure("SECRET", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(CryptoPayError) as error:
            await CryptoPay(client, "SECRET", "https://provider.test").call(method)
    assert error.value.code == "crypto_pay_unavailable"
    assert error.value.ambiguous is (not definitely_unsent and method != "getBalance")
    assert len(requests) == 1 and "SECRET" not in str(error.value)
    assert error.value.__suppress_context__


@pytest.mark.parametrize("method", ["createInvoice", "transfer"])
async def test_malformed_write_response_is_unknown(method):
    stream = BodyStream([b"not-json SECRET"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream))) as client:
        with pytest.raises(CryptoPayError) as error:
            await CryptoPay(client, "SECRET", "https://provider.test").call(method)
    assert error.value.code == "crypto_pay_unavailable" and error.value.ambiguous
    assert stream.closed and "SECRET" not in str(error.value)


@pytest.mark.parametrize("method", ["create_invoice", "transfer"])
async def test_invalid_successful_write_result_keeps_existing_code_and_unknown_outcome(method):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"ok": True, "result": None}))) as client:
        api = CryptoPay(client, "SECRET", "https://provider.test")
        with pytest.raises(CryptoPayError) as error:
            if method == "transfer":
                await api.transfer(1, "1", "fixed-spend-id")
            else:
                await api.create_invoice("1", "fixed", "title", 60)
    assert error.value.code == ("crypto_pay_invalid_transfer" if method == "transfer" else "crypto_pay_invalid_invoice")
    assert error.value.ambiguous


async def test_external_cancellation_propagates_and_closes_stream():
    stream = BodyStream([b" "] * 100, delay=0.01)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream))) as client:
        task = asyncio.create_task(CryptoPay(client, "SECRET", "https://provider.test").call("transfer"))
        await stream.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stream.closed

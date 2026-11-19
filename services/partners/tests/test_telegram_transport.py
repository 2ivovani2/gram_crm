"""No provider or database calls: mocked Telegram stream and logical-deadline contracts."""

import asyncio
import gzip
import io
import json

import httpx
import pytest

from gramly_partners import telegram
from gramly_partners.telegram import Telegram, TelegramError


class BodyStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, delay=0):
        self.chunks, self.delay = chunks, delay
        self.read, self.closed = 0, False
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


@pytest.mark.parametrize(
    "method,video,timeout,ambiguous",
    [
        ("sendMessage", None, 8, True),
        ("sendDice", None, 8, True),
        ("getMe", None, 8, False),
        ("sendVideoNote", b"fixture", 35, True),
        ("answerPreCheckoutQuery", None, 3, False),
    ],
)
async def test_total_deadline_stops_drip_closes_and_classifies(
    monkeypatch, method, video, timeout, ambiguous
):
    monkeypatch.setattr(telegram, "_TOTAL_TIMEOUT_SECONDS", 0.04)
    monkeypatch.setattr(telegram, "_VIDEO_TOTAL_TIMEOUT_SECONDS", 0.04)
    monkeypatch.setattr(telegram, "_PRECHECKOUT_TOTAL_TIMEOUT_SECONDS", 0.04)
    observed, requests = [], []
    monkeypatch.setattr(telegram, "observe_operation", lambda *args: observed.append(args))
    stream = BodyStream([b" "] * 100, delay=0.005)

    def respond(request):
        requests.append(request)
        assert set(request.extensions["timeout"].values()) == {timeout}
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(TelegramError) as caught:
            await asyncio.wait_for(
                Telegram(client).call("SECRET", method, video=io.BytesIO(video) if video else None), 0.7
            )
    assert caught.value.code == "telegram_transport" and caught.value.retry_after == 5
    assert caught.value.ambiguous is ambiguous
    assert isinstance(caught.value.__cause__, TimeoutError) and "SECRET" not in str(caught.value)
    assert len(requests) == 1 and stream.read < 100 and stream.closed
    assert len(observed) == 1 and observed[0][2] == ("timeout_unknown" if ambiguous else "timeout")


@pytest.mark.parametrize("method,ambiguous", [("sendMessage", True), ("getMe", False)])
async def test_decoded_body_cap_stops_before_buffering_entire_response(method, ambiguous):
    stream = BodyStream([b" " * 65_536] * 20)
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(TelegramError) as caught:
            await Telegram(client).call("SECRET", method)
    assert caught.value.code == "telegram_response" and caught.value.ambiguous is ambiguous
    assert len(calls) == 1 and stream.read == 5 and stream.closed


async def test_gzip_is_limited_after_decoding_and_exact_cap_remains_valid():
    valid = b'{"ok":true,"result":17}'
    valid += b" " * (262144 - len(valid))
    for body, oversized in [(valid, False), (valid + b" ", True)]:
        stream = BodyStream([gzip.compress(body)])
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request, body_stream=stream: httpx.Response(
                    200, headers={"content-encoding": "gzip"}, stream=body_stream
                )
            )
        ) as client:
            if oversized:
                with pytest.raises(TelegramError) as caught:
                    await Telegram(client).call("SECRET", "sendMessage")
                assert caught.value.code == "telegram_response" and caught.value.ambiguous
            else:
                assert await Telegram(client).call("SECRET", "sendMessage") == 17
        assert stream.closed


async def test_one_deadline_covers_both_existing_fallbacks_and_closes_each_response(monkeypatch):
    assert telegram._TOTAL_TIMEOUT_SECONDS == 8
    assert telegram._VIDEO_TOTAL_TIMEOUT_SECONDS == 35
    assert telegram._PRECHECKOUT_TOTAL_TIMEOUT_SECONDS == 3
    real_timeout = asyncio.timeout
    deadlines, methods, streams, observed = [], [], [], []

    def deadline(seconds):
        deadlines.append(seconds)
        return real_timeout(seconds)

    monkeypatch.setattr(telegram.asyncio, "timeout", deadline)
    monkeypatch.setattr(telegram, "_TOTAL_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(telegram, "observe_operation", lambda *args: observed.append(args))

    async def respond(request):
        assert all(stream.closed for stream in streams)
        methods.append(request.url.path.rsplit("/", 1)[-1])
        if len(methods) <= 2:
            await asyncio.sleep(0.015)
            description = "custom emoji invalid" if len(methods) == 1 else "wrong photo"
            body = json.dumps({"ok": False, "error_code": 400, "description": description}).encode()
            stream = BodyStream([body])
            streams.append(stream)
            return httpx.Response(400, stream=stream)
        stream = BodyStream([b" "] * 100, delay=0.005)
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(TelegramError) as caught:
            await asyncio.wait_for(
                Telegram(client).call(
                    "SECRET",
                    "sendPhoto",
                    {
                        "photo": "invalid",
                        "caption": '<tg-emoji emoji-id="123">X</tg-emoji>',
                        "reply_markup": {
                            "inline_keyboard": [
                                [{"text": "Action", "style": "primary", "callback_data": "keep"}]
                            ]
                        },
                    },
                ),
                0.7,
            )
    assert deadlines == [0.08] and methods == ["sendPhoto", "sendPhoto", "sendMessage"]
    assert caught.value.ambiguous and caught.value.code == "telegram_transport"
    assert all(stream.closed for stream in streams) and streams[-1].read < 100
    assert len(observed) == 1 and observed[0][2] == "timeout_unknown"


@pytest.mark.parametrize("method,expected", [("sendMessage", "cancelled_unknown"), ("getMe", "cancelled")])
async def test_external_cancellation_propagates_and_closes_stream(monkeypatch, method, expected):
    observed = []
    monkeypatch.setattr(telegram, "observe_operation", lambda *args: observed.append(args))
    stream = BodyStream([b" "] * 100, delay=0.01)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))
    ) as client:
        task = asyncio.create_task(Telegram(client).call("SECRET", method))
        await stream.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stream.closed and observed[0][2] == expected


@pytest.mark.parametrize(
    "failure,ambiguous,metric",
    [
        (httpx.ConnectError, False, "error"),
        (httpx.ConnectTimeout, False, "timeout"),
        (httpx.ReadTimeout, True, "timeout_unknown"),
        (httpx.WriteTimeout, True, "timeout_unknown"),
        (httpx.PoolTimeout, True, "timeout_unknown"),
        (httpx.ReadError, True, "unknown"),
    ],
)
async def test_existing_transport_errors_remain_nonretrying_and_safe(monkeypatch, failure, ambiguous, metric):
    observed, calls = [], []
    monkeypatch.setattr(telegram, "observe_operation", lambda *args: observed.append(args))

    def respond(request):
        calls.append(request)
        raise failure("SECRET", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(TelegramError) as caught:
            await Telegram(client).call("SECRET", "sendMessage")
    assert caught.value.ambiguous is ambiguous and caught.value.retry_after == 5
    assert len(calls) == 1 and "SECRET" not in str(caught.value)
    assert observed[0][2] == metric


@pytest.mark.parametrize(
    "body,code,delay,ambiguous",
    [
        (
            {"ok": False, "error_code": 429, "parameters": {"retry_after": 99999}},
            "telegram_cooldown",
            3600,
            False,
        ),
        ({"ok": False, "error_code": 429, "parameters": {"retry_after": 0}}, "telegram_cooldown", 1, False),
        ({"ok": False, "error_code": 401}, "token_revoked", None, False),
        ({"ok": False, "error_code": 403}, "telegram_forbidden", None, False),
        ({"ok": False, "error_code": 500}, "telegram_unavailable", 5, True),
        ([], "telegram_response", 5, True),
    ],
)
async def test_existing_response_semantics_close_without_retry(body, code, delay, ambiguous):
    stream = BodyStream([json.dumps(body).encode()])
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(TelegramError) as caught:
            await Telegram(client).call("SECRET", "sendMessage")
    assert (caught.value.code, caught.value.retry_after, caught.value.ambiguous) == (code, delay, ambiguous)
    assert len(calls) == 1 and stream.closed


@pytest.mark.parametrize("method", ["sendVideoNote", "sendPhoto", "editMessageMedia"])
@pytest.mark.parametrize("description", ["wrong file identifier/HTTP URL specified", "wrong remote file identifier specified", "file reference expired"])
async def test_invalid_file_id_is_a_definite_rejection(method, description):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(400, json={"ok": False, "error_code": 400, "description": description})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(TelegramError) as error:
            await Telegram(client).call("fixture", method, {"chat_id": 1, "video_note": "file-fixture"})
    assert error.value.code == "telegram_file_invalid" and not error.value.ambiguous and len(calls) == 1

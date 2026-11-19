from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import SendPhoto
from aiogram.types import Chat, FSInputFile, Message, PhotoSize

from gramly_welcome import telegram_delivery as delivery
from gramly_welcome.storage import ObjectStorage, ObjectStorageError

KINDS = ["photo", "video", "animation", "audio", "document", "voice", "video_note"]


class Storage:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.bucket = "media"
        self.client = SimpleNamespace(meta=SimpleNamespace(endpoint_url="https://storage.invalid"))
        self.max_bytes = 20 * 1024 * 1024
        self.calls = 0

    @asynccontextmanager
    async def materialize(self, _media: Any) -> AsyncIterator[Path]:
        self.calls += 1
        yield self.path


def raw(kind: str = "photo", **changes: Any) -> dict[str, Any]:
    return {
        "media_type": kind,
        "storage_key": "editor/1/unique/content.jpg",
        "original_name": "file.jpg",
        "size": 4,
        "payload": {
            "caption": "Hello {name}",
            "caption_entities": [{"type": "bold", "offset": 0, "length": 5}],
            "has_spoiler": True,
        },
        **changes,
    }


def sent(kind: str = "photo", *, chat_id: int = 42, file_id: str = "verified", number: int = 1) -> Message:
    media: Any
    if kind == "photo":
        media = [
            PhotoSize(file_id="small", file_unique_id="s", width=1, height=1),
            PhotoSize(file_id=file_id, file_unique_id="large", width=100, height=100),
        ]
    else:
        media = {
            "file_id": file_id,
            "file_unique_id": "unique",
            "width": 100,
            "height": 100,
            "duration": 1,
            "length": 100,
        }
    return Message(
        message_id=number, date=datetime.now(UTC), chat=Chat(id=chat_id, type="private"), **{kind: media}
    )


@pytest.fixture(autouse=True)
def cache(monkeypatch: pytest.MonkeyPatch) -> delivery._MediaFileCache:
    value = delivery._MediaFileCache(max_entries=2, ttl_seconds=10)
    monkeypatch.setattr(delivery, "_media_file_cache", value)
    return value


@pytest.mark.parametrize("kind", KINDS)
async def test_single_warm_hit_skips_storage_and_preserves_payload_and_receipt(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    sender = AsyncMock(side_effect=[sent(kind), sent(kind, chat_id=84, number=2)])
    monkeypatch.setattr(bot, f"send_{kind}", sender)
    on_sent = AsyncMock()
    payload = {
        "keyboard": {
            "kind": "inline",
            "rows": [[{"text": "Hi {name}", "action_type": "url", "value": "https://example.invalid"}]],
        }
    }
    first = await delivery.send_compiled_operation(
        bot, 42, kind, payload, [raw(kind)], cast(ObjectStorage, storage), first_name="Alice", on_sent=on_sent
    )
    second = await delivery.send_compiled_operation(
        bot, 84, kind, payload, [raw(kind)], cast(ObjectStorage, storage), first_name="Bob", on_sent=on_sent
    )
    assert storage.calls == 1
    assert isinstance(sender.await_args_list[0].args[1], FSInputFile)
    assert sender.await_args_list[1].args[1] == "verified"
    cold, warm = [call.kwargs for call in sender.await_args_list]
    assert warm["reply_markup"].inline_keyboard[0][0].text == "Hi Bob"
    if kind != "video_note":
        assert cold["caption"] == "Hello Alice" and warm["caption"] == "Hello Bob"
        assert warm["caption_entities"] == cold["caption_entities"]
        assert warm["parse_mode"] is None
        if kind in {"photo", "video", "animation"}:
            assert warm["has_spoiler"] is True
    else:
        assert set(warm) == {"reply_markup"}
    assert first.message_ids == (1,) and second.message_ids == (2,)
    assert [call.args for call in on_sent.await_args_list] == [((1,),), ((2,),)]


@pytest.mark.parametrize("change", ["token", "type", "key", "filename", "size", "bucket", "endpoint"])
async def test_cache_identity_never_crosses_bot_type_or_storage(
    change: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    sender = AsyncMock(return_value=sent())
    monkeypatch.setattr(bot, "send_photo", sender)
    await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    kind = "photo"
    item = raw()
    if change == "token":
        bot = Bot("654321:rotated")
        monkeypatch.setattr(bot, "send_photo", sender)
    elif change == "type":
        kind = "video"
        item = raw(kind)
        monkeypatch.setattr(bot, "send_video", AsyncMock(return_value=sent(kind)))
    elif change == "key":
        item["storage_key"] = "another-key"
    elif change == "filename":
        item["original_name"] = "another.jpg"
    elif change == "size":
        item["size"] = 5
    elif change == "bucket":
        storage.bucket = "another-bucket"
    elif change == "endpoint":
        storage.client.meta.endpoint_url = "https://other.invalid"
    await delivery.send_compiled_operation(bot, 42, kind, {}, [item], cast(ObjectStorage, storage))
    assert storage.calls == 2


def test_lru_ttl_bound_and_stale_invalidation(
    cache: delivery._MediaFileCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 0.0
    monkeypatch.setattr(delivery, "monotonic", lambda: clock)

    def key(name: str) -> delivery._MediaFileKey:
        return ("token-hash", "endpoint", "bucket", "photo", name, "file", 4)

    cache.put(key("a"), "a")
    cache.put(key("b"), "b")
    assert cache.get(key("a")) == "a"
    cache.put(key("c"), "c")
    assert len(cache.entries) == 2 and cache.get(key("b")) is None
    cache.put(key("a"), "new")
    cache.discard(key("a"), "a")
    assert cache.get(key("a")) == "new"
    clock = 10
    assert cache.get(key("a")) is None


async def test_expired_entry_uploads_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = 0.0
    monkeypatch.setattr(delivery, "monotonic", lambda: clock)
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    sender = AsyncMock(return_value=sent())
    monkeypatch.setattr(bot, "send_photo", sender)
    await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    clock = 11
    await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    assert storage.calls == 2
    assert all(isinstance(call.args[1], FSInputFile) for call in sender.await_args_list)


@pytest.mark.parametrize("response", ["wrong_type", "wrong_chat", "not_message", "huge_id", "empty_id"])
async def test_only_matching_typed_telegram_media_populates_cache(
    response: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cache: delivery._MediaFileCache,
) -> None:
    value: Any = sent("video") if response == "wrong_type" else sent(chat_id=99)
    if response == "not_message":
        value = SimpleNamespace(message_id=1, entities=[], caption_entities=[])
    elif response == "huge_id":
        value = sent(file_id="x" * 1025)
    elif response == "empty_id":
        value = sent(file_id="")
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    monkeypatch.setattr(bot, "send_photo", AsyncMock(return_value=value))
    for _ in range(2):
        await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    assert storage.calls == 2 and not cache.entries


async def test_known_cached_identifier_rejection_falls_back_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    sender = AsyncMock(return_value=sent())
    monkeypatch.setattr(bot, "send_photo", sender)
    await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    sender.reset_mock()
    sender.side_effect = [
        TelegramBadRequest(
            method=SendPhoto(chat_id=42, photo="verified"),
            message="Bad Request: wrong file identifier/HTTP URL specified",
        ),
        sent(file_id="fresh", number=2),
    ]
    on_sent = AsyncMock()
    result = await delivery.send_compiled_operation(
        bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage), on_sent=on_sent
    )
    assert storage.calls == 2 and sender.await_count == 2
    assert sender.await_args_list[0].args[1] == "verified"
    assert isinstance(sender.await_args_list[1].args[1], FSInputFile)
    assert result.message_ids == (2,)
    on_sent.assert_awaited_once_with((2,))
    sender.side_effect = None
    sender.return_value = sent(file_id="fresh", number=3)
    await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    assert sender.await_args is not None
    assert sender.await_args.args[1] == "fresh" and storage.calls == 2


@pytest.mark.parametrize(
    "category",
    ["network", "server", "429", "403", "caption", "unknown_id", "foreign_request", "os", "timeout"],
)
async def test_non_identifier_or_ambiguous_error_never_falls_back(
    category: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    method = SendPhoto(chat_id=42, photo="verified")
    errors: dict[str, Exception] = {
        "network": TelegramNetworkError(method=method, message="network"),
        "server": TelegramServerError(method=method, message="server"),
        "429": TelegramRetryAfter(method=method, message="retry", retry_after=1),
        "403": TelegramForbiddenError(method=method, message="forbidden"),
        "caption": TelegramBadRequest(method=method, message="Bad Request: can't parse entities"),
        "unknown_id": TelegramBadRequest(method=method, message="Bad Request: another identifier error"),
        "foreign_request": TelegramBadRequest(
            method=SendPhoto(chat_id=99, photo="other"),
            message="Bad Request: wrong file identifier/HTTP URL specified",
        ),
        "os": OSError("unknown result"),
        "timeout": TimeoutError("unknown result"),
    }
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    sender = AsyncMock(return_value=sent())
    monkeypatch.setattr(bot, "send_photo", sender)
    await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    sender.reset_mock()
    sender.side_effect = errors[category]
    on_sent = AsyncMock()
    with pytest.raises(type(errors[category])):
        await delivery.send_compiled_operation(
            bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage), on_sent=on_sent
        )
    assert sender.await_count == 1 and storage.calls == 1
    on_sent.assert_not_awaited()


async def test_fallback_rejection_is_not_retried_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cache: delivery._MediaFileCache,
) -> None:
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    sender = AsyncMock(return_value=sent())
    monkeypatch.setattr(bot, "send_photo", sender)
    await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    error = TelegramBadRequest(
        method=SendPhoto(chat_id=42, photo="verified"),
        message="Bad Request: wrong file identifier/HTTP URL specified",
    )
    sender.reset_mock()
    sender.side_effect = error
    with pytest.raises(TelegramBadRequest):
        await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    assert sender.await_count == 2 and storage.calls == 2 and not cache.entries


async def test_callback_failure_after_warm_success_never_resends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    sender = AsyncMock(return_value=sent())
    monkeypatch.setattr(bot, "send_photo", sender)
    await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    sender.reset_mock()
    on_sent = AsyncMock(side_effect=OSError("receipt persistence failed"))
    with pytest.raises(OSError):
        await delivery.send_compiled_operation(
            bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage), on_sent=on_sent
        )
    assert sender.await_count == 1 and storage.calls == 1
    on_sent.assert_awaited_once_with((1,))


async def test_album_partial_response_never_uses_or_populates_single_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    monkeypatch.setattr(bot, "send_photo", AsyncMock(return_value=sent()))
    await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    album = AsyncMock(return_value=[sent(number=2)])
    monkeypatch.setattr(bot, "send_media_group", album)
    second = raw(storage_key="second")
    result = await delivery.send_compiled_operation(
        bot, 42, "media_group", {}, [raw(), second], cast(ObjectStorage, storage)
    )
    assert storage.calls == 3 and result.message_ids == (2,)
    assert album.await_args is not None
    items = album.await_args.kwargs["media"]
    assert all(isinstance(item.media, FSInputFile) for item in items)
    assert all(
        item.caption == "Hello {name}" and item.parse_mode is None and item.has_spoiler for item in items
    )
    await delivery.send_compiled_operation(bot, 42, "photo", {}, [second], cast(ObjectStorage, storage))
    assert storage.calls == 4
    album.side_effect = TelegramBadRequest(
        method=SendPhoto(chat_id=42, photo="unused"),
        message="Bad Request: wrong file identifier/HTTP URL specified",
    )
    album.reset_mock()
    with pytest.raises(TelegramBadRequest):
        await delivery.send_compiled_operation(
            bot, 42, "media_group", {}, [raw(), second], cast(ObjectStorage, storage)
        )
    assert album.await_count == 1


async def test_storage_failure_does_not_send_or_cache(
    monkeypatch: pytest.MonkeyPatch,
    cache: delivery._MediaFileCache,
) -> None:
    @asynccontextmanager
    async def broken(_media: Any) -> AsyncIterator[Path]:
        raise ObjectStorageError("unavailable")
        yield Path("unreachable")

    storage = Storage(Path("unused"))
    monkeypatch.setattr(storage, "materialize", broken)
    bot = Bot("123456:token")
    sender = AsyncMock()
    monkeypatch.setattr(bot, "send_photo", sender)
    with pytest.raises(ObjectStorageError):
        await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    sender.assert_not_awaited()
    assert not cache.entries


async def test_cold_identifier_rejection_is_not_retried(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cache: delivery._MediaFileCache,
) -> None:
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    error = TelegramBadRequest(
        method=SendPhoto(chat_id=42, photo="unused"),
        message="Bad Request: wrong file identifier/HTTP URL specified",
    )
    sender = AsyncMock(side_effect=error)
    monkeypatch.setattr(bot, "send_photo", sender)
    with pytest.raises(TelegramBadRequest):
        await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    assert sender.await_count == 1 and storage.calls == 1 and not cache.entries


async def test_warm_hits_do_not_extend_upload_identity_ttl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 0.0
    monkeypatch.setattr(delivery, "monotonic", lambda: clock)
    storage = Storage(tmp_path / "file")
    bot = Bot("123456:token")
    sender = AsyncMock(return_value=sent())
    monkeypatch.setattr(bot, "send_photo", sender)
    for time_value in [0.0, 9.0, 10.0]:
        clock = time_value
        await delivery.send_compiled_operation(bot, 42, "photo", {}, [raw()], cast(ObjectStorage, storage))
    assert storage.calls == 2
    assert sender.await_args_list[1].args[1] == "verified"
    assert isinstance(sender.await_args_list[2].args[1], FSInputFile)

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from aiogram import Bot

from gramly_welcome import telegram_delivery as delivery


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[float]]:
    value = [0.0]
    monkeypatch.setattr(delivery, 'monotonic', lambda: value[0])
    delivery._native_sticker_cache.clear()
    yield value
    delivery._native_sticker_cache.clear()


class FakeBot:
    def __init__(self, token: str = 'fake-token-A') -> None:
        self.token = token
        self.calls: list[str] = []

    async def get_custom_emoji_stickers(self, ids: list[str]) -> list[SimpleNamespace]:
        self.calls.extend(ids)
        return [SimpleNamespace(custom_emoji_id=value, file_id=f'{self.token}:{value}') for value in ids]


def native(value: str) -> dict[str, Any]:
    return {'payload': {'telegram_native': {'custom_emoji_id': value}}}


@pytest.mark.asyncio
async def test_expired_native_metadata_is_released_on_next_resolution_without_extending_hit_ttl(
    clock: list[float],
) -> None:
    bot = FakeBot()
    for value in ('1', '2', '3'):
        await delivery.resolve_native_sticker(cast(Bot, bot), native(value))
    clock[0] = delivery._NATIVE_STICKER_CACHE_TTL/2
    assert await delivery.resolve_native_sticker(cast(Bot, bot), native('1')) == 'fake-token-A:1'
    assert bot.calls == ['1', '2', '3']
    clock[0] = delivery._NATIVE_STICKER_CACHE_TTL+1
    await delivery.resolve_native_sticker(cast(Bot, bot), native('4'))
    assert len(delivery._native_sticker_cache) == 1
    assert next(iter(delivery._native_sticker_cache))[1] == 'emoji:4'


@pytest.mark.asyncio
async def test_native_metadata_churn_is_bounded_and_evicts_least_recently_used(
    clock: list[float], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(delivery, '_NATIVE_STICKER_CACHE_LIMIT', 4, raising=False)
    bot = FakeBot()
    for value in ('1', '2', '3', '4'):
        await delivery.resolve_native_sticker(cast(Bot, bot), native(value))
    await delivery.resolve_native_sticker(cast(Bot, bot), native('1'))
    await delivery.resolve_native_sticker(cast(Bot, bot), native('5'))
    assert len(delivery._native_sticker_cache) == 4
    assert {identity for _, identity in delivery._native_sticker_cache} == {'emoji:1', 'emoji:3', 'emoji:4', 'emoji:5'}
    await delivery.resolve_native_sticker(cast(Bot, bot), native('2'))
    assert len(delivery._native_sticker_cache) == 4 and bot.calls.count('2') == 2


@pytest.mark.asyncio
async def test_native_metadata_remains_scoped_to_sending_bot(clock: list[float]) -> None:
    first, second = FakeBot(), FakeBot('fake-token-B')
    assert await delivery.resolve_native_sticker(cast(Bot, first), native('1')) == 'fake-token-A:1'
    assert await delivery.resolve_native_sticker(cast(Bot, second), native('1')) == 'fake-token-B:1'
    assert len(delivery._native_sticker_cache) == 2


@pytest.mark.asyncio
async def test_native_lookup_failure_keeps_fallback_and_does_not_retain_expired_metadata(
    clock: list[float],
) -> None:
    from aiogram.exceptions import TelegramAPIError
    from aiogram.methods import GetCustomEmojiStickers
    await delivery.resolve_native_sticker(cast(Bot, FakeBot()), native('1'))
    clock[0] = delivery._NATIVE_STICKER_CACHE_TTL+1
    class Unavailable(FakeBot):
        async def get_custom_emoji_stickers(self, ids: list[str]) -> list[SimpleNamespace]:
            raise TelegramAPIError(GetCustomEmojiStickers(custom_emoji_ids=ids), 'mock unavailable')
    assert await delivery.resolve_native_sticker(cast(Bot, Unavailable()), native('2')) is None
    assert not delivery._native_sticker_cache

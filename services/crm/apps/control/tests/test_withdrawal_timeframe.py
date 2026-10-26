from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from apps.control.bot import admin_handlers, worker_handlers
from apps.control.services import ControlWithdrawalService


NOTICE = "Вывод производится в течение 2–3 дней с момента заказа вывода."
HANDLERS = [worker_handlers._create_and_notify_withdrawal, admin_handlers._admin_create_and_notify]


@pytest.mark.parametrize("handler", HANDLERS)
@pytest.mark.asyncio
async def test_confirmation_follows_committed_creation_before_admin_delivery(handler, monkeypatch):
    events = []
    def create(*args):
        events.append("committed")
        return SimpleNamespace(pk=7, amount=Decimal("1000"))
    async def answer(text, **kwargs):
        assert events == ["committed"]
        assert NOTICE in text
        events.append("confirmed")
    def processors():
        assert events == ["committed", "confirmed"]
        raise RuntimeError("notification lookup unavailable")
    monkeypatch.setattr(ControlWithdrawalService, "create", create)
    monkeypatch.setattr(ControlWithdrawalService, "get_processor_ids", processors)
    message = SimpleNamespace(answer=AsyncMock(side_effect=answer))
    with pytest.raises(RuntimeError, match="notification lookup"):
        await handler(message, SimpleNamespace(), "test-wallet", None, SimpleNamespace(clear=AsyncMock()))
    message.answer.assert_awaited_once()


@pytest.mark.parametrize("handler", HANDLERS)
@pytest.mark.parametrize("failure", [ValueError("Недостаточно средств"), ValueError("У вас уже есть активная заявка на вывод"), RuntimeError("transaction rolled back")])
@pytest.mark.asyncio
async def test_failed_duplicate_or_rolled_back_creation_never_promises_withdrawal(handler, failure, monkeypatch):
    monkeypatch.setattr(ControlWithdrawalService, "create", Mock(side_effect=failure))
    processors = Mock()
    monkeypatch.setattr(ControlWithdrawalService, "get_processor_ids", processors)
    message = SimpleNamespace(answer=AsyncMock())
    args = (message, SimpleNamespace(), "test-wallet", None, SimpleNamespace(clear=AsyncMock()))
    if isinstance(failure, ValueError):
        await handler(*args)
    else:
        with pytest.raises(RuntimeError):
            await handler(*args)
    assert all(NOTICE not in call.args[0] for call in message.answer.await_args_list)
    processors.assert_not_called()

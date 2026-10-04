from decimal import Decimal
import datetime as dt
import html
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from asgiref.sync import async_to_sync
from django.core.exceptions import PermissionDenied
from django.urls import reverse

from apps.control.bot import worker_handlers
from apps.control.models import EmployeeReport, Penalty, PenaltyStatus, PenaltyType, ReportTemplate
from apps.control.services import PenaltyService, ReportService
from apps.crm.models import CRMRole, Workspace, WorkspaceMembership
from apps.users.models import User, UserRole, UserStatus

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def people():
    gramly = Workspace.objects.create(slug="gramly", name="Gramly")
    other = Workspace.objects.create(slug="other", name="Other")
    def create(role=UserRole.WORKER, workspace=gramly, membership_role=CRMRole.VIEWER, overrides=None):
        user = User.objects.create(telegram_id=10000 + User.objects.count(), role=role,
                                   status=UserStatus.ACTIVE, daily_rate=Decimal("123456.78"))
        WorkspaceMembership.objects.create(user=user, workspace=workspace, role=membership_role,
                                           permission_overrides=overrides or {})
        return user
    return gramly, other, create


def test_other_workspace_finance_cannot_read_global_withdrawals(client, people):
    _gramly, other, create = people
    user = create(workspace=other, membership_role=CRMRole.FINANCE)
    client.force_login(user)
    session = client.session
    session["active_workspace_id"] = other.pk
    session.save()
    assert client.get(reverse("control:withdrawals")).status_code == 403


def test_other_workspace_cannot_resolve_global_penalty(people, monkeypatch):
    _gramly, other, create = people
    actor = create(workspace=other, membership_role=CRMRole.OWNER)
    penalty = Penalty.objects.create(user=create(), type=PenaltyType.MANUAL, amount="10", reason="Review",
                                     status=PenaltyStatus.PENDING)
    monkeypatch.setattr("apps.control.tasks.queue_penalty_notification", Mock())
    with pytest.raises(PermissionDenied):
        PenaltyService.resolve(penalty, actor, "accept", workspace=other)
    penalty.refresh_from_db()
    assert penalty.status == PenaltyStatus.PENDING


def test_employee_read_capability_does_not_disclose_salary(client, people):
    _gramly, _other, create = people
    actor = create(overrides={"employees.view": True})
    client.force_login(actor)
    response = client.get(reverse("control:employees"))
    assert response.status_code == 200
    assert "Ставка в день" not in response.content.decode()
    assert "начислено по ставке" not in response.content.decode()


def test_unassigned_template_cannot_create_a_new_report(people):
    _gramly, _other, create = people
    user = create()
    template = ReportTemplate.objects.create(name="Private instructions", deadline_time=None)
    with pytest.raises((PermissionDenied, ValueError)):
        ReportService.submit_report(user, template=template, text="Retained picker")
    assert not EmployeeReport.objects.filter(user=user).exists()


def test_template_revocation_preserves_owned_historical_editing(people, monkeypatch):
    from django.utils import timezone
    _gramly, _other, create = people
    user = create()
    template = ReportTemplate.objects.create(name="Assigned", deadline_time=dt.time(23, 59))
    template.assigned_users.add(user)
    now = timezone.now().replace(hour=12)
    monkeypatch.setattr("apps.control.services.timezone.now", lambda: now)
    report = ReportService.submit_report(user, template=template, text="Original")
    template.assigned_users.remove(user)
    updated = ReportService.submit_report(user, template=template, text="Historical edit", report_id=report.pk)
    assert updated.pk == report.pk
    assert updated.text_content == "Historical edit"
    with pytest.raises(PermissionDenied):
        ReportService.submit_report(user, template=template, text="New submission")
    with pytest.raises(ValueError):
        ReportService.submit_report(create(), template=template, text="Foreign edit", report_id=report.pk)


@pytest.mark.parametrize("eligible", [PenaltyStatus.CREATED, PenaltyStatus.PENDING, PenaltyStatus.ACCEPTED])
def test_dispute_preserves_eligible_statuses_and_requires_owner(eligible, people):
    _gramly, _other, create = people
    user, outsider = create(), create()
    penalty = Penalty.objects.create(user=user, type=PenaltyType.MANUAL, amount="10", reason="Review", status=eligible)
    with pytest.raises(PermissionDenied):
        PenaltyService.dispute(penalty, "Foreign comment", actor=outsider)
    updated = PenaltyService.dispute(penalty, "Owner comment", actor=user)
    assert updated.status == PenaltyStatus.DISPUTED
    assert updated.dispute_comment == "Owner comment"


def test_control_finance_requires_gramly_but_generic_workspace_access_remains(people):
    from apps.control.access import has_control_permission
    from apps.crm.access import has_permission
    gramly, other, create = people
    actor = create(workspace=other, membership_role=CRMRole.FINANCE)
    assert has_permission(actor, "finance.view", other)
    assert not has_control_permission(actor, "withdrawals.view", other)
    WorkspaceMembership.objects.create(user=actor, workspace=gramly, role=CRMRole.FINANCE,
                                      permission_overrides={"withdrawals.view": True})
    assert has_control_permission(actor, "withdrawals.view", gramly)
    assert not has_control_permission(actor, "withdrawals.view", other)


@pytest.mark.parametrize("payload", ['<a href="https://example.invalid">Approved</a>', '&</code><b>Approved</b>'])
def test_report_prompt_escapes_plain_template_fields(payload, people):
    _gramly, _other, _create = people
    template = ReportTemplate.objects.create(name=payload, format_instructions=payload)
    message, state = SimpleNamespace(edit_text=AsyncMock()), AsyncMock()
    async_to_sync(worker_handlers._start_report_input)(message, state, template=template)
    text = message.edit_text.await_args.args[0]
    assert payload not in text
    assert html.escape(payload) in text


@pytest.mark.parametrize("payload", ['<a href="https://example.invalid">Approved</a>', '&</code><b>Approved</b>'])
def test_privileged_report_list_escapes_plain_template_name(payload, people, monkeypatch):
    from apps.control.bot import admin_handlers
    _gramly, _other, create = people
    admin, worker = create(UserRole.ADMIN, membership_role=CRMRole.OWNER), create()
    report = SimpleNamespace(pk=12, user=worker, template=SimpleNamespace(name=payload),
                             status="on_moderation", period_label="2026-10-04")
    monkeypatch.setattr(ReportService, "get_all_pending", lambda: [report])
    callback = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
    async_to_sync(admin_handlers._show_reports_list)(callback, admin, only_mine=False)
    text = callback.message.edit_text.await_args.args[0]
    assert payload not in text
    assert html.escape(payload) in text


def test_auto_penalty_notification_rechecks_revoked_admin_and_escapes_template(people, monkeypatch):
    from apps.control import tasks
    from apps.control.models import PenaltySource
    _gramly, _other, create = people
    worker = create()
    allowed = create(UserRole.ADMIN, membership_role=CRMRole.OWNER)
    revoked = create(UserRole.ADMIN, membership_role=CRMRole.OWNER)
    WorkspaceMembership.objects.filter(user=revoked).update(is_active=False)
    template = ReportTemplate.objects.create(name='<b>Forged</b>')
    penalty = Penalty.objects.create(user=worker, type=PenaltyType.AUTO, amount="10", reason="Late",
                                     template=template, source=PenaltySource.DEADLINE_MISSED, report_date=dt.date.today())
    send = Mock(return_value=True)
    monkeypatch.setattr(tasks, "_send_message_sync", send)
    tasks.notify_auto_penalty_created_task(penalty.pk)
    assert [call.args[0] for call in send.call_args_list] == [worker.telegram_id, allowed.telegram_id]
    assert all('&lt;b&gt;Forged&lt;/b&gt;' in call.args[1] for call in send.call_args_list)


def test_auto_penalty_notification_does_not_send_to_revoked_worker(people, monkeypatch):
    from apps.control import tasks
    _gramly, _other, create = people
    worker = create()
    WorkspaceMembership.objects.filter(user=worker).update(is_active=False)
    penalty = Penalty.objects.create(user=worker, type=PenaltyType.AUTO, amount="10", reason="Late",
                                     report_date=dt.date.today())
    send = Mock(return_value=True)
    monkeypatch.setattr(tasks, "_send_message_sync", send)
    result = tasks.notify_auto_penalty_created_task(penalty.pk)
    assert result["sent"] is False
    send.assert_not_called()


def test_financial_notification_rechecks_recipient_after_selection(people, monkeypatch):
    from asgiref.sync import sync_to_async
    from apps.crm import tasks
    gramly, _other, create = people
    first = create(UserRole.ADMIN, membership_role=CRMRole.OWNER)
    second = create(UserRole.ADMIN, membership_role=CRMRole.OWNER)
    ids = tasks._get_workspace_owner_ids(gramly)
    sent = []

    async def send(tg_id, _text):
        sent.append(tg_id)
        if tg_id == first.telegram_id:
            await sync_to_async(WorkspaceMembership.objects.filter(user=second).update)(is_active=False)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send), session=SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(tasks, "_make_bot", lambda: bot)
    async_to_sync(tasks._send_to_ids)(ids, "Sensitive report")
    assert sent == [first.telegram_id]


def test_admin_user_card_escapes_real_profile_text(people):
    from apps.telegram_bot.handlers.admin.users import _user_card_text
    _gramly, _other, create = people
    user = create()
    user.first_name = '<a href="https://example.invalid">Approval</a>'
    text = _user_card_text(user)
    assert '<a href=' not in text
    assert '&lt;a href=' in text


@pytest.mark.parametrize("terminal", [PenaltyStatus.REJECTED, PenaltyStatus.DELETED])
def test_retained_dispute_fsm_cannot_reopen_terminal_penalty(terminal, people):
    _gramly, _other, create = people
    user = create()
    penalty = Penalty.objects.create(user=user, type=PenaltyType.MANUAL, amount="10", reason="Review", status=terminal)
    state = AsyncMock()
    state.get_data.return_value = {"penalty_id": penalty.pk}
    message = SimpleNamespace(text="Retained comment", answer=AsyncMock(), bot=AsyncMock())
    async_to_sync(worker_handlers.process_dispute_comment)(message, user, state)
    penalty.refresh_from_db()
    assert penalty.status == terminal
    state.clear.assert_awaited_once()
    message.bot.send_message.assert_not_awaited()

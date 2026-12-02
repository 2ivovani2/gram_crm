"""Campaign controls reuse the existing admin permissions, editor and mutation receipts."""
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .auth import AdminDep, MutationAdminDep, SessionDep, SettingsDep, require_permission
from .circles_campaign_models import Campaign, CampaignPolicy, CampaignRecipient, CampaignTemplate
from .circles_campaigns import seed_templates
from .circles_text import Span
from .models import utcnow
from .services import mutate

router = APIRouter(prefix='/notifications', tags=['circles-campaigns'])


class PolicyInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool
    new_tasks: bool
    new_clips: bool
    recurring: bool


class TemplateInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    rich_text: dict[str, list[Span]] = Field(default_factory=dict, max_length=1)
    enabled: bool = True


def policy_view(row, settings):
    return {**{k: bool(getattr(row, k, False)) for k in ('enabled', 'new_tasks', 'new_clips', 'recurring')},
            'activated_at': row.activated_at.isoformat() if row else None,
            'runtime_enabled': settings.circles_campaigns_enabled,
            'max_per_24h': 4, 'min_interval_hours': 4, 'global_rps': 1, 'quiet_hours': None}


def template_view(row):
    return {k: getattr(row, k) for k in ('id', 'kind', 'message', 'rich_text', 'enabled')}


@router.get('/policy')
async def policy(admin: AdminDep, session: SessionDep, settings: SettingsDep):
    return policy_view(await session.get(CampaignPolicy, 1), settings)


@router.put('/policy')
async def save_policy(body: PolicyInput, request: Request, admin: MutationAdminDep,
                      session: SessionDep, settings: SettingsDep):
    if body.enabled and not settings.circles_campaigns_enabled:
        raise HTTPException(409, 'Новый обработчик рассылок ещё не включён в этой сборке')
    async def operation():
        await session.execute(insert(CampaignPolicy).values(id=1, enabled=False, new_tasks=True,
            new_clips=True, recurring=True).on_conflict_do_nothing())
        await session.execute(insert(CampaignTemplate).values(seed_templates()).on_conflict_do_nothing())
        row = await session.get(CampaignPolicy, 1, with_for_update=True)
        if body.enabled and not row.enabled:
            row.activated_at = utcnow()
            row.recipient_cursor = 0
        for key, value in body.model_dump().items():
            setattr(row, key, value)
        return policy_view(row, settings)
    return await mutate(request, session, 'circles-campaign-policy', body.model_dump(), operation,
                        actor=admin.username, resource='circles_campaign_policy')


@router.get('/templates')
async def templates(admin: AdminDep, session: SessionDep):
    return [template_view(row) for row in await session.scalars(select(CampaignTemplate).order_by(CampaignTemplate.id))]


@router.put('/templates/{template_id}')
async def save_template(template_id: int, body: TemplateInput, request: Request, admin: MutationAdminDep,
                        session: SessionDep):
    from .circles_admin import rich_text_values, verified_emojis
    await session.commit()
    verified = await verified_emojis(body, request)
    async def operation():
        row = await session.get(CampaignTemplate, template_id, with_for_update=True)
        if not row:
            raise HTTPException(404, 'Шаблон не найден')
        values = body.model_dump()
        row.rich_text = rich_text_values(body, row, ('message',), values, verified)
        row.message, row.enabled = body.message, body.enabled
        return template_view(row)
    return await mutate(request, session, f'circles-campaign-template:{template_id}', body.model_dump(), operation,
                        actor=admin.username, resource=f'circles_campaign_template:{template_id}')


@router.get('/campaigns')
async def campaigns(admin: AdminDep, session: SessionDep, settings: SettingsDep,
                    page: int = Query(1, ge=1, le=2000), is_test: bool = False,
                    kind: Literal['all', 'task', 'clip', 'recurring'] = 'all'):
    query = select(Campaign).where(Campaign.interface_bot_id == settings.interface_bot_id, Campaign.is_test == is_test)
    if kind != 'all':
        query = query.where(Campaign.kind == kind)
    rows = list(await session.scalars(query.order_by(Campaign.id.desc()).offset((page-1)*30).limit(31)))
    return {'items': [{k: getattr(row, k) for k in ('id', 'kind', 'created_at', 'ready_at', 'interface_bot_id', 'is_test')}
                      for row in rows[:30]], 'page': page, 'has_more': len(rows) > 30}


@router.get('/campaigns/{campaign_id}/recipients')
async def recipients(campaign_id: int, admin: AdminDep, session: SessionDep, settings: SettingsDep,
                     page: int = Query(1, ge=1, le=2000), is_test: bool = False):
    require_permission(admin, 'analytics.view')
    campaign = await session.get(Campaign, campaign_id)
    if not campaign or campaign.interface_bot_id != settings.interface_bot_id or campaign.is_test != is_test:
        raise HTTPException(404, 'Кампания не найдена')
    rows = list(await session.scalars(select(CampaignRecipient).where(CampaignRecipient.campaign_id == campaign_id)
        .order_by(CampaignRecipient.id.desc()).offset((page-1)*30).limit(31)))
    return {'items': [{k: getattr(row, k) for k in ('id', 'customer_id', 'template_id', 'target', 'status',
        'created_at', 'attempted_at', 'sent_at', 'clicked_at', 'error_code')} for row in rows[:30]],
        'page': page, 'has_more': len(rows) > 30}

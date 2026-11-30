"""Bounded admin reporting readers. No collection, payment mutation or network I/O."""
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import case, func, or_, select, text

from .auth import AdminDep, SessionDep, SettingsDep
from .circles_analytics_models import AnalyticsFinance
from .circles_models import Customer, CustomerBotState, Order
from .circles_referral_models import ReferralWallet
from .circles_workspace import CUTOVER, bounds, midnight, read
from .gateway_models import GatewayCheckout
from .models import utcnow

router = APIRouter()
PAGE = 30


class Filters(BaseModel):
    period: Literal['since', 'today', 'yesterday', '7', '30', '90', 'custom'] = 'since'
    since: date | None = None
    until: date | None = None
    scope: Literal['current', 'all'] = 'current'
    basis: Literal['created', 'paid'] = 'created'
    group: Literal['day', 'provider', 'method', 'kind'] = 'day'
    provider: Literal['all', 'telegram_stars', 'crypto_pay', 'cispay', 'bigpay', 'hosted'] = 'all'
    method: Literal['all', 'stars', 'crypto', 'sbp', 'card', 'stripe', 'cashcrypto', 'unknown'] = 'all'
    currency: Literal['all', 'RUB', 'USD', 'XTR'] = 'all'
    kind: Literal['all', 'views', 'reveals', 'clip', 'author'] = 'all'
    status: Literal['all', 'paid', 'refunded', 'pending', 'queued', 'creating', 'checkout', 'expired', 'cancelled', 'failed', 'dead', 'review', 'invoice_unknown'] = 'all'
    customer: int | None = Field(default=None, gt=0)
    inviter: int | None = Field(default=None, gt=0)
    q: str = Field(default='', max_length=64)
    page: int = Field(default=1, ge=1, le=2000)
    sort: Literal['starts', 'payers', 'orders', 'earned', 'recent', 'oldest', 'activity', 'balance'] = 'recent'
    activity: Literal['all', 'active', 'inactive'] = 'all'
    purchases: Literal['all', 'yes', 'no'] = 'all'
    trial: Literal['all', 'available', 'used'] = 'all'
    delivery: Literal['all', 'available', 'unavailable'] = 'all'

    def dimensions(self):
        return {k: getattr(self, k) for k in ('provider', 'method', 'currency', 'kind', 'status', 'customer', 'inviter')}


def parameters(request):
    try:
        return Filters.model_validate(dict(request.query_params))
    except ValidationError:
        raise HTTPException(422, 'Проверьте фильтры, даты и номер страницы') from None


async def report(session, settings, realm, filters):
    return await read(session, settings, realm, filters.period, filters.since, filters.until,
                      filters=filters.dimensions(), basis=filters.basis, group=filters.group)


async def identity_rows(session, ids, realm):
    return {r.id: {'id': r.id, 'name': r.name, 'username': r.username, 'telegram_id': r.telegram_id}
            for r in await session.scalars(select(Customer).where(Customer.id.in_(ids), Customer.is_test == realm))} if ids else {}


async def ranking(session, settings, realm, filters):
    data = await report(session, settings, realm, filters)
    rows = data.pop('referrers')
    if len(rows) > 5000:
        raise HTTPException(422, "Уточните период: более 5 000 пригласивших")
    names = await identity_rows(session, [r['id'] for r in rows], realm)
    query = filters.q.strip().lstrip('@').casefold()
    rows = [{**r, **names[r['id']]} for r in rows if r['id'] in names and (not query or any(query in str(v).casefold() for v in names[r['id']].values() if v is not None))]
    field = {'payers': 'payers', 'orders': 'orders', 'earned': 'earned_micro'}.get(filters.sort, 'starts')
    rows.sort(key=lambda r: (-r[field], r['id']))
    offset = (filters.page - 1) * PAGE
    return {'items': rows[offset:offset+PAGE], 'page': filters.page, 'has_more': len(rows)>offset+PAGE,
            'total': len(rows), **{k:data[k] for k in ('source_at', 'stale', 'since', 'until', 'coverage')}}


@router.get('/referrals/{customer_id}/report')
async def referral_detail(customer_id: int, request: Request, admin: AdminDep, session: SessionDep,
                          settings: SettingsDep, is_test: bool = False):
    user = await session.get(Customer, customer_id)
    if not user or user.is_test != is_test:
        raise HTTPException(404, 'Участник не найден')
    filters = parameters(request)
    data = await report(session, settings, is_test, filters)
    invites = [r for r in data['invited'] if r['inviter'] == customer_id]
    ids = [r['id'] for r in invites]
    names = await identity_rows(session, ids[(filters.page-1)*PAGE:filters.page*PAGE], is_test)
    selected = [{**r, **names[r['id']]} for r in invites if r['id'] in names]
    wallet = await session.get(ReferralWallet, customer_id)
    from .circles_referrals import wallet_json
    return {'user': (await identity_rows(session, [customer_id], is_test))[customer_id],
        'metrics': next((r for r in data['referrers'] if r['id'] == customer_id), None),
        'wallet': wallet_json(wallet) if wallet else None, 'items': selected,
        'has_more': len(invites)>filters.page*PAGE, 'page': filters.page,
        **{k:data[k] for k in ('source_at', 'stale', 'since', 'until', 'coverage')}}


async def customers(session, settings, realm, filters):
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    start = CustomerBotState.started_at
    query = select(Customer, start).outerjoin(CustomerBotState, (CustomerBotState.customer_id == Customer.id) &
                                            (CustomerBotState.interface_bot_id == settings.interface_bot_id))
    query = query.where(Customer.is_test == realm)
    if filters.scope == 'current' or filters.period != 'since':
        lower, upper = bounds(filters.period, filters.since, filters.until, after_cutover=filters.scope == 'current')
        query = query.where(start >= (max(midnight(lower), CUTOVER) if filters.scope == 'current' else midnight(lower)),
                            start < midnight(upper+timedelta(days=1)))
    q = filters.q.strip().lstrip('@')
    if q:
        terms = [Customer.username.icontains(q, autoescape=True), Customer.name.icontains(q, autoescape=True)]
        if q.isascii() and q.isdecimal() and len(q) <= 18:
            terms.extend([Customer.id == int(q), Customer.telegram_id == int(q)])
        query = query.where(or_(*terms))
    paid_query = select(AnalyticsFinance.id).join(Order, AnalyticsFinance.id == 'order:' + Order.id).where(AnalyticsFinance.customer_id == Customer.id,
        AnalyticsFinance.is_test == realm, AnalyticsFinance.payment_status.in_(('paid','refunded')))
    if filters.scope == 'current':
        paid_query = paid_query.where(Order.interface_bot_id == settings.interface_bot_id)
    paid = paid_query.exists()
    if filters.purchases != 'all':
        query = query.where(paid if filters.purchases == 'yes' else ~paid)
    if filters.activity != 'all':
        active = Customer.last_activity_at >= utcnow()-timedelta(days=1)
        query = query.where(active if filters.activity == 'active' else ~active)
    if filters.inviter:
        query = query.where(Customer.inviter_id == filters.inviter)
    if filters.trial != 'all':
        query = query.where(Customer.trial_remaining > 0 if filters.trial == 'available' else Customer.trial_remaining == 0)
    if filters.delivery != 'all':
        query = query.where(Customer.delivery_blocked == (filters.delivery == 'unavailable'))
    order = {'oldest': start.asc(), 'activity': Customer.last_activity_at.desc(), 'balance': Customer.views.desc()}.get(filters.sort, start.desc())
    ordering = order.nulls_last() if filters.scope == 'all' else order
    tie = Customer.id.asc() if filters.sort == 'oldest' else Customer.id.desc()
    rows = (await session.execute(query.order_by(ordering, tie)
        .offset((filters.page-1)*PAGE).limit(PAGE+1))).all()
    ids = [u.id for u, _ in rows[:PAGE]]
    count_query = select(AnalyticsFinance.customer_id, func.count()).join(Order, AnalyticsFinance.id == 'order:' + Order.id).where(
        AnalyticsFinance.customer_id.in_(ids), AnalyticsFinance.is_test == realm,
        AnalyticsFinance.payment_status.in_(('paid','refunded')))
    if filters.scope == 'current':
        count_query = count_query.where(Order.interface_bot_id == settings.interface_bot_id)
    counts = dict((await session.execute(count_query.group_by(AnalyticsFinance.customer_id))).all()) if ids else {}
    from .circles_admin import mapping
    names = await identity_rows(session, [u.inviter_id for u, _ in rows[:PAGE] if u.inviter_id], realm)
    return {'items': [{**mapping(u, 'id telegram_id name username views reveals trial_remaining last_activity_at opted_in delivery_blocked inviter_id'),
        'started_at': began, 'paid_orders': counts.get(u.id, 0), 'inviter': names.get(u.inviter_id)} for u, began in rows[:PAGE]],
        'page': filters.page, 'has_more': len(rows)>PAGE, 'payment_counts_source': 'prepared_financial_facts'}


async def purchases(session, settings, realm, filters):
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    query = select(Order, GatewayCheckout).outerjoin(GatewayCheckout,
        (GatewayCheckout.target_kind == 'circles') & (GatewayCheckout.target_id == Order.id)).join(Customer, Customer.id == Order.customer_id)
    query = query.where(Order.is_test == realm)
    if filters.scope == 'current':
        query = query.where(Order.interface_bot_id == settings.interface_bot_id)
    if filters.scope == 'current' or filters.period != 'since':
        lower, upper = bounds(filters.period, filters.since, filters.until, after_cutover=filters.scope == 'current')
        at = Order.created_at if filters.basis == 'created' else Order.paid_at
        query = query.where(at >= (max(midnight(lower), CUTOVER) if filters.scope == 'current' else midnight(lower)),
                            at < midnight(upper+timedelta(days=1)))
    state = case((Order.status.in_(('paid','refunded')), Order.status), (Order.cancelled_at.is_not(None), 'cancelled'), else_=Order.status)
    predicates = {'provider': case((Order.provider == 'hosted', GatewayCheckout.provider), else_=Order.provider),
        'method': case((Order.provider=='hosted', Order.gateway_method), (Order.provider=='telegram_stars', 'stars'), else_='crypto'),
        'currency': case((Order.provider=='hosted', Order.gateway_currency), (Order.provider=='telegram_stars', 'XTR'), else_='USD'),
        'kind': Order.kind, 'status': state, 'customer': Order.customer_id, 'inviter': Customer.inviter_id}
    for key, value in filters.dimensions().items():
        if value and value != 'all':
            query = query.where(predicates[key] == value)
    if filters.q:
        query = query.where(Order.id.startswith(filters.q.strip(), autoescape=True))
    at = Order.paid_at if filters.basis == 'paid' else Order.created_at
    ordered = at.asc() if filters.sort == 'oldest' else at.desc()
    ordering = ordered.nulls_last() if filters.scope == 'all' else ordered
    tie = Order.id.asc() if filters.sort == 'oldest' else Order.id.desc()
    records = (await session.execute(query.order_by(ordering, tie)
        .offset((filters.page-1)*PAGE).limit(PAGE+1))).all()
    from .circles_admin import order_json
    identities = await identity_rows(session, [r.customer_id for r, _ in records[:PAGE]], realm)
    items = [{**order_json(r), 'customer': identities.get(r.customer_id), 'gateway_provider': g.provider if g else None,
        'gateway_status': g.status if g else None, 'financial_status': g.status if g else r.status, 'charged_amount': g.charged_amount if g else None,
        'merchant_amount': g.merchant_amount if g else None, 'merchant_currency': g.merchant_currency if g else None,
        'interface_bot_id': r.interface_bot_id} for r, g in records[:PAGE]]
    return {'items': items, 'page': filters.page, 'has_more': len(records)>PAGE, 'live_registry': True}


@router.get('/purchases/{ident}')
async def purchase_detail(ident: str, admin: AdminDep, session: SessionDep, is_test: bool = False):
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    row = await session.get(Order, ident)
    if row is None or row.is_test != is_test:
        raise HTTPException(404, 'Заказ не найден')
    gateway = await session.scalar(select(GatewayCheckout).where(GatewayCheckout.target_kind == 'circles', GatewayCheckout.target_id == ident))
    event = GatewayCheckout.__table__.metadata.tables["gramly_gateway_event"]
    events = (await session.execute(select(event.c.status, event.c.observed_at, event.c.source_paid_at).where(event.c.checkout_id == gateway.id)
        .order_by(event.c.observed_at.desc()).limit(30))).all() if gateway else []
    from .circles_admin import order_json
    return {**order_json(row), 'interface_bot_id': row.interface_bot_id, 'financial_status': gateway.status if gateway else row.status, 'gateway_provider': gateway.provider if gateway else None,
        'charged_amount': gateway.charged_amount if gateway else None,
        'merchant_amount': gateway.merchant_amount if gateway else None, 'merchant_currency': gateway.merchant_currency if gateway else None,
        'events': [{'status': e.status, 'observed_at': e.observed_at, 'source_paid_at': e.source_paid_at} for e in events]}


@router.get('/customers/{customer_id}/profile')
async def customer_profile(customer_id: int, admin: AdminDep, session: SessionDep, settings: SettingsDep, is_test: bool = False):
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    user = await session.get(Customer, customer_id)
    if user is None or user.is_test != is_test:
        raise HTTPException(404, 'Пользователь не найден')
    began = await session.get(CustomerBotState, (customer_id, settings.interface_bot_id))
    from .circles_admin import mapping
    return {**mapping(user, 'id telegram_id name username views reveals trial_remaining last_activity_at opted_in delivery_blocked inviter_id'),
            'started_at': began.started_at if began else None}


@router.get('/clips/{clip_id}/record')
async def clip_record(clip_id: int, admin: AdminDep, session: SessionDep):
    from .circles_admin import serialize
    from .circles_models import Clip
    item = await session.get(Clip, clip_id)
    if item is None:
        raise HTTPException(404, 'Кружок не найден')
    return serialize('clips', item)

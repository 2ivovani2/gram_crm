# GramlyPartners №88 — контракт параллельной реализации

03.11.2026. Дополняет контракт №87. FastAPI/SQLAlchemy/PostgreSQL, собственные секреты и runtime Partners. Production и ресурсы Hello не менять. Основной checkout выпуска: /private/tmp/gramlypartners-release-20261102, PR231.

## Владение

- Основной агент: этот контракт/checklist, auth.py, team.py/team_models.py, main.py, webhooks.py, worker.py, bot.py, app_api.py/admin_api.py, config.py, миграции, интеграция/проверки. Не менять общий models.py целиком.
- Контент: content_models.py, content.py, test_content.py; только блок CatalogItem в models.py. ProgramAssignment уже является экземпляром ПП: использовать его id, не создавать вторую таблицу экземпляров. Новые модели импортируются при построении Base.metadata; сообщить root названия.
- Финансы: payment_models.py, payments.py, crypto_pay.py, тесты платежей/финансов; только Sale/PayoutRequest/LedgerEntry в models.py; services.py. Настройки config.py меняет root по согласованным именам.
- UI: frontend/welcome/src/partners/**, admin-partners.tsx/css, frontend/tests/partners*.js. Сохранить баланс-first дизайн, бренд, Lumen, текущие API guards. Shared Hello-файлы не менять.

## Контент и runtime

CatalogItem остаётся идентичностью комплекта. Поля: id/program_id/title/description/state/sort_order/revision/media_id (legacy first), publication_version, price_cents nullable до настройки цены. BundleMedia: catalog_item_id/media_id/position. media immutable после создания. state draft/published/archived/deleted. Старые одновидеозаписи сохраняются, черновики сами не публикуются.

Content helpers (async, принимают session; не делают commit):
- record_state(session, bot, state, at=None): история состояния active/paused/error/detaching/detached/connecting для текущего ProgramAssignment; повтор той же revision/state идемпотентен.
- activate(session, bot, at=None): начальный цикл target15 для текущего ProgramAssignment; повтор безопасен.
- release_instance(session, instance_id, at=None): освобождение назначений, завершение экземпляра сохраняет историю.
- invalidate_bundle(session, item): запрет текущей публикации, старые назначения не оживают после republish.
- instance_summary(session, bot_id): {instance_id,assigned_bundles,pending_bundles,next_cycle_at}.
- assigned_bundle(session, instance_id, bundle_id): возвращает только актуальную опубликованную назначенную версию, иначе None; используется checkout.
- tick(sessions): один ограниченный фоновый шаг календаря/распределения, без пустого polling-дефицита. Не запускать при Hello pressure.
- trigger_allocation(session, program_id): объединённый durable trigger после публикации/освобождения/возобновления.

Monthly00:00 Europe/Moscow; eligibility по истории на границу, instance не существовавший на границе не получает месячный пакет. Цикл unique(instance,activation|YYYY-MM). Выдавать доступную часть, 0 допустим с видимым дефицитом и без доступных продаж; остаток ждёт публикации. Старые комплекты сохраняются. Paused/error удерживают контент, не получают новые назначения; пропущенные paused месяцы не догонять. При resume продолжается уже существующий дефицит, новый activation не создавать.

Свободные прежде повторных между экземплярами; внутри экземпляра дубликатов нет. Учёт использования включает удержанные paused/error назначения. Среди ботов с долгом выбирать минимум уникального контента, случайный tie. Среди занятых комплектов — минимум использований. Уведомление на каждый вынужденный повтор с bundle/bot/uses/other_bots/deficit/recommended_new. Никакой автоматической отправки видео при назначении.

## Командные API (одна бизнес-логика Mini App/admin)

Существующие /api/admin/v1/partners/... и новые /api/v1/team/... имеют одинаковые resource DTO. Team использует свою Telegram-сессию/CSRF, admin — проверенный SSO/proxy proof плюс явную привязку сотрудника. Наличие SSO-группы само не даёт права Partners. Суперадмин задан конфигурацией, не первый вошедший.

GET /session и POST /session/telegram дополнить {owner_allowed:boolean,permissions:string[],is_super_admin:boolean,ledger_mode:'test'|'live'}; существующие owner/csrf_token/is_test сохранить. Сотрудник вне owner allowlist может войти только в Team; owner APIs по-прежнему требуют allowlist.

Permissions: content.view, content.edit, content.publish, content.archive, content.delete, pricing.manage, bots.manage, analytics.view, payouts.manage, programs.manage, texts.manage, access.manage. Суперадмин имеет все; положительные индивидуальные флаги, никаких предустановленных должностей. Отзыв проверяется на каждом запросе.

Дополнения ресурсных API:
- GET /catalog -> Page<{id,title,description,media_id,media_ids:string[],preview_url,preview_urls:string[],state,sort_order,revision,publication_version,price_usd:string|null}>.
- POST /catalog {title,description?,media_ids:string[],sort_order?}; legacy media_id принимается как один файл. PATCH /catalog/{id} {title?,description?,state?,sort_order?,revision,reason}; видео не меняет.
- PATCH /catalog/{id}/price {price_usd,revision,reason}, permission pricing.manage.
- GET /assignments?page=1&bot_id= -> Page<{id,instance_id,bot_id,bot_title,bundle_id,bundle_title,cycle_key,assigned_at,revoked_at}>; доступ content.view.
- GET /cycles?page=1&bot_id= -> Page<{id,instance_id,bot_id,cycle_key,target,assigned,deficit,status}>; доступ content.view.
- GET /notifications?page=1 -> Page<{id,kind,created_at,message,details}>; без read/resolved статусов, доступ content.view. Чувствительные финансовые детали скрывать без analytics.view.
- GET /members -> {items:[{telegram_id,sso_username,permissions,active,revision,is_super_admin}]}; PUT /members/{telegram_id} {sso_username?,permissions,active,revision,reason}, access.manage; защищённого root нельзя менять/отключать.
- GET /settings -> {stars_usd_rate:string|null,revision,minimum_payout_usd:'10.00',payment_environment:'test'|'live',stars_enabled,crypto_pay_enabled}; PATCH /settings {stars_usd_rate,revision,reason}, pricing.manage.
- POST /bots/{id}/actions: owner action DTO {action,revision,program_id?}, bots.manage.

Page размер25. Изменения: Idempotency-Key, revision409, reason/audit, никаких storage keys в клиентском вводе. Права на публикацию/архив/удаление проверять отдельно от редактирования.

## Платежи и выплаты

Settings root добавляет: payment_environment='test', stars_enabled=False, crypto_pay_enabled=False, crypto_pay_api_token='', crypto_pay_api_base_url='https://testnet-pay.crypt.bot', payment_support_username='', payment_terms_url='', default_ledger_mode='test'. Secret repr=False. Дополнительные необходимые имена согласовать до изменения.

Учётный Stars rate хранится в FinanceSettings с revision; это нетто USD/Star, не подтверждённые доллары. Базовая цена USD; Stars ceil(price/rate). Snapshot валюты/цены/курса/долей/owner/bot/instance/buyer/bundle/publication_version в заказе. Комиссия Stars неизвестна -> nullable в публичном ответе, не выдавать её за фактический0. Счёт Crypto USD, USDT/TON, фактическая комиссия и курсы из проверенных provider данных. 75% нетто ROUND_HALF_UP до цента, platform=net-owner.

Новые payment helpers:
- Stars merchant во всех provider calls — только settings.interface_bot_token; bot_id заказа означает атрибуцию клиентского бота. Квитанции приходят на central /webhooks/owner (trusted bot_id=None), клиентский token при отключении не сохранять. Realm из фактического telegram_test_environment сохраняется в source payment:stars:MODE:merchant до commit; worker передаёт ingress_is_test явно, settings нового запуска его не меняют.
- process_update(session,settings,keyring,update)->bool: central Stars pre_checkout/successful_payment/refunded_payment до owner allowlist; без медленного внешнего HTTP, durable ответы answerPreCheckoutQuery через Outbox. Deadline <10s. По недоступному заказу отказ, действительную оплаченную квитанцию не терять при detach/archive.
- process_callback(session,settings,keyring,event,update)->bool: checkout callbacks по существующему серверному заказу, только bound buyer/bot; обычные покупательские меню не создавать.
- tick(sessions,settings,telegram,keyring)->bool: один bounded шаг invoice creation/crypto verification/reconciliation/refund/payout. Работает при остановке фона. I/O вне длинных DB-транзакций.
- payments.router: /webhooks/payments/crypto; HMAC raw body + durable приём commit до200, получение verified Invoice через API перед начислением. Поддержать запоздавшие подписанные retries; периодическая сверка.
- create_order(session,*,bot_id,buyer_telegram_id,bundle_id,provider,settings,idempotency_key,buyer_username='') — внутренний server-only helper для адаптера ПП/закрытых тестов; ключ8–128символов и snapshot повторяемого заказа обязательны. Не открывать неавторизованный endpoint начислений.

Все доходы/балансы/выплаты разделяются is_test; legacy остаётся true. services.balance/dashboard/etc получают is_test с defaultTrue для совместимости. app API mode=test|live default settings.default_ledger_mode. Sale/Payout DTO добавить provider, original_currency, original_amount, valuation_kind, rate_snapshot, gateway_fee_usd nullable, is_test; unknown fee не подставлять0. Эквивалент Stars учитывается отдельно от фактическогоUSD.

Provider подтверждение -> Sale+owner Ledger+доменное событие атомарно. Unique provider reference; один order не даёт две продажи. Второй charge сохранять как overpayment/refund/reconcile. Не терять оплату после смены/отключения instance. RUB mock всегда is_test, callback покупателя оплату не подтверждает. Topup != content sale.

Real payout >=10 USD; owner TelegramID, операционное одобрение, reserve атомарно, Crypto Pay transfer USDT с постоянным spend_id. При неизвестном исходе getTransfers(spend_id), резерв не освобождать. paid только по verified transfer. Без повторного удержания25%. Флаги выключены без credentials/terms/support; боевые переводы в разработке не делать.

## Проверка и интеграция

Отдельные local PostgreSQL DB: content=gramly_partners_content_test, payments=gramly_partners_payments_test, root=gramly_partners_integration_test; общий localhost55439, user partners_test. Не запускать destructive suites на одной БД одновременно. Root добавляет все новые модели к Base.metadata и миграции после стабилизации моделей. Агенты не коммитят общие файлы, не меняют progress. Никаких production/облачных/реальных денежных действий.

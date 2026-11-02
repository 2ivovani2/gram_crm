# GramlyPartners v1 — контракт реализации

Статус: согласован для закрытого mock-контура, 02.11.2026. Изменения согласует основной агент.

## Изоляция и запуск

Пакет `services/partners/src/gramly_partners`, Python/FastAPI/SQLAlchemy/Alembic. Отдельная БД и ключи; не импортировать глобальные настройки/DB Hello. Базовые криптографические и Telegram helpers допустимо переиспользовать без побочных эффектов. ENV только `PARTNERS_*`. API entrypoint `gramly_partners.main:app`, worker `python -m gramly_partners.worker`; порт 8080. `/health/live`, `/health/ready`, `/metrics`.

Закрытый контур: `pilot_owner_ids` (Telegram IDs), публичный вход другим владельцам показывает недоступность пилота. Платежи и выводы только `is_test=true`, без реальных переводов. Программа `circles`, категория `adult`, имя «Кружки»; в кабинете явно указан тестовый режим. Публичные покупательские сценарии отсутствуют.

## API владельца

Префикс `/api/v1`, отдельная cookie `gramly_partners_session`, CSRF `gramly_partners_csrf`, заголовок `X-CSRF-Token`. POST `/session/telegram` body `{init_data:string}` -> `{owner:{id,telegram_id,first_name,username},csrf_token,is_test:true}`. GET `/session` тот же ответ; DELETE `/session` logout. InitData проверять токеном Partners, сроком и allowlist. Не доверять owner_id из клиента.

- GET `/programs` -> `{items:[{id,slug,name,description,category:{slug,name},is_available,revision}]}` (только доступные).
- GET `/bots` -> `{items:[Bot]}`; Bot `{id,telegram_id,username,title,status,program_id,program_name,revision,last_error_code}`. Статусы `connecting/active/paused/error/detaching/detached`.
- POST `/bots/{id}/actions` body `{action:'pause'|'resume'|'switch'|'detach',revision,program_id?}` -> Bot. Подключение токеном только owner-бот.
- GET `/dashboard?bot_id=&date_from=YYYY-MM-DD&date_to=YYYY-MM-DD&group=day|week|month|quarter` -> `{is_test:true,currency:'USD',period:{date_from,date_to,timezone:'Europe/Moscow'},today:Totals,totals:Totals,balance:{available_usd,reserved_usd},series:[{date,sales_usd,owner_income_usd,conversion_percent}],bots_count}`. Totals `{sales_count,sales_usd,owner_income_usd,conversion_percent,started_users,buyers}`. Денежные/процентные значения строки, неизвестная конверсия null. date_to включительно в UI, на сервере полуоткрытые UTC границы. Без периода — текущий московский месяц. В серии конверсия когортная за каждый bucket с обеими датами внутри bucket; totals — за весь выбранный период.
- GET `/sales?bot_id=&date_from=&date_to=&page=1` -> Page<Sale>; Sale `{id,created_at,bot_id,bot_title,program_name,buyer_username,gross_usd,gateway_fee_usd,owner_income_usd,platform_income_usd,status,is_test}`.
- GET `/payouts?page=1` -> Page<Payout>; POST `/payouts` body `{amount_usd}` -> Payout. Payout `{id,created_at,amount_usd,status,is_test}`. Состояния `requested/processing/paid/rejected`. Только тестовые средства; повтор одной заявки не резервирует дважды.
- GET `/faq` -> `{items:[{id,question,answer,revision}]}`. Форматированный текст отображать безопасно, без raw HTML.

Page<T> = `{items:T[],total,page,page_size}` (page_size 25). Mutations требуют `Idempotency-Key` и сохраняют результат+hash в БД; другой body с тем же ключом ->409. Revision conflict ->409. Ошибки `{detail:string,request_id?:string}`. Серверные ошибки никогда не содержат Telegram token/сырой update.

## Admin API

Префикс `/api/admin/v1/partners`, за проверяющим SSO-прокси, отдельная проверка группы, Origin и `X-Gramly-Admin-Request:1` для mutations. Заголовкам SSO доверять лишь при закрытом сетевом доступе. Mutations требуют idem key и audit actor/reason/resource/result. Summary не включать в обязательный bootstrap Hello.

- GET `/summary` -> `{is_test:true,owners_count,bots_count,active_bots_count,sales_count,sales_usd,owner_income_usd,platform_income_usd,pending_payouts,queue_depth}`.
- GET `/owners`, `/bots`, `/sales`, `/payouts` -> Page (owners `{id,telegram_id,first_name,username,bots_count}`, bots также owner_id).
- POST `/payouts/{id}/actions` body `{action:'approve'|'reject',reason}` -> Payout; approve завершает исключительно mock-выплату.
- GET `/programs` -> `{items:[Program]}`; PATCH `/programs/{id}` `{name,description,instructions,is_available,owner_share_bps,revision,reason}` -> Program. Owner доля snapshot при продаже; программа должна иметь доступный runtime adapter для active вне пилота.
- GET `/faq`; POST `/faq` `{question,answer}`; PATCH `/faq/{id}` `{question,answer,revision,reason}`.
- GET `/catalog` -> Page<Content>; POST `/catalog` `{title,media_id,sort_order}`; PATCH `/catalog/{id}` `{title,state,sort_order,revision,reason}` -> Content. Content `{id,title,media_id,preview_url,state,sort_order,revision}`; state `draft/published/archived`.
- POST `/media` multipart `file` -> `{id,preview_url,size_bytes,content_type}`; GET `/media/{id}` authenticated preview. Максимум 20MiB, только проверенное MP4, собственный keyspace, opaque media ID; не считать MPEG4 автоматически готовым к Telegram video_note.
- POST `/mock/sales` `{bot_id,buyer_telegram_id,buyer_username?,gross_usd,gateway_fee_usd,started_at?,paid_at?}` -> Sale. Синтетический запуск и оплата маркируются test; доступ только admin, ни один клиентский callback не подтверждает оплату.

## Деньги и отчёты

USD integer cents/Decimal, не float. gross>0, 0<=fee<=gross. owner_share_bps default7500; owner=ROUND_HALF_UP(net*share/10000), platform=net-owner. Уникальные provider refs и атомарная запись sale+ledger. Append-only проводки, reserve/release и mock-paid идемпотентны; недостаток баланса ->409. Настоящие и тестовые суммы не объединять. Периодный start — distinct(bot,user) среди событий start внутри периода, не только первый-ever start; buyer должен иметь start и paid в том же периоде. История прежней программы хранит snapshot.

## Runtime между направлениями

Основной агент реализует `main.py`, `webhooks.py`, `worker.py`, `bot.py`, `telegram.py` и согласует конкретные queue entities с backend-агентом до записи общих файлов. Backend-агент владеет settings/db/models/migrations/auth/services/app_api/admin_api/media и тестами этих областей. UI-агент владеет Partners frontend, интеграцией admin/landing и browser tests; инфраструктурный агент — `infra/kubernetes/apps/partners`, образ/CI/ops recovery (не основной main и не Dockerfile backend без согласования). Общий progress файл меняет только основной агент.

Webhook URLs: `/webhooks/owner` и `/webhooks/clients/{bot_id}`. Секрет передаётся только заголовком `X-Telegram-Bot-Api-Secret-Token`, не в пути или query: ingress access log не должен получать credential.

Финансовые и пользовательские операции не выполняются в HTTP webhook. Telegram send с неоднозначным timeout не повторяет бизнес-операцию и не заявляется exactly-once доставкой. Потеря токена/401 отключает повторную обработку конкретного бота и требует действия владельца. Снятие webhook только если он всё ещё принадлежит Partners.

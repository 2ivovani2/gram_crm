# GramlyPartners: рабочий покупательский проход первого production-выпуска

04.11.2026. Пользователь разрешил максимум доступной реализации и выпуск. Сохраняем текущую проверенную финансовую модель цены целого комплекта из№88; не подставляем неизвестные цены пакетов/курс/комиссии. Пакеты просмотров, кошелёк и награды за задания референса остаются явно незавершёнными. RUB mock не подтверждается покупателем. Администрирование только hello-admin. Новые приложения/ресурсы исключительно Partners.

## Разделение файлов

- buyer: buyer_models.py, buyer.py, tests/test_buyer.py. Не менять worker.py/bot.py/models.py/main.py/Alembic/config.py или существующие платежи; сообщить точные hooks root.
- notices: buyer_notifications.py (своя модель), tests/test_buyer_notifications.py. Не менять общие файлы; сообщить hooks root.
- root: models registration, Alembic0004, общий worker/bot/Telegram integration, config, CI/images/staging/promotion, checklist.
- infrastructure: текущий новый CNPG/backup/staging DB без приложения и дополнительного бюджета.

## Buyer

- async handle(session, settings, keyring, event, update) обрабатывает только private chat, actor == chat.id >0, active bot и текущий ProgramAssignment. Source bot.client_event вызывает handle после существующего StartEvent учёта (учёт сохранить). Старые pay: callbacks могут по-прежнему обрабатываться payments.process_callback.
- Меню: Каталог, Мои покупки, Профиль, FAQ, Поддержка; inline с Premium registry и fallback через имеющийся transport. /start даёт рабочее меню вместо заглушки. Никаких административных функций покупателю.
- Каталог: только assigned_bundle текущего экземпляра, published/current publication_version, bounded pagination, escaped названия/описания. Цена из существующего CatalogItem.price_cents; без цены недоступна покупка. Новый checkout только Crypto Pay по последнему решению пользователя; недоступную оплату честно обозначить. Исторические Stars receipt/refund продолжают сверяться.
- Создание заказа: existing payments.create_order. Idempotency по inbound update/callback + instance; actor/bot/instance проверены сервером. Сразу ответ «Счёт готовится» + pay:order callback. Provider worker сам создаёт URL. RUB покупатель не может сам подтвердить. Не создавать внешних счетов в тестах.
- BuyerGrant: order_id unique FK, bot_id,instance_id,buyer_telegram_id,bundle_id,publication_version,is_test,revoked_at,created_at. Никакого доступа чужому bot/instance/buyer или test/live.
- async tick(sessions,settings,keyring) делает один ограниченный idempotent шаг PaymentDomainEvent(status=pending), row lock SKIP LOCKED. purchase_confirmed -> grant + persist Outbox text/media intents + status done в одной транзакции. refund event -> revoke + статус done. Невозможность выдачи после detach/archive/version change сохраняет платёж/историю, создаёт одно TeamNotification, не выдаёт контент. Уже полученные файлы не отзываются.
- Отдельная выдача из «Мои покупки»: только действующий grant + актуальный assigned_bundle/version. Отправки sendVideoNote: trusted encrypted payload {chat_id,media_id,grant_id}; только media из этого bundle. Outbox duplicate intent внутри повторно доставленного webhook предотвращает Inbox receipt. Root добавит реальный multipart transport, повторную проверку grant перед отправкой и ambiguous-send handling для sendVideoNote.
- Предоставить async media_for_delivery(session,settings,bot,chat_id,payload) -> Media|None, с полной проверкой grants/current instance/publication/принадлежности media и realm. Запросы bounded.
- Профиль/покупки не называют отсутствующий кошелёк рабочим. FAQ/terms/support из существующих настроек/таблицы, без придуманных контактов. Нет notification владельцу о каждой продаже.

## Buyer notices

- Наблюдение референса: магазин00:44 -> уведомление00:47; лента01:02 -> уведомление01:05. Первая версия: один timer180с после каждого private взаимодействия; новый inbound меняет generation и переносит due. После отправки повторов до следующей активности нет. Не утверждать совпадение всего закрытого алгоритма.
- Model BuyerNotificationState: id, bot_id,instance_id, telegram_user_id, is_test; unique(instance_id,telegram_user_id,is_test); opted_out, generation, last_activity_at, due_at nullable, created_at. Серверное event.created_at — время активности. Старый queued inbound не должен откатывать last_activity_at.
- async record_activity(session,settings,bot,instance,event,update) проверяет private/actor, upsert + lock, меняет generation, планирует +180с. /stop и notice:off сохраняют opted_out и очищают due; /notifications или notice:on снова включают. /start сам по себе не сбрасывает явно сделанную отписку.
- async tick(sessions,settings,keyring): один bounded due-state с SKIP LOCKED, active/current instance + не opted_out + существует доступный опубликованный assigned content. Создать Outbox sendMessage с notification_state_id/generation; unique pair даёт один intent на generation. Затем очистить due. Если контента нет — завершить timer без бесконечного polling; следующий inbound может поставить новый.
- Текст честный: «Продолжим просмотр? 👀 Ваша подборка кружков ждёт.» Кнопки «Открыть каталог» (buyer:catalog) и «Больше не напоминать» (notice:off). Не выдаём автоматическое сообщение за личную переписку или персонально присланное видео.
- Root добавит Outbox notification_state_id FK nullable + notification_generation nullable + unique pair. async eligible(session,settings,row,payload)->bool проверяет state generation/opted_out/bot current instance/realm и pending новые client Inbox для этого actor (created_at>last_activity_at); cancelled если устарело. Перед реальной отправкой перепроверить.
- При Hello pressure планировщик/notice outbox не выполняются; interactive/owner/precheckout/financial reconciliation продолжаются. Нормальные Outbox имеют приоритет выше notices. Никаких новых Hello таблиц/процессов/перезапусков.

## Проверки

Отдельные локальные *_test БД: buyer=gramly_partners_buyer_test, notices=gramly_partners_notices_test; Postgres owned /private/tmp/gramly-partners-pg-20261102:55439, роль partners_test, driver asyncpg. Агенты могут использовать отдельные DB, но согласовать start/stop процесса: root держит PG до завершения обоих направлений. Не запускать destructive suites на общей БД. Модели metadata register выполняет root; до этого агент может import own modules в своих тестах.

- Buyer: приватность/экранирование/пагинация, недоступный и чужой комплект, idempotent order/receipt consumption, realm, refund/detach/archive/republish, media tampering, repeated domain events, pending provider status. Сохранять деньги при недоступной выдаче.
- Notices:180с граница, activity reset, single per generation, old activity, duplicate/concurrent tick, /stop и /start, stale intent, instance switch/detach/pause, no content, pending newer inbound. Не считать их SLO/load test.

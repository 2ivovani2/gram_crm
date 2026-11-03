# GramlyPartners — прогресс реализации

Обновлено: 03.11.2026 23:48, Минск. Этап: повторное ревью релиза перед добавлением согласованной ёмкости и staging.

## Сейчас

- Лимит Vultr подтверждён в аккаунте: $450/месяц. 03.11 создан ровно один новый пул `gramly-partners`, 3×`vhp-4c-8gb-amd`, fixed size 3, $144/месяц; консоль показала «New Node Pool created!». Старый пул не менялся. Все три новых узла Ready без MemoryPressure/DiskPressure; `gramly.tech/partners-capacity=approved` установлена только им. CI runner перенесён на `gramly-partners-c4b8879d611d` и готов3/3; DB/PVC и Partners rollout пока не выполнялись. Подтверждение: `/private/tmp/gramlypartners-nodepool-created-20261103.jpg`.
- Повторное ревью `3235d2b0..c091ab88` завершено: 106 изменённых файлов, все 71 source-файл security inventory просмотрены. Codex Security scan `2761054b-6604-4ac2-8468-7c44a4a36a58` sealed: одна Medium/P2 находка справедливости очереди. Воспроизведение нагрузки не выполнялось; статическая проверка и конечный regression для исправления. Отчёт: `/Users/zhopniy_vlom/.codex/state/plugins/codex-security/scans/gramlypartners-release-20261102/c091ab886f66f0edc93ff49451b7133fa6ef0c2e_20261103T200139Z_ovsrxk3t/report.md`.
- Исправлены в release checkout, проверка в работе: приоритет удаления внутри справедливого обхода источников; owner webhook принимает `pre_checkout_query`; migration Job имеет отдельный DB-only egress; migration0002 допускает повтор после частично созданных/invalid concurrent indexes; неподтверждённый Stars refund создаёт одно уведомление команды и безопасно сверяется; страницы админки сбрасываются при смене live/test. Проверено: 117 PostgreSQL-тестов (56core/18content/43payments), 15 offline ops, 47browser. После merge main `d4c9a349` повторно прошли tsc/build и42browser, включая подключения Hello. Логи `/private/tmp/gramlypartners-regression-20261103.log`, `/private/tmp/gramlypartners-browser-20261103.log`, `/private/tmp/gramlypartners-merged-frontend-20261103.log`.
- Перед promotion включаются свежие изменения main: Hello #232/#233/#234, включая исправление подключения бота. Нельзя выпускать shared frontend из старого base поверх действующего Hello.

- Owner-аватар установлен в @GramlyPartnersBot 03.11 через Telegram Bot API; getUserProfilePhotos подтвердил новое фото. Оригинал пользователя сохранён в `frontend/welcome/public/partners/owner-avatar.jpg` (JPEG 1254×1254). Webhook не менялся.
- Готов код №88: неизменяемые комплекты, экземпляры и месячные циклы, частичные пакеты до 15, пополнение дефицита, персональные права, Stars/Crypto Pay и RUB-mock. Покупательский каталог, задания, лайки и выдача купленных видео остаются следующим ТЗ.
- Деньги: центральный получатель Gramly; Stars — учётная USD-оценка с авансированием доли владельца; 75% нетто без второго удержания при выводе; реальный USDT-вывод от 10 USD после одобрения. Тестовые и реальные записи разделены. Боевые флаги выключены; реальных счетов и переводов при разработке не создавали.
- Основной агент независимо подтвердил **108 backend-тестов** на отдельных PostgreSQL16 БД: 55 API/runtime/права, 18 распределение, 35 финансовые протоколы. **14 offline ops-тестов** также прошли. Миграция 0002→0003 сохранила старые медиа/тестовые финансы и immutable ledger; Alembic check не нашёл расхождения моделей.
- UI: независимо повторены **39/39 Chromium-сценариев** (32 Partners/Team + 7 регрессий Hello), TypeScript и production build. Браузерные проверки используют synthetic fixtures; реальный API browser smoke №88 не проводился. Визуально просмотрены 390/430/1440 px в обеих темах, длинные названия, конфликты, неполные пакеты и получатель выплаты. Новый дизайн сохраняет баланс, график и компактные формы; Team доступен по индивидуальным правам, SSO сам по себе их не выдаёт.
- 21st: ранее просмотрены Balance Chart, Finance Bento, Financial Dashboard; использованы существующие Lumen и брендовые токены. Scoped 21st review: 0 findings, scoped premium audit: 0. Полный strict audit отметил один существующий textarea-маркер вне Partners (`bot-audience-settings.tsx:96`); этот Hello-файл не менялся.
- Независимое денежное ревью: закрыты смешение Stars realm, бесконечная сверка брошенных счетов и перезапись paid/refunded при гонке polling. Realm берётся из фактического Telegram transport и сохраняется при admission. Ruff и Bandit high прошли. Build успешен с предупреждением о чанке main больше 500 KB.
- Бюджет: ровно три новых узла + 40 ГиБ DB-дисков, ожидаемо $148/месяц до налогов, потолок $150. Новые S3-подписки и дополнительные staging/recovery-диски не согласованы. Пользователь отклонил дополнительный recovery-диск; подготовлен emptyDir recovery tooling, реальное восстановление ещё не проверено.
- Не пройдены: удалённый зелёный CI, Docker images/promotion, staging и провайдерские sandbox-проверки, общий нагрузочный тест с Hello, physical backup restore/failover, контролируемая боевая оплата/выплата и сутки наблюдения. До включения требуются собственные credentials Partners, явная привязка суперадминистратора, утверждённый курс Stars, terms/support и все release gates.
## Общий чеклист

- [x] Прочитано ТЗ №87, зафиксированы уточнения.
- [x] Завершён первичный аудит backend, UI и инфраструктуры.
- [x] Просмотрены Telegram-референсы и подобраны направления через 21st.
- [x] Зафиксированы контракты API, модели и миграции (0001/0002 и совместимая 0003).
- [x] Реализованы backend и owner-бот; проверены локально, реальный Telegram ещё не подключён.
- [x] Реализованы Mini App и раздел hello-admin; проверены локально.
- [x] Реализованы каталог кружков и тестовые финансовые операции; внешние S3/Telegram проверки впереди.
- [x] Обновлён лендинг; оба продукта и все 14 уроков сохранены.
- [x] Реализовано №88 в коде и локально проверено; реальные провайдеры ещё не подтверждены.
- [ ] Подготовлена и проверена реальная инфраструктура и мониторинг.
- [ ] Пройдены интеграционные, нагрузочные и отказные проверки.
- [ ] Выполнены staging, закрытый production-пилот и наблюдение.

## Проверяемые задачи

| ID | Задача | Статус | Ответственный | Зависимость | Результат / доказательство |
|---|---|---|---|---|---|
| A89 | Повторное ревью всех изменений релиза | готово | основной агент + независимые ревьюеры | `c091ab88` | 71/71 source inventory; sealed scan, одна Medium/P2; функциональные блокеры исправлены и проверяются |
| I89 | Проверка лимита/цены, создание 3 новых нод и 40Gi DB | на проверке | основной агент | A89 + фактический лимит Vultr | пул3×4CPU/8GB Ready ($144); CI перенесён, 40Gi DB ещё не выделены |
| C1 | API, авторизация, денежные типы и состояния | готово | основной агент | аудит | docs/gramlypartners-contract.md; контракт передан агентам |
| B1 | Сервис, модели и миграция | готово | partners_backend_build | C1 | 42 tests; Alembic upgrade/check в изолированной PostgreSQL16 |
| B2 | Encrypted inbox, lease, worker и owner-бот | готово | основной агент | B1 | lease/replay/fairness/order/unknown-send regression; encrypted receipts |
| B3 | Подключение и жизненный цикл клиентского бота | готово | основной агент | B1/B2 | полный mock workflow token→configure→sale→payout→detach |
| B4 | USD-ledger, mock-платежи, выплаты и отчёты | готово | partners_backend_build | B1 | concurrent sale/payout, immutable ledger, period boundaries |
| B5 | Admin API, медиа и каталог | готово | partners_backend_build | B1 | 6 media tests; configured concurrency, timeout, opaque UUID |
| U1 | Mini App и фиолетовая тема | готово | partners_ui_build + основной агент | C1 | финальный balance-first дизайн; 15 Partners tests; TypeScript/build; 390/430/1440, обе темы |
| U2 | Изолированный раздел hello-admin | готово | partners_backend_build + основной агент | C1 | Lumen/Hello shell; 12 admin tests в 3 engines + 7 регрессий Hello; lazy/render failure isolation |
| U3 | Лендинг и deep link | готово | основной агент | C1 | 14 Django tests; 14 lessons / 1 player; 390/430/1440 без overflow и JS errors; закрытый доступ |
| I1 | Workloads, CNPG, секреты и маршруты | на проверке | partners_infra_build | C1 | код готов; проверяется чистая release-ветка / реальный rollout не выполнялся |
| I2 | CI, Docker Hub, метрики и recovery | на проверке | partners_infra_build | I1 | код готов; проверяется чистая release-ветка / реальный rollout не выполнялся |
| V1 | Интеграция, регрессия Hello, security checks | на проверке | основной агент | B*/U*/I* | локальные suites/build/audit зелёные; удалённый CI ещё не запущен |
| V2 | Staging, нагрузка и backup restore | заблокировано | основной агент | V1 + ёмкость | лимит450 подтверждён; пул3/3Ready; provider/restore/load gates впереди |
| R1 | Закрытый production-пилот и сутки наблюдения | не начато | основной агент | V2 | — |
| C88 | Контракты и совместимые миграции №88 | готово | основной агент | C1 | контракт №88; legacy upgrade и Alembic check прошли |
| B88 | Комплекты, циклы, распределение и события | готово | partners_infra_build + основной агент | C88 | 18/18 PostgreSQL tests; частичные пакеты, pause/history, competition |
| F88 | Платёжные адаптеры, возвраты, выплаты и раздельный ledger | готово | partners_backend_build + основной агент | C88 | 35/35 protocol tests; реальный provider I/O ещё не выполнялся |
| A88 | Персональные права, сессии, общие API, runtime | готово | основной агент | C88 | 55/55 API/runtime tests; отзыв прав, CSRF, protected root, urgent lane |
| U88 | Командная Mini App и hello-admin | готово | partners_ui_build + основной агент | C88 | 39/39 Chromium; TypeScript/build; обе темы и 3 ширины |
| V88 | Локальная интеграционная и отказная регрессия №88 | готово | основной агент | B88/F88/A88/U88 | 108 backend + 14 ops + 39 browser; изолированные БД/fixtures, без реальных провайдеров |

Статусы: `не начато`, `в работе`, `на проверке`, `готово`, `заблокировано`. Код без успешной проверки остаётся «на проверке». Отчёт агента сам по себе не доказывает готовность. Общий файл обновляет основной агент.

## Границы

- Название GramlyPartners; Hello → View → Partners.
- Общий каталог, отдельные пользователи/финансы/доступ по ботам.
- №88 расширяет реализацию реальными Stars/Crypto Pay и выплатами; RUB остаётся mock. Боевые флаги пока выключены; настоящие переводы в ходе разработки не выполняются.
- Покупательские сценарии «Кружков» — следующее ТЗ.
- Разрешены 3 узла + 40 ГиБ до $150/месяц до налогов. S3-подписки не согласованы; дополнительные recovery-диски отклонены.
- Существующие незавершённые правки Hello не откатываются и автоматически не выпускаются.

## Доказательства локальной проверки

- Рабочая ветка выпуска: `codex/gramlypartners-pilot`, checkout `/private/tmp/gramlypartners-release-20261102`; база main `3235d2b0`. Старые незавершённые правки Hello из исходного checkout не включаются.
- Визуальное превью на synthetic-данных: `/private/tmp/gramlypartners-preview-20261102/`.
- Редизайн №87 на synthetic-данных: `/private/tmp/gramlypartners-redesign-20261102/final/`; лендинг и responsive-замеры — в родительском каталоге.
- Причина отказа Vultr: `/private/tmp/gramlypartners-vultr-limit-20261102.jpg`.
- Остаточный риск: между Hello и Partners пока нет общей атомарной регистрации Telegram ID; для закрытого пилота используются отдельные новые клиентские боты.
- Object Storage, срез 02.11.2026: 258/1000 GB unarchived и 412/1000 GB bandwidth; существующий Standard $18/месяц. Новая подписка на этом срезе не требуется; credentials/права/реальные backup не проверены.
- Баннер owner-бота: отдельный тёмный `owner-banner-v1.png` с Cubigator и фиолетовым акцентом; три inline-кнопки остаются действиями Telegram.
- Черновой [PR #231](https://git.gramly.tech/gramly/gram_crm/pulls/231) создан с `[skip ci]`: нагрузка удалённого CI отложена до новой ёмкости. Это не зелёный CI; перед promotion нужен прогон без skip и все реальные gates.

## Артефакты №88

- UI и результаты QA: `/private/tmp/gramlypartners-task88-ui/final/`, `/private/tmp/gramlypartners-task88-ui/verification.json`.
- Независимый browser run: `/private/tmp/gramlypartners-task88-root-ui/` (39/39).
- Проверка миграции: `ops/partners/check_legacy_upgrade.py`; CI запускает отдельные content/payments БД.
- Подробный контракт: `docs/gramlypartners-task88-contract.md`; runtime/provider настройки — `services/partners/README.md`.
- Локальные проверки не подтверждают пиковую нагрузку, фактический провайдерский settlement или production SLO.

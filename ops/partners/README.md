# GramlyPartners: изолированный выпуск

> Статус ниже относится к подготовке 02.11.2026. Production и три новых узла уже
> запущены; прежний purchase blocker не актуален. Текущие результаты:
> [прогресс](../../docs/gramlypartners-progress.md),
> [резервы и общий SLO Hello/Partners](../../docs/welcome/business-performance-2026-11-04.md).
> Перед новым выпуском применить общие PriorityClass из
> `infra/kubernetes/platform/scheduling/priorities.yaml`; изменения БД/CI проводить
> отдельно от прикладного rollout. Не повторять provisioning по старому статусу.

Фактическая подготовка 04.11.2026: три новых approved/Ready узла созданы. Приватный S3 gateway 2/2 и внутренние TLS-сертификаты Ready; три отдельных bucket находятся в существующей Vultr S3-подписке. Новая CNPG-пара 2/2 использует ровно два 20Gi retained PVC. Required synchronous replication, отдельные production/staging роли и логические БД, первый physical base backup и WAL archive проверены. Публичное приложение, physical restore/WAL replay, failure/load gates и image promotion требуют отдельных проверок; готовность инфраструктуры не заменяет эти gates. Partners не включён в общий production overlay Hello.

## Согласованная ёмкость и стоимость

Первичный аудит 01–02.11.2026 обнаружил 81–89% занятой allocatable RAM на четырёх узлах и PostgreSQL Hello около лимита 1GiB. На этот запас нельзя рассчитывать для нового сервиса.

План полного Partners: API2 + worker2 + web2 + CNPG2 + S3 gateway2. Суммарно около 1.80 CPU / 3.25GiB requests и 8.2 CPU / 7.375GiB limits с backup-sidecar и S3 gate, без миграционного Job и системных DaemonSet. Namespace quota ограничивает потолок 9 CPU / 8GiB limits, 3 CPU / 5GiB requests, 40GiB PVC. Это бюджет манифестов, а не подтверждённая пропускная способность. После finite real-S3 probe наблюдалось 168–179MiB RAM на Java broker и 2MiB на nginx; полное совместное потребление ещё измеряется.

Согласованный новый пул — три узла по 4 vCPU / 8GB, чтобы после потери одного оставались два узла для обязательного CNPG anti-affinity. Узлы gramly-partners-914508c8e54d, gramly-partners-c4b8879d611d и gramly-partners-d43d11a9d35e проверены Ready и помечены gramly.tech/partners-capacity=approved. Label не резервирует CPU/RAM от других workload: учитывать CI pod и системный резерв. Исходные четыре узла не изменяются.

Публичный первичный источник тарифов: [Vultr plans API](https://api.vultr.com/v2/plans), проверен02.11.2026. Согласованы три `vhp-4c-8gb-amd` по$48/месяц: **$144 compute**. Этот SKU уже используется исходным пулом VKE. Ставка [Vultr Block Storage](https://blogs.vultr.com/block-storage-upgraded) — $0.10/GB/month; read-only сверка существующих PVC/CSI ID с blocks API подтвердила20Gi→`size_gb=20`. Два20Gi диска — **$4/месяц**, всего **$148 до налогов**, в пределах согласованных$150. Финальную цену подтвердить в аккаунте; исключены налоги и переменные услуги. Новая S3-подписка и дополнительные staging/recovery-диски не разрешены. Staging использует отдельную логическую БД/роль на новой Partners CNPG-паре, дополнительных40Gi ему не требуется.

Предыдущий account monthly fee limit блокировал создание пула; описание отсутствующего пула устарело: новые три узла фактически созданы. Повторное создание пула не требуется. Согласованная граница сохраняется: один новый пул 3×vhp-4c-8gb-amd без autoscaler и ровно 40Gi новых платных дисков. Новые S3-подписки и дополнительные staging/recovery PVC не согласованы.

Два синхронных экземпляра дают fail-closed запись при потере подтверждающей реплики: webhook не должен отвечать успехом до восстановления надёжного commit. Это сохраняет подтверждённые события, но не обещает непрерывную доступность записи. Измерить время переназначения PVC и восстановления реплики на трёх узлах.

## Подготовка секретов и сети

Проверка 04.11.2026: ObjectStore CRD установлен, Barman plugin v0.14.0 Ready 1/1, CNPG 1.30.0 Ready 2/2. StorageClass vultr-block-storage-retain — high_perf, Immediate, Retain; у Partners уже Bound два 20Gi PVC, дополнительных volumes не создавать. Installed CRD принял postgresql.synchronous={method:any,number:1,dataDurability:required}; actual SQL подтвердил streaming/quorum standby и synchronous_commit=on. Инфраструктурный helper ops/partners/provision_database.py --apply сохраняет существующие credentials и не создаёт другие диски. Aggregate proof: /private/tmp/partners-database-proof-20261104.json.

Секреты создаются отдельной авторизованной операцией, не через git или аргументы shell:

- `gramly-partners-postgres-app`: Kubernetes basic-auth (`username=gramly_partners`, отдельный пароль).
- `gramly-partners-runtime`: `PARTNERS_DATABASE_URL` на свой CNPG rw, interface token/username/webhook secret, versioned `PARTNERS_TOKEN_ENCRYPTION_KEYS`, JSON `PARTNERS_PILOT_OWNER_IDS`, S3 endpoint/region/bucket/credentials, `PARTNERS_TRUSTED_PROXY_CIDRS`, `PARTNERS_HELLO_REGISTRY_SECRET`.
- `gramly-partners-backup-s3`: отдельная writer identity виртуального bucket partners-backup-write, alias на выделенный gramly-partners-backups. Prefix cnpg/gramly-partners задаёт Barman; gateway ограничивает bucket, а не произвольные key prefix. Restore использует отдельную read-only identity partners-backup-read. API/worker не получают эти credentials; общий Vultr subscription key есть только в S3 broker properties.
- `gramly-partners-admin-auth`: отдельный случайный proxy proof ≥32 символов в ключе `secret`, передаётся только API как `PARTNERS_ADMIN_PROXY_SECRET`, не общему runtime/worker.
- `gramly-partners-admin-proxy` в namespace Hello: ключ `proxy-header.conf` с единственной nginx-директивой `proxy_set_header X-Gramly-Partners-Admin-Secret "<тот же proof>";`. Генерировать оператором из URL-safe случайного значения, не из пользовательского ввода; значение не печатать. Optional mount `/etc/nginx/partners-admin` и wildcard include не ломают Hello до создания Secret.
- Hello получает тот же registry credential как `WELCOME_PARTNERS_REGISTRY_SECRET` отдельным совместимым релизом. Registry используется только при подключении, не в горячем пути доставки Hello.

`PARTNERS_TRUSTED_PROXY_CIDRS` должен ограничивать доверенные прокси, а не весь кластер. Backend запускается с `--no-proxy-headers`: нельзя превращать произвольный `X-Forwarded-For` в доверенный адрес. API8080 также разрешён Partners web и observability для публичного API/метрик: CIDR и SSO-заголовков недостаточно, требуется независимый proxy proof. Публичный Partners nginx не маршрутизирует `/api/admin/`, очищает SSO-заголовки; hello-admin nginx очищает входящий proof и задаёт его только из Secret. Admin API проверяет peer CIDR, proof constant-time, группу и Origin. До пилота проверить spoofing с внешнего hostname и недоверенного pod; учитывать смену IP welcome-web при rollout.

Readiness использует только boolean `public.partners_sync_ready()`. Функция создаётся привилегированным [CNPG postInitApplicationSQL](https://cloudnative-pg.io/docs/1.27/cloudnative-pg.v1/) при bootstrap, с фиксированным `search_path=pg_catalog`; PUBLIC EXECUTE отозван, приложению разрешён только этот результат. Приложение не получает `pg_monitor`, суперпользователя или все query texts PostgreSQL. После bootstrap и восстановления проверить владельца функции/ACL и фактическую реакцию при потере sync standby.

Публичный frontend — отдельные pod с тем же immutable web image и собственным nginx ConfigMap. Общий Hello nginx содержит только ленивое разрешение Partners upstream для защищённого admin prefix: отсутствие Partners не блокирует startup Hello. `traefik-public-values.yaml` расширен явным Partners namespace; этот scoped Helm update, новый Gateway/TLS и DNS должны пройти review, а не массовый перевыкат платформы.

Telegram webhook paths не содержат секретов; проверяется `X-Telegram-Bot-Api-Secret-Token`. nginx webhook access log и uvicorn access log отключены. Telegram настроить только после проверки готовности API, staging и release gates; цель — публичный production, не закрытый пилот. Нет автоматического setWebhook/deployment в renderer или CI.

## Проверка и immutable promotion

Локальные безопасные проверки:

```bash
.venv-welcome/bin/python -m unittest discover -s ops/partners/tests -v
.venv-welcome/bin/python -m ruff check ops/partners
kubectl kustomize infra/kubernetes/apps/partners > /private/tmp/partners-base.yaml
```

`.forgejo/workflows/partners.yml` проверяет standalone backend, отдельный PostgreSQL test service, Alembic, media validator, аудит зависимостей и runtime/recovery image builds. Общий quality workflow проверяет frontend build/typecheck, Partners Playwright и Bandit. CI ничего не публикует и не выкатывает.

`render_release.py --environment staging --shared-pilot-cluster --api-image docker.io/<account>/<api>@sha256:<digest> --web-image docker.io/<account>/<web>@sha256:<digest>` выводит YAML, **не выполняет kubectl apply**. Без `--shared-pilot-cluster` staging render отклоняется, чтобы не заказать лишние диски. Staging получает отдельные namespace, secrets, Gateway и hostname, но **не** второй CNPG/PVC/ObjectStore. Его storage quota равна0. Используется отдельная БД/роль `gramly_partners_staging` на НОВОЙ Partners CNPG-паре с уже согласованными40GiB, до открытия production admission; БД Hello не используется.

До staging: подготовить basic-auth Secret `gramly-partners-staging-postgres-app` в namespace Partners, добавить роль патчем `staging-role.patch.yaml` (проверить существующий managed.roles), дождаться создания роли, применить `staging-database.yaml`, выполнить `bootstrap_staging.sql` как postgres именно в `gramly_partners_staging`. SQL отклоняет другую БД, запрещает PUBLIC CONNECT к обеим БД и выдаёт staging роли только собственную boolean readiness-функцию. В staging runtime `PARTNERS_DATABASE_URL` указывает на этот логический DB/role, endpoint `gramly-partners-postgres-rw.gramly-partners.svc.cluster.local:5432`; production credentials не копируются.

Вместо production Hello/Telegram используется внутренний `partners-dependency-stub`: registry возвращает synthetic отсутствие привязки, pressure возвращает тестовое состояние, Telegram имитирует ответы без реальных отправок. Задать отдельные synthetic interface token, пилотные ID, registry secret и keyring. Shared DB — исключительно ранний пилот до production-пользователей: после проверки выключить staging API/worker; не проводить failover/load rehearsal общего кластера при живом production admission.

Stub не имеет public route и исходящей сети. Только API/worker того же staging namespace и авторизованный port-forward могут обращаться к нему. `POST /control` принимает `{mode}`: `normal`, `telegram_429`, `telegram_500`, `telegram_401`, `telegram_timeout`, `hello_busy`, `registry_busy`; `GET /control` возвращает только режим и счётчик вызовов. В normal mock Telegram сохраняет webhook URL по synthetic bot ID, после fault позволяет проверить восстановление. Токены и payload не логируются. Production renderer никогда не добавляет этот Deployment или его URL. Реальные Telegram smoke-проверки выполняются отдельно на специально выделенных тестовых ботах после согласованной настройки, не через mock.

Сначала подготовить namespace/config/secrets/CNPG и проверить 2/2, затем выполнить только миграционный Job, дождаться его успеха и развернуть API/worker/web. Rendered Job имеет immutable image, timeout 300s и no retry. При повторе с тем же digest проверяется уже выполненный Job, а не удаляется его история. Не применять render целиком поверх активного production до этого разделения этапов.

Production render требует `--gates <reviewed.json>`. Минимальный evidence документ:

```json
{
  "api_image": "docker.io/account/partners@sha256:EXACT_DIGEST",
  "web_image": "docker.io/account/welcome-web@sha256:EXACT_DIGEST",
  "green_ci": false,
  "staging_passed": false,
  "backup_restore_passed": false,
  "failure_tests_passed": false,
  "capacity_cost_approved": false,
  "joint_load_passed": false,
  "evidence_url": "",
  "hello_slo": {
    "owner_p95_seconds": null,
    "urgent_p95_seconds": null,
    "urgent_p99_seconds": null,
    "webhook_p99_seconds": null,
    "lost_committed_events": null,
    "new_expired_greetings": null
  }
}
```

Не менять false/null без доказательства. SLO gate: owner p95≤5s, urgent p95≤5/p99≤15s, webhook p99≤0.25s, loss=0 и new expired=0. NaN или отсутствие запросов — не измеренная нулевая задержка. Renderer проверяет точные digest, конечные численные показатели и наличие ссылки на отчёт; он не заменяет review подлинности отчёта.

Отдельный observer после пилота ≥24h: queue age/depth, heartbeat, yield-to-Hello, webhook duration/error, lease recovery/dead, CNPG sync readiness, backup/WAL status, OOM/throttling/node RAM и реальные Hello SLO. Проверить фактическую загрузку Partners rules и scrape targets; label `release: kube-prometheus-stack` включён. На время ухудшения Hello приостанавливается только фоновая работа Partners, не durable приём webhook/owner replies.

## Восстановление и испытания отказов

`render_recovery.py` теперь создаёт только isolated Pod с 32Gi `emptyDir` на boot-диске нового approved узла: **никакого CNPG Cluster, PVC, ObjectStore или Service**. Namespace quota запрещает PVC. Используется отдельный pinned PG17+Barman image из Docker Hub; Barman восстанавливает physical base +WAL до явного LSN/timeline. PostgreSQL остаётся paused/read-only на Unix socket, без archiver/primary connection. Deadline 1 час, noSA, default-deny ingress, priority−100 и 34Gi ephemeral request. Согласованный scope 3 узла  + 40Gi не расширяется.

Пошаговая подготовка, отдельный build context, read-only S3 credentials и проверка synthetic marker/агрегатов: [recovery/README.md](recovery/README.md). Self-check/unit tests не являются фактическим восстановлением из S3; `backup_restore_passed` остаётся false до полноценного rehearsal. Дополнительные recovery volumes и новая S3-подписка запрещены текущими границами.

На стенде проверить восстановление schema/счётчиков/финансовых инвариантов read-only SQL с statement_timeout 2s. API/worker к восстановленной копии не подключать; полный API test suite выполняется отдельно в staging. Сравнивать агрегаты заранее зафиксированного synthetic набора; реальных токенов/сообщений в отчётах нет. Шифрование durable inbox проверить отдельным synthetic keyring с восстановленным ciphertext.

Обязательные сценарии перед отметкой gates: падение worker после commit, lease expiry, повтор webhook/payment, DB outage и восстановление, replica loss/failover, Telegram429/timeout/401, недоступный кеш/Prometheus, slow/invalid tenant, повтор payout и webhook ownership conflict. Нагрузку проводить на изолированных БД с mock Telegram/платежами и concurrent Hello; убедиться в сохранности committed событий и deadlines после восстановления.

Rollback — предыдущие совместимые immutable images, без downgrade миграций и удаления ledger. Выключить admission пилота, сохранить durable очередь; не переигрывать уже подтверждённые операции. StorageClass Retain не освобождает облачный volume после удаления PVC: завершение стенда и удаление его volumes — отдельная проверяемая, согласованная операция.

Фактически подтверждены private S3/TLS roundtrip и 52 отрицательных проверки доступа, CNPG 2/2, required synchronous replication, логическая изоляция staging и первый base backup 20261103T222336. Physical restore с replay последующего WAL, failover, совместные staging/load/SLO наблюдения и application image promotion пока не подтверждены этой фазой. Offline unit tests и backup completion не доказывают восстановление, пропускную способность или HA.

## №88: включение реальных платежей

Настройки и protocol boundaries описаны в `services/partners/README.md`. По последнему решению пользователя новые платежи — только Crypto Pay, существующее приложение и реквизиты Hello. Его provider webhook сохраняется. До включения счетов Partners развернуть совместимый фильтр подписанного `gramlypartners:<UUID>` в Hello и проверить все API-реплики. Partners сверяет свои invoice ID отдельно; новый webhook приложения не устанавливается. Ключ переносится только в runtime Secret Partners, без вывода и без копирования в web/staging. Support — как в Hello, @gramlymanager. Mainnet getMe проверен; это не подтверждённый платёж или перевод.

Новые Stars выключены и удалены из checkout/предложений/редактора курса; исторические receipts/refunds/оценки сохраняются. RUB mock не кредитует live ledger. Управление — только SSO через Hello-admin, Telegram team admin не включается; первый пользователь не получает административный доступ. Не менять transport/ключи ради остановки счетов: выключать provider flags, сохраняя сверку старых операций.

Payment admission/reconciliation продолжают работу при Hello pressure, allocation и уведомления уступают Hello. Проверить фактическую загрузку правил очередей, stale diagnostics и content deficit в Prometheus. Настоящую оплату и выплату проверяет пользователь; новые Stars smoke/rate не являются prerequisite этого Crypto-only выпуска.

После 0003 и реальных платежей откат допустим только на образ, понимающий новую финансовую схему; downgrade с удалением истории запрещён. Нельзя считать завершёнными transfer с неизвестным исходом или вручную освобождать их резерв без сверки getTransfers/spend_id. Общий restore/load и контролируемые платёж/выплата остаются обязательными release gates.

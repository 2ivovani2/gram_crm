# Physical restore без дополнительного PVC

Этот стенд читает физический base backup и архив WAL, а не SQL dump. Он использует 32Gi emptyDir на boot-диске уже согласованного нового узла. Renderer не содержит CNPG Cluster, PVC, ObjectStore, Service или public route; namespace quota запрещает PVC. Storage budget остаётся три узла  + 40Gi платных дисков, согласованная смета $148/месяц до налогов. На 04.11.2026 новые approved узлы Ready, private S3/TLS foundation проверен, CNPG 2/2 и два 20Gi PVC готовы, initial base backup 20261103T222336 completed. Physical restore ещё не запускался. Собственный Docker Hub image docker.io/pipka2219/gramly-crm@sha256:32532c62eacbf8130587e216692711d0356e2f4a3c78a5c6eee499a202623a9b прошёл fresh pull/self-check на всех трёх approved узлах; PG17.10, Barman restore3.13.3, script SHA256 совпал с исходником. Проверено148–153GiB свободного boot filesystem и164–168GiB unreserved ephemeral capacity, DiskPressure=False. Ожидается только ROOT_MARKER_READY с post-backup synthetic marker/target LSN/timeline; self-check не является actual restore. Aggregate preflight: /private/tmp/partners-recovery-preflight-20261104.json. Предыдущее описание блокировки S3/staging из-за account limit устарело.

## Подготовка

1. Использовать уже созданные approved/Ready узлы и заново проверить `DiskPressure=False` и свободный boot-диск с системным запасом. Pod запрашивает 34Gi ephemeral storage и ограничен 36Gi; сам рабочий `emptyDir` ограничен 32Gi. Проверить размер **распакованного** backup + WAL до запуска; при нехватке места остановиться, не создавать платный volume. Стенд выполняется до открытия Partners admission, без нагрузочных/failover испытаний живого production.
2. Получить законченный Barman backup **только новой Partners CNPG-пары** и точный `BACKUP_ID`. После окончания backup создать известный synthetic marker через staging API, записать исходные агрегаты, target LSN и timeline. Дождаться архивации соответствующего WAL. Target должен быть после base backup, чтобы проверка подтверждала replay последующего WAL, а не только распаковку. Не использовать Hello backup или реальные сообщения/токены для тестовых данных.
3. Создать в изолированном namespace `gramly-partners-restore-<run>` Secret `gramly-partners-restore-s3` с `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION` из отдельной read-only identity и публичным `ca.crt` из gramly-partners-s3-ca. Не копировать CA tls.key или archiver write-key. Источник — виртуальный bucket partners-backup-read, alias на выделенный Partners backup bucket; endpoint https://gramly-partners-s3.gramly-partners.svc.cluster.local:8443. Renderer монтирует публичный CA и сохраняет строгую TLS/hostname-проверку; bucket reader не имеет Put/Delete, а prefix cnpg/gramly-partners задаёт Barman. Нужна существующая S3-подписка с подтверждённой квотой; новая подписка не согласована. Секреты не передавать аргументами shell и не сохранять в git/отчёты.

Образ собирается отдельно от приложения: тот же закреплённый PG 17.10 parent digest плюс штатный Debian `barman-cli-cloud`, без новых зависимостей runtime API/worker. Минимальный build context обязателен: корневой `.dockerignore` исключает `ops`.

```bash
docker build --platform linux/amd64 -f ops/partners/recovery/Dockerfile \
  -t gramly-partners-recovery:validation ops/partners/recovery
docker run --rm --network none gramly-partners-recovery:validation --self-check
```

Локальный self-check проверяет входы/config и не читает архив. После отдельного review/build/push использовать **настоящий Docker Hub digest**, не локальный tag. Renderer только выводит YAML:

```bash
.venv-welcome/bin/python ops/partners/render_recovery.py \
  --namespace gramly-partners-restore-RUN \
  --recovery-image "$PARTNERS_RECOVERY_IMAGE" \
  --backup-id "$PARTNERS_RECOVERY_BACKUP_ID" \
  --target-lsn "$PARTNERS_RECOVERY_TARGET_LSN" \
  --target-timeline "$PARTNERS_RECOVERY_TARGET_TIMELINE" \
  > /private/tmp/partners-physical-restore.yaml
```

`RUN` заменить на lower-case уникальный суффикс. `PARTNERS_RECOVERY_IMAGE` имеет вид `docker.io/<account>/<approved-repository>@sha256:<реальный digest>`. Параметры с `latest`, изменяемым tag, нечисловой timeline и некорректным LSN отвергаются. Проверить YAML перед ручным применением: только изолированный namespace/quota/policy/Pod, **ни одного PVC**. Требуется существующий PriorityClass `gramly-partners-background`, value−100/preemption Never из Partners base.

## Что выполняет Pod

- `barman-cloud-restore` восстанавливает base backup в `/work/pgdata`; `barman-cloud-wal-restore` читает WAL в процессе PostgreSQL recovery. Команды ограничены по времени. Поддерживаются текущий PG 17, локальный `pg_wal`, отсутствие external tablespaces; иначе запуск отклоняется.
- Исходные `postgresql.auto.conf`, standby state и connection settings очищаются только **в восстановленной копии**. Используется отдельный конфиг: пустой `primary_conninfo`, `archive_mode=off`, `listen_addresses=''`, только приватный Unix socket, `default_transaction_read_only=on`. Archiver не запускается, credentials не позволяют запись в архив.
- PostgreSQL доходит до явного LSN/timeline и остаётся **paused in recovery**. Readiness требует одновременно recovery, paused replay, достигнутый LSN, read-only и отключённый archiver. Это ещё не подтверждение финансовых инвариантов.
- Pod без service-account token, с read-only root filesystem, ingress deny, исходящим DNS и только private S3 gateway 8443, низким приоритетом, `restartPolicy=Never`, deadline 1 час. При SIGTERM PostgreSQL останавливается. На stdout — только фаза и PG major; raw Barman errors, SQL и архив не печатаются. Private postgres log остаётся внутри `emptyDir`.

## Проверка результата

Проверять Pod readiness и фазу, затем выполнять read-only SQL **только через operator exec/Unix socket**:

```bash
kubectl -n "$PARTNERS_RECOVERY_NAMESPACE" exec partners-restore -- \
  env 'PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=2000' \
  psql -X -h /work/socket -U postgres -d gramly_partners_staging -v ON_ERROR_STOP=1 \
  -c "SELECT pg_is_in_recovery(), pg_is_wal_replay_paused(), pg_last_wal_replay_lsn(), current_setting('archive_mode');"
```

Сравнить synthetic marker, schema/version и заранее зафиксированные агрегаты продаж/ledger/резервов, проверить восстановленный synthetic ciphertext. Не выводить содержимое inbox, токены, персональные данные и реальные сообщения. Зафиксировать digest, backup ID, target LSN/timeline, длительность, сравнение агрегатов и фактический результат. При недостигнутом target, missing WAL, ошибке S3 или несовпадении агрегатов `backup_restore_passed` остаётся false. Offline tests, self-check и одна Ready-реплика не доказывают SLO, HA или RPO.

После проверки удалить только этот Pod/namespace и убедиться, что отдельные cloud volumes не появились. `emptyDir` теряется при удалении Pod/переносе на другой узел — это свойство временного стенда, не production storage. Он не заменяет отдельную проверку failover синхронной CNPG-пары.

Источники механизма: [Barman Cloud restore commands](https://docs.pgbarman.org/release/3.13.0/user_guide/barman_cloud.html), [Debian barman-cli-cloud](https://packages.debian.org/trixie/barman-cli-cloud), [PostgreSQL17 recovery targets](https://www.postgresql.org/docs/17/runtime-config-wal.html#RUNTIME-CONFIG-WAL-RECOVERY-TARGET).

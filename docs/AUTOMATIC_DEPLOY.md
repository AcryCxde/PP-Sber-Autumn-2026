# Автоматическое обновление стенда

Merge в `master` запускает CI, публикацию проверенных образов и отдельный Deploy.
Повтор: GitHub → Actions → Deploy → Run workflow → master. Одинаково с любого устройства;
SSH, локальный Docker, ввод SHA, SQL и изменение серверных approvals не нужны.

Контроллер устанавливается один раз в `/opt/coreteams-deploy/controller`. Workflow передаёт
только release JSON. Сервер независимо проверяет GitHub provenance и digest, сериализует
операции и выполняет их через systemd независимо от SSH-соединения. Новый controller
не устанавливается из очередного release artifact. Обновление самого controller — отдельная
операция инфраструктуры; новые модели/revisions не требуют её.

## Алгоритм

1. Под lock проверить immutable release и ancestry: уже установленный здоровый SHA — no-op,
   более старый — superseded, несвязанный — отказ. После начала target закреплён.
2. До изменения traffic/state выполнить preflight: source/runtime, backup resources и auth smoke,
   затем предзагрузить exact backend/frontend `repository@sha256` в **тот же локальный k3s CRI**.
   Общий бюджет предзагрузки — 1800с (30 минут), отдельно от исполнения миграций.
   Уже cached exact references не загружаются повторно. Для отсутствующего candidate kubelet
   использует существующие `imagePullSecrets` в том же namespace; secrets не читаются контроллером.
   Временный Pod имеет deny-all NetworkPolicy, без env/SA token/hostPath/production volumes.
   Entry point переопределён абсолютной командой внутри read-only пустого memory emptyDir:
   candidate executable отсутствует даже в специально подготовленном image, код не запускается.
   Успех — exact `repoDigest` и config ID из `crictl inspecti`, а не `CreateContainerError`;
   CI `image_id` может обозначать manifest, поэтому с CRI config ID не сравнивается.
   Проверяется принадлежность всех четырёх running containers локальному CRI по container ID/Pod UID,
   один node, отсутствие sidecars и unsupported scheduling. Завершённые одноразовые initContainers
   поддерживаются: spec/status должны совпадать по именам, каждый init завершён с exit=0,
   pull policy IfNotPresent/Never. Для production backend это `fix-perms` и `wait-db`
   (`busybox:1.36`): текущий tag проверяется через CRI, repoDigests обязан содержать exact
   immutable imageID успешно завершённого init. Init команды/spec/tag не меняются и при
   prefetch **не исполняются**; GC завершённого container не требует его `crictl inspect`.
   На каждый init сохраняется root-only `image-init-<workload>-<index>.json` и общий
   `init-images.json`: tag/config ID/exact digest повторно проверяются перед closing,
   потеря cache/evidence или tag drift — отказ без drain. Legacy evidence без init inventory
   остаётся совместимой с прежним набором шести образов. Native sidecar init (`restartPolicy`),
   неуспешный/незавершённый init, отсутствующий статус или cache не допускаются.
   EXECUTOR=runner отклоняется; при CLI published runner не исполняется и не загружается
   в посторонний runtime.
   DB/source backend/frontend проверяются и закрепляются immutable references для rollback.
   Локально импортированный S3 без repoDigest проверяется по совпадению текущего tag и config ID
   running container, без registry pull; digest-based S3 также поддерживается.
   После удаления prefetch Pods повторяются source/cache/disk/RAM checks. Ошибка preflight
   оставляет traffic открытым, не создаёт backup и не заменяет active state.
3. Закрыть frontend Service, остановить frontend/backend, дождаться завершения всех writers;
   затем штатно остановить PostgreSQL и SeaweedFS.
4. Потоково зашифровать полный cold snapshot четырёх PVC (БД, backend data, home, S3).
   Проверить ciphertext SHA256, расшифровать в изолированный каталог и сравнить полное
   дерево файлов, владельцев, режимов, ссылок и содержимого. Никаких списков таблиц или строк.
5. Запустить из копии PostgreSQL с точным image digest и исходным PGDATA: locale, encoding,
   provider, роли, sequences и данные сохраняются автоматически. NetworkPolicy изолирует
   rehearsal DB и migration Job. Job получает только DATABASE_URL, без application secrets,
   PVC приложения, service-account token и доступа к S3. Миграции имеют контракт DB-only.
6. Candidate image выполняет `backend.migrate plan`, `upgrade`, `check-models` на копии.
   Один head, допустимый upgrade path; тот же head допустим. Сохранить schema digest.
7. Запустить исходные DB/S3, выполнить такой же upgrade отдельным Job candidate digest,
   проверить revision и schema digest. Запустить backend с DATABASE_MIGRATIONS=verify:
   web startup не исполняет DDL. Запустить frontend за закрытым Service.
8. Проверить private auth/admin/403 и frontend, затем записать opening и открыть Service.
   Проверить публичный HTTPS; сохранить current/previous release и журнал фаз.

Каждый Job: backoffLimit=0, restartPolicy=Never. Для новой операции после prefetch
миграционный Job/clone DB используют `imagePullPolicy=Never` на проверенном node: cache miss
ведёт к отказу и rollback, а не скрытой загрузке внутри downtime. Standing Deployments сохраняют
исходные pull policy и scheduler settings. Job startup budget 120с, execution watchdog 300с
(явный SIGALRM handler, в том числе PID 1); activeDeadlineSeconds=420с, controller wait=450с.
Legacy active states без prefetch evidence сохраняют прежнюю возможность IfNotPresent.
Существующий Job не пересоздаётся; повтор upgrade дополнительно
защищён PostgreSQL advisory lock и Alembic revision. Журнал сохраняется атомарно с fsync.
Обрыв во время Job: следующий запуск ждёт существующий Job. Успешно завершённый target
распознаётся по Job, revision и schema. Неизвестный/неуспешный исход до открытия трафика
восстанавливает проверенный полный snapshot и исходные образы. Автоматического downgrade нет.
До готовности backup source data не меняется. После opening snapshot автоматически не
возвращается: это могло бы потерять новые записи. Retry проверяет и завершает тот же target.

Backup хранится зашифрованным на том же узле (компромисс: не защищает от потери узла).
Retention — последние 5 законченных попыток; текущая незавершённая попытка не удаляется.
Перед остановкой проверяются свободное место (трёхкратный объём PVC плюс 1 GiB), memory,
доступ к credentials и наличие четырёх настроенных каталогов. Лимит по объёму настраивается
один раз; превышение отклоняется до остановки. Чтение и шифрование потоковые, без лимита
192 MiB или 100000 строк. Cold backup включает S3 и backend files, но migration Job не
должен менять внешние системы. EXECUTOR=runner требует отдельной процедуры drain;
этот controller проверяет поддерживаемый EXECUTOR=cli до остановки.

Официальные контракты: [workflow_run](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run),
[Jobs](https://kubernetes.io/docs/concepts/workloads/controllers/job/),
[Alembic data migrations](https://alembic.sqlalchemy.org/en/latest/cookbook.html#data-migrations-general-techniques).

## Журнал приложения и приёмка

`deployment_audits` хранит события создания схемы и проверенные кандидаты релизов:
SHA, GitHub CI run/attempt, Alembic head и время. Candidate-owned команда
`backend.migrate record` получает проверенный manifest и записывает строку после
private smoke, до открытия трафика. Повтор одного run/attempt не создаёт дублей.
Контроллер вызывает стабильный CLI; имена таблиц, ORM и новые revisions остаются
в коде приложения. Для добавления этой модели серверные файлы не меняются.

Изолированная серверная приёмка выполнена на отдельном namespace и копии данных:
три сгенерированные revisions, 120001 строка с ненулевой sequence, сбои до DDL,
после COMMIT и при старте backend, продолжение после backup/COMMIT, same-SHA retry.
Результат сохранён в `/var/lib/coreteams-deploy/acceptance/evidence.json`;
workloads и plaintext-копии после проверки удалены. Эту проверку контроллера
дополняют реальные merge → CI → Deploy: GitHub provenance не подменяется тестовым API.


## Диагностика и Deploy №20

17.12 backend pull длился 8м42с: прежний Job deadline 300с/controller wait 360с
закончились раньше pull. Это объясняет первый rollback, **не устанавливает причину**
10 последующих ValueError до `preparing`. Текущие успешные проверки не доказывают
историческую причину; smoke login в исторических логах отсутствовал.

Контроллер пишет `release check: stage/check`, затем безопасный `deployment detail`
с фиксированными stage/check/command/category/exit code, без текста exception, stderr,
URL, credential или токенов. `state.error` сохраняет прежний тип-строку,
`error_detail` содержит структурированный диагноз. Preflight failure сохраняется отдельно
в `<attempt>/preflight.json`, не заменяя `state.json`. Сбой cleanup — `cleanup.json`;
следующий retry сначала ждёт удаления старых временных Pods (включая Job-owned Pods).
Job `*.status.json` сохраняется **до** best-effort logs: allowlisted condition reason,
waiting reason и exit code; отсутствие logs до старта не маскирует исходный сбой.
Прежние `*.log` остаются только root-only 0600 для операторской приёмки: они могут
содержать candidate output/данные, их нельзя публиковать или пересылать в Actions.
Submit сообщает общий отказ; конкретный preflight detail оператор читает из journal
и каталога попытки. Пустые preflight каталоги не вытесняют зашифрованные backups из retention.

## Обновление уже установленного контроллера (отдельная операторская операция)

**Merge/application Deploy не обновляет `/opt/coreteams-deploy/controller`.** Не запускать
`install_controller.py` повторно: bootstrap намеренно отказывается перезаписывать config.
Этот patch выполнен только локально; production acceptance нового prefetch ещё не выполнена.

Перед merge согласовать с оператором окно и порядок: при включённом auto Deploy merge
сразу может запустить **старый** controller. До merge оператор отдельно согласует временное
отключение/блокировку auto Deploy и drain queued workflow runs; одной отмены SSH недостаточно.
Не менять flags/сервер в рамках локального исправления. Затем после review/CI:

1. Подтвердить отсутствие active systemd/deploy операции и взять тот же server lock.
   Active state сначала reconcile старой reviewed версией; не редактировать/удалять state,
   request, backup или credentials для разблокировки.
2. Сохранить rollback-копию установленного reviewed tools package и systemd unit.
   Доставить отдельно проверенный controller package из утверждённого commit, не исполняя
   installer/candidate artifact; переключить root-owned package атомарно вне active операции.
   Проверить dependencies (существующие kubectl/k3s crictl): skopeo/Docker/authfile не нужны.
3. Обновить существующий unit `TimeoutStartSec=10800` и выполнить daemon-reload, **без restart
   активного deploy**. Это outer service budget 3ч для backup/recovery. Submit ждёт не более
   6600с (110мин), workflow — 120мин; по истечении submit отключает только waiter,
   systemd продолжает recovery. Не считать timeout доказательством отказа операции.
4. RBAC не расширяется: уже имеющиеся namespace-scoped Pod get/list/create/delete и
   NetworkPolicy get/create/delete достаточны; `watch` для NetworkPolicy не нужен:
   cleanup использует `delete --wait=false` и bounded GET `--ignore-not-found` до отсутствия
   policy. Ошибки API/авторизации не трактуются как NotFound. Чтение Secret/доступ Nodes/
   cluster-admin не добавляются.
   CRI — существующий локальный root runtime, проверенный по Pod UID, не Kubernetes Nodes API.
5. В отдельном namespace проверить cold pull >360с, отсутствие candidate exec, auth failure,
   точные CRI references, ошибку preflight без downtime, cleanup/disconnect/retry/rollback.
   Kubelet image GC не отключается: cache повторно проверяется после prefetch/cleanup и перед
   closing; он не является долгоживущей гарантией наличия bytes. Cache miss во время Job fail closed.
   Прежние source images заняты работающими production containers во время предзагрузки,
   `rmi`/prune/удаление runtime images не выполняются. Свободный disk/RAM проверяются повторно.
6. Только после этой приёмки отдельно разрешить auto Deploy/manual retry и наблюдать journal,
   exact source/current images и публичный smoke. При проблеме откатить **controller package/unit**
   отдельно от application/data rollback, не копировать stale state поверх текущего.

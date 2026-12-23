# Автоматическое обновление стенда

При включённом auto Deploy merge в `master` запускает CI, публикацию проверенных образов
и отдельный Deploy. Слияние исходников при отключённом Deploy **не означает активацию**
контроллера или разрешение application rollout; gates обновления описаны ниже.
Штатный повтор после разрешения активации: GitHub → Actions → Deploy → Run workflow → master.
Одинаково с любого устройства; SSH, локальный Docker, ввод SHA, SQL и изменение серверных
approvals не нужны.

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
   После удаления prefetch Pods повторяются source/cache/disk/RAM checks. Исходная spec
   сохраняется отдельно от закреплённых recovery images и сравнивается с live spec после
   предзагрузки и непосредственно перед closing (включая resume из preparing). Drift — отказ
   без drain. На время операции запрещены параллельные ручные/GitOps изменения workloads:
   проверка не заменяет атомарную блокировку Kubernetes. Ошибка preflight оставляет traffic
   открытым, не создаёт backup и не заменяет active state.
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

Исторический результат `/var/lib/coreteams-deploy/acceptance/evidence.json` описывает
три revisions, 120001 строку с ненулевой sequence, сбои/восстановление и same-SHA retry.
Это **не доказательство новой приёмки**: `tools/cicd/acceptance_controller.py` повторно
использует существующие config/evidence и пропускает записанные cases; старый snapshot
не проверяет новый prefetch-контракт. Bootstrap также копирует production credentials
и читает production DB. Не запускать этот сценарий как свежую изолированную приёмку.
Требования к новой проверке — ниже; реальные merge → CI → Deploy отдельно проверяют
GitHub provenance, которую тестовый API не доказывает.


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
и каталога попытки. Preflight-only evidence не вытесняет зашифрованные backups из retention.
Для завершившихся preflight failures действует отдельный best-effort лимит `preflight_retention`
(5 по умолчанию); текущая попытка, неизвестные файлы, незавершённые попытки, backups и readback
не удаляются этим проходом.

## Обновление уже установленного контроллера (отдельная операторская операция)

**Merge/application Deploy не обновляет `/opt/coreteams-deploy/controller`.** Не запускать
`install_controller.py` повторно: bootstrap намеренно отказывается перезаписывать config.
Этот patch выполнен только локально; свежая серверная приёмка нового prefetch ещё не выполнена.
Ниже — план, не выполненные действия. Выкладка package не включает production активацию.
Перед любым действием оператор заново проверяет state/current, health, admissions и jobs:
даже terminal `failed` при всех Ready и отсутствии runs не доказывает quiesce.

### Gate 1: слияние исходников без Deploy

До merge оператор отдельно согласует окно, отключает auto Deploy (`CICD_DEPLOY_ENABLED=false`)
и блокирует manual/retry admissions; уже queued/running workflows и **уже допущенные SSH submits**, включая ожидающие
lock, должны быть drained. Отмена workflow/обрыв SSH не останавливают systemd и сами по себе
не доказывают drain. Нужен также независимый серверный admission gate на новые submits и
запуски service; одного GitHub flag или удержания одного lock недостаточно.

Установленный `Type=oneshot` unit enabled на boot: его ExecStart вызывает `--execute` и
читает сохранённый `request.json` **без новой submit/provenance-проверки**. Gate должен
исключать и этот путь, включая boot/внешний start, а не только SSH. Не использовать
`systemctl start/restart` или ручной production `--execute` для обновления/проверки установки.
Конкретный безопасный способ gate согласует оператор; не убивать активный service,
не очищать request/state/locks и не перезагружать узел для «разблокировки».
При закрытом gate source merge после review/CI допустим отдельно от активации.

### Gate 2: замена установленного package при quiesce

1. Дождаться завершения допущенных submits и systemd операции. Подтвердить отсутствие
   active **и pending systemd job**, не только running workflow. Если journal/state в `ACTIVE`,
   сначала согласованно reconcile закреплённый target **старой reviewed версией** без допуска
   нового релиза, затем снова закрыть admission и подтвердить quiesce. Не делать это, удерживая
   locks, которые нужны исполнителю. Terminal `failed` не очищать и не переводить вручную в idle:
   сверить current/source и Ready/health, сохранив state, request, evidence и backups без изменений.
2. Удерживать **оба разных** файла lock в `/var/lib/coreteams-deploy/controller`: сначала `submit.lock`,
   затем `lock` (executor). Не наоборот; не удалять/пересоздавать lock files. После захвата
   повторно проверить отсутствие active/pending systemd job, submit/execute процессов и `ACTIVE`
   state. При несовпадении остановить обновление и вернуться к drain/reconcile; locks сами
   по себе не блокируют прямой start unit. Gate и оба lock удерживать на время замены и проверки.
3. До замены сохранить отдельную root-owned rollback-копию **установленного reviewed tools
   package**, unit и его drop-ins/используемых launchers; записать их точные SHA256 и commit,
   если известен. Сохранить также точный hash нового reviewed package из утверждённого commit;
   сверить доставленные bytes с review/CI. Backups не перезаписывать новым package и не удалять
   после swap. Config, credentials, request/state и application backups не подменять.
4. Под quiesce атомарно переключить root-owned package, без in-place копирования поверх
   исполняемых файлов; проверить hash, ownership, import/dependencies без вызова production
   entrypoint. Существующих kubectl/k3s crictl достаточно; skopeo/Docker/authfile не нужны.
   Обновить unit `TimeoutStartSec=10800`; из service-команд для применения — только
   `systemctl daemon-reload`, **без start/restart**. Проверить effective unit и отсутствие jobs.
   Outer budget — 3ч для backup/recovery; submit budget 6600с (110мин) начинается **после
   захвата `submit.lock`**, ожидание flock в него не входит; workflow — 120мин. Timeout/обрыв
   waiter не доказывает остановку или отказ: systemd может продолжать recovery.
5. RBAC не расширять: существующих namespace-scoped Pod get/list/create/delete и
   NetworkPolicy get/create/delete достаточно; `watch` для NetworkPolicy не нужен.
   Cleanup: `delete --wait=false`, bounded GET `--ignore-not-found` до отсутствия policy;
   API/auth ошибки — не NotFound. Secret read, Nodes API и cluster-admin не добавляются.
   CRI — существующий локальный root runtime, проверенный по Pod UID.

### Gate 3: свежая приёмка, затем отдельное разрешение rollout

- Использовать новый уникальный namespace, новый пустой root/evidence и собственные fixtures
  (DB/data/home/S3, source и credentials); **без production mounts, данных и credentials**.
  Нужны отдельно reviewed процедура/fixture, а не повтор исторического `acceptance_controller`.
  Изолированная конфигурация не должна ссылаться на production state/request или запускать
  production service. Для штатного `Host.prefetch` нужны четыре Ready fixture Pod
  (backend/frontend/db/s3), один node, реальные local CRI Pod UID, source cache и completed init
  inventory: одиночный dummy pull Pod не проверяет этот контракт. Fixture descriptor не равен
  verified release. Записать hash package/fixtures, версии runtime, run ID и результаты cases.
- Отдельно доказать **реальную некэшированную загрузку**: уникальные fixture digest references,
  отсутствие их в CRI до проверки, затем точные repoDigest/config ID и фактическую загрузку.
  Отдельно доказать no-exec на специально подготовленном candidate и отрицательную registry
  auth-проверку на другом отсутствующем digest: cached image не доказывает работу/отказ auth.
  Проверить preflight failure без downtime, cleanup/disconnect/retry/rollback и init inventory.
  По возможности отдельно измерить настоящий delayed pull **>360с**, но в бюджете 1800с;
  короткий pull или mock timeout не доказывают этот case. В отчёте каждому case — фактический
  результат/evidence либо «не запускался»; непройденный обязательный gate не считать закрытым.
- Не выполнять `rmi`/image prune/удаление runtime images ради cache miss и не отключать kubelet
  GC. Cache перепроверяется после prefetch/cleanup и перед closing; miss в Job — fail closed.
  Production source images остаются заняты running containers; disk/RAM проверить повторно.
- Только после review/CI, проверенного swap и принятой свежей приёмки оператор **отдельно**
  разрешает rollout. Снять update locks до обычного submit; открыть admissions лишь для
  проверенного нового release, без автоматического start при снятии gate. Сохранённый stale
  request не является разрешением на запуск. Наблюдать journal, current/exact images, Ready
  и публичный smoke; auto Deploy и boot admission разрешать отдельным решением.

**Rollback:** hash/ownership/import/unit mismatch или провал приёмки до rollout — оставить
admissions закрытыми и при том же quiesce/порядке locks восстановить точную сохранённую
reviewed версию package/unit атомарно, сверить hashes, выполнить только daemon-reload.
Если application operation уже началась/исход неизвестен, package не менять и service не
останавливать: сначала recovery/reconcile текущей версией и подтверждённое terminal состояние.
Откат controller не откатывает application/data и не оправдывает замену state старой копией;
после opening автоматическое восстановление snapshot запрещено из-за риска потери новых записей.

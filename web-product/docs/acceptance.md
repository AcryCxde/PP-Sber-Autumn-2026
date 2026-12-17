# CoreTeams product workspace acceptance

Owner request15October2026, reference supplied v9.2 HTML. Preserve `web-app` and its4190 preview; create a second `web-product` candidate, no merge or deployment. CoreTeams product identity is unchanged. Original dirty PPS remains untouched.

Done: onboarding explains capability/limits and opens a labelled static user-journey example before the real project flow; context and actual input file bytes retained locally; preparation questions, editable proposed team and plan; simplified three-zone workspace; facilitator questions/answers and per-stage artifact versions represented from a proposed typed V2 backend; metadata usage counters without credit/project/run quota gates. Default server unavailable, no synthetic execution in a real project.

Checks: frozen offline install, typecheck/build, domain/schema/storage tests, browser onboarding/file-byte reload/team/plan/workspace on desktop/mobile, isolated network-fixture upload/clarification/artifact version/usage/error/idempotency paths. Fixture/sample is not live CTF or user validation. No personal research data in code or screenshots.

The V2 contract must be reviewed by Дмитрий/Илья/Арина/Филипп; no new backend implementation promised. Actual extraction of binary documents, role availability, persistent remote projects and actual CTF consumption require backend evidence. Катя owns UX and merge/release approval; retain both candidates until reviewed. Cleanup only after accepted merge or explicit abandonment with all changes safely committed.

## WEB16–21 frontend acceptance —16October

- [x] B remains product baseline; A unchanged, only existing B contract updated in place.
- [x] Explicit unknown outcome/recovery states; no timeout→terminal inference or automatic POST replay.
- [x] All structured questions, exact answer keys, multi/custom, same Run; stale-fork GET without carrying old answers.
- [x] Plan/team remain user-controlled; known local stage check, actual file-byte/hash verification; execution displayed only from validated role events.
- [x] Rework only after completed creates linked NEW Run in SAME project; context/dialogue/old versions retained; terminal Run never reopened.
- [x] Saved version and explicit server approval receipt separate; no approved event appended to closed Run; correct-version ZIP uses producing Run.
- [x]35unit tests, typecheck/build, desktop/mobile full smoke and contract-browser fixtures.
- [ ] Joint mapping/acceptance and code checks on gateway/runner/storage/infra, including receipt/linkage fields; authorization and actual durability.
- [ ] Real deployed question→answer→save→download→restore E2E and a consented matched baseline/prototype user measurement.

Fixture checks close client acceptance only, not the unchecked server/user gates. Keep PR11 draft, no merge.

## PPS-293 — две персоны в `/product/`

1. Открыть новый проект, выбрать персону, ввести задачу с контекстом, приложить небольшой текстовый файл. Нажать «Обсудить с фасилитатором». Обязательной анкеты нет: при достаточных вводных можно получить план сразу.
2. Если пришёл вопрос, обновить страницу, открыть этот же проект и ответить. Проверить, что вопрос и ответ остались в истории ровно по одному разу, проект и ProductRun подготовки не менялись, исполнитель не запускал новую техническую сессию для ответа. На одной задаче сравнить «Площадка согласована, доступ только утром» и «Площадка ещё не выбрана»: план или следующий вопрос должны учитывать разницу.
3. Если план не подходит, нажать «Уточнить вводные и подготовить заново». Проверить новый запуск подготовки в том же проекте и сохранность прежнего плана; команда до подтверждения не запускается. Принять обновлённый план, проверить роли и подтвердить запуск работы. Если во время исполнения пришёл дополнительный вопрос, ответить в том же запуске. Слева — разбор и этапы; согласованный состав не заменяет события об исполнении конкретной роли.
4. Выбрать сохранённый итоговый документ. Скачать HTML (по умолчанию), DOCX и MD одной версии. Открыть файлы, сверить `X-Content-SHA256` каждого скачивания и общий `X-Source-SHA256`; MD должен совпасть с исходником побайтно. Формат не создаёт новый запуск. Проверить, что после одного отказа `/capabilities` кнопка «Проверить форматы ещё раз» восстанавливает скачивание. В техперсоне согласовать точную версию и скачать отдельный ZIP скилла; у владельца решения такого действия нет.
5. Отправить замечание и проверить версию 2 в новом связанном Run, затем повторно скачать версию 1. Проверить, что проект не виден в legacy-списке и что `/` по-прежнему открывает старый интерфейс.

### Воспроизведение локально

Собрать `frontend` (`npm run build`) и `web-product` (`pnpm build`), установить зависимости backend (`python -m pip install -e '.[test]'`) и зафиксированные зависимости DOCX (`npm --prefix runner/document-tools/docx ci --omit=dev --ignore-scripts --no-audit --no-fund`). Нужны Node 24, доступный Node модуль Playwright и Chrome. Из корня репозитория:

```sh
RUN_LIVE_PERSONAS=1 PERSONAS_NODE="$(command -v node)" PW_CHANNEL=chrome \
  python -m pytest -qs backend/tests/test_live_web_personas.py
```

Указать `NODE_PATH`, если Playwright установлен вне проекта. Для отдельных сборок переопределить `PERSONAS_PRODUCT_DIST` и `PERSONAS_CLASSIC_DIST`. Тест поднимает настоящий backend на loopback с временной SQLite и тестовым CLI-исполнителем. На общем стенде отдельно проверяются модель, рабочее хранилище, сценарий старого веба и SHA развёрнутой сборки. Измерение на пяти участниках и пригодность результатов — отдельная пользовательская приёмка.

### CoreTeams P0 — поэтапный процесс V2

Локальный прогон нового сценария: добавить `-k workflow_v2` к команде выше. Новые проекты в `/product/` используют V2, существующие — сохранённую версию. `?workflow=1` сохраняет прежний сценарий для сравнительной приёмки. По умолчанию V2 анализирует только материалы пользователя; открытые источники разрешаются отдельно в форме новой задачи.

- В Chrome: владелец решения (1440 px) и ответственный за реализацию (390 px). Разбор перед вопросом, ответ и перезагрузка, план и старт как разные действия. В сравнении рекомендован А, пользователь явно выбирает Б. До выбора итогового документа нет; после уточнения выдаётся Б. Проверяются HTML/DOCX/MD той же версии и хеш каждого файла; скачивание черновика не выдаёт квитанцию согласования.
- В API: актуальность выбора, повтор запроса, смена требований, новая редакция из точного исходника и неизменяемость прежней версии. Дополнительные этапы принятого плана выполняются отдельно в его порядке, с самостоятельным результатом; переход запускается по явному действию пользователя. Итог не создаётся до выбора и уточнений. Согласование без подтверждённой проверки не проходит прямым запросом. Для независимой проверки в Runner нужен новый образ с `independent_review_v1`; старый Runner оставляет скачиваемый черновик, не переключаясь на CLI.
- Синтетический исполнитель подтверждает поведение приложения, а не пригодность работы модели. Для закрытия P0 прогнать исходное ТЗ §8.2 на развёрнутой сборке из этой ветки с реальными CLI/Runner, источниками и CTF-поручениями. Для каждого обязательного случая сохранить SHA/образ, обезличенный результат и «пройдено / провалено / не проверено». Доступность старого стенда не заменяет проверку новой сборки.

#### Подключение поиска для стендовой приёмки

Оператор отдельно утверждает HTTPS-шлюз поиска/чтения. В окружении **backend** (для Compose — `.env.gateway`) задать `PRODUCT_RESEARCH_ENABLED=true`, `PRODUCT_RESEARCH_GATEWAY_ORIGIN` (HTTPS origin без пути) и `PRODUCT_RESEARCH_GATEWAY_TOKEN` из секретного хранилища. Сам шлюз не разворачивается этим репозиторием. Не указывать боевой токен в PR, логах или чате.

1. Создать тестовый проект. До запуска подготовки загрузить в конфигурацию `PRODUCT_RESEARCH_PUBLIC_QUERIES` — JSON вида `{"00000000-0000-0000-0000-000000000001":[{"key":"pricing","version":1,"public_query":"Published pricing and export features"}]}`. Использовать фактический ID тестового проекта и максимум три утверждённых публичных запроса. Не включать вложения, имена, внутренние названия и секреты. Изменения конфигурации читаются при запуске backend.
2. Контракт шлюза: bearer-аутентификация; `POST /search` с `{"query":"…","limit":3}` возвращает `{"hits":[{"reference":"opaque-id","url":"https://publisher.example.org/pricing"}]}`. Отдельный `POST /read` с `{"reference":"opaque-id","maxBytes":16000}` возвращает `{"url":"https://publisher.example.org/pricing","title":"…","excerpt":"…"}`. Шлюз сам читает страницу с проверкой публичности адреса, DNS, перенаправлений, ограничений размера и времени. Выдержка должна быть из страницы, не из выдачи. Backend не обращается по URL из результатов и не следует перенаправлениям шлюза. Для отказа политики шлюз возвращает 403, для пустого поиска — `{"hits":[]}`.
3. Проверить `/api/v2/capabilities`: `research.search/read=configured` означает только наличие конфигурации. Затем в разрешённом тесте проверить успешное чтение с цитатой до вопроса, отказ отдельного источника и нулевое число обращений к шлюзу в `materials_only`. Сопоставить вызовы с обезличенным журналом шлюза; один HTTP 200 по возможностям не считается приёмкой.

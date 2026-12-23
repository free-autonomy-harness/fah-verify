# fah-verify — внешний проверяющий FAH

**Что это.** `fah-verify` — независимый внешний слой проверки автономного
конвейера FAH. Живёт в отдельном репозитории и **не требует никаких workflow в
целевых проектах**.

**Зачем.** `core / publish` создаёт PR и посылает `repository_dispatch` сюда.
fah-verify скачивает artifact агента, применяет патч к чистому clone на
`base_sha` из `meta.json` (не к head PR), прогоняет свои проверки из
`checks.yml` и ставит commit status `external/verify` на head PR.
`core / publish` перед merge ждёт этот статус (флаг
`require_external_verify: true` в `core/targets/<alias>.yml`).

**Три фазы без общего процесса с токеном** (`scripts/verify.py`):

1. `prepare` (доверенный job, `TARGET_TOKEN`): checkout target'а на base SHA
   + применение патча; код target'а не исполняется.
2. `run-checks` (job **без секретов**): проверки по подготовленному checkout;
   head SHA берётся из `metadata.json`, а не argv/env.
3. `post-status` (доверенный job, `TARGET_TOKEN`): ставит
   `external/verify` в любом терминальном исходе (`always()`), включая
   падение/таймаут предыдущих фаз.

Проверки `checks.yml` — свои, не копия `core/targets/*.yml`. Guard в `fah-core`
дополнительно блокирует сгенерированные каталоги и клиентские секреты на
уровне добавленных строк патча. Новый target без отдельной записи (например,
`lab`) получает общий `readme-exists` baseline.

## `checks.yml`: контракт policy

`checks.yml` лежит здесь и читается из base checkout'а (PR не может поменять
политику собственной проверки). Секции:
- `targets: <alias>: [{name, run, timeout_seconds}]` — shell-проверки target'а;
  отсутствующий target получает baseline `readme-exists`;
- `modes: <alias>: site | app | python | bot` — явный режим, приоритетнее;
- `profiles: <alias>: static-site | node-app | node-vite` — исторические
  алиасы режимов.

Неизвестное имя режима/профиля — fail-closed. `timeout_seconds` каждой
проверки дополнительно ограничивается общим бюджетом `VERIFY_BUDGET_SECONDS`
(по умолчанию 4800 с в workflow при 90-минутном job). Таймаут проверки
убивает всю process group (bash/npm/node/playwright), а не только shell.

## Режимы проверки: site | app | python | bot

`fah-verify` проверяет целевой репозиторий в одном из четырёх режимов:

| Режим | Для чего | Проверки |
|---|---|---|
| `site` | статический сайт (HTML + ассеты, без node) | структура HTML, локальные ссылки, live-URL после деплоя |
| `app` | Node/Vite-приложение | `npm ci`, typecheck, unit-тесты, production build, trusted browser smoke |
| `python` | Python-проект | компиляция `py_compile`, `unittest`, отсутствие артефактов, секрет-гигиена |
| `bot` | серверный Python-бот | как `python`, плюс маркеры bot-репозитория и bot-секреты |

Выбор режима (приоритет, выше — сильнее):

1. `--mode` в CLI (`site`, `app`, `python`, `bot`);
2. секция `modes:` в `checks.yml` (объявлен целевым репозиторием);
3. `--profile` в CLI (исторический профиль: `static-site`, `node-app`, `node-vite`);
4. секция `profiles:` в `checks.yml` (историческая);
5. автодетект по содержимому checkout'а: `bot > python > app > site`.

Алиасы исторических имён профилей (маппятся на режимы):
`static-site` → `site`, `node-app` → `app`, `node-vite` → `app`.

Неизвестное имя режима/профиля — ошибка (fail-closed), а не «всё зелёное».

Секция `modes:` в `checks.yml` (контракт, общий с `core`):
`sandbox/lab: app`, `fain: site`, `console: app`, `core: python`
(`console`/`core` добавляют GLM). Актуальное состояние файла — см.
`checks.yml`: объявлены `sandbox`, `lab`, `fain`, `console` и `core`.

Live-прогон нового контракта на целевых репозиториях ещё впереди: после
коммита `5ece43e` прогонялся только нативный CI репозитория `verify`; целевые
target'ы (`fain`, `console`, `core`, `sandbox`, `lab`) в live-прогоне ещё не
участвовали.

`site` не требует `npm ci`: проверяются только HTML-структура и локальные
ссылки. Для `verify-live` у `site` проверяется опубликованная страница по HTTP
(200 + непустой HTML); у `app` — браузерный smoke. `--live-url` требует
`--skip-patch` и поддерживается только для `site`/`app`.

Браузерный smoke (`app`) считает фатальными только ошибки самой страницы:
console-error, `requestfailed` и HTTP ≥400 для origin проверяемого URL, плюс
любой `pageerror`. Ошибки сторонних origin (внешние API, CDN, raw-файлы шины)
попадают в `warnings` диагностики (`production-smoke.json`, поля
`errors`/`warnings`) и гейт не валят. Same-origin 404 на data-файлы шины
(`/data/events.jsonl`, `/data/modules.json`) допускается как ожидаемое пустое
состояние до публикации хранилища (fah-core #299). Перед сбором диагностики
smoke ждёт окно оседания сети (`--settle-timeout`, по умолчанию 10 с).

Immunity: `verify.py` импортирует только собственные модули `scripts/`
(`profiles`, `node_vite`, `static_site`) — никаких импортов из `fah-core`/
`fah-work`. Политики лежат здесь, а не в core — проверяющий действительно
независим.

## verify-ref (`--skip-patch`)

Проверяет уже запушенный коммит без патча. Используется авто-revert: у revert
PR нет artifact, но branch protection требует `external/verify`. Путь
подтверждён вживую 2026-12-04 (revert PR `fah-sandbox#14`,
run `47321590439`).

Verifier всегда выставляет `external/verify` (success/failure), даже если
упал clone/fetch/apply. Отдельный job `status` с `if: always()` создаёт свой
App-токен и ставит failure, если prepare/checks упали, были пропущены или
истекли по таймауту, чтобы publish не висел на «missing status».

Пolicies лежат здесь, а не в core — проверяющий действительно независим.

## Живые ссылки

- Организация: https://github.com/free-autonomy-harness
- Ядро харнеса: https://github.com/free-autonomy-harness/fah-core
- Воркер: https://github.com/free-autonomy-harness/fah-work
- Консоль: https://github.com/free-autonomy-harness/fah-console
- Целевой проект fain: https://free-autonomy-harness.github.io/fain/
- Хроника: https://free-autonomy-harness.github.io/fah-chronicle/

## Установка

1. Создать репозиторий `free-autonomy-harness/fah-verify` и запушить сюда этот каталог.
2. Установить GitHub App `free-autonomy-harness-bot` на `fah-verify`.
3. Секреты `APP_ID` и `APP_PRIVATE_KEY` — организационные, видимость
   **All repositories**. Тот же App, что в `fah-core`/`fah-work`.
4. В `fah-core`: Variable `HARNESS_VERIFY_REPO=free-autonomy-harness/fah-verify`.
5. В `core/targets/<alias>.yml` выставить `require_external_verify: true`.

До шагов 3–4 внешняя проверка выключена: publish не dispatch'ит её.

Branch protection для `fah-verify` применяется автоматически через
`manage / settings` (новые репо организации подхватываются по cron за 30 мин).

## Независимый LLM-ревьюер meta-edit и kernel PR

`verify / meta-review` — вторая пара глаз для правок базового харнеса:

- **meta-edit**: PR в `fah-work` с label `harness:meta-edit`. Мета-редактор
  (`fah-core / harness-edit`) создаёт PR, но не merge'ит —merge живёт в
  `fah-manage-settings` (`manage / harness-edit-merge`) и требует вердикта
  этого ревьюера. Ровно один файл из allow-list + урок из `memory/published.json`.
- **kernel** (CV152): PR в `fah-core` с ветки `harness/issue-*` без label
  `harness:meta-edit`. Контекст — задача из issue. Multi-file разрешён;
  immune-пути `manage-settings/` и `verify/` в diff → reject до вызова LLM.
  Merge выполняет `manage / kernel-merge` при зелёных гейтах.

Ревьюер читает diff PR, урок/issue из `memory/published.json`, спрашивает LLM
(обычные модели — NVIDIA-маршрут; модель с префиксом `subq/` идёт на прямой
провайдер SubQ `https://api.subq.ai/v1`, ключ `SUBQ_API_KEY`, не NVIDIA),
публикует check run `meta-review`
(success = approve, failure = reject) и обычный комментарий в PR с причинами
вердикта. GitHub review (`APPROVE`/`REQUEST_CHANGES`) не создаётся:
единственным merge-гейтом остаётся check run `meta-review`.

Потоки ревью (`scripts/review_streams.py` — единый источник правды,
`review.streams` в `fah.config.yml`): потоки 1–4 и 6 несут стабильную
`nvidia/nemotron-3.5-super-vl-120b-a12b` (владелец 2026-12-22: качество ниже
minimax/inkling/glm, но модель всегда работает и гейт не встаёт), поток 5 —
резерв-роутер `freellmapi/auto`. glm в харнес-цепочках больше не
используется; запрет glm как модели OpenCode-субагентов остаётся в силе
(другой контур). deepseek/mistral
dormant: deepseek подключается только декларативно через `CHEAPLLM_API_KEY`
с graceful skip без секрета, mistral на NVIDIA мёртв (HTTP 410) и не
воскрешается. Поток 4 объявлен с `key_env: NVIDIA_API_KEY_2` (lease/ёмкость),
поток 5 — с `FREELLMAPI_KEY`, остальные — с `REVIEW_API_KEY`; вызов LLM идёт
с ключом потока (при отсутствии/401 — следующий живой ключ).
`select_stream` берёт
свободный поток с наименьшим номером; все заняты — явная fail-closed
ошибка. Workflow
(`.github/workflows/meta-review.yml`, шаг «Select review stream») выбирает
поток по live lease'ам и передаёт скрипту `--stream` (`--fallback-streams`
для failover). `REVIEW_MODEL`-цепочка workflow — legacy fallback (поток 1):
используется только если `--stream` пуст (`scripts/meta_review.py`,
`_resolve_attempt_chain`).

### Модели и бюджеты ревьюера

`REVIEW_MODEL` / `REVIEW_FALLBACK_MODELS` workflow-цепочки — legacy fallback
(поток 1): используются только при пустом `--stream`, то есть при прямом
запуске скрипта без выбранного потока. CI primary — первая модель выбранного
потока (`select_stream`: lowest-numbered free); модели потоков перечислены
выше (`review.streams`).
Ключи: потоки 1–3 и 6 объявлены с `REVIEW_API_KEY`, поток 4 — с
`NVIDIA_API_KEY_2`, поток 5 — с `FREELLMAPI_KEY`; вызов LLM идёт с ключом
потока (при отсутствии/401 — следующий живой ключ цепочки).
FreeLLMAPI-резерв ходит на `HARNESS_FREELLMAPI_BASE_URL` (repo variable;
default `http://localhost:3001/v1`, модельный id `auto`); нет
`FREELLMAPI_KEY` — поток пропускается без подмены чужим ключом.
`review.key_chain` остаётся `[nvidia]`: селектор выдаёт ОДИН глобальный
`REVIEW_API_KEY` без маршрутизации по провайдерам, поэтому FreeLLMAPI-ключ
в этой цепочке мог бы уйти на NVIDIA-endpoint; FreeLLMAPI подключён
отдельным потоком со своим `key_env`.
В гейте при аренде потока 5 и пустом/loopback `HARNESS_FREELLMAPI_BASE_URL`
роутер поднимается in-job (digest-pinned образ, run-bound container/volume,
cleanup всегда); внешний не-loopback URL приоритетнее и старт отключает.
Upstream-ключи роутера передаются только именами `*_API_KEY_1` из secrets;
отсутствующие не попадают в конфиг.
Reviewer-ключ собирается декларативной цепочкой в шаге «Select reviewer
key» (`scripts/nvidia_key.py --chain review`): explicit `REVIEW_API_KEY` →
порядок `review.key_chain` из `fah.config.yml` (сейчас `[nvidia]` —
единственная запись; `nvidia` резолвится в service-очередь NVIDIA Q2).
Значения не печатаются:
Review PR получает только имя через `secrets[steps.review-key.outputs.name]`.
Ключ одного провайдера никогда не отправляется на endpoint другого
(SubQ-ключ на NVIDIA и наоборот — fail-closed). Fallback срабатывает при
ошибке вызова (timeout/сеть/пустой ответ) и при непарсимом ответе; уже
распарсенный вердикт (approve/reject) другой моделью не переспрашивается.

| Параметр | Workflow env (`meta-review.yml`) | Script defaults (`meta_review.py`) |
|---|---|---|
| legacy primary, `REVIEW_MODEL` | `vars.REVIEW_MODEL` или `nvidia/nemotron-3.5-super-vl-120b-a12b` | `nvidia/nemotron-3.5-super-vl-120b-a12b` (`DEFAULT_MODEL`) |
| legacy fallback, `REVIEW_FALLBACK_MODELS` | `nvidia/nemotron-3.5-super-vl-120b-a12b` | `nvidia/nemotron-3.5-super-vl-120b-a12b` |
| попытки, `REVIEW_MAX_ATTEMPTS` | `2` | `2` |
| бюджет review, `REVIEW_BUDGET_SECONDS` | `1800` с минус ожидание потока (пол `1320`) | `1500` с |
| timeout попытки, `REVIEW_LLM_TIMEOUT` | `600` с | `600` с |
| резерв публикации, `REVIEW_PUBLISH_RESERVE_SECONDS` | `60` с | `60` с |
| job timeout | `40` мин | — |

Task-spec `kind=meta-review` (T130) передаётся ревьюеру как контекст:
`--task-spec <inline JSON|путь к файлу|->`, default — env
`META_REVIEW_TASK_SPEC`. Спека — тот же JSON-контракт T128, что у
producer'а (`scripts/meta_review_task.py`), и валидируется против живого PR
(`repo`/`pr`/`head_sha`/ветка, потолок `token_scope`): несовпадение или
мусор — fail-closed, без тихого fallback. Спека попадает только в prompt
как ДАННЫЕ: она не меняет режим, SHA, канал и не ослабляет гейт. Пусто —
прежнее поведение без спеки. `meta-review.yml` пока спеку не передаёт:
wiring подключается, когда dispatch начнёт присылать её в payload.

Бюджеты workflow сейчас 1800/600/60 при job timeout 40 мин: 1800 с базовый
бюджет цепочки, 600 с timeout попытки, 60 с резерв публикации, плюс
FreeLLMAPI-роутер (Start ≤5 мин, Stop ≤1 мин). Шаг «Select review stream»
ждёт свободный поток с backoff до 600 с (lease умершего прогона держит поток
до TTL), а «Fit review budget» вычитает фактическое ожидание из бюджета
ревью (пол 1320 с — две полные попытки + резерв), поэтому ожидание не
растягивает job. 2400 с job + 300 с запаса = 2700 с =
`LEASE_TTL_SECONDS`, job не переживает свой lease. Script defaults
(`meta_review.py`) остаются 1500/600/60.
Цепочка deadline-aware: timeout попытки не выходит за остаток бюджета минус
резерв на публикацию, при остатке <60 с цепочка останавливается с failure.

Fail-closed: пустая reviewer-цепочка (`REVIEW_API_KEY` и NVIDIA Q2 все
пусты) → failure («reviewer unavailable»); непарсимый ответ всех моделей цепочки → failure;
недоступность всех моделей цепочки → failure (не approve); любой сбой →
failure с причиной; fallback-шаг в workflow ставит failure, если скрипт не
успел опубликовать check run.

Идемпотентность (`--skip-existing`, T133 PR-V1): workflow-шаг «Reuse completed
meta-review» ДО выбора ключа/потока читает check runs exact head SHA App-токеном
ревьюера и переиспользует только самый свежий completed `success` run
`meta-review` от reviewer App, чей `details_url` ведёт на run этого репозитория,
а опубликованный в summary `Base: <sha>` (metadata-блок ДО `diff_truncated:`)
равен текущему base SHA PR. Тогда поток не занимается, LLM не вызывается, шаг
завершается success/no-op (`skip=true`). Это подмножество reuse-контракта
merger'а (PR-M2): completed failure/reject/unavailable НЕ пропускаются, иначе
потерялись бы retry-классы merger'а (`unavailable` — один повтор, `reject` —
новый head). Сбой чтения check-runs — fail-closed: bounded повторы с backoff
только для 403/429/5xx/сети, затем явная ошибка (не «прогона нет» и не skip без
проверки). CLI: `--skip-existing` (с `--check-only` только фиксирует решение в
`GITHUB_OUTPUT`/`--out`).

Усечение diff — fail-closed контракт (`prepare_diff`, `MAX_DIFF_CHARS=200_000`
не ослабляется): при превышении лимита подготовленный diff начинается с
заголовка «... (diff обрезан / diff truncated: ...)» ДО содержимого и
заканчивается прежним маркером «... (diff обрезан)», а `diff_truncated: bool`
попадает в result JSON и в summary check run `meta-review`. Во все четыре
промпта (meta-edit/kernel/target-register/manual-channel) передаётся полный
манифест файлов из files API (не усекается вместе с diff). При усечённом diff
approve запрещён: prompt требует reject «diff truncated», а код понижает
approve модели до reject. Если при усечении files API не отдал `patch`
какого-то файла (binary/too large) — детерминированный reject до вызова LLM,
независимо от модели.

Утверждения ревьюера об отсутствии символа («импорта X нет», «X не
определён») проверяются по ПОЛНОМУ содержимому файла на exact head, а не по
показанным hunk'ам: hunk-контекст неполон, и импорт мог остаться вне него
(fah-verify#58, живой случай fah-shell#54). Если символ реально есть,
фрагмент переспрашивается один раз с доказательством (`file:line`); если
символ действительно отсутствует, reject остаётся (fail-closed).

Триггеры: только `repository_dispatch` (`meta-review`) и
`workflow_dispatch`. `pull_request` удалён: для него GitHub исполнял
workflow/checkout из кода PR с reviewer App-токеном и `REVIEW_API_KEY`, а
meta-edit триггер был мёртв (snapshot `memory/published.json` читался из base
`fah-verify`, где его нет). События opened/synchronize/reopened не
используются: вердикт запрашивается явным dispatch.

Настройка: reviewer-ключ задаётся цепочкой `REVIEW_API_KEY` (explicit,
необязателен) → NVIDIA Q2 по `review.key_chain: [nvidia]`
(`VERIFY_NVIDIA_API_KEY` или `NVIDIA_API_KEY_2..16`); SubQ-ключи из цепочки
убраны 2026-12-21, отдельный `REVIEW_API_KEY` больше не обязателен.
Ключи SubQ и NVIDIA не подменяют друг друга. Отдельный reviewer App
установлен на репо с meta-edit PR. Новый секрет для токена
задавать не нужно: токен выпускается по `REVIEWER_APP_ID` (repo-секрет
`fah-verify`, уже задан) + существующему организационному `APP_PRIVATE_KEY`
— это ключ именно reviewer App, им meta-review работает и прежде. Fallback
id на организационный `APP_ID` запрещён; от подмены ключа защищает pin по
id: preflight до выпуска токена fail-closed требует непустые selected id,
переменную `EXPECTED_REVIEWER_APP_ID` (vars) и `APP_PRIVATE_KEY`, а после
выпуска токена identity-check минтит RS256 JWT из `APP_PRIVATE_KEY`
(`openssl` subprocess, без новых зависимостей), делает `GET /app` этим JWT
и сверяет `id` ответа с `EXPECTED_REVIEWER_APP_ID` — чужой ключ даст чужой
id: mismatch или ошибка — fail, в лог попадает только match/mismatch
(без id/ключей/токенов). Права токена:
`Checks: write` + `Issues: read` + `Pull requests: write` +
`Contents: read` (`Issues: read` достаточно для чтения issue-контекста).
`Pull requests: write` обязателен GitHub App для комментария к PR; скрипт
публикует именно обычный issue-comment, а не GitHub review.

Промпты: `review/meta_review_prompt.md`, `review/kernel_review_prompt.md`,
`review/target_register_review_prompt.md`,
`review/manual_channel_review_prompt.md`;
код: `scripts/meta_review.py`; тесты: `tests/test_meta_review.py`.

## Устаревшее (не использовать)

- Старые имена `harness-core` / `harness-work` / `harness-console` заменены на
  `fah-core` / `fah-work` / `fah-console` (CV156); в живых конфигах, коде и
  документах их быть не должно.
- sandbox/lab удалены 2026-12-09; манифесты остались архивными (`enabled:
  false`) только как фикстуры тестов.
- Gemini заменён на одну `NVIDIA_API_KEY` (CV148).
- Ручной merge не норма: авто-merge контуром AI-review + trusted merger.

## Локальная проверка

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m py_compile scripts/*.py
```

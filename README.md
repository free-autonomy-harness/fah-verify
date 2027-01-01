# fah-verify — внешний проверяющий FAH

**Что это.** `fah-verify` — независимый внешний слой проверки автономного
конвейера FAH. Живёт в отдельном репозитории и **не требует никаких workflow в
целевых проектах**.

**Зачем.** `core / publish` создаёт PR и посылает `repository_dispatch` сюда.
fah-verify скачивает artifact агента, применяет патч к чистому clone на
`base_sha` из `meta.json` (не к head PR), прогоняет свои проверки из
`checks.yml` и ставит commit status `external/verify` на head PR.
`core / publish` перед merge ждёт этот статус (флаг
`require_external_verify: true` в `targets/<alias>.yml` манифеста target'а).

**Три фазы без общего процесса с токеном** (`scripts/verify.py`):

1. `prepare` (доверенный job, `TARGET_TOKEN`): checkout target'а на base SHA
   + применение патча; код target'а не исполняется.
2. `run-checks` (job **без секретов**): проверки по подготовленному checkout;
   head SHA берётся из `metadata.json`, а не argv/env.
3. `post-status` (доверенный job, `TARGET_TOKEN`): ставит
   `external/verify` в любом терминальном исходе (`always()`), включая
   падение/таймаут предыдущих фаз.

Проверки `checks.yml` — свои, не копия `targets/*.yml` core. Guard в `fah-core`
дополнительно блокирует сгенерированные каталоги и клиентские секреты на
уровне добавленных строк патча. Target, объявленный в `modes:` или `profiles:`
без отдельного блока `targets:` (например, `fain`, `lab`), получает общий
`readme-exists` baseline плюс проверки своего режима; target, не объявленный
нигде (`targets:`/`modes:`/`profiles:`), — fail-closed (`unknown target`).

## Workflow репозитория

- `.github/workflows/verify.yml` — `external / verify`: `pull_request` (self-verify
  PR в самом `fah-verify`: base checkout, target `core`, ref-режим) и
  `repository_dispatch` (`verify-patch`, `verify-ref`, `verify-live`) +
  `workflow_dispatch`. Jobs: `prepare` → `checks` (без токена) → `status`
  (`always()`) → агрегирующий `verify` (обязательный check, зелёный только при
  реальном `external/verify=success`). Ручной `workflow_dispatch` в
  доверенных job'ах разрешён только с `main`.
- `.github/workflows/meta-review.yml` — `verify / meta-review`: только
  `repository_dispatch` (`meta-review`) и `workflow_dispatch` (ручной прогон
  с `main`). Публикует check run `meta-review` и обычный комментарий в PR.
- `.github/workflows/ci.yml` — CI самого `fah-verify`: на `push` в `main` и
  `pull_request` ставит Python 3.12 и Node 22, ставит `requirements.txt` и
  гоняет `python -m unittest discover -s tests -v`.

## `checks.yml`: контракт policy

`checks.yml` лежит здесь и читается из base checkout'а (PR не может поменять
политику собственной проверки). Секции:
- `targets: <alias>: [{name, run, timeout_seconds}]` — shell-проверки target'а;
  target без своего блока (но объявленный в `modes:`/`profiles:`) получает
  baseline `readme-exists`; target, не объявленный нигде, — fail-closed
  (`unknown target`);
- `modes: <alias>: site | app | python | bot` — явный режим, приоритетнее;
- `profiles: <alias>: static-site | node-app | node-vite` — исторические
  алиасы режимов.

Неизвестное имя режима/профиля — fail-closed. `timeout_seconds` каждой
проверки дополнительно ограничивается общим бюджетом `VERIFY_BUDGET_SECONDS`
(по умолчанию 4800 с в workflow при 90-минутном job). Таймаут проверки
убивает всю process group (bash/npm/node/playwright), а не только shell.
Проверка, чей тестовый раннер сообщил «Ran 0 tests»/пустой прогон, считается
failed.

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
`sandbox/lab: app`, `fain: site`, `console: app`, `core: python`.
`sandbox` и `lab` — архивные (`enabled: false` в их манифестах
`targets/sandbox.yml` и `targets/lab.yml` в `fah-core`). Актуальное состояние
файла — см. `checks.yml`: объявлены
`sandbox`, `lab`, `fain`, `console` и `core`; у `sandbox`, `console` и `core`
есть свои блоки `targets:`, у `fain`/`lab` — baseline `readme-exists` +
проверки режима.

Live-прогоны контракта режимов идут через `repository_dispatch`
(`verify-ref` / `verify-live` / `verify-patch`); workflow `verify.yml`
запускается также для PR в самом `fah-verify` (self-verify).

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
Preview берётся из npm-скрипта `preview` (`package.json`) или локального
`vite` binary.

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
истекли по таймауту, чтобы publish не висел на «missing status». Агрегирующий
job `verify` зелёный только при реальном `external/verify=success` от `status`.

Политики лежат здесь, а не в core — проверяющий действительно независим.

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
5. В манифесте target'а `targets/<alias>.yml` выставить
   `require_external_verify: true`.

До шагов 3–4 внешняя проверка выключена: publish не dispatch'ит её.

Branch protection для `fah-verify` применяется автоматически через
`manage / settings` (новые репо организации подхватываются по cron за 30 мин).

## Независимый LLM-ревьюер meta-edit, kernel, target-register и manual-channel PR

`verify / meta-review` — вторая пара глаз для правок базового харнеса:

- **meta-edit**: PR в `fah-work` с label `harness:meta-edit`. Мета-редактор
  (`fah-core / harness-edit`) создаёт PR, но не merge'ит — merge живёт в
  `fah-manage-settings` (`manage / harness-edit-merge`) и требует вердикта
  этого ревьюера. Ровно один файл из allow-list + урок из `memory/published.json`.
- **kernel** (CV152): PR в `fah-core` с ветки `harness/issue-*` без label
  `harness:meta-edit`. Контекст — задача из issue. Multi-file разрешён;
  immune-пути `manage-settings/` и `verify/` в diff → reject до вызова LLM.
  Merge выполняет `manage / kernel-merge` при зелёных гейтах.
- **target-register**: автоматический PR `fah-core` с ветки
  `harness/target-register/<alias>` — детерминированно ограничен одним
  манифестом `targets/<alias>.yml`, контекст — issue создания target'а.
- **manual-channel**: включается только явным payload/CLI
  `--mode manual-channel` (не по имени ветки), требует строгий `channel_id` и
  exact head SHA; issue-контекст можно передать явно.

Ревьюер читает diff PR, урок/issue из `memory/published.json` (meta-edit) или
issue (kernel/target-register/manual-channel), спрашивает LLM через
декларативные потоки ревью (`review.streams` в `fah.config.yml`; NVIDIA-
потоки 1–4 и 6 идут на `nvidia/nemotron-3.5-super-vl-120b-a12b`, поток 5 —
резерв-роутер `freellmapi/auto`), публикует check run `meta-review`
(success = approve, failure = reject) и обычный комментарий в PR с причинами
вердикта. GitHub review (`APPROVE`/`REQUEST_CHANGES`) не создаётся:
единственным merge-гейтом остаётся check run `meta-review`.
Вердикты: `approve` (success), `reject` (failure), `unavailable` (failure —
ревьюер не дал вердикта; fail-closed).

Потоки ревью (`scripts/review_streams.py` — единый источник правды,
`review.streams` в `fah.config.yml`): потоки 1–4 и 6 несут стабильную
`nvidia/nemotron-3.5-super-vl-120b-a12b` (владелец 2026-12-22: качество ниже
minimax/inkling/glm, но модель всегда работает и гейт не встаёт), поток 5 —
резерв-роутер `freellmapi/auto`. glm в харнес-цепочках больше не
используется; запрет glm как модели OpenCode-субагентов остаётся в силе
(другой контур). deepseek/mistral dormant: deepseek подключается только
декларативно через `CHEAPLLM_API_KEY` с graceful skip без секрета, mistral
на NVIDIA мёртв (HTTP 410) и не воскрешается. Поток 4 объявлен с
`key_env: NVIDIA_API_KEY_2` (lease/ёмкость), поток 5 — с `FREELLMAPI_KEY`,
остальные — с `REVIEW_API_KEY`; вызов LLM идёт с ключом потока (при
отсутствии/401 — следующий живой ключ).
`select_stream` берёт свободный поток с наименьшим номером; все заняты —
явная fail-closed ошибка (с bounded ожиданием в workflow). Workflow
(`.github/workflows/meta-review.yml`, шаг «Select review stream») выбирает
поток по live lease'ам и передаёт скрипту `--stream` (`--fallback-streams`
для failover). `REVIEW_MODEL`-цепочка workflow — legacy fallback (поток 1):
используется только если `--stream` пуст (`scripts/meta_review.py`,
`_resolve_attempt_chain`). SubQ — спящий провайдер: активных SubQ-маршрутов и
ключей нет (убраны 2026-12-21; блок `providers.subq` оставлен для канона
семейства в коде/тестах, workflow секреты `SUBQ_*` не прокидывает).

### Harness² в meta-review

Схема `review.harness2` в `fah.config.yml` (спека fah-verify#77; конфиг
fah-verify#79, движок fah-verify#81, отчёт/метрики fah-shell#81):
N ревью-кандидатов параллельно поверх того же single-call механизма, затем
assembler, который ВСЕГДА синтезирует СВОЙ вердикт по diff'у (не голосование и
не выбор «лучшего» кандидата); `merge_policy: synthesis`. Поля секции
(`candidates`, `min_candidates`, `candidate_streams`, `assembler_stream`,
`strategies`, `memory_modes`, `assembler_reserve_seconds`, `merge_policy`,
`fallback_policy`, `scope`) обязательны и строго валидируются
(`scripts/review_streams.py`); env `REVIEW_HARNESS2_*` перекрывает файл.
Тексты стратегий — `review/strategy_*.md`, assembler —
`review/meta_review_assembler_prompt.md`. Движок —
`scripts/harness2_review.py`; отчёт/метрики согласия — в `fah-shell`
(скрипт `scripts/meta_review_report.py` в `fah-shell`). В live `fah.config.yml` на `main` сейчас
`enabled: false` (включение — отдельным открытым PR). При выключенной
схеме путь байт-в-байт прежний single-call. Деградация (`min_candidates`,
assembler недоступен/не уложился в резерв) — `fallback_policy:
consensus_or_reject`; все кандидаты мертвы — `unavailable`.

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
Перед основным циклом попыток workflow включает короткую preflight-пробу
доступности кандидатов (`REVIEW_PREFLIGHT_TIMEOUT=10`; script default `0` —
выключена), чтобы мёртвый провайдер не выжигал бюджет.

| Параметр | Workflow env (`meta-review.yml`) | Script defaults (`meta_review.py`) |
|---|---|---|
| legacy primary, `REVIEW_MODEL` | `vars.REVIEW_MODEL` или `nvidia/nemotron-3.5-super-vl-120b-a12b` | `nvidia/nemotron-3.5-super-vl-120b-a12b` (`DEFAULT_MODEL`) |
| legacy fallback, `REVIEW_FALLBACK_MODELS` | `nvidia/nemotron-3.5-super-vl-120b-a12b` | `nvidia/nemotron-3.5-super-vl-120b-a12b` |
| попытки, `REVIEW_MAX_ATTEMPTS` | `2` | `2` |
| бюджет review, `REVIEW_BUDGET_SECONDS` | `1800` с минус ожидание потока (пол `1320`) | `1500` с |
| timeout попытки, `REVIEW_LLM_TIMEOUT` | `600` с | `600` с |
| резерв публикации, `REVIEW_PUBLISH_RESERVE_SECONDS` | `60` с | `60` с |
| preflight-проба, `REVIEW_PREFLIGHT_TIMEOUT` | `10` с | `0` (выкл.) |
| job timeout | `40` мин | — |

Бюджеты workflow сейчас 1800/600/60 при job timeout 40 мин: 1800 с базовый
бюджет цепочки, 600 с timeout попытки, 60 с резерв публикации, плюс
FreeLLMAPI-роутер (Start ≤5 мин, Stop ≤1 мин). Шаг «Select review stream»
ждёт свободный поток с backoff до 600 с (lease умершего прогона держит поток
до TTL), а «Fit review budget to lease wait» вычитает фактическое ожидание из
бюджета ревью (пол 1320 с — две полные попытки + резерв), поэтому ожидание не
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
`GITHUB_OUTPUT`/`--out`). Ручной `workflow_dispatch` reuse не использует.

Усечение diff и chunking (`scripts/meta_review.py`): `MAX_DIFF_CHARS=200_000`
не ослабляется. `prepare_diff` при превышении лимита начинает подготовленный
diff с заголовка «... (diff обрезан / diff truncated: ...)» ДО содержимого и
заканчивает прежним маркером «... (diff обрезан)», а `diff_truncated: bool`
попадает в result JSON и в summary check run `meta-review`. Во все четыре
промпта (meta-edit/kernel/target-register/manual-channel) передаётся полный
манифест файлов из files API (не усекается вместе с diff). Для неусечённого
diff'а в коридоре (`CHUNK_THRESHOLD_CHARS=60_000` … `MAX_DIFF_CHARS`) он
режется на чанки по файлам (`CHUNK_MAX_CHARS=40_000`, `MAX_CHUNKS=8`;
env `REVIEW_CHUNK_THRESHOLD_CHARS`/`REVIEW_CHUNK_MAX_CHARS`/`REVIEW_MAX_CHUNKS`),
каждый чанк ревьюится отдельно, агрегация `reject > unavailable > approve`;
approve возможен только при полном покрытии (`content_complete`). Файлы без
`patch` (binary/too large) при усечении сначала пробуются blob-fallback'ом
(синтез секций из blob'ов base/head, лимиты blob/chunks, `force_full`
чанкование); если fallback не удался — детерминированный reject до вызова
LLM с именем файла. Также `check_changed_files_count` fail-closed сверяет
files API с `changed_files` PR (cap 3000). При усечённом diff approve
запрещён: prompt требует reject «diff truncated», а код понижает approve
модели до reject (`finalize_verdict` / `finalize_coverage_verdict`).

Утверждения ревьюера об отсутствии символа («импорта X нет», «X не
определён») проверяются по ПОЛНОМУ содержимому файла на exact head, а не по
показанным hunk'ам: hunk-контекст неполон, и импорт мог остаться вне него
(fah-verify#58, живой случай fah-shell#54). Если символ реально есть,
фрагмент переспрашивается один раз с доказательством (`file:line`); если
символ действительно отсутствует, reject остаётся (fail-closed).

Task-spec для reject: шаг «Build meta-review task-spec» вызывает
`scripts/meta_review_task.py` и публикует artifact `meta-review-task` (kind
`meta-review`, контракт fah-work#81) — reject даёт задачу, approve и
unavailable задач не дают; дедуп по `(pr, head_sha, run_id)`, cap 2 сигнала на
PR (третий помечается `capped`); секреты маскируются. Issue/лейблы не
создаются — спеку потребляет task-runner. Отдельный локальный прогон без
публикации: `local_precheck.py <owner/repo> <pr>` (читает GitHub API по
`GH_TOKEN`, все записи перехватывает, секреты редактирует).

Триггеры: только `repository_dispatch` (`meta-review`) и
`workflow_dispatch`. `pull_request` удалён: для него GitHub исполнял
workflow/checkout из кода PR с reviewer App-токеном и `REVIEW_API_KEY`, а
meta-edit триггер был мёртв (snapshot `memory/published.json` читался из base
`fah-verify`, где его нет). События opened/synchronize/reopened не
используются: вердикт запрашивается явным dispatch.

Настройка: reviewer-ключ задаётся цепочкой `REVIEW_API_KEY` (explicit,
необязателен) → NVIDIA Q2 по `review.key_chain: [nvidia]`
(`VERIFY_NVIDIA_API_KEY` или `NVIDIA_API_KEY_2..16`); SubQ-ключи из цепочки
убраны 2026-12-21 (провайдер спящий), отдельный `REVIEW_API_KEY` больше не
обязателен. Ключи SubQ и NVIDIA не подменяют друг друга. Отдельный reviewer App
установлен на репо с meta-edit PR. Новый секрет для токена
задавать не нужно: токен выпускается по `REVIEWER_APP_ID` (repo-секрет
`fah-verify`, уже задан) + существующему организационному `APP_PRIVATE_KEY`
— это ключ именно reviewer App, им meta-review работает и прежде. Fallback
id на организационный `APP_ID` запрещён; от подмены ключа защищает pin по
id: preflight до выпуска токена fail-closed требует непустые selected id,
переменную `EXPECTED_REVIEWER_APP_ID` (vars) и `APP_PRIVATE_KEY`, а после
выпуска токена identity-check (`scripts/reviewer_app_identity.py`) минтит
RS256 JWT из `APP_PRIVATE_KEY` (`openssl` subprocess, без новых
зависимостей), делает `GET /app` этим JWT и сверяет `id` ответа с
`EXPECTED_REVIEWER_APP_ID` — чужой ключ даст чужой id: mismatch или ошибка —
fail, в лог попадает только match/mismatch (без id/ключей/токенов). Права
токена: `Checks: write` + `Issues: read` + `Pull requests: write` +
`Contents: read` (`Issues: read` достаточно для чтения issue-контекста).
`Pull requests: write` обязателен GitHub App для комментария к PR; скрипт
публикует именно обычный issue-comment, а не GitHub review.

Post-verdict wake merge-train (после вердикта, `if: always()`): шаги
«Prepare train wake» → «Train wake App token» → «Wake merge-train» шлют
advisory `repository_dispatch` `producer-complete` в merge-train
(`fah.config.yml` `repos.manage`, override `vars.HARNESS_MANAGE_REPO`) с
payload `{repository, pr, head_sha}` — train сразу перечитывает API, а не
ждёт schedule/чужой ci-run. Токен — отдельный узкий токен harness-bot App
(`secrets.APP_ID` + `secrets.APP_PRIVATE_KEY`, `repositories` = только
manage, `contents: write`); reviewer App-токен не расширяется. Любой сбой
(пустой `APP_ID`, невалидные координаты, 403/404, сеть) — fail-soft:
wake пропускается с редактированной причиной в логе, job ревью не краснеет.
Скрипт: `scripts/wake_train.py`, тесты: `tests/test_wake_train.py`.

Промпты: `review/meta_review_prompt.md`, `review/kernel_review_prompt.md`,
`review/target_register_review_prompt.md`,
`review/manual_channel_review_prompt.md`, `review/meta_review_assembler_prompt.md`,
стратегии Harness² `review/strategy_focused.md`, `review/strategy_adversarial.md`;
код: `scripts/meta_review.py`, `scripts/harness2_review.py`,
`scripts/meta_review_task.py`, `scripts/review_streams.py`,
`scripts/stream_lease.py`, `scripts/nvidia_key.py`,
`scripts/reviewer_app_identity.py`, `scripts/freellmapi_redact.py`,
`local_precheck.py`; тесты: `tests/test_meta_review.py`,
`tests/test_meta_review_workflow.py`, `tests/test_harness2_review.py`,
`tests/test_harness2_config.py`, `tests/test_meta_review_task.py`,
`tests/test_review_streams.py`, `tests/test_stream_lease.py`,
`tests/test_nvidia_key.py`, `tests/test_reviewer_app_identity.py`,
`tests/test_freellmapi_redact.py`, `tests/test_local_precheck.py`.

## Устаревшее (не использовать)

- Старые имена `harness-core` / `harness-work` / `harness-console` заменены на
  `fah-core` / `fah-work` / `fah-console` (CV156); в живых конфигах, коде и
  документах их быть не должно.
- sandbox/lab удалены 2026-12-09; манифесты остались архивными (`enabled:
  false`) только как фикстуры тестов.
- Gemini заменён на одну `NVIDIA_API_KEY` (CV148).
- GLM в харнес-цепочках больше не используется; запрет glm как модели
  OpenCode-субагентов остаётся в силе (другой контур).
- SubQ — спящий провайдер: активных SubQ-маршрутов/ключей нет (убраны
  2026-12-21), workflow секреты `SUBQ_*` не прокидывает.
- Harness²-lab и отчёты (`scripts/meta_review_report.py`, `scripts/ab_report.py`
  в `fah-shell`) живут в `fah-shell`; сам движок и промпты схемы — в этом
  репозитории.
- Ручной merge не норма: авто-merge контуром AI-review + trusted merger.

## Локальная проверка

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m py_compile scripts/*.py local_precheck.py
```

В репозитории 28 тестовых модулей (`tests/test_*.py`); установка Node 22 нужна
для тестов `node_vite_smoke.cjs` (в CI `ci.yml` ставится).

# harness-verify

Внешний проверяющий для FAH. Живёт в отдельном репозитории и **не** требует
никаких workflow в целевых проектах.

Принцип: `core / publish` создаёт PR и посылает `repository_dispatch` сюда.
Этот репозиторий скачивает artifact `work / agent`, применяет патч к чистому
clone **`base_sha` из `meta.json`** (не к head PR — там патч уже закоммичен),
прогоняет свои проверки из `checks.yml` и ставит commit status `external/verify`
на head PR. `core / publish` перед merge ждёт и этот статус (включается флагом
`require_external_verify: true` в `core/targets/<alias>.yml`).

Проверки `checks.yml` — свои, не копия `core/targets/*.yml`. Для sandbox это
`readme-exists`, `no-generated-artifacts` и `no-client-secrets`; для core —
`python-syntax`. Guard в `core` дополнительно блокирует сгенерированные каталоги
и клиентские секреты на уровне добавленных строк патча. Новый target без отдельной
записи (например, `lab`) получает общий `readme-exists` baseline — копировать
команды не нужно, профиль обнаружится автоматически.

## Профили: static-site и node-app

Словарь профилей общий с `core/verify/profiles.py` — оба слоя проверки
выбирают набор проверок одинаково:

| Профиль | Кому | Проверки |
|---|---|---|
| `static-site` | статический сайт (HTML + ассеты, без node-зависимостей) | структура HTML, локальные ссылки, live-URL после деплоя |
| `node-app` | Node-приложение | `npm ci`, typecheck, unit-тесты, production build, trusted browser smoke |

`node-vite` — историческое имя, остаётся синонимом `node-app` (старые манифесты
и payload'ы работают как раньше).

Выбор профиля (по приоритету):

1. `--profile static-site|node-app` в CLI;
2. секция `profiles:` в `checks.yml` (явный профиль target'а);
3. auto-detect по checkout'у: `package.json` с зависимостями или vite-конфигом →
   `node-app`; иначе → `static-site`.

Неизвестное имя профиля — ошибка (`external/verify=failure`), а не «всё зелёное».
Сломанный `package.json` при auto-detect — тоже ошибка: профиль не угадывается.

Профиль `static-site` **не требует `npm ci`**: у статического сайта нет
node-зависимостей, проверяются только HTML-структура и локальные ссылки
(`href`/`src` на файлы репозитория; внешние ссылки, якоря и абсолютные пути
Pages не проверяются). Явно объявленный профиль строгий: отсутствие входной
HTML-страницы в корне — ошибка. При auto-detect репозиторий без HTML — не
сайт, и такие проверки не добавляются вовсе.

Для post-deploy `verify-live` у `static-site` проверяется опубликованная
страница по HTTP (200 + непустой HTML) — браузерный smoke не нужен, потому что
node-зависимостей у сайта нет. У `node-app` live-проверка остаётся браузерной.

## Node/Vite profile (auto-detect)

Если в checkout есть Vite config или dependency `vite`, после static checks verifier
автоматически добавляет единый профиль для любого target:

1. `npm ci` (нужен `package-lock.json`);
2. `npm run typecheck`;
3. `npm run test:coverage` или `npm test`;
4. `npm run build`;
5. установка pinned Chromium из `@playwright/test` target;
6. trusted production-browser smoke против `vite preview` и `/<repo>/`.

Профиль fail-closed: отсутствие lockfile, обязательных scripts или
`@playwright/test` является ошибкой, а не silently skipped check. Browser проверяет,
что production HTML не содержит `/src/main.tsx`, built JS/CSS отдаются с правильным
MIME, страница отрисовала воспринимаемый контент (текст, медиа, canvas или
интерактив — не только чат-контролы), не застряла на `Loading…`, а
console/page/network errors отсутствуют.
Скриншот и JSON diagnostics загружаются artifact-ом `browser-diagnostics-<sha>`.
Таким образом onboarding нового Vite target не требует отдельных shell-команд.

Для post-deploy `verify-live`/`mode=ref` можно передать `live_url`: после checkout и
build тот же trusted browser запускается против опубликованного URL и ставит
`external/verify` на указанный `head_sha`. Пример payload:

```json
{
  "event_type": "verify-live",
  "client_payload": {
    "mode": "ref",
    "target": "sandbox",
    "target_repo": "OWNER/harness-sandbox",
    "head_sha": "<merge_sha>",
    "live_url": "https://OWNER.github.io/harness-sandbox/"
  }
}
```

Есть второй режим — `verify-ref` (`--skip-patch`): он проверяет уже запушенный
коммит без патча. Его использует авто-revert: у revert PR нет artifact, но
branch protection всё равно требует `external/verify`. Путь подтверждён вживую
2026-12-04: revert PR `harness-sandbox#14` получил `external/verify=success`
(run `47321590439`) до merge, после чего откат смержен. Запуск вручную:

```bash
python scripts/verify.py --artifact-dir artifact --checks checks.yml \
  --target core --target-repo OWNER/harness-core \
  --head-sha <sha> --token "$TARGET_TOKEN" --skip-patch
```

При запуске через `workflow_dispatch` в режиме `ref` поля `work_repo` и
`run_id` можно оставлять пустыми: они нужны только для `patch` (скачивание
artifact) и проверяются отдельным шагом только в этом режиме.

Verifier всегда выставляет `external/verify` — success или failure — даже если
упал clone/fetch/apply или же ошибка случилась до запуска проверок (нет токена,
нечитаемый `checks.yml`, отсутствует/битый `meta.json`, пустой `patch.diff`);
это не даёт publish висить 10 минут на «missing status». На случай, когда
`verify.py` вообще не запустился (не скачался artifact, не прошла валидация
входов, сломан интерпретатор), в workflow есть шаг `if: always()`, который
поставляет failure-статус сам. Поэтому повторной публикации статуса не бывает:
`verify.py` помечает успешную публикацию через `$GITHUB_OUTPUT`, и fallback срабатывает только
если отметки нет. Команды проверок получают минимальный env и не видят токены
раннера.

Policies лежат здесь, а не в core — поэтому проверяющий действительно независим.

## Установка

1. Создать репозиторий `free-autonomy-harness/harness-verify` и запушить сюда этот каталог.
2. Установить GitHub App `free-autonomy-harness-bot` на `harness-verify`.
3. Секреты `APP_ID` и `APP_PRIVATE_KEY` сделать **организационными**
   (Settings org → Secrets and variables → Actions → New organization secret),
   видимость **All repositories** — тогда workflow видит их без локальных копий.
   Тот же App уже используется в `harness-core`/`harness-work`; отдельного ключа не нужно.
4. В `harness-core`: Variable `HARNESS_VERIFY_REPO=free-autonomy-harness/harness-verify`.
5. В `core/targets/<alias>.yml` выставить `require_external_verify: true` (уже выставлено).

До шагов 3–4 внешняя проверка выключена: publish не dispatch'ит её и не ждёт статус.

Branch protection для `harness-verify` применяется автоматически через
`manage / settings` (новые репо организации подхватываются по cron за 30 минут).

## Независимый LLM-ревьюер meta-edit и kernel PR (P-H2.7b, CV152)

`verify / meta-review` — вторая пара глаз для правок базового харнеса. Два режима
(выбор по самому PR, без параметров):

- **meta-edit** (P-H2.7b): PR в `harness-work` с label `harness:meta-edit`.
  Мета-редактор (`core / harness-edit`) создаёт PR, но **не merge'ит** его: merge
  живёт в `manage-settings` (`manage / harness-edit-merge`) и требует успешного
  вердикта этого ревьюера. Ровно один файл из allow-list + урок из
  `memory/published.json` (см. ниже).
- **kernel** (CV152): PR в core с ветки `harness/issue-*` без label
  `harness:meta-edit`. Контекст для ревью — задача из issue (ссылка
  `issues/<n>` в body PR или номер из ветки; issue читается из того же
  репозитория). Multi-file разрешён; урок и `published.json` не требуются;
  immune-пути `manage-settings/` и `verify/` в diff → reject до вызова LLM.
  Промпт: `review/kernel_review_prompt.md`. Merge выполняет
  `manage / kernel-merge` при зелёных гейтах.

Общее для обоих режимов:

Ревьюер (meta-edit режим):

1. читает diff PR и тело PR (id урока-источника);
2. читает урок из versioned snapshot `memory/published.json` целевого репозитория;
3. спрашивает LLM по NVIDIA-маршруту (`https://integrate.api.nvidia.com/v1/chat/completions`,
   модель по умолчанию `moonshotai/kimi-k3.1-pro`, переопределяется repo variable `REVIEW_MODEL`);
4. публикует check run `meta-review` на head SHA PR: `success` (approve) или `failure` (reject).

В kernel режиме шаги 1–4 те же, но вместо урока — issue из body PR (fetch из того же
репозитория), вместо allow-list — immune-paths guard, вместо
`meta_review_prompt.md` — `kernel_review_prompt.md`.

Fail-closed:

- нет секрета `REVIEW_API_KEY` → conclusion `failure` + комментарий «reviewer unavailable»;
  approve без ключа невозможен;
- непарсимый/пустой ответ LLM → `failure`;
- любой сбой (нет label/ветки kernel-режима, PR не из allow-list, урок не найден,
  issue не читается, immune-путь в diff, diff пуст) → `failure` с причиной;
- если скрипт не успел опубликовать check run, workflow ставит `failure` сам (fallback-шаг).

Триггеры: `repository_dispatch` (`meta-review`, payload `repo`/`pr`/`head_sha`),
`pull_request` с label `harness:meta-edit` (для PR в этом же репозитории),
`workflow_dispatch` (ручной прогон).

Настройка (один раз):

1. секрет `REVIEW_API_KEY` в `harness-verify` (org- или repo-level) — отдельный
   ключ ревьюера, ключ агента не переиспользуется;
2. App `free-autonomy-harness-bot` должен быть установлен на репозиторий с
   meta-edit PR и иметь `Checks: write` + `Issues: write` + `Contents: read`.

Промпты: `review/meta_review_prompt.md` (meta-edit), `review/kernel_review_prompt.md`
(kernel); код: `scripts/meta_review.py`; тесты: `tests/test_meta_review.py`.

## Локальная проверка

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m py_compile scripts/*.py
```

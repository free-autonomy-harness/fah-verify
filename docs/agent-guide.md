# Справочник агента: fah-verify

Компактный рабочий справочник для агента/субагента, работающего с внешним
проверяющим `fah-verify` (независимый слой проверки FAH).

## Где что лежит

| Путь | Назначение |
|---|---|
| `checks.yml` | проверки target'ов (свои, не копия `core/targets/*.yml`) |
| `scripts/verify.py` | основной скрипт проверки: clone → apply → checks → status `external/verify` |
| `scripts/meta_review.py` | независимый LLM-ревьюер (meta-edit и kernel режимы) |
| `scripts/static_site.py`, `scripts/node_vite.py`, `scripts/profiles.py` | профили проверок |
| `scripts/node_vite_smoke.cjs` | доверенный браузерный smoke (Playwright) |
| `scripts/post_verify_status.py` | last-resort failure status (fallback шага `status`) |
| `review/meta_review_prompt.md`, `review/kernel_review_prompt.md`, `review/target_register_review_prompt.md`, `review/manual_channel_review_prompt.md` | промпты ревьюера (все четыре — с манифестом файлов и правилом усечения) |
| `.github/workflows/verify.yml` | `verify-patch`, `verify-ref`, `verify-live` |
| `.github/workflows/meta-review.yml` | `verify / meta-review` |
| `.github/workflows/ci.yml` | нативный CI |
| `tests/` | юнит-тесты без сети |

## Режимы и профили

`fah-verify` проверяет целевой репозиторий в одном из четырёх режимов:

| Режим | Для чего | Проверки |
|---|---|---|
| `site` | статический сайт | HTML, локальные ссылки, live-URL |
| `app` | Node/Vite-приложение | `npm ci`, typecheck, тесты, build, браузерный smoke |
| `python` | Python-проект | компиляция, unittest, артефакты, секрет-гигиена |
| `bot` | серверный Python-бот | как `python`, плюс bot-маркеры и bot-секреты |

Выбор режима (приоритет, выше — сильнее):

1. `--mode` в CLI (`site`, `app`, `python`, `bot`);
2. секция `modes:` в `checks.yml`;
3. `--profile` в CLI (исторический профиль);
4. секция `profiles:` в `checks.yml` (историческая);
5. автодетект по checkout'у (`bot > python > app > site`).

Алиасы исторических имён профилей: `static-site` → `site`,
`node-app` → `app`, `node-vite` → `app`. Неизвестный профиль/режим — ошибка.

Секция `modes:` в `checks.yml` (контракт, общий с `core`):
`sandbox/lab: app`, `fain: site`, `console: app`, `core: python`
(`console`/`core` добавляют GLM). Актуальное состояние — см. `checks.yml`:
объявлены `sandbox`, `lab`, `fain`, `console` и `core`.

Live-прогон нового контракта на целевых репозиториях ещё впереди: после
коммита `5ece43e` прогонялся только нативный CI репозитория `verify`; целевые
target'ы (`fain`, `console`, `core`, `sandbox`, `lab`) в live-прогоне ещё не
участвовали.

Immunity: `verify.py` импортирует только собственные модули `scripts/` —
никаких импортов из `fah-core`/`fah-work`; политики лежат здесь, а не в core.

## Режимы запуска

- `verify-patch`: скачивает artifact `work / agent`, применяет патч к
  `base_sha` из `meta.json`, прогонит проверки, ставит `external/verify`.
- `verify-ref` (`--skip-patch`): проверяет уже запушенный коммит без патча
  (использует авто-revert).
- `verify-live` (`mode=ref` + `live_url`): браузер против опубликованного URL,
  ставит `external/verify` на `head_sha`.

Verifier всегда выставляет `external/verify` (success/failure), даже при
падении clone/fetch/apply. Проверки идут в отдельном job без токена, а
отдельный job `status` (`if: always()`) создаёт токен и ставит failure, если
prepare/checks упали, пропущены или истекли по таймауту.

## Meta-review (AI-ревьюер)

- **meta-edit**: PR в `fah-work` с label `harness:meta-edit`; ровно один файл
  из allow-list + урок из `memory/published.json`.
- **kernel** (CV152): PR в `fah-core` с ветки `harness/issue-*`; immune-пути
  `manage-settings/` и `verify/` → reject до LLM.
- Маршрут LLM: обычные модели — NVIDIA; модель с префиксом `subq/` — прямой
  провайдер SubQ (`https://api.subq.ai/v1`, ключ `SUBQ_API_KEY`), не NVIDIA.
  Ключ ревьюера `REVIEW_API_KEY` не подменяется ключом агента: NVIDIA-пул в
  него не пишется, fallback на `NVIDIA_API_KEY` запрещён.
- Потоки ревью (`scripts/review_streams.py`, `DEFAULT_STREAMS`): 1:
  `minimaxai/minimax-m3.1-flash` → `z-ai/glm-5.3-flash`; 2:
  `thinkingmachines/inkling-2-small` → `mistralai/mistral-large-4-1t-a52b`;
  3: `moonshotai/kimi-k3.1-pro`; 4: `subq/subq-savant-1.4` (SubQ).
  `select_stream` предпочитает свободный SubQ-поток, иначе lowest-numbered
  free; все заняты — fail-closed ошибка. Workflow выбирает поток и передаёт
  `--stream` (`meta-review.yml`, шаг «Select review stream»).
- Дефолты различаются: workflow `meta-review.yml` — `REVIEW_MODEL`
  `minimaxai/minimax-m3.1-flash` (если `vars.REVIEW_MODEL` пуст),
  `REVIEW_FALLBACK_MODELS=z-ai/glm-5.3-flash`, `REVIEW_MAX_ATTEMPTS=2`,
  бюджеты 1500/600/60 с; скрипт `scripts/meta_review.py` — `DEFAULT_MODEL`
  `z-ai/glm-5.3-flash`, `FALLBACK_MODELS=(minimaxai/minimax-m3.1-flash,)`.
  `REVIEW_MODEL`-цепочка — legacy fallback (поток 1) только при пустом
  `--stream` (`_resolve_attempt_chain`).
- Fallback — при ошибке вызова и при непарсимом ответе; уже распарсенный
  вердикт (approve/reject) не переспрашивается. Бюджет deadline-aware: env
  `REVIEW_BUDGET_SECONDS` (default 1500 с от начала review),
  `REVIEW_LLM_TIMEOUT` (default 600 с),
  `REVIEW_PUBLISH_RESERVE_SECONDS` (default 60 с); остаток <60 с — остановка
  failure.
- Fail-closed: нет `REVIEW_API_KEY` → failure; непарсимый ответ всех моделей
  цепочки → failure; недоступность всех моделей цепочки → failure (не approve).
- Усечение diff (`prepare_diff`, лимит `MAX_DIFF_CHARS=200_000`): заголовок
  «... (diff обрезан / diff truncated: ...)» до diff + прежний маркер в конце;
  `diff_truncated` — в result JSON и summary check run. Все четыре промпта
  получают полный манифест файлов; при усечении approve запрещён (reject
  «diff truncated», код понижает approve модели), а файл без `patch` по files
  API при усечении — reject до LLM независимо от модели.
- Token reviewer App — `REVIEWER_APP_ID` (repo-секрет уже задан) +
  существующий организационный `APP_PRIVATE_KEY` (ключ именно reviewer App,
  отдельный секрет не нужен). Fallback id на `APP_ID` запрещён; от подмены
  защищает pin по id. Preflight до выпуска токена требует непустые
  selected id, переменную `EXPECTED_REVIEWER_APP_ID` и `APP_PRIVATE_KEY`
  (fail-closed, значения не печатаются). После выпуска токена
  identity-check минтит RS256 JWT из `APP_PRIVATE_KEY` (openssl subprocess,
  без новых зависимостей), делает `GET /app` этим JWT и сверяет `id` с
  `EXPECTED_REVIEWER_APP_ID`: mismatch/ошибка → fail, в логе только
  match/mismatch без id/ключей/токенов. Права токена: `Contents: read`,
  `Checks: write`, `Issues: read`, `Pull requests: write`.
- Результат публикуется обычным комментарием в PR; GitHub review
  (`APPROVE`/`REQUEST_CHANGES`) не создаётся. Merge-гейт — только check run
  `meta-review` на head SHA.

Триггеры: только `repository_dispatch` (`meta-review`) и
`workflow_dispatch`. `pull_request` удалён: workflow/checkout из кода PR
исполнялись с reviewer App-токеном и `REVIEW_API_KEY`, а meta-edit триггер
был мёртв (snapshot из base `fah-verify`).

## Устаревшее (не использовать)

- Старые имена `harness-core` / `harness-work` / `harness-console` заменены на
  `fah-core` / `fah-work` / `fah-console` (CV156); в живых конфигах, коде и
  документах их быть не должно.
- sandbox/lab удалены 2026-12-09 (манифесты архивные, `enabled: false`).
- Gemini заменён на одну `NVIDIA_API_KEY` (CV148).
- Ручной merge не norma: авто-merge контуром AI-review + trusted merger.

## Команды тестов (verify)

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m py_compile scripts/*.py
```

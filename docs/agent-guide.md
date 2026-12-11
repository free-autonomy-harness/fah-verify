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
| `scripts/post_verify_status.py` | публикация commit status |
| `review/meta_review_prompt.md`, `review/kernel_review_prompt.md` | промпты ревьюера |
| `.github/workflows/verify.yml` | `verify-patch`, `verify-ref`, `verify-live` |
| `.github/workflows/meta-review.yml` | `verify / meta-review` |
| `.github/workflows/ci.yml` | нативный CI |
| `tests/` | юнит-тесты без сети |

## Профили и выбор

| Профиль | Кому | Проверки |
|---|---|---|
| `static-site` | статический сайт | HTML, локальные ссылки, live-URL |
| `node-app` | Node-приложение | `npm ci`, typecheck, тесты, build, браузерный smoke |

Выбор: 1) `--profile` в CLI; 2) секция `profiles:` в `checks.yml`; 3)
auto-detect (`package.json`/vite → `node-app`, иначе `static-site`).
Неизвестный профиль — ошибка.

## Режимы запуска

- `verify-patch`: скачивает artifact `work / agent`, применяет патч к
  `base_sha` из `meta.json`, прогонит проверки, ставит `external/verify`.
- `verify-ref` (`--skip-patch`): проверяет уже запушенный коммит без патча
  (использует авто-revert).
- `verify-live` (`mode=ref` + `live_url`): браузер против опубликованного URL,
  ставит `external/verify` на `head_sha`.

Verifier всегда выставляет `external/verify` (success/failure), даже при
падении clone/fetch/apply. Шаг `if: always()` ставит failure, если
`verify.py` не запустился.

## Meta-review (AI-ревьюер)

- **meta-edit**: PR в `fah-work` с label `harness:meta-edit`; ровно один файл
  из allow-list + урок из `memory/published.json`.
- **kernel** (CV152): PR в `fah-core` с ветки `harness/issue-*`; immune-пути
  `manage-settings/` и `verify/` → reject до LLM.
- Модель по умолчанию: переменная `REVIEW_MODEL` (текущее значение
  `z-ai/glm-5.3-flash`; до этого minimax — дважды unavailable на kernel PR
  core#59, max_tokens поднят до 16384).
- Fail-closed: нет `REVIEW_API_KEY` → failure; непарсимый ответ → failure.

Триггеры: `repository_dispatch` (`meta-review`), `pull_request` с label
`harness:meta-edit`, `workflow_dispatch`.

## Устаревшее (не использовать)

- Старые имена `harness-*` заменяются на `fah-*` (CV156); на GitHub уже
  `fah-verify`.
- sandbox/lab удалены 2026-12-09 (манифесты архивные, `enabled: false`).
- Gemini заменён на одну `NVIDIA_API_KEY` (CV148).
- Ручной merge не norma: авто-merge контуром AI-review + trusted merger.

## Команды тестов (verify)

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m py_compile scripts/*.py
```

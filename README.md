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
и клиентские секреты на уровне добавленных строк патча.

Есть второй режим — `verify-ref` (`--skip-patch`): он проверяет уже запушенный
коммит без патча. Его использует авто-revert: у revert PR нет artifact, но
branch protection всё равно требует `external/verify`. Запуск вручную:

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

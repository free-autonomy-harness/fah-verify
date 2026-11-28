# harness-verify

Внешний проверяющий для FAH. Живёт в отдельном репозитории и **не** требует
никаких workflow в целевых проектах.

Принцип: `core / publish` создаёт PR и посылает `repository_dispatch` сюда.
Этот репозиторий скачивает artifact `work / agent`, применяет патч к чистому
clone целевого коммита, прогоняет свои проверки и ставит commit status
`external/verify` на head PR. `core / publish` перед merge ждёт и этот статус
(включается флагом `require_external_verify: true` в `core/targets/<alias>.yml`).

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

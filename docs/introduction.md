# Техническое введение в game-unpack-pipeline

Публичный pipeline автоматической проверки, скачивания, распаковки и публикации снимков клиентов
World of Tanks и «Мира танков». Репозиторий содержит всю основную полезную нагрузку: протоколы WGUS/LSTUS,
download/verify, распаковку VFS, readable transforms, sealed `GameSnapshot`, временную VM на RU1 или Aeza
и вызов publisher workflows. Текущее состояние и короткая история завершённых запусков публикуются
как статическая страница GitHub Pages.

## Поток

```text
schedule каждый час на :23 UTC
  → lightweight-проверка всех targets
  → для новых версий workflow_dispatch основного pipeline
workflow_dispatch
  → очередь production-запусков GitHub Actions
  → одна KVM VM на RU1 или почасовая Aeza VM, одноразовый SSH bootstrap и egress-only nftables
  → локальный systemd kill switch удаляет VM после четырёх часов
  → четыре изолированных repository-level JIT runner на этой VM
  → встроенный download job собирает полный sealed GameSnapshot
  → выбранные reusable workflows из main: wot-src, wot-gui-assets и wotstat-assets-uploader
    обрабатывают snapshot параллельно
  → cleanup с always() удаляет runner registrations и временную VM
  → результат run записывается в status параллельно с Telegram-отчётом
  → из status и его Git-истории собирается и публикуется GitHub Pages
  → workflow_run reconciler подтверждает удаление временной VM
```

Snapshot не загружается в Actions artifact. Downloader и три consumer читают один абсолютный путь
на локальном диске VM, работая под отдельными Unix-пользователями и в разных runner directories.
Только downloader имеет `sudo`.

Основной workflow обрабатывает ручные и автоматические запуски по одному через очередь GitHub
Actions. Следующий запуск начинает provision после завершения предыдущего, включая cleanup.
Каждая попытка получает собственные имена, labels и облачные ресурсы на основе `github.run_id`
и `github.run_attempt`. Обновления одной data-ветки также сериализуются reusable workflow
соответствующего publisher с `cancel-in-progress: false`.

## Границы компонентов

| Компонент | Ответственность |
| --- | --- |
| `src/game_downloader` | Resolve WGUS/LSTUS, download/verify, client/VFS/readable pipeline, stubs и sealed `GameSnapshot` |
| `.github/workflows` и `scripts` | Production entrypoint, RU1 и Aeza lifecycle, четыре JIT runner, cleanup/reconciliation и отчёты |
| [`wot-src`](https://github.com/wotstat/wot-src) | Reusable publication workflow, проверка snapshot и публикация исходников, XML/PO, AS3, stubs и Gameface |
| [`wot-gui-assets`](https://github.com/wotstat/wot-gui-assets) | Reusable publication workflow, проверка snapshot и публикация `res/gui` без `.py` |
| [`wotstat-assets-uploader`](https://github.com/wotstat/wotstat-assets-uploader) | Reusable upload workflow, проверка snapshot и загрузка временных данных в ClickHouse и S3 |

Downloader не является отдельным reusable workflow или внешним продуктом. Его production-интерфейс
совпадает с download job основного workflow; устойчивым seam для publisher остаётся только sealed
`GameSnapshot`. Правила проекции data-репозиториев принадлежат самим publisher.

## Download pipeline

Основная реализация находится в [`src/game_downloader`](../src/game_downloader), а GitHub-specific
stage runner и сбор диагностик — в [`.github/scripts`](../.github/scripts). Download job выполняет
фиксированную последовательность:

```text
resolve → plan-acquisition → download → verify → assemble-client
  → index-vfs → materialize-vfs
  → plan-readable → transform-readable → decompile-actionscript
  → assemble-readable → generate-engine-stubs → finalize-readable
  → snapshot
```

Стадии сохраняют атомарные checkpoints внутри run directory. Переход читает непосредственный
checkpoint, проверяет его digest и завершает процесс полной независимой проверкой snapshot.

HTTP payload загружает один процесс aria2, общий для всех файлов. На MSKs-5 одновременно
обрабатываются до 16 файлов; крупные файлы используют native Range splitting. Python
выполняет `fsync`, проверяет source hash и SHA-256 и только затем атомарно принимает файл в CAS.
Хеширование ограничено четырьмя workers. aria2 обязательна также для torrent fallback.
HTTP-загрузка делает до 20 попыток на URL с паузами 1, 2, 4, 8 и далее по 10 секунд.
Каждый файл останавливается при отсутствии продвижения вперёд за пять
минут. Средняя скорость продвижения ниже 256 КиБ/с за последние пять минут выдаёт предупреждение
и позволяет текущему потоку продолжить загрузку. Предупреждение выводится один раз за период
замедления; после восстановления скорости новое замедление снова попадает в лог. Проверки
действуют с первого запроса, в том числе после fallback с parallel Range, и учитывают все повторы
и URL файла вместе. Повторное скачивание уже полученного префикса не обновляет таймер отсутствия
прогресса. Для всех targets средняя суммарная скорость ниже 1 МиБ/с за пять минут также выдаёт
только предупреждение и не останавливает загрузку. Оно выводится один раз за период замедления;
после восстановления скорости новое замедление снова попадает в лог. Для последних 5% действует
отсрочка предупреждения на 20 минут с момента входа в этот хвост.
Частично скачанный файл сохраняется с `.aria2` bitmap. Докачка требует совпадения strong
ETag/Last-Modified; запросы связаны с валидатором через `If-Match`/`If-Unmodified-Since`.
Новый последовательный GET с объявленным source hash не привязывается к дате отдельного HEAD:
узлы CDN могут отдавать разные Last-Modified для одинакового содержимого. При ошибке aria2
`22` у условного запроса частичный payload и bitmap удаляются после остановки writer, затем
выполняется новая последовательная загрузка с проверкой source hash. Это также восстанавливает
докачку, когда aria2 заменяет исходную HTTP-ошибку сообщением `No URI available`. Без source hash
такой fallback не применяется. Сам fallback не продлевает таймаут отсутствия прогресса;
новый отсчёт допускают только полученные байты нового payload. Лимит попыток сохраняется.
Перед параллельной загрузкой и после обрыва файла с source hash метаданные проверяются
коротким GET `Range: bytes=0-0`, а не отдельным HEAD: валидатор относится к тому же
GET-представлению, которое загружает aria2. Это сохраняет Range-параллелизм, когда
HEAD узла CDN возвращает другую дату. Тело metadata probe закрывается после заголовков.
Ответ `206` с точным `Content-Range` подтверждает поддержку Range даже без `Accept-Ranges`;
ответ `200` или некорректный `Content-Range` переводит загрузку на один поток.
При несовпадении сохранённого валидатора старый partial отбрасывается; дальнейшие обрывы
докачиваются с совпадающим валидатором GET, без повторной привязки к HEAD узла CDN.
Полный payload с объявленным source hash принимается только после проверки этого hash и SHA-256:
смена ETag между узлами CDN не заставляет заново скачивать уже проверенные байты. Если source hash
не объявлен, источник повторно проверяется перед приёмкой. Без валидатора загрузка начинается заново
одним потоком. Незавершённый sparse payload без control-файла также начинается заново. Проверенный
полный payload после прерванного хеширования принимается по объявленному source hash.
Если source hash отсутствует, перед повторным использованием проверяется сохранённый
ETag/Last-Modified; изменение или отсутствие валидатора требует новой загрузки.
Partial-файлы прежнего Python-клиента не импортируются. Итоговый payload проверяется
по source hash, если он объявлен, и всегда получает SHA-256.
Сетевые ожидания ограничены 15 секундами на соединение и 60 секундами на чтение; Python
независимо контролирует пятиминутный полезный прогресс через RPC `completedLength`, включая
неполные pieces, с интервалом не более 250 мс. RPC доступен только на loopback с одноразовым
секретом в private config `0600` внутри каталога `0700`; секрет и URL не передаются в argv.
Локальный `addUri` ожидает ответ в пределах оставшегося пятиминутного бюджета полезного прогресса.
Read-only `tellStatus` ждёт не более пяти секунд за запрос; транспортные ошибки опроса повторяются
для того же transfer в пределах исходного бюджета, без перезапуска writer. При последовательной
загрузке точный размер записанного префикса продолжает учитывать полезный прогресс во время
недоступности RPC. У sparse Range размер файла не используется как признак прогресса.
Metadata probe ограничен тем же бюджетом. RPC mutations после потери ответа не повторяются.
Удаление RPC result уже завершённого файла выполняется однократно; его сбой не отменяет
проверенную загрузку и не останавливает соседние файлы.
У aria2 отключён собственный write cache: для единственного последовательного writer
точный размер префикса дополняет RPC ниже его блочной точности. Очень медленный Range,
который не продвигает RPC block counter, однократно переходит к последовательной загрузке.
Окончательная ошибка любого файла или отмена сразу останавливает и дожидается общего
HTTP-процесса aria2, останавливает остальные HTTP-загрузки и не даёт начинать новые.
При отмене соседних workers сохраняется исходная причина сбоя. В GitHub Actions вся стадия `download` ограничена
60 минутами, после ошибки выполняются сбор диагностик и штатный cleanup.

Downloader преобразует Python 2.7 `.pyc`, packed XML в `.xml` и `.def`, GNU `.mo` и ActionScript
из SWC, а также форматирует HTML, CSS и JavaScript через pinned Prettier. Остальные assets
сохраняются без изменений; для каждого преобразования provenance manifest фиксирует исходный digest, вид
representation и точную версию инструмента. `READY` появляется последним.

Materialize распаковывает пакеты отдельными процессами, до восьми в CLI, начиная с крупных.
Файлы записываются прямо в приватный `.partial` с проверкой размера, CRC и SHA-256;
готовое дерево появляется только после завершения всех workers и синхронизации.
В readable-stage Prettier обрабатывает до 64 файлов за один Node-процесс с повторным использованием
парсера, отдельным таймаутом каждого файла и проверкой digest результата перед commit.
CPU-бюджет генерации stubs делится между бинарниками и workers дизассембляции внутри каждого.

Формат результата закреплён схемами из [`contracts/v1`](../contracts/v1). Publisher получают только
абсолютный snapshot path, snapshot ID и SHA-256 canonical descriptor и повторно проверяют handoff
перед обработкой.

## Local download

The root-level `download.sh` script runs the same downloader pipeline locally without Aeza,
GitHub Actions, or publishers. The recommended short form is:

```bash
./download.sh wot-eu ./.data --language ALL
```

The equivalent form with a named target is also supported:

```bash
./download.sh --target wot-eu --language ALL ./.data
```

The default directory is `./.data`, the default client type is `sd`, and the default language is
`EN`, so the shortest invocation is:

```bash
./download.sh wot-eu
```

Pass multiple languages as a comma-separated list. Additional examples:

```bash
./download.sh wot-eu ./eu-data --language EN,DE --workers 8
./download.sh mt-ru ./mt-data --language RU --client hd
```

The script requires a Unix-like system, [`uv`](https://docs.astral.sh/uv/), `aria2c`, Java, Node.js with npm,
and one of `7zz`, `7z`, or `bsdtar`. It installs the lockfile-pinned Prettier `3.9.6` package into
the ignored local `node_modules` directory. It also downloads the pinned FFDec `26.2.1` release
into the ignored local `.tools` directory, verifies the official archive's SHA-256 checksum, and
reuses both installations on later runs. The initial FFDec installation also requires `curl` and
`unzip`.

The selected directory is a persistent workspace containing the download cache, checkpoints, and
sealed snapshots. Later runs reuse already verified blobs. The completed result is stored under
`.data/snapshots/sha256:<identifier>`. It is a `GameSnapshot` for analysis and publication, not a
launcher-ready game installation.

## Ручной запуск

Точка входа —
[`process-game-release.yml`](../.github/workflows/process-game-release.yml). Workflow всегда строит полный
snapshot до стадии `snapshot` и принимает следующие inputs:

| Input | Значение |
| --- | --- |
| `target` | `wot-eu`, `wot-na`, `wot-asia`, `wot-common-test`, `wot-cn`, `mt-ru`, `mt-public-test` |
| `client_type` | `sd` или `hd` |
| `languages` | Коды через запятую или отдельное значение `ALL`; по умолчанию `ALL` |
| `detected_release_name` | Необязательная подсказка checker; в прямом ручном запуске остаётся пустой |
| `compute_provider` | `ru1` (по умолчанию) или `aeza` |
| `benchmark` | При `true` нет публикации, записи статуса, Pages и обычного Telegram-отчёта |
| `aeza_server` | `CLTs-5` (по умолчанию), `MSKs-5`, `MSK-5` или `WAWs-5` |
| `publish_wot_src` | Включить публикацию в `wot-src`; по умолчанию `true` |
| `publish_wot_gui_assets` | Включить публикацию в `wot-gui-assets`; по умолчанию `true` |
| `publish_wotstat_assets` | Включить временную загрузку через `wotstat-assets-uploader`; по умолчанию `true` |

Каждый consumer можно независимо отключить для ручного рерана. Если отключить все три, workflow только
соберёт и проверит snapshot, после чего удалит VM. Для теста без изменения статуса обязательно
включить `benchmark`. На RU1 используются 8 vCPU, 24 ГиБ RAM и одноразовый диск 200 ГиБ.
При выборе Aeza по умолчанию используется Charlotte
Shared `CLTs-5` за €0,53/час. Можно выбрать Moscow Shared `MSKs-5` или Warsaw Shared `WAWs-5`
за €0,53/час либо Moscow Dedicated `MSK-5` за €0,76/час.
Все тарифы Aeza имеют 16 vCPU, 32 ГБ RAM, 480 ГБ NVMe, Ubuntu 24.04.
Provision проверяет доступность, ёмкость, применимые account limits, баланс и котировку до заказа.
Выбор ручной; тарифы и ограничения описаны в [setup.md](setup.md#1-aeza-и-ёмкость).

## Проверка новых версий

[`check-game-releases.yml`](../.github/workflows/check-game-releases.yml) — отдельный checker с
автоматическим расписанием `23 * * * *` и ручным `workflow_dispatch`. Он не скачивает клиент:
для каждого выбранного target lightweight probe запрашивает WGUS/LSTUS metadata и один patches
chain для объявленной default language, затем сравнивает `release_name` с [`status`](../status).

Scheduled run каждый час проверяет все семь targets и автоматически dispatch'ит основной
pipeline для новых версий. Ручной запуск сохраняет семь независимых whitelist-чекбоксов; по
умолчанию включены все семь targets и `dispatch_pipelines`, поэтому найденные новые версии сразу
запускают production pipeline. Ручные `compute_provider` и `aeza_server` передаются во все targets.
Cron использует `UNPACK_PROVIDER` и тариф `CLTs-5` при выборе Aeza.
Для dry-run нужно явно выключить `dispatch_pipelines`.

При разрешённом dispatch checker сначала исключает уже ожидающий или работающий pipeline того же
target. После `failure` или `cancelled` неопубликованная `release_name` повторяется автоматически:
первые три дня — через 12 часов, следующие семь дней — через 24 часа, затем — через семь дней.
Возраст цикла считается между первой и последней неудачными попытками этой версии; выбранный
интервал отсчитывается от завершения последней попытки. Ближайшая часовая проверка после дедлайна
разрешает один dispatch, без накопления пропущенных запусков. До дедлайна checker показывает
`retry_wait` и время следующей попытки в UTC. Прямой ручной запуск основного workflow доступен
в любое время; неудачный ручной запуск с известной версией также сдвигает следующую попытку.
В ручном checker можно включить `force_retry` (по умолчанию выключен), чтобы сразу повторить все
найденные неопубликованные версии, не дожидаясь retry. Для запуска нужен `dispatch_pipelines`;
уже работающие targets и успешно опубликованные версии пропускаются. Cron соблюдает расписание retry.
Отличающиеся targets ставятся в очередь основного workflow на default branch с `sd`, `ALL`
и всеми тремя consumer.
Checker передаёт найденную `release_name` как необязательную подсказку, чтобы ранняя ошибка pipeline
всё равно была привязана к проверенной версии. После завершения матрицы общий Job Summary показывает
таблицу с сохранённой и найденной версиями, результатом сравнения и действием для каждого выбранного
target; сбои отдельных targets остаются видны отдельными строками.

Каждый status-файл хранит последнюю успешно опубликованную `release_name`, соответствующую
`readable_version` в Telegram-формате `x.x.x.x #xxx` и описание `last_run`: результат, обе версии,
время начала и завершения, длительность, Actions Run ID, attempt и URL. Bootstrap-значения равны
`null`. Необязательный объект `retry` содержит только `release_name`, `first_failed_at` и
`last_failed_at` текущего цикла повторов. Новая версия допускается к запуску сразу и при неудаче
начинает новый цикл; успех очищает `retry`. Ошибка без определённой версии сохраняет существующий
цикл. Старые документы без `retry` читаются с датой последней сохранённой неудачной попытки как
началом цикла; при внедрении для текущей неуспешной WoT CN версии первая дата восстановлена из
Git-истории. История запусков по-прежнему хранится только в Git.

`release_name` фиксируется из успешно завершённой стадии `resolve`, а для checker-originated run при
ранней ошибке берётся из необязательной dispatch-подсказки. `readable_version` читается из корневого
`version.xml` готового snapshot и до получения payload недоступна. Поэтому ранняя ошибка
автоматически запущенного pipeline всё равно показывает проверенную release name; ранняя ошибка
прямого ручного запуска без подсказки может остаться без версии.

После cleanup основной workflow с `always()` перезаписывает `last_run` и коммитит один региональный
файл даже при `failure` или `cancelled`. Результат для status определяется успехом provision,
downloader и всех включённых consumer; пропуск включённого consumer считается ошибкой. Успешная
обработка одновременно продвигает верхнеуровневые `release_name` и `readable_version`. Ошибки
cleanup, queue watchdog и уведомлений не меняют результат обработки в status, но остаются видны
в GitHub Actions. Параллельные status-job сериализованы без
отмены; конфигурация ручного run намеренно не входит в status.

## Публичная статус-страница

[`deploy-status-page.yml`](../.github/workflows/deploy-status-page.yml) checkout'ит полную Git-историю,
проверяет текущие документы, извлекает прошлые `last_run` из предыдущих версий тех же файлов и
генерирует статический сайт через [`render_status_page.py`](../scripts/render_status_page.py). На
странице показаны текущая Telegram-version по каждому региону, состояние последнего запуска и
короткая общая история со временем, длительностью и ссылкой на Actions run.

Для каждого target сборка также создаёт Shields endpoint `badges/<target>.json`. Бейдж показывает
последнюю успешно опубликованную `readable_version`, а цвет отражает результат последнего запуска:
зелёный для `success`, красный для `failure`, жёлтый для `cancelled` и серый при отсутствии данных.
Бейджи в основном README ведут на якоря соответствующих регионов статус-страницы.

Checker после завершения передаёт Pages workflow время, результат и URL текущей проверки напрямую,
без status-коммита. При остальных пересборках Pages workflow читает последний завершённый checker
run через GitHub Actions API. На странице время последней проверки ведёт на checker run, время
последнего обновления — на изменивший status pipeline. Общий endpoint `badges/release-check.json`
показывает время проверки в МСК и также не требует Git-коммита.

Чтение списка checker runs и его jobs повторяется при HTTP 502: не более четырёх попыток
на запрос с паузами 5, 15 и 30 секунд. После исчерпания попыток сборка завершается ошибкой;
остальные HTTP-ошибки не повторяются. Переданные checker metadata не требуют этих API-запросов.

Основной pipeline вызывает reusable Pages workflow только после успешного status commit. Это
работает и для runs, созданных checker через repository `GITHUB_TOKEN`, для которых новый
`workflow_run` или `push` workflow автоматически не возник бы. Отдельные `push` и
`workflow_dispatch` triggers позволяют пересобрать страницу после изменения её кода или вручную.
Собранный `_site` передаётся GitHub Pages только как Actions artifact и не коммитится.

## Reusable snapshot consumer workflows

Оркестратор вызывает каждый consumer напрямую из его ветки `main`:

```yaml
uses: wotstat/wot-src/.github/workflows/publish-snapshot.yml@main
uses: wotstat/wot-gui-assets/.github/workflows/publish-snapshot.yml@main
uses: wotstat/wotstat-assets-uploader/.github/workflows/upload-snapshot.yml@main
```

Это обычные reusable workflows внутри caller run, а не cross-repository dispatch. Каждый workflow
checkout’ит собственный репозиторий через `job.workflow_repository` и `job.workflow_sha`, поэтому
исполняемый consumer-код совпадает с commit, в который GitHub разрешил `main` для данного run. Он
получает выделенный JIT runner, локальный
snapshot path, target, snapshot ID и descriptor digest. Data-репозитории выводят branch и правила
проекции из своей конфигурации; uploader получает ClickHouse/S3 settings только из отдельного
Environment `wotstat-assets-uploader` caller-репозитория. Имя Environment зафиксировано внутри
reusable workflow, а caller использует `secrets: inherit`, чтобы called job получил его environment
secrets.

Отсутствующая data-ветка создаётся первой публикацией сразу на version commit. Существующая ветка
обязана содержать `.publication.json`; markerless ref считается чужим состоянием и приводит к hard
failure. Повтор идентичных публикуемых данных возвращает `unchanged` без commit.

Если изменённые Git blobs суммарно превышают 1 ГБ, publisher загружает bounded batches во
временную `publication-staging/...` ветку, кумулятивно собирает полный tree и проверяет его object
ID. Затем GitHub Git Database API создаёт один final version commit, а production-ref обновляется
без force. Staging commits не входят в production-историю и временный ref удаляется также при
ошибке. Подробные transport-инварианты находятся в документации data-репозиториев.

## Cleanup и безопасность

На RU1 контроллер с проверкой GitHub OIDC создаёт одну временную VM на хосте,
выдаёт ей общий для четырёх runner диск и проверяет владельца перед удалением.
При аварии workflow отдельный таймер на RU1 удаляет VM вместе с диском.
Ключ управления RU1 доступен только на GitHub-hosted runner в Environment `ru1`.

Для Aeza API key хранится в Environment `aeza` и root-файле `0600` на временной VM:
это общий ключ аккаунта, ограничить его одним сервером нельзя. Bootstrap загружается
через одноразовый SSH-ключ; до запуска runner systemd вооружает четырёхчасовой timer,
а nftables закрывает ingress. SSH-ключ удаляется, SSH отключается.
Каждый runner имеет отдельного Unix-пользователя и HOME, sudo есть только у downloader.
Архив runner сверяется по SHA-256 официального release asset.

Cleanup выполняется с `always()` и подтверждает `deleted`/404 после асинхронного DELETE
услуги. Reconciler ищет точное имя с hash репозитория, Run ID/attempt и проверяет тариф
и почасовой payment term. SSH-ключ удаляется после VM; сбой GitHub не мешает удалению
платной услуги. Watchdog и локальный timer используют один абсолютный дедлайн.
Для token-originated runs сохраняется явный dispatch reconciler. Recovery alert
отправляется только при подтверждённом `deleted_count > 0`.

Неуспешные версии повторяются checker по retry state.

## Настройка и проверка

Полная настройка RU1, Aeza, GitHub App, Environments, variables и Telegram описана в
[`setup.md`](setup.md). `Process game release` при выборе Aeza создаёт тарифицируемые ресурсы.
`Check game releases` по умолчанию dispatch'ит production pipeline для найденных новых версий.

```text
.github/scripts/
.github/workflows/check-game-releases.yml
.github/workflows/deploy-status-page.yml
.github/workflows/process-game-release.yml
.github/workflows/reconcile-release-resources.yml
contracts/v1/
scripts/bootstrap-actions-runner.sh
scripts/emergency_self_destruct.py
scripts/release_status.py
scripts/render_status_page.py
scripts/runner_lifecycle.py
status-page/
src/game_downloader/
tests/
docs/setup.md
```

Локальные проверки не обращаются к GitHub или Aeza:

```bash
./scripts/check.sh
```

Проверки устанавливают pinned Prettier через `npm ci` и сравнивают batch-форматирование
с CLI, включая таймаут синхронного парсера; необходимы Node.js и npm.

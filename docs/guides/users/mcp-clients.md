# Подключение Value Stream к Codex и Claude Desktop

Эта инструкция помогает подключить MCP-сервер Value Stream локально или по HTTP, получить
метрики из подготовленного workspace и проверить построение графиков.
Основные примеры рассчитаны на macOS; особенности Windows приведены ниже.

По умолчанию Value Stream использует **stdio**: клиент запускает дочерний процесс
`valuestream serve-mcp` и общается с ним через стандартные потоки.
Отдельно запускать сервер, открывать порт или указывать HTTP URL не нужно.
`serve-api` — другой интерфейс, его адрес нельзя использовать как MCP endpoint.
Для удалённого подключения используйте **Streamable HTTP** с обязательным
Bearer-токеном; запуск и проверка описаны в разделе 5 ниже.

## 1. Подготовьте окружение и данные

Нужны Python 3.11+, установленный `uv`, локальная копия проекта и workspace
с загруженными агрегатами. Установка описана в
[Deployment](../operations/deployment.md#host-requirements), а создание
тестовых данных и загрузка — в [Getting started](../../tutorials/getting-started.md).
Для MCP требуется extra `ai`; если остальные дополнительные зависимости не
нужны, достаточно выполнить в корне репозитория:

```sh
uv sync --extra ai
```

Синхронизация без других extras может удалить их из окружения. Если нужны также
API, PNG и инструменты разработки, используйте установку с `--all-extras`
из руководства Deployment.

Для примеров ниже замените **оба абсолютных пути**:

| Что | Пример для macOS |
|---|---|
| Исполняемый файл из окружения проекта | `/Users/yourname/projects/value_stream_public/.venv/bin/valuestream` |
| Workspace с каталогом и агрегатами | `/Users/yourname/projects/value_stream_public/examples/fat` |

`examples/fat` подходит, если вы уже загрузили в него данные. На чистой копии
репозитория готовых агрегатов нет: сначала выполните учебный сценарий для
`examples/demo`, затем подставьте его путь. Имена метрик в этих каталогах различаются.

Проверьте установленную команду:

```sh
/Users/yourname/projects/value_stream_public/.venv/bin/valuestream serve-mcp --help
```

В конфигурациях используйте абсолютные пути без `~`, `$HOME` или переменных
оболочки. `command` содержит только путь к программе, каждый аргумент задаётся
отдельной строкой в `args`. Активация виртуального окружения не требуется.

MCP-инструменты не требуют отдельного API-ключа модели или настройки LLM
в workspace. Свободный вопрос разбирает AI-клиент: он выбирает метрику,
параметры и вызывает инструменты аналитики. Встроенного инструмента `chat`
в MCP нет; графики выдаются через `metric_chart_query` или `tile_query`.

## 2. Подключите Codex

Выберите один способ: CLI или ручное редактирование конфигурации.

### Через CLI

Если `codex` доступен в терминале:

```sh
codex mcp add valuestream \
  -- /Users/yourname/projects/value_stream_public/.venv/bin/valuestream \
  serve-mcp /Users/yourname/projects/value_stream_public/examples/fat
```

Проверьте сохранённую запись:

```sh
codex mcp list
```

### Через файл конфигурации

Добавьте в `~/.codex/config.toml` следующий блок. Если `valuestream` уже
существует, измените его, не создавая повторную секцию:

```toml
[mcp_servers.valuestream]
command = "/Users/yourname/projects/value_stream_public/.venv/bin/valuestream"
args = ["serve-mcp", "/Users/yourname/projects/value_stream_public/examples/fat"]
startup_timeout_sec = 60
```

Глобальная конфигурация используется desktop-приложением, CLI и IDE extension.
Для настройки только одного доверенного проекта можно использовать его
`.codex/config.toml`.

### Проверьте соединение

Перезапустите клиент после изменения настроек. В Codex CLI откройте `/mcp`:
сервер `valuestream` должен подключиться и показать инструменты.
В desktop-приложении проверьте его в настройках MCP Servers.
Запись в `codex mcp list` подтверждает настройку, но сама по себе не доказывает
успешное соединение — выполните сценарии из раздела 4.

Формат и команды: [официальная документация OpenAI](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).

## 3. Подключите Claude Desktop

Откройте настройки **приложения** Claude Desktop → **Developer** →
**Edit Config**. Файл конфигурации:

| Система | Путь |
|---|---|
| macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Windows | `%APPDATA%\Claude\claude_desktop_config.json` |

Добавьте `valuestream` внутрь существующего объекта `mcpServers`, сохранив
остальные серверы и настройки. Для нового файла используйте:

```json
{
  "mcpServers": {
    "valuestream": {
      "command": "/Users/yourname/projects/value_stream_public/.venv/bin/valuestream",
      "args": [
        "serve-mcp",
        "/Users/yourname/projects/value_stream_public/examples/fat"
      ]
    }
  }
}
```

JSON не допускает комментариев и запятых после последнего элемента.
Полностью завершите Claude Desktop и откройте его снова.
В **Developer** проверьте статус; в новом диалоге откройте **+ → Connectors**
и найдите `valuestream` и его инструменты. Названия пунктов зависят от версии.
[Инструкция MCP](https://modelcontextprotocol.io/docs/develop/connect-local-servers)
описывает ручную конфигурацию и диагностику.

Это локальная интеграция Claude Desktop, а не удалённый Custom Connector:
такой сервер не становится доступен в claude.ai или Cowork.
[Различия локальных и удалённых подключений](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

### Если используется Windows

Укажите установленный executable из `.venv\Scripts\valuestream.exe`.
В JSON обратный слеш удваивается, например:

```json
{
  "command": "C:\\projects\\value_stream_public\\.venv\\Scripts\\valuestream.exe",
  "args": ["serve-mcp", "C:\\projects\\value_stream_public\\examples\\fat"]
}
```

Это фрагмент записи сервера, а не полный файл Claude. В секции TOML Codex
используйте строки в одинарных кавычках, где слеши не нужно экранировать:

```toml
command = 'C:\projects\value_stream_public\.venv\Scripts\valuestream.exe'
args = ['serve-mcp', 'C:\projects\value_stream_public\examples\fat']
```

Windows-конфигурация здесь приведена как шаблон,
её выполнение в рамках этой проверки не тестировалось.

## 4. Выполните тестовые сценарии

Одинаковые запросы подходят обоим клиентам. Попросите использовать именно
MCP-инструменты `valuestream`, чтобы ответ не был получен из файлов или догадок.
Ожидаются **9 инструментов**, два ресурса и два шаблона запросов;
с `--enable-sql` инструментов будет 11. Полный список — в
[API & MCP reference](../../reference/api-and-mcp.md#mcp-tools).

### Проверка каталога и готовности

> Через MCP valuestream вызови workspace_status_tool и metric_list с limit=5.
> Покажи доступные метрики и сообщи, готовы ли агрегаты для запросов.

Успех: возвращается каталог, а необходимые процессоры имеют статус `ready`.
Наличие списка метрик без готовых агрегатов подтверждает связь, но ещё не
готовность данных. Если есть `next_offset`, следующую страницу запрашивают
с этим значением `offset`.

### Метрика и пагинация

Для загруженного `examples/fat`:

> Вызови metric_query для CTR, group_by=["Channel"], limit=2.
> Если next_offset не null, получи следующую страницу с теми же параметрами.
> Покажи CTR по всем каналам и сведения о происхождении данных.

Ожидаемый результат содержит строки, `row_count`, `returned_rows`,
`next_offset` и `provenance`. Для `examples/demo` используйте
`VS_Engagement_Rate` вместо `CTR`; сначала подтвердите имя через `metric_list`.

### График

> Вызови metric_chart_query для CTR с chart_kind="bar", x="Channel",
> y="CTR", group_by=["Channel"], color=null, facet_col=null,
> value_format="percent", render="html". Дай путь к готовому HTML.

Успех: `render.path` указывает на созданный локальный файл. Откройте его
в браузере. HTML содержит Plotly и работает без CDN; встраивание графика
непосредственно в диалог зависит от клиента. Для demo замените и `metric`,
и `y` на `VS_Engagement_Rate`.

### KPI и обработка ошибки

> Через dashboard_list найди KPI-плитку. Вызови kpi_query с её dashboard_id,
> page_id и tile_id. Покажи значение, период, изменение и freshness.

> Вызови metric_query с metric="__missing_metric_smoke_test__".
> Сообщи полученную ошибку, не подставляя другую метрику.

KPI должен возвращать период и доступные данные сравнения. Несуществующая
метрика должна дать `isError: true` и сообщение `unknown metric`.

## 5. Подключение по HTTP

Один процесс обслуживает один workspace, выбранный при запуске. На машине
с данными подготовьте окружение с extra `ai` и загрузите агрегаты, как в
разделе 1. Для HTTP не требуется extra `api`: сервер использует MCP SDK и
Uvicorn из extra `ai`.

Задайте секрет через `VALUESTREAM_MCP_TOKEN` в окружении сервиса. Для локальной
проверки ниже используется учебное значение; при развёртывании замените его
своим секретом.

```sh
export VALUESTREAM_MCP_TOKEN=replace-with-your-secret
uv run valuestream serve-mcp examples/demo --transport http --port 8001
```

Endpoint: `http://127.0.0.1:8001/mcp`. Клиент должен поддерживать Streamable HTTP
и передавать `Authorization: Bearer <token>` в каждом запросе. Этот сервер
не запускает OAuth-вход. Используйте клиент, который позволяет задать токен
или заголовок вручную. Настройки `command`/`args` из разделов 2–3 относятся
к stdio; для HTTP задаётся URL.

### Codex по IP в локальной сети

Домен и HTTPS не обязательны для прямого подключения внутри доверенной
локальной сети. Допустим, IP машины с workspace — `192.168.1.50`.
Замените этот адрес своим IP во всех примерах ниже.

На **сервере**, из каталога проекта:

```sh
uv sync --extra ai
export VALUESTREAM_MCP_TOKEN='replace-with-your-secret'
uv run valuestream serve-mcp /absolute/path/to/workspace --transport http \
  --host 0.0.0.0 --port 8001 --allowed-host 192.168.1.50:8001
```

Workspace должен уже содержать загруженные агрегаты. `0.0.0.0` означает
прослушивание всех сетевых интерфейсов и требует явного `--allowed-host`.
Клиент подключается к `http://192.168.1.50:8001/mcp`; `0.0.0.0` не является
адресом для подключения. Разрешите входящий TCP-порт 8001 в firewall сервера
для нужных машин локальной сети. Bearer-токен и ответы при HTTP передаются
без шифрования; для доступа через интернет используйте HTTPS.

На **машине с Codex desktop** добавьте в `~/.codex/config.toml`:

```toml
[mcp_servers.valuestream_remote]
url = "http://192.168.1.50:8001/mcp"
http_headers = { Authorization = "Bearer replace-with-your-secret" }
```

Подставьте тот же секрет, что в `VALUESTREAM_MCP_TOKEN` на сервере. Здесь он
хранится непосредственно в конфигурационном файле. Если секция
`valuestream_remote` уже существует, измените её вместо добавления повторной.
Перезапустите Codex и откройте новый чат.

Для **Codex CLI** можно хранить токен в окружении процесса клиента:

```sh
export VALUESTREAM_MCP_TOKEN='replace-with-your-secret'
codex mcp add valuestream_remote --url http://192.168.1.50:8001/mcp \
  --bearer-token-env-var VALUESTREAM_MCP_TOKEN
codex
```

Эквивалентный блок конфигурации (выберите его вместо `http_headers`):

```toml
[mcp_servers.valuestream_remote]
url = "http://192.168.1.50:8001/mcp"
bearer_token_env_var = "VALUESTREAM_MCP_TOKEN"
```

Переменная должна быть доступна процессу Codex на клиентской машине.
`export` в отдельном терминале не передаёт её уже запущенному desktop-приложению.
Формат настроек описан в
[официальной документации OpenAI](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).

Для проверки соединения попросите Codex: «Используй `valuestream_remote`:
вызови `metric_list` и покажи доступные метрики». Затем можно запросить:
«Построй график выбранной метрики и верни его в PNG». Если нужны
SQL-инструменты, добавьте `--enable-sql` при запуске сервера; для PNG нужны
extra `viz` и Chrome/Chromium на сервере.

### HTTPS и удалённый адрес

Для доступа через интернет поставьте перед сервером HTTPS reverse proxy.
Например, если публичный адрес — `https://metrics.example.com/mcp`, добавьте
hostname в allowlist и оставьте backend на loopback:

```sh
uv run valuestream serve-mcp examples/demo --transport http \
  --host 127.0.0.1 --port 8001 --allowed-host metrics.example.com
```

Прокси должен направлять `/mcp` на `http://127.0.0.1:8001/mcp`, сохранять
Authorization и передавать Host `metrics.example.com`. Если Host содержит
порт, добавьте соответствующее значение, например
`--allowed-host metrics.example.com:443`. Origin обычно отсутствует у desktop
клиентов; если клиент передаёт его, добавьте точное значение через
`--allowed-origin https://client.example.com`. Это не включает поддержку CORS.

### Проверка настоящим MCP-клиентом

Сохраните пример как `check_mcp.py` и запустите `uv run python check_mcp.py`
из корня проекта в другом терминале, пока сервер работает. В этом терминале
задайте `VALUESTREAM_MCP_TOKEN` с тем же значением, что у сервера. Для удалённой
проверки укажите адрес сервера в `VALUESTREAM_MCP_URL`.

```python
import asyncio
import os

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


async def main():
    url = os.environ.get("VALUESTREAM_MCP_URL", "http://127.0.0.1:8001/mcp")
    token = os.environ["VALUESTREAM_MCP_TOKEN"]
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}
    ) as http:
        transport = streamable_http_client(url, http_client=http)
        async with Client(transport) as client:
            print("Версия протокола MCP:", client.protocol_version)
            print([tool.name for tool in (await client.list_tools()).tools])
            result = await client.call_tool("metric_list", {"limit": 5})
            print(result.model_dump(by_alias=True))


asyncio.run(main())
```

При подключении к Value Stream через Python SDK 2.x ожидается строка
`Версия протокола MCP: 2026-07-28`. Чтобы проверить совместимость со старыми
клиентами, замените `Client(transport)` на `Client(transport, mode="legacy")`
и запустите скрипт повторно. Клиент выполнит обмен `initialize` и выведет
`Версия протокола MCP: 2025-11-25`.

В обоих случаях сервер с параметрами из примера вернёт 9 инструментов
(11 с `--enable-sql`), а ответ `metric_list` будет содержать `isError: false`.
Без токена или с неверным токеном сервер возвращает HTTP 401;
недопустимые Host/Origin дают 421/403. Проверка установления MCP-соединения
и вызова инструмента надёжнее простого открытия URL в браузере.

Для удалённого графика используйте `render="spec"` либо `render="png"`
(для PNG на сервере нужен extra `viz` и Chrome/Chromium). HTML-режимы
возвращают путь к файлу **на сервере**; HTTP MCP не публикует такие файлы.
Права всех обладателей токена одинаковы. Для смены workspace перезапустите
сервер с другим путём; для нескольких workspace нужны отдельные процессы,
адреса и токены. Подробности — в [Security](../operations/security.md#http-mcp-authentication).

После ручной проверки завершите сервер через Ctrl+C. В рабочем развёртывании
жизненным циклом HTTP-сервера управляет supervisor.

## 6. Если подключение не работает

| Симптом | Что проверить |
|---|---|
| `ENOENT`, программа не найдена | Абсолютный `command`, наличие executable, установка extra `ai` именно в этом окружении |
| Сервер есть в настройках, но инструментов нет | Перезапуск клиента, включён ли сервер, журнал запуска; в управляемом Claude локальные MCP могут быть запрещены администратором |
| Таймаут запуска | Запуск executable напрямую; для Codex параметр `startup_timeout_sec` в примере |
| Ошибка JSON/TOML | Синтаксис, кавычки, повторные секции; не переносите JSON Claude в TOML Codex |
| Метрики видны, но запрос не выполняется | `workspace_status_tool`; загрузите или пересчитайте агрегаты по [runbook](../operations/runbook.md) |
| `unknown metric` | Имена из `metric_list` текущего workspace, включая регистр |
| HTML создан, но не виден в диалоге | Откройте локальный файл из `render.path` в браузере |
| Ошибка `render="png"` | Extra `viz` и Chrome/Chromium; подробности в [справке рендеринга](../../reference/api-and-mcp.md); для проверки используйте HTML |

Логи Claude: `~/Library/Logs/Claude/` на macOS или `%APPDATA%\Claude\logs`
на Windows. Проверяйте `mcp.log` и `mcp-server-valuestream.log`.
[Справка по журналам](https://modelcontextprotocol.io/docs/develop/connect-local-servers#troubleshooting).

Если вручную запустить `serve-mcp` без клиента, процесс будет ждать MCP-сообщений;
это нормально, но не является проверкой соединения. Завершайте такой пробный
запуск через Ctrl+C. Обычным жизненным циклом сервера управляет клиент.
Это описание относится к stdio; HTTP-сервер запускается отдельно и слушает порт.

## Смена workspace и дополнительные возможности

Для смены workspace измените второй элемент `args` и перезапустите клиент.
Для нескольких workspace создайте записи с разными именами и путями.
Изменения YAML-каталога подхватываются сервером автоматически, но новые
определения вычислений могут требовать пересчёта агрегатов.

SQL выключен по умолчанию. Если он нужен, добавьте `"--enable-sql"` в `args`.
Это включает только ограниченные запросы к агрегатам; см.
[правила SQL](../../reference/api-and-mcp.md#governed-sql-rules).

Сервер не изменяет каталог и агрегаты. Экспорт графиков создаёт локальные файлы;
выданный путь не является постоянным хранилищем — нужные результаты сохраните
отдельно. Результаты MCP передаются выбранному AI-клиенту для ответа;
локальный транспорт сам по себе не означает локальное выполнение модели.
Подробнее — [Security](../operations/security.md).

## Что проверено

22 сентября 2026 года на macOS выполнена проверка через Codex app-server
0.155.1 с workspace `examples/fat`: обнаружены 10 инструментов и 2 ресурса,
успешно вызваны каталог метрик, запрос CTR, KPI, HTML-рендеринг и ошибочный запрос.
В том наборе данных KPI CTR за сентябрь 2024 года составил около 2,4004%; это
пример результата конкретного набора, а не обязательное значение проверки.

Шаги Claude Desktop сверены с официальной документацией; запуск именно
в Claude Desktop в этой проверке не выполнялся.


## 7. Создайте каталог по семплу

Для создания каталога агрегаты заранее не нужны. Включите авторинг при запуске
сервера; аргумент workspace может указывать на ещё не существующий каталог:

```sh
uv run valuestream serve-mcp /absolute/path/new-workspace --enable-authoring
```

Добавьте `--enable-authoring` в `args` записи MCP-клиента и переподключите его.
Для HTTP тот же флаг добавляется к команде запуска из раздела 5; все обладатели
токена получают доступ к применению конфигурации. Без флага набор инструментов
остаётся прежним. REST API не получает операций записи.

Разместите CSV или Parquet в `new-workspace/data/`, например `data/events.csv`.
MCP не загружает и не копирует исходные файлы. Затем попросите клиента:

> Создай каталог по data/events.csv. Посчитай события по дням и регионам.
> Время события в event_time, регион в region. Проверь поля по образцу.
> Покажи предложенные источники, процессоры, метрики и отчёт до применения.

В Claude Code, Codex или OpenCode откройте проект с этим репозиторием. В новой
сессии доступны навыки `valuestream-catalog-authoring` и `valuestream-analytics`
из каталогов `.claude/skills/` и `.agents/skills/`. Для другого проекта
выполните `uv run valuestream install-skills /path/to/project`. Другие клиенты
с поддержкой MCP Skills получают те же инструкции от сервера. Справка доступна и обычным вызовом
`catalog_authoring_help(topic="workflow")`. Этот вызов, а также
`catalog_draft_create` и `catalog_draft_open` возвращают полный текст навыка
в поле `authoring_guidance`. Клиенты без поддержки MCP Skills получают те же
правила выбора и интерпретации метрик. Для конкретного типа метрики или
графика справка также возвращает `description_guidance`.

Клиент выполняет следующую последовательность:

1. `sample_profile(sample_path="data/events.csv", limit=1000)` возвращает схему
   и статистику. `approved_fields` ограничивает доступные поля; значения не
   возвращаются, если не указать `example_fields` отдельно.
2. `catalog_draft_create(sample_path="data/events.csv", source_id="events",
   user_goals="Объём событий по региону")` создаёт черновик всех четырёх файлов.
   Минимальный вариант считает все строки. Ответ содержит схему, список
   разрешённых полей, ревизию и `help_call` для следующего запроса к серверу.
   Если нужны дополнительные поля, создайте черновик с расширенным списком.
3. Для этого запроса вызовите `catalog_draft_apply_template` с именем
   `daily_rows`, текущей ревизией и привязками
   `{"timestamp": "event_time", "channel": "region"}`. Для строкового времени
   укажите проверенный `timestamp_format`. Если столбец уже имеет тип даты или
   времени, передайте `null`. Для CTR, ConversionRate, ROC AUC, уникальных
   посетителей и Actions выберите `interaction_metrics`. В него входят
   дневной объём, пять карточек и пять дневных графиков. Сверьте знаменатель,
   классы исходов и поле с оценкой модели. Значения по умолчанию доступны
   через `catalog_authoring_help(topic="template", name="interaction_metrics")`.
4. Шаблон проверяет преобразования и процессоры на семпле. Для собственных
   метрик и графиков используйте `catalog_draft_apply_operations`, а для
   замены секций — `catalog_draft_update`. После таких правок можно отдельно
   вызвать `catalog_draft_validate`. При ошибке выполните `help_call` из ответа.
5. Сверьте названия метрик и идентификаторы графиков с запросом. Шаблон
   возвращает готовый вызов `catalog_draft_preview` в поле `next_call`.
   Дополните `expected_metrics` и `expected_tiles`, если добавляли свои объекты.
   При `require_descriptions=true` сервер проверит новые и изменённые метрики,
   графики и карточки. Если описание пустое или просто повторяет название,
   сервер перечислит проблемы и не выдаст токен. Проверьте также смысл.
   По описанию должно быть понятно, когда выбирать показатель, какие фильтры
   и группировки применить и как читать результат. Если одна метрика используется
   в нескольких графиках, объясните различия в выборке, единицах и базе сравнения.
   После исправлений повторите просмотр. Успешный просмотр
   возвращает полный каталог, diff и `review_token`.
6. После разрешения пользователя `catalog_draft_apply(draft_id=...,
   review_token=...)` записывает каталог. Повторный вызов с тем же токеном
   возвращает квитанцию. Изменение черновика, семпла или файлов конфигурации
   блокирует применение старой ревизии.

После применения проверьте `valuestream://catalog` и `metric_list`. Квитанция
содержит `requires_data_run` и список источников. Запустите обработку через
[обычный процесс загрузки](../configuration/workspaces-and-catalog.md#load-data),
затем проверьте `workspace_status_tool` и выполните `metric_query`.
Применение само по себе не создаёт агрегаты и не запускает ingestion.

Черновики хранятся в памяти час и теряются при перезапуске сервера. Одновременно
допускается 32 черновика; `catalog_draft_discard` освобождает ненужный.
CSV/Parquet читаются с ограничением строк, образцы не сохраняются в черновике.
JSON и архивы остаются доступны через Studio, но в MCP-авторинге пока не
поддерживаются. Проверка семпла не гарантирует одинаковую схему всех будущих
файлов. При наличии каталога новые источники добавляются без изменения
несэмплированных источников и их зависимостей.

### Приёмка с чистого каталога в двух сессиях

Подключите MCP с `--enable-authoring` к **новому workspace**, где есть только
`data/interaction_history_2026_10.parquet`. Существующий рабочий каталог
можно сохранить, скопировав файл данных в новый workspace. Между сессиями
оставьте подключение к тому же workspace. Тест проверяет выбор инструментов
по обычной бизнес-задаче.

**Сессия 1. Создание**

> Через Value Stream создай каталог и дашборд для источника `interactions` по
> `data/interaction_history_2026_10.parquet`. Одна строка — одно взаимодействие.
> Покажи общий объём, CTR, ConversionRate, ROC AUC по propensity, уникальных
> посетителей по pySubjectID и уникальные Actions по pyName. Нужны карточки KPI,
> динамика по дням и каналам и объём по каналам. День определяй по времени исхода.
> Для CTR и ROC AUC положительные исходы — Clicked и Conversion, отрицательные —
> Impression и Pending. Для ConversionRate числитель — Conversion. Знаменатель
> обеих долей — все четыре классифицированных исхода. Проверь поля на образце,
> покажи состав дашборда и дождись моего подтверждения перед сохранением.

После просмотра отправьте **«Примени показанный черновик»**. Ожидаются один
источник, один дашборд и 13 тайлов. Откройте новую сессию OpenCode.

**Сессия 2. Редактирование**

> В существующем дашборде `interactions` измени CTR на число Clicked, делённое
> на число Impression. Добавь один столбчатый график CTR по каналам с разбивкой
> по pyIssue. Сохрани прежние карточку и дневной график CTR, а также определения
> остальных KPI. Покажи старую и новую формулы, какие тайлы затронуты, число
> Clicked, число Impression и новый CTR на первых 1 000 строках. Покажи изменения
> до сохранения и дождись подтверждения.

После проверки отправьте **«Примени показанные изменения»**. На октябрьском
примере ожидаются 113 Clicked, 443 Impression и CTR около 25,51 %. Считайте
объекты по применённому каталогу: один источник, один дашборд, 14 тайлов.
Проверьте, что агент открыл существующий источник, получил предпросмотр и
выполнил apply через MCP. В журнале обеих сессий не должно быть вызовов shell
или прямой записи YAML. Для проверки на образце ingestion не требуется.

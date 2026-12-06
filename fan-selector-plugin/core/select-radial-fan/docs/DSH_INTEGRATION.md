# Интеграция с DeepSeek Harness (DSH)

Проект подключается к DSH **как плагин (bundle)**. Плагин сам раздаёт REST-API
`/fan-selector/*`, регистрирует инструмент `fan_selector_history` и вставляет
React-панель «Подбор вентилятора» в интерфейс. Постоянно висящих процессов не
нужно: расчёт запускается одноразово через Python-ядро.

## Структура

- `fan-selector-plugin/` — DSH-бандл (хост `index.js` + клиент `client.js`).
- `fan-selector-plugin/core/select-radial-fan/` — Python-ядро (`fan_selector`) + `data/` + MCP/REST-адаптеры.
- `.dsh/skills/fan-selector/SKILL.md` — навык для агента.

## Требования

- DeepSeek Harness (DSH);
- Node ≥ 20.19 + pnpm;
- Python ≥ 3.11 с `numpy` и `Pillow`. Ядро поставляется внутри npm-пакета
  плагина, поэтому `pip install` для пользовательской установки не нужен;
  при работе из репозитория ядро можно поставить как пакет:
  `pip install ./fan-selector-plugin/core/select-radial-fan`.

## Подключение плагина

Способ для пользователей — установка опубликованного пакета:

```bash
dsh plugin --profile <профиль> add @rusky_kot/fan-selector
```

Способ для разработки (из репозитория):

1. Склонируйте репозиторий.
2. Добавьте бандл в профиль DSH — файл `~/.dsh/profiles/<профиль>/package.json`:

   ```jsonc
   {
     "dependencies": {
       "@rusky_kot/fan-selector": "link:<путь_к_репозиторию>/fan-selector-plugin"
     },
     "dsh": {
       "profile": {
         "bundles": ["@rusky_kot/fan-selector"]
       }
     }
   }
   ```

   (для установки из реестра вместо `link:` укажите версию, например `"^1.0.0"`).

3. Установите зависимости профиля: `pnpm install` в каталоге профиля (или просто
   перезапустите DSH — он сам установит зависимости).
4. Перезапустите DSH.

Плагин находит ядро автоматически: по расположению плагина или через переменные
окружения `FAN_SELECTOR_RUNNER` / `FAN_SELECTOR_PYTHON` / `FAN_SELECTOR_CORE` /
`FAN_SELECTOR_HISTORY` (см. README).

## Альтернатива: MCP-сервер

Ядро умеет работать как MCP-сервер (stdio / streamable-http), конфиг — `mcp.example.json`:

```bash
cd fan-selector-plugin/core/select-radial-fan
python mcp_stdio.py                # stdio
python mcp_stdio.py streamable-http  # http://127.0.0.1:8000/mcp
```

Для stdio укажите в `mcp.example.json` свой интерпретатор Python (с `mcp`, `numpy` и `Pillow`).

## Проверка

Подбор Q=7500, P=700, «Полное» → ожидается 6 прошедших, лучший
«ВР 86-77-8(0.9DN)-Y-X/1000», ΔP=125.09.

## Лимиты и коды ошибок

| Что | Предел | Ответ |
|---|---|---|
| Параллельные расчёты (Python) | 2 процесса, очередь 32 (`FAN_SELECTOR_PY_MAX_PARALLEL`, `FAN_SELECTOR_PY_QUEUE`) | 429, `error.code = BUSY` |
| Тело запроса | 5 МБ | ошибка `CALC_ERROR` |
| Запись истории | 64 КБ | 413, `PAYLOAD_TOO_LARGE` |
| Файл истории | 8 МБ (`FAN_SELECTOR_HISTORY_MAX_MB`), 5000 записей | самые старые записи отбрасываются |
| Чтение истории | `GET /fan-selector/history?limit=&offset=` | `{items, count, total}` |

История обновляется атомарно: операции выполняются по очереди, запись идёт
через временный файл; повреждённый файл не перезаписывается.

REST-фолбэк (`mcp_server/rest.py`, порт 8001) имеет собственные лимиты: тело
64 КБ (413), тайм-аут чтения 10 с (408), 16 параллельных запросов (сверх — 503),
только локальные `Host`/`Origin` (403) и `Content-Type: application/json` (415).
Они настраиваются переменными `FAN_REST_MAX_BODY`, `FAN_REST_READ_TIMEOUT`,
`FAN_REST_MAX_WORKERS`, `FAN_REST_ALLOWED_ORIGINS`.

/** Host half of the fan-selector bundle.

 * Serves the fan selection backend directly from the DSH web server, so it
 * survives every restart without any separate process:
 *   - POST /fan-selector/{select,chart,compare,catalog} -> one-shot Python core
 *     (spawned through the DSH `subprocess` service);
 *   - GET/POST/DELETE /fan-selector/history -> durable history (Node fs);
 *     GET принимает ?limit=&offset= и возвращает {items, count, total};
 * and registers the agent tool `fan_selector_history`.
 * Расчёты идут не более чем по MAX_PARALLEL_PY процессов Python одновременно
 * (очередь MAX_QUEUE_PY, сверх — HTTP 429 с code BUSY).
 */
import { existsSync } from 'node:fs';
import { homedir } from 'node:os';
import { parse as parseQuery } from 'node:querystring';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHistoryStore, HistoryError } from './history.js';
import { createLimiter, BusyError } from './limiter.js';

// Пути вычисляются от фактического расположения плагина (не зашиты в код),
// поэтому пакет можно ставить в любой профиль DSH и на любую ОС.
// Расчётное ядро (Python) поставляется внутри пакета в каталоге core/.
// Переопределение через переменные окружения:
//   FAN_SELECTOR_RUNNER  — путь к run_once.py (JSON-in/JSON-out раннер);
//   FAN_SELECTOR_PYTHON  — интерпретатор Python (нужен numpy и Pillow);
//   FAN_SELECTOR_HISTORY — файл истории (по умолчанию ~/.fan-selector-history.json);
//   FAN_SELECTOR_CORE    — путь к пакету fan_selector (читается в run_once.py).
const PLUGIN_DIR = path.dirname(fileURLToPath(import.meta.url));
const CORE_DIR = path.join(PLUGIN_DIR, 'core');
const RUN_ONCE = process.env.FAN_SELECTOR_RUNNER || path.join(CORE_DIR, 'run_once.py');
const HISTORY_PATH = process.env.FAN_SELECTOR_HISTORY || path.join(homedir(), '.fan-selector-history.json');
const PYTHON = process.env.FAN_SELECTOR_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const HISTORY_CAP = 5000;
// Бюджет ресурсов: не больше двух Python-процессов одновременно (массовый
// подбор занимает слот надолго); очередь ожидания — 32 запроса, сверх — 429.
// Размер файла истории ограничен мегабайтами, а не только числом записей.
const MAX_PARALLEL_PY = intEnv('FAN_SELECTOR_PY_MAX_PARALLEL', 2, 1, 64);
const MAX_QUEUE_PY = intEnv('FAN_SELECTOR_PY_QUEUE', 32, 0, 10000);
const HISTORY_MAX_MB = intEnv('FAN_SELECTOR_HISTORY_MAX_MB', 8, 1, 64);

function intEnv(name, fallback, lo, hi) {
  const n = Number(process.env[name]);
  if (!Number.isInteger(n)) return fallback;
  return Math.min(hi, Math.max(lo, n));
}

// Тексты ошибок окружения (показываются в панели и в ответе API).
const CORE_MISSING_MESSAGE =
  'Расчётное ядро не найдено в каталоге плагина (ожидался core/run_once.py). ' +
  'Переустановите плагин или задайте FAN_SELECTOR_RUNNER.';
const PYTHON_MISSING_MESSAGE =
  'Python не найден. Установите Python 3.11+ (python.org) и выполните: pip install numpy pillow. ' +
  'Либо задайте FAN_SELECTOR_PYTHON.';
const PYTHON_LIBS_MESSAGE =
  'Python 3.11+ с библиотеками numpy и Pillow не найден. ' +
  'Установите Python 3.11+ (python.org) и выполните: pip install numpy pillow. ' +
  'Либо задайте FAN_SELECTOR_PYTHON.';

export const inject = ['tools', 'webServer', 'subprocess'];

// ---------------------------------------------------------------------------
// Проверка окружения Python (один раз на старте плагина; перезапуск DSH
// проверяет заново — так пользователь может доустановить Python/библиотеки)
// ---------------------------------------------------------------------------
const PYTHON_CHECK_SCRIPT =
  'import sys; print(sys.version_info[0], sys.version_info[1]); import numpy, PIL';

let pythonEnvPromise = null;

function checkPythonEnv(subprocess) {
  if (pythonEnvPromise) return pythonEnvPromise;
  pythonEnvPromise = (async () => {
    if (!existsSync(RUN_ONCE)) {
      return CORE_MISSING_MESSAGE;
    }
    let handle;
    try {
      handle = subprocess.spawn({
        argv: [PYTHON, '-c', PYTHON_CHECK_SCRIPT],
        cwd: PLUGIN_DIR,
        stdio: {
          stdin: { data: '' },
          stdout: { maxBytes: 64 * 1024 },
          stderr: { maxBytes: 64 * 1024 },
        },
        graceMs: 8000,
      });
    } catch (e) {
      // Спавн не удался: интерпретатор не найден (в Windows это также ловит
      // заглушку Microsoft Store, которая завершается с ошибкой запуска).
      return PYTHON_MISSING_MESSAGE;
    }
    let outcome;
    try {
      outcome = await handle.done;
    } catch (e) {
      return PYTHON_MISSING_MESSAGE;
    }
    if (outcome.exitCode !== 0) {
      return PYTHON_LIBS_MESSAGE;
    }
    return null;
  })();
  return pythonEnvPromise;
}


// ---------------------------------------------------------------------------
// История (переживает перезапуск DSH): операции строго по очереди, запись
// атомарна, размер ограничен — см. history.js.
// ---------------------------------------------------------------------------
const history = createHistoryStore({
  filePath: HISTORY_PATH,
  cap: HISTORY_CAP,
  maxFileBytes: HISTORY_MAX_MB * 1024 * 1024,
});

// ---------------------------------------------------------------------------
// Одноразовый расчёт через штатный subprocess (JSON на stdin -> JSON на stdout)
// ---------------------------------------------------------------------------
function runPython(subprocess, calc, op, payload, graceMs = 120000) {
  if (!existsSync(RUN_ONCE)) {
    throw new Error(CORE_MISSING_MESSAGE);
  }
  const input = JSON.stringify({ op, payload });
  const argv = [PYTHON, RUN_ONCE];
  // Python запускается только внутри лимита: слот занят, пока процесс жив.
  return calc.run(async () => {
    const handle = subprocess.spawn({
      argv,
      cwd: PLUGIN_DIR,
      stdio: {
        stdin: { data: input },
        stdout: { maxBytes: 80 * 1024 * 1024 },
        stderr: { maxBytes: 2 * 1024 * 1024 },
      },
      graceMs,
    });
    const outcome = await handle.done;
    const stdout = handle.collected.stdout ? handle.collected.stdout.readFrom(0).text : '';
    const stderr = handle.collected.stderr ? handle.collected.stderr.readFrom(0).text : '';
    if (outcome.exitCode !== 0) {
      throw new Error((stderr || '').trim() || ('exit code ' + outcome.exitCode));
    }
    try {
      return JSON.parse(stdout);
    } catch (e) {
      throw new Error('Некорректный ответ расчёта: ' + String(stdout).slice(0, 200));
    }
  });
}

// Ошибка расчёта: перегрузка (429) идёт с настоящим статусом, остальное —
// как раньше, конверт с кодом 500.
function sendCalcError(res, e) {
  const busy = e instanceof BusyError;
  sendJson(res, {
    schema: 'fan-result/v1',
    error: { code: busy ? 'BUSY' : 'CALC_ERROR', message: String((e && e.message) || e) },
  }, busy ? 429 : 500);
}

function sendHistoryError(res, e) {
  const known = e instanceof HistoryError;
  const badJson = e instanceof SyntaxError;
  const code = known ? e.code : (badJson ? 'INVALID_INPUT' : 'HISTORY_ERROR');
  const status = known ? e.status : (badJson ? 400 : 500);
  sendJson(res, { error: { code, message: String((e && e.message) || e) } }, status);
}

// ---------------------------------------------------------------------------
// HTTP-утилиты
// ---------------------------------------------------------------------------
// Предел размера тела запроса: защищает от случайного/злонамеренного
// заполнения памяти (массовый CSV — самый крупный реальный кейс).
const MAX_BODY_BYTES = 5 * 1024 * 1024;

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    let settled = false;
    req.on('data', (c) => {
      if (settled) return;
      total += c.length;
      if (total > MAX_BODY_BYTES) {
        settled = true;
        chunks.length = 0;
        reject(new Error('Тело запроса превышает 5 МБ'));
        req.destroy();
        return;
      }
      chunks.push(c);
    });
    req.on('end', () => {
      if (settled) return;
      settled = true;
      resolve(Buffer.concat(chunks).toString('utf8'));
    });
    req.on('error', (e) => {
      if (settled) return;
      settled = true;
      reject(e);
    });
  });
}

function sendJson(res, obj, status = 200) {
  const body = JSON.stringify(obj);
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(body),
  });
  res.end(body);
}

// ---------------------------------------------------------------------------
// Маршруты (пересоздаются при каждой активации плагина, т.е. при каждом старте)
// ---------------------------------------------------------------------------
function registerRoutes(webServer, subprocess) {
  const disposers = [];
  const calc = createLimiter({ maxActive: MAX_PARALLEL_PY, maxQueue: MAX_QUEUE_PY });
  const reg = (route) => disposers.push(webServer.register(route));
  for (const op of ['select', 'chart', 'compare', 'catalog']) {
    reg({
      kind: 'exact',
      path: '/fan-selector/' + op,
      handler: async (req, res) => {
        if (req.method !== 'POST') {
          return sendJson(res, { error: { code: 'METHOD', message: 'method not allowed' } }, 405);
        }
        const envProblem = await checkPythonEnv(subprocess);
        if (envProblem) {
          return sendJson(res, {
            schema: 'fan-result/v1',
            error: { code: 'ENV', message: envProblem },
          }, 500);
        }
        try {
          const payload = JSON.parse((await readBody(req)) || '{}');
          const result = await runPython(subprocess, calc, op, payload);
          sendJson(res, result);
        } catch (e) {
          sendCalcError(res, e);
        }
      },
    });
  }

  // Эталонный CSV-шаблон для массового подбора (скачивание).
  const CSV_TEMPLATE = '\uFEFF' + [
    'Система;Комментарий;Расход Q, м³/ч;Давление P, Па;Тип давления;Режим;Дорегулирование ΔP, Па;Температура, °C;f мин, Гц;f макс, Гц',
    'П1;приток;7500;700;Полное;Дроссельное;1500;20;20;60',
    'П2;вытяжка;12000;850;Полное;ЧРП;1500;20;30;50',
  ].join('\r\n') + '\r\n';

  reg({
    kind: 'exact',
    path: '/fan-selector/template.csv',
    handler: (req, res) => {
      if (req.method !== 'GET') {
        res.writeHead(405, { 'Content-Type': 'application/json; charset=utf-8' });
        return res.end(JSON.stringify({ error: { code: 'METHOD', message: 'method not allowed' } }));
      }
      const body = Buffer.from(CSV_TEMPLATE, 'utf8');
      const filename = 'шаблон_подбора.csv';
      res.writeHead(200, {
        'Content-Type': 'text/csv; charset=utf-8',
        'Content-Length': body.length,
        'Content-Disposition': `attachment; filename="template.csv"; filename*=UTF-8''${encodeURIComponent(filename)}`,
      });
      res.end(body);
    },
  });

  // Массовый подбор: превью (парсинг) и расчёт.
  for (const [op, path] of [['parse_csv', '/fan-selector/batch/parse'], ['batch', '/fan-selector/batch']]) {
    reg({
      kind: 'exact',
      path,
      handler: async (req, res) => {
        if (req.method !== 'POST') {
          return sendJson(res, { error: { code: 'METHOD', message: 'method not allowed' } }, 405);
        }
        try {
          const payload = JSON.parse((await readBody(req)) || '{}');
          const result = await runPython(subprocess, calc, op, payload, 600000);
          sendJson(res, result);
        } catch (e) {
          sendCalcError(res, e);
        }
      },
    });
  }

  reg({
    kind: 'exact',
    path: '/fan-selector/history/batch',
    handler: async (req, res) => {
      if (req.method !== 'POST') {
        return sendJson(res, { error: { code: 'METHOD', message: 'method not allowed' } }, 405);
      }
      try {
        const body = JSON.parse((await readBody(req)) || '{}');
        const all = await history.upsertMany(body.entries, {
          fileName: body.fileName,
          replaceByFileName: !!body.replaceByFileName,
        });
        sendJson(res, history.page(all));
      } catch (e) {
        sendHistoryError(res, e);
      }
    },
  });

  reg({
    kind: 'exact',
    path: '/fan-selector/history',
    handler: async (req, res) => {
      try {
        if (req.method === 'GET') {
          const query = parseQuery((req.url || '').split('?')[1] || '');
          sendJson(res, await history.list(query));
        } else if (req.method === 'POST') {
          const entry = JSON.parse((await readBody(req)) || '{}');
          sendJson(res, history.page(await history.upsert(entry)));
        } else if (req.method === 'DELETE') {
          const query = parseQuery((req.url || '').split('?')[1] || '');
          sendJson(res, history.page(await history.remove(query.id)));
        } else {
          sendJson(res, { error: { code: 'METHOD', message: 'method not allowed' } }, 405);
        }
      } catch (e) {
        sendHistoryError(res, e);
      }
    },
  });

  return disposers;
}

export function apply(ctx) {
  const disposers = registerRoutes(ctx.webServer, ctx.subprocess);

  ctx.tools.register({
    name: 'fan_selector_history',
    description:
      'История подборов радиальных вентиляторов (ВР 86-77). ' +
      'Возвращает сохранённые подборы: систему и комментарий, расход/давление, ' +
      'режим (дроссельное / ЧРП / сравнение), диапазон частоты и выбранный ' +
      'вентилятор. Действие clear очищает историю.',
    parameters: {
      type: 'object',
      properties: {
        action: {
          type: 'string',
          enum: ['list', 'clear'],
          description: 'list — вернуть историю подборов; clear — очистить историю.',
        },
        limit: {
          type: 'integer',
          description: 'Максимум возвращаемых записей (по умолчанию 100, максимум 500).',
        },
      },
      required: ['action'],
    },
    output: {
      schema: {
        type: 'object',
        properties: {
          count: { type: 'integer' },
          items: { type: 'array' },
        },
        required: ['count', 'items'],
      },
      render(args, value) {
        const items = (value && value.items) || [];
        const count = (value && value.count) != null ? value.count : items.length;
        if (!items.length) {
          return [{ type: 'text', text: 'История подборов пуста.' }];
        }
        const lines = items.map((e, i) => {
          const mode = e.mode === 'THROTTLE' ? 'дроссельное' : e.mode === 'VFD' ? 'ЧРП' : 'сравнение';
          const when = e.ts ? new Date(e.ts).toLocaleString('ru-RU') : '?';
          const meta = [];
          if (e.system) meta.push(`система: ${e.system}`);
          if (e.comment) meta.push(`комментарий: ${e.comment}`);
          const metaStr = meta.length ? ` ${meta.join(', ')} |` : '';
          let line = `${i + 1}. [${when}]${metaStr} Q=${e.q} м³/ч, P=${e.p} Па, ${mode}`;
          if (e.mode !== 'THROTTLE' && e.freq_min_hz != null && e.freq_max_hz != null) {
            line += `, f=${e.freq_min_hz}–${e.freq_max_hz} Гц`;
          }
          if (e.pinnedModel) line += ` | выбран: ${e.pinnedModel}`;
          else line += ' | нет подходящих';
          return line;
        });
        const extra = count > items.length ? `\n(показаны первые ${items.length} из ${count})` : '';
        return [{ type: 'text', text: `История подборов (${count}):\n${lines.join('\n')}${extra}` }];
      },
    },
    async execute(args) {
      if (args && args.action === 'clear') {
        await history.clear();
        return { count: 0, items: [] };
      }
      const limit = Math.max(1, Math.min(500, Number(args && args.limit) || 100));
      const { items, total } = await history.list({ limit });
      return { count: total, items };
    },
  });
  ctx.effect(() => () => {
    for (const d of disposers) {
      if (typeof d === 'function') d();
    }
  });
}

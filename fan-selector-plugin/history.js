/** Долговременная история подборов (файл JSON) для хоста плагина.
 *
 * Гарантии:
 *  - операции с файлом выполняются строго по очереди — параллельные запросы
 *    не теряют записи («чтение → запись» никогда не пересекается);
 *  - запись атомарна: сначала временный файл, затем rename поверх старого;
 *  - размер ограничен: запись ≤ maxEntryBytes, файл ≤ maxFileBytes, число
 *    записей ≤ cap (лишнее отбрасывается с конца — там самое старое).
 *
 * Записи хранятся от новых к старым (новая — в начале массива).
 */
import { readFile, rename, writeFile } from 'node:fs/promises';

const KB = 1024;
const MB = 1024 * 1024;

export class HistoryError extends Error {
  /** @param code код ошибки для API  @param status HTTP-статус */
  constructor(code, message, status = 500) {
    super(message);
    this.name = 'HistoryError';
    this.code = code;
    this.status = status;
  }
}

function byteSize(value) {
  return Buffer.byteLength(JSON.stringify(value), 'utf8');
}

function clampInt(value, fallback, lo, hi) {
  if (value == null || value === '') return fallback;
  const n = Number(value);
  if (!Number.isInteger(n)) return fallback;
  return Math.min(hi, Math.max(lo, n));
}

export function createHistoryStore(options) {
  const filePath = options.filePath;
  const cap = options.cap ?? 5000;
  const maxEntryBytes = options.maxEntryBytes ?? 64 * KB;
  const maxFileBytes = options.maxFileBytes ?? 8 * MB;
  const defaultLimit = options.defaultLimit ?? 1000;
  let chain = Promise.resolve();

  /** Выполнить job строго после всех предыдущих операций. */
  function exclusive(job) {
    const run = chain.then(job, job);
    chain = run.then(() => undefined, () => undefined);
    return run;
  }

  async function readAll() {
    let text;
    try {
      text = await readFile(filePath, 'utf8');
    } catch (e) {
      if (e && e.code === 'ENOENT') return [];
      throw new HistoryError('HISTORY_ERROR', 'Файл истории не читается: ' + ((e && e.message) || e));
    }
    let arr = null;
    try { arr = JSON.parse(text); } catch (e) { arr = null; }
    if (!Array.isArray(arr)) {
      // Повреждённый файл не перезаписывается: иначе молча потеряли бы всё содержимое.
      throw new HistoryError('HISTORY_ERROR', 'Файл истории повреждён (ожидается массив JSON)');
    }
    return arr.filter((e) => e && typeof e === 'object' && typeof e.id === 'string');
  }

  function serialize(entries) {
    return JSON.stringify(entries, null, 2);
  }

  /** Обрезать до лимитов, отбрасывая с конца (самое старое). */
  function fit(entries) {
    const out = entries.slice(0, cap);
    let sum = out.reduce((acc, e) => acc + byteSize(e) + 4, 0);
    while (out.length > 0 && sum > maxFileBytes) {
      sum -= byteSize(out.pop()) + 4;
    }
    // Точная проверка: отступы сериализации в оценку не входят.
    while (out.length > 0 && byteSize(serialize(out)) > maxFileBytes) out.pop();
    return out;
  }

  async function writeAll(entries) {
    const tmp = filePath + '.tmp';
    await writeFile(tmp, serialize(entries), 'utf8');
    await rename(tmp, filePath);
  }

  function checkEntry(entry) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry) ||
        typeof entry.id !== 'string' || !entry.id) {
      throw new HistoryError('INVALID_INPUT',
        'Запись истории должна быть объектом с непустым строковым полем id', 400);
    }
    if (byteSize(entry) > maxEntryBytes) {
      throw new HistoryError('PAYLOAD_TOO_LARGE',
        'Запись истории превышает ' + Math.round(maxEntryBytes / KB) + ' КБ', 413);
    }
  }

  function page(all, query) {
    const limit = clampInt(query && query.limit, defaultLimit, 1, cap);
    const offset = clampInt(query && query.offset, 0, 0, Math.max(0, all.length));
    const items = all.slice(offset, offset + limit);
    return { items, count: items.length, total: all.length };
  }

  /** Прочитать → изменить → записать, всё под одной очередью. */
  function change(mutator) {
    return exclusive(async () => {
      const next = fit(mutator(await readAll()));
      await writeAll(next);
      return next;
    });
  }

  return {
    list(query) {
      return exclusive(async () => page(await readAll(), query));
    },
    upsert(entry) {
      // Проверка внутри операции: ошибки всегда приходят как отклонение промиса.
      return change((all) => {
        checkEntry(entry);
        return [entry, ...all.filter((e) => e.id !== entry.id)];
      });
    },
    upsertMany(entries, opts = {}) {
      const incoming = Array.isArray(entries) ? entries : [];
      const fileName = opts && opts.replaceByFileName ? opts.fileName : null;
      return change((all) => {
        incoming.forEach(checkEntry);
        const kept = fileName ? all.filter((e) => e.fileName !== fileName) : all;
        const ids = new Set(incoming.map((e) => e.id));
        return [...incoming, ...kept.filter((e) => !ids.has(e.id))];
      });
    },
    remove(id) {
      return change((all) => (id ? all.filter((e) => e.id !== id) : []));
    },
    clear() {
      return change(() => []);
    },
    page,
  };
}

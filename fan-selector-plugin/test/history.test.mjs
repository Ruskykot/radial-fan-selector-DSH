import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readdir, readFile, rm, stat, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createHistoryStore, HistoryError } from '../history.js';

// Каталог для тестовых файлов: системный временный, если он доступен на запись,
// иначе задайте FAN_TEST_TMP (например, каталог reports/ внутри репозитория).
const BASE = process.env.FAN_TEST_TMP || os.tmpdir();

async function fixture(t, options = {}) {
  const dir = await mkdtemp(path.join(BASE, 'fan-history-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'history.json');
  return { dir, file, store: createHistoryStore({ filePath: file, ...options }) };
}

const entry = (id, pad = 0) => ({ id, ts: 1, kind: 'single', comment: 'x'.repeat(pad) });
const ids = (page) => page.items.map((e) => e.id);

test('пустое хранилище', async (t) => {
  const { store } = await fixture(t);
  assert.deepEqual(await store.list(), { items: [], count: 0, total: 0 });
});

test('upsert ставит новую запись первой и заменяет по id', async (t) => {
  const { store } = await fixture(t);
  await store.upsert(entry('a'));
  await store.upsert(entry('b'));
  await store.upsert({ ...entry('a'), comment: 'new' });
  const page = await store.list();
  assert.deepEqual(ids(page), ['a', 'b']);
  assert.equal(page.total, 2);
  assert.equal(page.items[0].comment, 'new');
});

test('50 параллельных upsert не теряют записи', async (t) => {
  const { file, store } = await fixture(t);
  await Promise.all(Array.from({ length: 50 }, (_, i) => store.upsert(entry('e' + i))));
  assert.equal((await store.list()).total, 50);
  assert.equal(JSON.parse(await readFile(file, 'utf8')).length, 50);
});

test('запись без id — 400', async (t) => {
  const { store } = await fixture(t);
  await assert.rejects(store.upsert({ comment: 'x' }), (e) => e instanceof HistoryError && e.status === 400);
});

test('слишком большая запись — 413', async (t) => {
  const { store } = await fixture(t);
  await assert.rejects(store.upsert(entry('big', 70 * 1024)), (e) => e instanceof HistoryError && e.status === 413);
});

test('cap отбрасывает самое старое', async (t) => {
  const { store } = await fixture(t, { cap: 3 });
  for (const id of ['a', 'b', 'c', 'd']) await store.upsert(entry(id));
  assert.deepEqual(ids(await store.list()), ['d', 'c', 'b']);
});

test('бюджет байтов держит файл в пределе, новые записи сохраняются', async (t) => {
  const { file, store } = await fixture(t, { maxFileBytes: 1000 });
  for (let i = 0; i < 40; i += 1) await store.upsert(entry('e' + i));
  assert.ok((await stat(file)).size <= 1000, 'файл больше бюджета');
  const page = await store.list();
  assert.equal(page.items[0].id, 'e39');
  assert.ok(page.total < 40, 'старые записи должны быть отброшены');
});

test('list отдаёт страницы', async (t) => {
  const { store } = await fixture(t);
  for (const id of ['a', 'b', 'c']) await store.upsert(entry(id));
  assert.deepEqual(await store.list({ limit: 1 }), { items: [entry('c')], count: 1, total: 3 });
  assert.deepEqual(ids(await store.list({ limit: 2, offset: 1 })), ['b', 'a']);
});

test('remove(id) и clear()', async (t) => {
  const { store } = await fixture(t);
  await store.upsert(entry('a'));
  await store.upsert(entry('b'));
  assert.deepEqual((await store.remove('a')).map((e) => e.id), ['b']);
  await store.clear();
  assert.equal((await store.list()).total, 0);
});

test('повреждённый файл даёт ошибку и не перезаписывается', async (t) => {
  const { file, store } = await fixture(t);
  await writeFile(file, '{bad json');
  await assert.rejects(store.list(), HistoryError);
  await assert.rejects(store.upsert(entry('x')), HistoryError);
  assert.equal(await readFile(file, 'utf8'), '{bad json');
});

test('upsertMany заменяет записи файла целиком', async (t) => {
  const { store } = await fixture(t);
  await store.upsertMany([{ ...entry('old1'), fileName: 'a.csv' }, entry('single')]);
  await store.upsertMany([{ ...entry('new1'), fileName: 'a.csv' }], { replaceByFileName: true, fileName: 'a.csv' });
  assert.deepEqual(ids(await store.list()), ['new1', 'single']);
});

test('после записи не остаётся временного файла', async (t) => {
  const { dir, store } = await fixture(t);
  await store.upsert(entry('a'));
  assert.deepEqual(await readdir(dir), ['history.json']);
});

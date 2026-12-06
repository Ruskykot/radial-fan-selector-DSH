import test from 'node:test';
import assert from 'node:assert/strict';
import { createLimiter, BusyError } from '../limiter.js';

const tick = () => new Promise((resolve) => setTimeout(resolve, 5));

test('не больше maxActive задач выполняются одновременно', async () => {
  const lim = createLimiter({ maxActive: 2, maxQueue: 10 });
  let running = 0;
  let peak = 0;
  const job = async () => {
    running += 1;
    peak = Math.max(peak, running);
    await tick();
    running -= 1;
    return 1;
  };
  const results = await Promise.all(Array.from({ length: 7 }, () => lim.run(job)));
  assert.deepEqual(results, [1, 1, 1, 1, 1, 1, 1]);
  assert.equal(peak, 2);
  assert.equal(lim.active, 0);
  assert.equal(lim.queued, 0);
});

test('переполненная очередь отклоняется BusyError, ждущие задачи выполняются', async () => {
  const lim = createLimiter({ maxActive: 1, maxQueue: 1 });
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const first = lim.run(() => gate);
  const second = lim.run(() => 1);
  await assert.rejects(lim.run(() => 1), BusyError);
  release();
  await first;
  assert.equal(await second, 1);
});

test('ошибка задачи освобождает слот', async () => {
  const lim = createLimiter({ maxActive: 1, maxQueue: 1 });
  await assert.rejects(lim.run(() => { throw new Error('boom'); }), /boom/);
  assert.equal(await lim.run(() => 42), 42);
});

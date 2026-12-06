/** Ограничитель параллельности с очередью ожидания. Без внешних зависимостей. */
export class BusyError extends Error {
  constructor(message) {
    super(message);
    this.name = 'BusyError';
    this.code = 'BUSY';
    this.status = 429;
  }
}

/**
 * @param {{ maxActive?: number, maxQueue?: number }} options
 *   maxActive — сколько задач выполняется одновременно;
 *   maxQueue  — сколько задач ждут слота; сверх — BusyError.
 */
export function createLimiter({ maxActive = 2, maxQueue = 32 } = {}) {
  let active = 0;
  const queue = [];
  return {
    get active() { return active; },
    get queued() { return queue.length; },
    run(task) {
      return new Promise((resolve, reject) => {
        const start = () => {
          active += 1;
          Promise.resolve().then(task).then(resolve, reject).finally(() => {
            active -= 1;
            const next = queue.shift();
            if (next) next();
          });
        };
        if (active < maxActive) start();
        else if (queue.length >= maxQueue) reject(new BusyError('Сервер занят: слишком много расчётов одновременно'));
        else queue.push(start);
      });
    },
  };
}

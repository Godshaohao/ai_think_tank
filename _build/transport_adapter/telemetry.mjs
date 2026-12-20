// Bounded non-blocking async telemetry writer with batched flush and size-based log rotation.
// Never uses appendFileSync on the hot path; never blocks the JS event loop on HPC shared FS.
import {appendFile, mkdir, rename, stat} from 'node:fs/promises';
import {dirname} from 'node:path';

const DEFAULT_MAX_QUEUE = 1000;
const DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024; // 10 MiB

export function createAsyncTelemetry({
  filePath = null,
  report = null,
  maxQueue = DEFAULT_MAX_QUEUE,
  maxFileBytes = DEFAULT_MAX_FILE_BYTES,
} = {}) {
  const queue = [];
  let flushing = false;
  let dirReady = false;
  let dropped = 0;
  let flushPromise = Promise.resolve();

  const drain = async () => {
    if (!filePath || flushing) return;
    flushing = true;
    try {
      if (!dirReady) {
        await mkdir(dirname(filePath), {recursive: true, mode: 0o700});
        dirReady = true;
      }
      while (queue.length > 0) {
        const batch = queue.splice(0, 64).join('');
        try {
          const st = await stat(filePath).catch(() => null);
          if (st && st.size >= maxFileBytes) {
            await rename(filePath, `${filePath}.1`).catch(() => {});
          }
          await appendFile(filePath, batch, {mode: 0o600});
        } catch {
          // Telemetry I/O errors must never crash or stall model traffic.
        }
      }
    } finally {
      flushing = false;
    }
  };

  const log = entry => {
    const row = {at: new Date().toISOString(), ...entry};
    if (typeof report === 'function') {
      try {
        report(row);
      } catch {
        // Ignore stderr/callback failures.
      }
    }
    if (!filePath) return;
    if (queue.length >= maxQueue) {
      queue.shift();
      dropped++;
    }
    queue.push(JSON.stringify(row) + '\n');
    if (!flushing) {
      flushPromise = drain();
    }
  };

  const flush = async () => {
    if (filePath && queue.length > 0 && !flushing) {
      flushPromise = drain();
    }
    await flushPromise;
  };

  const stats = () => ({queued: queue.length, dropped});

  return {log, flush, stats};
}

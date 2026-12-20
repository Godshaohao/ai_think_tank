// Bounded non-blocking async telemetry writer with multi-process isolation, rotation,
// and dropped / write_errors counters (P2.3).
import {appendFile, mkdir, rename, stat} from 'node:fs/promises';
import {dirname, extname} from 'node:path';

const DEFAULT_MAX_QUEUE = 1000;
const DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024; // 10 MiB

export function resolveTelemetryPath(filePath, {isolateByPid = true, pid = process.pid} = {}) {
  if (!filePath || typeof filePath !== 'string') return null;
  if (filePath.includes('{pid}')) return filePath.replaceAll('{pid}', String(pid));
  if (!isolateByPid) return filePath;
  const ext = extname(filePath);
  const base = ext ? filePath.slice(0, -ext.length) : filePath;
  return `${base}.pid${pid}${ext || '.jsonl'}`;
}

export function createAsyncTelemetry({
  filePath = null,
  report = null,
  isolateByPid = false,
  maxQueue = DEFAULT_MAX_QUEUE,
  maxFileBytes = DEFAULT_MAX_FILE_BYTES,
} = {}) {
  const targetPath = resolveTelemetryPath(filePath, {isolateByPid});
  const queue = [];
  let flushing = false;
  let dirReady = false;
  let dropped = 0;
  let writeErrors = 0;
  let flushPromise = Promise.resolve();

  const drain = async () => {
    if (!targetPath || flushing) return;
    flushing = true;
    try {
      if (!dirReady) {
        await mkdir(dirname(targetPath), {recursive: true, mode: 0o700});
        dirReady = true;
      }
      while (queue.length > 0) {
        const batch = queue.splice(0, 64).join('');
        try {
          const st = await stat(targetPath).catch(() => null);
          if (st && st.size >= maxFileBytes) {
            await rename(targetPath, `${targetPath}.1`).catch(() => {});
          }
          await appendFile(targetPath, batch, {mode: 0o600});
        } catch {
          writeErrors++;
        }
      }
    } catch {
      writeErrors++;
    } finally {
      flushing = false;
    }
  };

  const log = entry => {
    const row = {at: new Date().toISOString(), pid: process.pid, ...entry};
    if (typeof report === 'function') {
      try {
        report(row);
      } catch {
        // Ignore stderr/callback failures.
      }
    }
    if (!targetPath) return;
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
    if (targetPath && queue.length > 0 && !flushing) {
      flushPromise = drain();
    }
    await flushPromise;
  };

  const stats = () => ({path: targetPath, queued: queue.length, dropped, write_errors: writeErrors});

  return {log, flush, stats};
}

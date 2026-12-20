// Incremental UTF-8 SSE event parser and chunk serializer (ReadableStream / TransformStream safe).

export class IncrementalSSEParser {
  constructor() {
    this._decoder = new TextDecoder('utf-8', {fatal: false});
    this._lineBuf = '';
    this._dataLines = [];
  }

  _consumeLine(rawLine, outEvents) {
    const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
    if (line === '') {
      if (this._dataLines.length > 0) {
        outEvents.push(this._dataLines.join('\n'));
        this._dataLines = [];
      }
      return;
    }
    if (line.startsWith(':')) return; // SSE comment / keepalive
    if (line.startsWith('data:')) {
      let val = line.slice(5);
      if (val.startsWith(' ')) val = val.slice(1);
      this._dataLines.push(val);
    }
  }

  push(uint8Chunk) {
    const text = typeof uint8Chunk === 'string'
      ? uint8Chunk
      : this._decoder.decode(uint8Chunk, {stream: true});
    const outEvents = [];
    this._lineBuf += text;
    let nlIdx;
    while ((nlIdx = this._lineBuf.indexOf('\n')) >= 0) {
      const line = this._lineBuf.slice(0, nlIdx);
      this._lineBuf = this._lineBuf.slice(nlIdx + 1);
      this._consumeLine(line, outEvents);
    }
    return outEvents;
  }

  flush() {
    const outEvents = [];
    const rest = this._decoder.decode();
    if (rest) this._lineBuf += rest;
    if (this._lineBuf.length > 0) {
      this._consumeLine(this._lineBuf, outEvents);
      this._lineBuf = '';
    }
    if (this._dataLines.length > 0) {
      outEvents.push(this._dataLines.join('\n'));
      this._dataLines = [];
    }
    return outEvents;
  }
}

export function formatSSEChunk({id, created, model, delta, finishReason = null, usage = null}) {
  const payload = {
    id,
    object: 'chat.completion.chunk',
    created,
    model,
    choices: [{index: 0, delta, finish_reason: finishReason}],
  };
  if (usage !== null && usage !== undefined) {
    payload.usage = usage;
  }
  return `data: ${JSON.stringify(payload)}\n\n`;
}

export function formatSSEUsageOnly({id, created, model, usage}) {
  return `data: ${JSON.stringify({
    id,
    object: 'chat.completion.chunk',
    created,
    model,
    choices: [],
    usage,
  })}\n\n`;
}

// Strict incremental UTF-8 SSE line/event parser and chunk serializer.
// Tracks incomplete trailing lines/events so abnormal EOF is never misclassified as clean completion.

export class IncrementalSSEParser {
  constructor() {
    this._decoder = new TextDecoder('utf-8', {fatal: false});
    this._lineBuf = '';
    this._dataLines = [];
    this.malformedEvents = 0;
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
    if (line.startsWith(':')) return;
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

  hasPendingIncompleteData() {
    return this._lineBuf.trim().length > 0 || this._dataLines.length > 0;
  }

  flush() {
    const outEvents = [];
    const rest = this._decoder.decode();
    if (rest) this._lineBuf += rest;
    const hadUnterminatedLine = this._lineBuf.trim().length > 0;
    if (this._lineBuf.length > 0) {
      this._consumeLine(this._lineBuf, outEvents);
      this._lineBuf = '';
    }
    if (this._dataLines.length > 0) {
      outEvents.push(this._dataLines.join('\n'));
      this._dataLines = [];
    }
    return {events: outEvents, hadUnterminatedLine};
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

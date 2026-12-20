// Markdown code-span & fenced-code-block splitter so protocol examples inside
// documentation, logs, or inline backticks are NEVER mistaken for live tool calls.

export function splitMarkdownSegments(text) {
  const segments = [];
  let i = 0;
  let plainStart = 0;
  let atLineStart = true;

  const pushPlain = end => {
    if (end > plainStart) segments.push({isCode: false, text: text.slice(plainStart, end)});
  };

  while (i < text.length) {
    // 1. Check line-start fenced code block (``` or ~~~ with optional up to 3 leading spaces)
    if (atLineStart) {
      let j = i;
      let spaces = 0;
      while (j < text.length && text[j] === ' ' && spaces < 3) {
        j++;
        spaces++;
      }
      const ch = text[j];
      if (ch === '`' || ch === '~') {
        let k = j;
        while (k < text.length && text[k] === ch) k++;
        const fenceLen = k - j;
        if (fenceLen >= 3) {
          // Verify info string on opening backtick fence doesn't contain backticks (CommonMark)
          let lineEnd = text.indexOf('\n', k);
          if (lineEnd < 0) lineEnd = text.length;
          const info = text.slice(k, lineEnd);
          if (ch === '~' || !info.includes('`')) {
            pushPlain(i);
            let scan = lineEnd < text.length ? lineEnd + 1 : text.length;
            let closeEnd = text.length;
            while (scan < text.length) {
              let nl = text.indexOf('\n', scan);
              if (nl < 0) nl = text.length;
              const line = text.slice(scan, nl).replace(/\r$/, '');
              const trimmed = line.replace(/^ {0,3}/, '');
              if (trimmed.length >= fenceLen && trimmed.startsWith(ch.repeat(fenceLen)) && new RegExp(`^\\${ch}+\\s*$`).test(trimmed)) {
                closeEnd = nl < text.length ? nl + 1 : text.length;
                break;
              }
              scan = nl < text.length ? nl + 1 : text.length;
            }
            segments.push({isCode: true, text: text.slice(i, closeEnd)});
            i = closeEnd;
            plainStart = i;
            atLineStart = true;
            continue;
          }
        }
      }
    }

    // 2. Inline code span (`...` or ``...``) on non-fence backticks
    if (text[i] === '`') {
      let tickEnd = i;
      while (tickEnd < text.length && text[tickEnd] === '`') tickEnd++;
      const tickLen = tickEnd - i;
      const delim = '`'.repeat(tickLen);
      let closeIdx = -1;
      let search = tickEnd;
      while (search < text.length) {
        const hit = text.indexOf(delim, search);
        if (hit < 0) break;
        const beforeOk = hit === tickEnd || text[hit - 1] !== '`';
        const afterOk = hit + tickLen >= text.length || text[hit + tickLen] !== '`';
        if (beforeOk && afterOk) {
          closeIdx = hit + tickLen;
          break;
        }
        search = hit + 1;
      }
      if (closeIdx > 0) {
        pushPlain(i);
        segments.push({isCode: true, text: text.slice(i, closeIdx)});
        i = closeIdx;
        plainStart = i;
        atLineStart = text[i - 1] === '\n';
        continue;
      }
      i = tickEnd;
      atLineStart = false;
      continue;
    }

    atLineStart = text[i] === '\n';
    i++;
  }

  pushPlain(text.length);
  return segments;
}

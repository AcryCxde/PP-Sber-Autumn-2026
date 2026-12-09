const TABLE_SEPARATOR = /^:?-{3,}:?$/;

function inline(text) {
  const parts = text.split(/(`[^`]+`|\*\*[^*]+\*\*)/g).filter(Boolean);
  return parts.map(part => {
    if (part.startsWith('`') && part.endsWith('`')) return { text: part.slice(1, -1), code: true };
    if (part.startsWith('**') && part.endsWith('**')) return { text: part.slice(2, -2), bold: true };
    return { text: part };
  });
}

function cells(line) {
  return line.trim().replace(/^\||\|$/g, '').split('|').map(value => value.trim());
}

export function parseMarkdown(markdown) {
  if (!markdown.trim() || markdown.includes('\0')) throw new Error('invalid_source');
  const lines = markdown.split(/\r?\n/);
  const blocks = [];
  let index = 0;
  while (index < lines.length) {
    const value = lines[index].trim();
    if (!value) { index += 1; continue; }
    if (value.startsWith('```')) {
      const code = [];
      index += 1;
      while (index < lines.length && !lines[index].trim().startsWith('```')) code.push(lines[index++]);
      index += 1;
      blocks.push({ kind: 'code', text: code.join('\n') });
      continue;
    }
    if (value.startsWith('|') && index + 1 < lines.length && cells(lines[index + 1]).every(cell => TABLE_SEPARATOR.test(cell))) {
      const rows = [cells(value)];
      index += 2;
      while (index < lines.length && lines[index].trim().startsWith('|')) rows.push(cells(lines[index++]));
      blocks.push({ kind: 'table', rows });
      continue;
    }
    const heading = value.match(/^(#{1,3})\s+(.+)$/);
    if (heading) {
      blocks.push({ kind: 'heading', level: heading[1].length, content: inline(heading[2]) });
      index += 1;
      continue;
    }
    const bullet = value.match(/^[-*]\s+(.+)$/);
    const numbered = value.match(/^\d+\.\s+(.+)$/);
    if (bullet || numbered) {
      blocks.push({ kind: numbered ? 'number' : 'bullet', content: inline((bullet || numbered)[1]) });
      index += 1;
      continue;
    }
    const body = [value];
    index += 1;
    while (index < lines.length) {
      const next = lines[index].trim();
      if (!next) { index += 1; break; }
      if (/^(#{1,3})\s+/.test(next) || /^[-*]\s+/.test(next) || /^\d+\.\s+/.test(next) || next.startsWith('```')) break;
      if (next.startsWith('|') && index + 1 < lines.length && cells(lines[index + 1]).every(cell => TABLE_SEPARATOR.test(cell))) break;
      body.push(next);
      index += 1;
    }
    blocks.push({ kind: 'paragraph', content: inline(body.join(' ')) });
  }
  return blocks;
}

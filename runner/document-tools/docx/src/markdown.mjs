// Deliberate offline export subset, mirrored by backend/product_exports.py.
// Raw HTML, images and unsupported Markdown remain inert visible text.
const TABLE_SEPARATOR = /^:?-{3,}:?$/;
const HEADING = /^(#{1,6})\s+(.+)$/;
const LIST_ITEM = /^([-*+]|\d{1,9}[.)])\s+(.+)$/;
const FENCE = /^(`{3,}|~{3,})/;

function safeLink(value) {
  if (/[\s\x00-\x1f\x7f\\]/.test(value)) return false;
  try {
    const url = new URL(value);
    return /^https?:\/\//i.test(value) && Boolean(url.hostname) && !url.username && !url.password;
  } catch {
    return false;
  }
}

export function inline(text) {
  const tokens = /!?\[[^\[\]\n]+\]\([^\s()\[\]]*\)|`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*/g;
  const content = [];
  let offset = 0;
  for (const token of text.matchAll(tokens)) {
    if (token.index > offset) content.push({ text: text.slice(offset, token.index) });
    const value = token[0];
    if (value.startsWith('`')) content.push({ text: value.slice(1, -1), code: true });
    else if (value.startsWith('**')) content.push({ text: value.slice(2, -2), bold: true });
    else if (value.startsWith('*')) content.push({ text: value.slice(1, -1), italic: true });
    else if (value.startsWith('[')) {
      const split = value.indexOf('](');
      const link = value.slice(split + 2, -1);
      content.push(safeLink(link) ? { text: value.slice(1, split), link } : { text: value });
    } else content.push({ text: value });
    offset = token.index + value.length;
  }
  if (offset < text.length) content.push({ text: text.slice(offset) });
  return content;
}

function cells(line) {
  const values = line.trim().split(/(?<!\\)\|/);
  if (values[0] === '') values.shift();
  if (values.at(-1) === '') values.pop();
  return values.map(value => value.trim().replaceAll('\\|', '|'));
}

export function parseMarkdown(markdown) {
  if (!markdown.trim() || markdown.includes('\0')) throw new Error('invalid_source');
  const lines = markdown.split(/\r?\n/);
  const blocks = [];
  let index = 0;
  function tableStart(position) {
    if (position + 1 >= lines.length || !lines[position].includes('|')) return false;
    const header = cells(lines[position]);
    const separator = cells(lines[position + 1]);
    return header.length > 0 && header.length === separator.length && separator.every(cell => TABLE_SEPARATOR.test(cell));
  }
  while (index < lines.length) {
    const value = lines[index].trim();
    if (!value) { index += 1; continue; }
    const fence = value.match(FENCE);
    if (fence) {
      const closing = new RegExp(`^${fence[1][0]}{${fence[1].length},}\\s*$`);
      const code = [];
      index += 1;
      while (index < lines.length && !closing.test(lines[index].trim())) code.push(lines[index++]);
      index += 1;
      blocks.push({ kind: 'code', text: code.join('\n') });
      continue;
    }
    if (tableStart(index)) {
      const rows = [cells(value)];
      index += 2;
      while (index < lines.length && lines[index].trim() && lines[index].includes('|')) rows.push(cells(lines[index++]));
      // Preserve extra cells instead of dropping user data; pad shorter rows at render time.
      blocks.push({ kind: 'table', rows });
      continue;
    }
    const heading = value.match(HEADING);
    if (heading) {
      blocks.push({ kind: 'heading', level: heading[1].length, content: inline(heading[2]) });
      index += 1;
      continue;
    }
    const item = value.match(LIST_ITEM);
    if (item) {
      const number = /^\d/.test(item[1]);
      const previous = blocks.at(-1);
      const restart = number && (previous?.kind !== 'number' || index === 0 || !lines[index - 1].trim());
      blocks.push({ kind: number ? 'number' : 'bullet', content: inline(item[2]),
        ...(restart ? { start: Number.parseInt(item[1], 10) } : {}) });
      index += 1;
      continue;
    }
    const body = [value];
    index += 1;
    while (index < lines.length) {
      const next = lines[index].trim();
      if (!next || HEADING.test(next) || LIST_ITEM.test(next) || FENCE.test(next) || tableStart(index)) break;
      body.push(next);
      index += 1;
    }
    blocks.push({ kind: 'paragraph', content: inline(body.join(' ')) });
  }
  return blocks;
}

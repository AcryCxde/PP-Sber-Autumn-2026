import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { inflateRawSync } from 'node:zlib';

const REQUIRED = new Set(['[Content_Types].xml', 'word/document.xml', 'docProps/core.xml']);

function entries(buffer) {
  const values = new Map();
  let offset = 0;
  while (offset + 30 <= buffer.length && buffer.readUInt32LE(offset) === 0x04034b50) {
    const flags = buffer.readUInt16LE(offset + 6);
    const compression = buffer.readUInt16LE(offset + 8);
    const compressedSize = buffer.readUInt32LE(offset + 18);
    const size = buffer.readUInt32LE(offset + 22);
    const nameLength = buffer.readUInt16LE(offset + 26);
    const extraLength = buffer.readUInt16LE(offset + 28);
    if (flags & 0x08) throw new Error('unsupported_zip_descriptor');
    const nameStart = offset + 30;
    const dataStart = nameStart + nameLength + extraLength;
    const dataEnd = dataStart + compressedSize;
    if (dataEnd > buffer.length) throw new Error('truncated_zip');
    const name = buffer.subarray(nameStart, nameStart + nameLength).toString('utf8');
    const compressed = buffer.subarray(dataStart, dataEnd);
    const data = compression === 0 ? compressed : compression === 8 ? inflateRawSync(compressed) : null;
    if (data === null || data.length !== size) throw new Error('invalid_zip_member');
    values.set(name, data);
    offset = dataEnd;
  }
  return values;
}

function visibleText(xml) {
  return [...xml.matchAll(/<w:t(?:\s[^>]*)?>(.*?)<\/w:t>/gs)].map(match =>
    match[1].replace(/&#x([0-9a-f]+);|&#(\d+);|&(amp|lt|gt|quot|apos);/gi, (_, hex, decimal, named) => {
      if (hex || decimal) return String.fromCodePoint(Number.parseInt(hex || decimal, hex ? 16 : 10));
      return { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" }[named];
    })).join('');
}

export function validateDocx(data, { requiredHeadings = [], sourceSha256 = '' } = {}) {
  if (!Buffer.isBuffer(data) || data.length < 4 || data.readUInt32LE(0) !== 0x04034b50) throw new Error('not_docx');
  const found = entries(data);
  for (const name of REQUIRED) if (!found.has(name)) throw new Error('missing_docx_member');
  const xml = found.get('word/document.xml').toString('utf8');
  const visible = [...xml.matchAll(/<w:t(?:\s[^>]*)?>(.*?)<\/w:t>/gs)].map(match => match[1]).join(' ');
  if (!visible.trim()) throw new Error('empty_docx');
  const headings = [...xml.matchAll(/<w:p(?:\s[^>]*)?>.*?<\/w:p>/gs)]
    .filter(match => /<w:pStyle\s+w:val="Heading[1-6]"\s*\/>/.test(match[0]))
    .map(match => visibleText(match[0]));
  for (const heading of requiredHeadings) if (!headings.includes(heading)) throw new Error('missing_required_heading');
  if (sourceSha256 && !found.get('docProps/core.xml').toString('utf8').includes(`source-sha256=${sourceSha256}`)) throw new Error('source_digest_mismatch');
  return { sizeBytes: data.length, sha256: createHash('sha256').update(data).digest('hex'), visibleChars: visible.length };
}

export function validateRegularPaths(input, output, root = process.cwd()) {
  for (const [value, suffix] of [[input, '.md'], [output, '.docx']]) {
    if (!value || path.isAbsolute(value) || value.includes('\\') || value.split('/').includes('..') || !value.endsWith(suffix)) throw new Error('unsafe_path');
    const resolved = path.resolve(root, value);
    if (!resolved.startsWith(path.resolve(root) + path.sep)) throw new Error('unsafe_path');
  }
  const source = fs.lstatSync(path.resolve(root, input));
  if (!source.isFile() || source.isSymbolicLink()) throw new Error('unsafe_source');
}

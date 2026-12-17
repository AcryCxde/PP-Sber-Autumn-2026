#!/usr/bin/env node
import fs from 'node:fs';
import path from 'node:path';
import { createHash, randomUUID } from 'node:crypto';
import { renderDocx } from './render.mjs';
import { validateDocx, validateRegularPaths } from './validate.mjs';

const GENERATOR = 'coreteams-docx-node-v1';
const MAX_SOURCE = Number(process.env.CTRUNNER_DOCX_MAX_SOURCE_BYTES || 2 * 1024 * 1024);
const MAX_OUTPUT = Number(process.env.CTRUNNER_DOCX_MAX_OUTPUT_BYTES || 20 * 1024 * 1024);

function parse(argv) {
  if (!['build', 'validate'].includes(argv[0])) throw new Error('usage');
  const command = argv[0];
  const values = {};
  for (let index = 1; index < argv.length; index += 2) {
    if (!argv[index]?.startsWith('--') || argv[index + 1] === undefined) throw new Error('usage');
    values[argv[index].slice(2)] = argv[index + 1];
  }
  if (Object.keys(values).some(key => !['input', 'output', 'title'].includes(key)) || !values.input || !values.output) throw new Error('usage');
  return { command, ...values };
}

function fail(code) {
  process.stderr.write(`${code}\n`);
  process.exitCode = code === 'usage' ? 64 : 1;
}

try {
  const args = parse(process.argv.slice(2));
  validateRegularPaths(args.input, args.output);
  const sourcePath = path.resolve(args.input);
  const outputPath = path.resolve(args.output);
  const source = fs.readFileSync(sourcePath);
  if (!source.length || source.length > MAX_SOURCE || source.includes(0)) throw new Error('invalid_source');
  const sourceSha256 = createHash('sha256').update(source).digest('hex');
  const markdown = new TextDecoder('utf-8', { fatal: true }).decode(source);
  if (args.command === 'validate') {
    const existing = fs.readFileSync(outputPath);
    const result = validateDocx(existing, { sourceSha256 });
    process.stdout.write(`${JSON.stringify({ generator: GENERATOR, sourceSha256, ...result })}\n`);
    process.exit(0);
  }
  const data = await renderDocx(markdown, { title: args.title, generator: GENERATOR, sourceSha256 });
  if (!data.length || data.length > MAX_OUTPUT) throw new Error('invalid_output_size');
  const result = validateDocx(data, { sourceSha256 });
  fs.mkdirSync(path.dirname(outputPath), { recursive: true });
  const temporary = path.join(path.dirname(outputPath), `.${path.basename(outputPath)}.${randomUUID()}.tmp`);
  try {
    const descriptor = fs.openSync(temporary, 'wx', 0o600);
    try {
      fs.writeFileSync(descriptor, data);
      fs.fsyncSync(descriptor);
    } finally {
      fs.closeSync(descriptor);
    }
    fs.renameSync(temporary, outputPath);
  } finally {
    try { fs.rmSync(temporary, { force: true }); } catch { /* best effort cleanup */ }
  }
  process.stdout.write(`${JSON.stringify({ generator: GENERATOR, sourceSha256, ...result })}\n`);
} catch (error) {
  fail(error instanceof Error && /^[a-z_]+$/.test(error.message) ? error.message : 'docx_generation_failed');
}

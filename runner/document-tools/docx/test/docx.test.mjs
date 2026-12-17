import assert from 'node:assert/strict';
import { test } from 'node:test';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { renderDocx } from '../src/render.mjs';
import { validateDocx } from '../src/validate.mjs';

const markdown = `# Итог

## Что уже решено
Русский текст.

## Основания и допущения
- Факт
- Гипотеза

| Поле | Значение |
|---|---|
| Формат | DOCX |
`;

test('renders and validates a Russian DOCX with required blocks', async () => {
  const data = await renderDocx(markdown, { title: 'Итог' });
  const result = validateDocx(data, { requiredHeadings: ['Что уже решено', 'Основания и допущения'] });
  assert(data.subarray(0, 2).equals(Buffer.from('PK')));
  assert.equal(result.sizeBytes, data.length);
  assert.equal(result.sha256.length, 64);
  assert(result.visibleChars > 40);
});

for (const failSync of [false, true]) {
  test(`CLI uses one writable descriptor and cleans up (sync failure: ${failSync})`, () => {
    const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'ctrunner-docx-test-'));
    try {
      fs.writeFileSync(path.join(directory, 'source.md'), markdown);
      const output = path.join(directory, 'result.docx');
      fs.writeFileSync(output, 'previous output');
      const guard = `
        import assert from 'node:assert/strict';
        import fs from 'node:fs';
        const original = { ...fs };
        const handles = new Map();
        let written, synced, closed;
        fs.openSync = (file, flags, mode) => {
          const fd = original.openSync(file, flags, mode);
          if (typeof file === 'string' && file.endsWith('.tmp')) {
            handles.set(fd, { flags, mode });
          }
          return fd;
        };
        fs.writeFileSync = (file, data, options) => {
          if (typeof file === 'number' && handles.has(file)) written = file;
          return original.writeFileSync(file, data, options);
        };
        fs.fsyncSync = fd => {
          const handle = handles.get(fd);
          if (handle?.flags !== 'wx') throw new Error('sync_requires_writable_descriptor');
          assert.equal(handle.mode, 0o600);
          assert.equal(fd, written);
          if (${failSync}) throw new Error('injected_sync_failure');
          original.fsyncSync(fd);
          synced = fd;
        };
        fs.closeSync = fd => {
          original.closeSync(fd);
          if (handles.has(fd)) {
            closed = fd;
            handles.delete(fd);
          }
        };
        fs.renameSync = (source, destination) => {
          assert.equal(written, synced);
          assert.equal(synced, closed);
          assert.equal(handles.size, 0);
          return original.renameSync(source, destination);
        };
        process.on('exit', () => assert.equal(handles.size, 0));
      `;
      const cli = fileURLToPath(new URL('../src/cli.mjs', import.meta.url));
      const child = spawnSync(process.execPath, [
        '--import', `data:text/javascript,${encodeURIComponent(guard)}`, cli,
        'build', '--input', 'source.md', '--output', 'result.docx', '--title', 'Итог',
      ], { cwd: directory, encoding: 'utf8' });
      assert.ifError(child.error);
      assert.equal(child.status, failSync ? 1 : 0, child.stderr);
      assert.deepEqual(fs.readdirSync(directory).sort(), ['result.docx', 'source.md']);
      if (failSync) {
        assert.equal(child.stderr.trim(), 'injected_sync_failure');
        assert.equal(child.stdout, '');
        assert.equal(fs.readFileSync(output, 'utf8'), 'previous output');
      } else {
        assert.equal(child.stderr, '');
        const data = fs.readFileSync(output);
        const sourceSha256 = createHash('sha256').update(markdown).digest('hex');
        const result = validateDocx(data, { sourceSha256, requiredHeadings: ['Что уже решено'] });
        assert.deepEqual(JSON.parse(child.stdout), {
          generator: 'coreteams-docx-node-v1', sourceSha256, ...result,
        });
        if (process.platform !== 'win32') assert.equal(fs.statSync(output).mode & 0o777, 0o600);
      }
    } finally {
      fs.rmSync(directory, { recursive: true, force: true });
    }
  });
}

test('rejects invalid package and missing headings', async () => {
  assert.throws(() => validateDocx(Buffer.from('not-docx')), /not_docx/);
  const data = await renderDocx('# Итог\nТекст');
  assert.throws(() => validateDocx(data, { requiredHeadings: ['Нет такого блока'] }), /missing_required_heading/);
});

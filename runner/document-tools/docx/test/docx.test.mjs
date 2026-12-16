import assert from 'node:assert/strict';
import { test } from 'node:test';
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

test('rejects invalid package and missing headings', async () => {
  assert.throws(() => validateDocx(Buffer.from('not-docx')), /not_docx/);
  const data = await renderDocx('# Итог\nТекст');
  assert.throws(() => validateDocx(data, { requiredHeadings: ['Нет такого блока'] }), /missing_required_heading/);
});

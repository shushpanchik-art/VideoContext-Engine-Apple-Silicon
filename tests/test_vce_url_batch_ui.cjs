'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '..', 'videocontext_web_ui.html'), 'utf8');
const match = html.match(/  function normalizeVideoUrl\(raw\) \{[\s\S]*?(?=\n  choose\.addEventListener)/);
assert.ok(match, 'URL batch handlers must be present');
function add(value) {
  const alerts = [];
  const context = {URL, queue: [], nextId: 1, urlInput: {value},
    refresh() {}, makeRow() {}, setState() {}, setAlert(message) {alerts.push(message);}};
  vm.runInNewContext(match[0] + '\naddUrls();', context);
  return {alert: alerts.at(-1), count: context.queue.length};
}
assert.deepEqual(add('https://example.com/video\ninvalid\nhttps://example.com/video'), {
  alert: 'Добавлено ссылок в очередь: 1. Пропущено: неверных ссылок 1, повторов 1.', count: 1,
});
assert.deepEqual(add('https://example.com/video'), {
  alert: 'Добавлено ссылок в очередь: 1', count: 1,
});
assert.deepEqual(add('invalid\ninvalid'), {
  alert: 'Пропущено: неверных ссылок 2.', count: 0,
});
assert.deepEqual(add('  \n'), {alert: 'Вставьте хотя бы одну ссылку.', count: 0});

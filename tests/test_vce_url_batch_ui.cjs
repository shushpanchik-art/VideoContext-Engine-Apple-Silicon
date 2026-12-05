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

const load = html.match(/      xhr\.onload = \(\) => \{\n[\s\S]*?(?=\n      xhr\.onerror)/);
assert.ok(load, 'analysis response handler must be present');
function complete(data, cfg, status = 200) {
  const calls = [], entry = {caption: {}, links: {appendChild() {}}};
  const ctxt = {cfg, entry, xhr: {status, responseText: JSON.stringify(data)},
    stopProgressPolling() {}, stopRequested: false, resolve() {},
    setState(_entry, ...args) {calls.push(args);}, document: {createElement() {return {};}}};
  vm.runInNewContext(load[0] + '\n xhr.onload();', ctxt);
  return calls.at(-1);
}
const both = {generate_txt: true, generate_json: true};
const txt = {txt_filename: 'synthetic.txt', txt_download_id: 'a'};
const json = {json_filename: 'synthetic.json', json_download_id: 'b'};
assert.match(complete({...txt, ...json}, both)[1], /Сохранено: TXT, JSON/);
assert.match(complete(txt, both)[1], /Не получено: JSON/);
assert.match(complete({text_llm: {status: 'failed'}}, both)[1], /постобработка не выполнена/);
assert.match(complete({...txt, meta: {timings: {text_llm: {status: 'failed'}}}}, both)[1], /постобработка не выполнена/);
assert.match(complete({meta: {}}, {generate_txt: false, generate_json: false})[1], /Сохранение файлов отключено/);
assert.equal(complete(null, both)[0], 'error');
assert.equal(complete({detail: 'synthetic'}, both, 400)[0], 'error');

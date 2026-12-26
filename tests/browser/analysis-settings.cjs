'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync(process.argv[2] || 'videocontext_web_ui.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const source = script.replace(
  '  loadSettings();\n})();',
  '  loadSettings();\n  globalThis.ui = {readSettings, processOne, queue, refresh};\n})();',
);
assert.notEqual(source, script);

const nodes = new Map();
const saves = [];
const forms = [];
let settingsResponse;
let analysisResponse;
const response = data => ({ok: true, json: async () => data});
const fetch = (url, options) => {
  if (url === '/api/v1/ui-settings') {
    if (options?.method === 'POST') {
      saves.push(JSON.parse(options.body));
      return Promise.resolve(response({ok: true}));
    }
    return new Promise(resolve => { settingsResponse = resolve; });
  }
  assert.ok(url.startsWith('/api/v1/progress/'), url);
  return Promise.resolve(response({phase: 'waiting'}));
};

function element() {
  return {
    value: '', checked: false, disabled: false, style: {},
    listeners: {},
    classList: {add() {}, remove() {}},
    appendChild() {},
    setAttribute() {},
    addEventListener(name, listener) { this.listeners[name] = listener; },
    replaceChildren(...children) { this.value = children[0]?.value || ''; },
  };
}

function getElementById(id) {
  if (!nodes.has(id)) nodes.set(id, element());
  return nodes.get(id);
}

const languages = ['ru', 'en', 'pt'].map(value => ({
  ...element(), value, parentElement: {textContent: value, querySelector: () => null},
}));

const context = {
  document: {getElementById, createElement: element, querySelectorAll: () => languages},
  XMLHttpRequest: class {
    upload = {};
    open() {}
    send(form) {
      forms.push(form.fields);
      queueMicrotask(() => {
        this.status = 200;
        this.responseText = JSON.stringify(analysisResponse);
        this.onload();
      });
    }
  },
  FormData: class {
    fields = {};
    append(key, value) { this.fields[key] = value; }
  },
  fetch,
  setInterval() { return 1; },
  clearInterval() {},
};

vm.runInNewContext(source, context);

const entry = () => ({
  id: 'fixture', state: 'queued', url: 'https://example.invalid/recording',
  statusEl: element(), fill: element(), caption: element(), track: element(), links: element(),
});

(async () => {
  const save = getElementById('save-settings');
  const start = getElementById('start');
  context.ui.queue.push(entry());
  context.ui.refresh();
  assert.equal(save.disabled, true);
  assert.equal(start.disabled, true);
  await save.listeners.click();
  await start.listeners.click();
  assert.equal(saves.length, 0);
  assert.equal(forms.length, 0);
  settingsResponse({ok: false, status: 503, json: async () => ({detail: 'temporary failure'})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(save.disabled, true);
  assert.equal(start.disabled, true);
  const reload = getElementById('reload-settings');
  assert.equal(reload.disabled, false);
  const retry = reload.listeners.click();

  settingsResponse(response({
    recognition_languages: ['en', 'ru', 'pt'],
    text_llm_max_tokens: 4096,
    analysis_mode: 'full',
    generate_txt: true,
    generate_json: true,
    enable_apple_ocr: true,
    retired_ocr_notice: "Дополнительный OCR удалён.",
  }));
  await retry;
  assert.equal(save.disabled, false);
  assert.equal(start.disabled, false);
  assert.equal(getElementById('cfg-report-language').value, 'en');
  await save.listeners.click();
  assert.deepEqual(saves[0].recognition_languages, ['en', 'ru', 'pt']);
  assert.equal(saves[0].text_llm_max_tokens, 4096);

  const reportLanguage = getElementById('cfg-report-language');
  reportLanguage.value = 'pt';
  reportLanguage.listeners.change();
  assert.deepEqual(Array.from(context.ui.readSettings().recognition_languages), ['pt', 'en', 'ru']);
  languages[1].checked = false;
  languages[1].listeners.change();
  languages[1].checked = true;
  languages[1].listeners.change();
  assert.deepEqual(Array.from(context.ui.readSettings().recognition_languages), ['pt', 'ru', 'en']);

  const output = {text_llm: {status: 'success'}, txt_filename: 'report.txt', txt_download_id: 'txt',
    json_filename: 'report.json', json_download_id: 'json'};
  for (const [mode, params, appleOcr, state, message] of [
    ['full', {analysis_mode: 'audio_only_fallback', run_vlm: false}, {enabled: true, inference_time: 0.2}, 'partial', /только аудио/],
    ['full', {analysis_mode: 'full', run_vlm: false}, {enabled: true, inference_time: 0.2}, 'partial', /визуальный анализ/],
    ['full', {analysis_mode: 'full', run_vlm: true, audio_auto_skipped: true}, {enabled: true, inference_time: 0.2}, 'partial', /аудиораспознавание/],
    ['full', {analysis_mode: 'full', run_vlm: true}, {enabled: true, inference_time: 0}, 'partial', /Не получено: JSON/],
    ['ocr_only', {analysis_mode: 'ocr_only', run_vlm: false, audio_auto_skipped: true}, {enabled: true, inference_time: 0.2}, 'done', /Анализ завершён/],
    ['full', {analysis_mode: 'full', run_vlm: true}, {enabled: true, inference_time: 0.2}, 'done', /Анализ завершён/],
  ]) {
    getElementById('cfg-analysis-mode').value = mode;
    analysisResponse = {...output, ...(appleOcr.inference_time === 0 ? {json_filename: null, json_download_id: null} : {}), meta: {params, timings: {apple_ocr: appleOcr}}};
    const row = entry();
    await context.ui.processOne(row);
    assert.equal(row.state, state);
    assert.match(row.statusEl.textContent, message);
    assert.deepEqual(JSON.parse(forms.at(-1).recognition_languages_json), ['pt', 'ru', 'en']);
  }
  console.log('PASS: load gate, language roundtrip and new selection, four partial and two completed results');
})().catch(error => { console.error(error); process.exitCode = 1; });

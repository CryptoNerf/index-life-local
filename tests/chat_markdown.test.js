// The chat renders the assistant's Markdown through the bundled marked.
//
// marked 13+ hands a renderer one token object instead of (href, title,
// text). The bundled build is v17 and the chat's overrides were written for
// the old form, so a link in a reply read "undefined" and any raw HTML read
// "[object Object]". This drives the real chat.js against the real bundle.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const STATIC = path.join(__dirname, '..', 'app', 'modules', 'assistant', 'static', 'js');
const MARKED = fs.readFileSync(path.join(STATIC, 'marked.umd.js'), 'utf8');
const CHAT = fs.readFileSync(path.join(STATIC, 'chat.js'), 'utf8');

const IDS = ['chat-input', 'chat-send-btn', 'chat-status', 'chat-thinking-toggle',
  'context-bar-fill', 'context-bar-label', 'btn-compress', 'btn-clear-chat',
  'btn-sync', 'btn-reindex', 'btn-reset-profile'];

// Render one stored assistant message the way the page does on load.
function render(markdown) {
  const dom = new JSDOM('<!doctype html><body><div id="chat-messages">'
    + '<div class="chat-bubble-assistant"></div></div>'
    + IDS.map((id) => (id === 'chat-input'
      ? `<textarea id="${id}"></textarea>` : `<button id="${id}"></button>`)).join('')
    + '</body>', { runScripts: 'outside-only', url: 'http://127.0.0.1:5001/assistant/' });
  const { window } = dom;
  window.fetch = () => new Promise(() => {});      // never resolves: no network
  window.setInterval = () => 0;
  const bubble = window.document.querySelector('.chat-bubble-assistant');
  bubble.textContent = markdown;
  window.eval(MARKED);
  window.eval(CHAT);
  return bubble;
}

test('a link in a reply keeps its text and its address', () => {
  const bubble = render('Посмотри [эту статью](https://example.com/a?b=1).');
  const link = bubble.querySelector('a');
  assert.ok(link, bubble.innerHTML);
  assert.equal(link.textContent, 'эту статью');
  assert.equal(link.getAttribute('href'), 'https://example.com/a?b=1');
  assert.equal(link.getAttribute('target'), '_blank');
  assert.ok(!bubble.textContent.includes('undefined'), bubble.innerHTML);
});

test('formatting inside a link survives', () => {
  const bubble = render('[**важно**](https://example.com)');
  assert.equal(bubble.querySelector('a strong').textContent, 'важно');
});

test('raw HTML is shown as text, not run and not "[object Object]"', () => {
  const bubble = render('Так: <img src=x onerror="alert(1)"> и <b>жирный</b>');
  assert.equal(bubble.querySelector('img'), null);
  assert.equal(bubble.querySelector('b'), null);
  assert.ok(!bubble.textContent.includes('[object Object]'), bubble.innerHTML);
  assert.ok(bubble.textContent.includes('<b>жирный</b>'), bubble.innerHTML);
});

test('a javascript: link is dropped, its text kept', () => {
  const bubble = render('[нажми](javascript:alert(1))');
  assert.equal(bubble.querySelector('a'), null);
  assert.ok(bubble.textContent.includes('нажми'), bubble.innerHTML);
});

test('an image keeps a safe address and its alt text', () => {
  const bubble = render('![кот](https://example.com/cat.png)');
  const img = bubble.querySelector('img');
  assert.ok(img, bubble.innerHTML);
  assert.equal(img.getAttribute('src'), 'https://example.com/cat.png');
  assert.equal(img.getAttribute('alt'), 'кот');
});

test('ordinary Markdown still renders', () => {
  const bubble = render('**Жирный** и список:\n\n- раз\n- два');
  assert.equal(bubble.querySelector('strong').textContent, 'Жирный');
  assert.equal(bubble.querySelectorAll('li').length, 2);
});

"""The day editor in a real browser: quoting, spacing, and what gets saved.

Quoting used to take whole paragraphs. A note written line by line is one
paragraph with line breaks, so selecting one line and pressing the quote
button quoted the whole note; a fragment of a sentence quoted the whole
paragraph. These tests select text the way a user does and check the
Markdown that would be saved.

Opt-in, since they need Chrome: INDEXLIFE_BROWSER_TESTS=1 pytest tests/browser
"""
import json
import os
import time

import pytest

from ._cdp import chrome_path
from .test_customization_previews import browser, demo  # noqa: F401 (fixtures)

pytestmark = pytest.mark.skipif(
    not (os.environ.get('INDEXLIFE_BROWSER_TESTS') and chrome_path()),
    reason='browser tests are opt-in (INDEXLIFE_BROWSER_TESTS=1) and need Chrome')

DAY = '2026-09-26'


class Editor:
    def __init__(self, browser, base):
        self.b = browser
        self.b.goto(f'{base}/day/{DAY}', settle=1.0)
        self.b.js('localStorage.clear(); true')

    def load(self, markdown):
        self.b.js(f'tiptapEditor.commands.setContent({json.dumps(markdown)}); true')
        time.sleep(0.6)   # a separate undo step from what follows

    def markdown(self):
        return self.b.js('tiptapEditor.storage.markdown.getMarkdown()')

    def select(self, text, start_offset=0, end_offset=None):
        """Select `text` (or a cursor at `start_offset` into it if end_offset == start_offset)."""
        return self.b.js(f"""(() => {{
          const want = {json.dumps(text)}; let at = null;
          tiptapEditor.state.doc.descendants((n, pos) => {{
            if (at === null && n.isText && n.text.includes(want)) at = pos + n.text.indexOf(want); }});
          if (at === null) throw new Error('not found: ' + want);
          const end = {json.dumps(end_offset)};
          tiptapEditor.commands.setTextSelection({{from: at + {start_offset},
                                                   to: at + (end === null ? want.length : end)}});
          return true; }})()""")

    def quote(self):
        self.b.js("document.querySelector('[data-format=quote]').click(); true")
        return self.markdown()


@pytest.fixture
def editor(demo, browser):  # noqa: F811
    return Editor(browser, demo())


LINES = 'Первая строка\nВторая строка\nТретья строка'


def test_one_line_of_a_line_by_line_note(editor):
    editor.load(LINES)
    editor.select('Вторая строка')
    assert editor.quote() == 'Первая строка\n\n> Вторая строка\n\nТретья строка'


def test_the_cursor_alone_quotes_its_line(editor):
    editor.load(LINES)
    editor.select('Вторая строка', 3, 3)
    assert editor.quote() == 'Первая строка\n\n> Вторая строка\n\nТретья строка'


def test_a_fragment_of_a_sentence_is_quoted_as_selected(editor):
    editor.load('Утром было тихо. Потом позвонила мама и сказала важное.\n\nВечером гулял.')
    editor.select('Потом позвонила мама и сказала важное.')
    assert editor.quote() == ('Утром было тихо.\n\n> Потом позвонила мама и сказала важное.'
                              '\n\nВечером гулял.')


def test_a_whole_paragraph_and_a_selection_over_a_line_break(editor):
    editor.load('Один.\n\nДва целиком.\n\nТри.')
    editor.select('Два целиком.')
    assert editor.quote() == 'Один.\n\n> Два целиком.\n\nТри.'
    # Starting at the end of the line above, across the break.
    editor.load(LINES)
    editor.b.js("""(() => { let a = null, z = null;
      tiptapEditor.state.doc.descendants((n, p) => { if (!n.isText) return;
        if (n.text === 'Первая строка') a = p + n.text.length;
        if (n.text === 'Вторая строка') z = p + n.text.length; });
      tiptapEditor.commands.setTextSelection({from: a, to: z}); return true; })()""")
    assert editor.quote() == 'Первая строка\n\n> Вторая строка\n\nТретья строка'


def test_the_keyboard_shortcut_quotes_the_same_way(editor):
    editor.load(LINES)
    editor.select('Вторая строка')
    editor.b.js("""(() => { tiptapEditor.view.someProp('handleKeyDown', f => f(tiptapEditor.view,
      new KeyboardEvent('keydown', {code: 'KeyB', key: 'B', ctrlKey: true, shiftKey: true})));
      return true; })()""")
    assert editor.markdown() == 'Первая строка\n\n> Вторая строка\n\nТретья строка'


def test_unquoting_one_line_leaves_the_rest_quoted(editor):
    editor.load('> Строка А\n> Строка Б\n> Строка В')
    editor.select('Строка Б')
    assert editor.quote() == '> Строка А\n\nСтрока Б\n\n> Строка В'


def test_a_list_is_quoted_whole(editor):
    editor.load('- пункт один\n- пункт два')
    editor.select('пункт два')
    assert editor.quote() == '> - пункт один\n> - пункт два'


def test_undo_takes_back_the_quote_only(editor):
    editor.load(LINES)
    editor.select('Вторая строка')
    editor.quote()
    editor.b.js('tiptapEditor.commands.undo(); true')
    assert editor.markdown().replace('\\\n', '\n') == LINES


def test_what_is_saved_reads_back_the_same(editor):
    rich = ('# Заголовок\n\nАбзац один.\nСтрока два.\n\n> Цитата\n> вторая строка\n\n'
            'После цитаты.\n\n- пункт\n- пункт\n\n1. раз\n2. два\n\n---\n\n## Ещё\n\nТекст.')
    editor.load(rich)
    first = editor.markdown()
    editor.load(first)
    assert editor.markdown() == first


def test_spacing_rhythm(editor):
    editor.load('# Заголовок\n\nАбзац.\nСтрока того же абзаца.\n\nНовый абзац.\n\n'
                '> Цитата\n\n- а\n- б\n\n1. в\n2. г\n\n## Подзаголовок\n\nТекст.')
    m = json.loads(editor.b.js("""(() => {
      const pm = document.querySelector('.ProseMirror');
      const box = (el) => el.getBoundingClientRect();
      const ps = pm.querySelectorAll(':scope > p');
      const lh = parseFloat(getComputedStyle(ps[0]).lineHeight);
      const q = pm.querySelector('blockquote'), qp = q.querySelector('p');
      const lists = pm.querySelectorAll(':scope > ul, :scope > ol');
      const h2 = pm.querySelector('h2');
      return JSON.stringify({
        lineHeight: lh,
        paraGap: box(ps[1]).top - box(ps[0]).bottom,
        quoteInnerTop: box(qp).top - box(q).top,
        quoteInnerBottom: box(q).bottom - box(qp).bottom,
        listGap: box(lists[1]).top - box(lists[0]).bottom,
        h2Above: box(h2).top - box(h2.previousElementSibling).bottom,
        h2Below: box(h2.nextElementSibling).top - box(h2).bottom,
      }); })()"""))
    # A new paragraph is visibly more than a line break, and no gulf.
    assert 0.35 * m['lineHeight'] <= m['paraGap'] <= 0.8 * m['lineHeight'], m
    # The quote's padding is its only inner space, the same top and bottom.
    assert abs(m['quoteInnerTop'] - m['quoteInnerBottom']) < 1 and m['quoteInnerTop'] < 12, m
    # Two lists in a row are two lists.
    assert m['listGap'] >= m['paraGap'] - 1, m
    # A heading sits with its text.
    assert m['h2Below'] < m['h2Above'] / 2, m


def test_the_box_grows_and_the_toolbar_stays_in_reach(editor):
    editor.load('\n\n'.join(f'Абзац номер {i}, довольно длинный, чтобы занять строку.'
                            for i in range(40)))
    inner = json.loads(editor.b.js("""JSON.stringify((() => {
      const ed = document.querySelector('.tiptap-editor');
      return [ed.scrollHeight, ed.clientHeight]; })())"""))
    assert inner[0] <= inner[1] + 1, 'the note scrolls inside its own box'
    editor.b.js("window.scrollTo(0, document.body.scrollHeight / 2); true")
    time.sleep(0.2)
    # The label and the buttons stay at the top together, and the note
    # scrolls under them, not over them.
    m = json.loads(editor.b.js("""JSON.stringify((() => {
      const r = s => document.querySelector(s).getBoundingClientRect();
      const label = r('.comment-label'), bar = r('.formatting-toolbar');
      const under = document.elementFromPoint(label.left + label.width / 2,
                                              label.top + label.height / 2);
      return {head: r('.note-head').top, label: label.top, labelBottom: label.bottom,
              bar: bar.top, covered: !under.closest('.note-head')}; })())"""))
    assert -1 <= m['head'] <= 1, m
    assert 0 <= m['label'] < m['labelBottom'] <= m['bar'] < 120, m
    assert not m['covered'], m


def test_the_pinned_label_shows_the_page_background(demo, browser):  # noqa: F811
    """With a picture or gradient behind the page, the pinned label sits on
    that same background (not on a white band), and the note still does
    not show through it."""
    import io
    from PIL import Image
    ed = Editor(browser, demo({'bg-type': 'gradient', 'bg-gradient-from': '#ff0000',
                               'bg-gradient-to': '#0000ff', 'bg-gradient-angle': '180deg'}))
    ed.load('\n\n'.join(f'Абзац номер {i}, довольно длинный, чтобы занять строку.'
                         for i in range(40)))
    ed.b.js("window.scrollTo(0, document.body.scrollHeight / 2); true")
    time.sleep(0.3)
    box = json.loads(ed.b.js("""JSON.stringify((() => {
      const h = document.querySelector('.note-head').getBoundingClientRect();
      const l = document.querySelector('.comment-label').getBoundingClientRect();
      return {left: h.left, right: h.right, y: (l.top + l.bottom) / 2}; })())"""))
    path = os.path.join(os.environ.get('TMPDIR', '/tmp'), f'pinned-label-{os.getpid()}.png')
    ed.b.shot(path)
    with open(path, 'rb') as f:
        img = Image.open(io.BytesIO(f.read())).convert('RGB')
    os.remove(path)
    y = int(box['y'])
    inside = img.getpixel((int(box['left']) + 6, y))       # in the head, left of the text
    outside = img.getpixel((int(box['left']) - 6, y))      # the page next to it
    assert inside != (255, 255, 255), inside
    assert all(abs(a - b) <= 6 for a, b in zip(inside, outside)), (inside, outside)


def _caret_y(editor):
    """Where the caret is, as a share of the window height (0 top, 1 bottom)."""
    return editor.b.js("""(() => { const v = tiptapEditor.view;
      return v.coordsAtPos(v.state.selection.head).bottom / window.innerHeight; })()""")


def _type(editor, text):
    for ch in text:
        if ch == '\n':
            for kind in ('keyDown', 'keyUp'):
                editor.b.cmd('Input.dispatchKeyEvent', type=kind, key='Enter', code='Enter',
                             windowsVirtualKeyCode=13, **({'text': '\r'} if kind == 'keyDown' else {}))
        else:
            editor.b.cmd('Input.insertText', text=ch)
    time.sleep(0.3)


def test_a_long_note_is_written_in_the_middle_of_the_window(editor):
    """Typing at the end of a long note keeps the caret near the middle of
    the window, not on its bottom edge, down to the very last line."""
    editor.load('\n\n'.join(f'Абзац номер {i}, довольно длинный, чтобы занять строку.'
                            for i in range(40)))
    editor.b.js("tiptapEditor.commands.focus('end'); true")
    _type(editor, '\nи так злюсь')
    assert 0.4 <= _caret_y(editor) <= 0.65, _caret_y(editor)
    _type(editor, '\nещё строка\nи ещё одна\nи последняя')
    assert 0.4 <= _caret_y(editor) <= 0.65, _caret_y(editor)


def test_a_click_does_not_scroll_and_a_short_note_stays_put(editor):
    editor.load('Короткая заметка.')
    editor.b.js("window.scrollTo(0, 0); tiptapEditor.commands.focus('end'); true")
    _type(editor, ' Ещё слово.')
    assert editor.b.js('window.scrollY') == 0
    editor.load('\n\n'.join(f'Абзац {i}.' for i in range(60)))
    editor.b.js("window.scrollTo(0, 0); true")
    rect = json.loads(editor.b.js("""JSON.stringify((() => {
      const r = document.querySelector('.ProseMirror p:nth-child(20)').getBoundingClientRect();
      return [r.left + 5, r.top + r.height / 2]; })())"""))
    for kind in ('mousePressed', 'mouseReleased'):
        editor.b.cmd('Input.dispatchMouseEvent', type=kind, x=rect[0], y=rect[1],
                     button='left', clickCount=1)
    time.sleep(0.3)
    assert editor.b.js('window.scrollY') == 0


def _day_with_a_note(browser, base):
    """An Editor on a day that already has an entry, so Kill a note is there."""
    for day in range(25, 10, -1):
        browser.goto(f'{base}/day/2026-09-{day:02d}', settle=1.0)
        if browser.js("!!document.querySelector('.delete-row')"):
            browser.js('localStorage.clear(); true')
            ed = Editor.__new__(Editor)
            ed.b = browser
            return ed
    raise AssertionError('no day with a note in the demo diary')


def _kill_a_note(editor):
    return json.loads(editor.b.js("""JSON.stringify((() => {
      const r = document.querySelector('.delete-row').getBoundingClientRect();
      return {bottom: r.bottom + window.scrollY,
              pageEnd: document.documentElement.scrollHeight,
              onScreen: r.bottom - window.scrollY <= window.innerHeight,
              viewBottom: r.bottom}; })())"""))


def test_kill_a_note_stays_at_the_end_of_the_page(demo, browser):  # noqa: F811
    """The room that lets the last line reach the middle goes above Kill a
    note, not under it: the button ends the page, as before."""
    ed = _day_with_a_note(browser, demo())
    ed.load('\n\n'.join(f'Абзац номер {i}, довольно длинный, чтобы занять строку.'
                         for i in range(40)))
    ed.b.js("tiptapEditor.commands.focus('end'); true")
    _type(ed, '\nи так злюсь')
    assert 0.4 <= _caret_y(ed) <= 0.65, _caret_y(ed)
    k = _kill_a_note(ed)
    assert k['pageEnd'] - k['bottom'] <= 80, k     # its own bottom margin, no blank screen


def test_a_short_note_moves_nothing_when_you_start_typing(demo, browser):  # noqa: F811
    ed = _day_with_a_note(browser, demo())
    ed.b.js("window.scrollTo(0, 0); true")
    before = _kill_a_note(ed)
    ed.b.js("tiptapEditor.commands.focus('end'); true")
    _type(ed, ' Ещё слово.')
    after = _kill_a_note(ed)
    assert ed.b.js('window.scrollY') == 0
    assert abs(after['viewBottom'] - before['viewBottom']) <= 1, (before, after)


def test_typed_quotes_are_russian(editor):
    editor.load('')
    editor.b.js("""(() => { tiptapEditor.commands.focus();
      for (const ch of '"привет"') tiptapEditor.view.someProp('handleTextInput',
        f => f(tiptapEditor.view, tiptapEditor.state.selection.from,
               tiptapEditor.state.selection.to, ch)) || tiptapEditor.commands.insertContent(ch);
      return true; })()""")
    assert editor.markdown() == '«привет»'


# ── headings and lists, the same way as quotes ────────────────

def _click(editor, fmt):
    editor.b.js(f"document.querySelector('[data-format={fmt}]').click(); true")
    return editor.markdown()


def test_a_heading_takes_one_line_not_the_whole_note(editor):
    editor.load(LINES)
    editor.select('Вторая строка')
    assert _click(editor, 'h2') == 'Первая строка\n\n## Вторая строка\n\nТретья строка'
    editor.load(LINES)
    editor.select('Вторая строка', 2, 2)       # just the cursor
    assert _click(editor, 'h3') == 'Первая строка\n\n### Вторая строка\n\nТретья строка'
    editor.load('## Заголовок')
    editor.select('Заголовок')
    assert _click(editor, 'h2') == 'Заголовок'


def test_a_list_gets_one_item_per_selected_line(editor):
    editor.load(LINES)
    editor.select('Вторая строка')
    assert _click(editor, 'list') == 'Первая строка\n\n- Вторая строка\n\nТретья строка'
    editor.load(LINES)
    editor.b.js("""(() => { let a = null, z = null;
      tiptapEditor.state.doc.descendants((n, p) => { if (!n.isText) return;
        if (n.text === 'Первая строка') a = p;
        if (n.text === 'Третья строка') z = p + n.text.length; });
      tiptapEditor.commands.setTextSelection({from: a, to: z}); return true; })()""")
    assert _click(editor, 'numbered') == '1. Первая строка\n2. Вторая строка\n3. Третья строка'

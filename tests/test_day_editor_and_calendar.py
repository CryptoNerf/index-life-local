"""Two small edges of the main pages.

* The day editor restores an unsaved draft from the browser. It did so even
  when the saved entry was newer — typed here, not saved, then the same day
  written on the phone: the old draft came back over the phone's text and
  Save overwrote it. The page now gets the entry's last write time so a
  draft only wins while it is the fresher of the two (the PWA's rule).
* /mood_grid/<year> built the whole year before checking it, so a year past
  9999 was a server error rather than a redirect.
"""
import calendar
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

# The pages need the real app factory (i18n, the header's blueprints), which
# runs migrations against a data dir — so they are rendered in a subprocess
# with a throwaway one, as the weather page test does.
_SCRIPT = r"""
import json, os, sys, tempfile
from datetime import date, datetime
from pathlib import Path
tmp = Path(tempfile.mkdtemp())
os.environ['SECRET_KEY'] = 'test'
import paths
paths.user_data_dir = lambda: tmp
from app import create_app, db
from app.models import MoodEntry
application = create_app()
with application.app_context():
    db.session.add(MoodEntry(date=date(2026, 9, 20), rating=7, note='текст',
                             updated_at=datetime(2026, 9, 20, 18, 30, 5)))
    db.session.add(MoodEntry(date=date(2026, 9, 22), rating=7, note='было',
                             deleted=True, updated_at=datetime(2026, 9, 22, 9, 0, 0)))
    db.session.commit()
c = application.test_client()
out = {
    'saved': c.get('/day/2026-09-20').get_data(as_text=True),
    'new': c.get('/day/2026-09-21').get_data(as_text=True),
    'deleted': c.get('/day/2026-09-22').get_data(as_text=True),
    'years': {y: c.get('/mood_grid/%d' % y).status_code for y in (10000, 99999, 0)},
}

# A save the database refuses: every commit says "locked".
import time
from sqlalchemy.exc import OperationalError
real_commit, real_sleep = db.session.commit, time.sleep
def locked():
    raise OperationalError('COMMIT', {}, Exception('database is locked'))
time.sleep = lambda *_: None
db.session.commit = locked
try:
    failed = c.post('/day/2026-09-20', data={'rating': '3', 'note': 'новый текст дня'})
    failed_new = c.post('/day/2026-09-25', data={'rating': '9', 'note': 'ещё не было'})
finally:
    db.session.commit, time.sleep = real_commit, real_sleep
out['failed_status'] = failed.status_code
out['failed'] = failed.get_data(as_text=True)
out['failed_new'] = failed_new.get_data(as_text=True)
with application.app_context():
    kept = MoodEntry.query.filter_by(date=date(2026, 9, 20)).first()
    out['stored_after_failure'] = [kept.note, kept.rating]
    out['new_day_stored'] = MoodEntry.query.filter_by(date=date(2026, 9, 25)).count()
print(json.dumps(out))
"""


@pytest.fixture(scope='module')
def pages():
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run([sys.executable, '-c', _SCRIPT], cwd=root,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def _ms(dt):
    return calendar.timegm(dt.timetuple()) * 1000


def _entry_updated_ms(body: str):
    m = re.search(r'const ENTRY_UPDATED_MS = (null|\d+);', body)
    assert m, 'the page no longer tells the draft logic when the entry was saved'
    return None if m.group(1) == 'null' else int(m.group(1))


def test_the_editor_knows_when_the_entry_was_last_written(pages):
    assert _entry_updated_ms(pages['saved']) == _ms(datetime(2026, 9, 20, 18, 30, 5))


def test_a_new_day_has_nothing_for_a_draft_to_lose_to(pages):
    assert _entry_updated_ms(pages['new']) is None


def test_a_day_deleted_elsewhere_still_outdates_an_older_draft(pages):
    body = pages['deleted']
    assert _entry_updated_ms(body) == _ms(datetime(2026, 9, 22, 9, 0, 0))
    textarea = body.split('<textarea', 1)[1].split('</textarea>', 1)[0]
    assert 'было' not in textarea


def test_a_refused_save_does_not_throw_the_draft_away(pages):
    """The draft is cleared only on the path where the form really goes."""
    script = pages['new'][pages['new'].index('Tiptap Editor Setup'):]
    sync_handler = script[script.index('Sync the editor into the form'):
                          script.index('// Form validation')]
    assert 'clearDraft()' not in sync_handler
    validation = script[script.index('// Form validation'):]
    assert validation.index('return false;') < validation.index('clearDraft();')


def test_an_impossible_year_redirects_instead_of_failing(pages):
    assert set(pages['years'].values()) == {302}, pages['years']


# ── a save the database refuses ───────────────────────────────────────

def _textarea(body: str) -> str:
    m = re.search(r'<textarea name="note"[^>]*>(.*?)</textarea>', body, re.S)
    assert m
    return m.group(1)


def _rating_input(body: str) -> str:
    m = re.search(r'id="rating-input" value="([^"]*)"', body)
    assert m
    return m.group(1)


def test_a_failed_save_shows_what_was_written_not_what_is_stored(pages):
    """The page used to come back with the old text while the browser had
    already dropped its draft on submit: the new text was in neither place."""
    assert pages['failed_status'] == 200
    assert pages['stored_after_failure'] == ['текст', 7], 'the save did not fail'
    assert _textarea(pages['failed']) == 'новый текст дня'
    assert _rating_input(pages['failed']) == '3'


def test_a_failed_save_puts_the_text_back_into_the_draft(pages):
    assert 'const UNSAVED = true;' in pages['failed']
    assert 'const UNSAVED = false;' in pages['saved']


def test_a_failed_first_save_of_a_day_offers_nothing_to_delete(pages):
    body = pages['failed_new']
    assert pages['new_day_stored'] == 0
    assert _textarea(body) == 'ещё не было' and _rating_input(body) == '9'
    # No entry exists, so the delete form must not be on the page.
    assert '/day/2026-09-25/delete' not in body

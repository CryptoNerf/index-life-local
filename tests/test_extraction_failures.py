"""What background extraction leaves behind when it fails, and whose days it
reads.

Three things were wrong at once:

* a model call that raised came back from the extractor as an empty list —
  the same as "this day names nobody" — so the entry was marked as indexed
  with its previous mentions already deleted, and never looked at again;
* a note too long for the context made every call raise, so a long day had
  no people, no activities and a summary cut from its first 200 characters;
* the full reindex and the charts' "re-extract" walked every row, deleted
  days included, and put their text back into search and onto the charts.
"""
from datetime import date, timedelta

import pytest

from app import db
from app.models import (EntryActivity, EntryEmbedding, EntryIndexMark,
                        EntryPerson, EntrySummary, MoodEntry)
from app.modules.assistant import background as bg
from app.modules.assistant import memory as mem


class Model:
    """A stand-in for llama-cpp: answers with a fixed text, or raises."""

    def __init__(self, answer='[]', fail=False, n_ctx=None):
        self.answer = answer
        self.fail = fail
        self.prompts = []
        self._n_ctx = n_ctx

    def n_ctx(self):
        return self._n_ctx

    def tokenize(self, raw):
        return raw.split()            # one token per word

    def detokenize(self, tokens):
        return b' '.join(tokens)

    def create_chat_completion(self, messages, **kwargs):
        self.prompts.append(messages[0]['content'])
        if self.fail:
            raise ValueError('Requested tokens exceed context window')
        return {'choices': [{'message': {'content': self.answer}}]}


@pytest.fixture
def day(app):
    entry = MoodEntry(date=date(2026, 7, 1), rating=7,
                      note='Гуляли с Машей, потом читал.')
    db.session.add(entry)
    db.session.commit()
    return entry.id


def _marks(kind):
    return {m.entry_id for m in EntryIndexMark.query.filter_by(kind=kind).all()}


@pytest.fixture
def quiet(monkeypatch):
    """No real model, no pauses."""
    def use(model):
        import app.modules.assistant.routes as routes
        monkeypatch.setattr(routes, '_get_llm', lambda: model)
        monkeypatch.setattr(bg, '_extract_yield', lambda: 0.0)
        monkeypatch.setattr(bg, '_wait_if_chat_active', lambda *a, **k: None)
        monkeypatch.setattr(bg, '_backfill_start_delay', lambda: 0.0)
        return model
    return use


# ── a failed call is not an empty answer ──────────────────────────────

def test_a_failed_people_call_raises_instead_of_reporting_nobody(app, day):
    with pytest.raises(ValueError):
        mem.extract_people_mentions(db.session.get(MoodEntry, day), Model(fail=True))


def test_a_failed_activities_call_raises_too(app, day):
    with pytest.raises(ValueError):
        mem.extract_activities(db.session.get(MoodEntry, day), Model(fail=True))


def test_an_entry_whose_extraction_failed_stays_pending(app, day, quiet):
    quiet(Model(fail=True))
    bg._backfill_people(app)
    assert _marks('people') == set(), 'a failure was recorded as "nobody here"'

    # The next launch gets another go, and this time the model answers.
    quiet(Model(answer='[{"mention": "Маша", "tone": "positive"}]'))
    bg._backfill_people(app)

    assert [p.mention for p in EntryPerson.query.all()] == ['Маша']
    assert _marks('people') == {day}


def test_re_running_on_an_indexed_day_that_then_fails_unmarks_it(app, day):
    """The day was indexed, is edited, and the re-run dies: its old mentions
    are gone, so it must not go on claiming to have been looked at."""
    db.session.add(EntryPerson(entry_id=day, mention='Оля', tone='neutral'))
    db.session.add(EntryIndexMark(entry_id=day, kind='people'))
    db.session.commit()

    with pytest.raises(ValueError):
        mem.extract_people_mentions(db.session.get(MoodEntry, day), Model(fail=True))

    assert EntryPerson.query.count() == 0
    assert _marks('people') == set()


def test_an_empty_answer_is_still_marked(app, day, quiet):
    """The loop this must not bring back: a day that names nobody being
    asked about again at every launch."""
    quiet(Model(answer='[]'))
    bg._backfill_people(app)
    assert _marks('people') == {day}


# ── a long note fits the context ──────────────────────────────────────

def test_a_note_longer_than_the_context_is_trimmed_not_dropped(app):
    long_note = ' '.join(f'слово{i}' for i in range(5000))
    entry = MoodEntry(date=date(2026, 7, 2), rating=6, note=long_note)
    db.session.add(entry)
    db.session.commit()
    model = Model(answer='[{"activity": "прогулка"}]', n_ctx=2000)

    found = mem.extract_activities(entry, model)

    assert [a.activity for a in found] == ['прогулка']
    sent = len(model.tokenize(model.prompts[0].encode()))
    assert sent + 200 <= 2000, 'the prompt still overflowed the context'
    assert 'слово0 слово1' in model.prompts[0], 'the start of the note is kept'


def test_a_short_note_is_sent_whole():
    note = 'Короткий день.'
    assert mem._fit_note(Model(n_ctx=6144), note, 'шаблон {note}', 400) == note
    # An unknown context size leaves the note alone rather than guessing.
    assert mem._fit_note(Model(n_ctx=None), note * 9000, 'x', 400) == note * 9000


# ── deleted days stay out of the index ────────────────────────────────

@pytest.fixture
def live_and_deleted(app):
    live = MoodEntry(date=date(2026, 7, 1), rating=7, note='Гуляли с Машей.')
    gone = MoodEntry(date=date(2026, 7, 2), rating=3, note='Ссора с Евлампием.',
                     deleted=True)
    db.session.add_all([live, gone])
    db.session.commit()
    return live.id, gone.id


def test_re_extracting_people_skips_deleted_days(app, live_and_deleted, quiet):
    live, gone = live_and_deleted
    model = quiet(Model(answer='[{"mention": "Маша", "tone": "positive"}]'))

    bg._reextract_people(app)

    assert {p.entry_id for p in EntryPerson.query.all()} == {live}
    assert all('Евлампием' not in p for p in model.prompts)


def test_re_extracting_activities_skips_deleted_days(app, live_and_deleted, quiet):
    live, gone = live_and_deleted
    quiet(Model(answer='[{"activity": "прогулка"}]'))

    bg._reextract_activities(app)

    assert {a.entry_id for a in EntryActivity.query.all()} == {live}


def test_a_full_reindex_leaves_deleted_days_alone_and_marks_the_rest(
        app, live_and_deleted, quiet, monkeypatch):
    live, gone = live_and_deleted
    model = quiet(Model(answer='SUMMARY: день\nTHEMES: прогулка'))
    embedded = []

    def fake_embedding(entry):
        embedded.append(entry.id)
        db.session.add(EntryEmbedding(entry_id=entry.id, embedding=b'\x00' * 4,
                                      text_hash='x'))
        db.session.commit()

    monkeypatch.setattr(mem, 'update_embedding', fake_embedding)
    monkeypatch.setattr(mem, 'update_profile', lambda *a, **k: None)
    # A stale mark from before the rebuild must not survive it.
    db.session.add(EntryIndexMark(entry_id=gone, kind='people'))
    db.session.commit()

    bg._reindex_in_progress = True
    bg._reindex_all(app)

    assert embedded == [live]
    assert {s.entry_id for s in EntrySummary.query.all()} == {live}
    leaked = [p[:300] for p in model.prompts if 'Евлампием' in p]
    assert leaked == []
    # Marked as it went, so the next launch has nothing left to redo.
    assert _marks('people') == {live}
    assert _marks('activities') == {live}
    assert bg.get_reindex_status()['phase'] == 'done'


# ── which model file is loaded ────────────────────────────────────────

def test_the_current_model_is_chosen_over_an_older_one(tmp_path):
    import os
    from app.modules.assistant import routes
    old = tmp_path / 'aaa-older-model.gguf'
    new = tmp_path / routes._PREFERRED_MODEL
    new.write_bytes(b'x')
    old.write_bytes(b'x')
    os.utime(old, (2_000_000_000, 2_000_000_000))    # newer on disk, and first by name

    assert routes._pick_model_file(tmp_path.glob('*.gguf')) == new


def test_without_the_current_model_the_newest_file_wins(tmp_path):
    import os
    from app.modules.assistant import routes
    a, b = tmp_path / 'a.gguf', tmp_path / 'b.gguf'
    a.write_bytes(b'x')
    b.write_bytes(b'x')
    os.utime(a, (1_000_000_000, 1_000_000_000))
    os.utime(b, (1_500_000_000, 1_500_000_000))

    assert routes._pick_model_file(tmp_path.glob('*.gguf')) == b
    assert routes._pick_model_file(iter(())) is None

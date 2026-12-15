"""The neural map on screen stays until its replacement is complete.

Rebuilding the map names every topic with the model, which takes minutes,
and the rebuild starts right after a day is saved — the moment the app is
usually closed. The old topics used to be deleted before the naming began,
so quitting during it left no map at all at the next launch.
"""
from datetime import date, timedelta

import pytest

np = pytest.importorskip('numpy')

from app import db  # noqa: E402
from app.models import (EntryEmbedding, MindCluster, MindClusterEntry,  # noqa: E402
                        MoodEntry)
from app.modules.deep_mind import analysis, clustering  # noqa: E402


@pytest.fixture
def old_map(app):
    entries = [MoodEntry(date=date(2026, 7, 1) + timedelta(days=i), rating=6,
                         note=f'день {i}') for i in range(4)]
    db.session.add_all(entries)
    db.session.flush()
    cluster = MindCluster(label='Старая тема', entry_count=2)
    db.session.add(cluster)
    db.session.flush()
    for e in entries[:2]:
        db.session.add(MindClusterEntry(cluster_id=cluster.id, entry_id=e.id))
    db.session.commit()
    return [e.id for e in entries]


def _result(entry_ids):
    centroid = np.ones(384, dtype=np.float32)
    return {'clusters': [
        {'label_index': 0, 'entry_ids': entry_ids[:2], 'centroid': centroid, 'size': 2},
        {'label_index': 1, 'entry_ids': entry_ids[2:], 'centroid': centroid, 'size': 2},
    ]}


def test_quitting_during_the_naming_leaves_the_old_map(app, old_map, monkeypatch):
    calls = []

    def naming_interrupted(entry_ids, llm):
        calls.append(entry_ids)
        if len(calls) == 2:
            raise KeyboardInterrupt('the app was closed')
        return 'Новая тема', 'описание', 0.5

    monkeypatch.setattr(analysis, 'name_cluster', naming_interrupted)

    with pytest.raises(KeyboardInterrupt):
        analysis.save_clusters_to_db(_result(old_map), llm=None)
    db.session.rollback()

    assert [c.label for c in MindCluster.query.all()] == ['Старая тема']
    assert MindClusterEntry.query.count() == 2


def test_a_finished_run_replaces_the_map(app, old_map, monkeypatch):
    monkeypatch.setattr(analysis, 'name_cluster',
                        lambda ids, llm: (f'Тема {ids[0]}', 'описание', 0.5))

    saved = analysis.save_clusters_to_db(_result(old_map), llm=None)

    labels = sorted(c.label for c in MindCluster.query.all())
    assert labels == sorted(c.label for c in saved)
    assert 'Старая тема' not in labels and len(labels) == 2
    assert MindClusterEntry.query.count() == 4


def test_one_broken_embedding_does_not_stop_the_map(app, old_map):
    good = np.ones(384, dtype=np.float32).tobytes()
    db.session.add(EntryEmbedding(entry_id=old_map[0], embedding=good, text_hash='a'))
    db.session.add(EntryEmbedding(entry_id=old_map[1], embedding=good, text_hash='b'))
    db.session.add(EntryEmbedding(entry_id=old_map[2], embedding=b'\x00' * 10,
                                  text_hash='c'))
    db.session.commit()

    ids, matrix = clustering.load_embeddings()

    assert sorted(ids) == sorted(old_map[:2])
    assert matrix.shape == (2, 384)

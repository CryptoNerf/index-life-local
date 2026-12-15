"""A blob that could not be read is not a blob that is not there.

Every backend used to answer a failed read with None, the same as a missing
file. Two things followed. A peer's snapshot that was listed but would not
download was skipped in silence, so that device's changes stopped arriving
while the sync page said everything was up to date. And vault.json that
could not be fetched read as "this folder has no vault", which is exactly
the state that invites creating one — over the vault that is there.
"""
import json
import urllib.error

import nacl.utils
import pytest

from app import db, sync, sync_crypto, sync_vault
from app.models import MoodEntry, SyncMeta
from app.sync_backends import (BackendError, FileBackend, WebDavBackend,
                               make_backend)

PASS = 'correct horse battery'


class Flaky(FileBackend):
    """A local folder where chosen names refuse to download."""

    def __init__(self, folder, failing=()):
        super().__init__(folder)
        self.failing = set(failing)

    def read(self, name):
        if name in self.failing:
            raise BackendError(f'{name}: timed out')
        return super().read(name)


@pytest.fixture
def folder(app, tmp_path):
    db.session.add(SyncMeta(key='device_id', value='this-device'))
    db.session.commit()
    path = tmp_path / 'cloud'
    path.mkdir()
    return path


def _peer(folder, device='peer1', date='2026-07-01'):
    (folder / f'device_{device}.json').write_text(json.dumps({
        'snapshot_version': 4, 'device_id': device,
        'mood_entries': [{
            'uuid': f'{device}-{date}', 'date': date, 'rating': 7,
            'note': 'from peer', 'created_at': f'{date}T08:00:00',
            'updated_at': f'{date}T08:00:00', 'device_id': device,
            'deleted': False}],
    }), encoding='utf-8')


def _fast_vault(vk=None):
    return sync_crypto.create_vault(PASS, opslimit=1, memlimit=8192, vk=vk)


# ── the backends ──────────────────────────────────────────────────────

def test_a_missing_file_is_none_and_a_binary_one_does_not_raise(tmp_path):
    backend = FileBackend(str(tmp_path))
    assert backend.read('device_x.json') is None
    # Not text at all — a cloud client's half-written placeholder. It used
    # to raise UnicodeDecodeError through the whole sync cycle.
    (tmp_path / 'device_bin.json').write_bytes(b'\xff\xfe\x00\x81binary')
    assert isinstance(backend.read('device_bin.json'), str)


def test_a_folder_in_place_of_a_file_is_an_error_not_an_absence(tmp_path):
    (tmp_path / 'vault.json').mkdir()
    with pytest.raises(BackendError):
        FileBackend(str(tmp_path)).read('vault.json')


def test_webdav_tells_404_from_a_server_error(monkeypatch):
    backend = WebDavBackend('https://dav.example/diary/')

    def fail_with(code):
        def _request(method, url, **kw):
            raise urllib.error.HTTPError(url, code, 'x', {}, None)
        return _request

    monkeypatch.setattr(backend, '_request', fail_with(404))
    assert backend.read('vault.json') is None
    monkeypatch.setattr(backend, '_request', fail_with(503))
    with pytest.raises(BackendError):
        backend.read('vault.json')

    def timeout(method, url, **kw):
        raise TimeoutError('timed out')
    monkeypatch.setattr(backend, '_request', timeout)
    with pytest.raises(BackendError):
        backend.read('vault.json')


# ── the pull ──────────────────────────────────────────────────────────

def test_a_binary_json_in_the_folder_does_not_stop_the_other_devices(folder):
    (folder / 'device_bin.json').write_bytes(b'\xff\xfe\x00\x81binary')
    _peer(folder)

    stats = sync.pull_peers(make_backend('local', folder=str(folder)))

    assert stats['error_files'] == ['device_bin.json']
    assert stats['inserted'] == 1


def test_a_snapshot_that_will_not_download_is_reported_and_retried(folder):
    _peer(folder, 'peer1', '2026-07-01')
    _peer(folder, 'peer2', '2026-07-02')
    backend = Flaky(str(folder), failing={'device_peer1.json'})

    stats = sync.pull_peers(backend)

    assert stats['errors'] == 1 and stats['unreachable'] == 1
    assert stats['error_files'] == ['device_peer1.json']
    assert stats['inserted'] == 1, 'the reachable device still merged'

    # Nothing was remembered against the blob: once it answers, it merges.
    backend.failing.clear()
    again = sync.pull_peers(backend)
    assert again['errors'] == 0 and again['inserted'] == 1
    assert MoodEntry.query.count() == 2


def test_the_stored_report_says_what_kind_of_failure_it_was(app, folder):
    _peer(folder)
    sync.set_sync_config('local', folder=str(folder))
    real = sync._current_backend
    sync._current_backend = lambda: Flaky(str(folder),
                                          failing={'device_peer1.json'})
    try:
        sync.full_sync(app)
    finally:
        sync._current_backend = real

    report = sync.get_last_sync_report()
    assert report['unreachable'] == 1
    assert report['errors'] == 1
    assert 'key_mismatch' in report


def test_a_key_mismatch_reaches_the_report(app, folder):
    """It was counted by the pull and then dropped on the way to the page,
    so the line about pairing the devices could never be shown."""
    theirs = nacl.utils.random(sync_crypto.VK_BYTES)
    ours = nacl.utils.random(sync_crypto.VK_BYTES)
    (folder / 'device_peer1.json').write_text(sync_crypto.seal_envelope(
        {'snapshot_version': 4, 'device_id': 'peer1', 'mood_entries': []},
        theirs, device='peer1', snapshot_version=4,
        written_at='2026-09-25T00:00:00Z'), encoding='utf-8')
    sync_vault._cache_vault_key(ours)
    sync_vault._meta_set('sync_encryption_enabled', 'true')
    sync.set_sync_config('local', folder=str(folder))

    sync.full_sync(app)

    assert sync.get_last_sync_report()['key_mismatch'] == 1


def test_the_devices_panel_shows_a_blob_it_could_not_read(folder):
    _peer(folder)
    devices = sync.list_peer_devices(
        Flaky(str(folder), failing={'device_peer1.json'}))
    assert [(d['file'], d['unreadable']) for d in devices] == [
        ('device_peer1.json', True)]


# ── the vault ─────────────────────────────────────────────────────────

def test_no_vault_is_created_over_one_that_could_not_be_read(folder):
    vault, _vk, _rec = _fast_vault()
    original = json.dumps(vault)
    (folder / 'vault.json').write_text(original, encoding='utf-8')
    backend = Flaky(str(folder), failing={'vault.json'})

    assert sync_vault.vault_exists(backend) is None
    with pytest.raises(sync_vault.FolderUnreachable):
        sync_vault.enable_encryption(backend, PASS)

    assert (folder / 'vault.json').read_text(encoding='utf-8') == original
    assert sync_vault.is_encryption_enabled() is False


def test_unlocking_an_unreachable_folder_is_not_a_wrong_passphrase(folder):
    vault, _vk, _rec = _fast_vault()
    (folder / 'vault.json').write_text(json.dumps(vault), encoding='utf-8')
    backend = Flaky(str(folder), failing={'vault.json'})

    with pytest.raises(sync_vault.FolderUnreachable):
        sync_vault.unlock_with_passphrase(backend, PASS)
    assert sync_vault.get_vault_key() is None


def test_checking_the_passphrase_has_no_verdict_without_the_folder(folder):
    vault, vk, _rec = _fast_vault()
    (folder / 'vault.json').write_text(json.dumps(vault), encoding='utf-8')
    sync_vault._cache_vault_key(vk)
    backend = Flaky(str(folder), failing={'vault.json'})

    # Not 'no_vault': that verdict tells the user to set a passphrase anew.
    assert sync_vault.check_passphrase(backend, PASS) == 'unreachable'
    assert sync_vault.check_passphrase(
        make_backend('local', folder=str(folder)), PASS) == 'ok'


def test_resealing_does_not_replace_a_vault_it_could_not_copy(folder, tmp_path):
    vault, vk, _rec = _fast_vault()
    original = json.dumps(vault)
    (folder / 'vault.json').write_text(original, encoding='utf-8')
    sync_vault._cache_vault_key(vk)
    backend = Flaky(str(folder), failing={'vault.json'})

    with pytest.raises(sync_vault.FolderUnreachable):
        sync_vault.reseal_vault(backend, PASS, backup_dir=tmp_path / 'backups')

    assert (folder / 'vault.json').read_text(encoding='utf-8') == original


def test_an_unreadable_peer_does_not_veto_a_good_key(folder):
    """One device's blob failing to download says nothing about the key."""
    vk = nacl.utils.random(sync_crypto.VK_BYTES)
    for device in ('peer1', 'peer2'):
        (folder / f'device_{device}.json').write_text(sync_crypto.seal_envelope(
            {'snapshot_version': 4, 'device_id': device, 'mood_entries': []},
            vk, device=device, snapshot_version=4,
            written_at='2026-09-25T00:00:00Z'), encoding='utf-8')

    assert sync_vault.key_opens_peers(
        Flaky(str(folder), failing={'device_peer1.json'}), vk) is True
    # With every peer out of reach there is nothing to judge by.
    assert sync_vault.key_opens_peers(
        Flaky(str(folder), failing={'device_peer1.json', 'device_peer2.json'}),
        vk) is None


# ── a new target starts from nothing remembered ───────────────────────

def test_changing_the_sync_target_forgets_tags_and_failures_too(app, folder):
    """Only the content hashes were reset. A listing tag is whatever the
    storage calls a version, and one carried to another server could match
    a blob that was never merged."""
    for key in ('peer_hash:device_a.json', 'peer_tag:device_a.json',
                'peer_fail:device_a.json', 'last_push_hash'):
        db.session.add(SyncMeta(key=key, value='x'))
    db.session.add(SyncMeta(key='peer_name:a', value='Телефон'))
    db.session.commit()

    sync.set_sync_config('local', folder=str(folder))

    left = {m.key for m in SyncMeta.query.all()}
    assert not any(k.startswith(('peer_hash:', 'peer_tag:', 'peer_fail:'))
                   for k in left)
    assert 'last_push_hash' not in left
    assert 'peer_name:a' in left, 'a device name is not change detection'

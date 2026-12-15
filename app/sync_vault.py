# index.life — Local mood diary
# https://github.com/CryptoNerf/index-life-local
# Copyright (C) 2026 Émile Alexanyan
#
# Licensed under AGPL-3.0 with additional terms per Section 7
# (preservation of author attribution, no misrepresentation of
# origin). See LICENSE and COPYRIGHT at the root of this project.
"""Vault lifecycle for end-to-end-encrypted sync (opt-in).

This is the thin policy layer between `sync_crypto` (the primitives) and
`sync` (the push/pull engine). It owns:

  * the device-local state — is encryption on, and the cached Vault Key —
    stored in `sync_meta`, which `build_snapshot()` never exports, so the
    VK never leaves the device;
  * `vault.json` in the shared cloud folder — the wrapped VK that lets a
    second device join the vault with the passphrase (or recovery key).

Threat model / why the VK is cached in plaintext in `sync_meta`: the local
`diary.db` is itself plaintext at rest, so a device is already trusted —
the job of E2EE is to keep the *cloud* zero-knowledge, which it does (the
cloud only ever holds ciphertext + the wrapped-key `vault.json`). At-rest
protection of the local device is the OS's full-disk encryption, exactly as
for the diary today. A keychain-backed VK is a possible later hardening.

Fail-safe rule: when encryption is ON but the VK is not available (locked),
the engine must **refuse to push** rather than fall back to plaintext — see
`sync.push_snapshot`. This module exposes the predicates that enforce it.
"""
from __future__ import annotations

import base64
import json
import logging

from app import sync_crypto
from app.meta import meta_get as _meta_get, meta_set as _meta_set, meta_del as _meta_del

log = logging.getLogger(__name__)

# The wrapped-key file shared through the cloud folder. Listed by the
# backend's "*.json" glob, so the peer-merge loop must skip it by name.
VAULT_FILENAME = 'vault.json'

_ENABLED_KEY = 'sync_encryption_enabled'   # 'true' / 'false'
_VK_KEY = 'sync_vault_key'                  # base64 of the 32-byte VK


# ── device-local state (sync_meta — never synced) ────────────────────

def is_encryption_enabled() -> bool:
    return (_meta_get(_ENABLED_KEY) or 'false') == 'true'


def get_vault_key() -> bytes | None:
    """The cached Vault Key, or None when locked / not set up."""
    raw = _meta_get(_VK_KEY)
    if not raw:
        return None
    try:
        vk = base64.b64decode(raw)
    except (ValueError, TypeError):
        return None
    return vk if len(vk) == sync_crypto.VK_BYTES else None


def is_unlocked() -> bool:
    """Encryption is on AND the VK is available — sync can proceed."""
    return is_encryption_enabled() and get_vault_key() is not None


def status(backend) -> dict:
    """A snapshot of encryption state for the settings UI. `backend` may be
    None when sync isn't configured (then there's no folder to hold a vault).
    `vault_in_folder` distinguishes 'enable a new vault' from 'unlock the
    vault a peer already created in this folder'."""
    present = vault_exists(backend) if backend else False
    return {
        'enabled': is_encryption_enabled(),
        'unlocked': is_unlocked(),
        # True / False / None — see vault_exists. The UI needs the difference
        # between "no vault yet, offer to create one" and "couldn't look".
        'vault_in_folder': present,
        'vault_checked': present is not None,
    }


def _cache_vault_key(vk: bytes) -> None:
    _meta_set(_VK_KEY, base64.b64encode(vk).decode('ascii'))


def lock() -> None:
    """Forget the cached VK (stays enabled, but sync pauses until unlocked).
    Does not touch vault.json — the key can be recovered with the passphrase."""
    _meta_del(_VK_KEY)


# ── vault.json in the shared folder ──────────────────────────────────

def forget_encryption() -> None:
    """Forget the key AND the "encryption is on" flag for this device.

    What "disconnect" has to do. Keeping the key after detaching from a folder
    is not a convenience but a trap: reconnecting to a *different* folder
    carries the old key into it and publishes snapshots nobody there can read
    — the exact way a phone and a computer end up unable to see each other.
    It also left the page demanding a passphrase for a vault that no longer
    existed, with nothing on screen able to satisfy it.

    Entries are untouched: this forgets a key, not data.
    """
    lock()
    _meta_del(_ENABLED_KEY)


def vault_exists(backend) -> bool | None:
    """True / False / None when the folder could not be read at all.

    The third answer matters: "there is no vault here" invites creating one,
    and doing that because the network hiccuped would mint a second key for a
    folder that already has one.
    """
    try:
        return backend.read(VAULT_FILENAME) is not None
    except Exception as exc:           # a flaky backend must not crash sync
        log.warning('vault.json read failed: %s', exc)
        return None


def load_vault(backend) -> dict | None:
    """vault.json as a dict, or None when the folder has none.

    A folder that could not be read raises (sync_backends.BackendError), so
    "there is no vault" is never concluded from a failed request.
    """
    text = backend.read(VAULT_FILENAME)
    if not text:
        return None
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        log.error('vault.json is unreadable: %s', exc)
        return None


# ── lifecycle ────────────────────────────────────────────────────────

def enable_encryption(backend, passphrase: str) -> str:
    """Create a brand-new vault and turn encryption on for this device.

    Writes vault.json to the shared folder, caches the VK locally, and
    returns the one-time recovery key text to show the user. Raises
    FileExistsError if a vault already exists in the folder — the caller
    should `unlock_with_passphrase` to join it instead of clobbering it.
    """
    present = vault_exists(backend)
    if present:
        raise FileExistsError(
            'a vault already exists in this folder — unlock it instead')
    if present is None:
        # Could not look. Creating a vault now could overwrite one that is
        # there, leaving every other device with a key the folder's
        # vault.json no longer leads to.
        raise FolderUnreachable()
    vault, vk, recovery = sync_crypto.create_vault(passphrase)
    backend.write_atomic(
        VAULT_FILENAME, json.dumps(vault, ensure_ascii=False, indent=2))
    _cache_vault_key(vk)
    _meta_set(_ENABLED_KEY, 'true')
    log.info('Encrypted sync enabled (new vault created)')
    return recovery


class FolderUnreachable(Exception):
    """The sync folder could not be read, so nothing can be said about what
    is in it. Raised instead of acting on a guess."""


class StaleVault(Exception):
    """vault.json opened, but the key in it is not the one the devices use.

    How it happens: two devices each set up encryption on their own, then
    pair, and the folder keeps the vault whose key nobody seals with. The
    passphrase still opens that file — it just yields the wrong key. Adopting
    it would publish snapshots nobody can read while reading nobody, so the
    unlock is refused and the user is sent to pair instead.
    """


def _unlock(backend, unwrap, how: str) -> bool:
    try:
        vault = load_vault(backend)
    except Exception as exc:
        log.warning('Encrypted sync: cannot read vault.json (%s)', exc)
        raise FolderUnreachable() from exc
    if vault is None:
        raise ValueError('no vault.json in the sync folder')
    vk = unwrap(vault)
    if key_opens_peers(backend, vk) is False:
        log.warning('Encrypted sync: the %s opens vault.json, but its key '
                    'opens no other device — the vault is stale', how)
        raise StaleVault(how)
    _cache_vault_key(vk)
    _meta_set(_ENABLED_KEY, 'true')
    log.info('Encrypted sync unlocked (%s)', how)
    return True


def unlock_with_passphrase(backend, passphrase: str) -> bool:
    """Join/unlock the existing vault with the passphrase. Caches the VK and
    turns encryption on. Raises nacl.exceptions.CryptoError on a wrong
    passphrase, ValueError if there is no vault to unlock, StaleVault when the
    vault's key is not the one the other devices seal with."""
    return _unlock(
        backend, lambda v: sync_crypto.unwrap_with_passphrase(v, passphrase),
        'passphrase')


def unlock_with_recovery(backend, recovery_key_text: str) -> bool:
    """Unlock the existing vault with the recovery key (lost-passphrase path).
    Same failure modes as `unlock_with_passphrase`."""
    return _unlock(
        backend, lambda v: sync_crypto.unwrap_with_recovery(v, recovery_key_text),
        'recovery key')


# ── Keeping vault.json honest ────────────────────────────────────────
# The passphrase is only a way back to the key if vault.json wraps the key
# the devices actually use. Nothing else ever checks that — the devices talk
# to each other with the cached key and never look at vault.json again — so
# a stale vault goes unnoticed until the day it is needed.

def check_passphrase(backend, passphrase: str) -> str:
    """Would this passphrase bring this diary back on a new device?

    'ok'       — it opens vault.json and yields the key this device uses;
    'stale'    — it opens vault.json, but the key there is a different one;
    'wrong'    — it does not open vault.json;
    'no_vault' — there is no vault.json to open;
    'locked'   — this device holds no key to compare against;
    'unreachable' — the folder could not be read, so there is no verdict.
    Reads only; changes nothing.
    """
    vk = get_vault_key()
    if vk is None:
        return 'locked'
    try:
        vault = load_vault(backend)
    except Exception as exc:
        log.warning('Encrypted sync: cannot read vault.json (%s)', exc)
        return 'unreachable'
    if vault is None:
        return 'no_vault'
    try:
        found = sync_crypto.unwrap_with_passphrase(vault, passphrase)
    except Exception:
        return 'wrong'
    return 'ok' if found == vk else 'stale'


class KeyNotShared(Exception):
    """This device's key opens none of the other devices' snapshots.

    Re-sealing the vault around it would make the passphrase lead to a key
    the rest of the fleet cannot use — the very fault the re-seal repairs.
    """


def reseal_vault(backend, passphrase: str, backup_dir=None) -> str:
    """Rewrite vault.json around the key this device uses. Returns the new
    one-time recovery key.

    The data needs no re-encryption and the other devices need no action:
    the key does not change, only the file that lets a new device find it.
    The old recovery key stops working, since it wrapped the old vault.
    The previous vault.json is copied to `backup_dir` first, so the change
    can be undone by hand.
    """
    vk = get_vault_key()
    if vk is None:
        raise ValueError('this device is locked — nothing to seal')
    if key_opens_peers(backend, vk) is False:
        raise KeyNotShared()

    # A vault that is there but cannot be read is not the same as no vault:
    # going on would replace it with no copy kept. Stop, and let the user
    # retry when the folder answers.
    try:
        old = backend.read(VAULT_FILENAME)
    except Exception as exc:
        log.warning('reseal: could not read the old vault.json (%s)', exc)
        raise FolderUnreachable() from exc
    if old and backup_dir:
        from datetime import datetime
        from pathlib import Path
        target = Path(backup_dir) / 'vault'
        target.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        (target / f'vault-{stamp}.json').write_text(old, encoding='utf-8')

    vault, _, recovery = sync_crypto.create_vault(passphrase, vk=vk)
    text = json.dumps(vault, ensure_ascii=False, indent=2)
    backend.write_atomic(VAULT_FILENAME, text)

    # Read it back through the backend: a cloud that silently kept the old
    # file (or wrote a second one beside it) must not be reported as fixed.
    # Compared as text: unwrapping again would mean a second Argon2 run for
    # nothing, since the text is exactly what was just proven to wrap `vk`.
    if backend.read(VAULT_FILENAME) != text:
        raise RuntimeError('vault.json did not read back as written')
    log.info('Encrypted sync: vault.json re-sealed around the key in use')
    return recovery


# ── Device pairing: VK hand-off without the passphrase ──────────────
# The QR flow promised by the spec ("QR pairing — handing VK device-to-
# device — is a transport concern for the clients"). The Vault Key is
# rendered in the SAME grouped-base32 the recovery key uses, wrapped in a
# versioned prefix for the QR payload. Adopting a code verifies it against
# the folder's envelopes when any exist, so a mistyped code fails loudly
# instead of producing an unreadable fleet.

PAIRING_PREFIX = 'indexlife-pair:v1:'


def pairing_code() -> str | None:
    """The VK as grouped base32 — the text form of the pairing code.
    None while the vault is locked (nothing to hand off)."""
    vk = get_vault_key()
    return sync_crypto.encode_recovery_key(vk) if vk else None


def pairing_payload() -> str | None:
    """The QR content: versioned prefix + the text code."""
    code = pairing_code()
    return (PAIRING_PREFIX + code) if code else None


def parse_pairing_code(text: str) -> bytes:
    """Grouped base32 (with or without the QR prefix) → the 32-byte VK.
    Raises ValueError on anything that doesn't decode to exactly 32 bytes."""
    cleaned = (text or '').strip()
    if cleaned.lower().startswith(PAIRING_PREFIX):
        cleaned = cleaned[len(PAIRING_PREFIX):]
    try:
        vk = sync_crypto.decode_recovery_key(cleaned)
    except Exception as exc:
        raise ValueError(f'malformed pairing code: {exc}') from exc
    if len(vk) != sync_crypto.VK_BYTES:
        raise ValueError('pairing code has the wrong length')
    return vk


def key_opens_peers(backend, vk: bytes) -> bool | None:
    """Does `vk` open what the other devices have written to this folder?

    True when a peer's envelope decrypts with it, False when peers exist and
    none of them do, None when there is nothing to judge by (an empty folder,
    or one that could not be listed).

    Judged on the PEERS' snapshots and on the whole set. Our own blob proves
    nothing — it is sealed with whatever key we are about to replace — and
    one stale blob from a retired device must not veto a good key. Treating
    the first failure as fatal once deadlocked pairing in either direction.
    """
    if backend is None:
        return None
    own = _meta_get('device_id')
    try:
        names = backend.list_files()
    except Exception as exc:
        log.warning('vault: cannot list folder to verify the key (%s)', exc)
        return None

    saw_peer = False
    for name in names:
        if name == VAULT_FILENAME:
            continue
        if not (name.startswith('device_') and name.endswith('.json')):
            continue
        # Our own blob is skipped by name before it is downloaded: it is
        # usually the largest file in the folder, and a download is about a
        # second on Drive. The header check below still catches a renamed one.
        if own and name == f'device_{own}.json':
            continue
        try:
            blob = backend.read(name)
        except Exception as exc:
            # Could not fetch it, so it neither proves nor disproves the key.
            log.debug('vault: cannot read %s to verify the key (%s)', name, exc)
            continue
        if not blob:
            continue
        try:
            obj = json.loads(blob)
        except (json.JSONDecodeError, ValueError):
            continue
        if not is_envelope(obj):
            continue
        if obj.get('device') == own:
            continue
        saw_peer = True
        try:
            sync_crypto.open_envelope(blob, vk)
            return True
        except Exception:
            continue        # another device's stale key — keep looking
    return False if saw_peer else None


def key_matches_folder(backend) -> bool | None:
    """Does the key we hold open what is already in this folder?

    `key_opens_peers` for the cached key; None while locked.

    Why this exists: switching to another folder or cloud keeps the key
    cached from the previous one. Nothing checks it, so the app happily
    publishes snapshots no other device can read, and the only symptom is a
    line about "unprocessed snapshots" that blames the *other* device.
    """
    vk = get_vault_key()
    if vk is None:
        return None
    return key_opens_peers(backend, vk)


def adopt_pairing_code(backend, text: str) -> str:
    """Join the vault using a pairing code shown on another device.

    Verification: the first peer envelope in the folder must decrypt with
    the pasted key — a wrong code raises instead of silently producing a
    device that can't read anyone. Returns 'verified' when an envelope
    proved the key, 'unverified' when the folder held nothing to check
    against (the key is still adopted; the devices panel shows whether
    merging works). Raises ValueError on malformed or mismatched codes.
    """
    vk = parse_pairing_code(text)
    verdict = key_opens_peers(backend, vk)
    if verdict is False:
        raise ValueError("the pairing code does not match this folder's data")
    verified = verdict is True
    _cache_vault_key(vk)
    _meta_set(_ENABLED_KEY, 'true')
    log.info('Encrypted sync joined via pairing code (%s)',
             'verified' if verified else 'unverified')
    return 'verified' if verified else 'unverified'


# ── blob classification (used by the pull loop for dual-read) ────────

def is_envelope(obj) -> bool:
    """True for an encrypted snapshot blob (vs a legacy plaintext snapshot).
    An envelope is a dict carrying the AEAD fields; a plaintext snapshot
    carries snapshot_version/mood_entries instead."""
    return (isinstance(obj, dict)
            and 'ct' in obj and 'alg' in obj and 'env' in obj)

# index.life — Local mood diary
# https://github.com/CryptoNerf/index-life-local
# Copyright (C) 2026 Émile Alexanyan
#
# Licensed under AGPL-3.0 with additional terms per Section 7
# (preservation of author attribution, no misrepresentation of
# origin). See LICENSE and COPYRIGHT at the root of this project.
"""
Snapshot-per-device sync.

Each device keeps exactly ONE file in shared storage — `device_<id>.json` —
containing its full diary state (entries incl. deletion tombstones, chat
messages, profile). Syncing means:

    1. read every *other* device's snapshot
    2. merge it into the local DB (additive + last-write-wins; never
       subtractive — a peer simply not having an entry is NOT a delete)
    3. (re)write our own snapshot, atomically

Why snapshot instead of append-only change-sets:
  * No "who deletes the file" race. Old design moved a device's own
    increment files to `.processed/` on its *next* sync — so a peer that
    hadn't synced yet permanently lost those changes. Here the file is
    never deleted, only overwritten; any device that opens the app even
    months later reads the current state.
  * The shared folder doesn't grow without bound: one file per device.

Safety guarantees:
  * Local DB is never wiped by a peer snapshot. Merge only inserts /
    updates by a strictly-newer `updated_at`, and the losing version is
    saved to SyncConflict for review.
  * Snapshots are written atomically (temp + rename / MOVE) so a crash
    or partial upload can't expose a half-written file.
  * A pre-sync backup is taken before any merge (separate rotation pool,
    see app.backup.presync_backup) so `Restore` always has a safety net.
  * Invalid records are skipped individually — one bad row never aborts a
    whole snapshot.

Storage backend (local folder vs WebDAV URL) is abstracted in
app.sync_backends.
"""
import hashlib
import json
import logging
import threading
import time
from datetime import datetime, date as date_type, timedelta, timezone
from typing import Any

from app.timeutil import utcnow

from app import db
from app.models import (
    MoodEntry, UserProfile, ChatMessage, SyncMeta, SyncConflict,
    EntrySummary, PeriodSummary, UserPsychProfile, EntryPerson,
    EntryActivity, PersonAlias, DailySignal,
)
from app.sync_backends import make_backend
from app import sync_crypto, sync_vault
from app.meta import meta_get as _meta_get, meta_set as _meta_set, meta_del as _meta_del

log = logging.getLogger(__name__)

_sync_lock = threading.Lock()
_sync_timer: threading.Timer | None = None

# How long a manual push/pull waits for a running cycle before giving up.
# Local-folder cycles finish in milliseconds and WebDAV ones in seconds, so
# hitting this means something is genuinely stuck — better to skip (the
# running cycle pushes the same committed state) than to block a request
# thread indefinitely.
_LOCK_TIMEOUT_S = 10.0

# v3 added derived AI data (summaries, profile, people/activities, aliases),
# keyed by entry UUID. v4 adds external daily_signals (weather…), keyed by
# (date, source, metric). The apply side reads every section with
# .get(..., default), so older and newer peers interoperate freely.
SNAPSHOT_VERSION = 4


# ── Device identity ───────────────────────────────────────────

def get_device_id() -> str | None:
    return _meta_get('device_id')


def device_display_name() -> str:
    """Human name of THIS device for peers' device panels (hostname)."""
    import platform
    name = (platform.node() or '').strip()
    # Strip the noisy '.local' suffix macOS appends to hostnames.
    if name.endswith('.local'):
        name = name[:-len('.local')]
    return name[:60] or 'Компьютер'


# ── Config (mode + folder/webdav) ─────────────────────────────

def get_sync_config() -> dict:
    return {
        'mode': _meta_get('sync_mode') or 'local',
        'folder': _meta_get('sync_folder') or '',
        'url': _meta_get('webdav_url') or '',
        'username': _meta_get('webdav_user') or '',
        'password': _meta_get('webdav_pass') or '',
    }


def set_sync_config(mode: str, folder: str = '', url: str = '',
                    username: str = '', password: str = '') -> None:
    _meta_set('sync_mode',
              mode if mode in ('local', 'webdav', 'gdrive') else 'local')
    _meta_set('sync_folder', folder.strip())
    _meta_set('webdav_url', url.strip())
    _meta_set('webdav_user', username)
    _meta_set('webdav_pass', password)
    # The change-detection hashes describe blobs of the PREVIOUS target;
    # against a new folder/server they could wrongly skip the first pull
    # of every peer and the first push of our own state.
    _reset_change_detection()


def _reset_change_detection() -> None:
    """Forget everything remembered about the previous target's blobs: the
    content hashes, the listing tags and the remembered failures, plus the
    last-push hash.

    The tags and failures arrived later than the hashes and were left out of
    this reset. A tag is whatever the storage calls a version — on some
    WebDAV servers little more than a size and a time — so one carried over
    to a different server could match a blob that was never merged, and that
    device would be skipped without a download.
    """
    rows = SyncMeta.query.filter(
        SyncMeta.key.like('peer_hash:%')
        | SyncMeta.key.like('peer_tag:%')
        | SyncMeta.key.like('peer_fail:%')).all()
    for row in rows:
        db.session.delete(row)
    lp = db.session.get(SyncMeta, 'last_push_hash')
    if lp:
        db.session.delete(lp)
    db.session.commit()


def is_sync_configured() -> bool:
    cfg = get_sync_config()
    if cfg['mode'] == 'webdav':
        return bool(cfg['url'])
    if cfg['mode'] == 'gdrive':
        from app.google_drive import is_connected
        return is_connected()
    return bool(cfg['folder'])


def is_webdav_insecure(mode: str, url: str) -> bool:
    """True when a WebDAV target uses a non-HTTPS, non-loopback URL.

    Over plain http the Basic-auth credentials AND the whole diary snapshot
    travel in clear text on every push/pull. We surface a warning (not a
    hard block — self-hosted servers on a trusted LAN are a legitimate, if
    discouraged, choice). Loopback hosts are exempt: that traffic never
    leaves the machine.
    """
    if mode != 'webdav' or not url:
        return False
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url if '//' in url else '//' + url)
    except ValueError:
        return False
    if (parts.scheme or '').lower() == 'https':
        return False
    host = (parts.hostname or '').lower()
    return host not in ('127.0.0.1', 'localhost', '::1')


# Backward-compatible shims (older callers / templates) ─────────

def get_sync_folder() -> str:
    """Legacy accessor — returns the configured target for display.

    For webdav mode returns the URL so existing UI/log code that prints
    "sync folder" still shows something meaningful.
    """
    cfg = get_sync_config()
    return cfg['url'] if cfg['mode'] == 'webdav' else cfg['folder']


def set_sync_folder(path: str) -> None:
    """Legacy setter — sets local-folder mode."""
    set_sync_config('local', folder=path)


def _current_backend():
    cfg = get_sync_config()
    return make_backend(cfg['mode'], folder=cfg['folder'], url=cfg['url'],
                        username=cfg['username'], password=cfg['password'])


def get_last_sync() -> datetime | None:
    raw = _meta_get('last_sync')
    if raw:
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None
    return None


def _set_last_sync(ts: datetime) -> None:
    _meta_set('last_sync', ts.isoformat())


def _record_sync_report(stats: dict, push_ok: bool) -> None:
    """Persist the outcome of the last full sync cycle into sync_meta.

    The periodic sync runs unattended every 120 s; without this record a
    failing merge (undecryptable peer, crashed apply) or a failed push is
    indistinguishable from success — `last_sync` keeps updating either way.
    The /sync page reads the report back and shows a warning banner, so a
    stuck snapshot can't hide behind "everything is up to date".
    """
    report = {
        'at': utcnow().isoformat(),
        'errors': stats.get('errors', 0),
        'error_files': (stats.get('error_files') or [])[:5],
        'locked': stats.get('locked', 0),
        # The page words these two differently from a generic failure: a key
        # mismatch is fixed by pairing, an unreachable blob by waiting.
        # key_mismatch was counted but never stored, so its message on the
        # sync page could not appear.
        'key_mismatch': stats.get('key_mismatch', 0),
        'unreachable': stats.get('unreachable', 0),
        'push_ok': push_ok,
    }
    _meta_set('last_sync_report', json.dumps(report, ensure_ascii=False))


def get_last_sync_report() -> dict | None:
    """The persisted outcome of the last full sync cycle, or None."""
    raw = _meta_get('last_sync_report')
    if not raw:
        return None
    try:
        report = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def _own_snapshot_filename() -> str:
    return f'device_{get_device_id() or "unknown"}.json'


# ── Snapshot build ────────────────────────────────────────────

def build_snapshot() -> dict:
    """Full current state of this device.

    Includes deletion tombstones and the LLM-derived AI data — per-entry and
    monthly summaries, the psychological profile, extracted people/activities
    and the user's alias merges — so a peer doesn't have to re-run the model
    on entries it already has, and a future mobile client can show insights
    without one. Derived rows are keyed by the entry's UUID (stable across
    devices), not its local autoincrement id.

    Embeddings and topic clusters are deliberately NOT synced: embeddings are
    large (~2 KB each) and cheap to recompute locally, and clusters are fully
    regenerated by the neural-map analysis.
    """
    device_id = get_device_id()
    entries = MoodEntry.query.all()          # incl. deleted=True tombstones
    messages = ChatMessage.query.all()
    profile = UserProfile.query.first()

    # Local id -> stable cross-device uuid, for keying the derived rows.
    id_to_uuid = {e.id: e.uuid for e in entries if e.uuid}

    snapshot = {
        'snapshot_version': SNAPSHOT_VERSION,
        'device_id': device_id,
        # Human name for the devices panel on peers ("MacBook-Pro", not a
        # uuid). Optional field — old clients ignore it (forward-compatible
        # snapshot shape per SPEC).
        'device_name': device_display_name(),
        'generated_at': utcnow().isoformat(),
        'mood_entries': [
            {
                'uuid': e.uuid,
                'date': e.date.isoformat(),
                'rating': e.rating,
                'note': e.note,
                'created_at': e.created_at.isoformat() if e.created_at else None,
                'updated_at': e.updated_at.isoformat() if e.updated_at else None,
                'device_id': e.device_id,
                'deleted': bool(e.deleted),
            }
            for e in entries if e.uuid
        ],
        'chat_messages': [
            {
                'uuid': m.uuid,
                'role': m.role,
                'content': m.content,
                'created_at': m.created_at.isoformat() if m.created_at else None,
                'device_id': m.device_id,
            }
            for m in messages if m.uuid
        ],
        'user_profile': {
            'username': profile.username if profile else 'User',
            'email': profile.email if profile else '',
            'birthdate': profile.birthdate.isoformat() if profile and profile.birthdate else None,
            'updated_at': profile.updated_at.isoformat() if profile and profile.updated_at else None,
        } if profile else None,
    }

    # ── Derived AI data (keyed by entry uuid; period/alias are key-stable) ──
    snapshot['entry_summaries'] = [
        {
            'entry_uuid': id_to_uuid[s.entry_id],
            'summary': s.summary,
            'themes': s.themes,
            'created_at': s.created_at.isoformat() if s.created_at else None,
        }
        for s in EntrySummary.query.all() if s.entry_id in id_to_uuid
    ]
    snapshot['entry_people'] = [
        {'entry_uuid': id_to_uuid[p.entry_id], 'mention': p.mention, 'tone': p.tone}
        for p in EntryPerson.query.all() if p.entry_id in id_to_uuid
    ]
    snapshot['entry_activities'] = [
        {'entry_uuid': id_to_uuid[a.entry_id], 'activity': a.activity}
        for a in EntryActivity.query.all() if a.entry_id in id_to_uuid
    ]
    snapshot['period_summaries'] = [
        {
            'period_type': ps.period_type,
            'period_key': ps.period_key,
            'summary': ps.summary,
            'avg_rating': ps.avg_rating,
            'entry_count': ps.entry_count,
            'created_at': ps.created_at.isoformat() if ps.created_at else None,
        }
        for ps in PeriodSummary.query.all()
    ]
    snapshot['person_aliases'] = [
        {
            'alias': al.alias,
            'canonical': al.canonical,
            'created_at': al.created_at.isoformat() if al.created_at else None,
        }
        for al in PersonAlias.query.all()
    ]
    pp = UserPsychProfile.query.first()
    snapshot['psych_profile'] = ({
        'profile_json': pp.profile_json,
        'version': pp.version,
        'entries_analyzed': pp.entries_analyzed,
        'updated_at': pp.updated_at.isoformat() if pp.updated_at else None,
    } if pp and pp.profile_json and pp.profile_json != '{}' else None)

    # ── External daily signals (weather…), keyed by (date, source, metric) ──
    snapshot['daily_signals'] = [
        {
            'date': s.date.isoformat(),
            'source': s.source,
            'metric': s.metric,
            'value_num': s.value_num,
            'value_text': s.value_text,
            'updated_at': s.updated_at.isoformat() if s.updated_at else None,
        }
        for s in DailySignal.query.all()
    ]

    return snapshot


# ── Validation ────────────────────────────────────────────────

def _parse_dt(value):
    """Parse an ISO timestamp into a NAIVE UTC datetime.

    Local columns hold naive UTC, and desktop peers serialize them that way —
    but the PWA writes JS `toISOString()`, which is Z-suffixed. fromisoformat
    maps 'Z'/offset forms to *aware* datetimes, and comparing aware vs naive
    raises TypeError — which used to abort the merge of the entire phone
    snapshot the moment both devices had an entry on the same date. Normalize
    everything to naive UTC so every LWW comparison is naive-vs-naive.
    (See docs/sync-spec/SPEC.md §Timestamps.)
    """
    if not value:
        return None
    if isinstance(value, str) and value.endswith(('Z', 'z')):
        # Python 3.10's fromisoformat can't parse a literal 'Z' suffix.
        value = value[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _valid_mood(d: dict) -> bool:
    if not isinstance(d, dict):
        return False
    if not d.get('date'):
        return False
    try:
        date_type.fromisoformat(d['date'])
    except (ValueError, TypeError):
        return False
    # rating may be absent for a pure tombstone, but if present must be int-ish
    if not d.get('deleted'):
        r = d.get('rating')
        if not isinstance(r, int) or not (1 <= r <= 10):
            return False
    return True


# ── Snapshot apply (merge) ────────────────────────────────────

def apply_snapshot(snapshot: dict) -> dict:
    """Merge one peer snapshot into the local DB. Pure additive + LWW.

    Returns per-snapshot stats. Never raises for bad rows — those are
    counted in `skipped_invalid` and ignored.
    """
    stats = {'inserted': 0, 'updated': 0, 'conflicts': 0,
             'chat_inserted': 0, 'skipped_invalid': 0, 'skipped': False,
             'summaries_inserted': 0, 'people_inserted': 0,
             'activities_inserted': 0, 'period_summaries_inserted': 0,
             'aliases_inserted': 0, 'profile_imported': False,
             'signals_inserted': 0, 'signals_updated': 0}

    if not isinstance(snapshot, dict):
        stats['skipped'] = True
        return stats

    remote_device = snapshot.get('device_id', 'unknown')
    if remote_device == get_device_id():
        stats['skipped'] = True
        return stats

    # Remember the peer's human name for the devices panel. Cached in
    # sync_meta because envelope headers stay name-free (they are AAD;
    # adding fields would be a format change) — so names surface only
    # after the first successful merge.
    peer_name = snapshot.get('device_name')
    if peer_name and isinstance(peer_name, str) and remote_device != 'unknown':
        _meta_set(f'peer_name:{remote_device}', peer_name[:60])

    # ── Mood entries ──
    # Local entries whose text this merge replaces or deletes; what the
    # assistant indexed from the old text goes with it (see app/derived.py).
    rewritten: list[int] = []
    for ed in snapshot.get('mood_entries', []):
        if not _valid_mood(ed):
            stats['skipped_invalid'] += 1
            continue
        entry_date = date_type.fromisoformat(ed['date'])
        remote_updated = _parse_dt(ed.get('updated_at'))
        remote_deleted = bool(ed.get('deleted'))

        local = MoodEntry.query.filter_by(date=entry_date).first()

        if local is None:
            # Insert — including tombstones (hidden in UI, needed so the
            # deletion keeps propagating to any not-yet-synced device).
            db.session.add(MoodEntry(
                date=entry_date,
                rating=ed.get('rating') if ed.get('rating') is not None else 1,
                note=ed.get('note'),
                uuid=ed.get('uuid'),
                device_id=ed.get('device_id'),
                deleted=remote_deleted,
                created_at=_parse_dt(ed.get('created_at')) or utcnow(),
                updated_at=remote_updated or utcnow(),
            ))
            stats['inserted'] += 1
            continue

        # Both exist — last-write-wins. Keep local unless remote strictly newer.
        if not remote_updated or (local.updated_at and remote_updated <= local.updated_at):
            continue

        if remote_deleted and not local.deleted:
            local.deleted = True
            local.updated_at = remote_updated
            local.device_id = ed.get('device_id')
            rewritten.append(local.id)
            stats['updated'] += 1
        elif remote_deleted and local.deleted:
            local.updated_at = remote_updated  # converge timestamp only
        else:
            # Remote has a (newer) live version. If it diverges from a live
            # local version, log the losing copy for review.
            content_diff = (local.note != ed.get('note')
                            or local.rating != ed.get('rating'))
            if content_diff and not local.deleted:
                _record_conflict(entry_date, local, ed, remote_device, 'remote')
                stats['conflicts'] += 1
            if local.note != ed.get('note'):
                rewritten.append(local.id)
            local.rating = ed.get('rating') if ed.get('rating') is not None else local.rating
            local.note = ed.get('note')
            local.deleted = False
            local.updated_at = remote_updated
            local.device_id = ed.get('device_id')
            stats['updated'] += 1

    if rewritten:
        from app.derived import forget_derived
        forget_derived(rewritten)

    # ── Chat messages (append-only by uuid) ──
    # If this device has cleared its chat history, drop any peer messages
    # dated before that point so they can't silently reappear. New
    # messages exchanged after the clear keep syncing normally.
    chat_cleared_at = _parse_dt(_meta_get('chat_cleared_at'))
    for md in snapshot.get('chat_messages', []):
        uuid = md.get('uuid')
        role = md.get('role')
        content = md.get('content')
        if not uuid or role is None or content is None:
            continue
        msg_created = _parse_dt(md.get('created_at'))
        if chat_cleared_at and msg_created and msg_created < chat_cleared_at:
            continue
        if not ChatMessage.query.filter_by(uuid=uuid).first():
            db.session.add(ChatMessage(
                role=role, content=content, uuid=uuid,
                device_id=md.get('device_id'),
                created_at=msg_created or utcnow(),
            ))
            stats['chat_inserted'] += 1

    # ── Profile (last-write-wins) ──
    pd = snapshot.get('user_profile')
    if pd and pd.get('updated_at'):
        remote_ts = _parse_dt(pd['updated_at'])
        local_p = UserProfile.query.first()
        if remote_ts and local_p and (not local_p.updated_at or remote_ts > local_p.updated_at):
            if pd.get('username'):
                local_p.username = pd['username']
            if pd.get('email') is not None:
                local_p.email = pd['email']
            if pd.get('birthdate'):
                try:
                    local_p.birthdate = date_type.fromisoformat(pd['birthdate'])
                except (ValueError, TypeError):
                    pass
            local_p.updated_at = remote_ts

    # ── Derived AI data (strictly additive — never overwrites local) ──
    _merge_derived(snapshot, stats)

    db.session.commit()
    return stats


def _merge_derived(snapshot: dict, stats: dict) -> None:
    """Merge the LLM-derived AI data from a peer snapshot.

    Strictly additive: a derived row is imported only where the local DB has
    nothing for that entry/key, so a device never loses summaries/people/etc.
    it computed itself — it only gains coverage for entries a peer processed
    first. The lone exception is the single psychological profile, where the
    version that analysed MORE entries is adopted (it's a regenerable summary,
    and more entries = strictly more complete — no user data is lost).

    Keyed by entry UUID (resolved to the local id here), since the local
    autoincrement entry id differs between devices. Runs inside the caller's
    transaction; the caller commits.
    """
    # uuid -> local entry id. Autoflush makes entries just inserted by the
    # mood-entry merge visible here, so peer-only days get their derived data.
    uuid_to_id = {e.uuid: e.id for e in MoodEntry.query.all() if e.uuid}

    # entry_summaries — one per entry; import only where local has none.
    have_summary = {
        r.entry_id for r in EntrySummary.query.with_entities(EntrySummary.entry_id).all()
    }
    for sd in snapshot.get('entry_summaries', []):
        if not isinstance(sd, dict):
            continue
        eid = uuid_to_id.get(sd.get('entry_uuid'))
        if eid is None or eid in have_summary:
            continue
        db.session.add(EntrySummary(
            entry_id=eid, summary=sd.get('summary'), themes=sd.get('themes'),
            created_at=_parse_dt(sd.get('created_at')) or utcnow(),
        ))
        have_summary.add(eid)
        stats['summaries_inserted'] += 1

    # entry_people / entry_activities — a per-entry SET. If the local DB has
    # any rows for an entry we keep them all; otherwise import the peer's set.
    # `have_*` is the pre-snapshot state, so all of a peer-only entry's rows
    # get in (we don't add the eid mid-loop).
    have_people = {
        r.entry_id for r in EntryPerson.query.with_entities(EntryPerson.entry_id).all()
    }
    for pd2 in snapshot.get('entry_people', []):
        if not isinstance(pd2, dict):
            continue
        eid = uuid_to_id.get(pd2.get('entry_uuid'))
        mention = (pd2.get('mention') or '').strip()
        tone = pd2.get('tone')
        if eid is None or eid in have_people or not mention:
            continue
        if tone not in ('positive', 'neutral', 'negative'):
            continue
        db.session.add(EntryPerson(entry_id=eid, mention=mention, tone=tone))
        stats['people_inserted'] += 1

    have_acts = {
        r.entry_id for r in EntryActivity.query.with_entities(EntryActivity.entry_id).all()
    }
    for ad in snapshot.get('entry_activities', []):
        if not isinstance(ad, dict):
            continue
        eid = uuid_to_id.get(ad.get('entry_uuid'))
        activity = (ad.get('activity') or '').strip()
        if eid is None or eid in have_acts or not activity:
            continue
        db.session.add(EntryActivity(entry_id=eid, activity=activity))
        stats['activities_inserted'] += 1

    # period_summaries — keyed by period_key (device-independent).
    have_periods = {
        r.period_key for r in PeriodSummary.query.with_entities(PeriodSummary.period_key).all()
    }
    for psd in snapshot.get('period_summaries', []):
        if not isinstance(psd, dict):
            continue
        key = psd.get('period_key')
        if not key or key in have_periods:
            continue
        db.session.add(PeriodSummary(
            period_type=psd.get('period_type') or 'month',
            period_key=key, summary=psd.get('summary'),
            avg_rating=psd.get('avg_rating'), entry_count=psd.get('entry_count'),
            created_at=_parse_dt(psd.get('created_at')) or utcnow(),
        ))
        have_periods.add(key)
        stats['period_summaries_inserted'] += 1

    # person_aliases — keyed by alias (unique, device-independent).
    have_aliases = {
        r.alias for r in PersonAlias.query.with_entities(PersonAlias.alias).all()
    }
    for al in snapshot.get('person_aliases', []):
        if not isinstance(al, dict):
            continue
        alias = (al.get('alias') or '').strip()
        canonical = (al.get('canonical') or '').strip()
        if not alias or not canonical or alias in have_aliases:
            continue
        db.session.add(PersonAlias(
            alias=alias, canonical=canonical,
            created_at=_parse_dt(al.get('created_at')) or utcnow(),
        ))
        have_aliases.add(alias)
        stats['aliases_inserted'] += 1

    # psych_profile — single row; adopt the peer's only if it analysed MORE
    # entries (regenerable summary, more entries = strictly more complete).
    pp = snapshot.get('psych_profile')
    if isinstance(pp, dict) and pp.get('profile_json'):
        remote_analyzed = pp.get('entries_analyzed') or 0
        local_pp = UserPsychProfile.query.first()
        if local_pp is None:
            db.session.add(UserPsychProfile(
                profile_json=pp['profile_json'],
                version=pp.get('version') or 1,
                entries_analyzed=remote_analyzed,
                updated_at=_parse_dt(pp.get('updated_at')) or utcnow(),
            ))
            stats['profile_imported'] = True
        elif remote_analyzed > (local_pp.entries_analyzed or 0):
            local_pp.profile_json = pp['profile_json']
            local_pp.version = max(local_pp.version or 0, pp.get('version') or 0)
            local_pp.entries_analyzed = remote_analyzed
            local_pp.updated_at = _parse_dt(pp.get('updated_at')) or utcnow()
            stats['profile_imported'] = True

    # daily_signals — keyed by (date, source, metric); insert, else
    # last-write-wins by updated_at (a re-fetch can correct a value).
    for sg in snapshot.get('daily_signals', []):
        if not isinstance(sg, dict):
            continue
        try:
            sig_date = date_type.fromisoformat(sg.get('date'))
        except (ValueError, TypeError):
            continue
        source = sg.get('source')
        metric = sg.get('metric')
        if not source or not metric:
            continue
        remote_updated = _parse_dt(sg.get('updated_at'))
        local_sig = DailySignal.query.filter_by(
            date=sig_date, source=source, metric=metric).first()
        if local_sig is None:
            db.session.add(DailySignal(
                date=sig_date, source=source, metric=metric,
                value_num=sg.get('value_num'), value_text=sg.get('value_text'),
                updated_at=remote_updated or utcnow(),
            ))
            stats['signals_inserted'] += 1
        elif remote_updated and (not local_sig.updated_at
                                 or remote_updated > local_sig.updated_at):
            local_sig.value_num = sg.get('value_num')
            local_sig.value_text = sg.get('value_text')
            local_sig.updated_at = remote_updated
            stats['signals_updated'] += 1


def _record_conflict(entry_date, local_entry, remote_data, remote_device, winner):
    db.session.add(SyncConflict(
        entry_date=entry_date,
        local_note=local_entry.note,
        local_rating=local_entry.rating,
        remote_note=remote_data.get('note'),
        remote_rating=remote_data.get('rating'),
        remote_device=remote_device,
        winner=winner,
        resolved_at=utcnow(),
    ))


def cleanup_old_conflicts(days: int = 30):
    cutoff = utcnow() - timedelta(days=days)
    SyncConflict.query.filter(SyncConflict.resolved_at < cutoff).delete()
    db.session.commit()


# ── Pull / push via backend ───────────────────────────────────

def pull_peers(backend, names: list[str] | None = None,
               before_first_merge=None, ignore_hashes: bool = False) -> dict:
    """Read & merge every peer snapshot from the backend.

    Every failure path counts into `errors` AND records the blob name in
    `error_files` — a skipped peer means that device's changes silently stop
    arriving, so the caller must be able to tell the user *which* snapshot
    is stuck instead of reporting "everything is up to date".

    Change detection: the SHA-256 of each successfully merged blob is kept
    in sync_meta (`peer_hash:<name>`), so an unchanged blob is skipped
    before any JSON parse / decrypt / merge — 99% of periodic cycles do no
    DB work at all. The hash is recorded ONLY after a successful merge, so
    every failure path retries on the next cycle. `ignore_hashes=True`
    (the manual Import button) re-merges everything — the escape hatch when
    local data was changed outside the app. `before_first_merge` is called
    once, right before the first actual merge (the pre-sync backup hook —
    no changes, no backup churn).
    """
    own_device = get_device_id()
    total: dict[str, Any] = {
        'files': 0, 'inserted': 0, 'updated': 0, 'conflicts': 0,
        'chat_inserted': 0, 'skipped_invalid': 0, 'errors': 0,
        'error_files': [], 'peers_unchanged': 0, 'locked': 0,
        'key_mismatch': 0, 'unreachable': 0}

    def _record_error(name: str):
        total['errors'] += 1
        total['error_files'].append(name)

    merged_anything = False
    vk = sync_vault.get_vault_key()
    # Which key a remembered failure was judged with: a blob this key could
    # not open is worth downloading again only once the blob or the key
    # changes (unlocking, pairing, a re-sealed vault).
    key_fp = hashlib.sha256(vk).hexdigest()[:16] if vk else 'locked'
    own_name = _own_snapshot_filename()
    if names is None:
        names = backend.list_files()
    version_of = getattr(backend, 'version', None)
    for name in names:
        if name == sync_vault.VAULT_FILENAME:   # wrapped-key file, not a snapshot
            continue
        if name == own_name:                    # our own blob — never merged
            continue
        # The listing's change token, when the backend has one: an unchanged
        # blob is skipped without downloading it (see SyncBackend.version).
        tag = version_of(name) if version_of else None
        if tag and not ignore_hashes:
            if _meta_get(f'peer_tag:{name}') == tag:
                total['peers_unchanged'] += 1
                continue
            failed = _meta_get(f'peer_fail:{name}')
            if failed and failed.startswith(f'{tag}|{key_fp}|'):
                # Still the same blob we could not read with the same key:
                # report it again — the user must keep seeing it — but spare
                # the download and the log line every two minutes.
                kind = failed.rsplit('|', 1)[1]
                _record_error(name)
                if kind in ('locked', 'key_mismatch'):
                    total[kind] += 1
                continue

        def _remember_failure(kind: str) -> None:
            if tag:
                _meta_set(f'peer_fail:{name}', f'{tag}|{key_fp}|{kind}')

        try:
            text = backend.read(name)
        except Exception as exc:
            # Listed a moment ago, and now it cannot be fetched: that
            # device's changes did not arrive this cycle, and the report has
            # to say so. Nothing is remembered about the failure — it says
            # nothing about the blob, so the next cycle simply tries again.
            log.warning('Sync: could not download %s: %s', name, exc)
            _record_error(name)
            total['unreachable'] += 1
            continue
        if text is None:
            continue                            # removed since the listing
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        if not ignore_hashes and _meta_get(f'peer_hash:{name}') == digest:
            total['peers_unchanged'] += 1
            if tag:
                _meta_set(f'peer_tag:{name}', tag)
            continue
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, ValueError) as exc:
            log.warning('Sync: skipping unreadable %s: %s', name, exc)
            _record_error(name)
            _remember_failure('unreadable')
            continue

        # Dual-read for migration: a blob is either an encrypted envelope or
        # a legacy plaintext snapshot. Decrypt the former, read the latter
        # as-is, so a mixed fleet (some devices migrated, some not) still
        # converges.
        if sync_vault.is_envelope(obj):
            if obj.get('device') == own_device:     # our own encrypted blob
                continue
            if vk is None:                           # locked: can't read peers
                log.warning('Sync: %s is encrypted but no vault key — skipping', name)
                _record_error(name)
                # Counted separately so the UI can say the actionable thing
                # ("enter the passphrase") instead of a generic error.
                total['locked'] += 1
                _remember_failure('locked')
                continue
            try:
                snapshot = sync_crypto.open_envelope(text, vk)
            except Exception as exc:
                # We DO hold a key and it doesn't open this peer's blob: the
                # two devices were set up with different keys in one folder.
                # Counted apart from generic errors because the fix is
                # specific — pair the devices, or unlock with this folder's
                # passphrase — and because the blob that looks broken is the
                # peer's while the wrong key may well be ours.
                log.error('Sync: cannot decrypt %s (key mismatch?): %s', name, exc)
                _record_error(name)
                total['key_mismatch'] += 1
                _remember_failure('key_mismatch')
                continue
        else:
            snapshot = obj
            # Skip our own snapshot by content (robust across naming changes).
            if snapshot.get('device_id') == own_device:
                continue
        if not merged_anything and before_first_merge is not None:
            # First blob that will actually be merged this cycle — take the
            # safety backup NOW, before local data is modified.
            merged_anything = True
            try:
                before_first_merge()
            except Exception as exc:
                log.warning('Sync: before_first_merge hook failed: %s', exc)
        try:
            s = apply_snapshot(snapshot)
        except Exception as exc:
            log.error('Sync: apply_snapshot(%s) failed: %s', name, exc)
            db.session.rollback()
            _record_error(name)
            continue
        # Merge succeeded (or was a self-snapshot no-op) — remember the blob
        # hash so the next cycle skips it until the peer writes new content,
        # and its listing tag so the next cycle need not even download it.
        _meta_set(f'peer_hash:{name}', digest)
        if tag:
            _meta_set(f'peer_tag:{name}', tag)
        _meta_del(f'peer_fail:{name}')
        if s.get('skipped'):
            continue
        total['files'] += 1
        for k in ('inserted', 'updated', 'conflicts', 'chat_inserted', 'skipped_invalid'):
            total[k] += s.get(k, 0)
    return total


def _snapshot_content_hash(snapshot: dict) -> str:
    """Stable digest of a snapshot's CONTENT — what the push-skip compares.

    `generated_at` changes on every build and the sealed envelope has a
    random nonce, so both are useless for change detection; hash the
    canonical body instead. The encryption flag is mixed in so toggling
    encryption forces a re-push (same content, but the cloud must switch
    from plaintext to envelope).
    """
    body = {k: v for k, v in snapshot.items() if k != 'generated_at'}
    body['_encrypted'] = sync_vault.is_encryption_enabled()
    return hashlib.sha256(sync_crypto.canonical_json(body)).hexdigest()


def push_snapshot(backend, skip_unchanged: bool = False,
                  listed_names: list[str] | None = None) -> bool:
    """Write our full snapshot to the backend, atomically.

    With encrypted sync on, the snapshot is sealed into an envelope so the
    cloud only ever sees ciphertext. If encryption is on but the vault is
    locked (no key), we **refuse to push** rather than leak plaintext.

    `skip_unchanged` (the periodic cycle) compares the snapshot's content
    hash with the last successfully pushed one and skips the upload when
    nothing changed — otherwise the cloud client re-syncs an identical blob
    every 2 minutes. Guard rails: the skip only applies when our blob is
    still present in `listed_names` (someone cleaning the cloud folder must
    not leave us silently un-pushed forever), and manual Export always
    pushes (no skip_unchanged).
    """
    snapshot = build_snapshot()
    digest = _snapshot_content_hash(snapshot)
    if (skip_unchanged and listed_names is not None
            and _own_snapshot_filename() in listed_names
            and _meta_get('last_push_hash') == digest):
        log.debug('Sync: push skipped — snapshot unchanged')
        return True
    if sync_vault.is_encryption_enabled():
        vk = sync_vault.get_vault_key()
        if vk is None:
            log.error('Sync: encryption is on but the vault is locked — '
                      'refusing to push plaintext')
            return False
        text = sync_crypto.seal_envelope(
            snapshot, vk,
            device=snapshot['device_id'],
            snapshot_version=snapshot['snapshot_version'],
            written_at=snapshot['generated_at'])
    else:
        text = json.dumps(snapshot, ensure_ascii=False, indent=2)
    try:
        backend.write_atomic(_own_snapshot_filename(), text)
        _meta_set('last_push_hash', digest)
        return True
    except Exception as exc:
        log.error('Sync: failed to write own snapshot: %s', exc)
        return False


# ── Full sync ─────────────────────────────────────────────────

def full_sync(app) -> dict:
    """One safe sync cycle: (backup →) pull peers → push own snapshot.

    Change-detection keeps the idle cycle cheap: unchanged peer blobs are
    skipped by hash, the pre-sync backup is taken lazily — only right
    before the first blob that will actually merge — and the push is
    skipped when our own snapshot content hasn't changed.
    """
    with _sync_lock:
        with app.app_context():
            backend = _current_backend()
            if backend is None:
                return {'error': 'Sync not configured'}

            # Safety net BEFORE any local data is touched — but only when
            # something will actually merge (own rotation pool; see
            # app.backup.presync_backup). pull_peers calls this at most once.
            def _presync():
                try:
                    from app.backup import presync_backup
                    presync_backup(app)
                except Exception as exc:
                    log.warning('Pre-sync backup failed: %s', exc)

            names = backend.list_files()
            import_stats = pull_peers(backend, names=names,
                                      before_first_merge=_presync)
            push_ok = push_snapshot(backend, skip_unchanged=True,
                                    listed_names=names)
            _set_last_sync(utcnow())
            import_stats['push_ok'] = push_ok
            _record_sync_report(import_stats, push_ok)

            if import_stats.get('files'):
                cleanup_old_conflicts()
            if import_stats.get('inserted') or import_stats.get('updated'):
                _trigger_reprocessing(app)

            # Idle cycles (everything skipped by hash) log at DEBUG so the
            # every-2-minutes heartbeat doesn't flood the file.
            if import_stats.get('files') or import_stats.get('errors'):
                log.info('Sync complete: %s', import_stats)
            else:
                log.debug('Sync complete (no changes): %s', import_stats)
            return import_stats


def export_now(app) -> bool:
    """Manual push only.

    Serialised on the same lock as full_sync: two unsynchronised writers of
    the device blob (a save-triggered push racing the periodic cycle's push)
    collided on the backend's temp file and one write failed outright. On a
    busy lock we skip instead of blocking the request thread — the entry is
    already committed, so the running cycle's own push includes it.
    """
    if not _sync_lock.acquire(timeout=_LOCK_TIMEOUT_S):
        log.info('export_now: sync cycle in progress — it will push our state')
        return False
    try:
        with app.app_context():
            backend = _current_backend()
            if backend is None:
                return False
            return push_snapshot(backend)
    finally:
        _sync_lock.release()


# ── Deferred push ─────────────────────────────────────────────
#
# Saving a day used to upload the whole snapshot inside the request handler,
# so the Save button sat there for as long as a megabyte of ciphertext took
# to reach the cloud — seconds, all of it network: building and sealing the
# snapshot measures at 59 ms. The upload now happens on a worker thread and
# the request returns as soon as the entry is committed.
#
# The catch is how the app is actually used: open it at the end of the day,
# write, save, quit. The window's close handler ends the process with
# os._exit(), which gives no thread the chance to finish anything, so
# deferring the upload on its own would simply lose it until the next
# launch. `flush_pending_push` is the other half of this: the close path
# waits for the worker before the process dies. The wait is invisible —
# the window is already gone by then.

_push_wanted = False           # a save is committed that the cloud lacks
_push_busy = False             # a worker is mid-upload
_push_cv = threading.Condition()
_push_thread: threading.Thread | None = None

# A cycle holds the lock for seconds, not minutes. Three tries at
# _LOCK_TIMEOUT_S each is far past any healthy case; beyond that the
# periodic cycle and the next launch's sync are the safety net.
_PUSH_LOCK_ATTEMPTS = 3


def request_push(app) -> None:
    """Ask for our snapshot to reach the cloud soon. Returns immediately.

    Calls coalesce: the worker lowers the flag *before* it builds the
    snapshot, so a save landing mid-upload raises it again and earns its own
    push. Nothing committed can be silently missed — which the old
    save-time path could not promise, because on a busy lock it dropped the
    push and trusted the running cycle to have built its snapshot after the
    commit. Whether it had was a matter of timing.
    """
    global _push_wanted, _push_thread
    with _push_cv:
        _push_wanted = True
        if _push_thread is not None and _push_thread.is_alive():
            _push_cv.notify_all()
            return
        _push_thread = threading.Thread(
            target=_push_worker, args=(app,), daemon=True, name='sync-push')
        _push_thread.start()


def _push_worker(app) -> None:
    global _push_wanted, _push_busy, _push_thread

    def _stand_down():
        global _push_wanted, _push_busy, _push_thread
        _push_wanted = False
        _push_busy = False
        _push_thread = None
        _push_cv.notify_all()

    attempts = 0
    while True:
        with _push_cv:
            if not _push_wanted:
                # Exiting and clearing the handle happen together under the
                # lock, so a request arriving now either sees this thread
                # alive (and it re-checks the flag before leaving) or sees
                # None and starts a fresh one. Never neither.
                _stand_down()
                return
            _push_wanted = False
            _push_busy = True

        if not _sync_lock.acquire(timeout=_LOCK_TIMEOUT_S):
            attempts += 1
            with _push_cv:
                _push_wanted = True          # still owed
                if attempts >= _PUSH_LOCK_ATTEMPTS:
                    log.warning('Deferred push: sync stayed busy, leaving it '
                                'to the periodic cycle')
                    _stand_down()
                    return
            continue

        attempts = 0
        try:
            with app.app_context():
                backend = _current_backend()
                if backend is not None:
                    push_snapshot(backend)
        except Exception:
            log.warning('Deferred push failed; the periodic cycle will retry',
                        exc_info=True)
        finally:
            _sync_lock.release()


def flush_pending_push(timeout_s: float = 8.0) -> bool:
    """Wait for any owed push to finish. True if the cloud is caught up.

    Called on the way out of the app. False means we gave up waiting: the
    entry is committed locally either way, and the next launch pushes it —
    late propagation, never lost data.
    """
    deadline = time.monotonic() + timeout_s
    with _push_cv:
        while _push_wanted or _push_busy:
            left = deadline - time.monotonic()
            if left <= 0:
                log.info('Shutdown: giving up on the pending push after %.0fs',
                         timeout_s)
                return False
            _push_cv.wait(left)
    return True


def import_now(app) -> dict:
    """Manual pull only.

    Serialised on the sync lock: two threads applying peer snapshots
    concurrently could double-insert the same date (UNIQUE violation aborts
    the whole snapshot) or duplicate derived rows (entry_people has no
    unique constraint).
    """
    if not _sync_lock.acquire(timeout=_LOCK_TIMEOUT_S):
        return {'error': 'Sync is already running — try again in a moment'}
    try:
        with app.app_context():
            backend = _current_backend()
            if backend is None:
                return {'error': 'Sync not configured'}
            # Manual Import deliberately ignores the change-detection
            # hashes: it's the escape hatch that re-merges everything,
            # e.g. after local data was modified outside the app.
            stats = pull_peers(backend, ignore_hashes=True)
            if stats.get('inserted') or stats.get('updated'):
                _trigger_reprocessing(app)
            _set_last_sync(utcnow())
            return stats
    finally:
        _sync_lock.release()


def test_connection(mode: str, folder: str = '', url: str = '',
                    username: str = '', password: str = '') -> str | None:
    """Return None if the backend is reachable & writable, else an error."""
    backend = make_backend(mode, folder=folder, url=url,
                           username=username, password=password)
    if backend is None:
        return 'Nothing configured'
    return backend.health_check()


def _trigger_reprocessing(app):
    if 'assistant' in app.config.get('ACTIVE_MODULES', []):
        try:
            from app.modules.assistant.background import sync_missing_async
            sync_missing_async(app)
        except Exception as exc:
            log.warning('Post-sync reprocessing failed: %s', exc)


# ── Devices panel ─────────────────────────────────────────────

def list_peer_devices(backend) -> list[dict]:
    """Metadata of every device blob in the sync folder.

    Powers the "did my devices actually meet?" panel: after setting up a
    phone there was no way to see whether it ever wrote into the folder.
    Reads only the PLAINTEXT parts — the envelope routing header or a
    legacy snapshot's top-level fields — and never decrypts, so it works
    even while the vault is locked.
    """
    own = get_device_id()
    devices: list[dict] = []
    for name in backend.list_files():
        if not (name.startswith('device_') and name.endswith('.json')):
            continue
        try:
            text = backend.read(name)
            if text is None:
                continue                        # removed since the listing
            obj = json.loads(text)
        except Exception as exc:
            # Present but not downloadable, or not JSON: the device is in
            # the folder, and the panel should show it rather than hide it.
            log.debug('Sync: device blob %s is unreadable: %s', name, exc)
            devices.append({'file': name, 'device_id': None, 'name': None,
                            'written_at': None, 'encrypted': False,
                            'is_self': False, 'unreadable': True})
            continue
        if sync_vault.is_envelope(obj):
            dev, written, enc = obj.get('device'), obj.get('written_at'), True
            # Envelope headers carry no name (AAD-bound format); use the
            # name cached from the last successful merge, if any.
            display = _meta_get(f'peer_name:{dev}') if dev else None
        else:
            dev, written, enc = obj.get('device_id'), obj.get('generated_at'), False
            display = obj.get('device_name') or (
                _meta_get(f'peer_name:{dev}') if dev else None)
        is_self = bool(dev) and dev == own
        if is_self:
            display = device_display_name()
        devices.append({
            'file': name,
            'device_id': dev,
            'name': display,
            'written_at': written,
            'encrypted': enc,
            'is_self': is_self,
            'unreadable': False,
        })

    def _epoch(d: dict) -> float:
        dt = _parse_dt(d.get('written_at'))
        return dt.timestamp() if dt else 0.0

    devices.sort(key=lambda d: (not d['is_self'], -_epoch(d)))
    return devices


def remove_peer_device(backend, device_id: str) -> bool:
    """Remove a device's snapshot from the sync folder.

    "Removing" here is exactly what a shared folder can express: the blob is
    deleted and this computer forgets the device's merge bookkeeping. There
    is no per-device credential to revoke — every participant holds the same
    folder and (when encrypted) the same vault key — so a device that is
    still alive and syncing will simply push itself back. The UI says as
    much: to disconnect a device for good, turn sync off on that device (or
    rotate the passphrase for an encrypted folder).

    Returns True when a blob was found and deleted.
    """
    own = get_device_id()
    if not device_id or device_id == own:
        return False    # the sync page has "disconnect" for this computer
    removed = False
    for name in backend.list_files():
        if not (name.startswith('device_') and name.endswith('.json')):
            continue
        text = backend.read(name)
        if text is None:
            continue
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            continue
        dev = obj.get('device') if sync_vault.is_envelope(obj) else obj.get('device_id')
        if dev != device_id:
            continue
        backend.delete(name)
        for key in ('peer_hash', 'peer_tag', 'peer_fail'):
            _meta_del(f'{key}:{name}')
        removed = True
    if removed:
        _meta_del(f'peer_name:{device_id}')
    return removed


# ── Periodic auto-sync ────────────────────────────────────────

def schedule_periodic_sync(app, interval_seconds: int = 120) -> None:
    global _sync_timer

    def _run():
        global _sync_timer
        try:
            configured = False
            with app.app_context():
                configured = is_sync_configured()
            if configured:
                full_sync(app)
        except Exception as exc:
            log.debug('Periodic sync skipped: %s', exc)
        _sync_timer = threading.Timer(interval_seconds, _run)
        _sync_timer.daemon = True
        _sync_timer.start()

    _sync_timer = threading.Timer(interval_seconds, _run)
    _sync_timer.daemon = True
    _sync_timer.start()
    log.info('Periodic sync scheduled every %d seconds', interval_seconds)

# index.life — Local mood diary
# https://github.com/CryptoNerf/index-life-local
# Copyright (C) 2026 Émile Alexanyan
#
# Licensed under AGPL-3.0 with additional terms per Section 7
# (preservation of author attribution, no misrepresentation of
# origin). See LICENSE and COPYRIGHT at the root of this project.
"""The device-local key/value store (the `sync_meta` table).

Holds what belongs to this device and never travels in a snapshot: the
device id, the sync target and its credentials, the vault key, weather
settings, change-detection marks. Five modules each carried their own copy
of these three functions; one of the copies committed and another did not,
which is the kind of difference that only shows when it bites.
"""
from app import db
from app.models import SyncMeta


def meta_get(key: str) -> str | None:
    row = db.session.get(SyncMeta, key)
    return row.value if row else None


def meta_set(key: str, value: str, *, commit: bool = True) -> None:
    """Store a value. `commit=False` leaves it to the caller's transaction."""
    row = db.session.get(SyncMeta, key)
    if row:
        row.value = value
    else:
        db.session.add(SyncMeta(key=key, value=value))
    if commit:
        db.session.commit()


def meta_del(key: str, *, commit: bool = True) -> None:
    row = db.session.get(SyncMeta, key)
    if row:
        db.session.delete(row)
        if commit:
            db.session.commit()

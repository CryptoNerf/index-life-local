# index.life — Local mood diary
# https://github.com/CryptoNerf/index-life-local
# Copyright (C) 2026 Émile Alexanyan
#
# Licensed under AGPL-3.0 with additional terms per Section 7
# (preservation of author attribution, no misrepresentation of
# origin). See LICENSE and COPYRIGHT at the root of this project.
"""Customization module routes — settings page and JSON API.

Save / reset endpoints are kept tiny and synchronous (no background
work, no LLM, no heavy I/O) so they can hold the SQLite write lock
for only a few milliseconds. The single-row UserCustomization table
is upserted in-place.
"""
import json
import os
import re
import secrets
from datetime import datetime
from app.timeutil import utcnow
from pathlib import Path

from flask import (
    jsonify, render_template, request, send_from_directory, abort,
)

from app import db
from app.models import UserCustomization

from . import bp, uploads_dir
from .defaults import DEFAULTS, merge_with_defaults
from . import cube_symbols as _cube_symbols


# ── Validation ────────────────────────────────────────────────

# Accept #rgb, #rrggbb, rgb()/rgba(), or 'transparent'/'none'.  Anything
# unusual is rejected — the JS UI only ever submits well-formed values,
# so this is mainly a defence against direct API misuse.
_HEX_RE = re.compile(r'^#([0-9a-f]{3}|[0-9a-f]{6})$', re.I)
_RGB_RE = re.compile(
    r'^rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*'
    r'(?:,\s*(?:0|1|0?\.\d+)\s*)?\)$', re.I,
)


def _is_valid_color(value: str) -> bool:
    if not isinstance(value, str):
        return False
    v = value.strip().lower()
    if v in ('transparent', 'none'):
        return True
    if _HEX_RE.match(v):
        return True
    if _RGB_RE.match(v):
        return True
    return False


# Keys treated as colors (validated as CSS color); everything else is
# subject to per-key validation below.
_COLOR_KEYS = {
    'bg-color', 'text-color', 'text-muted', 'heading-color', 'brand-color',
    'cube-filled-color', 'cube-empty-color', 'cube-border-color',
    'cube-today-color',
    # Stops of the "colour the day by its rating" scale.
    'cube-scale-low', 'cube-scale-mid', 'cube-scale-high',
    'chart-color', 'chart-grid-color',
    'neural-node-color', 'neural-node-active-color',
    'neural-edge-color', 'neural-glow-color', 'neural-canvas-bg',
    'bg-gradient-from', 'bg-gradient-to',
    'mosaic-empty-color', 'mosaic-empty-grad-from', 'mosaic-empty-grad-to',
    # Chat avatar (AI psychologist) — colour + gradient endpoints.
    'avatar-color', 'avatar-gradient-from', 'avatar-gradient-to',
    # Computed at bg-image upload time so auto-invert can choose
    # white/black text against a sampled image. Stored as a regular
    # colour string so it survives DB round-trips like every other
    # colour setting.
    'bg-image-avg-color',
    # Cards.
    'card-bg-color', 'card-border-color', 'card-text-color',
}

# Per-chart color keys are pulled in programmatically from the schema.
from .chart_schema import ALL_CONTROLS as _CHART_CONTROLS  # noqa: E402
for _key, _ctrl in _CHART_CONTROLS.items():
    if _ctrl['type'] == 'color':
        _COLOR_KEYS.add(_key)


# Angle: e.g. '180deg', '45deg'. We only accept integer degrees.
_ANGLE_RE = re.compile(r'^-?\d{1,3}deg$')

# Length: '0px', '12px', '0.5rem' etc. — restrictive set sufficient for blur.
_LENGTH_RE = re.compile(r'^\d{1,3}(px|rem)$')

# Filename is whatever upload_image returned: a UUID-ish hex token + ext.
# Keep this strict — the value is concatenated into a URL.
_FILENAME_RE = re.compile(r'^[a-f0-9]{16,}\.(jpg|jpeg|png|webp|gif)$', re.I)


def _is_valid_bg_type(value: str) -> bool:
    return value in ('color', 'gradient', 'image')


def _is_valid_angle(value: str) -> bool:
    return bool(isinstance(value, str) and _ANGLE_RE.match(value.strip()))


def _is_valid_filename(value: str) -> bool:
    if not isinstance(value, str):
        return False
    if value == '':
        return True
    return bool(_FILENAME_RE.match(value.strip()))


def _is_valid_length(value: str) -> bool:
    return bool(isinstance(value, str) and _LENGTH_RE.match(value.strip()))


def _is_valid_unit_interval(value: str) -> bool:
    """0..1 string."""
    try:
        f = float(value)
        return 0.0 <= f <= 1.0
    except (TypeError, ValueError):
        return False


def _is_valid_font_id(value: str) -> bool:
    from .fonts_catalog import VALID_FONT_IDS
    return value in VALID_FONT_IDS


_FONT_FILENAME_RE = re.compile(r'^[a-f0-9]{16,}\.(ttf|otf|woff|woff2)$', re.I)


def _is_valid_font_filename(value: str) -> bool:
    if not isinstance(value, str):
        return False
    if value == '':
        return True
    return bool(_FONT_FILENAME_RE.match(value.strip()))


def _is_valid_bool_str(value: str) -> bool:
    return value in ('true', 'false')


def _is_valid_mosaic_mode(value: str) -> bool:
    return value in ('color', 'gradient', 'image')


def _is_valid_gradient_shape(value: str) -> bool:
    """linear | radial — used by both bg and avatar gradients."""
    return value in ('linear', 'radial')


# px length restricted to 1..4 with optional decimal (e.g. '1.6px').
_LINE_WIDTH_RE = re.compile(r'^[1-4](?:\.\d)?px$')


def _is_valid_line_width(value: str) -> bool:
    return bool(isinstance(value, str) and _LINE_WIDTH_RE.match(value.strip()))




# Per-key validators. Only keys present here are accepted by /api/save.
# All callables share the same `(value: str) -> bool` signature.
_VALIDATORS = {k: _is_valid_color for k in _COLOR_KEYS}
_VALIDATORS.update({
    'bg-type':            _is_valid_bg_type,
    'bg-gradient-angle':  _is_valid_angle,
    'bg-gradient-shape':  _is_valid_gradient_shape,  # linear|radial
    'bg-image-filename':  _is_valid_filename,
    'bg-image-blur':      _is_valid_length,
    'bg-image-opacity':   _is_valid_unit_interval,
    'font-body-id':       _is_valid_font_id,
    'font-heading-id':    _is_valid_font_id,
    'custom-font-filename': _is_valid_font_filename,
    'notes-use-body-font': _is_valid_bool_str,
    'auto-invert-text':    _is_valid_bool_str,
    'cube-scale-enabled':     _is_valid_bool_str,
    'cube-symbols-enabled':   _is_valid_bool_str,
    'cube-symbols':           _cube_symbols.is_valid,
    'cube-symbols-hide-fill': _is_valid_bool_str,
    'card-bg-mode':           lambda v: v in ('page', 'color'),
    'card-bg-opacity':        _is_valid_unit_interval,
    'mosaic-enabled':         _is_valid_bool_str,
    'mosaic-filled-filename': _is_valid_filename,
    'mosaic-empty-mode':      _is_valid_mosaic_mode,
    'mosaic-empty-filename':  _is_valid_filename,
    'mosaic-empty-grad-angle': _is_valid_angle,
    # Chat avatar (AI psychologist) — non-colour keys. Colour endpoints
    # are in _COLOR_KEYS above and get _is_valid_color from the bulk add.
    'avatar-type':            _is_valid_bg_type,      # color|gradient|image
    'avatar-gradient-angle':  _is_valid_angle,
    'avatar-gradient-shape':  _is_valid_gradient_shape,  # linear|radial
    'avatar-image-filename':  _is_valid_filename,
})

# Per-chart controls: validator inferred from `type` in the schema.
# Keeping this in sync manually with the schema is bug-prone; this
# loop derives validators from the schema, so adding a new key in
# `chart_schema.py` makes it valid at /api/save automatically.
for _ctrl in _CHART_CONTROLS.values():
    _t = _ctrl['type']
    if _t == 'color':
        _VALIDATORS[_ctrl['key']] = _is_valid_color
    elif _t == 'slider':
        _VALIDATORS[_ctrl['key']] = _is_valid_line_width
    elif _t == 'unit':
        _VALIDATORS[_ctrl['key']] = _is_valid_unit_interval

def _is_acceptable(key, value) -> bool:
    """A known key with a value its validator passes.

    Every setting is a string. The type is checked here, once, because the
    validators assume it: a list sent for a font id reached `value in <set>`
    and came back as an internal error instead of a rejected key.
    """
    validator = _VALIDATORS.get(key) if isinstance(key, str) else None
    return validator is not None and isinstance(value, str) and bool(validator(value))


# All keys the API will accept. Anything outside is rejected.
_ALLOWED_KEYS = set(_VALIDATORS.keys())


# Section → list of keys that belong to it. Used by the per-section
# Reset endpoint and by the UI's small "reset section" links. The
# section ids match the `id` attribute of the corresponding settings
# page <section> elements.
_SECTION_KEYS = {
    'sec-bg': {
        'bg-type', 'bg-color',
        'bg-gradient-from', 'bg-gradient-to', 'bg-gradient-angle',
        'bg-gradient-shape',
        'bg-image-filename', 'bg-image-blur', 'bg-image-opacity',
        # Sampled from the image at upload; without the image it would go
        # on steering the automatic text colour.
        'bg-image-avg-color',
    },
    'sec-text': {
        'text-color', 'text-muted', 'heading-color', 'brand-color',
        'auto-invert-text',
    },
    'sec-fonts': {
        'font-body-id', 'font-heading-id',
        'custom-font-filename', 'notes-use-body-font',
    },
    'sec-calendar': {
        'cube-filled-color', 'cube-empty-color',
        'cube-border-color', 'cube-today-color',
        'cube-scale-enabled', 'cube-scale-low', 'cube-scale-mid', 'cube-scale-high',
        'cube-symbols-enabled', 'cube-symbols', 'cube-symbols-hide-fill',
    },
    'sec-cards': {
        'card-bg-mode', 'card-bg-color', 'card-bg-opacity',
        'card-border-color', 'card-text-color',
    },
    'sec-charts-global': {
        'chart-color', 'chart-grid-color',
    },
    'sec-neural': {
        'neural-node-color', 'neural-node-active-color',
        'neural-edge-color', 'neural-glow-color', 'neural-canvas-bg',
    },
    # The section has had a reset button since it was added, and no entry
    # here: pressing it answered "unknown section: sec-avatar".
    'sec-avatar': {
        'avatar-type', 'avatar-color',
        'avatar-gradient-from', 'avatar-gradient-to',
        'avatar-gradient-angle', 'avatar-gradient-shape',
        'avatar-image-filename',
    },
    'sec-mosaic': {
        'mosaic-enabled', 'mosaic-filled-filename',
        'mosaic-empty-mode', 'mosaic-empty-filename',
        'mosaic-empty-color',
        'mosaic-empty-grad-from', 'mosaic-empty-grad-to',
        'mosaic-empty-grad-angle',
    },
}

# Per-chart reset sections — extend programmatically from the schema
# so adding a chart automatically gets its own reset endpoint key.
from .chart_schema import CHART_SECTION_KEYS as _CHART_SECTION_KEYS  # noqa: E402
_SECTION_KEYS.update(_CHART_SECTION_KEYS)


# ── File upload config ───────────────────────────────────────

_MAX_UPLOAD_BYTES = 10 * 1024 * 1024     # 10 MB for images
_MAX_FONT_BYTES   = 5 * 1024 * 1024      # 5 MB for fonts
_ALLOWED_IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
_ALLOWED_FONT_EXTS  = {'.ttf', '.otf', '.woff', '.woff2'}
_BG_MAX_PIXELS = 2560  # longest side after auto-resize


def _prepare_image(raw: bytes) -> tuple[bytes, str]:
    """(bytes to store, average colour as #rrggbb or '') for an uploaded image.

    The file is stored exactly as uploaded unless it has to change: it is
    larger than _BG_MAX_PIXELS on a side, or its EXIF says it is rotated.
    Then it is re-encoded in its OWN format.

    It used to be re-encoded always, and in the wrong format: the EXIF step
    returns a copy that no longer knows what format it came from, so every
    upload was written out as JPEG whatever its extension said. A PNG lost
    its transparency (a mosaic cell image became a white square), and an
    animated GIF became its first frame.

    Without Pillow (it is not part of the frozen build) the file is stored
    as-is and there is no average colour.
    """
    try:
        from PIL import Image, ImageOps
        from io import BytesIO
        img = Image.open(BytesIO(raw))
        fmt = (img.format or '').upper()
        animated = bool(getattr(img, 'is_animated', False))
        try:
            rotated = img.getexif().get(0x0112, 1) not in (None, 1)
        except Exception:
            rotated = False
        too_big = max(img.size) > _BG_MAX_PIXELS

        out_bytes = raw
        frame = img
        # An animation is left alone: resizing it means re-encoding every
        # frame, and a smaller still picture is not what was uploaded.
        if (too_big or rotated) and not animated and fmt in ('JPEG', 'PNG', 'WEBP', 'GIF'):
            work = ImageOps.exif_transpose(img)
            if too_big:
                work.thumbnail((_BG_MAX_PIXELS, _BG_MAX_PIXELS), Image.LANCZOS)
            kwargs = {}
            if fmt == 'JPEG':
                kwargs['quality'] = 85
                # JPEG has no alpha and no palette: flatten onto white.
                if work.mode not in ('RGB', 'L'):
                    rgba = work.convert('RGBA')
                    flat = Image.new('RGB', rgba.size, (255, 255, 255))
                    flat.paste(rgba, mask=rgba.split()[3])
                    work = flat
            buf = BytesIO()
            work.save(buf, format=fmt, **kwargs)
            out_bytes = buf.getvalue()
            frame = work

        # Average colour on a 32×32 downscale — cheap, and good enough to
        # pick black or white text by luma. Auto-invert reads it back from
        # the saved setting on every page render.
        avg_hex = ''
        sample = frame.convert('RGB').resize((32, 32), Image.LANCZOS)
        # tobytes(), not getdata(): the latter is deprecated in Pillow 12.
        data = sample.tobytes()            # r, g, b, r, g, b, …
        count = len(data) // 3
        if count:
            r = sum(data[0::3]) // count
            g = sum(data[1::3]) // count
            b = sum(data[2::3]) // count
            avg_hex = f'#{r:02x}{g:02x}{b:02x}'
        return out_bytes, avg_hex
    except Exception:
        # Not an image Pillow can read, or no Pillow: keep the upload.
        return raw, ''


def _load_row() -> UserCustomization:
    row = UserCustomization.query.first()
    if row is None:
        row = UserCustomization(settings_json='{}')
        db.session.add(row)
        db.session.commit()
    return row


def _current_settings() -> dict:
    row = _load_row()
    try:
        data = json.loads(row.settings_json or '{}')
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


# ── Pages ─────────────────────────────────────────────────────

@bp.route('/customization/')
def settings():
    """Settings page with live previews."""
    from .fonts_catalog import FONT_CATALOG
    from .chart_schema import CHARTS as CHART_SCHEMA
    raw_saved = _current_settings()
    current = merge_with_defaults(raw_saved)
    # Pass through the set of keys the user explicitly saved (vs picker
    # defaults). The live preview uses it to decide whether a per-chart
    # picker's value is authoritative or whether to cascade up to the
    # global chart-color fallback — matching what the server-side
    # `_chart_overrides()` actually emits to the real page.
    saved_keys = sorted(k for k in raw_saved
                        if isinstance(raw_saved.get(k), str) and raw_saved[k].strip())
    return render_template(
        'customization/settings.html',
        current=current,
        cube_symbol_list=_cube_symbols.symbols(current),
        defaults=DEFAULTS,
        font_catalog=FONT_CATALOG,
        chart_schema=CHART_SCHEMA,
        saved_keys=saved_keys,
    )


# ── API ───────────────────────────────────────────────────────

@bp.route('/customization/api/save', methods=['POST'])
def api_save():
    """Merge submitted values into the saved settings.

    Each key has its own validator (see `_VALIDATORS`); unknown keys
    and invalid values are dropped and listed in `rejected`. The full
    settings blob is rewritten on every save (small enough that
    incremental patching isn't worth the complexity).
    """
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({'error': 'invalid payload'}), 400

    incoming = payload.get('settings') or {}
    if not isinstance(incoming, dict):
        return jsonify({'error': 'settings must be an object'}), 400

    accepted = {}
    rejected = []
    for k, v in incoming.items():
        if not _is_acceptable(k, v):
            rejected.append(k)
            continue
        accepted[k] = v

    current = _current_settings()
    current.update(accepted)

    row = _load_row()
    row.settings_json = json.dumps(current, ensure_ascii=False)
    row.updated_at = utcnow()
    db.session.commit()

    return jsonify({
        'ok': True,
        'saved': accepted,
        'rejected': rejected,
        'settings': merge_with_defaults(current),
    })


# ── File upload / serve / delete ─────────────────────────────

@bp.route('/customization/api/upload-bg', methods=['POST'])
def api_upload_bg():
    """Accept an image upload, auto-resize, store under uploads_dir.

    Returns the saved filename. The settings UI then sets
    `bg-image-filename` to this value via /api/save. We don't auto-save
    because the user might preview multiple uploads before committing.

    Auto-resize keeps the saved file under ~2 MB / 2560px on the
    longest side — large enough to look good on 4K displays, small
    enough to not bloat the user data directory or backups.
    """
    file = request.files.get('file')
    if file is None or not file.filename:
        return jsonify({'error': 'no file'}), 400

    # Quick size check from headers (real check after read)
    raw = file.read(_MAX_UPLOAD_BYTES + 1)
    if len(raw) > _MAX_UPLOAD_BYTES:
        return jsonify({'error': 'file too large (max 10 MB)'}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in _ALLOWED_IMAGE_EXTS:
        return jsonify({'error': 'unsupported format'}), 400

    out_bytes, avg_hex = _prepare_image(raw)

    # Random filename keeps URL guessing impractical and avoids name
    # collisions. Single-user app, but still — clean files.
    name = secrets.token_hex(16) + ext
    out_path = uploads_dir() / name
    with open(out_path, 'wb') as f:
        f.write(out_bytes)

    return jsonify({
        'ok': True,
        'filename': name,
        'url': f'/customization/uploads/{name}',
        'bytes': len(out_bytes),
        'avg_color': avg_hex,
    })


@bp.route('/customization/uploads/<path:filename>')
def serve_upload(filename):
    """Serve a previously uploaded file (image or font) from uploads_dir.

    Validates the filename against the strict regex set so traversal /
    arbitrary-file reads are not possible. `secure_filename` would
    accept anything matching its (looser) rules; we want to be strict
    because this endpoint accepts an arbitrary <path:filename>.
    """
    if not (_FILENAME_RE.match(filename) or _FONT_FILENAME_RE.match(filename)):
        abort(404)
    return send_from_directory(str(uploads_dir()), filename)


# ── Font upload ──────────────────────────────────────────────

@bp.route('/customization/api/upload-font', methods=['POST'])
def api_upload_font():
    """Accept a custom font file (.ttf/.otf/.woff/.woff2, ≤ 5 MB).

    Stored under uploads_dir with a random hex filename. The settings
    UI then sets `custom-font-filename` to this value via /api/save.

    No content validation beyond extension — font files have many valid
    formats and we don't want to bundle a font parser. The browser
    will reject malformed files at @font-face load time.
    """
    file = request.files.get('file')
    if file is None or not file.filename:
        return jsonify({'error': 'no file'}), 400

    raw = file.read(_MAX_FONT_BYTES + 1)
    if len(raw) > _MAX_FONT_BYTES:
        return jsonify({'error': 'file too large (max 5 MB)'}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in _ALLOWED_FONT_EXTS:
        return jsonify({'error': 'unsupported format'}), 400

    name = secrets.token_hex(16) + ext
    out_path = uploads_dir() / name
    with open(out_path, 'wb') as f:
        f.write(raw)

    return jsonify({
        'ok': True,
        'filename': name,
        'url': f'/customization/uploads/{name}',
        'bytes': len(raw),
    })


@bp.route('/customization/api/fonts')
def api_fonts():
    """Return the bundled-font catalog so the settings page can build
    its dropdown without hard-coding the list in two places."""
    from .fonts_catalog import FONT_CATALOG
    return jsonify({'fonts': FONT_CATALOG})


# ── Orphan cleanup ──────────────────────────────────────────

# Keys whose value is a filename inside `uploads_dir()`. ONE list, used by
# the garbage-collector to find files that are still referenced and by theme
# export/import to bundle them. There were two, and the collector's lacked
# 'avatar-image-filename': "clean up unused files" deleted the avatar
# background that was in use.
_UPLOAD_KEYS = (
    'bg-image-filename',
    'mosaic-filled-filename',
    'mosaic-empty-filename',
    'avatar-image-filename',
    'custom-font-filename',
)


def _scan_uploads_dir() -> list[str]:
    """Return all filenames currently living in uploads_dir().

    Restricted to files matching the upload regex set so we never risk
    deleting something the user dropped in by hand (e.g. a backup of
    their own).
    """
    import os
    out = []
    try:
        for name in os.listdir(uploads_dir()):
            if _FILENAME_RE.match(name) or _FONT_FILENAME_RE.match(name):
                out.append(name)
    except FileNotFoundError:
        pass
    return out


@bp.route('/customization/api/orphan-uploads', methods=['GET'])
def api_orphan_uploads():
    """List uploaded files NOT referenced by any saved setting.

    Read-only — the user can review the list before pressing the
    cleanup button. Useful when they've experimented with several
    background images and want to free disk space.
    """
    settings = _current_settings()
    used = {settings[k] for k in _UPLOAD_KEYS if settings.get(k)}
    all_files = _scan_uploads_dir()
    orphans = [n for n in all_files if n not in used]
    # Include byte sizes so the UI can show "free up X MB"
    import os
    total = 0
    items = []
    for name in orphans:
        try:
            sz = os.path.getsize(uploads_dir() / name)
        except OSError:
            continue
        items.append({'filename': name, 'bytes': sz})
        total += sz
    return jsonify({
        'orphans': items,
        'count': len(items),
        'total_bytes': total,
        'in_use': sorted(used),
    })


@bp.route('/customization/api/cleanup-orphans', methods=['POST'])
def api_cleanup_orphans():
    """Delete every uploaded file not referenced by a saved setting.

    Idempotent — running twice is a no-op the second time. The actual
    `os.remove` is wrapped in try/except per file so a single locked
    file doesn't abort the whole cleanup.
    """
    import os
    settings = _current_settings()
    used = {settings[k] for k in _UPLOAD_KEYS if settings.get(k)}
    deleted = []
    failed = []
    for name in _scan_uploads_dir():
        if name in used:
            continue
        try:
            os.remove(uploads_dir() / name)
            deleted.append(name)
        except OSError as exc:
            failed.append({'filename': name, 'error': str(exc)})
    return jsonify({'ok': True, 'deleted': deleted, 'failed': failed})


@bp.route('/customization/api/delete-bg', methods=['POST'])
def api_delete_bg():
    """Forget the current bg-image-filename. Does NOT delete the file
    from disk — keeping it around lets the user undo by re-saving.
    Disk cleanup is a Stage 6 concern (or manual, since the data dir
    is user-visible).
    """
    current = _current_settings()
    current['bg-image-filename'] = ''
    if current.get('bg-type') == 'image':
        current['bg-type'] = 'color'
    row = _load_row()
    row.settings_json = json.dumps(current, ensure_ascii=False)
    row.updated_at = utcnow()
    db.session.commit()
    return jsonify({'ok': True, 'settings': merge_with_defaults(current)})


@bp.route('/customization/api/reset', methods=['POST'])
def api_reset():
    """Reset all settings to defaults (clears the row's JSON blob)."""
    row = _load_row()
    row.settings_json = '{}'
    row.updated_at = utcnow()
    db.session.commit()
    return jsonify({'ok': True, 'settings': dict(DEFAULTS)})


@bp.route('/customization/api/reset-section', methods=['POST'])
def api_reset_section():
    """Reset only the keys that belong to one section.

    Body: {"section": "sec-bg"} (or any other section id from
    `_SECTION_KEYS`). Returns 400 for unknown sections so a typo in the
    UI surfaces immediately rather than silently no-op'ing.
    """
    payload = request.get_json(silent=True) or {}
    section = payload.get('section')
    keys = _SECTION_KEYS.get(section)
    if keys is None:
        return jsonify({'error': f'unknown section: {section}'}), 400

    current = _current_settings()
    removed = [k for k in keys if k in current]
    for k in keys:
        current.pop(k, None)

    row = _load_row()
    row.settings_json = json.dumps(current, ensure_ascii=False)
    row.updated_at = utcnow()
    db.session.commit()

    return jsonify({
        'ok': True,
        'section': section,
        'cleared': removed,
        'settings': merge_with_defaults(current),
    })


@bp.route('/customization/api/settings', methods=['GET'])
def api_get_settings():
    """Return the currently effective settings (defaults + overrides)."""
    return jsonify({'settings': merge_with_defaults(_current_settings())})


# ── Theme import / export ────────────────────────────────────

# Format version. v1 = settings-only; v2 = + base64 upload bundling
# so a theme shared between users transfers bg images / fonts too,
# not just the settings that reference them by filename.
_THEME_VERSION = 2

# The same keys the orphan collector protects (see _UPLOAD_KEYS).
_EXPORT_UPLOAD_KEYS = _UPLOAD_KEYS


@bp.route('/customization/api/export', methods=['GET'])
def api_export():
    """Download the current theme as a JSON file.

    Includes:
      version       — schema version of the export format
      app / kind    — fixed strings for sanity-checking the source app
      settings      — the user's overrides (NOT defaults), so the file
                      stays small and survives default changes
      uploads       — { setting-key: filename } map for the referenced
                      uploads — handy when inspecting the file by hand
      uploads_data  — { filename: { mime, base64 } } so the receiver
                      can reconstruct the actual image/font bytes
                      (added in v2 — previously the bytes were not
                      transferred so a shared theme lost its background
                      image / mosaic image / custom font)

    Returned as `application/json`. The `Content-Disposition` header
    is kept for clients that GET the URL directly; the in-app button
    routes through the pywebview Save dialog instead.
    """
    from flask import Response
    import base64
    overrides = _current_settings()
    uploads = {
        k: overrides[k] for k in _EXPORT_UPLOAD_KEYS if overrides.get(k)
    }
    # Bundle the actual bytes for each referenced upload so the theme
    # is self-contained. Skipping a missing file silently — the import
    # would just fall back to defaults for that key anyway, so partial
    # bundles are still useful.
    uploads_data: dict[str, dict[str, str]] = {}
    for fn in uploads.values():
        path = uploads_dir() / fn
        try:
            with open(path, 'rb') as fh:
                blob = fh.read()
        except OSError:
            continue
        ext = os.path.splitext(fn)[1].lower().lstrip('.')
        mime = _MIME_BY_EXT.get(ext, 'application/octet-stream')
        uploads_data[fn] = {
            'mime': mime,
            'base64': base64.b64encode(blob).decode('ascii'),
        }

    payload = {
        'app': 'index.life',
        'kind': 'customization-theme',
        'version': _THEME_VERSION,
        'exported_at': utcnow().isoformat() + 'Z',
        'settings': overrides,
        'uploads': uploads,
        'uploads_data': uploads_data,
    }
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    fname = f'index-life-theme-{utcnow():%Y%m%d-%H%M%S}.json'
    return Response(
        body,
        mimetype='application/json',
        headers={
            'Content-Disposition': f'attachment; filename="{fname}"',
        },
    )


# MIME hints used when bundling uploads. Browser will infer these
# from the file extension on import; we include them as metadata so
# the JSON is self-documenting.
_MIME_BY_EXT = {
    'jpg':  'image/jpeg', 'jpeg': 'image/jpeg',
    'png':  'image/png',  'webp': 'image/webp', 'gif':  'image/gif',
    'ttf':  'font/ttf',   'otf':  'font/otf',
    'woff': 'font/woff',  'woff2': 'font/woff2',
}


@bp.route('/customization/api/import', methods=['POST'])
def api_import():
    """Import a previously-exported theme JSON.

    Accepts the JSON body OR a `file` form field carrying the JSON.
    Each setting is run through the same per-key validator as `/save`
    — silently dropping anything invalid — so an attacker-supplied
    file can't smuggle XSS into a CSS variable.

    If the file carries `uploads_data` (v2+), each entry is base64-
    decoded into `uploads_dir()` under its original filename, so the
    receiver gets the actual image/font bytes — not just a dangling
    filename reference. Filenames are validated against the same
    regex set the upload endpoints use, so a hostile bundle can't
    write outside uploads_dir or fake an extension we don't serve.
    """
    import base64
    import binascii
    data = None
    f = request.files.get('file')
    if f is not None:
        try:
            data = json.loads(f.read().decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return jsonify({'error': f'invalid JSON: {exc}'}), 400
    else:
        data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({'error': 'invalid payload'}), 400
    if data.get('kind') != 'customization-theme':
        return jsonify({'error': 'not an index.life theme file'}), 400

    incoming = data.get('settings') or {}
    if not isinstance(incoming, dict):
        return jsonify({'error': 'settings must be an object'}), 400

    accepted = {}
    rejected = []
    for k, v in incoming.items():
        if not _is_acceptable(k, v):
            rejected.append(k)
            continue
        accepted[k] = v

    # Unbundle uploads_data so referenced filenames actually resolve.
    # Each entry is independently validated; a bad one is skipped, not
    # fatal, so a partially-corrupt file still imports the rest.
    uploads_data = data.get('uploads_data') or {}
    written_uploads: list[str] = []
    skipped_uploads: list[str] = []
    if isinstance(uploads_data, dict):
        for fn, entry in uploads_data.items():
            if not isinstance(fn, str) or not isinstance(entry, dict):
                skipped_uploads.append(str(fn))
                continue
            is_image = bool(_FILENAME_RE.match(fn))
            is_font  = bool(_FONT_FILENAME_RE.match(fn))
            if not (is_image or is_font):
                skipped_uploads.append(fn)
                continue
            b64 = entry.get('base64')
            if not isinstance(b64, str):
                skipped_uploads.append(fn)
                continue
            try:
                blob = base64.b64decode(b64, validate=True)
            except (ValueError, binascii.Error):
                skipped_uploads.append(fn)
                continue
            limit = _MAX_UPLOAD_BYTES if is_image else _MAX_FONT_BYTES
            if len(blob) > limit:
                skipped_uploads.append(fn)
                continue
            try:
                with open(uploads_dir() / fn, 'wb') as fh:
                    fh.write(blob)
                written_uploads.append(fn)
            except OSError:
                skipped_uploads.append(fn)

    # Replace settings entirely — importing a theme should give you
    # exactly that theme, not a merge with whatever you had before.
    row = _load_row()
    row.settings_json = json.dumps(accepted, ensure_ascii=False)
    row.updated_at = utcnow()
    db.session.commit()

    return jsonify({
        'ok': True,
        'imported': list(accepted.keys()),
        'rejected': rejected,
        'uploads_written': written_uploads,
        'uploads_skipped': skipped_uploads,
        'settings': merge_with_defaults(accepted),
    })

"""Uploaded images are kept as they were uploaded, and files in use are
not "cleaned up".

Two things went wrong with uploads in the customization module:

* every image was re-encoded as JPEG whatever its type — the EXIF step
  hands back a copy that no longer knows its format — so a PNG lost its
  transparency and an animated GIF became its first frame;
* the "delete unused files" button did not know about the avatar
  background, and deleted it while it was in use.
"""
import io
import json

import pytest
from flask import Flask

from app import db

PIL = pytest.importorskip('PIL')
from PIL import Image  # noqa: E402

from app.modules import customization  # noqa: E402
from app.modules.customization import routes  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    application = Flask('customization_upload_tests')
    application.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{tmp_path / "t.db"}'
    application.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(application)
    uploads = tmp_path / 'uploads'
    uploads.mkdir()
    monkeypatch.setattr(routes, 'uploads_dir', lambda: uploads)
    application.register_blueprint(customization.bp)
    with application.app_context():
        import app.models  # noqa: F401
        db.create_all()
        yield application.test_client(), uploads
        db.session.remove()


def _png(size=(40, 40), colour=(255, 0, 0, 0)):
    buf = io.BytesIO()
    Image.new('RGBA', size, colour).save(buf, format='PNG')
    return buf.getvalue()


def _animated_gif(frames=3):
    buf = io.BytesIO()
    # Frames that differ, or the encoder folds identical ones into one.
    imgs = [Image.new('RGB', (20, 20), (80 * i, 0, 255 - 80 * i))
            for i in range(frames)]
    imgs[0].save(buf, format='GIF', save_all=True, append_images=imgs[1:],
                 duration=100, loop=0)
    return buf.getvalue()


def _upload(c, raw, name):
    return c.post('/customization/api/upload-bg',
                  data={'file': (io.BytesIO(raw), name)},
                  content_type='multipart/form-data').get_json()


def test_a_transparent_png_stays_a_transparent_png(client):
    c, uploads = client
    raw = _png()
    out = _upload(c, raw, 'cell.png')

    stored = (uploads / out['filename']).read_bytes()
    assert stored == raw, 'an image that needed no change was re-encoded'
    img = Image.open(io.BytesIO(stored))
    assert img.format == 'PNG' and img.mode == 'RGBA'
    assert out['avg_color'].startswith('#')


def test_an_oversized_png_is_shrunk_in_its_own_format(client):
    c, uploads = client
    out = _upload(c, _png(size=(3000, 100), colour=(0, 0, 255, 128)), 'wide.png')

    img = Image.open(uploads / out['filename'])
    assert img.format == 'PNG', 'a .png file was written with JPEG data inside'
    assert max(img.size) == routes._BG_MAX_PIXELS
    assert img.mode == 'RGBA' and img.getpixel((0, 0))[3] == 128


def test_an_animated_gif_keeps_its_frames(client):
    c, uploads = client
    raw = _animated_gif()
    assert Image.open(io.BytesIO(raw)).n_frames == 3
    out = _upload(c, raw, 'dance.gif')

    img = Image.open(uploads / out['filename'])
    assert img.format == 'GIF'
    assert getattr(img, 'n_frames', 1) == 3


def test_a_rotated_jpeg_is_turned_upright(client):
    c, uploads = client
    buf = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = 6                      # "rotate 90° to view"
    Image.new('RGB', (60, 20), (10, 200, 30)).save(buf, format='JPEG', exif=exif)
    out = _upload(c, buf.getvalue(), 'photo.jpg')

    img = Image.open(uploads / out['filename'])
    assert img.format == 'JPEG'
    assert img.size == (20, 60)


def test_a_file_that_is_not_an_image_is_stored_untouched(client):
    c, uploads = client
    out = _upload(c, b'not an image at all', 'odd.png')
    assert (uploads / out['filename']).read_bytes() == b'not an image at all'
    assert out['avg_color'] == ''


def test_cleanup_keeps_every_file_a_setting_points_at(client):
    c, uploads = client
    names = {}
    for key in routes._UPLOAD_KEYS:
        ext = 'woff2' if 'font' in key else 'png'
        name = (key.encode().hex() + '0' * 32)[:32] + '.' + ext
        (uploads / name).write_bytes(b'x')
        names[key] = name
    stray = 'f' * 32 + '.png'
    (uploads / stray).write_bytes(b'x')
    saved = c.post('/customization/api/save',
                   data=json.dumps({'settings': names}),
                   content_type='application/json').get_json()
    assert saved['rejected'] == []

    listed = c.get('/customization/api/orphan-uploads').get_json()
    assert [o['filename'] for o in listed['orphans']] == [stray]

    cleaned = c.post('/customization/api/cleanup-orphans').get_json()

    assert cleaned['deleted'] == [stray]
    for key, name in names.items():
        assert (uploads / name).exists(), f'{key} was deleted while in use'


def test_the_avatar_image_is_one_of_the_protected_files():
    assert 'avatar-image-filename' in routes._UPLOAD_KEYS
    assert routes._EXPORT_UPLOAD_KEYS is routes._UPLOAD_KEYS


# ── every reset button has something to reset ─────────────────────────

def test_every_section_with_a_reset_button_is_known_to_the_server():
    """The avatar section's button answered "unknown section: sec-avatar"."""
    import re
    from pathlib import Path
    html = (Path(routes.__file__).parent / 'templates' / 'customization'
            / 'settings.html').read_text(encoding='utf-8')
    buttons = set(re.findall(r'data-section="(sec-[a-z-]+)"', html))
    assert 'sec-avatar' in buttons
    assert buttons - set(routes._SECTION_KEYS) == set()


def test_every_setting_can_be_reset_from_some_section():
    in_sections = set().union(*routes._SECTION_KEYS.values())
    assert set(routes._VALIDATORS) - in_sections == set()


def test_resetting_the_avatar_section_clears_only_its_keys(client):
    c, _uploads = client
    c.post('/customization/api/save', data=json.dumps({'settings': {
        'avatar-type': 'gradient', 'avatar-color': '#112233',
        'bg-color': '#445566'}}), content_type='application/json')

    out = c.post('/customization/api/reset-section',
                 data=json.dumps({'section': 'sec-avatar'}),
                 content_type='application/json').get_json()

    assert out['ok'] is True
    assert sorted(out['cleared']) == ['avatar-color', 'avatar-type']
    assert out['settings']['bg-color'] == '#445566'


def test_a_value_of_the_wrong_type_is_rejected_not_an_error(client):
    c, _uploads = client
    resp = c.post('/customization/api/save', data=json.dumps({'settings': {
        'font-body-id': ['a', 'list'], 'bg-image-opacity': True,
        'bg-color': {'r': 1}, 'text-color': '#abcdef'}}),
        content_type='application/json')
    assert resp.status_code == 200
    out = resp.get_json()
    assert sorted(out['rejected']) == ['bg-color', 'bg-image-opacity', 'font-body-id']
    assert out['saved'] == {'text-color': '#abcdef'}

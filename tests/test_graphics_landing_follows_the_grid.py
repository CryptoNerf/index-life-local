"""The previews on the graphics page speak the calendar's colours too.

The chart pages already paint days from the grid's rating scale (see
test_chart_pages_follow_the_grid.py), but the cards that lead to them were
drawn in one colour at an opacity, so a red-to-green calendar sat next to a
page of grey previews. The cards follow the same rule as the charts: the
grid's colours while the chart has no colour of its own, the chart's colour
otherwise. Runs in a subprocess against the real app factory, because which
modules are active is decided when the app is created.
"""
import subprocess
import sys
from pathlib import Path

_SCRIPT = r'''
import json, os, re, sys, tempfile
from datetime import date, timedelta
from pathlib import Path

WITH_CUSTOMIZATION = sys.argv[1] == '1'

tmp = Path(tempfile.mkdtemp())
(tmp / 'graphics_enabled').write_text('1')
if WITH_CUSTOMIZATION:
    (tmp / 'customization_enabled').write_text('1')
os.environ['SECRET_KEY'] = 'test'
import paths
paths.user_data_dir = lambda: tmp

from app import create_app, db
application = create_app()
active = application.config.get('ACTIVE_MODULES', [])
assert 'graphics' in active
assert ('customization' in active) == WITH_CUSTOMIZATION

from app.models import MoodEntry, UserCustomization

# The overview card shows this year, so the days go into this year.
start = date(date.today().year, 1, 1)
with application.app_context():
    for i in range(60):
        db.session.add(MoodEntry(date=start + timedelta(days=i),
                                 rating=1 + i % 10, note='x'))
    db.session.commit()

client = application.test_client()

def page():
    r = client.get('/graphics')
    assert r.status_code == 200, r.status_code
    return r.data.decode()

def card(html, name):
    m = re.search(r'class="viz-card viz-card-%s[" ](.*?)(?=class="viz-card[" ]|</main>)'
                  % name, html, re.S)
    assert m, name + ' card not found'
    return m.group(1)

FILL = re.compile(r'style="fill: (rgb\(\d+, \d+, \d+\)); fill-opacity: 1"')
DAY_CARDS = ('overview', 'spiral', 'rose', 'rhythm', 'river')

if not WITH_CUSTOMIZATION:
    # No customization, no scale: the page still renders, in one colour.
    html = page()
    assert not FILL.search(html), 'scale colours without the customization module'
    print('LANDING_OK')
    sys.exit(0)

def settings(**values):
    with application.app_context():
        row = UserCustomization.query.first() or UserCustomization(settings_json='{}')
        row.settings_json = json.dumps(values)
        db.session.add(row)
        db.session.commit()

from app.modules.customization import rating_scale as rs
stops = rs.stops({})
PALETTE = {'rgb(%d, %d, %d)' % rs.rgb_at(stops, 1 + i * 9 / 900) for i in range(901)}

# ── grid not coloured: the previews are as they were ──────────
settings()
html = page()
assert not FILL.search(html), 'previews painted rating colours on a plain grid'
for name in ('overview', 'spiral', 'rose', 'rhythm'):
    assert 'fill="currentColor"' in card(html, name), name + ' lost its own look'
assert '<circle' not in card(html, 'river'), 'river preview grew dots on a plain grid'

# ── grid coloured: every card that draws days follows it ──────
settings(**{'cube-scale-enabled': 'true'})
html = page()
for name in DAY_CARDS:
    fills = set(FILL.findall(card(html, name)))
    assert len(fills) >= 3, '%s preview came out in %d colour(s)' % (name, len(fills))
    assert fills <= PALETTE, name + ' preview used colours off the grid palette'
# The overview preview is real data: rating 1 and rating 10 are both there.
overview = set(FILL.findall(card(html, 'overview')))
assert 'rgb(192, 57, 43)' in overview and 'rgb(42, 143, 42)' in overview
# The rose spreads the palette over its own span, as the chart does.
assert 'rgb(192, 57, 43)' in card(html, 'rose') and 'rgb(42, 143, 42)' in card(html, 'rose')
# Cards whose charts do not paint days keep their single colour.
for name in ('ridgeline', 'words', 'weather'):
    assert not FILL.search(card(html, name)), name + ' preview was recoloured'

# ── a chart with its own colour keeps it, on the card too ─────
settings(**{'cube-scale-enabled': 'true', 'spiral-dot-color': '#123456'})
html = page()
assert not FILL.search(card(html, 'spiral')), 'spiral card ignored its own colour'
assert FILL.search(card(html, 'rhythm')), 'customizing the spiral silenced the others'

settings(**{'cube-scale-enabled': 'true', 'river-dot-color': '#123456'})
assert '<circle' not in card(page(), 'river'), 'river card ignored its own colour'

# ── the global chart colour outranks the grid on every card ───
settings(**{'cube-scale-enabled': 'true', 'chart-color': '#0000ff'})
assert not FILL.search(page()), 'a card ignored the global chart colour'

# ── own stops reach the cards ─────────────────────────────────
settings(**{'cube-scale-enabled': 'true', 'cube-scale-low': '#ff00ff'})
assert 'fill: rgb(255, 0, 255)' in card(page(), 'overview'), 'custom low stop ignored'

print('LANDING_OK')
'''


def _run(with_customization):
    result = subprocess.run(
        [sys.executable, '-c', _SCRIPT, '1' if with_customization else '0'],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, f'stderr:\n{result.stderr[-3000:]}'
    assert 'LANDING_OK' in result.stdout


def test_previews_follow_the_grid_unless_customized():
    _run(True)


def test_previews_render_without_customization():
    _run(False)

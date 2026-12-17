"""Life in weeks: one row per year of age, starting on the birthday.

The grid used to count every week lived and cut the count into rows of 52.
A year is 52 weeks and a day or two, so the rows slid ahead of the
birthdays by about a month every 24 years: born 6 January 2003, on
15 December 2026 (23 years old, 24 in three weeks) the page showed 24 full
rows and the current week at the start of the 25th.
"""
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from app.routes import life_grid_position

BORN = date(2003, 1, 6)


@pytest.mark.parametrize('today, expected', [
    # The case reported: 23 full years, week 50 of the 24th row.
    (date(2026, 12, 15), (23, 49)),
    # The birthday itself opens the next row.
    (date(2027, 1, 6), (24, 0)),
    # The day before it is still the last week of the old row, never a
    # 53rd column.
    (date(2027, 1, 5), (23, 51)),
    (date(2026, 1, 6), (23, 0)),
    # Day of birth.
    (BORN, (0, 0)),
    (date(2003, 1, 12), (0, 0)),
    (date(2003, 1, 13), (0, 1)),
])
def test_rows_follow_birthdays(today, expected):
    assert life_grid_position(BORN, today) == expected


def test_a_29_february_birthday():
    leap = date(2004, 2, 29)
    # In a year without a 29th the birthday is the 28th.
    assert life_grid_position(leap, date(2005, 2, 27)) == (0, 51)
    assert life_grid_position(leap, date(2005, 2, 28)) == (1, 0)
    assert life_grid_position(leap, date(2008, 2, 28)) == (3, 51)
    assert life_grid_position(leap, date(2008, 2, 29)) == (4, 0)


def test_the_row_never_drifts_over_a_long_life():
    """On every birthday for 79 years the current week is the row's first."""
    for age in range(80):
        try:
            birthday = BORN.replace(year=BORN.year + age)
        except ValueError:
            continue
        assert life_grid_position(BORN, birthday) == (age, 0)


_PAGE = r'''
import os, sys, tempfile
from datetime import date
from pathlib import Path
tmp = Path(tempfile.mkdtemp())
os.environ['SECRET_KEY'] = 'test'
import paths
paths.user_data_dir = lambda: tmp
from app import create_app, db
from app.models import UserProfile
import app.routes as routes

class Today(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 15)
routes.date = Today

application = create_app()
with application.app_context():
    p = UserProfile.query.first() or UserProfile(username='me')
    p.birthdate = date(2003, 1, 6)
    db.session.add(p)
    db.session.commit()
sys.stdout.write(application.test_client().get('/life').get_data(as_text=True))
'''


def test_the_page_shows_23_full_rows_and_week_50():
    result = subprocess.run(
        [sys.executable, '-c', _PAGE],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    rows = re.findall(r'<div class="year-row">(.*?)</div>\s*</div>',
                      result.stdout, re.S)
    rows = [re.findall(r'class="life-cell([^"]*)"', r) for r in rows]
    assert len(rows) == 80
    for i in range(23):
        assert all('lived' in c for c in rows[i]), 'row %d not full' % (i + 1)
    row24 = rows[23]
    assert sum('lived' in c for c in row24) == 49
    assert 'current-week' in row24[49]
    assert not any(c.strip() for row in rows[24:] for c in row), 'a later row is filled'
    # The line under the grid keeps the real count of weeks lived.
    assert '1249' in result.stdout

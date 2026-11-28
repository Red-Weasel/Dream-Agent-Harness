"""DREAM-592: a Retry-After header may be a number of seconds or an HTTP date; both are read.

The date form used to be discarded, so the retry fell back to the backoff table and the server's own time was
ignored. How long Dream is willing to wait is unchanged: the same ceiling applies to both forms.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import pytest

from dream.core.backends import openai_compat


def _resp(value):
    return SimpleNamespace(headers={"retry-after": value})


def _http_date(seconds_from_now: float) -> str:
    return format_datetime(datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now), usegmt=True)


def test_an_http_date_is_read_as_the_seconds_until_it():
    wait = openai_compat._retry_after(_resp(_http_date(20)))
    assert wait is not None and 18.0 <= wait <= 20.5


def test_a_date_already_past_means_no_wait():
    assert openai_compat._retry_after(_resp("Wed, 21 Oct 2015 07:28:00 GMT")) == 0.0


def test_the_seconds_form_is_read_as_before():
    assert openai_compat._retry_after(_resp("2")) == 2.0
    assert openai_compat._retry_after(_resp("0")) == 0.0
    assert openai_compat._retry_after(_resp("1.5")) == 1.5


@pytest.mark.parametrize("value", ["Wed, 21 Oct", "soon", "", "31 Feb 2026 99:99:99 GMT"])
def test_anything_else_is_still_ignored(value):
    assert openai_compat._retry_after(_resp(value)) is None


def test_a_far_date_is_held_to_the_same_ceiling_as_a_large_number():
    wait = openai_compat._retry_after(_resp(_http_date(3600)))
    assert wait is not None and wait > 3000
    assert openai_compat._retry_delay(0, wait) == openai_compat._RETRY_MAX_WAIT_S
    assert openai_compat._retry_delay(0, 3600.0) == openai_compat._RETRY_MAX_WAIT_S

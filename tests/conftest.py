"""These tests are written around Christmas 2026, and saving a one-off drops
dates that are past: for them it is always the week before."""
from datetime import datetime
from unittest import mock

import pytest

CHRISTMAS = ("test_dated_schedules", "test_advert_check", "test_special_days")


@pytest.fixture(autouse=True)
def before_christmas(request):
    if request.module.__name__.split(".")[-1] not in CHRISTMAS:
        yield
        return
    import dated_schedules
    with mock.patch.object(dated_schedules, "datetime", wraps=datetime,
                           **{"now.return_value": datetime(2026, 12, 20, 12)}):
        yield

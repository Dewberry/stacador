"""Check the retry loop that writes the ERR record."""

from collections.abc import Callable

import pytest

from stacador.ops.promote import history
from stacador.ops.promote.history import retry


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    naps: list[float] = []
    monkeypatch.setattr(history.time, "sleep", naps.append)
    return naps


def _flaky(failures: int) -> tuple[list[int], Callable[[], None]]:
    calls: list[int] = []

    def action() -> None:
        calls.append(1)
        if len(calls) <= failures:
            raise OSError("down")

    return calls, action


def test_retry_stops_at_the_first_success(_no_sleep: list[float]) -> None:
    """Sleep between failures only, then return."""
    calls, action = _flaky(2)
    retry(action, attempts=5, seconds=6)
    assert len(calls) == 3
    assert _no_sleep == [0.5, 0.5]


def test_retry_raises_the_last_error_after_the_attempts() -> None:
    """Give up after five attempts."""
    calls, action = _flaky(99)
    with pytest.raises(OSError, match="down"):
        retry(action, attempts=5, seconds=6)
    assert len(calls) == 5


def test_retry_gives_up_when_the_time_is_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop before the attempts run out once the delay has passed."""
    clock = iter([0.0, 7.0])
    monkeypatch.setattr(history.time, "monotonic", lambda: next(clock))
    calls, action = _flaky(99)
    with pytest.raises(OSError, match="down"):
        retry(action, attempts=5, seconds=6)
    assert len(calls) == 1

import sys

import pytest

from eval.cluster_burst import LiveProgress, main


def test_live_progress_counts_distinct_runs_in_complete_seconds():
    progress = LiveProgress(2, 10)
    for second in (10, 11):
        progress.record("a", second)
        progress.record("a", second + .1)
        progress.record("b", second + .9)
    assert progress.peak == 2
    assert progress.longest == 1
    progress.advance(12)
    assert progress.longest == 2


def test_live_progress_missing_and_silent_seconds_break_streak():
    progress = LiveProgress(2, 0)
    for second in (0, 1, 2, 5):
        progress.record("a", second)
        progress.record("a", second + .2)
        if second != 1:
            progress.record("b", second + .5)
    progress.advance(6)
    assert progress.longest == 1


@pytest.mark.parametrize("flags", [[], ["--subscribe", "--timeout", "10"]])
def test_live_progress_rejects_unobservable_target(monkeypatch, flags):
    monkeypatch.setattr(sys, "argv", ["cluster_burst", "--min-live-seconds", "10", *flags])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2

"""Coverage for the run-level collection completeness check.

Run 49731077480 finished green while abandoning 164 of 857 detail fetches. Each
batch warned and nothing summed them, so the run reported on a market it had
largely failed to see. These tests pin that down.
"""

from __future__ import annotations

import logging

from linkedin_web_scraper.application.collection_loss import (
    DEFAULT_DROP_RATE_THRESHOLD,
    THRESHOLD_ENV_VAR,
    CollectionLoss,
    resolve_threshold,
)


class _FakeScraper:
    def __init__(self, requested: int, dropped: int, pages: int = 0) -> None:
        self.details_requested = requested
        self.details_dropped = dropped
        self.pages_skipped = pages


def test_loss_accumulates_across_every_scraper_in_a_run():
    loss = CollectionLoss()

    # A run builds one scraper per city and remote type: 3 x 3 in the daily path.
    for _ in range(9):
        loss.add(_FakeScraper(requested=100, dropped=2, pages=1))

    assert loss.details_requested == 900
    assert loss.details_dropped == 18
    assert loss.pages_skipped == 9
    assert loss.drop_rate == 18 / 900


def test_the_real_run_that_passed_green_now_fails(caplog):
    """Run 49731077480: 164 of 857 dropped, 19.1%, and it exited 0."""
    loss = CollectionLoss(details_requested=857, details_dropped=164, pages_skipped=25)
    logger = logging.getLogger("loss-real-run")

    with caplog.at_level(logging.WARNING, logger="loss-real-run"):
        acceptable = loss.report(logger, threshold=0.05)

    assert acceptable is False
    messages = [record.getMessage() for record in caplog.records]
    assert any("164 of 857" in message and "19.1%" in message for message in messages)
    assert any("Skipped 25 result pages" in message for message in messages)


def test_a_clean_run_is_acceptable():
    loss = CollectionLoss(details_requested=857, details_dropped=20)

    assert loss.report(logging.getLogger("loss-clean"), threshold=0.05) is True


def test_the_threshold_boundary_is_inclusive():
    """Exactly at the threshold passes; a single fetch more fails."""
    at_limit = CollectionLoss(details_requested=100, details_dropped=5)
    over_limit = CollectionLoss(details_requested=100, details_dropped=6)
    logger = logging.getLogger("loss-boundary")

    assert at_limit.report(logger, threshold=0.05) is True
    assert over_limit.report(logger, threshold=0.05) is False


def test_a_run_that_requested_nothing_is_not_a_failure():
    """Zero requested must not divide by zero or report a false 100% loss."""
    loss = CollectionLoss()

    assert loss.drop_rate == 0.0
    assert loss.report(logging.getLogger("loss-empty")) is True


def test_skipped_pages_are_reported_even_when_the_drop_rate_passes(caplog):
    loss = CollectionLoss(details_requested=500, details_dropped=1, pages_skipped=4)
    logger = logging.getLogger("loss-pages")

    with caplog.at_level(logging.WARNING, logger="loss-pages"):
        acceptable = loss.report(logger, threshold=0.05)

    # Skipped pages mean postings were never seen at all, so they cannot show up
    # in the drop rate: they are a separate loss and must still be said out loud.
    assert acceptable is True
    assert any("Skipped 4 result pages" in r.getMessage() for r in caplog.records)


def test_threshold_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv(THRESHOLD_ENV_VAR, "0.25")

    assert resolve_threshold() == 0.25


def test_an_unusable_threshold_falls_back_instead_of_disabling_the_check(monkeypatch):
    """A bad value must not silently take the check offline."""
    for bad in ("", "   ", "not-a-number", "-0.5", "1.5", "50%"):
        monkeypatch.setenv(THRESHOLD_ENV_VAR, bad)
        assert resolve_threshold() == DEFAULT_DROP_RATE_THRESHOLD

    monkeypatch.delenv(THRESHOLD_ENV_VAR, raising=False)
    assert resolve_threshold() == DEFAULT_DROP_RATE_THRESHOLD


def test_a_scraper_without_counters_contributes_nothing():
    """Fakes in other tests do not carry these attributes; adding one must not crash."""
    loss = CollectionLoss()

    loss.add(object())  # type: ignore[arg-type]

    assert loss.details_requested == 0
    assert loss.report(logging.getLogger("loss-missing-attrs")) is True


def test_the_service_aggregates_losses_and_still_returns_its_data():
    """The counters have to survive the trip from scraper to run verdict.

    Unit-testing CollectionLoss proves the arithmetic, not the plumbing. This
    runs the real DailyScrapeService so a broken hand-off shows up here.
    """
    import pandas as pd

    from linkedin_web_scraper.application.daily_scrape_service import DailyScrapeService

    class _LossyScraper:
        def __init__(self, logger=None, config=None):
            self.details_requested = 100
            self.details_dropped = 20
            self.pages_skipped = 2

        def run(self):
            return pd.DataFrame([{"JobID": "1", "Description": "x"}])

    persisted = pd.DataFrame([{"JobID": "1", "Description": "x"}])

    class _Storage:
        def begin_run(self, context):
            return "run-1"

        def store_jobs(self, run_id, frame):
            return None

        def load_run_jobs(self, run_id):
            return persisted

        def finish_run(self, run_id, **kwargs):
            return None

    class _FileManager:
        def __init__(self, *args, **kwargs):
            pass

        def generate_file_name(self):
            return "jobs.csv"

        def save_jobs_to_csv(self, **kwargs):
            return None

    service = DailyScrapeService(
        logger=logging.getLogger("loss-wiring"),
        scraper_cls=_LossyScraper,
        file_manager_cls=_FileManager,
        storage=_Storage(),
    )

    frame = service.run_daily(cities=["Monterrey"], output_dir=".tmp/test-collection-loss")

    # Three remote types per city, each dropping 20 of 100.
    assert service._collection_loss.details_requested == 300
    assert service._collection_loss.details_dropped == 60
    assert service.collection_acceptable is False
    # The partial collection is still returned: reported, not discarded.
    assert not frame.empty

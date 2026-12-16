"""Run-level accounting for how much of a scrape was actually collected.

Per-batch warnings are not enough on their own. Run 49731077480 finished green
while abandoning 164 of 857 detail fetches, because every warning described one
batch and nothing added them up. This turns those per-batch numbers into one
run-level verdict a human or a workflow can act on.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Protocol

# Above this share of abandoned detail fetches, a run is reporting on data it
# largely failed to collect. 5% is the bar issue #38 has to clear.
DEFAULT_DROP_RATE_THRESHOLD = 0.05
THRESHOLD_ENV_VAR = "LINKEDIN_WEB_SCRAPER_MAX_DROP_RATE"


class _Countable(Protocol):
    """Anything that counted its own collection losses.

    Declared read-only: the scraper owns these as plain attributes and the
    application wrapper exposes them as properties, and a mutable protocol
    attribute would reject the latter.
    """

    @property
    def details_requested(self) -> int: ...

    @property
    def details_dropped(self) -> int: ...

    @property
    def pages_skipped(self) -> int: ...


def resolve_threshold(raw: str | None = None) -> float:
    """Read the drop-rate threshold, falling back to the default when unusable.

    A malformed or out-of-range value must not take the check offline, since a
    silent loss of this check is the exact failure it exists to catch.
    """
    value = raw if raw is not None else os.environ.get(THRESHOLD_ENV_VAR)
    if value is None or not str(value).strip():
        return DEFAULT_DROP_RATE_THRESHOLD
    try:
        parsed = float(str(value).strip())
    except ValueError:
        return DEFAULT_DROP_RATE_THRESHOLD
    if not 0.0 <= parsed <= 1.0:
        return DEFAULT_DROP_RATE_THRESHOLD
    return parsed


@dataclass
class CollectionLoss:
    """Accumulates collection losses across every scraper a run creates."""

    details_requested: int = 0
    details_dropped: int = 0
    pages_skipped: int = 0

    def add(self, scraper: _Countable) -> None:
        """Fold one finished scraper's counters into the run total."""
        self.details_requested += getattr(scraper, "details_requested", 0)
        self.details_dropped += getattr(scraper, "details_dropped", 0)
        self.pages_skipped += getattr(scraper, "pages_skipped", 0)

    @property
    def drop_rate(self) -> float:
        """Share of detail fetches abandoned, 0.0 when nothing was requested."""
        if self.details_requested <= 0:
            return 0.0
        return self.details_dropped / self.details_requested

    def report(self, logger: logging.Logger, *, threshold: float | None = None) -> bool:
        """Log the run's completeness. Returns True when the loss is acceptable.

        Deliberately returns a verdict instead of raising: the caller has already
        persisted the day's jobs by this point, and aborting here would discard a
        partial collection that is still worth keeping.
        """
        limit = resolve_threshold() if threshold is None else threshold
        if self.pages_skipped:
            logger.warning(
                "Skipped %s result pages across this run; some postings were never seen.",
                self.pages_skipped,
            )
        if self.details_requested <= 0:
            logger.info("No job details were requested in this run.")
            return True

        rate = self.drop_rate
        if rate > limit:
            logger.error(
                "Collection incomplete: dropped %s of %s detail fetches (%.1f%%), "
                "above the %.1f%% threshold. Counts from this run under-report the market.",
                self.details_dropped,
                self.details_requested,
                rate * 100,
                limit * 100,
            )
            return False

        logger.info(
            "Collection complete enough: dropped %s of %s detail fetches (%.1f%%), "
            "within the %.1f%% threshold.",
            self.details_dropped,
            self.details_requested,
            rate * 100,
            limit * 100,
        )
        return True

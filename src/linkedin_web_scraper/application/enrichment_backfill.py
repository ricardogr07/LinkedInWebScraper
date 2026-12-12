"""Backfill enrichments for job snapshots that have none.

Two phases, cheapest first. The copy phase fills a gap row from an enrichment the
same job already has under another run, at zero API cost. The API phase enriches the
jobs that were never enriched anywhere, deduplicated so one call serves every gap row
of that job.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from linkedin_web_scraper.config.options import EnrichmentProvider
from linkedin_web_scraper.infra.logging import Logger, resolve_logger
from linkedin_web_scraper.infra.openai.job_description_processor import JobDescriptionProcessor
from linkedin_web_scraper.infra.openai.models import NOT_AVAILABLE

# The value-bearing enrichment fields, excluding the provenance columns a failed call
# still populates. Used to tell a failed provider call from a genuinely empty result.
_ENRICHMENT_VALUE_COLUMNS = (
    "ShortDescription",
    "TechStack",
    "YoE",
    "MinLevelStudies",
    "English",
)

# USD per million tokens, (input, output). Used only to put a number on the API phase
# before it runs; an unknown model yields None rather than a wrong figure.
_PRICE_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o-mini-2024-07-18": (0.15, 0.60),
}

# Enrichment output is a handful of short fields, so a flat per-job estimate is closer
# than anything derived from the input length.
_ESTIMATED_OUTPUT_TOKENS_PER_JOB = 400
_CHARS_PER_TOKEN = 4


@dataclass(slots=True)
class BackfillSummary:
    """Counts for one backfill survey or run."""

    gap_rows: int = 0
    copyable_rows: int = 0
    needs_api_rows: int = 0
    needs_api_jobs: int = 0
    estimated_cost_usd: float | None = None
    applied: bool = False
    phase: str = "all"
    copied: int = 0
    copy_failed: int = 0
    enriched: int = 0
    api_failed: int = 0
    empty_result: int = 0
    skipped_existing: int = 0
    no_description_rows: int = 0

    @property
    def remaining_gap_rows(self) -> int:
        """Gap rows still unenriched after this run."""
        return self.gap_rows - self.copied - self.enriched

    def as_plan(self) -> dict[str, object]:
        """Render the summary for the CLI plan printer."""
        cost = "unknown" if self.estimated_cost_usd is None else f"{self.estimated_cost_usd:.2f}"
        return {
            "command": "backfill",
            "applied": self.applied,
            "phase": self.phase,
            "gap_rows": self.gap_rows,
            "copyable_rows": self.copyable_rows,
            "needs_api_rows": self.needs_api_rows,
            "needs_api_jobs": self.needs_api_jobs,
            "estimated_cost_usd": f"{cost} (upper bound)",
            "copied": self.copied,
            "copy_failed": self.copy_failed,
            "enriched": self.enriched,
            "api_failed": self.api_failed,
            "empty_result": self.empty_result,
            "skipped_existing": self.skipped_existing,
            "no_description_rows": self.no_description_rows,
            "remaining_gap_rows": self.remaining_gap_rows,
        }

    @property
    def actionable_rows(self) -> int:
        """Rows the selected phases could actually have filled.

        Not gap_rows: a --phase copy run cannot touch the API-only rows, so judging it
        against the whole gap would fail a run that correctly had nothing left to do.
        """
        expected = 0
        if self.phase in ("all", "copy"):
            expected += self.copyable_rows
        if self.phase in ("all", "api"):
            expected += self.needs_api_rows
        return expected

    def exit_code(self) -> int:
        """Return 0 for a healthy run, 1 when the run produced nothing it should have.

        A backfill that finds fillable rows, claims to apply, and writes nothing is the
        exact failure mode that hid a seven-week enrichment outage behind green runs. It
        must be a non-zero exit, not a quiet success.
        """
        if not self.applied:
            return 0
        written = self.copied + self.enriched
        if self.actionable_rows and not (written + self.skipped_existing):
            return 1
        # empty_result counts too: a row that came back with nothing is a row this run
        # failed to fill, whatever the reason, and a run that mostly fails is not green.
        failed = self.copy_failed + self.api_failed + self.empty_result
        attempted = written + failed
        if attempted and failed > attempted // 10:
            return 1
        return 0


def _has_enrichment(row: dict[str, Any]) -> bool:
    """True when an enriched row carries at least one real value.

    Mirrors the rejection in SQLiteScrapeStorage._build_enrichment_record so the service
    can tell a failed provider call from a row that simply had nothing to extract.
    """
    return any(
        row.get(column) not in (None, "", NOT_AVAILABLE) for column in _ENRICHMENT_VALUE_COLUMNS
    )


@dataclass(slots=True)
class _GapPlan:
    """The gap rows, split by how they can be filled."""

    copyable: list[tuple[str, str]] = field(default_factory=list)
    needs_api: list[tuple[str, str]] = field(default_factory=list)


class EnrichmentBackfillService:
    """Survey and fill the enrichment gap in persisted scrape data."""

    def __init__(
        self,
        storage: Any,
        logger: logging.Logger | Logger | None = None,
        *,
        processor_factory: Callable[[], JobDescriptionProcessor] | None = None,
        batch_size: int = 100,
    ):
        self.storage = storage
        self.logger = resolve_logger(logger, name=__name__)
        self.processor_factory = processor_factory
        self.batch_size = max(1, batch_size)

    def survey(self, *, enrichment_model: str = "") -> tuple[BackfillSummary, _GapPlan]:
        """Count the gap and split it into copyable and API-needed rows."""
        plan = _GapPlan()
        summary = BackfillSummary()

        for run_id, job_id, copy_source_exists in self.storage.iter_enrichment_gaps(
            batch_size=self.batch_size
        ):
            summary.gap_rows += 1
            if copy_source_exists:
                plan.copyable.append((run_id, job_id))
            else:
                plan.needs_api.append((run_id, job_id))

        summary.copyable_rows = len(plan.copyable)
        summary.needs_api_rows = len(plan.needs_api)
        summary.needs_api_jobs = len({job_id for _, job_id in plan.needs_api})
        summary.estimated_cost_usd = self._estimate_cost(plan.needs_api, enrichment_model)
        self.logger.info(
            "Backfill survey: %s gap rows, %s copyable, %s needing %s API calls.",
            summary.gap_rows,
            summary.copyable_rows,
            summary.needs_api_rows,
            summary.needs_api_jobs,
        )
        return summary, plan

    def run_copy_phase(self, pairs: Sequence[tuple[str, str]], summary: BackfillSummary) -> None:
        """Fill gap rows by copying an existing enrichment for the same job."""
        for run_id, job_id in pairs:
            try:
                copied = self.storage.copy_enrichment(run_id=run_id, job_id=job_id)
            except Exception:
                # One bad row must not cost the other 7,000. Count it and continue.
                self.logger.exception(
                    "Failed to copy enrichment for run %s job %s.", run_id, job_id
                )
                summary.copy_failed += 1
                continue
            if copied:
                summary.copied += 1
            else:
                summary.skipped_existing += 1

        self.logger.info(
            "Copy phase: %s copied, %s already present, %s failed.",
            summary.copied,
            summary.skipped_existing,
            summary.copy_failed,
        )

    def run_api_phase(
        self,
        pairs: Sequence[tuple[str, str]],
        summary: BackfillSummary,
        *,
        limit: int = 0,
    ) -> None:
        """Enrich jobs that have no enrichment anywhere, one API call per distinct job."""
        if self.processor_factory is None:
            self.logger.warning("No enrichment provider configured. Skipping the API phase.")
            return

        rows_by_job: dict[str, list[tuple[str, str]]] = {}
        for run_id, job_id in pairs:
            rows_by_job.setdefault(job_id, []).append((run_id, job_id))

        job_ids = list(rows_by_job)
        if limit > 0:
            job_ids = job_ids[:limit]

        processor = self.processor_factory()
        for index in range(0, len(job_ids), self.batch_size):
            chunk = job_ids[index : index + self.batch_size]
            self._enrich_chunk(processor, chunk, rows_by_job, summary)

        self.logger.info(
            "API phase: %s enriched, %s produced no enrichment, %s failed, %s without a description.",
            summary.enriched,
            summary.empty_result,
            summary.api_failed,
            summary.no_description_rows,
        )

    def _enrich_chunk(
        self,
        processor: JobDescriptionProcessor,
        job_ids: Sequence[str],
        rows_by_job: dict[str, list[tuple[str, str]]],
        summary: BackfillSummary,
    ) -> None:
        # One representative snapshot per job carries the description; the enrichment it
        # produces then fans out to every gap row of that job.
        representatives = {job_id: rows_by_job[job_id][0] for job_id in job_ids}
        descriptions = self.storage.load_snapshot_descriptions(list(representatives.values()))

        records: list[dict[str, Any]] = []
        for job_id, key in representatives.items():
            description = descriptions.get(key)
            if not description:
                summary.no_description_rows += len(rows_by_job[job_id])
                continue
            records.append({"JobID": job_id, "Description": description})

        if not records:
            return

        try:
            enriched = processor.process_job_descriptions(pd.DataFrame(records))
        except Exception:
            self.logger.exception("Enrichment failed for a chunk of %s jobs.", len(records))
            summary.api_failed += sum(len(rows_by_job[row["JobID"]]) for row in records)
            return

        for enriched_row in enriched.to_dict(orient="records"):
            row = {str(key): value for key, value in enriched_row.items()}
            job_id = str(row.get("JobID") or "")

            if not _has_enrichment(row):
                # Every row here was sent with a usable description, so a result with no
                # enrichment means the provider call failed. The processor runs with
                # enrichment_required=False and swallows that exception, returning the
                # row at its N/A defaults, so this is the only place it can be counted.
                self.logger.warning("Enrichment produced no values for job %s.", job_id)
                summary.api_failed += len(rows_by_job.get(job_id, []))
                continue

            for run_id, target_job_id in rows_by_job.get(job_id, []):
                try:
                    stored = self.storage.store_enrichment_row(
                        run_id=run_id, job_id=target_job_id, row=row
                    )
                except Exception:
                    self.logger.exception(
                        "Failed to store enrichment for run %s job %s.", run_id, target_job_id
                    )
                    summary.api_failed += 1
                    continue
                if stored:
                    summary.enriched += 1
                else:
                    summary.empty_result += 1

    def _estimate_cost(
        self, pairs: Sequence[tuple[str, str]], enrichment_model: str
    ) -> float | None:
        if not pairs:
            return 0.0

        prices = _PRICE_PER_MTOK.get(enrichment_model)
        if prices is None:
            return None

        input_price, output_price = prices
        job_count = len({job_id for _, job_id in pairs})
        total_chars = self.storage.count_description_chars(list(pairs))
        input_mtok = total_chars / _CHARS_PER_TOKEN / 1_000_000
        output_mtok = job_count * _ESTIMATED_OUTPUT_TOKENS_PER_JOB / 1_000_000
        return input_mtok * input_price + output_mtok * output_price


def build_processor_factory(
    *,
    provider: EnrichmentProvider,
    model: str,
    logger: logging.Logger | Logger | None = None,
) -> Callable[[], JobDescriptionProcessor] | None:
    """Return a factory for the configured enricher, or None when enrichment is off."""
    if provider is EnrichmentProvider.NONE:
        return None

    resolved_logger = resolve_logger(logger, name=__name__)

    def factory() -> JobDescriptionProcessor:
        if provider is EnrichmentProvider.ANTHROPIC:
            from linkedin_web_scraper.infra.anthropic.anthropic_handler import AnthropicHandler

            handler = AnthropicHandler(resolved_logger, model=model)
        else:
            from linkedin_web_scraper.infra.openai.openai_handler import OpenAIHandler

            handler = OpenAIHandler(resolved_logger, model=model)
        # enrichment_required=False on purpose: a required processor re-raises on the
        # first bad row and loses the rest of the chunk. Failures are counted instead.
        return JobDescriptionProcessor(handler, resolved_logger, enrichment_required=False)

    return factory


__all__ = ["BackfillSummary", "EnrichmentBackfillService", "build_processor_factory"]

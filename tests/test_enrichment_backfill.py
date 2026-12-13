from __future__ import annotations

from pathlib import Path

import pandas as pd

from linkedin_web_scraper.application.enrichment_backfill import (
    BackfillSummary,
    EnrichmentBackfillService,
)
from linkedin_web_scraper.application.storage import ScrapeRunContext
from linkedin_web_scraper.config.storage import build_sqlite_storage_url
from linkedin_web_scraper.infra.storage.sqlite import SQLiteScrapeStorage

TEST_TMP_ROOT = Path(".tmp") / "enrichment-backfill-tests"


def _build_storage(name: str) -> SQLiteScrapeStorage:
    state_dir = TEST_TMP_ROOT / name
    state_dir.mkdir(parents=True, exist_ok=True)
    database_path = state_dir / "jobs.sqlite"
    if database_path.exists():
        database_path.unlink()
    return SQLiteScrapeStorage(
        storage_url=build_sqlite_storage_url(database_path.name, state_dir=state_dir)
    )


def _context(location: str = "Monterrey") -> ScrapeRunContext:
    return ScrapeRunContext(
        position="Data Scientist",
        location=location,
        enrichment_provider="OPENAI",
        time_posted="DAY",
        remote_types=("REMOTE",),
        output_path="artifacts/jobs/test.csv",
        metadata={"source": "test"},
    )


def _job_row(job_id: str, *, enriched: bool) -> dict[str, object]:
    row: dict[str, object] = {
        "JobID": job_id,
        "Title": "Data Scientist",
        "Company": "Acme",
        "Location": "Monterrey",
        "Remote": "REMOTE",
        "Url": f"https://example.com/jobs/{job_id}",
        "Description": "Build ML pipelines and ship models to production.",
    }
    if enriched:
        row.update(
            {
                "ShortDescription": "Build ML pipelines.",
                "TechStack": "Python, SQL",
                "YoE": "3+ years",
                "MinLevelStudies": "Bachelor",
                "English": True,
                "EnrichmentModel": "gpt-4o-mini-2024-07-18",
                "EnrichmentResponseId": f"resp_{job_id}",
                "EnrichmentRawPayload": '{"description": "Build ML pipelines."}',
            }
        )
    return row


def _seed_run(storage: SQLiteScrapeStorage, rows: list[dict[str, object]]) -> str:
    run_id = storage.begin_run(_context())
    storage.store_jobs(run_id, pd.DataFrame(rows))
    storage.finish_run(run_id, status="completed", row_count=len(rows))
    return run_id


class _StubProcessor:
    """Stand in for JobDescriptionProcessor without touching a provider."""

    def __init__(self, *, failing_descriptions: set[str] | None = None):
        self.calls: list[list[str]] = []
        self.failing_descriptions = failing_descriptions or set()

    def process_job_descriptions(self, df_jobs: pd.DataFrame) -> pd.DataFrame:
        self.calls.append(list(df_jobs["JobID"]))
        enriched = df_jobs.copy()
        enriched["ShortDescription"] = "Stub summary."
        enriched["TechStack"] = "Python, SQL"
        enriched["YoE"] = "2+ years"
        enriched["MinLevelStudies"] = "Bachelor"
        enriched["English"] = "Yes"
        enriched["EnrichmentModel"] = "claude-haiku-5-5"
        enriched["EnrichmentResponseId"] = "resp_stub"
        enriched["EnrichmentRawPayload"] = "{}"
        for index, row in enriched.iterrows():
            if str(row["Description"]) in self.failing_descriptions:
                enriched.loc[index, "EnrichmentModel"] = "N/A"
                enriched.loc[index, "ShortDescription"] = "N/A"
                enriched.loc[index, "TechStack"] = "N/A"
                enriched.loc[index, "YoE"] = "N/A"
                enriched.loc[index, "MinLevelStudies"] = "N/A"
                enriched.loc[index, "English"] = "N/A"
                enriched.loc[index, "EnrichmentResponseId"] = "N/A"
                enriched.loc[index, "EnrichmentRawPayload"] = ""
        return enriched


def _count_enrichments(storage: SQLiteScrapeStorage) -> int:
    with storage.session_factory() as session:
        from sqlalchemy import func, select

        from linkedin_web_scraper.infra.storage.models import JobEnrichmentRecord

        return int(session.execute(select(func.count(JobEnrichmentRecord.id))).scalar_one())


def test_survey_splits_copyable_and_needs_api():
    storage = _build_storage("survey-split")
    # Job A enriched in run 1, re-observed unenriched in run 2; job B never enriched.
    _seed_run(storage, [_job_row("job-a", enriched=True)])
    _seed_run(storage, [_job_row("job-a", enriched=False), _job_row("job-b", enriched=False)])

    service = EnrichmentBackfillService(storage)
    summary, plan = service.survey(enrichment_model="claude-haiku-5-5")

    assert summary.gap_rows == 2
    assert summary.copyable_rows == 1
    assert summary.needs_api_rows == 1
    assert summary.needs_api_jobs == 1
    assert [job_id for _, job_id in plan.copyable] == ["job-a"]
    assert [job_id for _, job_id in plan.needs_api] == ["job-b"]
    assert summary.estimated_cost_usd is not None
    assert summary.estimated_cost_usd > 0


def test_survey_writes_nothing():
    storage = _build_storage("survey-readonly")
    _seed_run(storage, [_job_row("job-a", enriched=True)])
    _seed_run(storage, [_job_row("job-a", enriched=False)])
    before = _count_enrichments(storage)

    EnrichmentBackfillService(storage).survey(enrichment_model="claude-haiku-5-5")

    assert _count_enrichments(storage) == before


def test_copy_phase_clones_newest_enrichment_and_keeps_source_model():
    storage = _build_storage("copy-clone")
    source_run = _seed_run(storage, [_job_row("job-a", enriched=True)])
    _seed_run(storage, [_job_row("job-a", enriched=False)])

    service = EnrichmentBackfillService(storage)
    summary, plan = service.survey(enrichment_model="claude-haiku-5-5")
    service.run_copy_phase(plan.copyable, summary)

    assert summary.copied == 1
    assert summary.copy_failed == 0

    with storage.session_factory() as session:
        from sqlalchemy import select

        from linkedin_web_scraper.infra.storage.models import JobEnrichmentRecord

        records = session.execute(
            select(JobEnrichmentRecord).where(JobEnrichmentRecord.job_id == "job-a")
        ).scalars()
        rows = list(records)

    assert len(rows) == 2
    copied = next(row for row in rows if row.run_id != source_run)
    # Provenance: the copy keeps the source model string, so a gpt-4o-mini enrichment is
    # never reported as fresh Haiku output.
    assert copied.enrichment_model == "gpt-4o-mini-2024-07-18"
    assert copied.tech_stack == "Python, SQL"
    assert copied.enrichment_response_id == "resp_job-a"


def test_copy_phase_is_idempotent():
    storage = _build_storage("copy-idempotent")
    _seed_run(storage, [_job_row("job-a", enriched=True)])
    _seed_run(storage, [_job_row("job-a", enriched=False)])

    service = EnrichmentBackfillService(storage)
    first_summary, first_plan = service.survey(enrichment_model="claude-haiku-5-5")
    service.run_copy_phase(first_plan.copyable, first_summary)
    after_first = _count_enrichments(storage)

    second_summary, second_plan = service.survey(enrichment_model="claude-haiku-5-5")
    service.run_copy_phase(second_plan.copyable, second_summary)

    assert _count_enrichments(storage) == after_first
    assert second_summary.gap_rows == 0
    assert second_summary.copied == 0


def test_api_phase_enriches_and_respects_limit():
    storage = _build_storage("api-limit")
    _seed_run(
        storage,
        [_job_row("job-a", enriched=False), _job_row("job-b", enriched=False)],
    )

    processor = _StubProcessor()
    service = EnrichmentBackfillService(storage, processor_factory=lambda: processor)
    summary, plan = service.survey(enrichment_model="claude-haiku-5-5")
    service.run_api_phase(plan.needs_api, summary, limit=1)

    assert summary.needs_api_jobs == 2
    assert summary.enriched == 1
    assert len(processor.calls) == 1
    assert len(processor.calls[0]) == 1
    assert _count_enrichments(storage) == 1


def test_api_phase_fans_one_call_out_to_every_gap_row():
    storage = _build_storage("api-fanout")
    # Same job observed in two runs, never enriched: one API call, two rows written.
    _seed_run(storage, [_job_row("job-a", enriched=False)])
    _seed_run(storage, [_job_row("job-a", enriched=False)])

    processor = _StubProcessor()
    service = EnrichmentBackfillService(storage, processor_factory=lambda: processor)
    summary, plan = service.survey(enrichment_model="claude-haiku-5-5")
    service.run_api_phase(plan.needs_api, summary, limit=0)

    assert summary.gap_rows == 2
    assert summary.needs_api_jobs == 1
    assert len(processor.calls) == 1
    assert summary.enriched == 2


def test_api_phase_counts_a_valueless_result_as_an_api_failure():
    # The processor runs with enrichment_required=False, so a failed provider call comes
    # back as a row at its N/A defaults rather than an exception. Every row reaching the
    # provider had a usable description, so a valueless result is a failure, not an empty
    # one: counting it as "empty" let 99 failures out of 100 exit 0.
    storage = _build_storage("api-empty")
    _seed_run(storage, [_job_row("job-a", enriched=False)])

    description = "Build ML pipelines and ship models to production."
    processor = _StubProcessor(failing_descriptions={description})
    service = EnrichmentBackfillService(storage, processor_factory=lambda: processor)
    summary, plan = service.survey(enrichment_model="claude-haiku-5-5")
    service.run_api_phase(plan.needs_api, summary, limit=0)
    summary.applied = True
    summary.phase = "api"

    assert summary.enriched == 0
    assert summary.api_failed == 1
    assert _count_enrichments(storage) == 0
    assert summary.exit_code() == 1


def test_api_phase_failures_fan_out_to_every_gap_row_of_the_job():
    storage = _build_storage("api-failure-fanout")
    _seed_run(storage, [_job_row("job-a", enriched=False)])
    _seed_run(storage, [_job_row("job-a", enriched=False)])

    description = "Build ML pipelines and ship models to production."
    processor = _StubProcessor(failing_descriptions={description})
    service = EnrichmentBackfillService(storage, processor_factory=lambda: processor)
    summary, plan = service.survey(enrichment_model="claude-haiku-5-5")
    service.run_api_phase(plan.needs_api, summary, limit=0)

    # One failed call, two gap rows left unfilled.
    assert summary.api_failed == 2
    assert summary.enriched == 0


def test_exit_code_is_one_when_most_api_calls_fail():
    # The case Codex flagged: one success and 99 provider failures must not exit 0.
    summary = BackfillSummary(
        gap_rows=100,
        needs_api_rows=100,
        enriched=1,
        api_failed=99,
        applied=True,
        phase="api",
    )
    assert summary.exit_code() == 1


def test_api_phase_is_skipped_without_a_processor():
    storage = _build_storage("api-no-provider")
    _seed_run(storage, [_job_row("job-a", enriched=False)])

    service = EnrichmentBackfillService(storage)
    summary, plan = service.survey(enrichment_model="claude-haiku-5-5")
    service.run_api_phase(plan.needs_api, summary, limit=0)

    assert summary.needs_api_rows == 1
    assert summary.enriched == 0
    assert _count_enrichments(storage) == 0


def test_copy_phase_counts_row_failure_without_aborting():
    storage = _build_storage("copy-failure")
    _seed_run(storage, [_job_row("job-a", enriched=True), _job_row("job-b", enriched=True)])
    _seed_run(storage, [_job_row("job-a", enriched=False), _job_row("job-b", enriched=False)])

    service = EnrichmentBackfillService(storage)
    summary, plan = service.survey(enrichment_model="claude-haiku-5-5")

    real_copy = storage.copy_enrichment

    def flaky_copy(*, run_id: str, job_id: str) -> bool:
        if job_id == "job-a":
            raise RuntimeError("database is locked")
        return real_copy(run_id=run_id, job_id=job_id)

    storage.copy_enrichment = flaky_copy  # type: ignore[method-assign]
    service.run_copy_phase(plan.copyable, summary)

    # The second row still lands, which is the whole point of counting instead of raising.
    assert summary.copy_failed == 1
    assert summary.copied == 1


def test_exit_code_is_one_when_an_applied_run_writes_nothing():
    silent = BackfillSummary(gap_rows=10415, copyable_rows=7639, needs_api_rows=2776, applied=True)
    assert silent.exit_code() == 1

    healthy = BackfillSummary(
        gap_rows=10415, copyable_rows=7639, needs_api_rows=2776, copied=7639, applied=True
    )
    assert healthy.exit_code() == 0

    # A survey that writes nothing is correct behaviour, not a failure.
    survey_only = BackfillSummary(gap_rows=10415, copyable_rows=7639, applied=False)
    assert survey_only.exit_code() == 0

    # An empty database has no gap to fill, so an applied no-op run is still healthy.
    nothing_to_do = BackfillSummary(gap_rows=0, applied=True)
    assert nothing_to_do.exit_code() == 0


def test_exit_code_is_zero_when_the_selected_phase_has_nothing_left_to_do():
    # Re-running --phase copy after a successful copy leaves gap_rows at the API-only
    # count. The copy phase cannot fill those, so judging it against the whole gap would
    # fail a run that behaved correctly.
    done = BackfillSummary(
        gap_rows=2776, copyable_rows=0, needs_api_rows=2776, applied=True, phase="copy"
    )
    assert done.actionable_rows == 0
    assert done.exit_code() == 0

    # The same numbers under --phase all are a genuine silent failure.
    silent = BackfillSummary(
        gap_rows=2776, copyable_rows=0, needs_api_rows=2776, applied=True, phase="all"
    )
    assert silent.exit_code() == 1


def test_exit_code_is_zero_when_every_row_was_already_present():
    # A full re-run finds the same gap rows copyable and skips them all. Nothing was
    # written, but nothing was lost either.
    rerun = BackfillSummary(
        gap_rows=10, copyable_rows=10, skipped_existing=10, applied=True, phase="copy"
    )
    assert rerun.exit_code() == 0


def test_exit_code_is_one_when_failures_exceed_a_tenth_of_attempts():
    assert (
        BackfillSummary(
            gap_rows=10, copyable_rows=10, copied=8, copy_failed=2, applied=True
        ).exit_code()
        == 1
    )
    assert (
        BackfillSummary(
            gap_rows=100, copyable_rows=100, copied=99, copy_failed=1, applied=True
        ).exit_code()
        == 0
    )


def test_remaining_gap_rows_reports_what_is_left():
    summary = BackfillSummary(gap_rows=10415, copied=7639, enriched=25, applied=True)
    assert summary.remaining_gap_rows == 2751
    assert summary.as_plan()["remaining_gap_rows"] == 2751


def test_load_run_jobs_merges_backfilled_enrichment():
    # Without this, a backfilled run still exports its original unenriched rows: the
    # backfill writes job_enrichments while load_run_jobs read only the snapshot payload.
    storage = _build_storage("export-merge")
    _seed_run(storage, [_job_row("job-a", enriched=True)])
    gap_run = _seed_run(storage, [_job_row("job-a", enriched=False)])

    before = storage.load_run_jobs(gap_run)
    assert "TechStack" not in before.columns

    assert storage.copy_enrichment(run_id=gap_run, job_id="job-a") is True

    after = storage.load_run_jobs(gap_run)
    assert after.loc[0, "TechStack"] == "Python, SQL"
    assert after.loc[0, "EnrichmentModel"] == "gpt-4o-mini-2024-07-18"


def test_load_run_jobs_keeps_the_snapshot_value_when_it_already_has_one():
    # A normal enriched scrape must round-trip unchanged; the merge only fills blanks.
    storage = _build_storage("export-no-clobber")
    run_id = _seed_run(storage, [_job_row("job-a", enriched=True)])

    loaded = storage.load_run_jobs(run_id)

    assert loaded.loc[0, "TechStack"] == "Python, SQL"
    assert loaded.loc[0, "ShortDescription"] == "Build ML pipelines."


def test_load_run_jobs_returns_empty_for_an_unknown_run():
    storage = _build_storage("export-unknown-run")
    assert storage.load_run_jobs("no-such-run").empty

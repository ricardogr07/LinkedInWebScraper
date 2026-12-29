"""Pin the compaction contract: shrink the blob without losing a consumed field."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pandas as pd

from linkedin_web_scraper.application.storage import ScrapeRunContext
from linkedin_web_scraper.config.storage import build_sqlite_storage_url
from linkedin_web_scraper.infra.openai.models import NOT_AVAILABLE
from linkedin_web_scraper.infra.storage.sqlite import SQLiteScrapeStorage

TEST_TMP_ROOT = Path(".tmp") / "state-compaction-tests"


def _context(position: str) -> ScrapeRunContext:
    return ScrapeRunContext(
        position=position,
        location="Monterrey",
        enrichment_provider="OPENAI",
        time_posted="DAY",
        remote_types=("REMOTE",),
        output_path=None,
        metadata={},
    )


def _job(job_id: str, *, enriched: bool, short_description: str | None = None) -> dict[str, object]:
    row: dict[str, object] = {
        "JobID": job_id,
        "Title": "Data Scientist",
        "Company": "Acme",
        "Location": "Monterrey",
        "Remote": "REMOTE",
        "Url": f"https://example.com/jobs/{job_id}",
        # Padded so VACUUM has something measurable to reclaim.
        "Description": "Build ML pipelines. " * 2000,
        "Industries": "Software",
        "DatePosted": "2026-01-15",
    }
    if enriched:
        row |= {
            "ShortDescription": short_description or "Build ML pipelines and deploy models.",
            "TechStack": "Python, SQL",
            "YoE": "3+ years",
            "MinLevelStudies": "Bachelor",
            "English": True,
            "EnrichmentModel": "gpt-4o-mini",
            "EnrichmentResponseId": "resp_123",
            "EnrichmentRawPayload": '{"raw": "payload"}',
        }
    return row


def test_compaction_drops_settled_bulk_and_keeps_every_consumed_field() -> None:
    state_dir = TEST_TMP_ROOT / "compaction"
    state_dir.mkdir(parents=True, exist_ok=True)
    database_path = state_dir / "jobs.sqlite"
    if database_path.exists():
        database_path.unlink()

    storage = SQLiteScrapeStorage(
        storage_url=build_sqlite_storage_url(database_path.name, state_dir=state_dir)
    )

    old_run = storage.begin_run(_context("Old enriched"))
    storage.store_jobs(old_run, pd.DataFrame([_job("old-enriched", enriched=True)]))
    storage.finish_run(old_run, row_count=1)

    old_bare_run = storage.begin_run(_context("Old unenriched"))
    storage.store_jobs(old_bare_run, pd.DataFrame([_job("old-bare", enriched=False)]))
    storage.finish_run(old_bare_run, row_count=1)

    # An enrichment row exists, but the provider returned nothing usable and both adapters
    # normalized the summary to NOT_AVAILABLE. Stripping here would trade a real description
    # for the string "N/A" downstream, permanently.
    old_placeholder_run = storage.begin_run(_context("Old placeholder"))
    storage.store_jobs(
        old_placeholder_run,
        pd.DataFrame([_job("old-placeholder", enriched=True, short_description=NOT_AVAILABLE)]),
    )
    storage.finish_run(old_placeholder_run, row_count=1)

    recent_run = storage.begin_run(_context("Recent enriched"))
    storage.store_jobs(recent_run, pd.DataFrame([_job("recent", enriched=True)]))
    storage.finish_run(recent_run, row_count=1)

    # Backdate the two "old" runs past the window; the recent run keeps today's timestamp.
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "update scrape_runs set finished_at = datetime('now', '-200 days') "
            "where id in (?, ?, ?)",
            (old_run, old_bare_run, old_placeholder_run),
        )

    result = storage.compact_state(older_than_days=30)

    assert result["snapshots_stripped"] == 1, "only the settled, usably enriched snapshot strips"
    assert result["raw_payloads_nulled"] == 2, "both settled enrichment rows lose their payload"
    assert result["bytes_after"] < result["bytes_before"], "VACUUM did not reclaim the pages"

    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        payloads = {
            row["job_id"]: json.loads(row["row_json"])
            for row in connection.execute("select job_id, row_json from job_snapshots")
        }
        enrichments = {
            row["job_id"]: row for row in connection.execute("select * from job_enrichments")
        }

        # No row is ever deleted: the published archive rebuilds every closed period
        # from this database on each run.
        assert connection.execute("select count(*) from job_snapshots").fetchone()[0] == 4
        assert connection.execute("select count(*) from scrape_runs").fetchone()[0] == 4

    assert "Description" not in payloads["old-enriched"], "settled bulk survived the pass"
    # The raw response rides under both names: the current pipeline writes
    # EnrichmentRawPayload, pre-rename rows still carry OpenAIRawPayload.
    assert "EnrichmentRawPayload" not in payloads["old-enriched"]
    assert "OpenAIRawPayload" not in payloads["old-enriched"]
    assert payloads["old-enriched"]["Title"] == "Data Scientist"
    assert payloads["old-enriched"]["Url"] == "https://example.com/jobs/old-enriched"
    assert payloads["old-enriched"]["Industries"] == "Software"
    assert payloads["old-enriched"]["DatePosted"] == "2026-01-15"

    # The downstream read is first_non_empty(payload["Description"], short_description),
    # so dropping Description is only safe while the short description stands in for it.
    assert enrichments["old-enriched"]["short_description"] == (
        "Build ML pipelines and deploy models."
    )
    assert enrichments["old-enriched"]["tech_stack"] == "Python, SQL"
    assert enrichments["old-enriched"]["years_of_experience"] == "3+ years"
    assert enrichments["old-enriched"]["minimum_level_of_studies"] == "Bachelor"
    assert enrichments["old-enriched"]["english_requirement"] == "True"
    assert enrichments["old-enriched"]["raw_payload_json"] is None

    # Unenriched settled rows keep their description: enrichment backfill reads it back
    # out of row_json, so stripping one would strand the job permanently unenrichable.
    assert payloads["old-bare"]["Description"].startswith("Build ML pipelines.")

    # NOT_AVAILABLE is not a summary: the placeholder row keeps its description rather than
    # trading it for "N/A" on the published site.
    assert payloads["old-placeholder"]["Description"].startswith("Build ML pipelines.")

    # Inside the window nothing is touched at all.
    assert payloads["recent"]["Description"].startswith("Build ML pipelines.")
    assert enrichments["recent"]["raw_payload_json"] == '{"raw": "payload"}'

    storage.engine.dispose()


def test_compaction_is_idempotent() -> None:
    state_dir = TEST_TMP_ROOT / "idempotent"
    state_dir.mkdir(parents=True, exist_ok=True)
    database_path = state_dir / "jobs.sqlite"
    if database_path.exists():
        database_path.unlink()

    storage = SQLiteScrapeStorage(
        storage_url=build_sqlite_storage_url(database_path.name, state_dir=state_dir)
    )
    run_id = storage.begin_run(_context("Old enriched"))
    storage.store_jobs(run_id, pd.DataFrame([_job("old-enriched", enriched=True)]))
    storage.finish_run(run_id, row_count=1)
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "update scrape_runs set finished_at = datetime('now', '-200 days') where id = ?",
            (run_id,),
        )

    assert storage.compact_state(older_than_days=30)["snapshots_stripped"] == 1
    second = storage.compact_state(older_than_days=30)
    assert second["snapshots_stripped"] == 0, "a second pass rewrote rows it had nothing to strip"
    assert second["raw_payloads_nulled"] == 0

    storage.engine.dispose()

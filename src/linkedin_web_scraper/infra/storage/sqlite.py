"""SQLAlchemy-backed storage adapter for persisted scrape runs.

Despite the name, this works against any SQLAlchemy-supported dialect (SQLite by
default, or mssql via a mssql+pyodbc:// storage_url), not only SQLite. The class
keeps its original name because renaming it is a public-contract break with no
acceptance-criteria benefit; a rename is a bigger, riskier diff than the fix this
issue asks for.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy import create_engine, delete, exists, func, inspect, select, text, tuple_
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from linkedin_web_scraper.application.storage import ScrapeRunContext, ScrapeStorage
from linkedin_web_scraper.config.storage import build_sqlite_storage_url
from linkedin_web_scraper.infra.logging import Logger, resolve_logger
from linkedin_web_scraper.infra.openai.models import NOT_AVAILABLE
from linkedin_web_scraper.infra.storage.models import (
    Base,
    JobEnrichmentRecord,
    JobRecord,
    JobSnapshotRecord,
    ScrapeRunRecord,
    utcnow,
)

# Dropped from a settled snapshot's row_json by compact_state. The raw payload is carried
# under both names: EnrichmentRawPayload is what the current pipeline writes, OpenAIRawPayload
# is what pre-rename rows still hold, and the blob has thousands of each.
_COMPACTABLE_PAYLOAD_KEYS = ("Description", "EnrichmentRawPayload", "OpenAIRawPayload")

ENRICHMENT_COLUMNS = (
    "ShortDescription",
    "TechStack",
    "YoE",
    "MinLevelStudies",
    "English",
    "EnrichmentModel",
    "EnrichmentResponseId",
    "EnrichmentRawPayload",
)

# Legacy sqlite column names from before the openai-to-enrichment rename, keyed
# by table name. Scoped strictly to this known rename, not a migration framework.
_LEGACY_COLUMN_RENAMES: dict[str, dict[str, str]] = {
    "scrape_runs": {"openai_enabled": "enrichment_provider"},
    "job_enrichments": {
        "openai_model": "enrichment_model",
        "openai_response_id": "enrichment_response_id",
    },
}


def _migrate_legacy_columns(engine: Engine) -> None:
    """Rename pre-rename legacy columns in place, if an old schema is found."""
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as connection:
        for table_name, renames in _LEGACY_COLUMN_RENAMES.items():
            if table_name not in existing_tables:
                continue
            existing_columns = {col["name"] for col in inspector.get_columns(table_name)}
            for old_name, new_name in renames.items():
                if old_name in existing_columns and new_name not in existing_columns:
                    connection.execute(
                        text(f"ALTER TABLE {table_name} RENAME COLUMN {old_name} TO {new_name}")
                    )


class SQLiteScrapeStorage(ScrapeStorage):
    """Persist scrape runs, job snapshots, and enrichments (SQLite or mssql)."""

    def __init__(
        self,
        logger: logging.Logger | Logger | None = None,
        *,
        storage_url: str | None = None,
        engine: Engine | None = None,
    ):
        self.logger = resolve_logger(logger, name=__name__)
        self.storage_url = storage_url or build_sqlite_storage_url()
        # pool_pre_ping: cheap SELECT 1 before reuse so a stale connection (e.g. an
        # Azure SQL serverless tier resuming from auto-pause) is replaced, not surfaced
        # as an OperationalError mid-query.
        self.engine = engine or create_engine(self.storage_url, future=True, pool_pre_ping=True)
        self.session_factory = sessionmaker(self.engine, expire_on_commit=False)
        _migrate_legacy_columns(self.engine)
        Base.metadata.create_all(self.engine)

    def begin_run(self, context: ScrapeRunContext) -> str:
        """Create a persisted scrape run and return its run identifier."""
        run_id = str(uuid.uuid4())
        run_record = ScrapeRunRecord(
            id=run_id,
            position=context.position,
            location=context.location,
            enrichment_provider=context.enrichment_provider,
            time_posted=context.time_posted,
            remote_types_json=json.dumps(list(context.remote_types), ensure_ascii=True),
            output_path=context.output_path,
            extra_metadata_json=json.dumps(context.metadata, ensure_ascii=True),
        )

        with self.session_factory.begin() as session:
            session.add(run_record)

        self.logger.info("Created persisted scrape run %s.", run_id)
        return run_id

    def store_jobs(self, run_id: str, df_jobs: pd.DataFrame) -> None:
        """Persist the dataframe rows for a scrape run."""
        if df_jobs.empty:
            self.logger.info("Run %s produced no jobs to persist.", run_id)
            return

        now = utcnow()
        records: list[dict[str, Any]] = []
        seen_job_ids: set[str] = set()
        duplicate_count = 0

        for snapshot_order, record in enumerate(df_jobs.to_dict(orient="records")):
            row = self._normalize_row(record)
            job_id = self._extract_job_id(row, run_id=run_id, snapshot_order=snapshot_order)
            if job_id in seen_job_ids:
                duplicate_count += 1
                continue
            seen_job_ids.add(job_id)
            records.append(row)

        with self.session_factory.begin() as session:
            # This wipes every enrichment for the run, backfilled rows included. Safe only
            # because begin_run mints a fresh uuid per run, so no caller ever re-stores an
            # existing run_id. Reusing a run_id here would silently undo a backfill.
            session.execute(delete(JobSnapshotRecord).where(JobSnapshotRecord.run_id == run_id))
            session.execute(delete(JobEnrichmentRecord).where(JobEnrichmentRecord.run_id == run_id))

            for snapshot_order, row in enumerate(records):
                job_id = self._extract_job_id(row, run_id=run_id, snapshot_order=snapshot_order)
                self._upsert_job_record(session, job_id=job_id, row=row, now=now)
                session.add(
                    JobSnapshotRecord(
                        run_id=run_id,
                        job_id=job_id,
                        snapshot_order=snapshot_order,
                        title=self._stringify(row.get("Title")),
                        company=self._stringify(row.get("Company")),
                        location=self._stringify(row.get("Location")),
                        remote=self._stringify(row.get("Remote")),
                        url=self._stringify(row.get("Url")),
                        row_json=json.dumps(row, ensure_ascii=True),
                    )
                )

                enrichment_record = self._build_enrichment_record(
                    run_id=run_id, job_id=job_id, row=row
                )
                if enrichment_record is not None:
                    session.add(enrichment_record)

        if duplicate_count:
            self.logger.info(
                "Skipped %s duplicate job snapshots for run %s.", duplicate_count, run_id
            )
        self.logger.info("Persisted %s jobs for run %s.", len(records), run_id)

    def load_run_jobs(self, run_id: str) -> pd.DataFrame:
        """Load the persisted dataframe rows for one scrape run.

        Enrichment values are merged in from job_enrichments rather than read only from
        the snapshot payload, so a backfilled run exports its enrichment instead of the
        unenriched text it was first stored with. The snapshot payload still wins when it
        already carries a value, which keeps a normal scrape byte-identical.
        """
        with self.session_factory() as session:
            snapshots = session.execute(
                select(JobSnapshotRecord.job_id, JobSnapshotRecord.row_json)
                .where(JobSnapshotRecord.run_id == run_id)
                .order_by(JobSnapshotRecord.snapshot_order.asc())
            ).all()
            if not snapshots:
                return pd.DataFrame()

            enrichments = session.execute(
                select(JobEnrichmentRecord).where(JobEnrichmentRecord.run_id == run_id)
            ).scalars()
            by_job_id = {record.job_id: record for record in enrichments}

        records = []
        for job_id, row_json in snapshots:
            row = json.loads(row_json)
            enrichment = by_job_id.get(job_id)
            if enrichment is not None:
                self._merge_enrichment_into_row(row, enrichment)
            records.append(row)

        return pd.DataFrame(records)

    @staticmethod
    def _merge_enrichment_into_row(row: dict[str, Any], record: JobEnrichmentRecord) -> None:
        """Fill absent enrichment columns in a snapshot row from its persisted record."""
        persisted = {
            "ShortDescription": record.short_description,
            "TechStack": record.tech_stack,
            "YoE": record.years_of_experience,
            "MinLevelStudies": record.minimum_level_of_studies,
            "English": record.english_requirement,
            "EnrichmentModel": record.enrichment_model,
            "EnrichmentResponseId": record.enrichment_response_id,
            "EnrichmentRawPayload": record.raw_payload_json,
        }
        for column, value in persisted.items():
            if value is None:
                continue
            if row.get(column) in (None, "", NOT_AVAILABLE):
                row[column] = value

    def iter_enrichment_gaps(self, *, batch_size: int = 100) -> Iterator[tuple[str, str, bool]]:
        """Yield (run_id, job_id, copy_source_exists) for snapshots with no enrichment row.

        Deliberately does not select row_json: it is nearly the whole database, and the
        survey only needs the keys. copy_source_exists says whether the same job_id was
        already enriched under some other run, which is the free half of the backfill.
        """
        missing_enrichment = ~exists().where(
            JobEnrichmentRecord.run_id == JobSnapshotRecord.run_id,
            JobEnrichmentRecord.job_id == JobSnapshotRecord.job_id,
        )
        copy_source = exists().where(JobEnrichmentRecord.job_id == JobSnapshotRecord.job_id)
        statement = (
            select(
                JobSnapshotRecord.run_id,
                JobSnapshotRecord.job_id,
                copy_source.label("copy_source_exists"),
            )
            .where(missing_enrichment)
            .order_by(JobSnapshotRecord.id)
            .execution_options(yield_per=batch_size)
        )

        with self.session_factory() as session:
            for run_id, job_id, copy_source_exists in session.execute(statement):
                yield (run_id, job_id, bool(copy_source_exists))

    def count_description_chars(self, pairs: Sequence[tuple[str, str]]) -> int:
        """Return the total row_json length for the given snapshot keys.

        Used only to size the API phase. row_json is a superset of Description, so the
        resulting token estimate is an upper bound, not a prediction.
        """
        if not pairs:
            return 0

        with self.session_factory() as session:
            total = session.execute(
                select(func.coalesce(func.sum(func.length(JobSnapshotRecord.row_json)), 0)).where(
                    tuple_(JobSnapshotRecord.run_id, JobSnapshotRecord.job_id).in_(pairs)
                )
            ).scalar_one()
        return int(total)

    def load_snapshot_descriptions(
        self, pairs: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], str]:
        """Load the stored Description text for the given snapshot keys.

        Call this one batch at a time. row_json dominates the database size, so holding
        every gap row's payload at once is what would make a backfill memory-bound.
        """
        if not pairs:
            return {}

        descriptions: dict[tuple[str, str], str] = {}
        with self.session_factory() as session:
            rows = session.execute(
                select(
                    JobSnapshotRecord.run_id,
                    JobSnapshotRecord.job_id,
                    JobSnapshotRecord.row_json,
                ).where(tuple_(JobSnapshotRecord.run_id, JobSnapshotRecord.job_id).in_(pairs))
            )
            for run_id, job_id, row_json in rows:
                payload = json.loads(row_json)
                description = str(payload.get("Description") or "").strip()
                if description:
                    descriptions[(run_id, job_id)] = description
        return descriptions

    def copy_enrichment(self, *, run_id: str, job_id: str) -> bool:
        """Clone the newest enrichment for job_id onto run_id.

        Returns False when there is nothing to copy or a row already exists, so a re-run
        is a no-op rather than an error. Keeps the source enrichment_model verbatim: a
        copied gpt-4o-mini row must not be disguised as fresh output from another model.
        """
        with self.session_factory.begin() as session:
            if self._enrichment_exists(session, run_id=run_id, job_id=job_id):
                return False

            source = session.execute(
                select(JobEnrichmentRecord)
                .where(JobEnrichmentRecord.job_id == job_id)
                .order_by(
                    JobEnrichmentRecord.created_at.desc(),
                    JobEnrichmentRecord.id.desc(),
                )
                .limit(1)
            ).scalar_one_or_none()
            if source is None:
                return False

            session.add(
                JobEnrichmentRecord(
                    run_id=run_id,
                    job_id=job_id,
                    short_description=source.short_description,
                    tech_stack=source.tech_stack,
                    years_of_experience=source.years_of_experience,
                    minimum_level_of_studies=source.minimum_level_of_studies,
                    english_requirement=source.english_requirement,
                    enrichment_model=source.enrichment_model,
                    enrichment_response_id=source.enrichment_response_id,
                    raw_payload_json=source.raw_payload_json,
                    created_at=utcnow(),
                )
            )
            try:
                session.flush()
            except IntegrityError:
                # The EXISTS check above covers a re-run; this covers two snapshots of the
                # same job landing inside one batch, where neither saw the other yet.
                session.rollback()
                return False
        return True

    def store_enrichment_row(self, *, run_id: str, job_id: str, row: dict[str, Any]) -> bool:
        """Insert one enrichment built from an enriched dataframe row.

        Delegates to _build_enrichment_record so the English bool-to-text conversion and
        the all-N/A rejection stay in one place. Returns False when the row carries no
        usable enrichment or a row already exists.
        """
        record = self._build_enrichment_record(run_id=run_id, job_id=job_id, row=row)
        if record is None:
            return False

        with self.session_factory.begin() as session:
            if self._enrichment_exists(session, run_id=run_id, job_id=job_id):
                return False
            session.add(record)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                return False
        return True

    @staticmethod
    def _enrichment_exists(session: Session, *, run_id: str, job_id: str) -> bool:
        return (
            session.execute(
                select(JobEnrichmentRecord.id)
                .where(
                    JobEnrichmentRecord.run_id == run_id,
                    JobEnrichmentRecord.job_id == job_id,
                )
                .limit(1)
            ).scalar_one_or_none()
            is not None
        )

    def compact_state(self, *, older_than_days: int = 30) -> dict[str, int]:
        """Drop the redundant description bulk from settled runs and reclaim the pages.

        ``Description`` is 79% of ``row_json`` and the raw provider payload another 7%, so
        between them they are most of the state blob. Both are droppable once a run has
        settled, but only under one invariant: the snapshot's enrichment row must carry a
        usable ``short_description``. The only consumer of the text is mx-jobs-insights,
        which reads ``first_non_empty(payload["Description"], short_description)``, so a row
        that keeps its short description loses no field downstream, and a row that has no
        enrichment yet keeps its description so enrichment backfill can still read it.

        "Usable" excludes ``NOT_AVAILABLE``: both provider adapters normalize a blank summary
        to that placeholder, and ``_build_enrichment_record`` still persists the row when the
        model or response metadata came back. Treating the placeholder as a summary would
        permanently trade a real description for the string "N/A" downstream.

        Row deletion is deliberately not done here: the published site renders every closed
        week back to 2026-W04 and every month back to 2026-01 from this database on each run,
        so deleting old snapshots would empty already-published pages.

        ponytail: one global window, per-table windows only if the ratio ever shifts.
        """
        cutoff_clause = text(
            "coalesce(sr.finished_at, sr.started_at) < datetime('now', :window)"
            if self.engine.dialect.name == "sqlite"
            else "coalesce(sr.finished_at, sr.started_at) < dateadd(day, :window_days, sysutcdatetime())"
        )
        params: dict[str, Any] = (
            {"window": f"-{older_than_days} days"}
            if self.engine.dialect.name == "sqlite"
            else {"window_days": -older_than_days}
        )

        before_bytes = self._state_bytes()
        stripped = 0
        with self.session_factory.begin() as session:
            rows = session.execute(
                text(
                    "SELECT js.id, js.row_json FROM job_snapshots AS js "
                    "JOIN scrape_runs AS sr ON sr.id = js.run_id "
                    "JOIN job_enrichments AS je "
                    "  ON je.run_id = js.run_id AND je.job_id = js.job_id "
                    "WHERE trim(coalesce(je.short_description, '')) NOT IN ('', :placeholder) "
                    f"  AND {cutoff_clause.text}"
                ),
                {**params, "placeholder": NOT_AVAILABLE},
            ).all()
            for snapshot_id, row_json in rows:
                payload = json.loads(row_json)
                dropped = [payload.pop(key, None) for key in _COMPACTABLE_PAYLOAD_KEYS]
                if all(value is None for value in dropped):
                    continue
                session.execute(
                    text("UPDATE job_snapshots SET row_json = :payload WHERE id = :id"),
                    {"payload": json.dumps(payload, ensure_ascii=False), "id": snapshot_id},
                )
                stripped += 1

            # Through session.connection() rather than session.execute() so the result is a
            # CursorResult and rowcount is actually available on it.
            nulled = (
                session.connection()
                .execute(
                    text(
                        "UPDATE job_enrichments SET raw_payload_json = NULL "
                        "WHERE raw_payload_json IS NOT NULL AND run_id IN ("
                        "  SELECT sr.id FROM scrape_runs AS sr "
                        f"  WHERE {cutoff_clause.text}"
                        ")"
                    ),
                    params,
                )
                .rowcount
            )

        if self.engine.dialect.name == "sqlite":
            # VACUUM is what actually shrinks the file; deletes alone leave pages allocated.
            # It cannot run inside a transaction, hence the raw autocommit connection.
            with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.execute(text("VACUUM"))

        after_bytes = self._state_bytes()
        self.logger.info(
            "Compacted state: stripped %s snapshot payload(s), nulled %s raw payload(s), %s -> %s bytes.",
            stripped,
            nulled,
            before_bytes,
            after_bytes,
        )
        return {
            "snapshots_stripped": stripped,
            "raw_payloads_nulled": int(nulled),
            "bytes_before": before_bytes,
            "bytes_after": after_bytes,
        }

    def _state_bytes(self) -> int:
        """Return the on-disk size of a file-backed database, or 0 when it has none."""
        database = self.engine.url.database
        if self.engine.dialect.name != "sqlite" or not database or database == ":memory:":
            return 0
        path = Path(database)
        return path.stat().st_size if path.is_file() else 0

    def finish_run(
        self,
        run_id: str,
        *,
        status: str = "completed",
        output_path: str | None = None,
        error_message: str | None = None,
        row_count: int | None = None,
    ) -> None:
        """Mark a persisted scrape run as finished."""
        with self.session_factory.begin() as session:
            run_record = session.get(ScrapeRunRecord, run_id)
            if run_record is None:
                raise KeyError(f"Unknown scrape run id: {run_id}")

            run_record.status = status
            run_record.output_path = output_path or run_record.output_path
            run_record.error_message = error_message
            run_record.row_count = row_count if row_count is not None else run_record.row_count
            run_record.finished_at = utcnow()

        self.logger.info("Marked scrape run %s as %s.", run_id, status)

    def _upsert_job_record(
        self,
        session: Session,
        *,
        job_id: str,
        row: dict[str, Any],
        now: datetime,
    ) -> None:
        job_record = session.get(JobRecord, job_id)
        if job_record is None:
            session.add(
                JobRecord(
                    job_id=job_id,
                    title=self._stringify(row.get("Title")),
                    company=self._stringify(row.get("Company")),
                    location=self._stringify(row.get("Location")),
                    url=self._stringify(row.get("Url")),
                    first_seen_at=now,
                    last_seen_at=now,
                )
            )
            return

        job_record.title = self._stringify(row.get("Title"))
        job_record.company = self._stringify(row.get("Company"))
        job_record.location = self._stringify(row.get("Location"))
        job_record.url = self._stringify(row.get("Url"))
        job_record.last_seen_at = now

    def _build_enrichment_record(
        self,
        *,
        run_id: str,
        job_id: str,
        row: dict[str, Any],
    ) -> JobEnrichmentRecord | None:
        if not any(column in row for column in ENRICHMENT_COLUMNS):
            return None

        values = {column: row.get(column) for column in ENRICHMENT_COLUMNS}
        if all(value in (None, "", NOT_AVAILABLE) for value in values.values()):
            return None

        english_value = values.get("English")
        if isinstance(english_value, bool):
            english_text = str(english_value)
        else:
            english_text = self._stringify(english_value)

        return JobEnrichmentRecord(
            run_id=run_id,
            job_id=job_id,
            short_description=self._stringify(values.get("ShortDescription")),
            tech_stack=self._stringify(values.get("TechStack")),
            years_of_experience=self._stringify(values.get("YoE")),
            minimum_level_of_studies=self._stringify(values.get("MinLevelStudies")),
            english_requirement=english_text,
            enrichment_model=self._stringify(values.get("EnrichmentModel")),
            enrichment_response_id=self._stringify(values.get("EnrichmentResponseId")),
            raw_payload_json=self._stringify(values.get("EnrichmentRawPayload")),
        )

    @staticmethod
    def _normalize_row(row: Mapping[object, Any]) -> dict[str, Any]:
        return {str(key): SQLiteScrapeStorage._normalize_value(value) for key, value in row.items()}

    @staticmethod
    def _normalize_value(value: Any) -> Any:
        if value is None:
            return None

        try:
            if pd.isna(value):
                return None
        except TypeError:
            pass

        if isinstance(value, pd.Timestamp):
            return value.isoformat()
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, (bool, int, float, str)):
            return value
        return str(value)

    @staticmethod
    def _extract_job_id(row: dict[str, Any], *, run_id: str, snapshot_order: int) -> str:
        job_id = str(row.get("JobID") or "").strip()
        if job_id:
            row["JobID"] = job_id
            return job_id
        return f"{run_id}-snapshot-{snapshot_order}"

    @staticmethod
    def _stringify(value: Any) -> str | None:
        if value in (None, ""):
            return None
        return str(value)


__all__ = ["ENRICHMENT_COLUMNS", "SQLiteScrapeStorage"]

"""Copy a scrape run's CSV exports into the data branch worktree.

``exports/latest`` is replaced outright: it means the most recent single run.
The dated directory is merged instead. Four schedule slots write into the same
UTC date, and wiping that directory first left only the last slot of the day
(issue #46). Filenames are title-scoped, so merging keeps every slot that ran
and a re-run of one slot still overwrites its own files.

Lives as a script rather than a workflow heredoc so the merge behaviour can be
tested directly.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path


def sync_exports(jobs_source: Path, data_root: Path, run_date: str) -> None:
    """Publish ``jobs_source`` into the latest and dated export directories."""

    if not jobs_source.is_dir() or not any(jobs_source.iterdir()):
        # A run that parsed nothing must not erase what the last one published.
        # The restore step pre-creates artifacts/jobs, and both CSV writers
        # return early on an empty frame, so this directory is empty whenever a
        # scrape yields no rows.
        print(f"No CSV exports in {jobs_source}; leaving the published exports untouched.")
        return

    latest_target = data_root / "exports" / "latest"
    dated_target = data_root / "exports" / run_date

    latest_target.parent.mkdir(parents=True, exist_ok=True)

    if latest_target.exists():
        shutil.rmtree(latest_target)
    shutil.copytree(jobs_source, latest_target)

    # ponytail: merge, never prune. A re-run whose city list shrank leaves the
    # dropped city's file behind. Prune per slot only if the configs stop being
    # additive, which would need the slot's own file list to prune against.
    shutil.copytree(jobs_source, dated_target, dirs_exist_ok=True)


if __name__ == "__main__":
    sync_exports(
        Path("artifacts/jobs"),
        Path(".tmp/data-branch"),
        datetime.now(UTC).date().isoformat(),
    )

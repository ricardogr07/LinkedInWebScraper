"""Coverage for the data-branch export sync (issue #46)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "sync_exports", REPO_ROOT / ".github" / "scripts" / "sync_exports.py"
)
assert _SPEC is not None and _SPEC.loader is not None
sync_exports_module = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sync_exports_module)
sync_exports = sync_exports_module.sync_exports


def _slot(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    source = tmp_path / name
    source.mkdir()
    for file_name, body in files.items():
        (source / file_name).write_text(body, encoding="utf-8")
    return source


def test_two_slots_on_one_date_keep_both_titles(tmp_path: Path) -> None:
    """The defect: the second slot used to wipe the first slot's CSVs."""

    data_root = tmp_path / "data-branch"
    first = _slot(
        tmp_path,
        "slot-ds",
        {
            "LinkedIn_Jobs_Data_Scientist_Monterrey.csv": "ds-mty",
            "linkedin_jobs_daily_mexico.csv": "ds-combined",
        },
    )
    second = _slot(
        tmp_path,
        "slot-fde",
        {
            "LinkedIn_Jobs_Forward_Deployed_Engineer_Monterrey.csv": "fde-mty",
            "linkedin_jobs_daily_mexico_fde.csv": "fde-combined",
        },
    )

    sync_exports(first, data_root, "2027-01-04")
    sync_exports(second, data_root, "2027-01-04")

    dated = data_root / "exports" / "2027-01-04"
    assert sorted(path.name for path in dated.iterdir()) == [
        "LinkedIn_Jobs_Data_Scientist_Monterrey.csv",
        "LinkedIn_Jobs_Forward_Deployed_Engineer_Monterrey.csv",
        "linkedin_jobs_daily_mexico.csv",
        "linkedin_jobs_daily_mexico_fde.csv",
    ]

    # latest means the most recent single run, so it holds only the second slot
    latest = data_root / "exports" / "latest"
    assert sorted(path.name for path in latest.iterdir()) == [
        "LinkedIn_Jobs_Forward_Deployed_Engineer_Monterrey.csv",
        "linkedin_jobs_daily_mexico_fde.csv",
    ]


def test_rerunning_a_slot_replaces_its_own_files_only(tmp_path: Path) -> None:
    data_root = tmp_path / "data-branch"
    sync_exports(
        _slot(tmp_path, "ds", {"LinkedIn_Jobs_Data_Scientist_Monterrey.csv": "first"}),
        data_root,
        "2027-01-04",
    )
    sync_exports(
        _slot(tmp_path, "fde", {"LinkedIn_Jobs_Forward_Deployed_Engineer_Monterrey.csv": "fde"}),
        data_root,
        "2027-01-04",
    )
    sync_exports(
        _slot(tmp_path, "ds-rerun", {"LinkedIn_Jobs_Data_Scientist_Monterrey.csv": "second"}),
        data_root,
        "2027-01-04",
    )

    dated = data_root / "exports" / "2027-01-04"
    assert (dated / "LinkedIn_Jobs_Data_Scientist_Monterrey.csv").read_text(
        encoding="utf-8"
    ) == "second"
    assert (dated / "LinkedIn_Jobs_Forward_Deployed_Engineer_Monterrey.csv").exists()
    assert len(list(dated.iterdir())) == 2


def test_a_run_that_collected_nothing_leaves_published_exports_alone(tmp_path: Path) -> None:
    """An empty artifacts/jobs must not wipe exports/latest."""

    data_root = tmp_path / "data-branch"
    sync_exports(
        _slot(tmp_path, "ds", {"LinkedIn_Jobs_Data_Scientist_Monterrey.csv": "ds"}),
        data_root,
        "2027-01-04",
    )

    empty = tmp_path / "empty"
    empty.mkdir()
    sync_exports(empty, data_root, "2027-01-04")

    assert [path.name for path in (data_root / "exports" / "latest").iterdir()] == [
        "LinkedIn_Jobs_Data_Scientist_Monterrey.csv"
    ]
    assert [path.name for path in (data_root / "exports" / "2027-01-04").iterdir()] == [
        "LinkedIn_Jobs_Data_Scientist_Monterrey.csv"
    ]


def test_a_new_date_starts_its_own_directory(tmp_path: Path) -> None:
    data_root = tmp_path / "data-branch"
    sync_exports(
        _slot(tmp_path, "ds", {"LinkedIn_Jobs_Data_Scientist_Monterrey.csv": "ds"}),
        data_root,
        "2027-01-04",
    )
    sync_exports(
        _slot(tmp_path, "fde", {"LinkedIn_Jobs_Forward_Deployed_Engineer_Monterrey.csv": "fde"}),
        data_root,
        "2027-01-05",
    )

    assert [path.name for path in (data_root / "exports" / "2027-01-04").iterdir()] == [
        "LinkedIn_Jobs_Data_Scientist_Monterrey.csv"
    ]
    assert [path.name for path in (data_root / "exports" / "2027-01-05").iterdir()] == [
        "LinkedIn_Jobs_Forward_Deployed_Engineer_Monterrey.csv"
    ]

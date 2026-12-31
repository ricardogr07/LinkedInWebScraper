"""Regression coverage for the tracked GitHub workflow assets."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
RUNTIME_DIR = REPO_ROOT / ".github" / "runtime"
TOX_FILE = REPO_ROOT / "tox.toml"


def _read(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")


def test_required_workflow_files_exist() -> None:
    expected_files = {
        WORKFLOWS_DIR / "ci.yml",
        WORKFLOWS_DIR / "docs.yml",
        WORKFLOWS_DIR / "release.yml",
        WORKFLOWS_DIR / "daily-scrape.yml",
        RUNTIME_DIR / "daily.toml",
        RUNTIME_DIR / "software-developer.toml",
        RUNTIME_DIR / "ai-ml-engineer.toml",
        RUNTIME_DIR / "fde.toml",
    }

    missing = sorted(
        str(path.relative_to(REPO_ROOT)) for path in expected_files if not path.exists()
    )
    assert not missing, f"Missing workflow assets: {missing}"


def test_ci_workflow_uses_tox_matrix_and_canonical_smoke() -> None:
    text = _read(".github/workflows/ci.yml")
    assert "branches-ignore:" in text
    assert "- data" in text
    assert "python -m tox -e" in text
    assert "py311" in text
    assert "py314" in text
    assert "smoke" in text
    assert "python -m tox -e smoke" in text
    assert "lint" in text
    assert "type" in text
    assert "docs" in text
    assert "build" in text


def test_docs_workflow_deploys_pages() -> None:
    text = _read(".github/workflows/docs.yml")
    assert "branches:" in text
    assert "- main" in text
    assert "actions/configure-pages" in text
    assert "actions/upload-pages-artifact" in text
    assert "actions/deploy-pages" in text
    assert "mkdocs build --strict" in text


def test_release_workflow_uses_auto_release_and_trusted_publishing() -> None:
    text = _read(".github/workflows/release.yml")
    assert "workflow_run:" in text
    assert "workflow_dispatch:" in text
    assert "- CI" in text
    assert "- Docs" in text
    assert "contents: write" in text
    assert "actions: read" in text
    assert "pypa/gh-action-pypi-publish@release/v1" in text
    assert "id-token: write" in text
    assert "softprops/action-gh-release@v3" in text
    assert "tag_name:" in text
    assert "target_commitish:" in text
    assert "publish_pypi" in text
    assert "testpypi" not in text


def test_daily_workflow_persists_release_state_and_artifacts() -> None:
    text = _read(".github/workflows/daily-scrape.yml")
    assert "schedule:" in text
    assert "git worktree add --orphan -b data .tmp/data-branch" in text
    assert ".github/runtime/daily.toml" in text
    assert "gh release download data-latest" in text
    assert "gh release upload data-latest artifacts/state/linkedin_jobs.sqlite --clobber" in text
    # a scheduled run must never fresh-start; only an explicit dispatch input may
    assert "allow_fresh_state" in text
    assert "Refusing to start fresh" in text
    assert "git add exports" in text
    assert "python .github/scripts/sync_exports.py" in text
    assert "git add state" not in text
    assert "actions/setup-python@v7" in text
    assert "actions/upload-artifact@v7" in text
    assert "actions/github-script@v9" in text
    assert "[automation] Daily scrape failure" in text


def test_backfill_workflow_shares_the_daily_concurrency_group() -> None:
    text = _read(".github/workflows/backfill-enrichment.yml")
    daily = _read(".github/workflows/daily-scrape.yml")

    # Both jobs download the canonical state, mutate it, and re-upload with --clobber.
    # Sharing one concurrency group is what stops a backfill and a scrape from silently
    # discarding each other's writes.
    assert "group: daily-scrape" in text
    assert "group: daily-scrape" in daily
    assert "cancel-in-progress: false" in text

    # No fresh-start path: publishing an empty database over the canonical state would
    # destroy it, so an absent asset must abort instead.
    assert "allow_fresh_state" not in text
    assert "Nothing to backfill" in text

    # Writing, and publishing, happen only behind the explicit apply input.
    assert "if: ${{ inputs.apply }}" in text
    assert "Refusing to publish" in text
    assert "gh release upload data-latest artifacts/state/linkedin_jobs.sqlite --clobber" in text


def test_required_workflow_files_include_the_backfill() -> None:
    assert (WORKFLOWS_DIR / "backfill-enrichment.yml").exists()


def test_daily_runtime_config_is_valid_and_uses_managed_paths() -> None:
    config = tomllib.loads(_read(".github/runtime/daily.toml"))
    assert config["storage"]["state_dir"] == "artifacts/state"
    assert config["scrape"]["daily"]["enrichment_provider"] == "anthropic"
    assert config["scrape"]["daily"]["output_dir"] == "artifacts/jobs"
    assert config["logging"]["file_name"] == "daily-github-actions.log"


_TITLE_CONFIGS = {
    "daily.toml": "Data Scientist",
    "software-developer.toml": "Software Developer",
    "ai-ml-engineer.toml": "AI/ML Engineer",
    "fde.toml": "Forward Deployed Engineer",
}


def test_every_title_config_is_valid_and_writes_its_own_files() -> None:
    combined_names: set[str] = set()
    export_names: set[str] = set()
    log_names: set[str] = set()

    for file_name, position in _TITLE_CONFIGS.items():
        config = tomllib.loads(_read(f".github/runtime/{file_name}"))
        daily = config["scrape"]["daily"]

        assert daily["position"] == position
        # Every title shares one canonical database and writes into the managed paths.
        assert config["storage"]["file_name"] == "linkedin_jobs.sqlite"
        assert config["storage"]["state_dir"] == "artifacts/state"
        assert daily["output_dir"] == "artifacts/jobs"
        assert daily["enrichment_provider"] == "anthropic"
        assert daily["enrichment_required"] is True

        combined_names.add(daily["combined_file_name"])
        export_names.add(config["export"]["file_name"])
        log_names.add(config["logging"]["file_name"])

    # Distinct CSV and log names per title, or each run overwrites the previous one.
    assert len(combined_names) == len(_TITLE_CONFIGS)
    assert len(export_names) == len(_TITLE_CONFIGS)
    assert len(log_names) == len(_TITLE_CONFIGS)


def test_daily_workflow_runs_every_title_config_sequentially() -> None:
    text = _read(".github/workflows/daily-scrape.yml")

    for file_name in _TITLE_CONFIGS:
        assert f".github/runtime/{file_name}" in text

    # One runner IP: a matrix would quadruple the instantaneous request rate.
    assert "strategy:" not in text
    assert "matrix:" not in text


def test_every_title_owns_exactly_one_schedule_slot() -> None:
    """Four titles in one burst drew 429s on 19% of detail fetches (issue #38).

    Each cron slot must map to exactly one config, and every config must own a
    slot: an unmapped slot aborts the run, but a config with no slot would just
    stop being collected, silently.
    """
    # ponytail: regex over the text, not a YAML parse. pyyaml is not a declared
    # test dependency and this file is the only reason it would become one.
    text = _read(".github/workflows/daily-scrape.yml")
    crons = re.findall(r'- cron: "([^"]+)"', text)

    assert len(crons) == len(_TITLE_CONFIGS)
    assert len(set(crons)) == len(crons)

    mapped = dict(re.findall(r'"([^"]+\*)"\)\s+configs="(\.github/runtime/[a-z-]+\.toml)"', text))
    assert set(mapped) == set(crons), "every cron slot needs a branch in the resolve step"
    assert {path.rsplit("/", 1)[1] for path in mapped.values()} == set(_TITLE_CONFIGS)

    # Spread across the day, not clustered: same volume, separate windows.
    hours = sorted(int(cron.split()[1]) for cron in crons)
    assert min(b - a for a, b in zip(hours, hours[1:], strict=False)) >= 2


def test_daily_workflow_fails_loudly_on_an_unmapped_schedule() -> None:
    text = _read(".github/workflows/daily-scrape.yml")

    # A new cron with no branch would otherwise scrape the dispatch default.
    assert "Unmapped schedule" in text
    assert "steps.configs.outputs.configs" in text


def test_tox_config_exposes_smoke_and_preflight() -> None:
    config = tomllib.loads(TOX_FILE.read_text(encoding="utf-8"))

    assert "smoke" in config["env_list"]
    assert "preflight" in config["env_list"]
    assert config["env"]["smoke"]["commands"][0][0] == "pytest"
    assert config["env"]["preflight"]["deps"][0] == "build>=1.2.2"
    assert config["env"]["preflight"]["commands"][0][0] == "pytest"
    assert config["env"]["preflight"]["commands"][-1][0] == "python"

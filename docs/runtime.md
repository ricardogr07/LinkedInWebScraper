# Runtime and Deployment

## CLI Commands

The canonical CLI entrypoint is:

```bash
linkedin-webscraper <command>
```

Supported commands:

- `scrape once`: single-location scrape with persistence and CSV export
- `scrape daily`: multi-city daily scrape with persistence and CSV export
- `export`: export a persisted run from SQLite to CSV
- `backfill`: fill enrichments for job snapshots that have none

Examples:

```bash
linkedin-webscraper scrape once --config runtime.toml
linkedin-webscraper scrape daily --config runtime.toml
linkedin-webscraper export --config runtime.toml --run-id <run-id>
linkedin-webscraper backfill --config runtime.toml
```

## Backfill

`backfill` repairs historical gaps where a job snapshot was persisted without its
enrichment row. It surveys by default and writes only with `--apply`:

```bash
# Survey the gap and the estimated API spend. Writes nothing.
linkedin-webscraper backfill --config runtime.toml

# Fill every row that an existing enrichment can satisfy. No API calls.
linkedin-webscraper backfill --config runtime.toml --apply --phase copy

# Enrich jobs that have no enrichment anywhere, capped while verifying.
linkedin-webscraper backfill --config runtime.toml --apply --phase api --limit 25
```

Two phases run cheapest first:

- **copy** fills a gap row from an enrichment the same `job_id` already has under a
  different `run_id`, at zero API cost. The copy keeps the source `enrichment_model`
  verbatim, so a copied row is never reported as output from a model that did not
  produce it. A copied row is identifiable by an `enrichment_response_id` that appears
  under more than one `run_id`.
- **api** enriches jobs with no enrichment anywhere, deduplicated by `job_id` so one
  call serves every gap row of that job.

Flags: `--phase copy|api|all` (default `all`), `--limit N` caps the API phase to N
distinct jobs (`0` is uncapped, default 25), `--batch-size N` rows per transaction, and
`--enrichment-provider` / `--enrichment-model` override the `[scrape.daily]` settings
the backfill otherwise reuses.

Both phases are idempotent: a re-run skips rows that already exist rather than
duplicating or erroring. The command reports counts and returns a non-zero exit when an
applied run had fillable rows but wrote none, so a broken backfill cannot pass as a
green no-op.

## Dry Run

Use `--dry-run` to validate the resolved runtime plan without hitting LinkedIn:

```bash
linkedin-webscraper scrape once --config runtime.toml --dry-run
linkedin-webscraper scrape daily --config runtime.toml --dry-run
linkedin-webscraper export --config runtime.toml --run-id <run-id> --dry-run
```

Dry run prints the resolved command, key runtime inputs, output path, and storage URL.

## Compatibility Wrappers

These scripts remain valid during the migration:

- `python main.py` -> defaults to `scrape daily`
- `python process_ds_jobs.py` -> defaults to `scrape once`

They delegate to the canonical package CLI instead of carrying separate runtime logic.

## Runtime Config File

Use `runtime.example.toml` as the starting point for a local or scheduled `runtime.toml`.

Typical workflow:

```bash
copy runtime.example.toml runtime.toml
linkedin-webscraper scrape daily --config runtime.toml
```

You can also point to a config path through `LINKEDIN_WEB_SCRAPER_CONFIG`.

## GitHub Actions Runtime

The scheduled automation uses `.github/runtime/daily.toml`.

That workflow-specific config keeps three contracts stable:

- SQLite state stays under `artifacts/state`
- CSV exports stay under `artifacts/jobs`
- logs stay under `artifacts/logs`

The workflow then copies persisted state and dated exports onto the `data` branch.

## Docker

The repo includes a slim `Dockerfile` and `.dockerignore`.

Build the image:

```bash
docker build -t linkedin-webscraper .
```

Build with the optional OpenAI extra:

```bash
docker build --build-arg INSTALL_EXTRAS=openai -t linkedin-webscraper:openai .
```

Run with mounted artifacts and runtime config:

```bash
docker run --rm \
  -v ${PWD}/artifacts:/app/artifacts \
  -v ${PWD}/runtime.toml:/app/runtime.toml \
  -e LINKEDIN_WEB_SCRAPER_CONFIG=/app/runtime.toml \
  -e OPENAI_API_KEY=$OPENAI_API_KEY \
  linkedin-webscraper:openai scrape daily
```

## State And Artifacts

Default managed locations inside the container and local runtime are the same:

- `artifacts/jobs`
- `artifacts/logs`
- `artifacts/state`

That keeps local runs, containers, and future CI schedulers on the same path contract.
# Changelog

All notable changes to Provena are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/), and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- **Docs for PostgreSQL, buffered writes, TOML config, and the newer CLI commands.** The site now has a PostgreSQL guide and a buffered-write guide. The configuration page documents `ContextTrail(config=path)`, `signing_key_env`, buffer settings, and policy entries. The CLI reference covers `stats`, `retain`, `migrate`, and `mcp serve`, including `--config` / `PROVENA_CONFIG` and signing-key behavior (#56)
- **`ContextTrail` can reject unknown context sources with `strict_source=True`.** The default remains permissive, and the setting is also available as a top-level TOML/YAML/dict config value.
- **`PostgreSQLBackend` and `ContextTrail` accept an optional `advisory_lock_key`.** The key is an int or an int pair, passed as a kwarg or through TOML/YAML/dict config. The default stays `1`, so rolling upgrades keep one lock. Use a distinct key only for a second chain in the same database, for example under another `search_path` (#248)

### Changed

- **`verify_chain()` now streams the trail instead of materializing it.** Backends expose `iter_records()`, an ID-bounded snapshot iterator (SQLite batches under the lock, PostgreSQL uses a server-side cursor), and the hash walk keeps only the previous hash in memory, so verification is O(1) memory regardless of trail length. Checkpointed incremental verification remains open in #252
- **Docs state that a SQLite trail allows only one writer.** README and the verification guide now say concurrent appends to one SQLite file can fork the hash chain, and point multi-worker deployments at PostgreSQL (#202)
- **Oversize context hashes now cover the full original input.** New records store `content_hash_version=2`; legacy rows default to version 1 and retain their historical truncated-byte digest. Legacy oversize rows are identified by a true `truncated` flag and version 1. This is currently unreleased; the latest published version is v1.3.1. The version marker is not covered by the existing chain format.
- **CONTRIBUTING.md matches the current tree and dev setup.** The project map includes modules added since v0.7, the editable install lists the `yaml` extra, and PostgreSQL tests document `PROVENA_TEST_PG_URL` (#58)

### Fixed

- **The tamper-detection example no longer uses the deprecated `tempfile.mktemp()`.** CodeQL flags `mktemp()` as an insecure temporary file (the path it returns can be raced to a symlink before first use). The example now creates its throwaway database inside a private `tempfile.mkdtemp()` directory and removes the directory on cleanup
- **MCP governance tools now inspect the most recent records instead of the oldest.** `ContextTrail.query()` and all storage backends (`InMemoryBackend`, `SQLiteBackend`, `PostgreSQLBackend`, plus buffered snapshots) gain an `order` parameter (`"asc"` default, `"desc"` newest-first), and `check_freshness`, `check_provenance`, and `list_violations` now query with `order="desc"` so spot checks cover recent entries even when the trail exceeds `limit` (#241)
- **Retention re-runs no longer re-tombstone expired rows or emit duplicate purge events.** `RetentionEngine.find_expired()` excludes records that were already tombstoned (`source_name='retained'` or `{"_tombstone": true}` in `metadata_json`), and `_delete_expired()` guards against re-tombstoning matching IDs across backends. A subsequent run over the same trail reports `deleted == 0` without logging redundant purge events (#268).
- **Retention purge records now identify what was purged.** The purge event carries a bounded, sorted sample of purged record IDs plus SHA-256 digests of the full ID list and the `[record_id, chain_hash]` pairs, counts only rows the backend actually tombstoned, and, when an archive is written, records the archive's SHA-256 and an HMAC-SHA256 signature made with the trail signing key. `ContextTrail.sign_payload()` / `verify_payload_signature()` expose that HMAC for arbitrary bytes (#247)
- **`TrailAggregator.query(run_id=...)` no longer misses a run's records.** The run filter matches handoff endpoints, but each trail was read only `limit` rows deep before that filter ran, so a run whose endpoints were logged past the first page came back short, or empty, with nothing to say so. Each participating trail is now read a page at a time before the run filter is applied, the way `detect_gaps()` consumes records, and trails named by none of the run's handoffs are not read at all. Handoff persistence stays out of scope: the handoff list is still in memory, as the multi-agent guide's limitations table says (#250)
- **A buffered PostgreSQL trail no longer chains off a hash the table does not hold.** The chain hash is computed when `log()` is called and the record reaches the database at flush, so a write from another trail in between sends the flush through `append()`'s tip repair. The repaired pair was never read back, leaving the in-memory tip on the locally computed hash, so a single interleaved write left every later record chaining off a hash that was never stored, and being repaired in turn. A flush now reports the stored tip and the trail picks it up once the buffer drains. `chain_hash` and `previous_hash` on a receipt returned before that flush stay provisional, which `log()` now documents alongside the existing `id=-1` note (#242)
- **PostgreSQL no longer reports an untouched trail as broken outside UTC.** The chain hash covers the timestamp string, and psycopg renders `timestamptz` in the session `TimeZone`, so on a database whose zone was not UTC the readback offset differed from the `+00:00` form that was hashed and `verify_chain()` reported a break nobody caused. Pooled connections are now pinned to UTC, and `_row_to_dict()` converts an aware timestamp to UTC before `isoformat()`. CI passed previously because its Postgres service runs UTC (#230)
- **PostgreSQL tip repair now reports the hashes it stored.** `PostgreSQLBackend.append()` takes an advisory lock and, when the submitted `previous_hash` is no longer the tip, recomputes `chain_hash` and `previous_hash` and inserts the repaired pair. Those values stayed local to `append()`, so after two writers raced the `TrailRecord` returned by `log()` described a link that was not in the row, and the writer that lost the race kept submitting the stale tip. `append()` now writes the stored pair back onto the record, and `_log_internal` reads it back for both `_previous_hash` and the returned record (#231)
- PostgreSQL annotations reject missing record IDs with the same `ValueError` as the SQLite and in-memory backends, without inserting an annotation (#229).
- Normalize `ContextTrail.query()` date filters to UTC so offset-aware and naive
  bounds select the correct records, including inclusive boundaries, buffered
  queries and CLI audit filters. In `provena audit`, `--to` includes the full
  UTC day (#240).
- **`verify_chain()` takes a consistent snapshot under the trail lock.** Flush (when buffering) and `all_records()` now share `log()`'s lock, so a concurrent append cannot land between them. The hash walk still runs after the lock is released. `total_records` matches the snapshot captured for that call (#198)
- **Future dates no longer produce false FRESH results.** Freshness checking now returns UNKNOWN when every provenance timestamp or detected date is more than one day later than the reference time; mixed content is evaluated from its past markers, with genuinely future markers ignored and reported in the verdict details.

## [1.3.1] - 2026-10-04

### Added

- **Concurrent write tests for `ContextTrail` and `WriteBuffer`.** Several threads log into one in-memory trail, with and without buffering, then the suite checks that every record landed and `verify_chain()` still reports an intact chain (#55)

### Changed

- **Docs no longer say `strict_mode` rejects `MISSING` or `STALE` provenance, or that Provena blocks context before the LLM.** `strict_mode` re-raises internal governance errors. A `BLOCK` policy raises `PolicyViolation` after the record is written (#199, #200)

### Fixed

- **`verify_chain()` now checks each record's stored `previous_hash` column**, not just its `chain_hash`. It previously recomputed `chain_hash` using its own internally tracked previous hash, never comparing that against the value actually stored in the row, so mutating only a record's `previous_hash` column (leaving `chain_hash` and every hashed field untouched) went undetected. Also tightened `docs/guide/verification.md`, which claimed any record modification breaks the chain; it now states plainly that only the hashed fields (`previous_hash`, `content_hash`, `source`, `timestamp`) are covered, and governance columns like `provenance_status` and `metadata_json` can be modified without breaking verification (#195)
- **UTF-8 `bytes` payloads are scanned for temporal freshness.** `_log_internal` decodes bytes as UTF-8 before `FreshnessChecker.check`. A decode failure skips embedded-date detection and still logs the record. Metadata timestamps stay authoritative (#196)
- **`last_record` and `health()["record_count"]` now include unflushed buffered rows**, matching the "backend + pending" contract `query()`, `summary()`, and the `record_count` property already follow. Previously, `last_record` only ever read the backend, so it could return `None` or a stale older row while the newest logged record sat unflushed in the buffer, breaking `annotate()`'s own documented guidance to read the record's real id from `last_record` after a `flush()`. `health()["record_count"]` only read the backend too, silently under-reporting during active buffered ingestion even though `health()` already separately exposes `buffer_pending`. An unflushed row returned via `last_record` carries `id=-1`, same as `query()` (#194)
- **`ProvenaCrewListener` now actually receives CrewAI events.** It imported from a module path CrewAI no longer has, never implemented `setup_listeners()` (the method CrewAI's `BaseEventListener` requires to register handlers on its event bus), and read a nonexistent `event.agent_name` attribute. A real `crew.kickoff()` run produced zero trail records with no error. Now imports from `crewai.events`, registers `ToolUsageFinishedEvent`/`AgentExecutionCompletedEvent` handlers via `setup_listeners()`, and reads the agent's name via `event.agent.role`. The `crewai` extra's minimum version is bumped to `>=1.0.0`, confirmed by direct install/inspection that no version between `0.80.0` and `0.98.0` has the class-based event API this adapter (in either its old or fixed form) depends on at all (#193)
- **`WriteBuffer`'s last-resort `weakref.finalize` flush no longer silently drops records on backend failure.** Unlike the normal flush path (`_flush_locked`, fixed by #41), `_weak_flush` caught a failed `backend.append()` with no log line at all, so a garbage-collection-triggered flush could lose pending records without any signal, especially risky since the trail's hash-chain tip has already advanced past them by then. Both paths now share a `_drain_buffer()` helper that logs a warning and keeps the record in the buffer on failure (#197)
- **A default `SIGTERM` disposition is restored and re-raised after buffers flush.** Provena's handler still flushes every active buffer and still chains a callable handler installed earlier. When nothing else was handling `SIGTERM`, the process now terminates instead of swallowing the signal (#42)
- **`SQLiteBackend.add_annotation` rejects a missing record id.** It raises `ValueError` with the same message as `InMemoryBackend`, instead of inserting an annotation that points at no trail row (#84)

## [1.3.0] - 2026-09-22

### Added

- **`provena audit` gains a `--run-id` filter**, allowing a workflow execution
  to be inspected through its records. The filter is supported by SQLite,
  PostgreSQL, and in-memory storage backends, and matches the `run_id` stored
  in each record's metadata. This landed after the v1.2.0 tag, so 1.2.0
  installs do not include it (#151, #169)
- **MCP governance server guide** on the docs site (#188)

### Changed

- Documentation now publishes to GitHub Pages with Actions artifact deploy (`upload-pages-artifact` + `deploy-pages`) instead of `mkdocs gh-deploy`
- Docs homepage is a project landing page with feature cards, comparison table, and CTAs

### Fixed

- **`PolicyEngine.from_config()` now accepts a `_signed_ref` to wire `require_signing` to the trail's real signing state.** Previously, calling `from_config()` standalone (without a `ContextTrail` to patch it afterward) built a `require_signing` policy stuck on its `[False]` default, so a `block`-level `require_signing` check would deny every record regardless of whether the trail was signed. `ContextTrail(config=...)` now passes its own signing state through directly instead of relying solely on the post-construction patch (#141)
- **`TrailAggregator.close()` now closes every registered trail even if one raises**, matching the `try/finally` protection `ContextTrail.close()` already has (#144). Previously, one trail's `close()` raising would stop the loop early and leak the backends of every trail registered after it. The first exception is now raised after all trails have had a chance to close; any additional exceptions are logged instead of being silently dropped (#177)
- **`ContextTrail.summary()` no longer undercounts under concurrent flush in buffered mode.** It previously read `backend.all_records()` and `buffer.pending_records` as two separate, unlocked snapshots. If the background flush thread moved a record from the buffer into the backend between those two reads, that record appeared in neither and was silently missing from the total. `summary()` now reads both through `WriteBuffer.full_snapshot()`, which holds the buffer's lock across both reads so a concurrent flush cannot run in between (#176)
- **`TrailAggregator.query()` no longer under-fetches when data is unevenly distributed across trails.** It previously divided `limit` evenly across every registered trail before querying (`limit // trail_count`), so a `query(limit=100)` against 9 empty trails and 1 trail holding 100 records returned only 10. Each trail is now queried for the full `limit`; the merge-sort-truncate step already handled the final cap correctly. `timeline()`, which delegates to `query()`, is fixed as a side effect (#51)
- **`TrailAggregator.record_handoff()` rejects provisional buffered ids** (`id < 1`) instead of recording a handoff that can never resolve (#191)
- **LlamaIndex provenance extraction no longer uses boolean `or` on metadata.** An object with an ambiguous truth value (for example a one-row DataFrame) no longer crashes the postprocessor; the first present key is taken explicitly (#30, #189)
- **LangChain provenance extraction uses the same explicit key walk.** `created_at`, `date`, `source`, and `source_url` are accepted only when they are a string or a real datetime, so a later usable value is not hidden by an earlier ambiguous object
- **Buffered `ContextTrail.query()` includes unflushed rows.** Pending buffer records were visible to `summary()` and `record_count` but missing from `query()`, so CLI and MCP filters under-counted until the next flush. Unflushed rows are returned with `id=-1`
- **`provena mcp serve` honors `--config` and refuses a missing SQLite file.** It previously built `ContextTrail(storage_path=...)` directly, ignored policies and storage settings from `--config`, and created an empty database when the path was a typo. An explicit root `--db` is no longer overwritten by `PROVENA_DB` on the serve option
- **`provena migrate` fails when the SQLite source path does not exist** instead of creating that file and reporting an empty successful migration. An existing empty database still reports that there is nothing to migrate
- **`WriteBuffer` uses an `RLock` and chains the previous `SIGTERM` handler.** The non-reentrant lock could deadlock when the signal handler flushed while the main thread already held the lock, and installing the handler used to discard a handler the process already had
- **`InMemoryBackend.count()` and `all_records()` hold the backend lock**, matching the other read methods, so `verify_chain()` does not observe a torn in-memory list
- **`_handle_error` re-raises with `raise exc`** so strict mode surfaces the captured exception even when the helper is not itself inside an `except` block
- **`provena stats` labels empty provenance and freshness segments** as `none` instead of printing consecutive empty pipe separators

## [1.2.0] - 2026-09-07

### Added

- **`provena audit` gains `--provenance-status` and `--freshness-status`
  filters**, exposing the `trail.query()` filters that were already supported
  by the API. Values are case-insensitive, and an unrecognized status is
  rejected with a clear error rather than quietly matching no records (#85)
- **`provena summary` gains a `--source/-s` filter**, matching the option
  already on `provena audit`, so a multi-source pipeline can be inspected one
  source at a time. Counts are paged rather than taken from a single
  `query()` call, so they stay accurate past the default 100-row cap (#75)
- **`provena stats` command** — prints a one-line governance status summary for
  CI/CD pipelines and shell scripts, showing record count, provenance/freshness
  breakdowns, chain integrity, and signing status in a parseable format (#76)

### Fixed

- **CLI compliance reports now contain the same audit evidence in JSON, text,
  and PDF formats** by routing every compliance format through the shared report
  generator. JSON and text no longer omit the compliance score, issue list, or
  EU AI Act article checks (#93)
- **`SIGTERM` flushes every active `WriteBuffer`** through one process-wide
  handler instead of replacing the previous buffer's handler whenever another
  buffered trail is created (#112)
- **`verify_chain()` now flushes pending buffered records before verification** so its verdict always covers the complete trail instead of silently checking only the persisted prefix (#142)
- **`ContextTrail.close()` now closes the backend even if flushing the buffer fails** — the two calls are wrapped in `try/finally`, so a disk-full or I/O error during the final buffer flush no longer leaks the SQLite connection or skips the WAL checkpoint (#144)
- **`annotate()` rejects non-positive record IDs with a clear error.** In
  buffered mode `log()` returns `TrailRecord(id=-1)` until the record is
  flushed, and passing that placeholder to `annotate()` previously surfaced a
  raw `sqlite3.IntegrityError` on SQLite, a foreign key violation on
  PostgreSQL, and a differently worded `ValueError` in memory, none of which
  mentioned buffering. All backends now raise the same `ValueError` naming the
  cause and pointing at `flush()` (#143)
- **`RetentionEngine` no longer silently caps at 10,000 expired records per run** — `find_expired()` now pages through the full result set in batches, so `preview()` and `execute()` act on every expired record instead of only the first 10k (#102)
- **`record_count`, `summary()`, and `export()` now include unflushed buffered records** in buffered mode. Previously all three read only from the backend, so `record_count` was always 0 until the next flush, `summary()` reported stale aggregates, and `export()` silently omitted pending writes. `record_count` and `summary()` now merge `WriteBuffer.pending_records` into the backend snapshot without flushing; `export()` flushes explicitly so the backend view is always complete (#150)
- **`@trail.track` now extracts provenance per document** when the decorated
  function returns a list. `_extract_provenance` ran on the list itself, which
  has no `.metadata`, so every document in a retrieved batch was recorded with
  `provenance_status=MISSING` and no freshness check, even when each document
  carried its own `source` and `created_at`. A batch containing a stale
  document now flags it `STALE` instead of hiding it behind a batch-wide
  `UNKNOWN` (#149)
- **`provena mcp serve` now closes the trail on exit** — the server call is wrapped in `try/finally`, so the SQLite handle/WAL is checkpointed and the final buffer flush runs even if `configure()`/`create_server()` raise or `server.run()` returns (#148)
- **`verify_chain()` returns `ChainVerdict(intact=False)` for a `None`/malformed `chain_hash`** instead of raising `TypeError` out of `hmac.compare_digest`, so corrupted or hand-edited records are reported as broken links rather than crashing the audit path (#146)
- **`InMemoryBackend.get()` and `get_last()` now hold the backend lock** when reading `_records`, matching every other method on the backend and closing a TOCTOU race that could raise `IndexError` under concurrent `append()` (#145)
- **`FreshnessChecker.check()` accepts a naive `now` override**, normalizing it to UTC-aware like `created_at`, instead of raising `TypeError: can't subtract offset-naive and offset-aware datetimes` (#147)
- **`provena[all]` now installs what the README says it does** — the extra
  resolved to only `yaml,cli,otel`, silently omitting the `postgres`, `mcp` and
  `pdf` extras the README already documented it as including. Framework
  adapters remain deliberately excluded (#71)

## [1.1.0] - 2026-08-23

### Added

- **`ContextTrail.query()` gains an `offset` parameter** for pagination,
  supported across all storage backends (SQLite, PostgreSQL, in-memory).
  `TrailAggregator.detect_gaps()` now pages through results instead of
  silently capping at 1,000 records per gap type per trail (#113)
- OTel spans now include a `provena.record_id` attribute so a trace can be
  linked back to its audit trail entry (#104)
- Concise `__repr__` for `ContextEntry`, `TrailRecord`, `ProvenanceMetadata`,
  `HandoffEdge`, and `RetentionResult` (#80)
- `TrailAggregator.summary()` now includes an `all_signed` field, matching
  the `signed` field already present on `ContextTrail.summary()` (#110)
- `ContextTrail.health()` now includes a `healthy` boolean alongside the
  existing `status` string, for callers that want a simple truthy check

### Fixed

- **`TrailRecord.config_hash` never populated** — `ContextTrail` now computes a
  stable hash of its governance configuration (required fields, freshness
  settings, active policies) and records it on every entry, so a reviewer can
  tell whether governance settings changed mid-trail. Existing chains are
  unaffected — `config_hash` is not part of the hash chain (#103)
- **`migrate --batch-size` validation** — non-positive batch sizes now fail with
  a clear CLI error instead of crashing (`0`) or silently migrating zero records
  while reporting `PASS` (`-1`) (#106)
- **`TrailAggregator.query(trail_label=...)`** now returns an empty result for
  an unknown label instead of silently falling back to all trails (#107)
- **`ProvenanceMetadata.from_dict()` and framework integrations** no longer
  break on `Z`-suffixed ISO timestamps on Python 3.10 (#99)
- **`ContextTrail.query(limit=...)`** now raises `ValueError` for `limit < 1`
  instead of returning backend-dependent results (#101)
- **`PostgreSQLBackend`** replaces internal `assert` checks with explicit
  `RuntimeError`s so they aren't stripped under `python -O` (#45)
- **`ContextTrail.summary()`** on an empty trail now includes the `signed` key
  instead of omitting it (#117)
- **`FreshnessChecker`**'s temporal regex now correctly matches the `"in <year>"`
  pattern it claims to support (#100)
- **Malformed policy enforcement values** — invalid `enforcement` settings now
  log a warning and skip only the affected policy entry instead of crashing
  `PolicyEngine.from_config()` (#109)
- CLI commands now report missing or invalid `--config` files without a
  traceback (#108)
- LICENSE file replaced with the canonical Apache 2.0 text — the previous
  reformatted copy wasn't detected by GitHub's license scanner

### Testing

- Added unit tests for MCP server resource endpoints:
  `provena://health`, `provena://summary`, `provena://chain/status` (#111)
- Added coverage for MCP tool call responses: `list_violations`, `get_summary`,
  `check_freshness`, `check_provenance` (#95)

## [1.0.1] - 2026-07-25

### Fixed

- **PDF report generation** — `generate_report(..., format="pdf")` now returns actual
  PDF bytes instead of silently falling back to plain text (#92)
- **`export()` silent format fallback** — unsupported export formats now raise
  `ValueError` instead of silently returning JSON (#81)
- **`PolicyEngine.from_config()` silent typos** — unrecognized policy check names
  now log a warning instead of being silently skipped, preventing governance
  gaps from unnoticed misconfiguration (#94)
- **`generate_report()` silent format fallback** — unsupported report formats
  now raise `ValueError` instead of silently returning JSON (#89)
- **CLI `--config` option honored** — all CLI subcommands (`audit`, `verify`,
  `report`, `retain`, `summary`) now correctly use the `--config` file when
  provided, instead of silently ignoring it (#43)
- **`RetentionResult` message accuracy** — details message now says "Purged"
  instead of "Retained" for deleted records (#88)
- CI now installs the `pdf` extra so PDF generation is actually exercised

### Added

- Concise `__repr__` for `ChainVerdict`, `ValidationResult`, `FreshnessResult`,
  `PolicyEvaluation` (#72)
- `ContextTrail.record_count` and `ContextTrail.last_record` properties for
  lightweight trail inspection without `summary()` aggregation (#74, #77)

### Docs

- `export()` docstring now lists all three supported formats (#87)

## [1.0.0] - 2026-07-22

### Production Release

Provena v1.0.0 marks production readiness. All 8 planned phases are complete.
Semantic versioning commitment: the 1.x API surface is stable.

### Core
- Tamper-evident SHA-256 hash-chained audit trails with HMAC signing
- Provenance validation (VALID / MISSING / INCOMPLETE)
- Freshness checking via metadata timestamps and regex temporal detection
- Policy engine with LOG / WARN / BLOCK enforcement
- Async batch write buffer for 10K+ entries/sec throughput
- TOML / YAML config file support with signing_key_env

### Storage
- SQLite backend (default) with WAL mode and PRAGMA optimizations
- PostgreSQL backend with psycopg v3, connection pooling, advisory locks
- InMemory backend for testing
- Migration CLI between backends

### Integrations
- 6 framework adapters: LangChain, LlamaIndex, CrewAI, AutoGen, OpenAI
  Agents SDK, Google ADK
- OpenTelemetry span export
- MCP governance server (5 tools, 3 resources, 1 prompt)

### Governance
- Multi-trail aggregation with handoff tracking and evidence gap detection
- Retention policy engine with EU AI Act 180-day minimum enforcement
- Compliance report generator with EU AI Act article-by-article scoring
- PDF report output

### Security (since 0.15.0)
- verify_chain() now uses hmac.compare_digest() for timing-safe comparison
- _weak_flush uses peek-before-pop to prevent data loss

## [0.15.0] - 2026-07-20

### Fixed
- **Retention preserves chain integrity** — uses tombstones instead of record
  deletion, keeping verify_chain() intact per EU AI Act Art. 12 (#40)
- **Buffer flush no longer loses records** — peek-before-pop pattern prevents
  data loss when backend.append() fails (#41)
- **FreshnessChecker uses most recent date** — max(dates) instead of min(dates)
  prevents false STALE on content with historical references (#49)
- **Compliance report score aligned with Art. 10** — provenance check now
  requires 100% valid, matching the article-level assessment (#52)
- Retention engine now supports PostgreSQL backend via _pool connection (#44)

## [0.14.0] - 2026-07-20

### Added
- **Retention policy engine**: `RetentionEngine` with configurable retention
  period, EU AI Act 180-day minimum enforcement, export-before-delete archival,
  dry-run preview, and retention actions logged to the audit trail (#29)
- **Compliance report generator**: `generate_report()` and `generate_pdf_report()`
  with EU AI Act article-by-article compliance scoring (Art. 10/12/13/14),
  issue detection, and chain integrity assessment
- **PDF reports**: `provena report --format pdf` via `provena[pdf]` (fpdf2)
- **CLI retain command**: `provena retain --max-age 365 --archive backup.json`
  with `--dry-run` preview mode
- New exports: `RetentionEngine`, `RetentionResult`

## [0.13.0] - 2026-07-20

### Added
- **Multi-trail aggregation**: `TrailAggregator` for governing multi-agent
  systems — unified summary, query, and chain verification across agents (#28)
- **Handoff tracking**: `record_handoff()` links records across trails when
  context flows agent-to-agent, with `run_id` grouping for workflow audit
- **Cross-agent timeline**: `timeline()` provides merged chronological view
  with interleaved handoff edges
- **Evidence gap detection**: `detect_gaps()` surfaces broken chains, stale
  context, missing provenance, and unlinked handoffs across the full pipeline
- **Query by run**: `query(run_id="...")` filters records involved in a
  specific workflow execution across all agents
- New exports: `TrailAggregator`, `HandoffEdge`, `AggregateVerdict`,
  `TrailVerdict`, `EvidenceGap`

## [0.12.0] - 2026-07-20

### Added
- **Async batch write buffer**: `ContextTrail(buffered=True)` moves storage
  writes to a background thread for 10K+ entries/sec throughput
- `trail.flush()` for explicit buffer drain
- 5-layer flush safety: explicit, context manager, atexit, SIGTERM, weakref
- `health()` now reports `buffered` and `buffer_pending` fields
- Config file support: `storage.buffered`, `storage.buffer_size`,
  `storage.flush_interval`
- CI benchmark tests: 10K entries < 10s, verify 10K chain < 5s

## [0.11.0] - 2026-07-19

### Added
- **MCP server**: Governance-aware agents via `provena mcp serve` (`provena[mcp]`)
- 5 MCP tools: `check_freshness`, `verify_chain`, `list_violations`,
  `get_summary`, `check_provenance` — all return structured JSON with
  `recommendation` field
- 3 MCP resources: `provena://health`, `provena://summary`,
  `provena://chain/status`
- 1 MCP prompt: `governance_check` — standard agent self-audit prompt
- `configure(trail)` API for binding a ContextTrail to the MCP server
- CLI: `provena mcp serve --db audit.db` starts the MCP server

## [0.10.0] - 2026-07-19

### Added
- **CrewAI adapter**: `ProvenaCrewListener` event listener for tool and agent
  outputs (`provena[crewai]`)
- **AutoGen adapter**: `ProvenaAutoGenHook` for message interception via
  `register_hook("process_message_before_send", ...)` (`provena[autogen]`)
- **OpenAI Agents SDK adapter**: `ProvenaRunHooks` with async `on_tool_end`
  and `on_handoff` hooks (`provena[openai-agents]`)
- **Google ADK adapter**: `ProvenaADKCallback` with `after_tool_call`
  callback (`provena[google-adk]`)
- 6 total framework adapters (LangChain, LlamaIndex, CrewAI, AutoGen,
  OpenAI Agents SDK, Google ADK)

## [0.9.0] - 2026-07-19

### Added
- **TOML config files**: `ContextTrail(config="provena.toml")` with zero new deps
  on Python 3.11+ (stdlib `tomllib`); `tomli` backport for 3.10
- **YAML config files**: `ContextTrail(config="trail.yaml")` via `provena[yaml]`
- **`signing_key_env`**: Config files reference env vars instead of storing keys
  directly (`hash_chain.signing_key_env = "PROVENA_SIGNING_KEY"`)
- **PostgreSQL backend**: `provena[postgres]` with `psycopg` v3, connection
  pooling, `pg_advisory_xact_lock` for chain ordering, JSONB + TIMESTAMPTZ
  schema, and 5 indexes for query performance
- **URL auto-detection**: `storage_path="postgresql://..."` automatically selects
  the PostgreSQL backend
- **Migration CLI**: `provena migrate --from audit.db --to postgresql://...`
  with batch streaming, annotation copying, and chain integrity verification
- **`--config` CLI option**: All CLI commands support `--config provena.toml`
  (envvar `PROVENA_CONFIG`)
- Example config files: `provena.example.toml` and `provena.example.yaml`

## [0.8.0] - 2026-07-18

### Added
- **Policy engine**: `ContextTrail(policies=[...])` enforces governance rules at
  three levels — `LOG`, `WARN`, `BLOCK` — on every logged entry (#26)
- `PolicyViolation` exception raised on BLOCK (propagates even in non-strict mode)
- Blocked records are still persisted to the audit trail (EU AI Act Art. 12 compliance)
- Built-in policy checks: `freshness_check()`, `provenance_check()`,
  `require_signing()`, `source_allowlist()`
- `PolicyEngine.from_config()` for declarative policy configuration
- Per-decorator policy override: `@trail.track(source="retriever", policies=[...])`
- Forbid-overrides-permit: any BLOCK-level failure = DENY

## [0.7.0] - 2026-07-18

### Added
- Documentation site at [rajfirke.github.io/provena](https://rajfirke.github.io/provena)
- MkDocs Material theme with light/dark toggle, code copy, and search
- Auto-generated API reference from docstrings via mkdocstrings
- Guide pages: tracking, provenance, freshness, verification, configuration, testing
- Integration docs: LangChain, LlamaIndex, OpenTelemetry, CLI reference
- Compliance docs: EU AI Act article-by-article mapping, OWASP ASI06 coverage
- GitHub Actions workflow for automatic docs deployment to GitHub Pages
- Documentation URL added to PyPI project metadata

## [0.6.0] - 2026-07-17

### Added
- Google-style docstrings on all public API classes and methods
- PyPI trusted publishing via GitHub Actions with OIDC authentication
- PyPI version and download badges in README
- `ContextTrail.query()` filters for exact provenance and freshness status values
- **Annotation retrieval API**: `ContextTrail.get_annotations(record_id)` and
  `StorageBackend.get_annotations(record_id)` (implemented in `SQLiteBackend`
  and `InMemoryBackend`) — read annotations for a record in insertion order,
  returning `[]` for non-existent or unannotated records (#27)
- New `"json_with_annotations"` export format including annotations grouped by
  `record_id` (backward compatible — existing `"json"` format unchanged) (#27)

## [0.5.0] - 2026-07-15

### Added
- **Framework integrations**: LangChain `ProvenaCallback` and LlamaIndex `ProvenaPostprocessor`
- **OpenTelemetry export**: Span emission for every governance event (`provena[otel]`)
- **CLI tools**: `provena audit`, `provena verify`, `provena report`, `provena summary`
- **FreshnessChecker**: Regex-based temporal detection (ISO dates, month-year, quarters, contextual years)
- **HMAC-SHA256 signing**: Optional compliance mode with external signing key
- **Config validation**: `max_age_days` and `max_content_bytes` validated on construction
- **InMemoryBackend**: For testing without filesystem side effects
- **SQLite schema versioning**: `user_version` pragma with automatic migration
- **`trail.annotate()`**: Human oversight annotations (EU AI Act Art. 14)
- **`trail.explain()`/`summary()`**: Governance transparency (EU AI Act Art. 13)
- **Error resilience**: Governance failures never crash user code
- **Content type dispatch**: Automatic handling of str, bytes, list, dict, LangChain Documents
- **226 tests** with 89% coverage across all components

### Architecture
- Pure Python, zero stdlib-only dependencies for core
- SHA-256 hash-chained Merkle audit trail
- Frozen dataclasses with slots for all models
- Per-instance threading locks for thread safety
- Append-only SQLite with WAL mode

## [0.1.0] - 2026-07-13

### Added
- Initial implementation: `ContextTrail`, `@trail.track` decorator
- Core models: `ContextEntry`, `TrailRecord`, `ProvenanceMetadata`, `ValidationResult`
- `ProvenanceValidator` with configurable required fields
- `HashChain` with SHA-256
- `SQLiteBackend` with append-only storage
- `ContextSource` enum: retriever, tool, agent, memory, mcp, custom

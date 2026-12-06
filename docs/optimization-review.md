# Workflow and optimization review

## Code reduction and performance follow-up

The latest pass starts from merged PR #8,
`7152af07098c847b6d2d86e822e99b85ba64d090`. Runtime Python source drops from
**5,522 to 5,472 lines**, with **46 fewer statements** and 2,431 fewer bytes across
the same 12 modules. Tests and documentation are excluded from those counts.

Repeated Ollama chat/download stream readers now share one parser. Teletype and
server validation share their existing type/shape checks, while appearance still
lives in its own JSON file and invalid edits retain the last valid settings.
Image generation uses the common artifact registry directly, removing a duplicate
metadata write and the separate image-path lookup logic. Unused helpers,
instructions and imports were removed.

Background-task history copies now use one write transaction. Attachment branches
copy directly within SQLite in one transaction, without loading large document
bodies into Python. New jobs record all initial options in one INSERT. Artifact
HTTP responses stream 64 KiB chunks instead of allocating a complete file body.

Spreadsheet metrics share one accumulator per column, including counts, so asking
for sum/mean/min/max/count parses each numeric input once. Context shaping measures
each pass once and removes excess text/rows in batches, retaining source labels,
navigation and whole numeric values. Terminal control filtering uses a single
regular-expression pass.

The [recorded comparison](test-evidence/reduction-benchmarks.json) runs the pinned
baseline and current code in separate Python processes, using local synthetic
inputs. These are application-overhead measurements; no model inference, GPU,
DNS or internet latency is measured. Timings vary by machine and run.

| Probe | Before | After |
| --- | ---: | ---: |
| SQLite connections for a 200-message task snapshot, including verification | 211 | 12 |
| Same task snapshot | 675.244 ms | 18.871 ms |
| Five grouped metrics over 20,000 table rows | 260.840 ms | 132.250 ms |
| Fit five web-source records into context | 8.881 ms | 0.244 ms |
| Format 100,000 terminal chunks | 130.837 ms | 111.267 ms |

Unchanged probes remain in the raw record: attachment context still uses five SQL
reads and 6,272,000 text characters; crawler requests still use four HTTP fetches,
one robots fetch and three DNS checks. No additional speedup is claimed for those
paths. Existing worker isolation, model restoration and web permissions remain.

```sh
python3 tests/benchmark_runtime.py --baseline-ref 7152af07098c847b6d2d86e822e99b85ba64d090
```

[All 250 tests pass](test-evidence/reduction-unittest.txt), including snapshot
ordering/scope, figure persistence, exact metrics and quality counts, source
navigation, Unicode/control filtering, protocol failures and artifact replay.
Server/client configuration and Python syntax checks also pass. No dependency or
setting is added; existing files need no migration for this pass.

## Earlier workflow consolidation

The earlier pass below starts from merged PR #6, commit
`b98473fced134dad36c88a64df5ebe6792d84987`. Its two approved larger changes were a
unified file-artifact workflow and consolidated editable server settings.

## Data flow

```mermaid
flowchart TD
    T["Teletype prompt and files"] --> H["Harness: snapshot and context"]
    H --> M["Selected chat model"]
    M --> R{"Needed context or output"}
    R --> P["Document readers / vision observations"]
    R --> W["Satellite crawler over ZeroMQ"]
    R --> F["Structured file / image renderer"]
    P --> H
    W --> H
    F --> A["Private artifact registry"]
    A --> T
```

Conversation, job, upload, permission and artifact references remain on halServer.
Models can request local evidence, web pages or output files without requiring users
to copy tool results. Inference locks serialize model use; bounded job overlap lets
other conversations proceed while a turn waits for a human or external task.

## Fewer runtime files

That consolidation reduced root Python/configuration files from **16 to 14**, before
the table-analysis module was added. Tests and review
evidence are additional development files and are not counted as runtime reduction.

| Previous organization | Current organization |
| --- | --- |
| `teletype.py` + `teletype_window.py` | One frontend, with Tk imported only for the native window |
| `model_routing.py` + `image_backend.py` | One module also runs the isolated image subprocess |
| `harness.json`, `upload_settings.json`, `image_generation.json` | `server.json` with named sections |
| PNG-only artifact delivery | `artifacts.py` serves files and existing PNGs through one registry |
| Repeated validation/writing logic | `server_config.py` validates and atomically writes server settings |

Satellite remains a standalone deployable file. Optional dependency lists remain
separate so document or diffusion packages need not be installed for basic chat.
Teletype appearance stays client-local; generated hardware allocation stays in
`STATE/config.json` rather than mixing machine probes with editable settings.

## Measured overhead

The [recorded benchmark](test-evidence/optimization-benchmarks.json) runs old/new
code in separate Python processes. Its input is synthetic and local: no inference,
real DNS or public web fetches. Times vary by machine and filesystem.

| Probe | Before | After |
| --- | ---: | ---: |
| SQLite token-event transactions, 1,000 six-character chunks | 1,000 | 25 |
| Same logging probe | 2,244.050 ms | 58.068 ms |
| Messages loaded for context from a 4,005-message transcript | 4,005 | 5 |
| Same history probe | 18.734 ms | 0.341 ms |
| SQL reads building context with 32 documents | 67 | 5 |
| Attachment text characters read in that probe | 18,816,000 | 6,272,000 |
| Same attachment probe | 75.696 ms | 37.365 ms |
| Formatting 100,000 terminal chunks | 1,315.616 ms | 113.845 ms |
| HTTP / robots / DNS operations for three same-origin crawls | 6 / 3 / 9 | 4 / 1 / 3 |

Repeat from the repository, with the pinned baseline available in git:

```sh
python3 tests/benchmark_runtime.py --baseline-ref b98473fced134dad36c88a64df5ebe6792d84987
```

First-token events remain immediate; subsequent fast chunks are coalesced and
flushed before tools, completion or failure. Context queries read complete recent
turns, while full history remains available for replay. Metadata polling no longer
reads document bodies. Repeated tool rounds can reuse bounded evidence caches.

The client shares status snapshots, caches credentials while checking file identity
for restarts, batches output, and drains queued events without redundant state
requests. Native rendering yields between bounded frames and preserves scroll
position. The composer supports multiline code/document instructions.

Crawler robots rules use a five-minute, 128-origin cache with one in-flight fetch
per origin. Each new page and redirect is still checked for a public address.
Documentation text keeps code indentation, paragraphs and table boundaries.
Several documentation URLs can be fetched in one bounded model tool call, and
source IDs are unique across retained jobs/rounds.

## Use cases

| Use case | Improvement | Practical boundary |
| --- | --- | --- |
| Code review/generation | Source/build-file ingestion, multiline composition, downloadable source files | Generated code is not executed/tested automatically |
| Documents | Snapshot/readiness flow, bounded repeated retrieval, styled DOCX creation; follow-up adds figure selection | Raster figure limits apply; native Office charts/SmartArt need rendered input |
| Spreadsheet processing | openpyxl-first XLSX; follow-up adds isolated filtering and grouped decimal analysis | Cached values only; configured row/group bounds; no formula execution |
| Spreadsheet generation | Structured literal-value XLSX/CSV files and verified downloads | No spreadsheet formula engine |
| Image understanding | Vision observations return to selected chat model; exact repeated questions reuse observations | Four images per inspection call; no trained-model accuracy claim |
| Image generation | Fewer modules, isolated worker and shared artifact registry | Pipeline still loads per job and unloads to release GPU memory |
| Web research | Robots/DNS reuse, batched page reads, useful source formatting and unique citations | No JavaScript rendering, authenticated sites, PDFs or parallel page fetching |

## Settings migration and checking

On first use without `STATE/server.json`, the loader merges repository defaults with
legacy `STATE/harness.json`, `upload_settings.json`, and `image_generation.json`.
It validates the entire result, then publishes it atomically with private permissions.
Original files remain unchanged. An existing `server.json` is authoritative.
Unknown fields, duplicates, nonfinite numbers and invalid values are reported with
their section/field. Bad legacy files do not produce a partial migration.

```sh
python3 halServer.py config-check
python3 halServer.py config-format
python3 halServer.py config-check --config-file /path/to/server.json
```

Formatting validates before replacing a file and uses canonical two-space JSON.
Server edits take effect after restart. Client appearance still validates/reloads
on observed edits; invalid changes retain the last valid settings.

## Verification and remaining design choices

See [complete test output](test-evidence/optimization-unittest.txt). Tests exercise
real CLI subprocesses, authenticated HTTP uploads/downloads, local HTTP pages,
CURVE ZeroMQ, Word parsing, Excel round trips, reconnect caches, concurrent human
waits, bounded context, and model/image lifecycle fixtures. No new dependencies
were added. Native dialogs, real OCR/vision/diffusion weights, GPU memory behavior
and public search need target-machine validation.

Warm document/image workers could reduce repeated import/model-load costs, but
would change memory residence, GPU scheduling and timeout recovery. They remain
isolated until measured on the target hardware and a lifecycle design is approved.
The approved follow-up adds [document figure extraction and deterministic table
analysis](tables-and-diagrams.md), using the existing subprocess, vision and artifact
workflows. The measurements above describe the earlier optimization change, not
the additional extraction/analysis work. Sandboxed code execution and a fully
asynchronous job scheduler remain separate design choices.

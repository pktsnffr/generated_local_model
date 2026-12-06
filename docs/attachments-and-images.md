# Attachments and temporary model routing

## Attach a file or directory

Base requirements support source/text, CSV and XLSX. Install
`requirements-documents.txt` for Docling documents/OCR and native drag/drop. In Teletype:

```text
/upload "/home/gnat/Documents/report.pdf"
/upload "/home/gnat/Documents/research folder"
/files
What were the largest expenses in budget.xlsx?
/detach ATTACHMENT_ID
```

Multiple quoted paths are accepted. The native window has file/directory pickers
and, when tkinterdnd2 is installed, native drag-and-drop. Ordinary terminals that
paste quoted dropped paths are also supported. Uploads are read from the client,
not by asking the server to open an arbitrary client-supplied filesystem path.
For conversational selection, ask **“Let me upload a report, then summarize it.”**
The model can request a file picker/path prompt and resume after preprocessing.
For one-step submission use `/upload "path" -- prompt`, or compose text before a
native picker/drop. See [prompt workflows](context-workflows.md).

Files are immutable snapshots: changing the original after upload does not change
the evidence used by existing jobs. Attachments, original bytes, parsed text,
structured Docling output and job references remain on halServer after disconnect.
`/detach` excludes a file from future prompts; it does not erase archived evidence.
Background task branches inherit their own references to the selected snapshots.

Each job captures current attachment IDs, including pending conversions. Submitting
a prompt while files are preprocessing waits for those snapshots; `/upload` normally
waits for completion itself. Later uploads do not change that job's context unless
explicitly selected through its upload request. Closing the terminal leaves preprocessing running.
Server restart marks unfinished conversions failed; completed conversions remain
available, and interrupted files can be uploaded again.

## Preprocessing

| Input | Processing |
| --- | --- |
| PDF | Docling Markdown, structured export and recognized figure images |
| DOCX, PPTX | Docling text when available; local text fallback and embedded raster images |
| XLSX | openpyxl by default; sheet names, formula text and cached values; optional Docling |
| Source/build files, CSV, TSV, JSON, TXT, Markdown | Bounded data-only text/tabular normalization |
| PNG, JPEG, WebP, TIFF, BMP | EXIF orientation normalization, size-limited PNG for vision, optional Docling OCR |

Docling runs in a separate CPU subprocess with remote model services disabled.
Heavy dependencies are imported only inside preprocessing or generation workers.
Conversions have a timeout, Office archives have decompressed-size/entry limits,
and snapshots have byte/count limits. Spreadsheet formulas are recorded, never
recalculated; an absent cached value is not presented as a computed result.
Directories skip hidden entries, unsupported files and symlinks. Selecting a
symlink root is rejected. Archives supplied as standalone ZIPs are not accepted.

Default limits in the `uploads` section of `STATE/server.json` are 16 MiB/file, 32 active files per
conversation, 64 MiB/client batch, 200,000 extracted characters/file, and 120 seconds
per conversion. XLSX/CSV fallback readers inspect at most 1,000 rows and 100 columns.
Images are limited to 25 million pixels and normalized to a 1,536-pixel long edge.
The current model receives at most four normalized images per prompt.
Document figure extraction defaults to 12 pictures and 16 MiB of normalized images
per file. The model can select later figures with `inspect_images` and the refs from
`read_attachments`. Linked images are not fetched. Native Office charts, SmartArt
and unsupported vector formats require a rendered PDF/PNG. See
[tables and diagrams](tables-and-diagrams.md) for extraction limits and settings.
`uploads.spreadsheet_parser` selects `openpyxl` (default) or `docling`. The default
avoids loading document models for already structured spreadsheets. Empty padding
is omitted; row/column/text truncation remains visible in conversion metadata.

OCR/layout models must be available locally by default. For example:

```sh
python3 -m pip install -r requirements-documents.txt
docling-tools models download --output-dir /absolute/path/docling-models
```

Set `docling_artifacts_path` in the `uploads` section of `STATE/server.json` to that directory and
restart halServer. Alternatively set `allow_model_downloads=true` to permit first-use
model downloads. Missing Docling models fail document conversion with an error;
image originals still remain usable by a vision model when OCR is unavailable.
Neither original files nor their text are sent to the satellite automatically.

Text excerpts are selected by query/file-name relevance within a configurable
context budget. This is bounded retrieval, not a claim that every page/row is in a
single prompt. Ask about a named file or detach unrelated files for focused work.
The full parsed result is stored in the snapshot's `parsed.json`; the event log
records which excerpts and image references were used. Attachment content is
labeled untrusted data in the model context.
The harness caches unchanged excerpts within a turn and successful observations
for the same immutable images/question. Both caches are bounded and reset on restart.

For calculations, the model can use `analyze_table` on the original CSV/TSV/XLSX
snapshot instead of the bounded text preview. It supports filters, exact decimal
totals, grouped summaries and exports. Formula caches are read without evaluating
formulas; missing caches and excluded values are reported. See the
[analysis workflow](tables-and-diagrams.md#compute-from-uploaded-tables).

## Generate downloadable files

Ask for the desired file in an ordinary prompt. The model can call `create_artifact`
after using attachment/web evidence, and Teletype downloads the returned file.
The same private registry and authenticated endpoint serve these files and PNGs.

| Output | Structured tool arguments |
| --- | --- |
| Source, Markdown, text | `name`, `text` |
| JSON | `name`, `data` |
| CSV | `name`, `rows` |
| DOCX | `name`, `document: {title?, blocks: [...]}` |
| XLSX | `name`, `sheets: [{name, rows}]` |

DOCX blocks are headings, paragraphs or tables; generated documents include basic
styles. XLSX outputs include sheet names, header formatting and a frozen first row.
Cells contain literal values, including formula-like strings; no code, macros or
formulas execute. This is file rendering, not a calculation engine or code sandbox.

Creation is bounded to 2 MiB of structured arguments, 50,000 cells, 10,000 rows,
100 columns and 16 sheets; files are limited to 16 MiB. Metadata includes filename,
MIME type, size, timestamp and SHA-256. Incomplete creation is never published.
Names cannot contain directories or reserved filesystem names. Word/Excel output
uses the standard library and the existing openpyxl dependency.

Files appear as `FILE>` paths in the CLI and folder links in the native window.
PNG output also has image previews. Reconnect reuses downloaded files after size/hash
verification; modified local copies are replaced from the immutable server snapshot.
Use a different copy for edits you want to retain. File references remain in history.

## Chat and vision models

`/models` lists the workers selected at setup. `/model NODE` changes the conversation's
preferred worker and persists that preference without clearing history. Selecting
by an unambiguous running model name also works. Use halServer setup to change the
set of installed/running workers; this command does not silently download models.

If the preferred worker lacks vision, a running vision worker first produces
prompt-specific observations from image attachments. The preferred model then
uses those observations for reasoning and the final answer. `inspect_images` can
ask focused follow-up questions, and `read_attachments` retrieves different excerpts.
The preferred model remains selected throughout. When no
vision worker exists, only OCR/extracted text is supplied, with a limitation note.
Ollama's actual `/api/show` capabilities determine which workers can see images.

## Image generation

Install `requirements-images.txt` in the same Python environment used by halServer.
On first start, it creates the `images` section of `STATE/server.json`. Enable it, select a model
and `cpu`, `mps` or `cuda:N`, then restart halServer. The default SD-Turbo template
uses 512×512, one step and guidance 0; other models may need different settings.
See the [SD-Turbo model card](https://huggingface.co/stabilityai/sd-turbo) and the
[Diffusers pipeline API](https://huggingface.co/docs/diffusers/api/pipelines/auto_pipeline).

Weights are cache-only unless `allow_downloads=true` is explicitly set. There is no
hosted generation fallback. `use_safetensors` is required. Pipeline dependencies,
model licenses, device support and memory requirements must be checked on the
model machine; catalog fit estimates for Ollama chat models do not cover diffusion.

```text
/model node-1
/image A watercolor landscape with mountains at dawn
Continue our earlier discussion.
```

The harness also exposes `generate_image` to capable chat models. Clear initial
requests such as "Create an image of ..." route directly, so a text-only model is
not asked to fabricate an image. Other phrasings can use the model tool or `/image`.
Negative requests such as "Do not generate an image" do not trigger this rule.
This is text-to-image generation; attached images are not automatically used for
image editing or image-to-image diffusion.

For a shared CUDA/Metal device, the manager locks affected chat workers, unloads
their resident model, runs Diffusers in a separate process, and reloads them in
cleanup after success, failure or timeout. The image process exits before model
reload, releasing its allocations. CPU generation leaves GPU chat workers resident.
Image work is serialized to avoid loading multiple diffusion pipelines together.
The preferred conversation worker never changes. Reload failures are reported;
an image already saved remains available even if reloading the chat model fails.

Artifacts are private PNGs under `STATE/generated`, with model/seed/dimension
metadata. The authenticated artifact endpoint supplies a copy to the client,
normally under `STATE/downloads`. Configure a different client download directory
or disable native image previews in `teletype.json`. Image references replay when
the conversation is reopened. Closing the terminal does not cancel server work.

## Verification

The feature test output is in [uploads/routing checks](test-evidence/uploads-unittest.txt).
Tests cover actual file-byte uploads, subprocess preprocessing, CSV/XLSX data,
image normalization, a real terminal directory-upload workflow, persistent
attachments/model selection, capability routing, generated PNG delivery/replay,
and cleanup/restoration after generation failure or timeout.

Docling and Diffusers adapter calls use fixtures because their packages/model
weights are unavailable here. GPU unload/reload uses mocked Ollama responses;
no real image synthesis or native desktop drag-and-drop is claimed by these tests.
The existing ZeroMQ/local HTTP integration tests remain part of the suite.
The [current integrated run](test-evidence/optimization-unittest.txt) covers
ordinary-prompt research, upload requests, snapshot/retrieval behavior, artifact
downloads/reconnect, real DOCX parsing and XLSX round trips.
The [tables and diagrams run](test-evidence/tables-diagrams-unittest.txt) adds full
source analysis, exact arithmetic, actual Word/PowerPoint image packages, figure
selection and persistence. PDF/Docling adapters and vision inference use fixtures.

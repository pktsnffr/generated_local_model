# Tables and document diagrams

Upload a file with an ordinary prompt. The harness exposes table calculations and
document figures to the loaded model; Teletype keeps the same upload, task and file
download controls.

```text
/upload "sales.csv" -- Total revenue by region and save totals.xlsx.
/upload "architecture.pptx" -- Explain the diagram on slide 6.
/upload "report.pdf" -- Compare the figure caption with the diagram itself.
```

Model decisions and visual accuracy depend on the loaded models. Full query
results, source identifiers and visual observations remain in server events even
when their model-context previews are shortened.

## Compute from uploaded tables

`analyze_table` reads the immutable uploaded CSV/TSV/XLSX source, not the first
1,000 rows in its text preview. The model should first describe unfamiliar columns
and worksheets, then calculate. Only files in the current job's snapshot are
eligible; delegated tasks retain their own snapshot references. Source hashes are
verified before analysis.

| Operation | Result |
| --- | --- |
| `describe` | Column names, missing/nonnumeric counts, sums and numeric ranges |
| `select` | Selected columns and rows, optional filters and stable sorting |
| `aggregate` | Optional grouped `sum`, `mean`, `min`, `max` and `count` metrics |

For example, a model tool call after discovering the columns:

```json
{
  "attachment_id": "0123456789abcdef0123456789abcdef",
  "operation": "aggregate",
  "group_by": ["Region"],
  "filters": [{"column": "Revenue", "op": "gte", "value": 0}],
  "metrics": [{"op": "sum", "column": "Revenue", "as": "total_revenue"}],
  "sort": [{"column": "total_revenue", "direction": "desc"}],
  "export": "totals.xlsx"
}
```

The example ID is a placeholder. Tools use the real attachment ID supplied by the
harness. These are declarative queries: no expressions, SQL or Python execute.

- Filters are ANDed. Supported operators: `eq`, `ne`, `gt`, `gte`, `lt`, `lte`,
  `contains`, `in`, `is_empty`, `not_empty`. String equality preserves identifiers
  such as `"001"`; JSON numbers request numeric comparison. Ordered string
  comparisons and `contains` are case-sensitive. Numeric strings must use a dot
  decimal separator, optionally an exponent; currency signs/thousands separators
  are not guessed.
- Headers default to row 1; `header_row` can select another row. Blank labels
  become `column_N`; whitespace is normalized and duplicate labels get a `__2`
  suffix. `describe` returns the original labels too. Use `column_offset` and
  `limit` to inspect a wide header in smaller pages.
- XLSX uses the first worksheet unless `sheet` names another. Results list
  available worksheets. CSV defaults to comma and TSV to tab; an explicit
  `delimiter` may be comma, tab, semicolon or pipe. CSV/TSV must be UTF-8.
- Numeric sums are exact decimal calculations within the accepted bounds: up to
  50 significant input digits and adjusted exponents from -100 to 100. Means
  round to 34 significant digits using half-even rounding. Numeric aggregates
  return decimal strings to preserve precision in model context and JSON/CSV.
- Blank rows are counted but excluded. Numeric metrics exclude blank cells;
  `count` without a column counts matched rows and `count` with a column counts
  nonblank cells. No numeric data yields `null`, rather than an invented zero.
- Formula cells use stored cached values, without evaluation or external links.
  An uncached formula affecting a metric/filter/group raises an error by default,
  as do nonnumeric values in numeric metrics. An explicit `on_invalid: "skip"`
  permits exclusions and reports their counts. `describe` reports quality without
  treating ordinary text columns as errors. Recalculate and save in a spreadsheet
  application when updated formula results are needed.

Each query runs in a disposable CPU subprocess. The default cap is 100,000 data
rows, 100 columns, 1,000 groups and 30 seconds including the analysis queue wait.
Up to 12 filters, four grouping/sort columns and 16 metrics are supported. Hitting
a row/group/time limit returns an error; it never presents a partial total as a
complete result. Preview `limit` defaults to 20 and is at most 100; context shaping
may reduce it further without clipping numeric strings.

An optional `export` filename creates the complete computed result as CSV, JSON or
XLSX, independently of the preview limit. Existing artifact limits still apply:
50,000 cells, 10,000 rows including headers, 2 MiB structured input and 16 MiB file
size. Narrow a large export with filters/columns. XLSX aggregate values with more
than 15 significant digits are kept as text to avoid Excel precision loss; shorter
ones are written as numeric cells. Formula-like strings remain literal text.
Download and reconnect behavior matches other generated files.

## Inspect document diagrams

| Input | Extracted visual content |
| --- | --- |
| PDF | Pictures recognized by Docling, labeled with available page numbers and captions |
| DOCX | Internally referenced raster pictures in the main document body, with available alt/name labels |
| PPTX | Internally referenced raster pictures in presentation slide order, with slide numbers and labels |

Word/PowerPoint figure extraction uses the existing Pillow dependency and Office
ZIP/XML readers. Docling text is preferred when installed with offline resource
controls; a basic local paragraph/slide text reader is available otherwise. It
does not reproduce document layout. External image links and arbitrary local
resource links are not fetched.

PDF extraction still requires Docling and cached OCR/layout models. It enables
page/picture image generation and stores normalized picture copies separately
from the structured document export. It does not send whole pages as vision
inputs. Recognition can miss diagrams; exporting the relevant page as PNG and
uploading it directly remains useful. Native Office charts, SmartArt, vector
artwork such as SVG/WMF, headers/footers and slide-master artwork are outside the
Office picture reader's coverage. Unsupported encountered artwork produces a
warning; use a rendered PDF/PNG for those figures.

Normalized images have stable refs such as `ATTACHMENT_ID:figure-0006`. The model
can use `read_attachments` to retrieve a query-ranked manifest, then select one to
four refs with `inspect_images`. Manifests expose page/slide labels, total counts
and truncation flags; `/files ID` also exposes saved figure metadata. A direct
vision model sees the first four visual inputs in its initial context. A selected
text model receives observations from a running vision worker and remains the
answering model. Further inspections can choose later diagrams. With no vision
worker, only extracted text is available and the limitation is reported.

Images remain private on halServer with their source snapshots, survive restart
and background-task branching, and are verified against their saved hashes before
vision input. Detaching a document affects future prompts; it does not erase
existing job evidence. Completed uploads made before this feature must be
uploaded again to extract their figures.

## Settings

Edit the `uploads` section of `STATE/server.json`, validate, then restart:

| Setting | Default | Allowed range / purpose |
| --- | ---: | --- |
| `table_max_rows` | 100000 | 1–1000000 data rows per query |
| `table_max_groups` | 1000 | 1–10000 groups |
| `analysis_timeout_seconds` | 30 | 1–300 seconds, queue plus worker |
| `document_images` | true | Extract document figures |
| `document_max_images` | 12 | 1–32 figures per document |
| `document_image_budget_bytes` | 16777216 | 1–64 MiB of normalized figures per document |
| `document_image_scale` | 1.0 | 0.5–2; Docling PDF image scale |

The existing `max_image_side` (1536) and `max_image_pixels` (25 million) also apply.
Individual normalized document figures are capped at 4 MiB and reduced to fit the
remaining byte budget. Omitted/unsupported figures are reported in metadata;
images are never silently represented as inspected. PDF page images reside in
the conversion worker until it exits, so peak memory also depends on page count
and scale, not just saved picture bytes. Disable `document_images` or lower the
scale on limited hosts; the existing conversion timeout and 100-page cap remain.

Older valid settings inherit these defaults. `config-format` writes them into the
selected file so they are easy to find:

```sh
python3 halServer.py config-check
python3 halServer.py config-format
```

## Verification

[Integrated test output](test-evidence/tables-diagrams-unittest.txt) covers actual
HTTP/CLI uploads and file downloads, isolated analysis workers, exact decimal
totals beyond text-preview truncation, cached/uncached formulas, query scoping,
timeouts, real Word/PowerPoint packages, image-byte routing, later-figure
selection, background branches, restart persistence and tamper checks.

Docling PDF/Office adapter calls and model decisions/inference use fixtures.
Real PDF layout/OCR accuracy, trained vision responses and GPU behavior need a
target-machine run. No new runtime dependency is required; PDF support continues
to use `requirements-documents.txt`. See Docling's official
[figure export example](https://docling-project.github.io/docling/_generated/examples/export_figures/)
and [advanced resource controls](https://docling-project.github.io/docling/usage/advanced_options/).

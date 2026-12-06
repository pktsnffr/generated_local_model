# Working through ordinary prompts

The model chooses tools from the current prompt, available capabilities and evidence.
Users do not need to issue `/search` or copy crawler output. `Harness.py` builds
each model context, exposes available tools, waits for results, and selects bounded
evidence for the next reasoning step. Model judgment still depends on the loaded
model's instruction following and tool-use ability; there is no reliable automatic
test of whether a fact was in its training data.

## Research software documentation

For example, type:

> Summarize the installation and configuration documentation for ExampleDB 7.

The harness instructs the model to recognize unfamiliar software, uncertainty,
version-specific questions and missing sources. It can search for official docs,
read the returned pages, follow documentation links with another crawl, and use
the evidence in a summary with source URLs. Source navigation links survive
context shaping where space permits. Self-contained tasks can stay local.

All web reads still go through the ZeroMQ satellite crawler. `web_permission` in
the `harness` section of `STATE/server.json` controls access:

| Policy | Behavior |
| --- | --- |
| `ask` (default) | One approval per model job/turn covers its follow-up research calls; a later prompt or delegated job needs its own approval |
| `allow` | Model-chosen research runs without approval prompts |
| `deny` | Web tools are unavailable; the model receives a limitation if it attempts a call |

No permission is inherited between turns. A denial or expired decision also covers
the rest of that turn. The default eight tool rounds and per-crawl limits bound
research. Satellite failures return error evidence rather than fabricated pages.
Full crawl records remain in server events while model context gets shorter excerpts.
The instructions prohibit putting private attachment text or secrets into searches.

## Request uploads in a conversation

Examples:

> Let me upload a spreadsheet, then explain which expenses increased most.

> I want to upload an image. Read the chart and calculate the percentage change.

The model can call `request_upload` with `image`, `document`, `files` or `directory`.
The current job enters `waiting_upload`. Teletype opens the corresponding native
picker, or asks for quoted local paths in the CLI. Selecting nothing cancels the
upload and lets the model explain what is missing. Files are read only on the
client after the user's selection; model-supplied filesystem paths are never opened.

The harness waits for preprocessing, adds the selected snapshots to the job, and
continues the original prompt. It exposes failed conversions as errors. It does
not require a second copy of the prompt. `upload_timeout_seconds` defaults to 900
and bounds selection and preprocessing waits; old harness config files inherit it.

Closing Teletype leaves the job and uploads on halServer. Reconnect and use
`/watch JOB_ID` to answer a pending upload request. `/cancel-upload REQUEST_ID`
cancels it without choosing a file. A server restart marks unfinished jobs
interrupted and expires pending requests; completed files remain available.

## Send a file and prompt together

In the native window, type the prompt, then choose **Upload files**, **Upload
directory**, or drop the files. Teletype queues that selection and prompt together,
uploads and preprocesses the files, then submits the prompt. A selection without
text attaches files for a later prompt.

In a regular terminal:

```text
/upload "/home/gnat/Documents/report.pdf" -- Summarize the key risks.
/upload "/home/gnat/Documents/project data" -- Compare the budgets in these files.
```

The API also accepts a prompt while current attachments are still converting. A
job captures ready, failed and pending attachment IDs at submission, then waits for
those conversions. Files uploaded later are excluded unless explicitly selected
through that job's upload request. Background tasks inherit the same snapshot rule.

## Use vision before reasoning

Documents use Docling preprocessing/OCR as configured; spreadsheets and text also
have local readers. Extracted PDF pictures and embedded Word/PowerPoint raster
figures enter the same vision workflow as uploaded images. For images on a text-only selected model, the
harness asks a running vision worker for prompt-specific observations, visible
text and uncertainties. It supplies those observations to the selected chat model
for calculation, reasoning and the final answer. The helper receives image data
and a focused question, without web/delegation tools. The session model stays selected.

If the selected model already supports vision, it can read the normalized images
directly. With no available vision worker, only OCR/text is used and the limitation
is identified. Inspection errors return to the chat model as errors. Each vision
call handles at most four images and labels which files/figures were inspected.
`read_attachments` exposes figure refs and page/slide labels; the model can request
another subset with `inspect_images(image_refs=[...])`. Ask, for example,
“Explain the diagram on slide 6 and compare it to the summary.” Native Office
charts/SmartArt and unsupported vectors need a rendered PDF/PNG.

The model can use `read_attachments` with a focused query or file IDs to retrieve
different excerpts as its task changes. File IDs are restricted to the current
job's snapshot. The harness reserves context space for the current inventory,
question-relevant excerpts, visual observations, and complete tool-call/result
chains; older turns are omitted when needed. Full history and evidence stay stored.

Image-creation requests that use attachments or require an upload are interpreted
by the chat model first. It can then call the configured image-generation backend
with an informed prompt and return to chat. The current generation backend is
text-to-image; attaching an image does not enable pixel-preserving image editing.

For code, document and spreadsheet output, the model can use `create_artifact` to
save a downloadable file from structured content. Input data, reasoning and file
creation stay within the same job. See [artifact formats](attachments-and-images.md#generate-downloadable-files).
For CSV/TSV/XLSX arithmetic, the model can call `analyze_table` to describe columns,
filter records, compute grouped decimal totals and export the computed result.
This reads the complete stored source within configured limits, rather than adding
numbers from a truncated excerpt. There is no arbitrary code execution or formula
recalculation. See [tables and document diagrams](tables-and-diagrams.md).

`harness.max_parallel_jobs_per_model` permits up to four overlapping jobs by
default, so one conversation awaiting an upload/permission need not block another.
The per-model lock still serializes inference. Once all configured job slots are
waiting, later jobs remain queued. This is bounded overlap, not a new scheduler.

## Implementation and validation

`Harness.py` owns the tool instructions, attachment readiness, retrieval, vision
inspection and context construction. `halServer.py` persists jobs, upload requests
and decisions, and dispatches tools. Teletype handles file selection and display.
`POST /uploads/respond` accepts a pending request ID with attachment IDs from that
request's conversation, or `cancelled: true`; duplicate/resolved requests and
cross-conversation selections are rejected.

See [workflow test output](test-evidence/context-workflows-unittest.txt). The tests
run actual terminal subprocesses, HTTP uploads, local pages and encrypted ZeroMQ,
with scripted model decisions. They do not measure the research judgment of a
particular open-weight model. Native dialogs, real vision/OCR weights, public search
and GPU inference need validation on the target machine.

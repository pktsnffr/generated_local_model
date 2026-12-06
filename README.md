# halServer + Teletype

Run local models behind a persistent server. Reopen Teletype without losing
conversations, uploads, generated files or background tasks.

## Start

Requires Python 3.10+ and [Ollama](https://ollama.com/download).

```sh
python3 -m pip install -r requirements.txt
python3 halServer.py setup
python3 teletype.py                 # --window / --new-window for the native UI
```

Setup detects hardware, selects models, and starts the service. If Ollama is
missing, setup/start offers its official installer with a yes/no prompt (default
no). Windows uses `irm https://ollama.com/install.ps1 | iex` after approval.
Unattended starts require Ollama already installed; demo mode skips installation.

Wait for `READY` in `STATE/server.log` on first model download/benchmark.
Use `halServer.py start`, `status`, or `stop` afterward. Terminal connections reuse
running models. `STATE` defaults to `~/.local/state/halServer`; use `--state-dir`
on both programs or set `HAL_STATE_DIR` to change it.

## Use ordinary prompts

- “Summarize the installation documentation for this software.” The model can search
  and read documentation through the satellite without a `/search` command.
- “Let me upload a chart, then calculate the percentage change.” The harness can
  request files, wait for preprocessing, inspect images, and continue the task.
- “Turn these sales files into a Word report and an Excel workbook.” Generated files
  are saved, downloaded, and restored with conversation history.
- “Review this source directory and save recommendations as review.md.” Source files
  are read as data; generated code is saved without execution.
- “Explain the architecture diagram on slide 6.” Embedded document figures can
  use a running vision model, then return observations to the selected chat model.
- “Group sales.csv by region, total revenue, and save totals.xlsx.” Table tools
  calculate from the stored source and produce a downloadable result.

In the native window, compose a prompt before selecting/dropping files to send
both together. Enter sends; Shift+Enter adds a line; Ctrl+Enter also sends.
The CLI supports `/upload "path or directory" -- prompt`.

| Command | Action |
| --- | --- |
| `/files`, `/files ID`, `/detach ID` | Inspect or exclude attachments |
| `/models`, `/model NODE` | List/select running chat models; retain history |
| `/image prompt`, `/images` | Generate an image or inspect its settings |
| `/task prompt`, `/jobs`, `/watch ID` | Run or reconnect to background work |
| `/approve ID`, `/deny ID` | Decide web permission; default is one approval per job |
| `/search query`, `/browse URL` | Optional explicit web shortcuts |
| `/new`, `/sessions`, `/session ID`, `/history` | Manage persistent conversations |
| `/config show`, `/help`, `/quit` | Settings, commands, disconnect |

## Inputs and outputs

| Use case | Processing |
| --- | --- |
| Code/config/text | Source-aware directory uploads; bounded excerpts; downloadable source/Markdown/JSON |
| Spreadsheets | CSV/TSV/XLSX filtering, exact totals and grouped summaries; downloadable computed results |
| Documents | Optional Docling PDF/OCR; Word/PowerPoint text and embedded raster figures; styled DOCX output |
| Images | Normalized uploads; vision observations returned to the selected chat model |
| Image generation | Optional local Diffusers worker; affected chat models reload after completion/failure |

```sh
python3 -m pip install -r requirements-documents.txt  # Docling, native drag/drop
python3 -m pip install -r requirements-images.txt     # Local image generation
```

Prefetch Docling OCR/layout weights for offline use. Image generation starts
disabled: configure `images.enabled`, `images.model` and `images.device` in
`STATE/server.json`, cache the weights or explicitly allow downloads, then restart.
Native fonts need Tk (`python3-tk` on Linux); external terminals control their own fonts.

## Configuration

| File | Purpose |
| --- | --- |
| `STATE/server.json` | Editable `harness`, `uploads`, and `images` sections |
| `teletype.json` beside the client | Font, colors, symbols, window and upload UI; validates/reloads on changes |
| `STATE/config.json` | Generated hardware/model allocation plan from setup |

Existing harness/upload/image settings migrate automatically into `server.json`
on first use; originals are preserved. Once created, edit `server.json`. An explicit
`--harness-config PATH` remains supported as an override. Restart the server after
server-setting changes; appearance changes apply live.

```sh
python3 halServer.py config-check
python3 halServer.py config-format                 # Validate, then format JSON
python3 teletype.py --check-config
```

Use `--config-file PATH` with server check/format commands to select an exact file.
See [workflow and optimization review](docs/optimization-review.md),
[uploads/artifacts](docs/attachments-and-images.md), [crawler/harness](docs/crawler-harness.md),
[tables and document diagrams](docs/tables-and-diagrams.md),
[model setup](docs/model-management.md), and [prompt workflows](docs/context-workflows.md).

## Checks and examples

```sh
python3 -m unittest discover -s tests -v
python3 tests/benchmark_runtime.py --baseline-ref main
```

[Current test output](docs/test-evidence/tables-diagrams-unittest.txt) and
[before/after overhead measurements](docs/test-evidence/optimization-benchmarks.json)
use local services and model fixtures. Real models/GPUs, native desktop dialogs and
public search egress need target-machine validation.

<details>
<summary>Earlier server and terminal captures (demo inference)</summary>

![Detached server and status API](docs/test-evidence/server.png)

![Chat, background task and reconnection](docs/test-evidence/teletype.png)

</details>

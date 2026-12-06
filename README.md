# halServer + Teletype

Run local models behind a persistent server. Close and reopen Teletype without
losing chat or background jobs. Attach documents, analyze images, browse through
a satellite crawler, and temporarily route image creation to a local diffusion model.

## Start

Requires Python 3.10+ and [Ollama](https://ollama.com/download).
`setup` and `start` check for Ollama and, when missing, show the official installer
command and ask **yes/no** (default: no). On Windows, approval runs PowerShell with
`irm https://ollama.com/install.ps1 | iex`; Linux/macOS use the official shell
installer. Installation is checked again before startup continues. Demo mode skips
this check; unattended starts require Ollama to be installed already.

```sh
python3 -m pip install -r requirements.txt
python3 halServer.py setup       # Detect hardware, choose models, start the server
python3 teletype.py              # Or --window / --new-window for the native Tk UI
```

First setup downloads and benchmarks the selected chat models; wait for `READY`
in `~/.local/state/halServer/server.log`. Later terminal connections reuse them.
Use `halServer.py status`, `stop`, or `start` to manage the service.

## Work in Teletype

Use ordinary prompts: **“Summarize the documentation for this software”** lets the
model search and read relevant pages; **“Let me upload a chart, then explain it”**
lets it request files and continue after preprocessing. The harness manages
evidence, context limits and temporary model use. [Workflow details](docs/context-workflows.md).

| Command | Action |
| --- | --- |
| `/upload "path" -- prompt` | Attach files/directory and optionally run a prompt |
| `/files`, `/files ID`, `/detach ID` | Inspect preprocessing or exclude a file from future prompts |
| `/models`, `/model NODE` | List/select running chat models without clearing history |
| `/image prompt`, `/images` | Generate an image or inspect the image backend configuration |
| `/search query`, `/browse URL` | Optional shortcuts; the model can choose web tools itself |
| `/approve ID`, `/deny ID` | Respond to a web-access request |
| `/task prompt`, `/jobs`, `/watch ID` | Start, inspect, or reconnect to background work |
| `/new`, `/sessions`, `/session ID` | Create or reopen a conversation |
| `/history`, `/config`, `/help`, `/quit` | History, appearance settings, help, disconnect |

The native window includes **Upload files** and **Upload directory** buttons.
With `tkinterdnd2` installed, drop files or directories into the window. Most shell
terminals also support dropping paths; press Enter to attach them.
In the native window, write a prompt before choosing/dropping files to send both.

## Documents, spreadsheets, and images

```sh
python3 -m pip install -r requirements-documents.txt
```

Uploads are copied to private server storage and processed in the background.
Docling handles PDF, DOCX, PPTX, XLSX and image OCR; CSV/JSON/text use lightweight
readers, with an openpyxl fallback for XLSX. Formula text and cached values are
preserved; formulas and macros are never executed. Image inputs are normalized for
vision models. Relevant bounded excerpts enter subsequent prompts automatically.

Prefetch Docling's OCR/layout models for offline use and set `docling_artifacts_path`
in the upload configuration. A running vision model can inspect image attachments
before the selected chat model reasons about the results; otherwise only extracted text is used.
See [uploads and routing](docs/attachments-and-images.md) for setup and limits.

## Image generation and returning to chat

```sh
python3 -m pip install -r requirements-images.txt
```

Edit `STATE/image_generation.json`: enable it, choose a Diffusers model and device,
and either cache its weights or explicitly allow downloads. Restart halServer.
The default template uses `stabilityai/sd-turbo` on CPU; choose a model/device that
fits your hardware and review its license. Image creation is disabled until enabled.

`/image` and clear image-creation prompts use this backend; chat models can also
request it as a tool. Shared-GPU chat workers are unloaded, generation runs in a
separate process, and affected workers are reloaded in cleanup after success or
failure. The conversation's selected model and history are retained. Saved PNGs
appear in the native window and are downloaded to `STATE/downloads` by default.

## Configuration and details

`STATE` defaults to `~/.local/state/halServer`; override it with `HAL_STATE_DIR` or
`--state-dir PATH` on both programs.

| File | Controls |
| --- | --- |
| `teletype.json` beside the client | Font, colors, symbols, window and attachment UI; validates/reloads on edits |
| `STATE/harness.json` | Web policy, context/tool budgets, upload timeout, satellite and provisioning |
| `STATE/upload_settings.json` | Upload limits, OCR, model downloads and preprocessing |
| `STATE/image_generation.json` | Image model, device, downloads, dimensions and generation limits |

Server-side settings are copied from the repository templates on first use; restart
halServer after changing them. Validate appearance with `teletype.py --check-config`.
Native fonts need Tk (`python3-tk` on Linux); external terminals control their own fonts.

- [GPU allocation, quantization and model catalog](docs/model-management.md)
- [Satellite ZeroMQ crawler, harness and web permissions](docs/crawler-harness.md)
- [Uploads, model routing, image setup and validation](docs/attachments-and-images.md)

## Checks and examples

```sh
python3 -m unittest discover -s tests -v
```

The suite uses local services and model fixtures; physical GPUs, OCR weights and
real diffusion inference require target-machine validation.
See [startup test results](docs/test-evidence/ollama-startup-unittest.txt);
installer consent and failures use subprocess fixtures, without installing software.

<details>
<summary>Earlier server and terminal captures (demo inference)</summary>

![Detached server and status API](docs/test-evidence/server.png)

![Chat, background task and reconnection](docs/test-evidence/teletype.png)

</details>

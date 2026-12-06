# halServer + Teletype

Python 3.10+ programs for running local open-weight models with a persistent,
reconnecting terminal. Inference requires [Ollama](https://ollama.com/download).
The model host and satellite use [PyZMQ](https://pyzmq.readthedocs.io/) for crawler
communication. The satellite needs outbound HTTP(S); its crawler runs as a resident
service. The command-line Teletype client uses the standard library.

`ollama_chat.py` has been refactored into these programs:

| File | Responsibility |
| --- | --- |
| `halServer.py` | Hardware detection, compatible model selection, downloads, Ollama workers, benchmarks, persistent chat/tasks, tool orchestration and HTTP service |
| `teletype.py` | Streaming terminal, conversation reconnection, background-task controls and search-permission responses |
| `satellite.py` | Resident web crawler: searches, reads public pages, and returns structured evidence over authenticated ZeroMQ |
| `Harness.py`, `harness.json` | Web-tool instructions, approval policy, context budgets, and automatic satellite provisioning |
| `crawler_transport.py` | ZeroMQ client, health checks, and SSH deployment to `gnat@satellite` |
| `teletype.json` | Validated font, color, symbol, window, prompt, history, and polling options |
| `model_manifest.json` | Offline model snapshot; the server maintains an independently updated copy |

The original Ollama HTTP transport and its protocol regression tests are retained.
The old fixed 24 GB catalog and process-local conversation history are replaced.

## Functionality examples

These captures show the actual server and terminal running in `--demo` mode.
The PNGs render captured terminal output with deterministic replies; they do not
demonstrate real model inference or GPU performance.

### Persistent server

The server starts as a detached process, exposes its status API, and retains job
results independently of the terminal. The capture also shows the initial refactor's 42 passing tests. Current crawler
and appearance checks are described in the [crawler/harness report](docs/crawler-harness.md#verification).

![halServer running in the background, API status, and passing tests](docs/test-evidence/server.png)

### Chat, background tasks, and reconnection

Teletype sends a message, starts a background task, and disconnects. Reopening it
restores the same conversation while the task continues on the same server.
The captured run reconnected in approximately 0.10 seconds and retrieved the
completed task with `/jobs`.

![Teletype chat, background task, terminal closure, and restored conversation](docs/test-evidence/teletype.png)

See the [execution report](docs/verification.md) for transcripts, measured results,
and the checks that still require the target GPUs and satellite machine.

## First run on the model machine

```sh
python3 -m pip install -r requirements.txt
python3 halServer.py resources
python3 halServer.py setup
```

Setup asks whether to refresh model metadata, how to allocate GPUs, which models to
run, and whether to poll periodically for new models. It then starts a detached
service. The service downloads the selections, checks the actual quantization,
loads and benchmarks them, and writes `READY` to its log. First launch can take a
long time; subsequent terminal connections do not reload models.

```sh
# Wait for READY in ~/.local/state/halServer/server.log, then:
python3 teletype.py
# Or launch a separate font-configurable Tk terminal window:
python3 teletype.py --new-window
```

Close the terminal using `/quit`, Ctrl+D, or its window close button. The server
continues running. Open Teletype again to restore the most recent main conversation
and inspect jobs. It restores the latest 30 messages immediately; `/history`
replays the full log and `/session ID` selects an older conversation.

```sh
python3 halServer.py status
python3 halServer.py stop
python3 halServer.py start             # Reuse saved allocation; run setup to change it
python3 halServer.py start --foreground
```

On normal startup, the harness checks the satellite crawler in the background.
A healthy matching service is reused. Otherwise it uploads the crawler over SSH,
creates its user-owned virtual environment, installs PyZMQ if needed, and starts
the remote process. `/status` reports readiness or an actionable deployment error.
Local chat remains available while the crawler starts.

Default state is `~/.local/state/halServer` (or `HAL_STATE_DIR`). Use
`--state-dir PATH` on both applications for another instance. Setup accepts
`--port 8765`, `--worker-port 11500`, and `--context-length 4096`. Each worker
gets a consecutive loopback port and its own log. Models are kept under
`STATE/models`; an existing system Ollama daemon is not reused or stopped.

## GPU allocation and quantization

With two or more detected GPUs, setup offers:

| Mode | Behavior |
| --- | --- |
| `single` | Choose one GPU for one resident model |
| `span` | One model across all detected cards of the same vendor; sets `OLLAMA_SCHED_SPREAD=1` |
| `independent` | One isolated Ollama process/model per card; supports more than two cards and mixed vendors |
| `cpu` | CPU inference, including an explicit `num_gpu=0` runtime option |

Worker visibility variables pin NVIDIA or ROCm workers to their selected devices.
Each worker generates three samples at identical generation settings. The median
reported generation tokens/second determines roles: the fastest deployed
model/card pair is **Master**, then **Slave-1**, **Slave-2**, etc. With different
models these are deployment throughput comparisons, not hardware-only benchmarks.
Benchmark settings are 96 generated tokens, temperature 0, seed 42; context is the
configured context. Roles and measured rates appear in `/status`.

Detection checks CPU affinity/container quotas, available RAM, free disk, GPU free
VRAM, and NVIDIA compute capability/driver compatibility. The catalog uses weight
size plus runtime/context headroom. These are estimates: startup also checks actual
quantization via `/api/show` and GPU residency via `/api/ps`; a failed load or CPU
spill stops startup. For spanning, visibility and the spread scheduler request
placement across cards; per-card layer placement remains Ollama's responsibility.
Inspect worker logs and vendor tools to confirm the final distribution.

GGUF Q4_K_M/Q8_0 and floating weights are the baseline format policy for supported
CUDA/Metal devices and CPU inference. Unknown GPU runtimes and unknown weight
formats are excluded. AMD/Intel devices are detected conservatively; they need an
explicit local verification profile before being offered. Special formats such as
MXFP4 also require local verification. A card's lack of native INT4 tensor cores
alone does not mean GGUF quantized weights cannot run: the runtime kernels matter.

```json
{
  "GPU-REPLACE-WITH-DETECTED-ID": {
    "formats": ["F16", "Q4_K_M", "Q8_0"],
    "runtime_index": "0",
    "evidence": "Replace with the installed runtime/driver and successful local model test"
  }
}
```

Save a verified profile locally and pass `--gpu-profile profile.json` to setup and
later starts. Do not list a format that the installed runtime/card has not run.
On AMD/Intel use the detected PCI ID. ROCm ordinals are mapped from `rocm-smi`
PCI bus data when available; otherwise provide a verified `runtime_index`. Intel
Vulkan also needs a verified Vulkan ordinal in `runtime_index`. Other
accelerators remain unavailable until their detection/visibility integration is
added. Windows automatic GPU discovery currently covers NVIDIA; Apple silicon
uses shared RAM. Refresh setup after driver, runtime or hardware changes.

## Conversations and background agents

Normal messages stream from the Master. `/task instructions` starts a background
job on the first Slave (or the Master for a single-model deployment), with a
snapshot of the current conversation. `/task @node-2 instructions` selects a worker.
The Master can call `delegate` itself, await the Slave's result, and incorporate it
into its answer. Slaves can search with permission but cannot recursively delegate.
Every child job has its own retained conversation and result.

| Terminal command | Action |
| --- | --- |
| `/status` | Running models, roles, measured rates, permissions and manifest update state |
| `/jobs` | Recent job states/results |
| `/watch ID` | Replay and stream a job; Ctrl+C detaches without cancelling it |
| `/new [title]` | Start another persistent conversation |
| `/sessions`, `/session ID`, `/history` | Browse retained conversations |
| `/search query` | Ask the model to request a satellite search |
| `/approve ID`, `/deny ID` | Respond to one model's pending web request |
| `/search query`, `/browse URL` | Fetch evidence through the crawler, inject it into context, and answer automatically |
| `/config` | Show the appearance JSON path and validation status |
| `/catalog`, `/update` | Inspect the manifest or start an asynchronous refresh |
| `/help`, `/quit` | Help or disconnect |

Native tool calls are used where `/api/show` advertises tool support. Other models
can request the same tools through a JSON text protocol; their reliability depends
on instruction following. There is no arbitrary model-generated shell execution.

SQLite in WAL mode owns conversations, internal reasoning/tool messages, token
events, approvals and jobs. Every token event is committed on the server, so closing
Teletype while a reply streams loses no captured output. Reconnect uses the API,
never a new inference session. Active jobs survive terminal disconnection; a
**server process restart** marks unfinished jobs `interrupted` and expires pending
permissions. It retains their logs and requires explicit resubmission, avoiding
silent duplicate searches or actions. Generation context retains recent complete
turns within an estimated character budget; the full archive remains in SQLite.

The control API is loopback-only with a local bearer token and rejects browser
Origin headers. Treat the local user account and its worker ports as trusted.
There is no external network API to expose by default.

## Remote crawler and model harness

`Harness.py` contains the web-request instructions and context-processing logic.
Models can call `web_search` or `web_crawl`; the harness waits for the remote result,
archives the complete structured response, adds a bounded source block to the
model's context, and resumes generation. Explicit `/search` and `/browse` commands
force the evidence step even if the model does not request a tool itself. Models
without native tools can use the existing JSON text tool protocol.

The default harness options are copied from `harness.json` into
`STATE/harness.json` on first start. Edit that copy and restart halServer, or select
another file with `--harness-config PATH`. Set `enabled` to `false` to disable web
tools and satellite startup checks. `web_permission` accepts:

| Policy | Behavior |
| --- | --- |
| `ask` (default) | Require approval for each web request; then resume automatically |
| `allow` | Run the complete browse-to-answer workflow without an approval prompt |
| `deny` | Supply a disabled-access result to the model without contacting the crawler |

The default satellite settings target `tcp://satellite:5557` and `gnat@satellite`.
On startup, a matching healthy crawler is reused. If it is unavailable,
`auto_provision` copies the standalone program over the existing headless SSH
connection, creates `~/.local/share/hal-satellite/.venv`, installs PyZMQ when
`install_dependencies` is enabled, and starts the resident service. SSH uses batch
mode and strict host-key checking; it is used for provisioning, not query traffic.
The target account needs Python's venv support and a trusted known-host entry.

The crawler protocol uses CURVE-encrypted ZeroMQ JSON messages and a per-install
request token. Credentials are exchanged over SSH and saved with mode 0600;
secret files stay outside the repository. No pickle serialization is used.
The crawler's port must be reachable over the direct link. The remote crawler
continues running when Teletype or halServer closes and is reused on later starts.

The crawler returns source IDs, URLs, titles, extracted page text, links, timestamps,
truncation flags, and per-page errors. It honors robots.txt, checks public HTTP(S)
targets and redirects, pins resolved addresses, and limits pages, bytes, depth,
concurrency, and crawl duration. It reads HTML/plain text; JavaScript-only pages,
PDFs, logins, CAPTCHAs and provider automation blocks are reported as limitations.
Search defaults to DuckDuckGo HTML, with optional `SATELLITE_SEARXNG_URL` configured
in the remote account's startup environment. A failed satellite never triggers a
local browsing fallback. Downloads and manifest polling remain separate operations.

See [crawler and harness documentation](docs/crawler-harness.md) for the wire
format, manual deployment, settings, tests, and target-machine validation limits.
Tools improve access to current evidence; answer quality still depends on the
selected local model and its tool-following ability.

## Teletype appearance and live validation

All presentation options are in **`teletype.json`** beside the client. Use
`--config PATH` for another file or `/config` to find the active file.

```sh
python3 teletype.py --check-config
python3 teletype.py --window
python3 teletype.py --config my-theme.json --new-window
```

The watcher checks for content changes every 0.25 seconds by default, including
atomic file replacement. Each observed changed version is parsed and validated.
Valid edits apply live; invalid JSON, unknown fields or invalid values produce an
error and preserve the last valid settings. The watcher continues while waiting
for user input or model output. Validation also runs before startup.

The native Tk window applies font family/size/weight, colors, and dimensions live.
It needs Python Tk support (`python3-tk` on Linux). In an existing external terminal,
font and colors belong to that emulator; prompt, symbol policy, banner, history,
notifications and polling options still apply. `symbols.unicode=false` provides
ASCII output, while `symbols.enabled=false` removes banner decoration. Font and
window changes therefore need `--window` or `--new-window` to be visible.

## Model manifest and updates

The checked-in snapshot includes explicit quantizations across Qwen, Gemma, Llama,
DeepSeek, Phi, Mistral, OLMo and gpt-oss. Model-page source/license links, approximate
weight sizes and check dates are retained. Review each model's own license terms.
"Open weights" does not imply a common redistribution or commercial-use license.

```sh
python3 halServer.py catalog
python3 halServer.py manifest-update
python3 halServer.py manifest-update --family qwen3.8 --family gemma4
```

Updates discover families from the current Ollama library (including linked library
pages), read their local tags and sizes, and inspect small registry configuration
blobs to resolve default-tag quantizations. They do not download weights. Cloud,
MLX, unknown-quantization and unsupported-format entries cannot be selected. Setup
filters candidates by the selected cards, RAM, disk and context before download.
Embedding/reranking families are excluded from this chat catalog. `/catalog` in
Teletype is the complete stored inventory, not the hardware-filtered chooser.

This is an **Ollama-compatible catalog**, not an exhaustive index of every open
weight on the Internet. HTML layout changes, provider failures and scan boundaries
are reported in manifest metadata. Updates are atomic and retain prior entries
on partial failure; there is no guarantee a retained remote tag still exists.
Automatic polling is opt-in and only refreshes metadata; installation remains an
explicit setup choice. Runtime/model architecture compatibility is ultimately
verified when Ollama loads the selected model.

## Verification

```sh
python3 -m unittest discover -s tests -v
# Exercise the actual detached service and terminal with a deterministic fixture:
python3 halServer.py start --demo --state-dir /tmp/hal-demo
python3 teletype.py --state-dir /tmp/hal-demo
python3 halServer.py stop --state-dir /tmp/hal-demo
```

Demo replies say `DEMO: no model inference` explicitly. Use a separate state
directory so demo configuration does not replace a real allocation.

The tests cover the original streaming/error protocol, hardware filtering,
three-card role selection, model pull behavior, durable history, task isolation,
reconnection, delegation, approval/denial/expiry, SSH transport and satellite
parsing. They use local HTTP and scripted inference/search fixtures.

Optional terminal-transcript PNG regeneration on Linux needs Pillow:

```sh
python3 tests/capture_evidence.py
```

The [initial execution report](docs/verification.md) retains the chat/reconnection
captures. The [crawler/harness report](docs/crawler-harness.md#verification) records
real local CURVE ZeroMQ and HTTP tests, model fixtures, and live-config checks.
Physical satellite provisioning, public-web egress, real GPU inference, and native
window rendering still need validation on the target machines.

## Reference documentation

- [Ollama GPU support](https://docs.ollama.com/gpu)
- [Memory, scheduling, keep-alive and local-only mode](https://docs.ollama.com/faq)
- [Chat and tool-call API](https://docs.ollama.com/api/chat)
- [Loaded model placement](https://docs.ollama.com/api/ps)
- [Scheduler/visibility environment variables](https://github.com/ollama/ollama/blob/main/envconfig/config.go)
- [Current model library](https://ollama.com/library)

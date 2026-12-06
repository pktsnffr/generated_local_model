# Execution report — December 5, 2026 (America/Los_Angeles)

This report records the initial chat/backend refactor. See the
[crawler/harness report](crawler-harness.md#verification) for the subsequent ZeroMQ,
web-context, startup provisioning and appearance configuration checks.

The refactor was checked against upstream commit
`e7e3dd6380b1c7dc0549df61e834a96829a61f29` of
[pktsnffr/generated_local_model](https://github.com/pktsnffr/generated_local_model).
The original HTTP protocol tests are retained in `tests/test_ollama_protocol.py`.

**42 tests passed.** The detached server and two separate Teletype processes also
passed the PTY integration run. The server was stopped after capturing evidence.

| Check | Result | Execution |
| --- | --- | --- |
| Original Ollama streaming, pulls and protocol errors | Pass | Local HTTP fixture |
| Bearer authentication and browser Origin rejection | Pass | Actual control API |
| Conversation and token event persistence | Pass | Actual SQLite |
| Reopen Teletype without reloading a model | Pass; 100.7 ms | Two actual frontend processes; same server PID |
| Job survives frontend closure | Pass; running at disconnect, completed later | Actual detached server; deterministic generation |
| History survives server restart | Pass | Persistent database across service instances |
| Three GPUs: Master / Slave-1 / Slave-2 | Pass | Simulated CUDA devices, downloads and measured token responses |
| Quantization, memory, context and disk filtering | Pass | Hardware/runtime capability fixtures |
| Master delegates to Slave, retains both logs | Pass | Scripted model tool calls |
| Bursts of queued Master work do not starve Slaves | Pass | Separate per-node job queues |
| Search approval, denial and expiry | Pass | Scripted search request; proxy-spy assertions |
| Batch SSH command and strict host-key handling | Pass | Mocked subprocess transport |
| Satellite result parsing and arbitrary-operation rejection | Pass | Fixture HTML and actual satellite CLI validation |
| Model discovery, metadata inspection and partial-update retention | Pass | Catalog and registry configuration fixtures |
| Live model downloads / GPU acceleration / real token rate | Not run | Ollama and GPUs are unavailable here |
| Live satellite search and observed egress IP | Not run | Target satellite is not attached to this workspace |

The offline manifest contains **45 variants in 11 families**,
checked against official tag pages. Its scope is Ollama-compatible local weights;
it does not claim to index every open-weight release. Live outbound registry
requests from this execution environment returned HTTP 403; live polling must be
checked on the model machine. Search results and GPU placement still require
validation on the target machines described in the README.

## Captures

These PNGs rasterize actual captured PTY output. They are terminal-transcript
captures, not native desktop screenshots. Inference is explicitly labeled
`DEMO — no inference`; no image generation or invented model answers are used.
The temporary state path is normalized to `TEMP` and trailing whitespace is
removed for legibility.

[Server transcript](test-evidence/server.txt) ·
[Teletype transcript](test-evidence/teletype.txt) ·
[Full test output](test-evidence/unittest.txt) ·
[Machine-readable run result](test-evidence/results.json)

![Detached halServer, API status and test completion](test-evidence/server.png)

![Teletype chat, background work, disconnect and reconnect](test-evidence/teletype.png)

## Reproduce

```sh
python3 -m unittest discover -s tests -v
# Optional, Linux with Pillow for rendering captured PTY output:
python3 tests/capture_evidence.py
```

For actual inference, install Ollama and run `python3 halServer.py setup` on the
model machine. Deploy `satellite.py` to `gnat@satellite:~/satellite.py` as described
in the README. The runtime itself requires no pip packages.

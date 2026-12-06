# Model management and resources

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

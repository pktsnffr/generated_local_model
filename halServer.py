#!/usr/bin/env python3
"""Persistent local model service and resource-aware launcher (Python 3.10+)."""

import argparse
import copy
from Harness import Harness, WEB_TOOLS, DELEGATE_TOOL
from attachments import AttachmentStore, IMAGES
from model_routing import ImageManager
from ollama_setup import ensure_ollama, find_ollama
from artifacts import ArtifactStore
from server_config import load_config, check_config, format_config, write_json as atomic_json
from contextlib import contextmanager
import http.client
import json
import os
import sys
from urllib import error, parse, request


class OllamaError(Exception):
    """A connection, API, or response-format error."""


def _json_object(data):
    try:
        value = json.loads(data)
    except (ValueError, UnicodeDecodeError) as exc:
        raise OllamaError("Ollama returned invalid JSON.") from exc
    if not isinstance(value, dict):
        raise OllamaError("Ollama returned an invalid response object.")
    if value.get("error"):
        raise OllamaError(str(value["error"]))
    return value


class OllamaClient:
    def __init__(self, host="http://127.0.0.1:11434", timeout=120.0):
        if "://" not in host:
            host = "http://" + host
        try:
            url = parse.urlsplit(host)
            # Accessing port validates malformed and out-of-range port numbers.
            url.port
        except ValueError as exc:
            raise OllamaError(f"Invalid Ollama host: {exc}") from exc
        if url.scheme not in ("http", "https") or not url.hostname:
            raise OllamaError("The Ollama host must be an HTTP or HTTPS address.")
        if url.query or url.fragment or url.username or url.password:
            raise OllamaError("The Ollama host must not contain credentials, a query, or a fragment.")
        self.host = host.rstrip("/")
        self.timeout = timeout

    @contextmanager
    def _response(self, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = request.Request(
            self.host + path, data=data,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with request.urlopen(req, timeout=self.timeout) as response:
                yield response
        except error.HTTPError as exc:
            with exc:
                try:
                    body = json.loads(exc.read(65536))
                    detail = body.get("error", exc.reason) if isinstance(body, dict) else exc.reason
                except (ValueError, UnicodeDecodeError, OSError):
                    detail = exc.reason
            raise OllamaError(f"Ollama returned HTTP {exc.code}: {detail}") from exc
        except (error.URLError, OSError, http.client.HTTPException) as exc:
            raise OllamaError(
                f"Cannot communicate with Ollama at {self.host}: {exc}. "
                "Start Ollama with 'ollama serve' and check --host. "
                "For slow models or downloads, increase --timeout."
            ) from exc
        except ValueError as exc:
            raise OllamaError(f"Invalid Ollama request: {exc}") from exc

    def list_models(self):
        with self._response("/api/tags") as response:
            result = _json_object(response.read())
        models = result.get("models")
        if not isinstance(models, list) or any(
            not isinstance(model, dict) or not isinstance(model.get("name"), str)
            for model in models
        ):
            raise OllamaError("Ollama returned an invalid model list.")
        return sorted({model["name"] for model in models})

    def chat(self, model, messages, context_length=4096):
        payload = {"model": model, "messages": messages, "stream": True,
                   "options": {"num_ctx": context_length}}
        with self._response("/api/chat", payload) as response:
            for line in response:
                if not line.strip():
                    continue
                event = _json_object(line)
                message = event.get("message", {})
                if not isinstance(message, dict) or not isinstance(message.get("content", ""), str):
                    raise OllamaError("Ollama returned an invalid chat message.")
                if message.get("content"):
                    yield message["content"]
                if event.get("done") is True:
                    return
        raise OllamaError("Ollama closed the chat stream before it finished. Please retry.")

    def pull_model(self, model):
        with self._response("/api/pull", {"model": model, "stream": True}) as response:
            for line in response:
                if not line.strip():
                    continue
                event = _json_object(line)
                yield event
                if event.get("status") == "success":
                    return
        raise OllamaError("Ollama closed the download stream before it finished. Retry to resume.")


# The transport above is retained from the original ollama_chat client.
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
import platform
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GIB = 1024 ** 3
ROOT = Path(__file__).resolve().parent
DEFAULT_STATE = Path(os.environ.get("HAL_STATE_DIR", "~/.local/state/halServer")).expanduser()
BASIC_QUANTS = ["Q4_K_M", "Q8_0"]
FLOAT_TYPES = ["F16", "BF16", "F32"]
ACTIVE = ("queued", "running", "waiting_approval", "waiting_upload")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_probe(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=8, check=True)
        return result.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def detect_resources(state_dir=DEFAULT_STATE):
    """No privilege escalation or downloads. Unknown accelerators stay unverified."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    total = available = 0
    try:
        mem = dict((k, int(v.split()[0]) * 1024) for k, v in
                   (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines()))
        total, available = mem["MemTotal"], mem["MemAvailable"]
    except (OSError, ValueError, KeyError):
        if platform.system() == "Darwin":
            total = int(run_probe(["sysctl", "-n", "hw.memsize"]).strip() or 0)
            vm = run_probe(["vm_stat"])
            page = re.search(r"page size of (\d+) bytes", vm)
            counts = re.findall(r"Pages (?:free|inactive|speculative):\s+(\d+)", vm)
            available = sum(map(int, counts)) * (int(page[1]) if page else 4096)
        elif os.name == "nt":
            import ctypes
            class Memory(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                    (name, ctypes.c_ulonglong) for name in
                    ("total", "avail", "page_total", "page_avail", "virtual_total", "virtual_avail", "extended")]
            status = Memory()
            status.length = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                total, available = status.total, status.avail
    # Respect container limits and CPU affinity instead of advertising host resources.
    if platform.system() == "Linux":
        try:
            cap = Path("/sys/fs/cgroup/memory.max").read_text().strip()
            used = int(Path("/sys/fs/cgroup/memory.current").read_text())
            if cap != "max":
                total = min(total, int(cap))
                available = min(available, max(0, int(cap) - used))
        except (OSError, ValueError):
            try:
                cap = int(Path("/sys/fs/cgroup/memory/memory.limit_in_bytes").read_text())
                used = int(Path("/sys/fs/cgroup/memory/memory.usage_in_bytes").read_text())
                total, available = min(total, cap), min(available, max(0, cap - used))
            except (OSError, ValueError):
                pass
    threads = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            threads = min(threads, max(1, (int(quota) + int(period) - 1) // int(period)))
    except (OSError, ValueError):
        pass
    gpus = []
    fields = "index,uuid,name,memory.total,memory.free,compute_cap,driver_version"
    raw = run_probe(["nvidia-smi", "--query-gpu=" + fields, "--format=csv,noheader,nounits"])
    for row in csv.reader(raw.splitlines()):
        try:
            index, uid, name, size, free, cc, driver = [s.strip() for s in row]
            capability, major = float(cc), int(driver.split(".")[0])
            supported = capability >= 5 and major >= (570 if capability < 6.3 else 550)
            gpus.append(dict(id=uid, index=index, vendor="nvidia", name=name,
                             total_bytes=int(float(size) * 1024 ** 2),
                             free_bytes=int(float(free) * 1024 ** 2),
                             compute_capability=capability, driver=driver,
                             formats=FLOAT_TYPES + BASIC_QUANTS if supported else [],
                             evidence="CUDA/driver support table; verified again at model load" if supported
                             else "Unsupported or unknown CUDA/driver combination"))
        except (ValueError, TypeError):
            continue
    rocm_indices = {}
    try:
        rocm = json.loads(run_probe(["rocm-smi", "--showbus", "--json"]) or "{}")
        for key, info in rocm.items():
            if re.fullmatch(r"card[0-9]+", key) and isinstance(info, dict):
                for value in info.values():
                    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", value):
                        rocm_indices[value.lower()] = key[4:]
    except (ValueError, AttributeError):
        pass
    # AMD detection works without Python vendor packages. Runtime support is deliberately
    # not inferred from the marketing name; use a locally verified capability profile.
    for device in sorted(Path("/sys/class/drm").glob("card[0-9]*/device")):
        try:
            vendor = (device / "vendor").read_text().strip()
            if vendor not in ("0x1002", "0x8086"):
                continue
            size = int((device / "mem_info_vram_total").read_text())
            used = int((device / "mem_info_vram_used").read_text())
            gpus.append(dict(id=device.resolve().name, index=rocm_indices.get(device.resolve().name.lower(), ""),
                             vendor="amd" if vendor == "0x1002" else "intel",
                             name=f"{vendor} PCI {device.resolve().name}",
                             total_bytes=size, free_bytes=max(0, size - used), formats=[],
                             evidence="Detected; runtime/quantization support needs a verified --gpu-profile"))
        except (OSError, ValueError):
            continue
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        gpus.append(dict(id="metal", index="0", vendor="apple", name="Apple Metal (shared RAM)",
                         total_bytes=total, free_bytes=available, formats=FLOAT_TYPES + BASIC_QUANTS,
                         evidence="Apple silicon Metal; shared RAM, verified again at load"))
    return dict(checked_at=now(), cpu=platform.processor() or platform.machine(),
                cpu_threads=threads, ram_total_bytes=total,
                ram_available_bytes=available, disk_free_bytes=shutil.disk_usage(state_dir).free,
                gpus=gpus, ollama=find_ollama(),
                cpu_formats=FLOAT_TYPES + BASIC_QUANTS)


def apply_profile(resources, path):
    """Explicit admin evidence for formats tested on an otherwise unknown runtime."""
    if path:
        profiles = json.loads(Path(path).read_text())
        for gpu in resources["gpus"]:
            if gpu["id"] in profiles:
                value = profiles[gpu["id"]]
                if not value.get("evidence") or not isinstance(value.get("formats"), list):
                    raise ValueError("Each GPU profile needs formats and evidence from a local runtime test")
                gpu["formats"] = [str(x).upper() for x in value["formats"]]
                gpu["evidence"] = value["evidence"]
                if "runtime_index" in value:
                    index = str(value["runtime_index"])
                    if not index.isdigit():
                        raise ValueError("runtime_index must be a nonnegative device ordinal")
                    gpu["index"] = index
    return resources


def quantization(tag):
    tag = tag.upper()
    match = re.search(r"(?:^|[-:])(Q\d(?:_[A-Z0-9]+)*|IQ\d(?:_[A-Z0-9]+)*|MXFP\d|NVFP\d|BF16|FP16|F16|F32)(?:$|-)", tag)
    return ("F16" if match and match[1] == "FP16" else match[1]) if match else "UNKNOWN"


def model_fits(model, resources, devices=(), context=4096, download_required=True):
    """Conservative estimate; no automatic CPU spill when GPUs were selected."""
    fmt = model.get("quantization", "UNKNOWN").upper()
    if fmt == "UNKNOWN" or model.get("format", "gguf") != "gguf":
        return False
    allowed = set(devices[0]["formats"] if devices else resources["cpu_formats"])
    for gpu in devices:
        allowed &= set(gpu["formats"])
    if fmt not in allowed:
        return False
    size = model.get("size_bytes", 0)
    if not isinstance(size, (int, float)) or size <= 0:
        return False
    # KV/cache sizes differ by architecture: this is screening, not a fit guarantee.
    budget = sum(d["free_bytes"] * 0.90 for d in devices) if devices else resources["ram_available_bytes"] * .75
    overhead = GIB * max(1, len(devices)) + context * 256 * 1024
    return size * 1.25 + overhead < budget and (not download_required or size * 1.1 < resources["disk_free_bytes"])



def installed_locally(state_dir, name):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+:[a-zA-Z0-9_.-]+", name):
        return False
    family, tag = name.split(":", 1)
    return (Path(state_dir) / "models/manifests/registry.ollama.ai/library" / family / tag).is_file()


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self.href, self.parts = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href, self.parts = dict(attrs).get("href"), []

    def handle_data(self, data):
        if self.href is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href is not None:
            self.links.append((self.href, " ".join(self.parts)))
            self.href = None


def fetch_text(url):
    req = request.Request(url, headers={"User-Agent": "halServer-catalog/1.0"})
    with request.urlopen(req, timeout=20) as response:
        body = response.read(8 * 1024 * 1024 + 1)
        if len(body) > 8 * 1024 * 1024:
            raise ValueError("Catalog page exceeds 8 MiB")
        return body.decode("utf-8")


def parse_tag_links(family, links):
    models = {}
    for href, label in links:
        path = parse.unquote(parse.urlsplit(href).path)
        prefix = "/library/" + family + ":"
        if not path.startswith(prefix):
            continue
        name = path[len("/library/"):]
        if not re.fullmatch(r"[a-zA-Z0-9_.:-]+", name) or "cloud" in name.lower() or re.search(r"embed|rerank", family, re.I):
            continue
        sizes = re.findall(r"([\d.]+)\s*(GB|MB|TB)\b", label, re.I)
        if not sizes:
            continue
        size = max(float(n) * {"MB": 1e6, "GB": 1e9, "TB": 1e12}[unit.upper()] for n, unit in sizes)
        entry = dict(name=name, size_bytes=int(size), quantization=quantization(name),
                     format="mlx" if "mlx" in label.lower() or "mlx" in name.lower() else "gguf",
                     source="https://ollama.com" + path, checked_at=now(),
                     license_url="https://ollama.com/library/" + family)
        models[name] = entry
    return models



def inspect_registry_model(model, fetch=fetch_text):
    """Read only the small manifest and configuration blob, never a weight layer."""
    family, tag = model["name"].split(":", 1)
    base = "https://registry.ollama.ai/v2/library/" + family
    manifest = json.loads(fetch(base + "/manifests/" + parse.quote(tag, safe="")))
    config = manifest.get("config", {})
    digest = config.get("digest", "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or not 0 < config.get("size", 0) <= 1000000:
        raise ValueError("Unknown registry config format")
    details = json.loads(fetch(base + "/blobs/" + digest))
    result = dict(model, quantization=str(details.get("file_type", "UNKNOWN")).upper(),
                  format=str(details.get("model_format", "UNKNOWN")).lower(), config_digest=digest)
    size = sum(layer.get("size", 0) for layer in manifest.get("layers", []))
    if size > 0:
        result["size_bytes"] = size
    return result


class Manifest:
    def __init__(self, state_dir):
        self.path = Path(state_dir) / "manifest.json"
        self.lock = threading.Lock()
        if not self.path.exists():
            atomic_json(self.path, json.loads((ROOT / "model_manifest.json").read_text()))

    def read(self):
        return json.loads(self.path.read_text())

    def refresh(self, families=None, fetch=fetch_text, cancel=None):
        """Discover the Ollama local-weight catalog; preserve entries on partial failure.

        This is explicitly scoped to Ollama's library, not every weight on the Internet.
        Page/layout errors are visible; an empty scrape never erases the last good data.
        """
        with self.lock:
            old = self.read()
            entries = {x["name"]: x for x in old["models"]}
            errors, discovered = [], set(families or [])
            if families is None:
                queue, seen = ["https://ollama.com/library?sort=newest"], set()
                while queue and len(seen) < 100:
                    if cancel and cancel.is_set():
                        errors.append("Update cancelled")
                        break
                    url = queue.pop(0)
                    if url in seen:
                        continue
                    seen.add(url)
                    try:
                        page = Links()
                        page.feed(fetch(url))
                        names = {re.fullmatch(r"/library/([a-z0-9_.-]+)", parse.urlsplit(href).path)[1]
                                 for href, _ in page.links
                                 if re.fullmatch(r"/library/([a-z0-9_.-]+)", parse.urlsplit(href).path)}
                        if not names:
                            raise ValueError("No model families found; catalog layout may have changed")
                        discovered |= names
                        for href, _ in page.links:
                            target = parse.urljoin(url, href)
                            parsed = parse.urlsplit(target)
                            if parsed.netloc == "ollama.com" and parsed.path == "/library" and "page=" in parsed.query:
                                if target not in seen:
                                    queue.append(target)
                    except (OSError, ValueError) as exc:
                        errors.append(f"{url}: {exc}")
                if queue:
                    errors.append("Library pagination limit reached; scan is partial")
            for family in sorted(discovered):
                if cancel and cancel.is_set():
                    errors.append("Update cancelled")
                    break
                if not re.fullmatch(r"[a-z0-9_.-]+", family):
                    errors.append(f"Invalid family: {family}")
                    continue
                try:
                    page = Links()
                    page.feed(fetch(f"https://ollama.com/library/{family}/tags"))
                    found = parse_tag_links(family, page.links)
                    if not found:
                        raise ValueError("No local weight sizes found (cloud-only or changed page)")
                    for name, model in list(found.items()):
                        if cancel and cancel.is_set():
                            break
                        if model["quantization"] == "UNKNOWN" and model["format"] == "gguf":
                            try:
                                found[name] = inspect_registry_model(model, fetch)
                            except (OSError, ValueError, KeyError, TypeError) as exc:
                                errors.append(f"{family}: default-tag metadata unavailable: {exc}")
                                break
                    entries.update(found)
                except (OSError, ValueError) as exc:
                    errors.append(f"{family}: {exc}")
            result = dict(schema_version=1, scope="Ollama local-weight library; GGUF text inference",
                          checked_at=now(), complete=False,
                          coverage="Discovered families scanned; HTML catalog is not an exhaustive model registry",
                          errors=errors, families_scanned=len(discovered),
                          models=sorted(entries.values(), key=lambda x: (x["size_bytes"], x["name"])))
            atomic_json(self.path, result)
            return result


class RuntimeClient(OllamaClient):
    def __init__(self, host="http://127.0.0.1:11434", timeout=120, force_cpu=False):
        super().__init__(host, timeout)
        self.force_cpu = force_cpu

    def json(self, path, payload=None):
        with self._response(path, payload) as response:
            return _json_object(response.read())

    def stream(self, model, messages, context=4096, tools=None):
        payload = dict(model=model, messages=messages, stream=True, keep_alive=-1,
                       options={"num_ctx": context, "num_predict": 2048})
        if self.force_cpu:
            payload["options"]["num_gpu"] = 0
        if tools:
            payload["tools"] = tools
        with self._response("/api/chat", payload) as response:
            for line in response:
                if line.strip():
                    item = _json_object(line)
                    message = item.get("message", {})
                    if not isinstance(message, dict) or not isinstance(message.get("content", ""), str):
                        raise OllamaError("Invalid chat response")
                    yield item
                    if item.get("done") is True:
                        return
        raise OllamaError("Incomplete model stream")


class DemoClient:
    """Deterministic integration fixture; never presented as actual model inference."""
    def stream(self, model, messages, context=4096, tools=None):
        text = "[DEMO: no model inference] Message received. History and tasks live in halServer."
        for word in text.split(" "):
            time.sleep(.035)
            yield {"message": {"content": word + " "}, "done": False}
        yield {"message": {"content": ""}, "done": True}


def worker_environment(node, state_dir):
    env = os.environ.copy()
    env.update(OLLAMA_HOST=node["host"], OLLAMA_MODELS=str(Path(state_dir) / "models"),
               OLLAMA_NO_CLOUD="1", OLLAMA_KEEP_ALIVE="-1", OLLAMA_NUM_PARALLEL="1",
               OLLAMA_MAX_LOADED_MODELS="1", OLLAMA_SCHED_SPREAD="1" if len(node["devices"]) > 1 else "0",
               OLLAMA_VULKAN="0")
    for key in ("CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "GGML_VK_VISIBLE_DEVICES"):
        env[key] = "-1"
    if node["devices"]:
        vendor = node["devices"][0]["vendor"]
        if any(d["vendor"] != vendor for d in node["devices"]):
            raise ValueError("Spanning different GPU vendors is not supported")
        if vendor == "nvidia":
            env["CUDA_VISIBLE_DEVICES"] = ",".join(d["id"] for d in node["devices"])
        elif vendor == "amd":
            if any(not d["index"] for d in node["devices"]):
                raise ValueError("ROCm device ordinal unknown; provide a verified runtime_index in --gpu-profile")
            env["HIP_VISIBLE_DEVICES"] = ",".join(d["index"] for d in node["devices"])
            env["ROCR_VISIBLE_DEVICES"] = ",".join(d["index"] for d in node["devices"])
        elif vendor == "intel":
            if any(not d["index"] for d in node["devices"]):
                raise ValueError("Vulkan device ordinal unknown; provide a verified runtime_index in --gpu-profile")
            env["OLLAMA_VULKAN"] = "1"
            env["GGML_VK_VISIBLE_DEVICES"] = ",".join(d["index"] for d in node["devices"])
    return env


class Workers:
    def __init__(self, config, state_dir):
        self.config, self.state_dir = config, Path(state_dir)
        self.processes, self.clients, self.locks = [], {}, {}

    def start(self):
        for node in self.config["nodes"]:
            self.locks[node["id"]] = threading.Lock()
            if self.config.get("demo"):
                self.clients[node["id"]] = DemoClient()
                continue
            port = parse.urlsplit(node["host"]).port
            with socket.socket() as check:
                try:
                    check.bind(("127.0.0.1", port))
                except OSError as exc:
                    raise ValueError(f"Worker port {port} is busy; refusing to use an unmanaged Ollama") from exc
            log = (self.state_dir / (node["id"] + ".log")).open("a")
            try:
                executable = self.config.get('resources', {}).get('ollama') or 'ollama'
                proc = subprocess.Popen([executable, "serve"], env=worker_environment(node, self.state_dir),
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=os.name != "nt")
            finally:
                log.close()
            self.processes.append(proc)
            client = RuntimeClient(node["host"], timeout=900, force_cpu=not node["devices"])
            self.clients[node["id"]] = client
            for _ in range(240):
                if proc.poll() is not None:
                    raise OllamaError(f"{node['id']} exited; inspect its log")
                try:
                    RuntimeClient(node["host"], timeout=1).json("/api/version")
                    break
                except OllamaError:
                    time.sleep(.25)
            else:
                raise OllamaError(f"{node['id']} did not become ready")
            if node["model"] not in client.list_models():
                for event in client.pull_model(node["model"]):
                    print(f"{node['id']} pull: {event.get('status', '')}", flush=True)
            details = client.json("/api/show", {"model": node["model"]})
            actual = details.get("details", {}).get("quantization_level", "UNKNOWN").upper()
            if actual != node["quantization"]:
                raise OllamaError(f"{node['model']}: expected {node['quantization']}, runtime reports {actual}")
            node["capabilities"] = details.get("capabilities", [])
            node["tools"] = "tools" in node["capabilities"]
            node["vision"] = "vision" in node["capabilities"]
            rates = []
            # Equal generation settings. These measure deployed model/card pairs;
            # different model choices do not constitute a hardware-only comparison.
            for _ in range(3):
                result = client.json("/api/generate", dict(model=node["model"],
                    prompt="Count from 1 to 200, one number per space.", stream=False, keep_alive=-1,
                    options={"num_predict": 96, "num_ctx": self.config["context"], "temperature": 0, "seed": 42,
                             **({"num_gpu": 0} if not node["devices"] else {})}))
                duration = result.get("eval_duration", 0)
                if duration > 0 and result.get("eval_count", 0) > 0:
                    rates.append(result["eval_count"] * 1e9 / duration)
            if len(rates) != 3:
                raise OllamaError("Runtime did not return usable token timing; cannot assign GPU roles")
            node["tokens_per_second"] = round(statistics.median(rates), 2)
            loaded = client.json("/api/ps").get("models", [])
            if node["devices"] and not any(m.get("size_vram", 0) >= node["size_bytes"] * .9 for m in loaded):
                raise OllamaError(f"{node['id']}: model did not reside in GPU memory; choose a smaller model")
        ranked = sorted(self.config["nodes"], key=lambda x: x.get("tokens_per_second", 0), reverse=True)
        for i, node in enumerate(ranked):
            node["role"] = "Master" if i == 0 else f"Slave-{i}"
        atomic_json(self.state_dir / "config.json", self.config)

    def close(self):
        for proc in self.processes:
            if proc.poll() is None:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
        for proc in self.processes:
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
                proc.wait()


class Store:
    def __init__(self, path):
        self.path, self.lock = str(path), threading.RLock()
        with self.connection() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, title TEXT, created TEXT, system TEXT);
                CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, session TEXT, role TEXT, payload TEXT);
                CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, request_id TEXT UNIQUE, session TEXT,
                    node TEXT, prompt TEXT, state TEXT, result TEXT DEFAULT '', error TEXT DEFAULT '', created TEXT);
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, job TEXT, kind TEXT, payload TEXT);
                CREATE TABLE IF NOT EXISTS approvals(id TEXT PRIMARY KEY, job TEXT, node TEXT, query TEXT,
                    state TEXT, created TEXT);
                CREATE TABLE IF NOT EXISTS upload_requests(id TEXT PRIMARY KEY, job TEXT, session TEXT,
                    kind TEXT, message TEXT, state TEXT, attachment_ids TEXT DEFAULT '[]');
                CREATE INDEX IF NOT EXISTS messages_session_id ON messages(session,id);
                CREATE INDEX IF NOT EXISTS events_job_id ON events(job,id);
                CREATE INDEX IF NOT EXISTS events_job_kind_id ON events(job,kind,id);
                CREATE INDEX IF NOT EXISTS jobs_session_state ON jobs(session,state);
                CREATE INDEX IF NOT EXISTS approvals_job_state ON approvals(job,state);
                CREATE INDEX IF NOT EXISTS approvals_state ON approvals(state);
                CREATE INDEX IF NOT EXISTS upload_requests_state ON upload_requests(state);
            ''')
            if "web_request" not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN web_request TEXT")
            for name, definition in [('attachment_ids',"TEXT DEFAULT '[]'"),('origin_node','TEXT'),('image_request','TEXT')]:
                if name not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
            if 'node' not in {row[1] for row in db.execute("PRAGMA table_info(sessions)")}:
                db.execute("ALTER TABLE sessions ADD COLUMN node TEXT")
            db.execute("UPDATE jobs SET state='interrupted', error='halServer restarted; resubmit explicitly' WHERE state IN ('queued','running','waiting_approval','waiting_upload')")
            db.execute("UPDATE approvals SET state='expired' WHERE state='pending'")
            db.execute("UPDATE upload_requests SET state='expired' WHERE state IN ('pending','submitted')")

    @contextmanager
    def connection(self):
        with self.lock:
            db = sqlite3.connect(self.path, timeout=15)
            db.row_factory = sqlite3.Row
            try:
                with db:
                    yield db
            finally:
                db.close()

    def rows(self, sql, params=()):
        with self.connection() as db:
            return [dict(row) for row in db.execute(sql, params)]

    def execute(self, sql, params=()):
        with self.connection() as db:
            db.execute(sql, params)

    def event(self, job, kind, payload):
        self.execute("INSERT INTO events(job,kind,payload) VALUES(?,?,?)", (job, kind, json.dumps(payload)))

    def message(self, session, payload):
        self.execute("INSERT INTO messages(session,role,payload) VALUES(?,?,?)",
                     (session, payload["role"], json.dumps(payload)))

    def history(self, session, limit=None):
        sql, params = "SELECT payload FROM messages WHERE session=? ORDER BY id", (session,)
        if limit:
            sql = "SELECT payload FROM (SELECT id,payload FROM messages WHERE session=? ORDER BY id DESC LIMIT ?) ORDER BY id"
            params = (session, limit)
        return [json.loads(x["payload"]) for x in self.rows(sql, params)]

    def context_history(self,session,char_budget):
        """Read recent complete turns without materializing lifetime chat history.

        The latest turn is always retained, even when oversized, so the harness
        can compact its tool evidence or report that the prompt itself is too big.
        Historical transcript replay continues to use history().
        """
        selected=[];pending=[];used=size=0
        with self.connection() as database:
            cursor=database.execute('SELECT role,payload FROM messages WHERE session=? ORDER BY id DESC',(session,))
            for row in cursor:
                pending.append(row['payload']);size+=len(row['payload'])
                if row['role']!='user': continue
                if selected and used+size>char_budget: break
                selected.extend(pending);used+=size;pending=[];size=0
                if used>=char_budget: break
        if not selected: selected=pending
        return [json.loads(payload) for payload in reversed(selected)]


class TokenBuffer:
    """Coalesce fast token bursts while preserving the first chunk and event order."""
    def __init__(self,db,job,clock=None,interval=.05,max_chars=256):
        self.db,self.job=db,job
        self.clock=clock or time.monotonic
        self.interval,self.max_chars=interval,max_chars
        self.parts=[];self.length=0;self.last_flush=None

    def write(self,text):
        if not text: return
        self.parts.append(text);self.length+=len(text)
        current=self.clock()
        if self.last_flush is None or self.length>=self.max_chars or current-self.last_flush>=self.interval:
            self.flush(current)

    def flush(self,current=None):
        if not self.parts: return
        self.db.event(self.job,'token',''.join(self.parts))
        self.parts=[];self.length=0
        self.last_flush=self.clock() if current is None else current


def tool(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required}}}


SEARCH_TOOL = WEB_TOOLS[0]

class Hal:
    def __init__(self, config, state_dir, workers):
        self.config, self.state_dir, self.workers = config, Path(state_dir), workers
        self.db = Store(self.state_dir / "hal.sqlite3")
        self.manifest = Manifest(state_dir)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.stopping = threading.Event()
        self.submit_lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.harness = Harness(state_dir,self.stopping,config.get("harness_config"))
        # Human/network waits release the inference lock. Bounded job overlap lets
        # other conversations use that model while a turn waits for user input.
        parallel=self.harness.settings.get('max_parallel_jobs_per_model',4)
        self.node_pools = {n['id']: ThreadPoolExecutor(max_workers=parallel) for n in config['nodes']}
        self.attachments = AttachmentStore(state_dir,self.db)
        self.artifacts = ArtifactStore(state_dir)
        self.images = ImageManager(state_dir,workers,self.stopping)
        self.images.artifacts = self.artifacts
        self.harness.startup(demo=config.get("demo",False))

    def node(self, node_id=None):
        return next(n for n in self.config["nodes"] if n["id"] == node_id) if node_id else next(
            n for n in self.config["nodes"] if n["role"] == "Master")

    def session(self, title="Main teletype", system="", node_id=None):
        sid = uuid.uuid4().hex[:12]
        selected=self.node(node_id)["id"]
        self.db.execute("INSERT INTO sessions(id,title,created,system,node) VALUES(?,?,?,?,?)", (sid, str(title)[:120], now(), str(system)[:12000],selected))
        return sid

    def submit(self, session, prompt, node=None, request_id=None, background=False, web_request=None, image_request=None):
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32000:
            raise ValueError("Prompt must be 1–32000 characters")
        if web_request is not None:
            web_request = self.harness.validate_request(web_request)
        sessions=self.db.rows("SELECT * FROM sessions WHERE id=?", (session,))
        if not sessions: raise ValueError("Unknown session")
        origin=self.node(node or sessions[0]['node'])
        identifiers=self.attachments.snapshot(session,include_pending=True)
        if image_request is None:
            image_request=self.harness.image_request(prompt,identifiers,self.images.options)
        if image_request is not None: image_request=self.images.validate_request(image_request)
        target=origin
        request_id = request_id or uuid.uuid4().hex
        with self.submit_lock:
            previous = self.db.rows("SELECT * FROM jobs WHERE request_id=?", (request_id,))
            if previous:
                return previous[0]
            if background:
                original = self.db.history(session)
                session = self.session("Task: " + prompt[:80], self.system(session),origin["id"])
                identifiers=self.attachments.clone(identifiers,session)
                for message in original:
                    # A delegated snapshot may end in a pending tool call. Flatten
                    # snapshots to text so the child never sees an unmatched tool chain.
                    if message["role"] in ("user", "assistant") and message.get("content"):
                        self.db.message(session, {"role": message["role"], "content": message["content"]})
            elif self.db.rows("SELECT id FROM jobs WHERE session=? AND state IN ('queued','running','waiting_approval','waiting_upload')", (session,)):
                raise ValueError("This session has an active turn; use /task for concurrent work")
            jid = uuid.uuid4().hex[:12]
            self.db.execute("INSERT INTO jobs(id,request_id,session,node,prompt,state,created) VALUES(?,?,?,?,?,'queued',?)",
                            (jid, request_id, session, target["id"], prompt, now()))
            self.db.execute("UPDATE jobs SET attachment_ids=?,origin_node=?,image_request=? WHERE id=?",
                            (json.dumps(identifiers),origin['id'],json.dumps(image_request) if image_request else None,jid))
            if web_request is not None:
                self.db.execute("UPDATE jobs SET web_request=? WHERE id=?", (json.dumps(web_request),jid))
            self.db.message(session, {"role": "user", "content": prompt})
            self.node_pools[target["id"]].submit(self._run, jid, target, session)
            return self.db.rows("SELECT * FROM jobs WHERE id=?", (jid,))[0]

    def system(self, session):
        return self.db.rows("SELECT system FROM sessions WHERE id=?", (session,))[0]["system"]

    def select_model(self,session,node_id):
        selected=self.node(node_id)
        with self.submit_lock:
            if not self.db.rows('SELECT id FROM sessions WHERE id=?',(session,)): raise ValueError('Unknown session')
            if self.db.rows("SELECT id FROM jobs WHERE session=? AND state IN ('queued','running','waiting_approval','waiting_upload')",(session,)):
                raise ValueError('Wait for this conversation job to finish before selecting a model')
            self.db.execute('UPDATE sessions SET node=? WHERE id=?',(selected['id'],session))
        return {'node':selected['id'],'model':selected['model']}

    def respond_upload(self,body):
        identifier=body.get('id')
        cancelled=body.get('cancelled',False)
        identifiers=body.get('attachment_ids',[])
        if (not isinstance(identifier,str) or not re.fullmatch(r'[0-9a-f]{12}',identifier)
                or type(cancelled) is not bool or not isinstance(identifiers,list) or len(identifiers)>self.attachments.options['max_batch_files']):
            raise ValueError('Invalid upload response')
        if any(not isinstance(i,str) for i in identifiers) or len(set(identifiers))!=len(identifiers):
            raise ValueError('Invalid attachment IDs')
        with self.db.connection() as database:
            row=database.execute("SELECT * FROM upload_requests WHERE id=? AND state='pending'",(identifier,)).fetchone()
            if not row: raise ValueError('Unknown or resolved upload request')
            if not cancelled and not identifiers: raise ValueError('Select files or cancel the upload')
            for i in identifiers:
                file=database.execute('SELECT * FROM attachments WHERE id=? AND session=?',(i,row['session'])).fetchone()
                if not file: raise ValueError('Attachment does not belong to the requested conversation')
                if row['kind']=='image' and Path(file['name']).suffix.lower() not in IMAGES:
                    raise ValueError('This request needs an image')
            database.execute('UPDATE upload_requests SET state=?,attachment_ids=? WHERE id=?',
                ('cancelled' if cancelled else 'submitted',json.dumps(identifiers),identifier))
        return {'ok':True}

    def _run(self, jid, node, session):
        job=self.db.rows('SELECT * FROM jobs WHERE id=?',(jid,))[0]
        origin=job['origin_node'] or node['id']
        try:
            self.db.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
            if job['image_request']:
                artifact=self.images.generate(json.loads(job['image_request']),self.node(origin),lambda kind,value:self.db.event(jid,kind,value))
                result='Generated image: '+artifact['name']
                self.db.message(session,{'role':'assistant','content':result,'artifacts':[artifact]})
                self.db.execute("UPDATE jobs SET state='completed',result=? WHERE id=?",(result,jid))
                self.db.event(jid,'completed',result)
                return
            self.harness.prepare_turn(self,jid,node,session)
            saved = job['web_request']
            if saved:
                params = json.loads(saved)
                name = "web_search" if "query" in params else "web_crawl"
                args = {"query":params["query"]} if "query" in params else {"urls":params["urls"]}
                self.db.message(session,{"role":"assistant","content":"","tool_calls":[{"function":{"name":name,"arguments":args}}]})
                result = self.web(jid,node,params)
                self.db.message(session,{"role":"tool","tool_name":name,"content":json.dumps(result)})
                self.db.event(jid,"tool",{"name":name,"result":result})
            result = self.reason(jid, node, session)
            self.db.execute("UPDATE jobs SET state='completed',result=? WHERE id=?", (result, jid))
            self.db.event(jid, "completed", result)
        except Exception as exc:
            self.db.execute("UPDATE jobs SET state=?,error=? WHERE id=?",
                            ("interrupted" if self.stopping.is_set() else "failed", str(exc), jid))
            self.db.event(jid, "failed", str(exc))

    def context(self, node, session, jid=None, depth=0):
        return self.harness.context(self,node,session,jid,depth)

    def reason(self, jid, node, session, depth=0):
        tools = self.harness.toolset(self,node,depth)
        available={t["function"]["name"] for t in tools}
        for _ in range(self.harness.settings["max_tool_rounds"]):
            if self.stopping.is_set():
                raise ValueError("Server stopping")
            messages = self.context(node, session, jid, depth)
            content, thinking, calls = [], [], []
            buffer_tool_json = not node.get("tools")
            tokens=TokenBuffer(self.db,jid)
            try:
                with self.workers.locks[node["id"]]:
                    for event in self.workers.clients[node["id"]].stream(
                            node["model"], messages, self.config["context"], tools if node.get("tools") else None):
                        msg = event.get("message", {})
                        if msg.get("content"):
                            content.append(msg["content"])
                            if buffer_tool_json:
                                if "".join(content).lstrip() and not "".join(content).lstrip().startswith("{"):
                                    tokens.write("".join(content))
                                    buffer_tool_json=False
                            else:
                                tokens.write(msg["content"])
                        if msg.get("thinking"):
                            thinking.append(msg["thinking"])
                        calls.extend(msg.get("tool_calls", []))
            finally:
                # Flush before tools/completion/failure so replay never reorders
                # buffered answer text behind later status events.
                tokens.flush()
            if not calls and not node.get("tools"):
                try:
                    instruction = json.loads("".join(content))
                    if isinstance(instruction, dict) and instruction.get("tool") in available:
                        calls = [{"function": {"name": instruction["tool"], "arguments": instruction.get("arguments", {})}}]
                except ValueError:
                    pass
            if buffer_tool_json and not calls:
                self.db.event(jid,"token","".join(content))
            answer = {"role": "assistant", "content": "" if buffer_tool_json and calls else "".join(content)}
            if thinking:
                answer["thinking"] = "".join(thinking)
            if calls:
                answer["tool_calls"] = calls
            self.db.message(session, answer)
            if not calls:
                return answer["content"]
            for call in calls[:8]:
                function = call.get("function", {})
                name, args = function.get("name"), function.get("arguments", {})
                try:
                    if isinstance(args, str):
                        args = json.loads(args)
                    if not isinstance(args,dict):
                        raise ValueError('Tool arguments must be a JSON object')
                    if name not in available:
                        raise ValueError("Tool unavailable")
                    if name == "request_upload":
                        result=self.harness.request_upload(self,jid,node,session,args)
                    elif name == "read_attachments":
                        result=self.harness.read_attachments(self,jid,args.get('query'),args.get('attachment_ids'))
                    elif name == 'analyze_table':
                        result=self.harness.analyze_table(self,jid,session,args)
                    elif name == "inspect_images":
                        result=self.harness.inspect_images(self,jid,node,session,args.get('question'),args.get('attachment_ids'),args.get('image_refs'))
                    elif name == "web_search":
                        result = self.search(jid, node, args.get("query"))
                    elif name == "web_crawl":
                        if set(args)=={'url'}: params={'urls':[args['url']]}
                        elif set(args)=={'urls'}: params=args
                        else: raise ValueError('Provide url or urls for web_crawl')
                        result = self.web(jid,node,params)
                    elif name == "create_artifact":
                        artifact=self.artifacts.create(args)
                        self.db.event(jid,'artifact',artifact)
                        result={'artifact':artifact}
                    elif name == "generate_image":
                        artifact=self.images.generate({'prompt':args.get('prompt')},node,lambda kind,value:self.db.event(jid,kind,value))
                        result={'artifact':artifact}
                    elif name == "delegate" and depth == 0 and node["role"] == "Master":
                        target = self.node(args.get("node"))
                        if target["role"] == "Master":
                            raise ValueError("Delegation target must be a Slave")
                        task = args.get("task")
                        child = self.submit(session, task, target["id"], background=True)
                        self.db.event(jid, "delegated", {"job": child["id"], "node": target["id"]})
                        while not self.stopping.wait(.1):
                            child = self.db.rows("SELECT * FROM jobs WHERE id=?", (child["id"],))[0]
                            if child["state"] not in ACTIVE:
                                break
                        result = {"job": child["id"], "state": child["state"], "result": child["result"], "error": child["error"]}
                    else:
                        raise ValueError("Tool unavailable")
                except (ValueError, KeyError, StopIteration, TypeError) as exc:
                    result = {"error": str(exc)}
                tool_message={"role":"tool","tool_name":name,"content":json.dumps(result)}
                if name in ('generate_image','create_artifact','analyze_table') and isinstance(result,dict) and result.get("artifact"):
                    tool_message["artifacts"]=[result["artifact"]]
                self.db.message(session,tool_message)
                self.db.event(jid, "tool", {"name": name, "result": result})
            if len(calls) > 8:
                raise ValueError("Too many tool calls in one response")
        raise ValueError("Tool round limit reached")

    def web(self,jid,node,params):
        try:
            def approve(label):
                # Permission covers this model's research workflow in this turn, including follow-up page reads.
                decisions=self.db.rows("SELECT state FROM approvals WHERE job=? AND state IN ('approved','denied','expired') ORDER BY rowid DESC LIMIT 1",(jid,))
                return decisions[0]['state']=='approved' if decisions else self.approve_web(jid,node,label)
            sequence=self.db.rows("SELECT COUNT(*) AS n FROM events WHERE job=? AND kind='web_result'",(jid,))[0]['n']+1
            # Source IDs stay unique across research rounds and retained user turns.
            return self.harness.execute(params,approve,
                self.config["context"],lambda kind,value:self.db.event(jid,kind,value),
                source_prefix=f'{jid}.R{sequence}.')
        except (ValueError,OSError) as exc:
            self.db.event(jid,"web_status",{"state":"failed","error":str(exc)})
            return {"error":str(exc),"untrusted_source_data":True}

    def search(self,jid,node,query):
        return self.web(jid,node,{"query":query})

    def approve_web(self, jid, node, query):
        aid = uuid.uuid4().hex[:12]
        self.db.execute("INSERT INTO approvals VALUES(?,?,?,?, 'pending', ?)", (aid, jid, node["id"], query, now()))
        self.db.execute("UPDATE jobs SET state='waiting_approval' WHERE id=?", (jid,))
        self.db.event(jid, "approval", {"id": aid, "node": node["id"], "query": query})
        deadline = time.monotonic() + self.config.get("approval_timeout", 900)
        while not self.stopping.wait(.1):
            state = self.db.rows("SELECT state FROM approvals WHERE id=?", (aid,))[0]["state"]
            if state != "pending":
                break
            if time.monotonic() > deadline:
                self.db.execute("UPDATE approvals SET state='expired' WHERE id=? AND state='pending'", (aid,))
                state = "expired"
                break
        else:
            state = "expired"
        self.db.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
        return state == "approved"

    def refresh(self):
        if not self.refresh_lock.acquire(blocking=False):
            raise ValueError("Manifest update already in progress")
        def work():
            try:
                self.manifest.refresh(cancel=self.stopping)
            finally:
                self.refresh_lock.release()
        self.pool.submit(work)

    def status(self):
        return dict(service="halServer", mode="DEMO — no inference" if self.config.get("demo") else self.config["mode"],
                    started=self.config.get("started"), nodes=self.config["nodes"],
                    jobs=self.db.rows("SELECT id,node,state FROM jobs ORDER BY rowid DESC LIMIT 20"),
                    approvals=self.db.rows("SELECT * FROM approvals WHERE state='pending'"),
                    upload_requests=self.db.rows("SELECT * FROM upload_requests WHERE state='pending'"),
                    manifest_updating=self.refresh_lock.locked(),
                    uploads={'options':self.attachments.options},
                    image_generation={'enabled':self.images.options['enabled'],'model':self.images.options['model'],'config':str(self.images.path)},
                    configuration={'server':str(self.state_dir/'server.json'),'client':'teletype.json'},
                    harness={"config":str(self.harness.path),"enabled":self.harness.settings["enabled"],
                             "web_permission":self.harness.settings["web_permission"],
                             "satellite":self.harness.remote.status()})

    def close(self):
        self.stopping.set()
        self.attachments.close()
        self.pool.shutdown(wait=True, cancel_futures=True)
        for pool in self.node_pools.values():
            pool.shutdown(wait=True, cancel_futures=True)


class HalHTTP(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def handler_for(hal, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, data):
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def route(self):
            if self.headers.get("Origin") or not secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                self.reply(401, {"error": "Local bearer token required; browser origins are disallowed"})
                return
            try:
                self.connection.settimeout(10)
                path = parse.urlsplit(self.path)
                query = parse.parse_qs(path.query)
                body = {}
                if self.command == "POST":
                    size = int(self.headers.get("Content-Length", "0"))
                    maximum=hal.attachments.options['max_file_bytes']*4//3+4096 if path.path=='/uploads' else 128000
                    if not 0 < size <= maximum:
                        raise ValueError("Invalid request size")
                    body = json.loads(self.rfile.read(size))
                    if not isinstance(body, dict):
                        raise ValueError("Expected a JSON object")
                if self.command == "GET" and path.path == "/status":
                    return self.reply(200, hal.status())
                if self.command=='GET' and path.path=='/uploads':
                    return self.reply(200,hal.attachments.list(query.get('session',[''])[0]))
                if self.command=='POST' and path.path=='/uploads':
                    return self.reply(202,hal.attachments.receive(body['session'],body['name'],body['data']))
                if self.command=='POST' and path.path=='/uploads/respond':
                    return self.reply(200,hal.respond_upload(body))
                if self.command=='POST' and path.path=='/uploads/detach':
                    hal.attachments.get(body['id'],body['session'])
                    hal.db.execute('UPDATE attachments SET active=0 WHERE id=? AND session=?',(body['id'],body['session']))
                    return self.reply(200,{'ok':True})
                if self.command=='GET' and path.path.startswith('/artifacts/'):
                    artifact_path,descriptor=hal.artifacts.resolve(path.path.rsplit('/',1)[-1])
                    raw=artifact_path.read_bytes()
                    self.send_response(200)
                    self.send_header('Content-Type',descriptor['mime_type'])
                    self.send_header('Content-Disposition',"attachment; filename*=UTF-8''"+parse.quote(descriptor['name'],safe=''))
                    self.send_header('ETag','"'+descriptor['sha256']+'"')
                    self.send_header('Content-Length',str(len(raw)))
                    self.send_header('Cache-Control','no-store')
                    self.end_headers()
                    try: self.wfile.write(raw)
                    except (BrokenPipeError,ConnectionResetError): pass
                    return
                if self.command=='POST' and path.path=='/sessions/model':
                    return self.reply(200,hal.select_model(body['session'],body['node']))
                if self.command == "GET" and path.path == "/sessions":
                    return self.reply(200, hal.db.rows("SELECT * FROM sessions ORDER BY rowid DESC"))
                if self.command == "POST" and path.path == "/sessions":
                    return self.reply(201, {"id": hal.session(body.get("title", "Main teletype"), body.get("system", ""),body.get("node"))})
                if self.command == "GET" and path.path == "/history":
                    return self.reply(200, hal.db.history(query.get("session", [""])[0],
                        max(1, min(10000, int(query["limit"][0]))) if "limit" in query else None))
                if self.command == "GET" and path.path.startswith("/jobs/"):
                    jobs = hal.db.rows("SELECT * FROM jobs WHERE id=?", (path.path.split("/")[-1],))
                    return self.reply(200 if jobs else 404, jobs[0] if jobs else {"error": "Unknown job"})
                if self.command == "GET" and path.path == "/jobs":
                    return self.reply(200, hal.db.rows("SELECT * FROM jobs ORDER BY rowid DESC LIMIT 100"))
                if self.command == "POST" and path.path == "/jobs":
                    return self.reply(202, hal.submit(body["session"], body["prompt"], body.get("node"), body.get("request_id"), bool(body.get("background")), body.get("web_request"),body.get("image_request")))
                if self.command == "GET" and path.path == "/events":
                    after = max(0, int(query.get("after", ["0"])[0]))
                    return self.reply(200, hal.db.rows("SELECT * FROM events WHERE job=? AND id>? ORDER BY id LIMIT 500",
                                                       (query.get("job", [""])[0], after)))
                if self.command == "POST" and path.path == "/approval":
                    if body.get("decision") not in ("approved", "denied"):
                        raise ValueError("Decision must be approved or denied")
                    if not hal.db.rows("SELECT id FROM approvals WHERE id=? AND state='pending'", (body["id"],)):
                        raise ValueError("Unknown or resolved permission request")
                    hal.db.execute("UPDATE approvals SET state=? WHERE id=? AND state='pending'", (body["decision"], body["id"]))
                    return self.reply(200, {"ok": True})
                if self.command == "GET" and path.path == "/manifest":
                    return self.reply(200, hal.manifest.read())
                if self.command == "POST" and path.path == "/manifest/refresh":
                    hal.refresh()
                    return self.reply(202, {"status": "updating"})
                if self.command == "POST" and path.path == "/shutdown":
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return self.reply(200, {"status": "stopping"})
                self.reply(404, {"error": "Unknown endpoint"})
            except (ValueError, KeyError, StopIteration, TypeError) as exc:
                self.reply(400, {"error": str(exc) or "Unknown node"})
            except Exception as exc:
                self.reply(500, {"error": str(exc)})

        do_GET = route
        do_POST = route
    return Handler


def ensure_token(state_dir):
    path = Path(state_dir) / "token"
    try:
        with path.open("x") as f:
            os.chmod(path, 0o600)
            f.write(secrets.token_urlsafe(32))
    except FileExistsError:
        pass
    return path.read_text().strip()


def local_api(state_dir, path, payload=None, timeout=3):
    info = json.loads((Path(state_dir) / "connection.json").read_text())
    req = request.Request(info["url"] + path, data=None if payload is None else json.dumps(payload).encode(),
                          headers={"Authorization": "Bearer " + (Path(state_dir) / "token").read_text().strip(),
                                   "Content-Type": "application/json"})
    with request.build_opener(request.ProxyHandler({})).open(req, timeout=timeout) as response:
        return json.load(response)


def serve(config, state_dir):
    state_dir = Path(state_dir)
    token = ensure_token(state_dir)
    workers = Workers(config, state_dir)
    hal = server = None
    # Binding the control port first also prevents duplicate starts from launching GPUs.
    server = HalHTTP(("127.0.0.1", config["port"]), BaseHTTPRequestHandler)
    try:
        workers.start()
        config["started"] = now()
        hal = Hal(config, state_dir, workers)
        server.RequestHandlerClass = handler_for(hal, token)
        atomic_json(state_dir / "connection.json", {"url": f"http://127.0.0.1:{server.server_port}", "pid": os.getpid()})
        print(f"halServer READY | http://127.0.0.1:{server.server_port} | " + ("DEMO — no inference" if config.get("demo") else config["mode"]), flush=True)
        for node in config["nodes"]:
            print(f"  {node['role']}: {node['id']} | {node['model']} | {node.get('tokens_per_second', 0)} tokens/s", flush=True)
        def stop(*_):
            threading.Thread(target=server.shutdown, daemon=True).start()
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
        if config.get("poll_hours", 0) > 0:
            def poll():
                while not hal.stopping.wait(config["poll_hours"] * 3600):
                    try:
                        hal.refresh()
                    except ValueError:
                        pass
            threading.Thread(target=poll, daemon=True).start()
        server.serve_forever(poll_interval=.1)
    finally:
        if hal:
            hal.stopping.set()
        workers.close()
        if hal:
            hal.close()
        server.server_close()
        (state_dir / "connection.json").unlink(missing_ok=True)
        print("halServer stopped. Conversation database retained.", flush=True)


def choose(prompt, options):
    if not options:
        raise ValueError("No compatible choices. Try manifest-update, CPU mode, or a verified GPU profile")
    for i, label in enumerate(options, 1):
        print(f"  {i}. {label}")
    while True:
        answer = input(prompt + " [1]: ").strip() or "1"
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1
        print("Choose a listed number.")


def setup(args, state_dir):
    try:
        local_api(state_dir, "/status")
    except (OSError, ValueError):
        pass
    else:
        raise ValueError("Stop the running service before changing its hardware allocation")
    executable = ensure_ollama()
    resources = apply_profile(detect_resources(state_dir), args.gpu_profile)
    resources['ollama'] = executable
    print(json.dumps(resources, indent=2))
    manifest = Manifest(state_dir)
    if input("Poll the current Ollama model library now? [y/N]: ").lower() == "y":
        updated = manifest.refresh()
        print(f"Scanned {updated['families_scanned']} families; {len(updated['errors'])} update warnings")
    gpus = resources["gpus"]
    modes = ["single"] if gpus else []
    if len(gpus) >= 2:
        modes += ["span", "independent"]
    modes.append("cpu")
    mode = modes[choose("Allocation: CPU / one card / span cards / independent per card", modes)]
    if mode == "cpu":
        allocations = [[]]
    elif mode == "single":
        index = choose("GPU", [f"{x['name']} ({x['free_bytes'] / GIB:.1f} GiB free)" for x in gpus])
        allocations = [[gpus[index]]]
    else:
        if mode == "span" and len({x["vendor"] for x in gpus}) != 1:
            raise ValueError("Span mode requires cards of the same vendor; use independent mode for mixed cards")
        allocations = [gpus] if mode == "span" else [[x] for x in gpus]
    if args.worker_port + len(allocations) - 1 > 65535 or args.port in range(args.worker_port, args.worker_port + len(allocations)):
        raise ValueError("Worker ports must be valid and separate from the control port")
    nodes, planned = [], set()
    models = manifest.read()["models"]
    for i, devices in enumerate(allocations):
        choices = [m for m in models if model_fits(m, resources, devices, args.context_length,
                   m["name"] not in planned and not installed_locally(state_dir, m["name"]))]
        index = choose("Model for " + (", ".join(d["name"] for d in devices) or "CPU"),
                       [f"{m['name']} | {m['size_bytes'] / 1e9:.1f} GB | {m['quantization']}" for m in choices])
        model = choices[index]
        if model["name"] not in planned:
            if not installed_locally(state_dir, model["name"]):
                resources["disk_free_bytes"] -= model["size_bytes"] * 1.1
            planned.add(model["name"])
        nodes.append(dict(id=f"node-{i+1}", host=f"http://127.0.0.1:{args.worker_port+i}",
                          devices=devices, model=model["name"], quantization=model["quantization"],
                          size_bytes=model["size_bytes"], role="pending benchmark", tools=False))
    answer = input("Periodically poll for new models? Enter hours, or 0 to disable [0]: ").strip() or "0"
    hours = float(answer)
    if hours < 0 or not hours < float("inf"):
        raise ValueError("Polling hours must be finite and nonnegative")
    print("Web access follows the harness policy in server.json; the default asks once per model job.")
    config = dict(mode=mode, port=args.port, context=args.context_length, nodes=nodes,
                  poll_hours=hours, resources=resources, approval_timeout=900)
    atomic_json(Path(state_dir) / "config.json", config)
    return config


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="setup", choices=["setup", "start", "stop", "status", "resources", "catalog", "manifest-update", "config-check", "config-format"])
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--foreground", action="store_true")
    parser.add_argument("--demo", action="store_true", help="Deterministic integration fixture, no model or download")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--worker-port", type=int, default=11500)
    parser.add_argument("--context-length", type=int, default=4096)
    parser.add_argument("--gpu-profile", type=Path)
    parser.add_argument("--harness-config", type=Path, help="Optional legacy harness JSON override; defaults to the harness section of STATE/server.json")
    parser.add_argument("--family", action="append", help="Limit manifest update to a family (repeatable)")
    parser.add_argument("--config-file", type=Path, help="Exact server JSON for config-check/config-format; default STATE/server.json")
    args = parser.parse_args(argv)
    state_dir = args.state_dir.expanduser().resolve()
    try:
        if not 1 <= args.port <= 65535 or not 1 <= args.worker_port <= 65535 or args.context_length < 2048:
            raise ValueError("Ports must be 1–65535 and context length at least 2048")
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if args.command in ('config-check','config-format'):
            path=args.config_file.expanduser().resolve() if args.config_file else state_dir/'server.json'
            (format_config if args.command=='config-format' else check_config)(path)
            print(('Formatted: ' if args.command=='config-format' else 'Configuration valid: ')+str(path))
            return 0
        if args.config_file:
            raise ValueError('--config-file applies to config-check/config-format; use --state-dir for server startup')
        if args.command == "resources":
            print(json.dumps(apply_profile(detect_resources(state_dir), args.gpu_profile), indent=2))
            return 0
        if args.command in ("status", "stop"):
            print(json.dumps(local_api(state_dir, "/status" if args.command == "status" else "/shutdown",
                                       None if args.command == "status" else {}), indent=2))
            return 0
        if args.command in ("catalog", "manifest-update"):
            manifest = Manifest(state_dir)
            if args.command == "manifest-update":
                result = manifest.refresh(args.family)
                print(json.dumps({k: v for k, v in result.items() if k != "models"}, indent=2))
                return 1 if result["errors"] else 0
            resources = apply_profile(detect_resources(state_dir), args.gpu_profile)
            devices = [max(resources["gpus"], key=lambda x: x["free_bytes"])] if resources["gpus"] else []
            print("Compatible candidates (estimated fit; final runtime validation required):")
            for model in manifest.read()["models"]:
                if model_fits(model, resources, devices, args.context_length, not installed_locally(state_dir, model["name"])):
                    print(f"  {model['name']:<36} {model['size_bytes']/1e9:6.1f} GB {model['quantization']}")
            return 0
        try:
            status = local_api(state_dir, "/status")
        except (OSError, ValueError):
            status = None
        if status:
            print("halServer already running. Open python3 teletype.py")
            return 0
        load_config(state_dir)
        if args.demo:
            config = dict(demo=True, mode="demo", port=args.port, context=args.context_length, nodes=[
                dict(id="demo-1", model="DEMO-fixture", role="Master", devices=[], tools=False, tokens_per_second=0)])
            atomic_json(state_dir / "config.json", config)
        elif args.command == "setup":
            config = setup(args, state_dir)
        else:
            config = json.loads((state_dir / "config.json").read_text())
            executable = ensure_ollama() if not config.get('demo') else None
            # Recheck current free resources, including quantization capabilities, on restart.
            resources = apply_profile(detect_resources(state_dir), args.gpu_profile)
            if executable:
                resources['ollama'] = executable
                config['resources'] = resources
            by_id = {x["id"]: x for x in resources["gpus"]}
            for node in config["nodes"]:
                node["devices"] = [by_id[d["id"]] for d in node["devices"]]
                if not config.get("demo") and not model_fits(node, resources, node["devices"], config["context"],
                                                                         not installed_locally(state_dir, node["model"])):
                    raise ValueError(f"{node['id']} no longer fits current resources; run setup again")
        if args.harness_config:
            config["harness_config"] = str(args.harness_config.expanduser().resolve())
            atomic_json(state_dir / "config.json",config)
        if args.foreground:
            serve(config, state_dir)
        else:
            # Save the resolved executable before the detached child checks again.
            atomic_json(state_dir / 'config.json', config)
            ensure_token(state_dir)
            logpath = state_dir / "server.log"
            with logpath.open("a") as log:
                kwargs = {"start_new_session": True} if os.name != "nt" else {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
                proc = subprocess.Popen([sys.executable, str(ROOT / "halServer.py"), "start", "--foreground", "--state-dir", str(state_dir)] +
                                        (["--gpu-profile", str(args.gpu_profile.resolve())] if args.gpu_profile else []),
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kwargs)
            print(f"halServer launching in background (PID {proc.pid}). Downloads/benchmarks: {logpath}")
            print("When READY, open: python3 teletype.py --state-dir " + str(state_dir))
        return 0
    except (OSError, ValueError, KeyError, OllamaError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nSetup cancelled. No active terminal session is required by a running server.")
        return 130


if __name__ == "__main__":
    sys.exit(main())

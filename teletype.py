#!/usr/bin/env python3
"""A reconnecting teletype for halServer. Python 3.10+, standard library only."""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import threading
import time
from urllib import error, parse, request
import uuid

DEFAULT_STATE = Path(os.environ.get("HAL_STATE_DIR", "~/.local/state/halServer")).expanduser()
HELP = """/help                    Commands
/status                  Server, models, GPU roles and pending search requests
/history                 Replay this conversation from halServer
/sessions                List persistent conversations
/session ID              Reconnect to a conversation
/new [title]             Start a conversation; old history stays on the server
/task PROMPT             Start a background task on a Slave, or on the Master
/task @node-ID PROMPT    Choose a particular running model
/jobs                    List task IDs, states and results
/watch ID                Replay/stream a job; Ctrl+C detaches from it
/approve ID | /deny ID    Answer one model's web-search permission request
/search QUERY            Request an approved satellite search via the model
/catalog                 List manifest entries (setup filters by hardware)
/update                  Poll the current model catalog in the background
/quit                    Close Teletype; halServer and tasks keep running
"""


def display_text(text):
    # Model/search output must not execute terminal control sequences (OSC52 etc.).
    return "".join(ch for ch in str(text) if ch in "\n\t" or (ord(ch) >= 32 and not 127 <= ord(ch) <= 159))


class Client:
    def __init__(self, state_dir):
        self.state_dir = Path(state_dir)
        self.opener = request.build_opener(request.ProxyHandler({}))

    def call(self, path, payload=None):
        # Reread connection details on every request: a server restart can change its port.
        try:
            info = json.loads((self.state_dir / "connection.json").read_text())
            token = (self.state_dir / "token").read_text().strip()
            url = parse.urlsplit(info["url"])
            if url.scheme != "http" or url.hostname != "127.0.0.1" or url.username or url.password:
                raise ValueError("Expected the loopback halServer URL")
            req = request.Request(info["url"] + path, data=None if payload is None else json.dumps(payload).encode(),
                                  headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            with self.opener.open(req, timeout=3) as response:
                return json.load(response)
        except error.HTTPError as exc:
            try:
                detail = json.load(exc).get("error", str(exc))
            except (OSError, ValueError):
                detail = str(exc)
            raise ValueError(detail) from exc
        except (OSError, KeyError, ValueError) as exc:
            raise ValueError(f"Cannot reach halServer: {exc}. Start python3 halServer.py start") from exc


class Terminal:
    def __init__(self, client, session=None):
        self.client, self.session = client, session
        self.closed = threading.Event()
        self.output_lock = threading.Lock()
        self.notified, self.finished = set(), set()

    def say(self, text="", end="\n"):
        with self.output_lock:
            print(display_text(text), end=end, flush=True)

    def permissions(self, status):
        for item in status["approvals"]:
            if item["id"] not in self.notified:
                self.notified.add(item["id"])
                self.say(f"\nWEB PERMISSION | {item['node']} | {item['query']}\n"
                         f"  /approve {item['id']}  or  /deny {item['id']}")

    def monitor(self):
        while not self.closed.wait(1):
            try:
                status = self.client.call("/status")
                self.permissions(status)
                for item in status["jobs"]:
                    if item["state"] not in ("queued", "running", "waiting_approval") and item["id"] not in self.finished:
                        self.finished.add(item["id"])
                        self.say(f"\nTASK {item['id']} {item['state']} | /watch {item['id']}")
            except ValueError:
                pass  # The next user action gives an actionable connection error.

    def history(self, recent=False):
        params = {"session": self.session}
        if recent:
            params["limit"] = 30
        for msg in self.client.call("/history?" + parse.urlencode(params)):
            if msg.get("content"):
                self.say(f"{msg['role'].upper()}> {msg['content']}")

    def status(self):
        state = self.client.call("/status")
        self.say(f"halServer ONLINE | {state['mode']}")
        for node in state["nodes"]:
            devices = ", ".join(d["name"] for d in node["devices"]) or "CPU / fixture"
            self.say(f"  {node['role']:<9} {node['id']} | {node['model']} | {devices} | {node.get('tokens_per_second', 0)} tok/s")
        self.say("  Manifest update: " + ("running" if state["manifest_updating"] else "idle"))
        for job in state["jobs"]:
            if job["state"] in ("queued", "running", "waiting_approval"):
                self.say(f"  Active task {job['id']} | {job['node']} | {job['state']} | /watch {job['id']}")
        self.permissions(state)
        return state

    def watch(self, jid):
        self.finished.add(jid)
        cursor = 0
        self.say(f"HAL [{jid}]> ", end="")
        try:
            while not self.closed.is_set():
                records = self.client.call("/events?" + parse.urlencode({"job": jid, "after": cursor}))
                for event in records:
                    cursor = event["id"]
                    data = json.loads(event["payload"])
                    if event["kind"] == "token":
                        self.say(data, end="")
                    elif event["kind"] == "delegated":
                        self.say(f"\n[Delegated to {data['node']}; task {data['job']}]")
                    elif event["kind"] == "failed":
                        self.say("\nTask failed: " + str(data))
                    elif event["kind"] == "completed":
                        self.say()
                        return
                job = self.client.call("/jobs/" + parse.quote(jid, safe=""))
                if job["state"] not in ("queued", "running", "waiting_approval") and len(records) < 500:
                    # Fetch again when a job completed between event and state reads.
                    more = self.client.call("/events?" + parse.urlencode({"job": jid, "after": cursor}))
                    if more:
                        continue
                    self.say("\n" + (job["error"] or job["result"]))
                    return
                status = self.client.call("/status")
                self.permissions(status)
                if any(a["job"] == jid for a in status["approvals"]):
                    self.say("\nTask waiting for search permission. Reply with /approve or /deny; /watch resumes output.")
                    return
                # A Master can also be awaiting a Slave's permission request.
                if status["approvals"]:
                    self.say("\nSearch permission pending; task continues after your decision.")
                    return
                time.sleep(.1)
        except KeyboardInterrupt:
            self.say("\nDetached. Task continues on halServer; /watch " + jid)

    def command(self, line):
        command, _, arg = line.partition(" ")
        arg = arg.strip()
        if command in ("/quit", "/exit"):
            return False
        if command == "/help":
            self.say(HELP)
        elif command == "/status":
            self.status()
        elif command == "/history":
            self.history()
        elif command == "/sessions":
            for item in self.client.call("/sessions"):
                self.say(f"{item['id']} | {item['title']} | {item['created']}")
        elif command == "/session":
            if arg not in {x["id"] for x in self.client.call("/sessions")}:
                raise ValueError("Unknown conversation; use /sessions")
            self.session = arg
            self.say("Connected to " + self.session)
            self.history()
        elif command in ("/new", "/clear"):
            self.session = self.client.call("/sessions", {"title": arg or "Main teletype"})["id"]
            self.say("New conversation " + self.session + "; previous conversations retained.")
        elif command == "/jobs":
            for job in self.client.call("/jobs"):
                self.say(f"{job['id']} | {job['node']} | {job['state']} | {job['prompt'][:65]}")
                if job["result"] or job["error"]:
                    self.say("  " + (job["error"] or job["result"]))
        elif command == "/watch":
            self.watch(arg)
        elif command in ("/approve", "/deny"):
            self.client.call("/approval", {"id": arg, "decision": "approved" if command == "/approve" else "denied"})
            self.say("Search decision recorded for " + arg)
        elif command == "/task":
            node = None
            if arg.startswith("@"):
                target, _, arg = arg.partition(" ")
                node = target[1:]
            if not arg:
                raise ValueError("Usage: /task [@node-ID] instructions")
            if node is None:
                nodes = self.client.call("/status")["nodes"]
                node = next((x["id"] for x in nodes if x["role"] != "Master"), None)
            result = self.client.call("/jobs", {"session": self.session, "prompt": arg, "node": node,
                                              "background": True, "request_id": uuid.uuid4().hex})
            self.say(f"Background task {result['id']} on {result['node']}; safe to close this terminal.")
        elif command == "/search":
            if not arg:
                raise ValueError("Usage: /search query")
            self.chat("Use web_search for this query, then summarize the sources: " + arg)
        elif command == "/catalog":
            manifest = self.client.call("/manifest")
            self.say(f"Manifest checked {manifest.get('checked_at')} | {manifest['scope']}")
            for model in manifest["models"]:
                self.say(f"{model['name']:<40} {model['size_bytes']/1e9:.1f} GB {model['quantization']}")
            self.say("Run halServer setup for hardware-filtered downloads. /update checks for new models.")
        elif command == "/update":
            self.client.call("/manifest/refresh", {})
            self.say("Manifest polling started. /catalog shows the saved results; /status shows update state.")
        else:
            self.say("Unknown command. /help lists commands.")
        return True

    def chat(self, text):
        result = self.client.call("/jobs", {"session": self.session, "prompt": text, "request_id": uuid.uuid4().hex})
        self.watch(result["id"])

    def run(self):
        self.say("╔══════════════════════════════════════════════════════════╗\n"
                 "║  T E L E T Y P E   /   H A L   M A I N F R A M E          ║\n"
                 "╚══════════════════════════════════════════════════════════╝")
        initial = self.status()
        self.finished.update(j["id"] for j in initial["jobs"] if j["state"] not in ("queued", "running", "waiting_approval"))
        sessions = self.client.call("/sessions")
        if self.session and self.session not in {x["id"] for x in sessions}:
            raise ValueError("Unknown --session; use /sessions to list conversations")
        if not self.session:
            # Main sessions exclude task branches, which should not steal reconnect focus.
            # The server session title identifies the task namespace, independent of job retention.
            mains = [s for s in sessions if not s["title"].startswith("Task: ")]
            self.session = mains[0]["id"] if mains else self.client.call("/sessions", {})["id"]
        self.say(f"CONNECTED | conversation {self.session} | /help")
        self.history(recent=True)
        self.say("Recent transcript restored. /history replays the full conversation.")
        monitor = threading.Thread(target=self.monitor, daemon=True)
        monitor.start()
        try:
            while True:
                try:
                    text = input("\nTTY> ").strip()
                    if not text:
                        continue
                    if text.startswith("/"):
                        if not self.command(text):
                            break
                    else:
                        self.chat(text)
                except ValueError as exc:
                    self.say("Error: " + str(exc))
                except (EOFError, KeyboardInterrupt):
                    break
        finally:
            self.closed.set()
            monitor.join(timeout=4)
        self.say("DISCONNECTED | halServer retains all conversations and tasks.")
        return 0


def spawn_terminal(arguments):
    argv = [sys.executable, str(Path(__file__).resolve()), *arguments]
    if os.name == "nt":
        subprocess.Popen(argv, creationflags=subprocess.CREATE_NEW_CONSOLE)
    elif sys.platform == "darwin":
        command = shlex.join(argv)
        subprocess.Popen(["osascript", "-e", "tell application \"Terminal\" to do script " + json.dumps(command)])
    else:
        for executable, flag in (("x-terminal-emulator", "-e"), ("gnome-terminal", "--"), ("konsole", "-e"), ("xterm", "-e")):
            if shutil.which(executable):
                subprocess.Popen([executable, flag, *argv], start_new_session=True)
                return
        raise ValueError("No desktop terminal found; run python3 teletype.py in your terminal")


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--session")
    parser.add_argument("--new-window", action="store_true", help="Spawn a desktop terminal and reconnect")
    args = parser.parse_args(arguments)
    try:
        if args.new_window:
            spawn_terminal([x for x in arguments if x != "--new-window"])
            return 0
        return Terminal(Client(args.state_dir.expanduser()), args.session).run()
    except (ValueError, OSError) as exc:
        print("Error: " + display_text(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

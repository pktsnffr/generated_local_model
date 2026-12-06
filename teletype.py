#!/usr/bin/env python3
"""A reconnecting teletype for halServer. Python 3.10+, standard library only."""
import argparse
import base64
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
from teletype_config import Config, DEFAULT_PATH, printable
from attachments import collect_paths, path_arguments

ACTIVE = ('queued','running','waiting_approval','waiting_upload')

DEFAULT_STATE = Path(os.environ.get("HAL_STATE_DIR", "~/.local/state/halServer")).expanduser()
HELP = """/help                    Commands
/status                  Server, models, GPU roles and pending search requests
/upload PATH [-- PROMPT]  Attach files/directory and optionally run a prompt
/files [ID]              List attachments or show conversion details
/detach ID               Exclude an attachment from future prompts
/models | /model NODE    List or select a running chat model
/image PROMPT            Temporarily use the image model, then restore chat
/images                  Show image-generation configuration
/history                 Replay this conversation from halServer
/sessions                List persistent conversations
/session ID              Reconnect to a conversation
/new [title]             Start a conversation; old history stays on the server
/task PROMPT             Start a background task on a Slave, or on the Master
/task @node-ID PROMPT    Choose a particular running model
/jobs                    List task IDs, states and results
/watch ID                Replay/stream a job; Ctrl+C detaches from it
/approve ID | /deny ID    Answer one model's web-search permission request
/search QUERY            Optional shortcut; models can research ordinary prompts
/browse URL              Optional shortcut for reading a page
/cancel-upload ID        Cancel a model's pending upload request
/config                  Show appearance configuration path and validation status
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

    def call(self, path, payload=None, timeout=3):
        # Reread connection details on every request: a server restart can change its port.
        try:
            info = json.loads((self.state_dir / "connection.json").read_text())
            token = (self.state_dir / "token").read_text().strip()
            url = parse.urlsplit(info["url"])
            if url.scheme != "http" or url.hostname != "127.0.0.1" or url.username or url.password:
                raise ValueError("Expected the loopback halServer URL")
            req = request.Request(info["url"] + path, data=None if payload is None else json.dumps(payload).encode(),
                                  headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            with self.opener.open(req, timeout=timeout) as response:
                return json.load(response)
        except error.HTTPError as exc:
            try:
                detail = json.load(exc).get("error", str(exc))
            except (OSError, ValueError):
                detail = str(exc)
            raise ValueError(detail) from exc
        except (OSError, KeyError, ValueError) as exc:
            raise ValueError(f"Cannot reach halServer: {exc}. Start python3 halServer.py start") from exc


    def download(self,path,target):
        if not path.startswith('/artifacts/'): raise ValueError('Invalid artifact URL')
        info=json.loads((self.state_dir/'connection.json').read_text())
        parsed=parse.urlsplit(info['url'])
        if parsed.scheme!='http' or parsed.hostname!='127.0.0.1' or parsed.username or parsed.password:
            raise ValueError('Expected loopback artifact server')
        token=(self.state_dir/'token').read_text().strip()
        req=request.Request(info['url']+path,headers={'Authorization':'Bearer '+token})
        with self.opener.open(req,timeout=15) as response:
            data=response.read(16*1024**2+1)
        if len(data)>16*1024**2 or not data.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ValueError('Invalid image artifact')
        target=Path(target);target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        if target.is_symlink(): raise ValueError('Refusing to replace a symlink')
        temporary=target.with_name(target.name+'.'+uuid.uuid4().hex+'.tmp')
        with temporary.open('xb') as out:
            os.chmod(temporary,0o600);out.write(data)
        os.replace(temporary,target)
        return target.resolve()


class Terminal:
    def __init__(self, client, session=None, config=None):
        self.client, self.session = client, session
        self.config = config or Config()
        self.closed = threading.Event()
        self.output_lock = threading.Lock()
        self.notified, self.finished = set(), set()
        self.artifacts_seen=set()
        self.upload_notified=set()

    def say(self, text="", end="\n"):
        with self.output_lock:
            print(printable(text,self.config.snapshot()), end=end, flush=True)

    def read_line(self):
        return input("\n"+self.config.snapshot()["prompt"])

    def config_event(self,event):
        self.say("Appearance configuration reloaded." if event['ok'] else
                 "Configuration rejected; keeping last valid settings: "+event['error'])

    def upload(self,paths,session=None):
        session=session or self.session
        if isinstance(paths,str):
            raw=Path(paths).expanduser()
            paths=[raw] if raw.exists() else path_arguments(paths)
        limits=self.client.call('/status')['uploads']['options']
        files,skipped=collect_paths(paths,limits)
        if not files: raise ValueError('No supported files were selected')
        identifiers=[]
        for path,name in files:
            self.say('Uploading '+name+'…')
            content=path.read_bytes()
            if len(content)>limits['max_file_bytes']: raise ValueError('File grew beyond the upload limit')
            value=self.client.call('/uploads',{'session':session,'name':name,'data':base64.b64encode(content).decode()},timeout=30)
            identifiers.append(value['id'])
        self.say('Preprocessing on halServer; closing this terminal leaves the uploads intact.')
        done=set()
        while not self.closed.is_set():
            rows=self.client.call('/uploads?'+parse.urlencode({'session':session}))
            pending=[row for row in rows if row['id'] in identifiers and row['id'] not in done]
            for row in pending:
                if row['state'] in ('ready','failed'):
                    done.add(row['id'])
                    self.say(f"{row['id']} | {row['name']} | {row['state']}"+(": "+row['error'] if row['error'] else ''))
                    for warning in row['metadata'].get('warnings',[]): self.say('  '+warning)
            if len(done)==len(identifiers): break
            self.closed.wait(.2)
        if skipped: self.say(f'Skipped {len(skipped)} unsupported or symbolic-link entries.')
        return identifiers

    def select_upload(self,value):
        self.say('\n'+value['message']+'\nSelect '+value['kind']+' by entering quoted paths, or press Enter to cancel.')
        text=self.read_line().strip()
        if not text or text.lower() in ('cancel','/cancel'): return []
        if text.startswith('/upload '): text=text[8:].strip()
        return self.dropped_paths(text) or path_arguments(text)

    def handle_upload_request(self,value):
        # Replayed events may describe an already fulfilled request.
        pending=self.client.call('/status').get('upload_requests',[])
        if not any(r['id']==value['id'] for r in pending): return
        try:
            paths=self.select_upload(value)
            if self.closed.is_set(): return
            identifiers=self.upload(paths,value['session']) if paths else []
            if self.closed.is_set(): return
            self.client.call('/uploads/respond',{'id':value['id'],'attachment_ids':identifiers,'cancelled':not identifiers})
        except (EOFError,KeyboardInterrupt):
            self.say('\nDetached from upload selection; /watch '+value['job']+' resumes it.')
            raise
        except (ValueError,OSError) as exc:
            self.say('Upload error: '+str(exc)+'. Use /watch '+value['job']+' to retry, or /cancel-upload '+value['id']+'.')
            raise ValueError('The task is still waiting for an upload') from exc

    def artifact(self,value):
        identifier=value.get('id','')
        if identifier in self.artifacts_seen: return None
        if len(identifier)!=32 or any(c not in '0123456789abcdef' for c in identifier): raise ValueError('Invalid image artifact ID')
        folder=self.config.snapshot()['attachments']['download_dir']
        folder=Path(folder).expanduser() if folder else self.client.state_dir/'downloads'
        local=self.client.download('/artifacts/'+identifier,folder/('generated-'+identifier+'.png'))
        self.artifacts_seen.add(identifier)
        self.say('IMAGE> '+str(local))
        return local

    @staticmethod
    def dropped_paths(text):
        try:
            raw=Path(text).expanduser()
            if raw.exists(): return [raw]
            paths=path_arguments(text)
            return paths if paths and len(paths)<=100 and all(p.exists() for p in paths) else None
        except (OSError,ValueError): return None

    def permissions(self, status):
        for item in status["approvals"]:
            if item["id"] not in self.notified:
                self.notified.add(item["id"])
                self.say(f"\nWEB PERMISSION | {item['node']} | {item['query']}\n"
                         f"  /approve {item['id']}  or  /deny {item['id']}")
        for item in status.get('upload_requests',[]):
            if item['id'] not in self.upload_notified:
                self.upload_notified.add(item['id'])
                self.say(f"\nUPLOAD REQUEST | {item['message']}\n  /watch {item['job']} to select files, or /cancel-upload {item['id']}")

    def monitor(self):
        while not self.closed.wait(self.config.snapshot()["monitor_seconds"]):
            try:
                status = self.client.call("/status")
                self.permissions(status)
                for item in status["jobs"]:
                    if self.config.snapshot()["show_task_notifications"] and item["state"] not in ACTIVE and item["id"] not in self.finished:
                        self.finished.add(item["id"])
                        self.say(f"\nTASK {item['id']} {item['state']} | /watch {item['id']}")
            except ValueError:
                pass  # The next user action gives an actionable connection error.

    def history(self, recent=False):
        params = {"session": self.session}
        if recent:
            params["limit"] = self.config.snapshot()["history_messages"]
        for msg in self.client.call("/history?" + parse.urlencode(params)):
            if msg["role"] in ("user","assistant") and msg.get("content"):
                self.say(f"{msg['role'].upper()}> {msg['content']}")
            for artifact in msg.get('artifacts',[]): self.artifact(artifact)

    def status(self):
        state = self.client.call("/status")
        self.say(f"halServer ONLINE | {state['mode']}")
        for node in state["nodes"]:
            devices = ", ".join(d["name"] for d in node["devices"]) or "CPU / fixture"
            self.say(f"  {node['role']:<9} {node['id']} | {node['model']} | {devices} | {node.get('tokens_per_second', 0)} tok/s")
        self.say("  Manifest update: " + ("running" if state["manifest_updating"] else "idle"))
        for job in state["jobs"]:
            if job["state"] in ACTIVE:
                self.say(f"  Active task {job['id']} | {job['node']} | {job['state']} | /watch {job['id']}")
        if state.get('harness'):
            remote=state['harness']['satellite']
            self.say(f"  Crawler: {remote['state']} | {remote['endpoint']}")
            if remote['error']: self.say("  "+remote['error'])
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
                    elif event['kind']=='artifact':
                        self.artifact(data)
                    elif event['kind']=='model_route':
                        if data['state']=='switching': self.say('\nUsing '+data['to']+' for this request…')
                        elif data['state']=='restored': self.say('\nReturned to '+data['to']+'.')
                        elif data['state']=='restore_failed': self.say('\nChat model reload failed: '+'; '.join(data.get('errors',[])))
                    elif event['kind']=='upload_request':
                        self.handle_upload_request(data)
                    elif event['kind']=='context_status':
                        if data.get('message'): self.say('\n'+data['message'])
                        for message in data.get('errors',[]): self.say('\nAttachment unavailable: '+message)
                    elif event["kind"] == "web_status":
                        messages={"crawling":"Reading web sources…", "received":"Sources received; preparing an answer…",
                                  "failed":"Web lookup unavailable; continuing with that limitation."}
                        if data.get("state") in messages:
                            self.say("\n"+messages[data["state"]])
                    elif event["kind"] == "delegated":
                        self.say(f"\n[Delegated to {data['node']}; task {data['job']}]")
                    elif event["kind"] == "failed":
                        self.say("\nTask failed: " + str(data))
                    elif event["kind"] == "completed":
                        self.say()
                        return
                job = self.client.call("/jobs/" + parse.quote(jid, safe=""))
                if job["state"] not in ACTIVE and len(records) < 500:
                    # Fetch again when a job completed between event and state reads.
                    more = self.client.call("/events?" + parse.urlencode({"job": jid, "after": cursor}))
                    if more:
                        continue
                    self.say("\n" + (job["error"] or job["result"]))
                    return
                status = self.client.call("/status")
                for value in status.get('upload_requests',[]):
                    if value['job']==jid: self.handle_upload_request(value)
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
        elif command == '/upload':
            if not arg: raise ValueError('Usage: /upload PATH [PATH...]')
            paths,separator,prompt=arg.partition(' -- ')
            self.upload(paths)
            if separator and prompt.strip(): self.chat(prompt.strip())
        elif command=='/cancel-upload':
            self.client.call('/uploads/respond',{'id':arg,'cancelled':True})
            self.say('Upload cancelled; the model will receive that result.')
        elif command=='/files':
            rows=self.client.call('/uploads?'+parse.urlencode({'session':self.session}))
            if arg:
                rows=[row for row in rows if row['id']==arg]
                if not rows: raise ValueError('Unknown attachment')
                self.say(json.dumps(rows[0],indent=2))
            else:
                for row in rows:
                    self.say(f"{row['id']} | {row['name']} | {row['state']}"+(' | detached' if not row['active'] else ''))
        elif command=='/detach':
            self.client.call('/uploads/detach',{'session':self.session,'id':arg})
            self.say('Attachment detached from future prompts.')
        elif command in ('/models','/model'):
            nodes=self.client.call('/status')['nodes']
            if command=='/models' or not arg:
                for node in nodes: self.say(f"{node['id']} | {node['model']} | vision={node.get('vision',False)}")
            else:
                matching=[node for node in nodes if node['id']==arg or node['model']==arg]
                if not matching: raise ValueError('Choose a running node or model from /models; use halServer setup to change installed workers')
                selected=max(matching,key=lambda node:node.get('tokens_per_second',0))
                result=self.client.call('/sessions/model',{'session':self.session,'node':selected['id']})
                self.say('Selected '+result['node']+' | '+result['model']+'. History retained.')
        elif command=='/image':
            if not arg: raise ValueError('Usage: /image prompt')
            job=self.client.call('/jobs',{'session':self.session,'prompt':arg,'image_request':{'prompt':arg},'request_id':uuid.uuid4().hex})
            self.watch(job['id'])
        elif command=='/images':
            self.say(json.dumps(self.client.call('/status')['image_generation'],indent=2))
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
        elif command in ("/search","/browse"):
            if not arg:
                raise ValueError("Usage: "+command+" query-or-URL")
            params={"query":arg} if command=="/search" else {"urls":[arg]}
            self.chat("Use web evidence to answer this request: "+arg,params)
        elif command == "/config":
            self.say(f"Appearance: {self.config.path} | "+(self.config.error or "valid"))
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

    def chat(self, text, web_request=None):
        payload = {"session": self.session, "prompt": text, "request_id": uuid.uuid4().hex}
        if web_request is not None: payload["web_request"] = web_request
        result = self.client.call("/jobs", payload)
        self.watch(result["id"])

    def run(self):
        settings=self.config.snapshot()
        if settings['show_banner']:
            title=settings['banner']
            if settings['symbols']['enabled']:
                left,right,horizontal=('╔','╗','═') if settings['symbols']['unicode'] else ('+','+','-')
                bottom_left,bottom_right=('╚','╝') if settings['symbols']['unicode'] else ('+','+')
                self.say(left+horizontal*(len(title)+2)+right)
                self.say(('║' if settings['symbols']['unicode'] else '|')+' '+title+' '+('║' if settings['symbols']['unicode'] else '|'))
                self.say(bottom_left+horizontal*(len(title)+2)+bottom_right)
            else:
                self.say(title)
        self.say("Appearance configuration: "+str(self.config.path))
        initial = self.status()
        self.finished.update(j["id"] for j in initial["jobs"] if j["state"] not in ACTIVE)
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
        watcher=threading.Thread(target=self.config.watch,args=(self.closed,self.config_event),daemon=True)
        watcher.start()
        try:
            while True:
                try:
                    text = self.read_line().strip()
                    if not text:
                        continue
                    paths=self.dropped_paths(text)
                    if paths:
                        self.upload(paths)
                    elif text.startswith("/"):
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
            watcher.join(timeout=1)
        self.say("DISCONNECTED | halServer retains all conversations and tasks.")
        return 0


def spawn_terminal(arguments):
    argv = [sys.executable, str(Path(__file__).resolve()), '--window', *arguments]
    kwargs={'start_new_session':True} if os.name!='nt' else {'creationflags':subprocess.CREATE_NEW_PROCESS_GROUP}
    subprocess.Popen(argv,stdin=subprocess.DEVNULL,**kwargs)


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--session")
    parser.add_argument("--config", type=Path, default=DEFAULT_PATH, help="Appearance JSON")
    parser.add_argument("--check-config", action="store_true", help="Validate appearance JSON and exit")
    parser.add_argument("--window", action="store_true", help="Use the font-configurable native terminal window")
    parser.add_argument("--new-window", action="store_true", help="Spawn a desktop terminal and reconnect")
    args = parser.parse_args(arguments)
    try:
        config=Config(args.config)
        if args.check_config:
            print("Configuration valid: "+str(config.path))
            return 0
        if args.new_window:
            spawn_terminal([x for x in arguments if x != "--new-window"])
            return 0
        client=Client(args.state_dir.expanduser())
        if args.window:
            from teletype_window import run_window
            return run_window(client,args.session,config)
        return Terminal(client, args.session, config).run()
    except ImportError:
        print("Error: The native window needs Python Tk support (python3-tk on Linux).", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print("Error: " + display_text(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

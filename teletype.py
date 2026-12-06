#!/usr/bin/env python3
"""A reconnecting teletype for halServer. Python 3.10+, optional native Tk window."""
import argparse
import base64
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from urllib import error, parse, request
import uuid
from teletype_config import Config, DEFAULT_PATH, printable
from attachments import collect_paths, path_arguments, IMAGES, DOCUMENTS, TEXT, SUPPORTED, SOURCE_NAMES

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
/config [show]           Client/server settings paths; show prints client JSON
/catalog                 List manifest entries (setup filters by hardware)
/update                  Poll the current model catalog in the background
/quit                    Close Teletype; halServer and tasks keep running
"""


def display_text(text):
    # Model/search output must not execute terminal control sequences (OSC52 etc.).
    return printable(text, {'symbols': {'unicode': True}})


def is_image_artifact(value):
    if value.get('kind')=='file': return False
    mime=value.get('mime_type') or ''
    if not isinstance(mime,str): return False
    return value.get('kind')=='image' or mime.startswith('image/') or (
        not mime and str(value.get('name','')).lower().endswith('.png'))


def artifact_filename(identifier,name):
    # Keep the UUID cache key and extension while fitting a filesystem component
    # even when the display name contains multi-byte Unicode characters.
    stem,suffix=os.path.splitext(name)
    safe=re.sub(r'[:<>"|?*]','_',stem).rstrip(' .') or 'artifact'
    suffix=re.sub(r'[:<>"|?*]','_',suffix)[:20].rstrip(' .')
    prefix='' if identifier in safe else identifier+'-'
    budget=250-len((prefix+suffix).encode('utf-8'))
    safe=safe.encode('utf-8')[:max(1,budget)].decode('utf-8',errors='ignore') or 'artifact'
    return prefix+safe+suffix


class Client:
    def __init__(self, state_dir):
        self.state_dir = Path(state_dir)
        self.opener = request.build_opener(request.ProxyHandler({}))
        self.connection_lock = threading.Lock()
        self.connection_signature = None
        self.connection = None

    def _connection(self, force=False):
        """Cache parsed credentials while still observing atomic server restarts."""
        paths = [self.state_dir / 'connection.json', self.state_dir / 'token']
        with self.connection_lock:
            signature = tuple((s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                              for s in (path.stat() for path in paths))
            if force or signature != self.connection_signature:
                info = json.loads(paths[0].read_text())
                token = paths[1].read_text().strip()
                url = parse.urlsplit(info['url'])
                url.port  # Validate malformed port numbers before constructing a request.
                if (url.scheme != 'http' or url.hostname != '127.0.0.1' or url.username or url.password
                        or url.path not in ('', '/') or url.query or url.fragment):
                    raise ValueError('Expected the loopback halServer URL')
                self.connection = (info['url'].rstrip('/'), token)
                self.connection_signature = signature
            return self.connection

    def _open(self, path, data=None, timeout=3):
        for attempt in range(2):
            url, token = self._connection(force=bool(attempt))
            req = request.Request(url + path, data=data,
                                  headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
            try:
                return self.opener.open(req, timeout=timeout)
            except error.HTTPError as exc:
                # A rotation can land between reading the token and sending the request.
                if exc.code != 401 or attempt:
                    raise
                exc.close()

    def call(self, path, payload=None, timeout=3):
        try:
            data = None if payload is None else json.dumps(payload).encode()
            with self._open(path, data, timeout) as response:
                return json.load(response)
        except error.HTTPError as exc:
            with exc:
                try:
                    detail = json.load(exc).get("error", str(exc))
                except (OSError, ValueError):
                    detail = str(exc)
            raise ValueError(detail) from exc
        except (OSError, KeyError, ValueError) as exc:
            raise ValueError(f"Cannot reach halServer: {exc}. Start python3 halServer.py start") from exc


    def download(self,path,target,metadata=None):
        if not re.fullmatch(r'/artifacts/[0-9a-f]{32}',path): raise ValueError('Invalid artifact URL')
        metadata=metadata or {}
        expected_size=metadata.get('size_bytes')
        expected_hash=metadata.get('sha256')
        if (expected_size is None)!=(expected_hash is None):
            raise ValueError('Artifact descriptor needs both size and digest')
        if expected_size is not None and (type(expected_size) is not int or not 0<=expected_size<=16*1024**2):
            raise ValueError('Invalid artifact size')
        if expected_hash is not None and (not isinstance(expected_hash,str) or not re.fullmatch('[0-9a-f]{64}',expected_hash)):
            raise ValueError('Invalid artifact digest')
        legacy_image=expected_hash is None and expected_size is None
        def valid(data):
            if len(data)>16*1024**2 or expected_size is not None and len(data)!=expected_size: return False
            if expected_hash is not None and hashlib.sha256(data).hexdigest()!=expected_hash: return False
            return not legacy_image or data.startswith(b'\x89PNG\r\n\x1a\n')
        target=Path(target)
        if target.is_symlink(): raise ValueError('Refusing to replace a symlink')
        # UUID artifacts are immutable. New descriptors authenticate cache contents;
        # legacy image descriptors additionally need a complete PNG end marker.
        if target.is_file() and target.stat().st_size<=16*1024**2:
            with target.open('rb') as stream: cached=stream.read(16*1024**2+1)
            complete=not legacy_image or cached.endswith(b'\x00\x00\x00\x00IEND\xaeB`\x82')
            if complete and valid(cached):
                return target.resolve()
        with self._open(path,timeout=15) as response:
            data=response.read(16*1024**2+1)
        if not valid(data):
            raise ValueError('Artifact size, digest or format did not match its descriptor')
        target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        temporary=target.with_name(target.name+'.'+uuid.uuid4().hex+'.tmp')
        try:
            with temporary.open('xb') as out:
                os.chmod(temporary,0o600);out.write(data)
            os.replace(temporary,target)
        finally:
            temporary.unlink(missing_ok=True)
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
        self.status_lock=threading.Lock()
        self.cached_status=None
        self.status_checked=0.0

    def say(self, text="", end="\n"):
        with self.output_lock:
            print(self.config.render(text), end=end, flush=True)

    def read_line(self):
        return input("\n"+self.config.setting('prompt'))

    def poll_status(self,max_age=.5):
        # The monitor and foreground watcher share a short-lived snapshot.
        with self.status_lock:
            if self.cached_status is None or time.monotonic()-self.status_checked>=max_age:
                self.cached_status=self.client.call('/status')
                self.status_checked=time.monotonic()
            return self.cached_status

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
        name=value.get('name','generated-'+identifier+'.png')
        if (not isinstance(name,str) or not 1<=len(name)<=160 or name in ('.','..') or '/' in name or '\\' in name
                or any(ord(c)<32 or 127<=ord(c)<=159 for c in name)):
            raise ValueError('Invalid artifact filename')
        image=is_image_artifact(value)
        filename=artifact_filename(identifier,name)
        try:
            local=self.client.download('/artifacts/'+identifier,folder/filename,value)
        except (OSError,ValueError) as exc:
            self.say('Download unavailable: '+str(exc)+'. The artifact remains on halServer; /history retries.')
            return None
        self.artifacts_seen.add(identifier)
        self.say(('IMAGE> ' if image else 'FILE> ')+str(local))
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
        while not self.closed.wait(self.config.setting('monitor_seconds')):
            try:
                status = self.poll_status()
                self.permissions(status)
                for item in status["jobs"]:
                    if self.config.setting('show_task_notifications') and item["state"] not in ACTIVE and item["id"] not in self.finished:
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
        next_state_check = 0.0
        next_status_check = 0.0
        self.say(f"HAL [{jid}]> ", end="")
        try:
            while not self.closed.is_set():
                records = self.client.call("/events?" + parse.urlencode({"job": jid, "after": cursor}))
                token_parts=[]
                def flush_tokens():
                    if token_parts:
                        self.say(''.join(token_parts),end='')
                        token_parts.clear()
                for event in records:
                    cursor = event["id"]
                    data = json.loads(event["payload"])
                    if event["kind"] == "token":
                        token_parts.append(data)
                        continue
                    flush_tokens()
                    if event['kind']=='artifact':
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
                flush_tokens()
                if len(records)>=500:
                    continue  # Drain a replay backlog without idle waits or status round trips.
                moment=time.monotonic()
                if moment>=next_state_check:
                    job = self.client.call("/jobs/" + parse.quote(jid, safe=""))
                    next_state_check=moment+.5
                    if job['state'] not in ACTIVE:
                        # Fetch again when a job completed between event and state reads.
                        more = self.client.call("/events?" + parse.urlencode({"job": jid, "after": cursor}))
                        if more:
                            continue
                        self.say("\n" + (job["error"] or job["result"]))
                        return
                if moment>=next_status_check:
                    status = self.poll_status()
                    next_status_check=moment+.5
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
                self.closed.wait(.1)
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
            if arg=='show': self.say(json.dumps(self.config.snapshot(),indent=2,ensure_ascii=False))
            try:
                server=self.poll_status(max_age=0).get('configuration',{}).get('server')
                if server: self.say('Server settings: '+server)
            except ValueError:
                self.say('Server settings path is available when halServer is connected.')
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


def apply_style(root,output,entry,settings):
    font=(settings['font']['family'],settings['font']['size'],settings['font']['weight'])
    colors=settings['colors']
    root.title(settings['window']['title'])
    root.geometry(f"{settings['window']['width']}x{settings['window']['height']}")
    for widget in (output,entry):
        widget.configure(font=font,background=colors['background'],foreground=colors['foreground'],
                         insertbackground=colors['accent'])
    output.tag_configure('artifact_link',foreground=colors['accent'],underline=True)


def drain_render_events(events,limit=256):
    """Coalesce adjacent text and leave a frame boundary for input/style events."""
    result=[];parts=[]
    for _ in range(limit):
        try: kind,data=events.get_nowait()
        except queue.Empty: break
        if kind=='output':
            parts.append(data)
            continue
        if parts:
            result.append(('output',''.join(parts)));parts.clear()
        result.append((kind,data))
    if parts: result.append(('output',''.join(parts)))
    return result


def append_window_text(output,text,tags=()):
    # Streaming should not pull a reader away from an earlier paragraph.
    follow=output.yview()[1]>=.999
    output.configure(state='normal')
    try:
        output.insert('end',text,tags)
        if follow: output.see('end')
    finally:
        output.configure(state='disabled')


def reveal_file(path):
    path=Path(path).resolve()
    if sys.platform=='win32': argv=['explorer.exe','/select,'+str(path)]
    elif sys.platform=='darwin': argv=['open','-R',str(path)]
    else: argv=['xdg-open',str(path.parent)]
    subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)


def upload_filetypes(kind='files'):
    extensions=IMAGES if kind=='image' else DOCUMENTS|TEXT if kind=='document' else SUPPORTED
    names=[] if kind=='image' else sorted(SOURCE_NAMES|{name.capitalize() for name in SOURCE_NAMES})
    return [('Images' if kind=='image' else 'Documents' if kind=='document' else 'Supported files',
             ' '.join(['*'+suffix for suffix in sorted(extensions)]+names))]


def take_composer(entry):
    text=entry.get('1.0','end-1c')
    entry.delete('1.0','end')
    return text if text.strip() else ''


def submit_composer(entry,lines,echo,event=None):
    # Let the Text widget insert Shift+Enter naturally; plain/Ctrl+Enter submits.
    if event is not None and event.state & 0x1: return None
    text=take_composer(entry)
    if text:
        echo(text);lines.put(text)
    return 'break'


def dropped_files(root,data):
    """TkDnD provides a Tcl list, not a shell command (including paths with braces)."""
    paths=[]
    for value in root.tk.splitlist(data):
        if value.startswith('file://'):
            parsed=parse.urlsplit(value)
            if parsed.netloc not in ('','localhost'): raise ValueError('Remote file URLs are unsupported')
            value=parse.unquote(parsed.path)
            if os.name=='nt' and re.match(r'^/[A-Za-z]:',value): value=value[1:]
        paths.append(Path(value).expanduser())
    return paths


def run_window(client,session,config):
    import tkinter as tk
    from tkinter import filedialog
    from tkinter.scrolledtext import ScrolledText
    try:
        from tkinterdnd2 import TkinterDnD,DND_FILES
        root_class=TkinterDnD.Tk
    except ImportError:
        root_class=tk.Tk;DND_FILES=None
    try: root=root_class()
    except tk.TclError as exc:
        raise ValueError('Cannot open a native terminal window; check the desktop display or run without --window') from exc
    toolbar=tk.Frame(root);toolbar.pack(fill='x')
    output=ScrolledText(root,wrap='word',state='disabled');output.pack(fill='both',expand=True)
    entry=tk.Text(root,height=4,wrap='word',undo=True);entry.pack(fill='x')
    tk.Label(root,text='Enter: send  |  Shift+Enter: new line  |  Ctrl+Enter: send').pack(fill='x')
    events,lines=queue.Queue(),queue.Queue();previews=deque(maxlen=16);file_links=0
    class WindowTerminal(Terminal):
        def say(self,text='',end='\n'):
            events.put(('output',self.config.render(text)+end))
        def read_line(self):
            while not self.closed.is_set():
                self.say(self.config.setting('prompt'),end='')
                line=lines.get()
                if line is None: raise EOFError
                if isinstance(line,tuple) and line[0]=='upload':
                    try:
                        self.upload(line[1])
                        if len(line)>2 and line[2]: return line[2]
                    except (ValueError,OSError) as exc: self.say('Upload error: '+str(exc))
                    continue
                return line
            raise EOFError
        def config_event(self,event):
            super().config_event(event)
            if event['ok']: events.put(('style',event['config']))
        def artifact(self,value):
            local=super().artifact(value)
            if local:
                if is_image_artifact(value) and self.config.setting('attachments','preview_images'):
                    events.put(('image',local))
                elif not is_image_artifact(value):
                    events.put(('file_link',(local,value.get('name',local.name))))
            return local
        def select_upload(self,value):
            self.say('\n'+value['message'])
            result=queue.Queue(maxsize=1)
            events.put(('select_upload',(value,result)))
            while not self.closed.is_set():
                try: return result.get(timeout=.2)
                except queue.Empty: pass
            return None
    terminal=WindowTerminal(client,session,config)
    apply_style(root,output,entry,config.snapshot())
    def queue_files(paths):
        if paths:
            # A composed prompt and a drop/picker selection travel through the same queue.
            prompt=take_composer(entry)
            if prompt: terminal.say(prompt)
            lines.put(('upload',tuple(Path(path) for path in paths),prompt))
            entry.focus_set()
    tk.Button(toolbar,text='Upload files',command=lambda:queue_files(filedialog.askopenfilenames(parent=root,filetypes=upload_filetypes()))).pack(side='left')
    tk.Button(toolbar,text='Upload directory',command=lambda:queue_files([folder] if (folder:=filedialog.askdirectory(parent=root)) else [])).pack(side='left')
    tk.Label(toolbar,text='Drop files here' if DND_FILES else 'Install tkinterdnd2 for drag-and-drop; upload buttons are available').pack(side='left')
    def drop(event):
        if not config.setting('attachments','drag_and_drop'): return 'refuse_drop'
        try: queue_files(dropped_files(root,event.data))
        except ValueError as exc: terminal.say('Upload error: '+str(exc));return 'refuse_drop'
        return 'copy'
    if DND_FILES:
        for widget in (root,output,entry):
            widget.drop_target_register(DND_FILES);widget.dnd_bind('<<Drop>>',drop)
    def submit(event=None):
        return submit_composer(entry,lines,terminal.say,event)
    entry.bind('<Return>',submit);entry.bind('<Control-Return>',submit);entry.focus_set()
    def close(): terminal.closed.set();lines.put(None);root.destroy()
    root.protocol('WM_DELETE_WINDOW',close)
    def work():
        try: terminal.run()
        except Exception as exc: events.put(('output','Error: '+str(exc)+'\n'))
        finally: events.put(('finished',None))
    threading.Thread(target=work,daemon=True).start()
    def pump():
        nonlocal file_links
        for kind,data in drain_render_events(events):
            if kind=='style': apply_style(root,output,entry,data)
            elif kind=='select_upload':
                value,result=data
                if value['kind']=='directory':
                    folder=filedialog.askdirectory(parent=root,title=value['message'])
                    selected=[folder] if folder else []
                else:
                    selected=filedialog.askopenfilenames(parent=root,title=value['message'],filetypes=upload_filetypes(value['kind']))
                result.put([Path(path) for path in selected])
            elif kind=='finished': entry.configure(state='disabled')
            elif kind=='file_link':
                local,name=data;file_links+=1;tag='artifact_'+str(file_links)
                append_window_text(output,'Show '+config.render(name)+' in folder\n',(tag,'artifact_link'))
                def reveal(_event,path=local):
                    try: reveal_file(path)
                    except OSError as exc: terminal.say('Cannot open the download directory: '+str(exc))
                output.tag_bind(tag,'<Button-1>',reveal)
            elif kind=='image':
                try:
                    from PIL import Image,ImageTk
                    with Image.open(data) as image:
                        if image.width*image.height>1024**2: raise ValueError('Preview pixel limit exceeded')
                        image.thumbnail((640,640));preview=ImageTk.PhotoImage(image.copy(),master=root)
                    previews.append(preview)
                    output.configure(state='normal');output.image_create('end',image=preview);output.insert('end','\n');output.see('end');output.configure(state='disabled')
                except Exception as exc: terminal.say('Image saved; preview unavailable: '+str(exc))
            else:
                append_window_text(output,data)
        if not terminal.closed.is_set(): root.after(10 if not events.empty() else 50,pump)
    root.after(50,pump);root.mainloop()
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

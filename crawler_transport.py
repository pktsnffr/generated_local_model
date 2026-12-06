"""CURVE ZeroMQ RPC and SSH provisioning for the satellite crawler."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import threading
import time
import uuid

from satellite import PROTOCOL, SERVICE, require_zmq, MAX_MESSAGE
from server_config import write_json as private_json


# This fixed program runs through the existing trusted SSH connection. Source code
# and settings go through stdin, never through shell interpolation. The remote
# account owns the venv, program, logs and credentials; no sudo is involved.
BOOTSTRAP = r'''
import fcntl, hashlib, json, os, pathlib, signal, subprocess, sys, time
request = json.load(sys.stdin)
root = pathlib.Path.home()/'.local/share/hal-satellite'
root.mkdir(parents=True,exist_ok=True,mode=0o700)
with (root/'deploy.lock').open('a') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX)
 source = request['source']
 if hashlib.sha256(source.encode()).hexdigest() != request['build']:
  raise ValueError('Source digest mismatch')
 script = root/'satellite.py'
 temporary = root/'satellite.tmp'
 temporary.write_text(source)
 os.chmod(temporary,0o700)
 os.replace(temporary,script)
 interpreter = root/'.venv/bin/python'
 log = (root/'service.log').open('a')
 if not interpreter.exists():
  if not request['install_dependencies']:
   raise RuntimeError('Provision a venv with pyzmq at ~/.local/share/hal-satellite/.venv or enable install_dependencies')
  subprocess.run(['python3','-m','venv',str(root/'.venv')],check=True,stdout=log,stderr=log,timeout=30)
 probe = subprocess.run([str(interpreter),'-c','import zmq; assert zmq.has("curve")'],stdout=log,stderr=log)
 if probe.returncode:
  if not request['install_dependencies']:
   raise RuntimeError('Satellite venv needs pyzmq with CURVE support')
  subprocess.run([str(interpreter),'-m','pip','install','--disable-pip-version-check','pyzmq>=26,<28'],check=True,stdout=log,stderr=log,timeout=90)
 init = subprocess.run([str(interpreter),str(script),'--init','--state-dir',str(root)],check=True,capture_output=True,text=True,timeout=10)
 keys = json.loads(init.stdout)
 pidfile = root/'service.pid'
 if pidfile.exists():
  pid = int(pidfile.read_text())
  try:
   args = pathlib.Path('/proc')/str(pid)/'cmdline'
   command = args.read_bytes().split(b'\0')
   if str(script).encode() in command and str(root).encode() in command:
    os.kill(pid,signal.SIGTERM)
    for _ in range(100):
     if not args.exists(): break
     time.sleep(.05)
    else: raise RuntimeError('Old crawler has not stopped; inspect service.log')
  except FileNotFoundError:
   pass
 process = subprocess.Popen([str(interpreter),str(script),'--state-dir',str(root),'--bind','tcp://*:'+str(request['port'])],stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True)
 pidfile.write_text(str(process.pid))
 os.chmod(pidfile,0o600)
 print(json.dumps(keys))
'''


class CrawlerCommunicationError(ValueError):
    """Transport/protocol failure, distinct from an ordinary crawl-result error."""


class CrawlerClient:
    def __init__(self, endpoint, credentials):
        self.endpoint, self.credentials = endpoint, credentials

    def request(self, operation, params=None, timeout=60, stop=None):
        zmq = require_zmq()
        request_id = uuid.uuid4().hex
        message = dict(version=PROTOCOL, request_id=request_id, token=self.credentials['token'],
                       operation=operation, params=params or {})
        with zmq.Context.instance().socket(zmq.REQ) as sock:
            sock.linger, sock.sndtimeo, sock.maxmsgsize = 0, min(3000,int(timeout*1000)), MAX_MESSAGE
            sock.curve_publickey, sock.curve_secretkey = zmq.curve_keypair()
            sock.curve_serverkey = self.credentials['server_public'].encode()
            sock.connect(self.endpoint)
            try:
                sock.send(json.dumps(message).encode())
                deadline = time.monotonic()+timeout
                while time.monotonic() < deadline:
                    if stop and stop.is_set():
                        raise ValueError('Crawler request cancelled: server stopping')
                    if sock.poll(max(1,min(100,int((deadline-time.monotonic())*1000)))):
                        response = json.loads(sock.recv())
                        break
                else:
                    raise CrawlerCommunicationError('Satellite crawler timed out')
            except (zmq.ZMQError, UnicodeError, json.JSONDecodeError) as exc:
                raise CrawlerCommunicationError('Satellite crawler communication failed') from exc
        if (not isinstance(response,dict) or response.get('version') != PROTOCOL
                or response.get('request_id') != request_id or type(response.get('ok')) is not bool):
            raise CrawlerCommunicationError('Invalid or mismatched crawler response')
        if not response['ok']:
            error = response.get('error', {})
            raise ValueError('Crawler error: '+str(error.get('message','unknown error') if isinstance(error, dict) else error))
        if not isinstance(response.get('data'),dict):
            raise CrawlerCommunicationError('Crawler returned invalid data')
        return response['data']


class SatelliteManager:
    def __init__(self, settings, state_dir, stop):
        self.settings, self.stop = settings, stop
        self.path = Path(state_dir)/'satellite-client.json'
        self.client, self.lock = None, threading.Lock()
        self.state, self.error = 'not_checked', ''
        self.thread = None

    def status(self):
        return dict(state=self.state,error=self.error,endpoint=self.settings['endpoint'])

    def start(self):
        def work():
            try:
                self.ensure()
            except Exception as exc:
                self.state,self.error = 'unavailable',str(exc)
        self.thread = threading.Thread(target=work,daemon=True,name='satellite-startup')
        self.thread.start()

    def ensure(self):
        try:
            return self._ensure()
        except Exception as exc:
            self.state,self.error='unavailable',str(exc)
            raise

    def _ensure(self):
        require_zmq()
        with self.lock:
            source = Path(__file__).with_name('satellite.py').read_text()
            expected = hashlib.sha256(source.encode()).hexdigest()
            if self.path.exists():
                self.client = CrawlerClient(self.settings['endpoint'],json.loads(self.path.read_text()))
                try:
                    health = self.client.request('health',timeout=2,stop=self.stop)
                    if health.get('service') == SERVICE and health.get('protocol') == PROTOCOL and health.get('build') == expected:
                        self.state,self.error = 'ready',''
                        return self.client
                except ValueError:
                    pass
            if self.stop.is_set():
                raise ValueError('Server stopping')
            if not self.settings['auto_provision']:
                raise ValueError('Crawler unavailable; enable auto_provision or deploy the service manually')
            self.state = 'deploying'
            host = self.settings['ssh_target']
            if not re.fullmatch(r'[a-zA-Z0-9_.-]+@[a-zA-Z0-9_.-]+',host):
                raise ValueError('Invalid SSH target')
            command = ['ssh','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8',host,
                       'python3 -c '+shlex.quote(BOOTSTRAP)]
            payload = dict(source=source,build=expected,port=self.settings['port'],
                           install_dependencies=self.settings['install_dependencies'])
            try:
                result = subprocess.run(command,input=json.dumps(payload),text=True,capture_output=True,check=True,timeout=150)
                keys = json.loads(result.stdout)
                if (set(keys) != {'server_public','token'} or len(keys['server_public'])!=40
                        or not isinstance(keys['token'],str) or len(keys['token'])<32):
                    raise ValueError('Invalid deployment credentials')
            except (OSError,subprocess.SubprocessError,json.JSONDecodeError) as exc:
                raise ValueError('Satellite deployment failed; check SSH access and ~/.local/share/hal-satellite/service.log') from exc
            private_json(self.path,keys)
            self.client = CrawlerClient(self.settings['endpoint'],keys)
            for _ in range(20):
                if self.stop.is_set():
                    raise ValueError('Server stopping')
                try:
                    health = self.client.request('health',timeout=.5,stop=self.stop)
                    if health.get('service') == SERVICE and health.get('build') == expected:
                        self.state,self.error = 'ready',''
                        return self.client
                except ValueError:
                    pass
            raise ValueError('Deployed crawler did not become healthy; inspect satellite service.log')

    def crawl(self, params):
        if self.thread and self.thread.is_alive():
            while self.thread.is_alive():
                if self.stop.wait(.1):
                    raise ValueError('Server stopping')
        client = self.client if self.state == 'ready' else self.ensure()
        try:
            return client.request('crawl',params,self.settings['timeout_seconds'],self.stop)
        except CrawlerCommunicationError as exc:
            # Do not silently repeat a failed crawl. A later model request performs
            # normal health/deployment recovery instead of trusting a stale client.
            self.state, self.error = 'unavailable', str(exc)
            raise

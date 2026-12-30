"""Local Codex app-server client. Never approve requests on the user's behalf."""
import os, sys, json, shutil, queue, threading, subprocess, time
from pathlib import Path

HOME = Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex').expanduser().resolve()

def binary():
    if os.getenv('RELAY_CODEX'):
        return os.environ['RELAY_CODEX']
    choices = [shutil.which('codex.exe' if os.name=='nt' else 'codex'),
               '/usr/lib/chatgpt/resources/codex', '/opt/Codex/resources/codex',
               Path.home()/'.local/bin/codex']
    if os.name=='nt':
        base = Path(os.getenv('LOCALAPPDATA', Path.home()/'AppData/Local'))
        for p in [base/'OpenAI/Codex/bin',base/'Programs/Codex/resources',base/'Programs/ChatGPT/resources']:
            choices.extend(sorted(p.glob('**/codex.exe'),key=lambda f:f.stat().st_mtime,reverse=True))
        npm = Path(os.getenv('APPDATA',base.parent/'Roaming'))/'npm/node_modules/@openai/codex'
        choices.extend(npm.glob('**/codex.exe'))
    for f in choices:
        if f and Path(f).is_file():
            return str(f)
    raise RuntimeError('找不到 Codex，请设置 RELAY_CODEX 为引擎可执行文件的完整路径')

class RPC:
    def __init__(self,command=None):
        self.q=queue.Queue()
        self.seq=0
        self.done={}
        self.proc=subprocess.Popen(command or [binary(),'app-server'],stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,cwd=Path.home(),
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        threading.Thread(target=self.reader,daemon=True).start()
    def reader(self):
        try:
            for line in self.proc.stdout:
                self.q.put(json.loads(line))
        finally:
            self.q.put(None)
    def send(self,**msg):
        self.proc.stdin.write((json.dumps(msg)+'\n').encode())
        self.proc.stdin.flush()
    def receive(self,timeout):
        try:
            m=self.q.get(timeout=max(0,timeout))
        except queue.Empty:
            raise RuntimeError('引擎响应超时') from None
        if m is None:
            raise RuntimeError('引擎连接已关闭')
        if 'method' in m and 'id' in m:
            raise RuntimeError('需要用户审批或输入，请回原会话处理')
        if m.get('method')=='turn/completed':
            p=m['params']
            self.done[p['threadId'],p['turn']['id']]=p['turn']
        return m
    def call(self,method,**params):
        self.seq+=1
        self.send(id=self.seq,method=method,params=params)
        end=time.monotonic()+60
        while time.monotonic()<end:
            m=self.receive(end-time.monotonic())
            if m.get('id')==self.seq:
                if 'error' in m:
                    raise RuntimeError(method+' 失败 '+str(m['error'].get('message',''))[:160])
                return m['result']
        raise RuntimeError(method+' 超时')
    def last(self,sid):
        try:
            turns=self.call('thread/turns/list',threadId=sid,limit=1,sortDirection='desc')['data']
            return turns[0] if turns else {}
        except RuntimeError:
            t=self.call('thread/read',threadId=sid,includeTurns=True)['thread']
            if t['id']!=sid: raise RuntimeError('会话 ID 不匹配')
            return (t['turns'] or [{}])[-1]
    def wait(self,sid,tid):
        while (sid,tid) not in self.done:
            self.receive(86400)
        return self.done[sid,tid]
    def __enter__(self):
        try:
            self.call('initialize',clientInfo=dict(name='leo_relay',title='Relay',version='1.1.0'))
            self.send(method='initialized')
            return self
        except BaseException:
            self.close()
            raise
    def close(self):
        try: self.proc.stdin.close()
        except OSError: pass
        try: self.proc.wait(3)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait()
        self.proc.stdout.close()
    def __exit__(self,*args):
        self.close()

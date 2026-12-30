"""Relay • opt-in watcher for local Codex sessions."""
import unicodedata
import argparse, datetime, json, os, re, sqlite3, sys, time, uuid, threading
from pathlib import Path
from engine import HOME, RPC, binary

ROOT=Path(os.getenv('RELAY_HOME') or Path(__file__).resolve().parent/'data')
PROMPT='继续完成上一次因使用额度耗尽而中断的原任务。遵守此前范围和限制，先检查工作区、已有进度与测试，避免重复操作。已完成则停止。需要授权或信息时停下等待。'


def sessions():
    for f in (HOME/'sessions').glob('*/*/*/rollout-*.jsonl'):
        try:
            with f.open(encoding='utf8') as stream:
                p=json.loads(stream.readline())['payload']
            sid=str(uuid.UUID(p['id']))
            if not f.name.endswith('-'+sid+'.jsonl') or p.get('source') not in ('cli','vscode','exec','appServer','app_server'):continue
            if p.get('model_provider','openai')!='openai':continue
            yield f.stat().st_mtime,sid,p['cwd'],str(f),p.get('originator',p['source'])
        except (OSError,ValueError,KeyError,TypeError):continue

def quota(error):
    e=error or {}
    code=e.get('codexErrorInfo',e.get('codex_error_info'))
    if code in ('usage_limit_exceeded','usageLimitExceeded'):return True
    return code in (None,'rateLimitExceeded','rate_limit_exceeded') and bool(re.search(
        r"(?:you.ve hit your usage limit|usage limit (?:reached|exceeded)|已达到使用限额|已用完使用额度)",str(e.get('message','')),re.I))

def local(path,sid):
    # Read only the final turn. Never match text in user messages or tool output.
    with Path(path).open('rb') as f:
        size=f.seek(0,2)
        block=b''
        while size:
            n=min(size,131072)
            size-=n
            f.seek(size)
            block=f.read(n)+block
            if b'"task_started"' in block or len(block)>32*1024*1024:break
    if not block.endswith(b'\n'):return None
    tid=None
    state='unknown'
    mode='read-only'
    for line in block.splitlines()[int(size>0):]:
        e=json.loads(line)
        p=e['payload']
        if e['type']=='turn_context':
            if p.get('turn_id')==tid and (p.get('sandbox_policy') or {}).get('type') in ('workspace-write','danger-full-access'):
                mode='workspace-write'
        if e['type']!='event_msg':continue
        t=p.get('type')
        if state=='abort' and t!='task_started':continue
        if t=='task_started':
            tid,state,mode=p.get('turn_id'),'running','read-only'
        elif t=='turn_aborted':state='abort'
        elif t in ('task_complete','user_message','turn_completed'):
            state='stop'
        elif t=='error':
            state='quota' if quota(p) else 'stop'
    if not tid or state=='abort':return None
    db=HOME/'thread_history_1.sqlite'
    if db.exists():
        try:
            con=sqlite3.connect(db.as_uri()+'?mode=ro',uri=True,timeout=1)
            try:
                row=con.execute('SELECT turn_id,status,error_json FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1',(sid,)).fetchone()
            finally:con.close()
            if row and row[0]==tid:
                if row[1]=='completed':return None
                if row[1]=='failed':
                    state='quota' if quota(json.loads(row[2] or '{}')) else 'stop'
        except sqlite3.Error:pass
    return (tid,mode) if state=='quota' else None

def delay(info,now):
    limits=info['rateLimits']
    if limits.get('spendControlReached') or limits.get('limitId') not in (None,'codex'):
        raise RuntimeError('账户限制类型不支持')
    windows=[limits.get(k) for k in ('primary','secondary') if limits.get(k)]
    if not windows:raise RuntimeError('未读到额度窗口')
    waits=[float(w['resetsAt']) for w in windows if float(w['usedPercent'])>=100]
    if waits:return max(now+90,max(waits)+45)
    if info.get('ordinaryUsageAllowed') is False or limits.get('rateLimitReachedType'):
        return now+300
    return 0

def connect():
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    db=sqlite3.connect(ROOT/'jobs.sqlite',timeout=10)
    db.row_factory=sqlite3.Row
    db.execute('CREATE TABLE IF NOT EXISTS jobs(sid TEXT PRIMARY KEY,path TEXT,cwd TEXT,budget INTEGER,due REAL,note TEXT,active INTEGER)')
    db.execute('CREATE TABLE IF NOT EXISTS sent(sid TEXT,tid TEXT,PRIMARY KEY(sid,tid))')
    return db

def arm(session,budget):
    _,sid,cwd,path,_=session
    if not 1<=budget<=20:raise ValueError('续跑次数必须在 1 到 20 之间')
    with connect() as db:
        db.execute('INSERT OR REPLACE INTO jobs VALUES(?,?,?,?,0,?,1)',(sid,path,cwd,budget,'监控中'))
    return sid

def update(sid,note,due=0,active=1):
    with connect() as db:
        db.execute('UPDATE jobs SET note=?,due=?,active=? WHERE sid=? AND active=1',(note,due,active,sid))

def claim(j,tid):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        cur=db.execute('UPDATE jobs SET budget=budget-1,active=2,note=? WHERE sid=? AND active=1 AND budget>0',('正在续跑',j['sid']))
        if not cur.rowcount:return False
        try:db.execute('INSERT INTO sent VALUES(?,?)',(j['sid'],tid))
        except sqlite3.IntegrityError:
            db.rollback()
            return False
        return True

def valid(turn,tid):
    return turn.get('id')==tid and (turn.get('status')=='interrupted' or
        turn.get('status')=='failed' and quota(turn.get('error')))

def process(j,factory=RPC):
    sid=j['sid']
    path=Path(j['path'])
    if not path.exists() or not Path(j['cwd']).is_dir():
        update(sid,'目录或记录不存在',active=0)
        return
    candidate=local(path,sid)
    if not candidate:
        if j['note']!='监控中':update(sid,'监控中')
        return
    tid,mode=candidate
    now=time.time()
    if j['due']>now and tid in j['note']:return
    if now-path.stat().st_mtime<30:return
    with connect() as db:
        if db.execute('SELECT 1 FROM sent WHERE sid=? AND tid=?',(sid,tid)).fetchone():
            update(sid,'该轮已提交，请人工核对',active=0)
            return
    claimed=False
    try:
        with factory() as r:
            if not valid(r.last(sid),tid):
                update(sid,'引擎状态不符，等待核对 '+tid,now+180)
                return
            due=delay(r.call('account/rateLimits/read'),now)
            if due:
                update(sid,'等待额度 '+tid,due)
                return
            if local(path,sid)!=candidate:return
            t=r.call('thread/resume',threadId=sid,cwd=j['cwd'],sandbox=mode,
                     approvalPolicy='on-request',approvalsReviewer='user')['thread']
            if t['id']!=sid or Path(t['cwd']).resolve()!=Path(j['cwd']).resolve() or (t.get('status') or {}).get('type')=='active':
                update(sid,'会话忙或目录不匹配 '+tid,now+180)
                return
            if not valid(r.last(sid),tid) or local(path,sid)!=candidate:return
            if not claim(j,tid):return
            claimed=True
            turn=r.call('turn/start',threadId=sid,input=[dict(type='text',text=PROMPT,text_elements=[])])['turn']
            final=r.wait(sid,turn['id'])
            again=final['status']=='failed' and quota(final.get('error')) and j['budget']>1
            note='监控中' if again else '续跑结束 · '+final['status']
    except Exception as exc:
        if not claimed:
            update(sid,str(exc)[:180]+' · 3 分钟后复查 '+tid,now+180)
            return
        note='请人工核对，已暂停 · '+str(exc)[:160]
        again=False
    with connect() as db:
        db.execute('UPDATE jobs SET active=?,note=?,due=0 WHERE sid=? AND active=2',(int(again),note,sid))

def jobs():
    with connect() as db:return db.execute('SELECT * FROM jobs').fetchall()

def worker(j):
    try:process(j)
    except Exception as e:update(j['sid'],'读取异常 '+str(e)[:120],time.time()+120)

def watch():
    connect().close()
    lock=(ROOT/'watch.lock').open('a+b')
    try:
        if os.name=='nt':
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:
        print('同一数据目录已有监控进程')
        return
    with connect() as db:
        db.execute("UPDATE jobs SET active=0,note='进程中断，请核对原会话' WHERE active=2")
    pending={}
    seen={}
    while True:
        (ROOT/'heartbeat').touch()
        for j in jobs():
            sid=j['sid']
            if j['active']!=1 or (sid in pending and pending[sid].is_alive()):continue
            try:
                sig=(Path(j['path']).stat().st_mtime_ns,j['budget'],j['note'],j['due'])
                if seen.get(sid,())[0:1]==(sig,) and time.time()<seen[sid][1]:continue
                seen[sid]=(sig,time.time()+120 if not j['due'] else j['due'])
            except OSError:pass
            pending[sid]=threading.Thread(target=worker,args=(j,),daemon=True)
            pending[sid].start()
        time.sleep(30)

def clean(value):
    if not isinstance(value,str):return ''
    return ' '.join(''.join(' ' if unicodedata.category(c).startswith('C') else c for c in value).split())[:80]

def titles(ids):
    missing=set(ids)
    result={}
    try:
        with (HOME/'session_index.jsonl').open(encoding='utf8',errors='replace') as f:
            for line in f:
                try:row=json.loads(line)
                except ValueError:continue
                if not isinstance(row,dict):continue
                sid=row.get('id')
                name=clean(row.get('thread_name'))
                if isinstance(sid,str) and sid in missing and name:result[sid]=name
    except OSError:pass
    missing.difference_update(result)
    for path in sorted(HOME.glob('state_*.sqlite'),key=lambda p:p.stat().st_mtime,reverse=True):
        if not missing:break
        try:
            db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=0.2)
            try:
                for sid in list(missing):
                    row=db.execute('SELECT title FROM threads WHERE id=?',(sid,)).fetchone()
                    if row and clean(row[0]):
                        result[sid]=clean(row[0])
                        missing.remove(sid)
            finally:db.close()
        except sqlite3.Error:continue
    return result

def label(names,sid,cwd,full=False):
    title=names.get(sid) or '未命名会话 · '+clean(Path(cwd).name)
    return f"{title}  [{sid if full else sid[:8]}]"

def status(full=False):
    hb=ROOT/'heartbeat'
    print('监控进程 ·', '最近 75 秒有心跳' if hb.exists() and time.time()-hb.stat().st_mtime<75 else '未检测到心跳')
    rows=jobs()
    names=titles(j['sid'] for j in rows)
    for i,j in enumerate(rows,1):
        when=datetime.datetime.fromtimestamp(j['due']).strftime('%m-%d %H:%M') if j['due'] else ''
        note=re.sub(r' [0-9a-f-]{36}$','',j['note'])
        print(f"{i:2}  "+label(names,j['sid'],j['cwd'],full))
        print('    ',['已停止','已启用','已提交'][j['active']],'剩余',j['budget'],when,clean(note))
    if not rows:print('尚未选择会话')
    return rows

def listing(full=False):
    ss=sorted(sessions(),reverse=True)
    names=titles(s[1] for s in ss[:30])
    for i,(stamp,sid,cwd,path,src) in enumerate(ss[:30],1):
        print(f"{i:2}  "+label(names,sid,cwd,full))
        print(f"    {datetime.datetime.fromtimestamp(stamp):%m-%d %H:%M}  {clean(src)}  {clean(cwd)}")
    return ss

def stop(sid):
    with connect() as db:db.execute("UPDATE jobs SET active=0,note='已取消监控',due=0 WHERE sid=?",(sid,))

def main():
    ap=argparse.ArgumentParser(description='Relay · Codex 额度恢复后续跑')
    ap.add_argument('action',nargs='?',default='menu',choices=['menu','list','arm','stop','status','watch','doctor'])
    ap.add_argument('sid',nargs='?')
    ap.add_argument('--max',type=int,default=1)
    args=ap.parse_args()
    if args.action=='doctor':
        print('Codex',binary(),'\nHome',HOME,'\n会话数',len(list(sessions())))
        with RPC():print('App Server 握手成功')
    elif args.action=='list':listing(True)
    elif args.action=='watch':watch()
    elif args.action=='status':status(True)
    elif args.action=='stop':stop(args.sid)
    elif args.action=='arm':
        s=next((s for s in sessions() if s[1]==args.sid),None)
        if not s:raise SystemExit('未找到指定的本地会话')
        print(arm(s,args.max),'已登记，请保持 watch 运行')
    else:
        while True:
            print('\nRELAY   /   Codex 自动续跑    ·    Ubuntu + Windows')
            rows=status()
            cmd=input('\n[1] 选择会话  [2] 取消监控  [3] 前台运行  [4] 开启登录自启  [5] 关闭自启  [回车] 刷新  [q] 退出\n› ').strip()
            if cmd=='q':return
            if cmd=='1':
                ss=listing()
                n=input('选择编号，回车取消 › ')
                if n.isdecimal() and 1<=int(n)<=min(len(ss),30):
                    b=input('最大续跑次数 1–20 [默认 1] › ') or '1'
                    if b.isdecimal() and 1<=int(b)<=20:
                        arm(ss[int(n)-1],int(b))
                        print('已登记。未开启登录自启时，请选 3 保持运行。')
            elif cmd=='2' and rows:
                n=input('输入上方监控编号，回车取消 › ').strip()
                if n.isdecimal() and 1<=int(n)<=len(rows):
                    stop(rows[int(n)-1]['sid'])
            elif cmd in ('4','5'):
                import subprocess
                subprocess.run([sys.executable,str(Path(__file__).with_name('startup.py')),'on' if cmd=='4' else 'off'])
            elif cmd=='3':
                print('正在监控。另开窗口可管理，Ctrl+C 会中断本进程及其正在执行的续跑。',flush=True)
                watch()

if __name__=='__main__':
    try:main()
    except KeyboardInterrupt:pass

import os,sys,subprocess,shutil
from pathlib import Path
base=Path(__file__).resolve().parent
win=os.name=='nt'
if win:
    folder=Path(os.environ['APPDATA'])/'Microsoft/Windows/Start Menu/Programs/Startup'
    target=folder/'LeoCodexRelay.cmd'
    py=Path(sys.executable).with_name('pythonw.exe')
    if not py.exists():raise SystemExit('Python installation missing pythonw.exe')
    content='@echo off\nchcp 65001 >nul\nstart "" "'+str(py).replace('%','%%')+'" "'+str(base/'relay.py').replace('%','%%')+'" watch\n'
else:
    folder=Path(os.getenv('XDG_CONFIG_HOME') or Path.home()/'.config')/'autostart'
    target=folder/'leo-codex-relay.desktop'
    py=Path(sys.executable)
    def quote(s):
        s=str(s).replace('%','%%')
        for ch in ['\\','"','$','`']:s=s.replace(ch,'\\'+ch)
        return '"'+s.replace('\\','\\\\')+'"'
    content='[Desktop Entry]\nType=Application\nName=Leo Codex Relay\nTerminal=false\nExec='+quote(py)+' '+quote(base/'relay.py')+' watch\n'
if sys.argv[1:]==['off']:
    target.unlink(missing_ok=True)
    print('已关闭下次登录自启，当前监控请通过菜单取消。')
elif sys.argv[1:]==['on']:
    folder.mkdir(parents=True,exist_ok=True)
    target.write_text(content,encoding='utf8')
    kw={'creationflags':subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if win else {'start_new_session':True}
    subprocess.Popen([str(py),str(base/'relay.py'),'watch'],cwd=base,stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,**kw)
    print('已设置登录自启并请求启动后台进程，请在菜单查看心跳。')

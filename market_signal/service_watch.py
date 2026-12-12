"""Bounded recovery of our Windows 8767 process. No registration, termination, or account access."""
from datetime import datetime, timezone
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
PAUSE=ROOT/'work/pause-service-recovery'
STAMP=ROOT/'work/research-watch.pid'
LOG=ROOT/'work/research-watch.log'


def free():
    with socket.socket() as sock:
        try:sock.bind(('127.0.0.1',8767))
        except OSError:return False
    return True


def arm(port):
    if (os.name!='nt' or port!=8767 or not os.getenv('MARKET_SIGNAL_DB_NAME')
            or PAUSE.exists() or not free()):
        return
    try:
        with LOG.open('a',encoding='utf8') as f:
            child=subprocess.Popen([sys.executable,'-m','market_signal.service_watch',str(os.getpid())],
                    cwd=ROOT,creationflags=subprocess.CREATE_NO_WINDOW,stdin=subprocess.DEVNULL,stdout=f,stderr=f)
            STAMP.write_text(str(child.pid),encoding='ascii')
    except OSError:
        print('Unable to start service recovery monitor',file=sys.stderr)


def wait_parent(pid):
    """Hold a process handle to avoid interpreting a recycled PID as our original server."""
    import ctypes
    from ctypes import wintypes as w
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=(w.DWORD,w.BOOL,w.DWORD)
    kernel.OpenProcess.restype=w.HANDLE
    kernel.WaitForSingleObject.argtypes=(w.HANDLE,w.DWORD)
    kernel.WaitForSingleObject.restype=w.DWORD
    kernel.GetExitCodeProcess.argtypes=(w.HANDLE,ctypes.POINTER(w.DWORD))
    kernel.CloseHandle.argtypes=(w.HANDLE,)
    handle=kernel.OpenProcess(0x00100000|0x1000,False,pid)
    if not handle:return None
    try:
        if kernel.WaitForSingleObject(handle,0xffffffff)!=0:return None
        code=w.DWORD()
        if not kernel.GetExitCodeProcess(handle,ctypes.byref(code)):return None
        return code.value
    finally:kernel.CloseHandle(handle)


def recent_attempts(history,now):
    return [int(raw) for raw in history.split(',') if raw.isdecimal() and now-900<int(raw)<=now]


def recover(exit_code):
    if exit_code in (None,0,0xc000013a) or PAUSE.exists():return
    time.sleep(45)  # a planned restart has priority
    if PAUSE.exists() or not free():return
    env=os.environ.copy()
    now=int(time.time())
    key='MARKET_SIGNAL_WATCH_RESTARTS'
    calls=recent_attempts(env.get(key,''),now)
    if len(calls)>=3:
        print('Recovery paused after 3 restarts within 15 minutes',flush=True)
        return
    env[key]=','.join(map(str,[*calls,now]))
    with (ROOT/'work/product-web-out.log').open('a',encoding='utf8') as out,\
            (ROOT/'work/product-web-err.log').open('a',encoding='utf8') as err:
        child=subprocess.Popen([sys.executable,'-m','market_signal','serve','--port','8767'],cwd=ROOT,
                    env=env,creationflags=subprocess.CREATE_NO_WINDOW,stdout=out,stderr=err,stdin=subprocess.DEVNULL)
    print(datetime.now(timezone.utc).isoformat(),'server exited',exit_code,'recovery PID',child.pid,flush=True)
    for _ in range(30):
        if child.poll() is not None:return
        if not free():
            (ROOT/'work/market-signal-server.pid').write_text(str(child.pid),encoding='utf8')
            return
        time.sleep(.5)


if __name__=='__main__' and os.name=='nt':
    parent=int(sys.argv[1])
    if parent==os.getppid():
        print(datetime.now(timezone.utc).isoformat(),'watching research PID',parent,flush=True)
        recover(wait_parent(parent))

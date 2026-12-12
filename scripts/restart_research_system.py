"""Restart only verified local market_signal processes, retaining all persisted jobs."""
import ctypes
from ctypes import wintypes
import csv
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

from market_signal import db_schema,event_store
from market_signal.research_db import connect_from_env

ROOT=Path(__file__).resolve().parents[1]


def command_line(pid):
    kernel=ctypes.windll.kernel32
    kernel.OpenProcess.restype=wintypes.HANDLE
    kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
    kernel.CloseHandle.argtypes=[wintypes.HANDLE]
    handle=kernel.OpenProcess(0x1000,False,pid)
    if not handle:return ''
    try:
        needed=wintypes.ULONG()
        query=ctypes.windll.ntdll.NtQueryInformationProcess
        query.argtypes=[wintypes.HANDLE,wintypes.ULONG,ctypes.c_void_p,wintypes.ULONG,ctypes.POINTER(wintypes.ULONG)]
        query(handle,60,None,0,ctypes.byref(needed))
        if not 0<needed.value<1024*1024:return ''
        buffer=ctypes.create_string_buffer(needed.value)
        if query(handle,60,buffer,needed.value,ctypes.byref(needed))<0:return ''
        class Unicode(ctypes.Structure):
            _fields_=[('length',wintypes.USHORT),('maximum',wintypes.USHORT),('buffer',ctypes.c_void_p)]
        value=Unicode.from_buffer(buffer)
        return ctypes.wstring_at(value.buffer,value.length//2)
    finally:kernel.CloseHandle(handle)


def process_ids(worker_ids):
    output=subprocess.check_output(['tasklist','/FO','CSV','/NH'],text=True,encoding='utf8',errors='replace',creationflags=subprocess.CREATE_NO_WINDOW)
    result=[]
    for row in csv.reader(output.splitlines()):
        if len(row)>1 and row[0].lower()=='python.exe':
            pid=int(row[1]);command=command_line(pid)
            server='-m market_signal serve --port 8767' in command
            worker='-m market_signal job-worker' in command and any('--worker-id '+identity in command for identity in worker_ids)
            if server or worker:
                if str(Path(sys.executable)).lower() not in command.lower():
                    raise RuntimeError('Research process belongs to another Python environment')
                if server:
                    pid_file=ROOT/'work/market-signal-server.pid'
                    if not pid_file.exists() or pid_file.read_text(encoding='utf8').strip()!=str(pid):
                        raise RuntimeError('Server PID differs from this workspace record; verify it before restarting')
                result.append((pid,command))
    return result


def run():
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM msr_v1_analysis_job WHERE status='running'")
        if cur.fetchone()[0]:raise RuntimeError('等待现有研判任务结束后再重启')
        cur.execute("SELECT id,payload_sha256,first_seen_at_utc FROM msr_v1_resource WHERE resource_key LIKE 'rating/%' ORDER BY id")
        before=cur.fetchall()
        cur.execute('SELECT worker_id FROM msr_v1_analysis_worker')
        worker_ids=[row[0] for row in cur.fetchall()]
        event_store.initialize(conn)
        db_schema.verify(cur,db_schema.catalog())
    processes=process_ids(worker_ids)
    for pid,command in processes:
        result=subprocess.run(['taskkill','/F','/PID',str(pid)],capture_output=True,creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode and command_line(pid):raise RuntimeError('Verified research process did not terminate')
    for _ in range(40):
        try:
            urllib.request.urlopen('http://127.0.0.1:8767/health',timeout=.3)
        except Exception:break
        time.sleep(.25)
    with (ROOT/'work/product-web-out.log').open('a',encoding='utf8') as output,(ROOT/'work/product-web-err.log').open('a',encoding='utf8') as errors:
        child=subprocess.Popen([sys.executable,'-m','market_signal','serve','--port','8767'],cwd=ROOT,env=os.environ.copy(),
            stdout=output,stderr=errors,creationflags=subprocess.CREATE_NO_WINDOW)
    for _ in range(60):
        if child.poll() is not None:raise RuntimeError('Research API startup failed; inspect local service log')
        try:
            with urllib.request.urlopen('http://127.0.0.1:8767/health',timeout=1) as response:data=json.load(response)
            break
        except Exception:time.sleep(.5)
    else:raise RuntimeError('Research API readiness timed out')
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute('SELECT id,payload_sha256,first_seen_at_utc FROM msr_v1_resource WHERE resource_key LIKE %s AND id<=%s ORDER BY id',('rating/%',before[-1][0] if before else 0))
        assert cur.fetchall()==before,'Existing rating content or timestamps changed'
    (ROOT/'work/market-signal-server.pid').write_text(str(child.pid),encoding='utf8')
    print(json.dumps({'api':'http://127.0.0.1:8767','pid':child.pid,'old_rating_revisions_preserved':len(before),
                      'schema':'verified','health':data},ensure_ascii=False))


if __name__=='__main__':run()

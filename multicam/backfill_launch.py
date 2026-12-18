
# backfill_launch.py: runs camocr-backfill and keeps the real python child pinned to the last 4 logical CPUs at Idle priority.
# (the venv launcher starts the base python as a child, and library init resets that child's affinity)
import subprocess, sys, time, os
import ctypes
from ctypes import wintypes
TARGET = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backfill.py")
args = [sys.executable, TARGET] + sys.argv[1:]
child = subprocess.Popen(args)
k = ctypes.windll.kernel32
PROCESS_SET = 0x0200 | 0x0400 | 0x1000
n = os.cpu_count() or 32
mask = 0
for i in range(n - 4, n): mask |= 1 << i
TH32CS_SNAPPROCESS = 0x2
class PE(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_char * 260)]
def descendants(root):
    snap = k.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    e = PE(); e.dwSize = ctypes.sizeof(PE); par = {}
    ok = k.Process32First(snap, ctypes.byref(e))
    while ok:
        par.setdefault(e.th32ParentProcessID, []).append(e.th32ProcessID)
        ok = k.Process32Next(snap, ctypes.byref(e))
    k.CloseHandle(snap)
    out, todo = [], [root]
    while todo:
        p = todo.pop()
        for c in par.get(p, []): out.append(c); todo.append(c)
    return out
k.OpenProcess.restype = wintypes.HANDLE
while child.poll() is None:
    for pid in [child.pid] + descendants(child.pid):
        h = k.OpenProcess(PROCESS_SET | 0x1000, False, pid)
        if h:
            k.SetProcessAffinityMask(h, mask)
            k.CloseHandle(h)
    time.sleep(5)
sys.exit(child.returncode)


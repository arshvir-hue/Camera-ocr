r"""camocr-mcwatch v8: per-camera recovery + load log + training pause.
Recovery triggers (checked every 10 s): processing progress stopped > 60 s (stream_stats.json not rewritten, or the motion frame
counter unchanged), service StopPending > 10 s, or status down > 420 s. Recovery = end only that service's nssm wrapper (process
tree) and Start-Service. One recovery per loop; never a lane pair (.8/.118, .10/.131): the partner must be Running and untouched
for 90 s. 120 s grace after any action; at most 3 recoveries per camera per 30 min (then alert only). Logs to multicam\watchdog.log
and multicam\restart_log.txt. Also keeps training at BelowNormal (paused when GPU > 14000 MiB for 90 s) and ollama's
llama-server at BelowNormal (it runs the VLM on CPU since v8)."""
import re, json, os, subprocess, time, datetime as dt
H = os.environ.get("CAMOCR_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))); MC = os.path.join(H, "multicam")
RLOG = os.path.join(MC, "restart_log.txt")
cams = [c for c in json.load(open(os.path.join(MC, "cams.json")))["cams"] if c.get("active", True)]   # Laredo switch: inactive Brampton cams are not watched
PAIR = {"8": "118", "118": "8", "10": "131", "131": "10", "199": "116", "116": "199"}
seen = {}; acted = {}; hist = {}; sp_since = {}; UP = {}; hi = 0; k = 0; t_load = 0
def now_s(): return dt.datetime.now().strftime("%m-%d %H:%M:%S ")
def log(f, s): open(os.path.join(MC, f), "a").write(now_s() + s + "\n")
def rlog(s):
    log("watchdog.log", s)
    try: open(RLOG, "a").write(now_s() + "mcwatch: " + s + "\n")
    except Exception: pass
def run(a, t=60):
    try: return subprocess.run(a, capture_output=True, text=True, timeout=t).stdout.strip()
    except Exception as e: return "ERR " + type(e).__name__
def ps(cmd, t=60): return run(["powershell", "-NoProfile", "-Command", cmd], t)
def services():
    out = ps("Get-CimInstance Win32_Service -Filter \"Name LIKE 'camocr-cam-%'\" | % { $up = -1; if ($_.ProcessId) { $pp = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue; if ($pp) { $up = [int]((Get-Date) - $pp.StartTime).TotalSeconds } }; $_.Name + ' ' + ($_.State -replace ' ', '') + ' ' + $_.ProcessId + ' ' + $up }", 40)
    r = {}
    for ln in out.splitlines():
        p = ln.split()
        if len(p) == 4:
            r[p[0].split("-")[-1]] = ({"StopPending": "Stop Pending", "StartPending": "Start Pending"}.get(p[1], p[1]), int(p[2]))
            UP[p[0].split("-")[-1]] = int(p[3])
    return r
def recover(sh, why, svcs):
    svc = "camocr-cam-" + sh; t = time.time()
    hist[sh] = [x for x in hist.get(sh, []) if t - x < 1800]
    if len(hist[sh]) >= 3:
        if t - acted.get(sh, 0) > 600: rlog("ALERT %s needs recovery (%s) but 3 recoveries in 30 min - not restarting again, check by hand" % (svc, why)); acted[sh] = t
        return False
    p = PAIR.get(sh)
    if p and (svcs.get(p, ("?", 0))[0] != "Running" or t - acted.get(p, 0) < 90):
        log("watchdog.log", "%s needs recovery (%s) but lane partner .%s is %s / acted %.0fs ago - waiting" % (svc, why, p, svcs.get(p, ("?",))[0], t - acted.get(p, 0)))
        return False
    acted[sh] = t; hist[sh].append(t)
    st, pid = svcs.get(sh, ("?", 0))
    rlog("recovering %s (%s): service %s, ending wrapper pid %s and starting" % (svc, why, st, pid))
    if pid: run(["taskkill", "/PID", str(pid), "/T", "/F"], 30)
    time.sleep(3)
    r = ps("Start-Service %s -ErrorAction SilentlyContinue; Start-Sleep 4; (Get-Service %s).Status" % (svc, svc), 60)
    rlog("  %s -> %s after %.0fs" % (svc, r[-40:], time.time() - t))
    seen.pop(sh, None); sp_since.pop(sh, None)
    return True
PSQ = "Get-CimInstance Win32_Process | ? { $_.CommandLine -match '_train_|ultralytics|fast-plate-ocr|train_resume|train_clean' -and $_.CommandLine -notmatch 'mcwatch|worker.py' }"
rlog("mcwatch v8 started")
NT_PARTNER = {"131": "10", "118": "8", "199": "116"}; NT_LAST = {}; NT_T = [0]
def _recent_tracks(sh, win):
    """tracks that ENDED in the last win seconds, from the real-time 'track <id> ended' lines in cams/<ip>/stream.log (tail only)"""
    fp = os.path.join(MC, "cams", next((c["ip"] for c in cams if c["ip"].split(".")[-1] == sh), next((c["ip"] for c in cams), sh)), "stream.log")
    try:
        with open(fp, "rb") as fh:
            fh.seek(0, 2); n = fh.tell(); fh.seek(max(0, n - 400000)); lines = fh.read().decode("utf-8", "replace").splitlines()[1:]
    except Exception: return -1
    now = dt.datetime.now(); ids = set()
    for l in lines:
        m = re.match(r"(\d\d:\d\d:\d\d)\.\d+ track (\S+) ended", l)
        if not m: continue
        t = dt.datetime.combine(now.date(), dt.time.fromisoformat(m.group(1)))
        if t > now + dt.timedelta(minutes=1): t -= dt.timedelta(days=1)
        if (now - t).total_seconds() <= win: ids.add(m.group(2))
    return len(ids)
def notrack_check(frozen_of, win=900):
    """v8.3 ALERT ONLY: plate cam has frames flowing but made no tracks for win s while its partner made >= 3 (alert at most every 30 min)"""
    out = []
    for sh, pa in NT_PARTNER.items():
        fr = frozen_of.get(sh)
        if fr is None or fr > 75: continue            # frames not flowing: the recovery path handles it
        mine, theirs = _recent_tracks(sh, win), _recent_tracks(pa, win)
        if mine == 0 and theirs >= 3:
            out.append((sh, pa, theirs))
            if time.time() - NT_LAST.get(sh, 0) > 1800:
                NT_LAST[sh] = time.time()
                msg = "ALERT frames-but-no-tracks: .%s frames flowing, 0 tracks in %d min while partner .%s made %d" % (sh, win // 60, pa, theirs)
                log("watchdog.log", msg); log("alerts.log", msg)
    return out
GG_LAST = [0]
def gpu_guard(mem, limit=15000):
    """v8.4 GPU guard: total GPU memory over 15,000 MiB -> unload the VLM model only (keep_alive 0). Never touches a camera."""
    if mem <= limit or time.time() - GG_LAST[0] < 120: return False
    GG_LAST[0] = time.time()
    try:
        ps_ = json.loads(run(["curl", "-s", "-m", "10", "http://127.0.0.1:11434/api/ps"], 15) or "{}").get("models") or []
    except Exception: ps_ = []
    names = [m.get("name") or m.get("model") for m in ps_]
    for n in names:
        body = json.dumps({"model": n, "keep_alive": 0})
        run(["curl", "-s", "-m", "20", "-X", "POST", "http://127.0.0.1:11434/api/generate", "-d", body], 25)
    log("watchdog.log", "GPU GUARD: %d MiB > %d - VLM model unload requested (keep_alive 0) for %s" % (mem, limit, names or "no loaded model"))
    return True
while True:
    svcs = services(); rows = []; need = []
    for c in cams:
        ip = c["ip"]; sh = ip.split(".")[-1]; d = os.path.join(MC, "cams", ip); t = time.time()
        st = svcs.get(sh, ("?", 0))[0]
        if st == "Stopped" and False: pass
        if st == "Stop Pending":
            sp_since.setdefault(sh, t)
            if t - sp_since[sh] > 10: need.append((sh, "StopPending %.0fs" % (t - sp_since[sh])))
            rows.append(sh + ":stoppending"); continue
        sp_since.pop(sh, None)
        if t - acted.get(sh, 0) < 120 or 0 <= UP.get(sh, -1) < 120: rows.append(sh + ":grace"); continue   # just (re)started by anyone
        try: s = json.load(open(os.path.join(d, "status.json")))
        except Exception: s = {}
        if s.get("state") != "up":
            rows.append(sh + ":down")
            try: d_age = t - os.path.getmtime(os.path.join(d, "status.json"))
            except Exception: d_age = 0
            if d_age > 420 and st != "Disabled": need.append((sh, "status down, stale %.0fs, service %s" % (d_age, st)))
            continue
        sp = os.path.join(d, "stream_stats.json")
        try: ss = json.load(open(sp)); age = t - os.path.getmtime(sp); mn = ss.get("motion_lowres", {}).get("n", 0)
        except Exception: ss, age, mn = {}, 1e9, -1
        if seen.get(sh, (None,))[0] != mn: seen[sh] = (mn, t)
        frozen = t - seen[sh][1]
        rows.append("%s:%s/%s" % (sh, ss.get("low_fps"), ss.get("hi_fps")))
        if age > 60: need.append((sh, "no processing progress: stats %.0fs old" % age))
        elif frozen > 75: need.append((sh, "no frames processed: motion counter unchanged %.0fs" % frozen))
    if time.time() - NT_T[0] >= 60:
        NT_T[0] = time.time()
        try: notrack_check({k: time.time() - v[1] for k, v in seen.items()})
        except Exception as e: log("watchdog.log", "notrack_check error %r" % e)
    for sh, why in need:          # one recovery per loop
        if recover(sh, why, svcs): break
    if time.time() - t_load >= 30:
        t_load = time.time()
        g = run(["nvidia-smi", "--query-gpu=memory.used,utilization.gpu", "--format=csv,noheader,nounits"], 20)
        try: gpu_guard(int(g.split(",")[0]))
        except Exception as e: log("watchdog.log", "gpu_guard error %r" % e)
        try: mem = int(g.split(",")[0])
        except Exception: mem = 0
        tr = ps(PSQ + " | % { $p = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue; if ($p) { if ($p.PriorityClass -ne 'BelowNormal') { $p.PriorityClass = 'BelowNormal' }; $_.ProcessId } }")
        ps("Get-Process llama-server -ErrorAction SilentlyContinue | ? { $_.PriorityClass -ne 'BelowNormal' } | % { $_.PriorityClass = 'BelowNormal' }", 30)
        hi = hi + 1 if (mem > 14000 and tr.strip()) else 0
        if hi >= 3:
            ps(PSQ + " | % { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
            log("watchdog.log", "GPU %d MiB > 14000 for 90 s - training PAUSED for live (resume: setup\\train_resume.ps1)" % mem)
            open(os.path.join(H, "training", "PAUSED.txt"), "a").write(dt.datetime.now().isoformat(timespec="seconds") + " auto-paused by mcwatch: GPU %d MiB\n" % mem); hi = 0
        if k % 2 == 0: log("load.log", "gpu_mem_mib,util=%s train=%s | cams %s" % (g, "on" if tr.strip() else "off", " ".join(rows)))
        k += 1
    time.sleep(10)

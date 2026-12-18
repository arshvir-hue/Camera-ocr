r"""clipper v2: per fused pass, one H.264 (NVENC) clip per camera+field that contributed a read
(plate, trailer plate, unit, trailer, DOT/MC, company). Window: 5 s before to 10 s after THAT camera's detection time
for that field (source-photo time saved by the worker). Burns the stored source box + label "Field: value (conf)"
for +-1 s around the detection (plus per-frame plate/vehicle boxes from ring_boxes.jsonl when available), and an ET timestamp.
Frames: ring buffer when it still holds the window, else the analysed frames saved for the event (timestamped via the
source idx). Output clips/<pass>/<ip>__<field>.mp4, listed in clips/<pass>/clip.json ("fields"). Keeps 7 days."""
import json, os, sys, time, glob, subprocess, datetime as dt, shutil
import cv2
MC = os.path.join(os.environ.get("CAMOCR_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "multicam"); EV = os.path.join(MC, "events.jsonl"); CL = os.path.join(MC, "clips"); os.makedirs(CL, exist_ok=True)
FF = shutil.which("ffmpeg") or r"C:\ffmpeg\bin\ffmpeg.exe"
NAMES = {"192.0.2.8", "192.0.2.118", "192.0.2.66", "192.0.2.5", "192.0.2.10", "192.0.2.131", "192.0.2.4",
         "198.51.100.199", "198.51.100.12", "198.51.100.116", "198.51.100.231", "198.51.100.124", "198.51.100.140",
         "203.0.113.69", "203.0.113.103", "203.0.113.109", "203.0.113.66", "203.0.113.100", "203.0.113.107",
         "203.0.113.62", "203.0.113.133", "203.0.113.119", "203.0.113.63", "203.0.113.128", "203.0.113.117"}   # + QRO, NLD Dec 18
try:   # include every camera listed in cams.json
    NAMES |= {c["ip"] for c in json.load(open(os.path.join(MC, "cams.json"), encoding="utf-8"))["cams"]}
except Exception: pass
FLAB = {"plate": "Plate", "trailer_plate": "Trailer plate", "unit_number": "Unit", "trailer_number": "Trailer", "dot_number": "DOT/MC", "company": "Company"}
FIELDS = list(FLAB)
try:
    from zoneinfo import ZoneInfo; TZ_E = ZoneInfo("America/Toronto")
except Exception: TZ_E = None
def log(s):
    open(os.path.join(MC, "clipper.log"), "a").write(dt.datetime.now().strftime("%m-%d %H:%M:%S ") + s + "\n")
def et(t):
    d = dt.datetime.fromtimestamp(t, TZ_E) if TZ_E else dt.datetime.fromtimestamp(t) + dt.timedelta(hours=3)
    return d.strftime("%I:%M:%S %p").lstrip("0") + " ET"
def norm(s):
    import re
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())
def track(ip, eid):
    p = os.path.join(MC, "cams", ip, "tracks.jsonl")
    try:
        with open(p, "rb") as f:
            f.seek(max(0, os.path.getsize(p) - 600000)); lines = f.read().decode(errors="replace").splitlines()
        for l in reversed(lines):
            try: r = json.loads(l)
            except Exception: continue
            if r.get("eid") == eid: return float(r["t0"]), float(r["t0"]) + float(r.get("dur") or 0)
    except Exception: pass
    try:
        t = dt.datetime.strptime(eid[:15], "%Y%m%d-%H%M%S").timestamp(); return t, t + 8
    except Exception: return None
def src_json(ip, eid):
    try: return json.load(open(os.path.join(MC, "cams", ip, "sources", eid + ".json"))).get("fields", {})
    except Exception: return {}
def ring_boxes(ip, t0, t1):
    p = os.path.join(MC, "cams", ip, "ring_boxes.jsonl"); out = []
    try:
        with open(p, "rb") as f:
            f.seek(max(0, os.path.getsize(p) - 8000000)); lines = f.read().decode(errors="replace").splitlines()
        for l in lines:
            try: r = json.loads(l)
            except Exception: continue
            if t0 - 1 <= r["t"] <= t1 + 1: out.append(r)
    except Exception: pass
    return out
def detections(r):
    """[(field, camera, eid, t, box, value, conf)] for fields contributed by cameras."""
    out = []; F = r.get("fields") or {}
    members = {}
    for ip, e in r.get("members") or []:
        members.setdefault(ip, []).append(e)
    for f in FIELDS:
        fd = F.get(f)
        if not fd or not fd.get("value"): continue
        got = False
        for s in fd.get("sources") or []:
            if s.get("camera") in NAMES and s.get("t"):
                out.append((f, s["camera"], s.get("eid"), float(s["t"]), s.get("box"), s.get("value") or fd["value"], fd.get("conf"))); got = True
        if got: continue
        # fused record has no source for this field: look in the member cameras' saved source files
        want = norm(fd["value"])
        for ip in fd.get("src") or []:
            if ip not in NAMES: continue
            for e in members.get(ip, []):
                sj = src_json(ip, e)
                keys = [f] + (["trailer_number"] if f == "unit_number" else []) + (["plate"] if f == "trailer_plate" else [])
                for k in keys:
                    v = sj.get(k)
                    if v and v.get("t") and (k == f or norm(v.get("value")) == want or (want and want in norm(v.get("value")))):
                        out.append((f, ip, e, float(v["t"]), v.get("box"), fd["value"], fd.get("conf"))); got = True; break
                if got: break
        if got or f == "company": continue
        # still nothing: use the camera event start + 3 s as the detection moment (no box)
        for ip in fd.get("src") or []:
            if ip in NAMES and members.get(ip):
                e = members[ip][0]; tr = track(ip, e)
                if tr: out.append((f, ip, e, tr[0] + 3, None, fd["value"], fd.get("conf"))); break
    seen = set(); res = []
    for d in out:
        k = (d[0], d[1])
        if k in seen: continue
        seen.add(k); res.append(d)
    return res
def saved_frames(ip, eid, tdet):
    fd = os.path.join(MC, "cams", ip, "frames", eid)
    js = sorted(glob.glob(os.path.join(fd, "[0-9][0-9][0-9].jpg")))
    if len(js) < 3: return []
    sj = src_json(ip, eid); tr = track(ip, eid)
    anchors = [(v["idx"], v["t"]) for v in sj.values() if v.get("idx") and v.get("t")]
    sp = None
    if anchors:
        idx, t = max(anchors, key=lambda a: a[0])
        if idx > 1 and tr and t > tr[0]: sp = (t - tr[0]) / (idx - 1)
    if not sp and tr: sp = max(0.3, (tr[1] - tr[0]) / max(1, len(js) - 1))
    sp = sp or 0.4
    if anchors: idx0, t0 = anchors[0]; base_idx, base_t = idx0, t0
    elif tr: base_idx, base_t = 1, tr[0]
    else: base_idx, base_t = 1, tdet
    return [(base_t + (int(os.path.basename(fp)[:3]) - base_idx) * sp, fp) for fp in js]
def ring_frames(ip, t0, t1):
    fr = []
    for fp in glob.glob(os.path.join(MC, "cams", ip, "ring", "*.jpg")):
        try: t = int(os.path.basename(fp)[:13]) / 1000.0
        except Exception: continue
        if t0 <= t <= t1: fr.append((t, fp))
    return sorted(fr)
def put_label(img, text, x, y, col, fs=0.7):
    cv2.putText(img, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, fs, (0, 0, 0), 4)
    cv2.putText(img, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, fs, col, 2)
def make_field(pid, det):
    f, ip, eid, td, box, val, conf = det
    t0, t1 = td - 5, td + 10
    fr = ring_frames(ip, t0, t1); how = "ring"
    if len(fr) < 3:
        fr = [(t, fp) for t, fp in saved_frames(ip, eid, td) if t0 - 0.5 <= t <= t1 + 0.5]; how = "saved"
    if len(fr) < 3: return None
    span = fr[-1][0] - fr[0][0]; fps = max(1.0, min(10.0, (len(fr) - 1) / span if span > 0 else 5.0))
    bx = ring_boxes(ip, t0, t1) if how == "ring" else []
    d = os.path.join(CL, pid); os.makedirs(d, exist_ok=True)
    fn = "%s__%s.mp4" % (ip, f); outp = os.path.join(d, fn)
    cmd = [FF, "-hide_banner", "-loglevel", "error", "-y", "-f", "image2pipe", "-framerate", "%.2f" % fps, "-c:v", "mjpeg", "-i", "-",
           "-c:v", "h264_nvenc", "-preset", "p4", "-cq", "26", "-pix_fmt", "yuv420p", "-movflags", "+faststart", outp + ".tmp.mp4"]
    label = "%s: %s" % (FLAB[f], val) + (" (%.2f)" % conf if isinstance(conf, (int, float)) else "")
    pr = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    drawn = 0
    try:
        for t, fp in fr:
            img = cv2.imread(fp)
            if img is None: continue
            h, w = img.shape[:2]
            if bx:
                near = min(bx, key=lambda r: abs(r["t"] - t))
                if abs(near["t"] - t) <= 0.6:
                    for b in near.get("boxes", []):
                        if not b.get("plate"):
                            x1, y1, x2, y2 = b["box"]; cv2.rectangle(img, (int(x1 * w), int(y1 * h)), (int(x2 * w), int(y2 * h)), (80, 220, 80), 1)
            if box and abs(t - td) <= 1.0:
                x1, y1, x2, y2 = box
                if max(x1, y1, x2, y2) <= 1.5: x1, x2, y1, y2 = x1 * w, x2 * w, y1 * h, y2 * h
                col = (0, 200, 255)
                cv2.rectangle(img, (int(x1), int(y1)), (int(x2), int(y2)), col, 2)
                put_label(img, label, int(x1), max(22, int(y1) - 8), col); drawn += 1
            put_label(img, label, 8, 28, (0, 200, 255), 0.8)
            put_label(img, et(t), 8, h - 12, (255, 255, 255), 0.6)
            ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88]); pr.stdin.write(j.tobytes())
        pr.stdin.close(); err = pr.stderr.read(); pr.wait(120)
    except Exception as e:
        pr.kill(); log("encode error %s %s %s %s" % (pid, ip, f, type(e).__name__)); return None
    if pr.returncode != 0 or not os.path.exists(outp + ".tmp.mp4"):
        log("nvenc failed %s %s %s: %s" % (pid, ip, f, err.decode(errors="replace")[-200:])); return None
    os.replace(outp + ".tmp.mp4", outp)
    return {"camera": ip, "field": f, "eid": eid, "t": round(td, 2), "value": val, "conf": conf, "box": box, "file": fn,
            "start": round(fr[0][0], 2), "end": round(fr[-1][0], 2), "frames": len(fr), "fps": round(fps, 2), "boxed_frames": drawn,
            "from": how, "bytes": os.path.getsize(outp), "encoder": "h264_nvenc"}
def build(pid, r):
    dets = detections(r)
    d = os.path.join(CL, pid); cj = {}
    try: cj = json.load(open(os.path.join(d, "clip.json")))
    except Exception: pass
    old = {(c["camera"], c["field"]): c for c in cj.get("fields", [])}
    res = []; changed = False
    for det in dets:
        k = (det[1], det[0]); prev = old.get(k)
        if prev and abs(prev.get("t", 0) - det[3]) < 0.5 and os.path.isfile(os.path.join(d, prev["file"])):
            res.append(prev); continue
        try: c = make_field(pid, det)
        except Exception as ex: c = None; log("make error %s %s" % (pid, type(ex).__name__))
        if c: res.append(c); changed = True
        elif prev: res.append(prev)
    if res and (changed or not cj.get("fields")):
        cj.update({"pass": pid, "lane": r.get("lane"), "start": r.get("start"), "fields": res, "v": 2})
        os.makedirs(d, exist_ok=True)
        json.dump(cj, open(os.path.join(d, "clip.json"), "w"))
    return len(res), len(dets)
def cleanup():
    cut = time.time() - 7 * 86400
    for d in glob.glob(os.path.join(CL, "*")):
        try:
            if os.path.isdir(d) and os.path.getmtime(d) < cut: shutil.rmtree(d, ignore_errors=True)
        except Exception: pass
def load_recent(max_bytes=6000000):
    last = {}
    with open(EV, "rb") as f:
        f.seek(max(0, os.path.getsize(EV) - max_bytes)); lines = f.read().decode(errors="replace").splitlines()
    for l in lines:
        try: r = json.loads(l); last[r["pass"]] = r
        except Exception: pass
    return last
if "--backfill" in sys.argv:
    n = 0
    for pid, r in sorted(load_recent().items(), key=lambda kv: kv[1]["start"]):
        if r["start"] < sys.argv[sys.argv.index("--backfill") + 1]: continue
        a, b = build(pid, r); n += a
        log("backfill %s field clips=%d of %d" % (pid, a, b))
    print("backfill done", n); sys.exit(0)
off = os.path.getsize(EV) if os.path.exists(EV) else 0
latest = {}; dirty = {}
log("clipper v2 started")
last_clean = 0
while True:
    try:
        sz = os.path.getsize(EV)
        if sz < off: off = 0
        if sz > off:
            with open(EV, "rb") as f:
                f.seek(off); data = f.read(); cut = data.rfind(b"\n") + 1; off += cut
            for l in data[:cut].splitlines():
                try: r = json.loads(l)
                except Exception: continue
                pid = r.get("pass")
                if not pid: continue
                latest[pid] = r; dirty[pid] = time.time()
        now = time.time()
        for pid in [k for k, t in dirty.items() if now - t >= 12]:
            r = latest[pid]
            try: st = dt.datetime.fromisoformat(r["start"]).timestamp()
            except Exception: st = now
            if r.get("status") != "final" and now - st < 150: continue      # wait for the pass to finish (sources are saved at track end)
            dirty.pop(pid, None)
            a, b = build(pid, r)
            log("pass %s field clips=%d of %d" % (pid, a, b))
        for pid in [k for k in latest if k not in dirty and now - dt.datetime.fromisoformat(latest[k]["start"]).timestamp() > 1800]:
            latest.pop(pid, None)
        if now - last_clean > 3600: last_clean = now; cleanup()
    except Exception as e:
        log("loop error %s" % type(e).__name__)
    time.sleep(2)


# camocr backfill: re-OCR missing truck fields after a fused pass closes (append-only corrections, source=backfill)
import os, sys, json, re, time, argparse, collections, datetime as dt, traceback, warnings
warnings.filterwarnings("ignore")
os.environ.setdefault("OMP_NUM_THREADS", "4"); os.environ["CUDA_VISIBLE_DEVICES"] = ""
HOME = os.environ.get("CAMOCR_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))); MC = os.path.join(HOME, "multicam"); CODE = os.path.join(HOME, "code")
sys.path.insert(0, CODE)
import cv2, numpy as np
cv2.setNumThreads(2)
def _limit_cpu(ncores=4):
    """Low priority and pinned to the last ncores logical CPUs (max ~ncores/32 of the box); live workers keep the rest."""
    try:
        import ctypes; k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = ctypes.c_void_p; k.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        k.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]; h = k.GetCurrentProcess()
        k.SetPriorityClass(h, 0x00000040)                       # IDLE_PRIORITY_CLASS: live workers always win
        n = os.cpu_count() or 8; mask = 0
        for i in range(n - ncores, n): mask |= 1 << i
        if not k.SetProcessAffinityMask(h, mask): print("affinity failed", k.GetLastError(), flush=True)
    except Exception as e: print("cpu limit failed", e, flush=True)
_limit_cpu(int(os.environ.get("BACKFILL_CORES", "4")))
try:
    import torch; torch.set_num_threads(2)
except Exception: pass
_limit_cpu(int(os.environ.get("BACKFILL_CORES", "4")))   # again after torch/OpenMP import, which resets the process affinity in the python child
PLATE_LIKE = r"[A-Z]{3}\d{3}|[A-Z]{4}\d{3}|[A-Z]{3}\d{4}|[A-Z]{2}\d{5}|[A-Z]\d{5}"
CAMS = {c["ip"]: c for c in json.load(open(os.path.join(MC, "cams.json")))["cams"]}
ROLE = {ip: c["role"] for ip, c in CAMS.items()}
OWN = {"unit_number": ["192.0.2.8", "192.0.2.5", "192.0.2.10"],
       "trailer_number": ["192.0.2.66", "192.0.2.4", "192.0.2.5"],
       "trailer_plate": ["192.0.2.66", "192.0.2.4"],
       "plate": ["192.0.2.118", "192.0.2.131", "192.0.2.8", "192.0.2.10"]}
# Laredo 01 (Dec 17): entry .116 front/unit, .199 front LPR, .12 rear; exit .231 front, .124 side/unit, .140 rear/corner
OWN["unit_number"] += ["198.51.100.116", "198.51.100.124", "198.51.100.199", "198.51.100.231"]
OWN["trailer_number"] += ["198.51.100.12", "198.51.100.140", "198.51.100.124"]
OWN["trailer_plate"] += ["198.51.100.12", "198.51.100.140"]
OWN["plate"] += ["198.51.100.199", "198.51.100.231", "198.51.100.116"]
# QRO (Dec 18): entry L2 .69 front LPR, .103 unit, .109 back LPR; exit L1 .66 front LPR, .100 unit, .107 back LPR
OWN["unit_number"] += ["203.0.113.103", "203.0.113.100", "203.0.113.69", "203.0.113.66"]
OWN["trailer_number"] += ["203.0.113.109", "203.0.113.107", "203.0.113.100"]
OWN["trailer_plate"] += ["203.0.113.109", "203.0.113.107"]
OWN["plate"] += ["203.0.113.69", "203.0.113.66", "203.0.113.103"]
# NLD (Dec 18): entry L1 .62 front LPR, .113 unit, .72 back LPR; exit L1 .63 front LPR, .128 unit, .117 rear LPR
OWN["unit_number"] += ["203.0.113.133", "203.0.113.128", "203.0.113.62", "203.0.113.63"]
OWN["trailer_number"] += ["203.0.113.119", "203.0.113.117", "203.0.113.128"]
OWN["trailer_plate"] += ["203.0.113.119", "203.0.113.117"]
OWN["plate"] += ["203.0.113.62", "203.0.113.63", "203.0.113.133"]
NEED = {"hooked": ["plate", "unit_number", "trailer_number", "trailer_plate"], "bobtail": ["plate", "unit_number"], "unknown": ["plate", "unit_number"]}
UNIT_PATS = [r"\d{3,4}[A-Z]\d{2,3}", r"[A-Z]{1,3}\d{2,4}[A-Z]\d{2}", r"[A-Z]{1,4}\d{2,5}", r"\d{3,6}[A-Z]{0,3}", r"[A-Z]{2,4}\d{3,4}"]
TRAILER_STYLE = r"\d{3,7}(?:TP|MH|VL|ME|NH|TH|CH|TL|TR|XL|[A-Z])"
TRAILER_PATS = [TRAILER_STYLE, r"\d{4,7}", r"[A-Z]{1,4}\d{3,6}[A-Z]?"]
BOGUS = {"1680", "1500", "2024", "2025", "2026", "2027"}
def norm(s): return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())
def lev(a, b):
    if a == b: return 0
    p = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        c = [i]
        for j, cb in enumerate(b, 1): c.append(min(p[j] + 1, c[j - 1] + 1, p[j - 1] + (ca != cb)))
        p = c
    return p[-1]
def plate_ok(t): return bool((5 <= len(t) <= 8 and re.search(r"\d", t) and re.search(r"[A-Z]", t)) or re.fullmatch(r"\d{6,7}", t))
def clockish(t):
    m = re.fullmatch(r"(\d{2})(\d{2})(\d{2})", t)
    return bool(m and int(m.group(1)) < 24 and int(m.group(2)) < 60 and int(m.group(3)) < 60)
def field_ok(f, t, plates, unit=None):
    if not t or t in BOGUS: return False
    if f in ("plate", "trailer_plate"): return plate_ok(t)
    if clockish(t) or re.fullmatch(r"20\d{6}", t): return False
    if any(q and len(t) >= 3 and (t in q or q in t) for q in plates): return False
    if f == "unit_number":
        if re.fullmatch(PLATE_LIKE, t) and not t.startswith("MW"): return False     # plate-format text is a plate, not a unit
        return len(t) >= 3 and any(re.fullmatch(p, t) for p in UNIT_PATS) and not re.fullmatch(r"\d{7,}", t)
    if f == "trailer_number":
        if unit and (t == unit or (len(unit) >= 4 and unit in t)): return False
        if t.startswith("MW") or re.fullmatch(r"[A-Z]{2,4}\d{3,4}", t) and not re.fullmatch(r"[A-Z]{1,4}\d{5,6}[A-Z]?", t): return False   # cab unit (Midway MW####), not a trailer
        return len(t) >= 4 and any(re.fullmatch(p, t) for p in TRAILER_PATS)
    return False

# ---------------- OCR engines (CPU, loaded lazily) ----------------
_E = {}
def engines():
    if _E: return _E
    import recog
    from rapidocr_onnxruntime import RapidOCR
    md = os.path.join(MC, "backfill_models")
    base = dict(recog.DEFAULT_CONFIG); base.update(json.load(open(os.path.join(MC, "conf", "engine_%s.json" % next((c["ip"] for c in json.load(open(os.path.join(MC, "cams.json")))["cams"] if c.get("active", True)), "192.0.2.8").replace(".", "_")))))
    base["onnx_providers"] = ["CPUExecutionProvider"]; base["plate_polygon"] = [[0, 0], [1, 0], [1, 1], [0, 1]]; base["vehicle_device"] = "cpu"
    base["vehicle_model"] = os.path.join(HOME, "models", "yolo11s.pt"); base["plate_det_conf"] = 0.25
    _E["plate"] = recog.PlateEngine(base)
    _E["veh"] = recog.VehicleDetector(base)
    _E["txt1"] = RapidOCR(det_limit_side_len=1280, intra_op_num_threads=4, inter_op_num_threads=1)
    try: _E["txt2"] = RapidOCR(det_limit_side_len=1600, rec_model_path=os.path.join(md, "ch_PP-OCRv4_rec_server_infer.onnx"), intra_op_num_threads=4, inter_op_num_threads=1)
    except Exception as e: print("second text model unavailable", repr(e)[:150], flush=True); _E["txt2"] = None
    return _E
def mask(img, ip):
    h, w = img.shape[:2]; img = img.copy()
    for x0, y0, x1, y1 in [[0, 0, 0.24, 0.055]] + list(CAMS[ip].get("static_text_boxes") or []):
        img[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)] = 0
    return img
def frames_of(ip, eid, nmax):
    d = os.path.join(MC, "cams", ip, "frames", eid)
    if not os.path.isdir(d): return []
    fs = sorted(x for x in os.listdir(d) if x.lower().endswith(".jpg"))
    sc = []
    for x in fs:
        im = cv2.imread(os.path.join(d, x))
        if im is None: continue
        g = cv2.cvtColor(cv2.resize(im, (640, 360)), cv2.COLOR_BGR2GRAY); sc.append((cv2.Laplacian(g, cv2.CV_64F).var(), x))
    if len(sc) > nmax:
        step = len(sc) / float(nmax); idx = [int(i * step + step / 2) for i in range(nmax)]
        keep = set(max(sc[max(0, i - 1):i + 2])[1] for i in idx)
    else: keep = set(x for _, x in sc)
    return [os.path.join(d, x) for x in fs if x in keep]
def main_box(img):
    vs = [v for v in engines()["veh"].detect(img) if v["cls"] in ("truck", "bus", "car")]
    if not vs: return None
    v = max(vs, key=lambda v: (v["box"][2] - v["box"][0]) * (v["box"][3] - v["box"][1]))
    return v["box"]
def text_reads(img, ip, box):
    """Tokens (text, conf, px box, engine) from an upscaled vehicle crop, read by two OCR models; adjacent tokens on a line joined."""
    h, w = img.shape[:2]; img = mask(img, ip)
    x0, y0, x1, y1 = box if box else (0, 0, 1, 1)
    X0, Y0, X1, Y1 = int(max(0, x0 - 0.02) * w), int(max(0, y0 - 0.02) * h), int(min(1, x1 + 0.02) * w), int(min(1, y1 + 0.02) * h)
    crop = img[Y0:Y1, X0:X1]
    if crop.size == 0: return []
    s = min(2.0, 1800.0 / max(crop.shape[:2]))
    big = cv2.resize(crop, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC) if s > 1.05 else crop
    out = []
    for name in ("txt1", "txt2"):
        eng = engines().get(name)
        if eng is None: continue
        if name == "txt2" and not any(len(t) >= 3 and re.search(r"\d", t) for t, _, _, _ in out): continue   # second (slow) model only where the first saw an id-like text
        try: res, _ = eng(big)
        except Exception: continue
        toks = []
        for b, t, c in (res or []):
            xs = [p[0] for p in b]; ys = [p[1] for p in b]
            toks.append((t, float(c), [X0 + min(xs) / s, Y0 + min(ys) / s, X0 + max(xs) / s, Y0 + max(ys) / s]))
        for t, c, b in toks: out.append((norm(t), c, b, name))
        for (ta, ca, ba), (tb, cb, bb) in [(a, b) for a in toks for b in toks if a is not b]:
            hh = max(ba[3] - ba[1], bb[3] - bb[1])
            if abs(ba[1] - bb[1]) < 0.4 * hh and 0 <= bb[0] - ba[2] < 1.2 * hh and len(norm(ta + tb)) <= 9:
                out.append((norm(ta + tb), min(ca, cb) * 0.9, [ba[0], min(ba[1], bb[1]), bb[2], max(ba[3], bb[3])], name + "+join"))
    return out
def plate_reads(img, box):
    h, w = img.shape[:2]; pe = engines()["plate"]; out = []
    for p in pe.read(img):
        out.append((p["text"], float(p["conf"]), list(p.get("box") or []), "plate-full"))
    if box:
        X0, Y0, X1, Y1 = int(box[0] * w), int(box[1] * h), int(box[2] * w), int(box[3] * h)
        crop = img[Y0:Y1, X0:X1]
        if crop.size and max(crop.shape[:2]) < 1000:
            s = 2.0; big = cv2.resize(crop, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
            for p in pe.read(big):
                b = list(p.get("box") or [0, 0, 0, 0]); bb = [X0 + b[0] / s, Y0 + b[1] / s, X0 + (b[0] + b[2]) / s, Y0 + (b[1] + b[3]) / s] if len(b) == 4 else []
                out.append((p["text"], float(p["conf"]), bb, "plate-2x"))
    return out
def backfill_field(f, members, plates, unit, nframes):
    """Re-OCR saved frames of the owning cameras; returns best {value, conf, ip, eid, frame, box, reads} or a reason."""
    cand = collections.defaultdict(lambda: {"c": 0.0, "frames": set(), "eng": set(), "best": None, "n": 0}); looked = 0
    t_end = time.time() + float(os.environ.get("BACKFILL_FIELD_S", "150"))
    for ip, eid in members:
        for fp in frames_of(ip, eid, nframes):
            if time.time() > t_end: break
            img = cv2.imread(fp)
            if img is None: continue
            looked += 1; box = main_box(img)
            reads = plate_reads(img, box) if f in ("plate", "trailer_plate") else text_reads(img, ip, box)
            seen = set()
            for t, c, b, en in reads:
                if c < 0.3 or not field_ok(f, t, plates, unit): continue
                if f == "unit_number" and ROLE[ip] in ("front", "side") and re.fullmatch(TRAILER_STYLE, t) and not re.fullmatch(r"\d{3,4}[A-Z]\d{2,3}", t): continue
                key = next((k for k in cand if lev(k, t) <= (1 if len(t) >= 5 else 0) and len(k) == len(t)), t)
                o = cand[key]
                if (key, fp, en) in seen: continue
                seen.add((key, fp, en)); o["c"] += c; o["n"] += 1; o["frames"].add(fp); o["eng"].add(en.split("+")[0])
                if not o["best"] or c > o["best"][1]: o["best"] = (t, c, b, fp, ip, eid, en)
    if not looked: return {"reason": "no saved frames on the owning camera"}
    if not cand: return {"reason": "no read matching the %s pattern in %d frames" % (f, looked)}
    tot = sum(o["c"] for o in cand.values())
    k, o = max(cand.items(), key=lambda kv: kv[1]["c"])
    share = o["c"] / tot; mean = o["c"] / max(1, o["n"])
    support = len(o["frames"]); two = len(o["eng"]) >= 2 or f in ("plate", "trailer_plate")
    conf = round(mean * share * min(1.0, 0.5 + 0.25 * support) * (1.0 if two else 0.85), 2)
    t, c, b, fp, ip, eid, en = o["best"]
    res = {"value": t, "conf": conf, "ip": ip, "eid": eid, "frame": fp, "box": [int(v) for v in b] if b else None, "engine": en,
           "support_frames": support, "frames_looked": looked, "alt": {kk: round(oo["c"], 2) for kk, oo in cand.items() if kk != k} or None}
    if conf < 0.5 or support < 2 and not (support == 1 and looked <= 3 and c >= 0.9):
        res["reason"] = "best read %s below the bar (conf %.2f, %d frames)" % (t, conf, support)
    return res

# ---------------- fused passes / camera records ----------------
def F(r, k): return ((r.get("fields") or {}).get(k) or {}).get("value")
def klass(r):
    if F(r, "vehicle_type") != "truck": return None
    b = F(r, "bobtail")
    if b in ("yes", "likely"): return "bobtail"
    if b == "no" or F(r, "trailer_number") or F(r, "trailer_plate"): return "hooked"
    if any(ROLE.get(m[0]) in ("rear", "overview") for m in r.get("members") or []): return "hooked"
    return "unknown"
def cam_record(ip, eid):
    p = os.path.join(MC, "cams", ip, "events.jsonl"); last = None
    if not os.path.exists(p): return None
    sz = os.path.getsize(p)
    with open(p, "rb") as fh:
        fh.seek(max(0, sz - 30_000_000)); data = fh.read()
    key = ('"event": "%s"' % eid).encode()
    for line in data.splitlines():
        if key not in line and eid.encode() not in line: continue
        try: r = json.loads(line)
        except Exception: continue
        if r.get("event") == eid: last = r
    return last
VKEY = {"plate": "plate", "unit_number": "unit_number", "trailer_number": "trailer_number", "trailer_plate": "plate"}
def correction(ip, eid, f, res):
    orig = cam_record(ip, eid)
    if not orig: return None, "camera record not found"
    if orig.get("status") not in ("final",): return None, "camera record not final (%s)" % orig.get("status")
    v = dict(orig.get("vehicle") or {}); k = VKEY[f]
    if v.get(k) and f != "trailer_number": return None, "camera already has %s=%s (fuse rejected it)" % (k, v.get(k))
    v[k] = res["value"]; v[k + "_conf"] = res["conf"]; v[k + "_src"] = ["backfill"]
    rec = {kk: orig[kk] for kk in ("event", "start", "engine", "camera", "site", "latency", "snapshot", "annotated") if kk in orig}
    rec.update({"status": "final", "vehicle": v, "source": "backfill", "corrects": eid,
                "backfill": {"field": f, "value": res["value"], "conf": res["conf"], "evidence_frame": res["frame"], "evidence_box": res["box"],
                             "engine": res["engine"], "support_frames": res["support_frames"], "frames_looked": res["frames_looked"], "alt": res["alt"]},
                "written": dt.datetime.now().isoformat(timespec="seconds")})
    return rec, None
def process(r, nframes):
    k = klass(r)
    if not k: return None
    plates = [norm(F(r, "plate")), norm(F(r, "trailer_plate"))]
    for evs in (r.get("per_cam") or {}).values():
        for x in evs.values():
            if isinstance(x, dict) and x.get("plate"): plates.append(norm(x["plate"]))
    miss = [f for f in NEED[k] if not F(r, f)]
    out = {"pass": r["pass"], "class": k, "lane": r.get("lane"), "start": r.get("start"), "missing": miss, "results": {}}
    for f in miss:
        mem = [tuple(m) for m in r.get("members") or [] if m[0] in OWN[f]]
        if f == "trailer_number": mem = [m for m in mem if ROLE[m[0]] in ("rear", "overview")] + [m for m in mem if ROLE[m[0]] == "side"]
        if not mem: out["results"][f] = {"reason": "owning camera (%s) has no track in this pass" % "/".join(x.split(".")[-1] for x in OWN[f])}; continue
        pl = [q for q in plates if q] if f in ("unit_number", "trailer_number") else []
        try: res = backfill_field(f, mem, pl, norm(F(r, "unit_number")), nframes)
        except Exception as e: res = {"reason": "error " + repr(e)[:120]}
        if f == "trailer_plate" and res.get("value") and F(r, "plate") and lev(res["value"], norm(F(r, "plate"))) <= 1:
            res["reason"] = "read %s equals the truck plate (bobtail tractor plate)" % res["value"]
        if f == "plate" and res.get("value") and F(r, "trailer_plate") and lev(res["value"], norm(F(r, "trailer_plate"))) <= 1:
            res["reason"] = "read %s equals the trailer plate" % res["value"]
        out["results"][f] = res
    return out

def load_passes(path, offset=0, last=None):
    last = last if last is not None else {}
    with open(path, "rb") as fh:
        fh.seek(offset); data = fh.read(); cut = data.rfind(b"\n") + 1
    for line in data[:cut].splitlines():
        try: r = json.loads(line)
        except Exception: continue
        if r.get("pass"): last[r["pass"]] = r
    return last, offset + cut
def ts(s):
    try: return dt.datetime.fromisoformat(s).timestamp()
    except Exception: return 0
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true"); ap.add_argument("--day", default=time.strftime("%Y%m%d"))
    ap.add_argument("--passes", default=""); ap.add_argument("--out", default=os.path.join(MC, "backfill"))
    ap.add_argument("--frames", type=int, default=12); ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--settle", type=float, default=90); ap.add_argument("--max-age", type=float, default=780)
    a = ap.parse_args(); os.makedirs(a.out, exist_ok=True)
    LOG = open(os.path.join(a.out, "backfill.log"), "a", buffering=1)
    def log(*x): s = time.strftime("%H:%M:%S") + " " + " ".join(str(y) for y in x); print(s, flush=True); LOG.write(s + "\n")
    EV = os.path.join(MC, "events.jsonl")
    if a.dry:
        last, _ = load_passes(EV)
        want = set(a.passes.split(",")) if a.passes else None
        todo = [r for p, r in sorted(last.items()) if p.startswith(a.day) and r.get("status") != "merged" and (not want or p in want) and klass(r)]
        todo = [r for r in todo if any(not F(r, f) for f in NEED[klass(r)])]
        if a.limit: todo = todo[-a.limit:]
        log("dry run", len(todo), "incomplete trucks")
        with open(os.path.join(a.out, "dry_results.jsonl"), "a") as o, open(os.path.join(a.out, "dry_corrections.jsonl"), "a") as oc:
            for r in todo:
                t0 = time.time(); res = process(r, a.frames)
                if not res: continue
                for f, x in res["results"].items():
                    if x.get("value") and not x.get("reason"):
                        rec, why = correction(x["ip"], x["eid"], f, x)
                        if rec: oc.write(json.dumps(rec) + "\n")
                        else: x["reason"] = why
                res["secs"] = round(time.time() - t0, 1); o.write(json.dumps(res, default=str) + "\n")
                log(res["pass"], res["class"], {f: (x.get("value"), x.get("conf"), x.get("reason")) for f, x in res["results"].items()}, "%.0fs" % res["secs"])
        log("dry DONE"); return
    # live: follow fused finals; act once a truck pass has been final for settle s and is young enough that fuse still holds it in memory
    STATE = os.path.join(a.out, "state.json")
    try: done = set(json.load(open(STATE)))
    except Exception: done = set()
    last, off = load_passes(EV, max(0, os.path.getsize(EV) - 20_000_000)); seen_final = {}
    log("live start; passes in memory", len(last))
    while True:
        try:
            _limit_cpu(int(os.environ.get("BACKFILL_CORES", "4")))   # re-pin: ONNX Runtime / torch init reset the affinity of the python child
            last, off = load_passes(EV, off, last); now = time.time()
            for p, r in list(last.items()):
                if r.get("status") == "final" and p not in seen_final: seen_final[p] = ts(r.get("written") or "") or now
            for p in sorted(seen_final):
                if p in done: continue
                r = last.get(p); age = now - seen_final[p]
                if not r or age < a.settle: continue
                done.add(p)
                if r.get("status") == "merged" or not klass(r): continue
                if now - ts(r.get("start") or "") > a.max_age + 600 or age > a.max_age:
                    continue
                if not any(not F(r, f) for f in NEED[klass(r)]): log(p, klass(r), "complete"); continue
                t0 = time.time(); res = process(r, a.frames); wrote = []
                for f, x in res["results"].items():
                    if not x.get("value") or x.get("reason"): continue
                    if time.time() - seen_final[p] > a.max_age: x["reason"] = "too late for fuse (pass left memory)"; continue
                    rec, why = correction(x["ip"], x["eid"], f, x)
                    if not rec: x["reason"] = why; continue
                    line = (json.dumps(rec) + "\n").encode()
                    fd = os.open(os.path.join(MC, "cams", x["ip"], "events.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_BINARY)
                    try: os.write(fd, line)
                    finally: os.close(fd)
                    wrote.append(f)
                if any(str(x.get("reason") or "").startswith("camera record not final") for x in res["results"].values()) and not wrote and age < a.max_age - 120:
                    done.discard(p); seen_final[p] += 60      # the owning camera's slow final is still coming: retry in a minute
                res["wrote"] = wrote; res["secs"] = round(time.time() - t0, 1)
                with open(os.path.join(a.out, "results.jsonl"), "a") as o: o.write(json.dumps(res, default=str) + "\n")
                log(p, res["class"], "wrote", wrote, {f: (x.get("value"), x.get("conf"), x.get("reason")) for f, x in res["results"].items()}, "%.0fs" % res["secs"])
                json.dump(sorted(done)[-5000:], open(STATE, "w"))
        except Exception:
            log("loop error", traceback.format_exc()[-500:])
        time.sleep(5)
if __name__ == "__main__":
    main()


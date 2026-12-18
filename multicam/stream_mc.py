#!/usr/bin/env python3
"""camocr v4 - continuous-stream vehicle reader. Portable: macOS (test box) and Windows / Linux + NVIDIA (production).

Pipeline
  low-res substream (e.g. 640x360 @10 fps, always on) -> every frame: MOG2 motion in the lane + YOLO vehicle boxes -> IoU tracks
  hi-res main stream (3840x2160, kept connected = "warm", newest frame only, no backlog)
      while a vehicle track is active: plate detector on each tracked vehicle's box (4K pixels) + plate OCR (2 models)
      -> plate reads attributed to the track and VOTED across every processed frame
  fast path : plate + vehicle class emitted as soon as reads agree (target ~1 s after the plate is first readable), re-emitted
              as more frames agree (status "provisional")
  slow path : when the track ends, its sampled 4K frames go to a persistent on-disk queue -> recog.finalise
              (VLM + text-OCR verification of unit / trailer / DOT / company) -> status "final"
Credentials: env CAM_USER / CAM_PASS, else the OS keyring (Windows Credential Manager / macOS Keychain via 'keyring'),
else the macOS 'security' CLI. Never logged. Text OCR backend is swappable (config "text_ocr": apple | paddle | easyocr).
usage: stream.py [--out DIR] [--hwaccel auto|cuda|videotoolbox|none] [--replay FRAMES_DIR] [--runtime S]
"""
import re, argparse, collections, datetime as dt, json, os, platform, queue, shutil, subprocess, sys, threading, time, urllib.parse
import numpy as np, cv2
# multicam copy of code/stream.py: only change = optional CAMOCR_RTSP_TEMPLATE (non-Axis cameras)
HOME = os.environ.get("CAMOCR_HOME") or os.path.expanduser("~/camocr")
sys.path.insert(0, os.path.join(HOME, os.environ.get("CAMOCR_CODE", "code")))
import recog

def car_like_cls(t):
    return (t or "").lower() in ("car", "suv", "sedan", "pickup", "van", "motorcycle", "minivan")
def secret(kind, host):
    v = os.environ.get("CAM_" + kind.upper())
    if v: return v
    svc = "cam-%s-%s" % (host, "user" if kind == "user" else "pass")
    try:
        import keyring
        v = keyring.get_password(svc, "camocr")
        if v: return v
    except Exception: pass
    if platform.system() == "Darwin":
        r = subprocess.run(["security", "find-generic-password", "-a", "camocr", "-s", svc, "-w"], capture_output=True, text=True)
        if r.returncode == 0: return r.stdout.rstrip("\n")
    sys.exit("stream: credential %s not found (set CAM_%s or store it with keyring)" % (svc, kind.upper()))

class Reader(threading.Thread):
    """ffmpeg -> raw BGR frames; only the newest frame is kept (no queue = no latency build-up). Auto-reconnects."""
    def __init__(self, name, url, w, h, hwaccel, log, mask):
        super().__init__(daemon=True); self.name_, self.url, self.w, self.h, self.hw, self.log, self.mask = name, url, w, h, hwaccel, log, mask
        self.cond = threading.Condition(); self.frame = None; self.seq = 0; self.t = 0.0; self.stop = False; self.fps = 0.0; self.p = None
    def run(self):
        ff = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"; n = self.w * self.h * 3
        while not self.stop:
            cmd = [ff, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-fflags", "nobuffer", "-flags", "low_delay"]
            if self.hw and self.hw != "none": cmd += ["-hwaccel", self.hw]
            cmd += ["-i", self.url, "-an", "-vf", "scale=%d:%d" % (self.w, self.h), "-pix_fmt", "bgr24", "-f", "rawvideo", "-"]
            self.p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
            self.t_spawn = time.time()
            threading.Thread(target=lambda p=self.p: [self.log("%s ffmpeg: %s" % (self.name_, self.mask(l.decode(errors="replace").strip()))) for l in p.stderr], daemon=True).start()
            cnt, t0 = 0, time.time()
            while not self.stop:
                buf = bytearray(n); mv = memoryview(buf); got = 0
                while got < n:
                    k = self.p.stdout.readinto(mv[got:])
                    if not k: break
                    got += k
                if got < n: break
                f = np.frombuffer(buf, np.uint8).reshape(self.h, self.w, 3)
                with self.cond:
                    self.frame, self.t = f, time.time(); self.seq += 1; self.cond.notify_all()
                cnt += 1
                if time.time() - t0 >= 5: self.fps = cnt / (time.time() - t0); cnt, t0 = 0, time.time()
            try: self.p.kill()
            except Exception: pass
            if not self.stop: self.log("%s stream dropped - reconnecting" % self.name_); time.sleep(2)
    def get(self, after, timeout=1.0):
        with self.cond:
            if self.seq <= after: self.cond.wait(timeout)
            return self.seq, self.t, self.frame

class ReplayReader:
    """Feeds a saved pass (debug/<event>/NNN.jpg at ~1 fps) as both streams, for offline tests of tracking / voting / emit."""
    def __init__(self, d, w, h, fps=1.0):
        import glob
        self.fs = sorted(glob.glob(os.path.join(d, "*.jpg"))); self.i = -1; self.w, self.h = w, h; self.fps = fps; self.cache = None; self.seq = 0; self.t = 0
    def next(self):
        self.i += 1
        if self.i >= len(self.fs): return None
        img = cv2.imread(self.fs[self.i]); self.seq += 1; self.t = time.time(); return img

class Track:
    def __init__(self, tid, box, t, cls):
        self.id, self.box, self.t0, self.t_last = tid, box, t, t
        self.cls = collections.Counter([cls]); self.boxes = [(t, box)]; self.votes = collections.defaultdict(float); self.nread = collections.Counter()
        self.best = None; self.best_w = -1.0; self.snap_plate = None; self.big = None; self.big_a = -1.0; self.reads = []; self.frames = []; self.last_sample = 0; self.emitted = None; self.emit_n = 0; self.first_read_t = None; self.moving = 0
        self.id_items = []; self.id_last = -1e9; self.id_k = 0; self.id_fields = {}; self.id_lat = {}
    def leader(self):
        if not self.votes: return None, 0.0, 0
        p = max(self.votes, key=self.votes.get); return p, self.votes[p], self.nread[p]

class Service:
    def __init__(self, a):
        self.a = a; self.cfg = recog.load_config(); self.cfg.update(json.load(open(a.config)) if a.config else {}); self.cfg = recog.apply_site(self.cfg)
        if not a.host: a.host = self.cfg.get("camera_host") or ""
        if a.replay: self.cfg["dataset_dir"] = os.path.join(a.out, "dataset")      # replays never write into the live dataset
        self.site = recog.site_name(self.cfg) or "default"; self.t_learn = 0.0; self.t_track_end = time.time()
        self.R = recog.Recogniser(self.cfg); self.out = a.out; os.makedirs(os.path.join(self.out, "events"), exist_ok=True)
        self.writer = recog.EventWriter(self.out, self.cfg.get("dedupe_secs", 300)); self.qdir = os.path.join(self.out, "queue"); os.makedirs(self.qdir, exist_ok=True)
        self.lane = self.cfg.get("watch_polygon") or self.cfg["motion_polygon"]; self.tracks = []; self.next_id = 1; self.stop = False; self.timing = collections.defaultdict(list)
        self.mog = cv2.createBackgroundSubtractorMOG2(history=300, varThreshold=25, detectShadows=False)
        self.lw, self.lh = [int(v) for v in a.low_res.split("x")]; self.hw_, self.hh = [int(v) for v in a.hi_res.split("x")]
        self.lane_m = recog.poly_mask(self.lane, self.lw, self.lh); tb = self.cfg["trailer_box"]
        self.trl_m = np.zeros((self.lh, self.lw), bool); self.trl_m[int(tb[1] * self.lh):int(tb[3] * self.lh), int(tb[0] * self.lw):int(tb[2] * self.lw)] = True
        self.jobs = queue.Queue(); self.user = self.pw = None; self.ended = []
        self.id_slots = {}; self.id_lock = threading.Lock(); self.id_ev = threading.Event()
        if not a.replay: threading.Thread(target=self.id_worker, daemon=True).start()
        lc = dict(self.cfg); lc["vehicle_imgsz"] = a.low_imgsz; self.veh_low = recog.VehicleDetector(lc)
        import stacked as _st; self.stk = _st; self.stk_lock = threading.Lock(); self.stk_ocr = None
        if self.cfg.get("stacked_trailer", True):
            try: c_ = dict(self.cfg); c_["text_ocr"] = self.cfg.get("stacked_ocr", "rapid"); self.stk_ocr = recog.make_text_ocr(c_)
            except Exception as e: self.log("stacked trailer reader unavailable: %s" % type(e).__name__)
        for _ in range(a.slow_workers): threading.Thread(target=self.slow_worker, daemon=True).start()
        for f in sorted(os.listdir(self.qdir)):
            if f.endswith(".json"): self.jobs.put(f[:-5])
    def log(self, *m):
        s = " ".join(str(x) for x in m)
        for sec in (self.user, self.pw):
            if sec: s = s.replace(sec, "***").replace(urllib.parse.quote(sec, safe=""), "***")
        line = dt.datetime.now().strftime("%H:%M:%S.%f")[:-3] + " " + s
        print(line, flush=True)
    def tm(self, k, t0): self.timing[k].append((time.perf_counter() - t0) * 1000)
    # ---------------------------------------------------------------- per low-res frame: motion + vehicles + tracking
    def low_frame(self, img_low, t, lr=None):
        t0 = time.perf_counter()
        fg = self.mog.apply(img_low, learningRate=(0.002 if self.tracks else 0.01) if lr is None else lr) > 0
        motion = float(fg[self.lane_m].mean()); trl = float(fg[self.trl_m].mean()); self.tm("motion_lowres", t0)
        dets = []
        if motion >= self.a.motion_thr or self.tracks:
            t0 = time.perf_counter(); dets = self.veh_low.detect(img_low); self.tm("yolo_lowres", t0)
        live = []
        for d in dets:
            b = d["box"]; cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            if (b[2] - b[0]) * (b[3] - b[1]) < 0.006 or not recog.in_poly(self.lane, cx, min(0.999, b[3] - 0.01)) and not recog.in_poly(self.lane, cx, cy): continue
            reg = fg[int(b[1] * self.lh):max(int(b[1] * self.lh) + 1, int(b[3] * self.lh)), int(b[0] * self.lw):max(int(b[0] * self.lw) + 1, int(b[2] * self.lw))]
            d["active"] = float(reg.mean()) if reg.size else 0.0; live.append(d)
        used = set()
        for tr in sorted(self.tracks, key=lambda x: -x.t_last):
            best, bi = 0.15, None
            for i, d in enumerate(live):
                if i in used: continue
                o = recog.iou(tr.box, d["box"])
                if o > best: best, bi = o, i
            if bi is not None:
                d = live[bi]; used.add(bi); tr.box = d["box"]; tr.t_last = t; tr.cls[d["cls"]] += 1; tr.boxes.append((t, d["box"]))
                if d["active"] >= 0.25: tr.moving += 1
        for i, d in enumerate(live):
            if i not in used and d["active"] >= 0.25:          # new tracks only from moving vehicles (parked cars never start one)
                self.tracks.append(Track(self.next_id, d["box"], t, d["cls"])); self.next_id += 1
        self.motion, self.trl_motion = motion, trl
        for tr in [x for x in self.tracks if t - x.t_last > self.a.track_timeout]:
            self.tracks.remove(tr); self.ended.append((t, tr))
        self.flush_ended(t)
    # ---------------------------------------------------------------- per hi-res frame: plates on tracked vehicles
    def hi_frame(self, img, t, jpeg_needed=True):
        act = [tr for tr in self.tracks if tr.moving >= 1 and t - tr.t_last < 1.0]
        if not act: return
        h, w = img.shape[:2]; regions = []
        for tr in act:
            b = tr.box; pw, ph = (b[2] - b[0]) * 0.08, (b[3] - b[1]) * 0.08
            regions.append((max(0, (b[0] - pw) * w), max(0, (b[1] + (b[3] - b[1]) * 0.3) * h), min(w, (b[2] + pw) * w), min(h, (b[3] + ph) * h)))
        full = self.cfg.get("plate_full_frame", False)                 # server: detect on the whole frame (+tiles) - regions tighten the box and can drop an edge character
        t0 = time.perf_counter(); plates = self.R.plates.read(img, regions=None if full else regions); self.tm("plates_det+ocr_hires", t0)
        for p in plates:
            x, y, bw, bh = p["box"]; cx, cy = (x + bw / 2) / w, (y + bh / 2) / h
            own = [tr for tr in act if recog.inside_box(tr.box, cx, cy, 0.05)]
            if not own: continue
            tr = min(own, key=lambda q: (q.box[2] - q.box[0]) * (q.box[3] - q.box[1]))
            if not any(c.isdigit() for c in p["text"]) or len(p["text"]) < self.cfg.get("plate_min_len", 4) or recog.norm(p["text"]) in set(recog.norm(x) for x in self.cfg.get("placeholder_plates", [])): continue
            wgt = p["conf"] * (0.6 + 0.4 * min(1.0, p["height_px"] / 40.0))
            key = next((k for k in tr.votes if recog.lev(k, p["text"]) <= 1 and len(k) == len(p["text"])), p["text"])
            tr.votes[key] += wgt; tr.nread[key] += 1; tr.reads.append((t, p["text"], round(p["conf"], 3), p["height_px"]))
            try:                                   # 4-field cleanup: plate boxes of this track (normalised), to reject text read on the plate
                _pb = getattr(tr, "plate_boxes", None)
                if _pb is None: _pb = tr.plate_boxes = []
                _pb.append((t, x / w, y / h, (x + bw) / w, (y + bh) / h))
                if len(_pb) > 80: del _pb[:-80]
            except Exception: pass
            p["_tid"] = tr.id
            if wgt > tr.best_w:
                tr.best_w = wgt; tr.best = (img, list(tr.box), (x / w, y / h, (x + bw) / w, (y + bh) / h), p["text"], t)
            if key != p["text"] and tr.nread[p["text"]] == 0 and wgt > 0.9 * max(r[2] for r in tr.reads if recog.lev(r[1], key) <= 1): pass
            if tr.first_read_t is None: tr.first_read_t = t
        for tr in act:                                                # sample frames for the slow path (<= ~3/s, max 60)
            if t - tr.last_sample >= self.a.sample_every and len(tr.frames) < 60:
                tr.last_sample = t
                ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
                a_ = (tr.box[2] - tr.box[0]) * (tr.box[3] - tr.box[1])
                if a_ > tr.big_a and tr.box[0] > 0.005 and tr.box[2] < 0.995: tr.big_a = a_; tr.big = (img, list(tr.box), None, None, t)
                fr = {"plates": [dict({k: v for k, v in p.items() if k != "crop"}) for p in plates if p.get("_tid") == tr.id], "vehicles": [{"box": q.box, "cls": q.cls.most_common(1)[0][0], "active": 1.0} for q in act],
                      "vbox": tr.box, "ycls": tr.cls.most_common(1)[0][0], "presence": round(self.motion * 3, 3), "trailer_presence": round(self.trl_motion * 3, 3),
                      "sharp": recog.sharpness(img, self.lane), "idx": len(tr.frames) + 1, "t": t}
                tb = self.cfg["trailer_box"]; tc = cv2.cvtColor(cv2.resize(img[int(tb[1] * h):int(tb[3] * h), int(tb[0] * w):int(tb[2] * w)], None, fx=0.25, fy=0.25), cv2.COLOR_BGR2GRAY)
                fr["trailer_sharp"] = float(cv2.Laplacian(tc, cv2.CV_64F).var())
                tr.frames.append((j.tobytes(), fr))
            tr.hi_last = (img.copy(), t)
            self.maybe_emit(tr, t)
            try: self._arriving(tr, t)
            except Exception as _e: self.log("arriving failed: %s" % str(_e)[:120])
            try: self._partial_trailer(tr, t)
            except Exception as _e: self.log("partial trailer failed: %s" % str(_e)[:120])
        for tr in act:                                                # unit / DOT / company read frame by frame while in view
            if not self.id_wanted(tr) or t - tr.id_last < self.cfg.get("id_every_s", 0.3): continue
            tr.id_last = t
            if self.a.replay: self.id_step(tr, img, t)
            else:
                with self.id_lock: self.id_slots[tr.id] = (tr, img, t)
                self.id_ev.set()
        self._clip_boxes(t, act, plates, w, h)
    def _clip_boxes(self, t, act, plates, w, h):
        try:
            bx = []
            for tr in act: bx.append({"box": [round(float(v), 4) for v in tr.box], "label": ""})
            for p in plates:
                x, y, bw, bh = p["box"]
                bx.append({"box": [round(x / w, 4), round(y / h, 4), round((x + bw) / w, 4), round((y + bh) / h, 4)], "label": str(p.get("text") or ""), "plate": True})
            with open(os.path.join(self.out, "ring_boxes.jsonl"), "a") as f: f.write(json.dumps({"t": round(t, 3), "boxes": bx}) + chr(10))
        except Exception: pass
    def id_wanted(self, tr):
        c = tr.cls.most_common(1)[0][0]; b = tr.box
        return c in ("truck", "bus") or (b[2] - b[0]) * (b[3] - b[1]) > self.cfg.get("id_min_area", 0.25)
    def id_worker(self):
        while not self.stop:
            self.id_ev.wait(0.5); self.id_ev.clear()
            with self.id_lock: todo = list(self.id_slots.values()); self.id_slots.clear()
            for tr, img, t in todo:
                try: self.id_step(tr, img, t)
                except Exception as e: self.log("id_step failed: %s %s" % (type(e).__name__, str(e)[:200]))
    def id_step(self, tr, img, t):
        b = tr.box; bw = b[2] - b[0]; h, w = img.shape[:2]; tr.id_k += 1; tag = "s%d" % tr.id_k
        bh_ = b[3] - b[1]
        if tr.id_k % 3 == 0 and self.cfg.get("hood_ids", True):                # every 3rd step: the hood (unit numbers painted beside the grille)
            reg = [b[0] + 0.05 * bw, b[1] + 0.2 * bh_, b[0] + self.cfg.get("door_from", 0.35) * bw + 0.1 * bw, b[1] + 0.65 * bh_]; tag = "h%d" % tr.id_k
        else:
            reg = [b[0] + self.cfg.get("door_from", 0.35) * bw, b[1], b[2], b[3]]
        side = max((reg[2] - reg[0]) * w, (reg[3] - reg[1]) * h); sc = max(1.0, min(2.0, self.cfg.get("id_max_px", 2400) / max(1.0, side)))
        t0 = time.perf_counter(); its = self.R.vision_items(img, {"vbox": b}, reg, [b], scale=sc, tag=tag); self.tm("id_ocr_door", t0)
        for it in its: it["t"] = t
        tr.id_items += its
        p, _, _ = tr.leader(); pts = [p] + list(tr.nread)
        rec = {}; cf = dict(self.cfg); cf["_no_remember"] = True; cf["_t0"] = tr.t0
        t0 = time.perf_counter(); recog.verify_ids(rec, tr.id_items, pts, False, [], cf); self.tm("id_verify", t0)
        new = {}
        for k in ("unit_number", "dot_number", "company"):                 # trailer numbers only via the strict end-of-pass gate
            v = rec.get(k)
            if not v or tr.id_fields.get(k) == v:
                if not (k == "unit_number" and v and getattr(tr, "unit_hold_t", None) is not None and k not in tr.id_fields): continue
            if k != "company" or not any(str(x).startswith("fmcsa") for x in rec.get("company_src") or []):
                key = recog.norm(v) if k != "company" else None
                keys = (recog.unit_keys(v) if (k == "unit_number" and hasattr(recog, "unit_keys")) else {key}) if key else set()
                sup = [it for it in tr.id_items if (key and (any(kk in it["n"] for kk in keys) or recog.norm(v.split(" ")[-1]) in it["n"])) or (not key and recog.company_supported(v, [it["text"]]))]
                if len(set(it["src"] for it in sup)) < (3 if k == "unit_number" and re.fullmatch(r"\d+", recog.norm(v)) else 2): continue        # 2+ frames must agree (3+ for digits-only units)
                if k != "company" and recog.clock_like(recog.norm(v), [tr.t0, t]): continue                   # camera clock overlay
                if k == "unit_number" and recog.norm(v) in set(recog.norm(x) for x in self.cfg.get("bogus_ids", [])): continue   # known recurring misreads (site list)
                if k == "unit_number" and hasattr(recog, "plate_lookalike"):
                    _pls = [q for q in ([tr.leader()[0]] + list(tr.nread)) if q]
                    if recog.plate_lookalike(v, _pls):
                        self.log("IDSKIP %s unit_number=%s is an OCR look-alike of plate %s" % (self.eid(tr), v, _pls[:3])); continue
                    if _on_plate_box(tr, sup):
                        self.log("IDSKIP %s unit_number=%s read on the plate box" % (self.eid(tr), v)); continue
            if (k == "unit_number" and hasattr(recog, "trailer_style") and recog.trailer_style(v) and recog.cab_unit(tr.id_fields.get("unit_number") or "")
                    and CAMS_ROLE.get(os.path.basename(self.out.rstrip("\\/"))) in ("front", "side")):
                continue                                   # trailer-style 36924MH does not replace the cab unit MW7193
            if k == "unit_number" and recog.fleet_patterns(self.cfg):
                tmp = {"unit_number": v, "company": rec.get("company") or tr.id_fields.get("company"), "dot_number": rec.get("dot_number") or tr.id_fields.get("dot_number")}
                note = recog.fleet_fix_unit(tmp, self.cfg, tr.id_items)
                if note: v = tmp["unit_number"]; self.log("fleet unit %s for %s" % (note, self.eid(tr)))
                elif not recog._is_fleet(recog.norm(v), recog.fleet_patterns(self.cfg)) and \
                        (re.fullmatch(r"\d{3}[60]\d{2}", recog.norm(v)) or (len(recog.norm(v)) == 5 and recog.norm(v).isdigit())):
                    if getattr(tr, "unit_hold_t", None) is None: tr.unit_hold_t = t
                    if t - tr.unit_hold_t < self.cfg.get("fleet_hold_s", 3.0): continue      # hold a ddd6dd / ddddd form briefly: the C form may follow
            else:
                sup = [it for it in tr.id_items if recog.DOT_RE.search(it["text"].upper())]
            first = min([it["t"] for it in sup] or [t])
            new[k] = v; tr.id_fields[k] = v; tr.id_fields[k + "_src"] = ["stream-ocr"] + list(rec.get(k + "_src") or [])
            lag = (time.time() - t) if not self.a.replay else 0
            tr.id_lat[k] = {"first_visible_to_emit_s": round(t - first + lag, 2), "since_track_start_s": round(t - tr.t0 + lag, 2)}
            self.timing["id_visible_to_emit_" + k].append(tr.id_lat[k]["first_visible_to_emit_s"] * 1000)
            self.timing["id_track_start_to_emit_" + k].append(tr.id_lat[k]["since_track_start_s"] * 1000)
        if new: self.log("IDEMIT %s %s  %s" % (self.eid(tr), new, {k: tr.id_lat[k] for k in new})); self.maybe_emit(tr, t, force=True)
    def eid(self, tr):
        if self.a.eid_prefix: return self.a.eid_prefix + "T%02d" % tr.id
        return dt.datetime.fromtimestamp(tr.t0).strftime("%Y%m%d-%H%M%S") + "-T%03d" % (tr.id % 1000)
    def maybe_emit(self, tr, t, force=False):
        p, score, n = tr.leader()
        if not p and not (force and tr.id_fields): return
        strongest = max([r[2] for r in tr.reads if p and recog.lev(r[1], p) <= 1] or [0])
        ready = (n >= 2 and strongest >= 0.8) or (n >= 1 and strongest >= 0.90)   # stage 3: first confident read
        if not ready and not force: return
        if not ready: p, n = None, 0
        if not force and tr.emitted == p and n < 2 * max(1, tr.emit_n): return    # re-emit when the read count doubles or the leader changes
        if not force and p and tr.emitted is None:
            for o in self.tracks + [x for _, x in self.ended]:
                if o is not tr and o.emitted and recog.lev(o.emitted, p) <= 1 and abs(o.t_last - t) < 15: tr.dup_of = o.id; return
        tr.emitted, tr.emit_n = p, n
        eid = self.eid(tr)
        rec = {"plate": p, "plate_conf": round(min(0.99, score / max(1, sum(tr.votes.values())) * min(1, strongest / 0.8)), 2), "plate_src": ["plate-ocr x%d" % n],
               "vehicle_type": tr.cls.most_common(1)[0][0], "vehicle_type_src": ["yolo"], "plate_votes": dict(sorted(tr.nread.items(), key=lambda kv: -kv[1])[:5])}
        rec.update(tr.id_fields)
        lat = {"since_track_start_s": round(t - tr.t0, 2), "since_first_plate_read_s": round(t - (tr.first_read_t or t), 2), "emit_wall_lag_s": round(time.time() - t, 2)}
        rec["direction"] = self.direction(tr)
        held = lat["since_first_plate_read_s"] > 20.0 or lat["since_track_start_s"] > 120.0
        meta = {"latency": lat, "id_latency": tr.id_lat, "engine": "v16-stream", "direction": rec["direction"],
                "t_emit": dt.datetime.now().isoformat(timespec="milliseconds"),
                "t_first_read": dt.datetime.fromtimestamp(tr.first_read_t).isoformat(timespec="milliseconds") if tr.first_read_t else None,
                "t_first_seen": dt.datetime.fromtimestamp(getattr(tr, "t_first_seen", None) or tr.t0).isoformat(timespec="milliseconds"),
                "held": held}
        self.writer.write_status(eid, tr.t0, rec, "provisional", meta=meta)
        try: self._early_sources(tr, eid, rec, t, img_hint=None)
        except Exception as _e: self.log("early source failed %s: %s" % (eid, str(_e)[:120]))
        if tr.best is not None and (tr.emit_n <= 2 or tr.snap_plate != p):          # photo for the fast record too
            tr.snap_plate = p; img, vb, pb, ptxt, ts = tr.best; ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
            sp = os.path.join(self.out, "events", eid + "_src.jpg"); open(sp, "wb").write(j.tobytes())
            self.write_snapshot(eid, {"path": sp, "vbox": vb, "pbox": pb}, rec)
            try: os.unlink(sp)
            except Exception: pass
        self.log("EMIT %s plate=%s (%d reads agree) type=%s  %s" % (eid, p, n, rec["vehicle_type"], lat))
    # ---------------------------------------------------------------- track end -> persistent job -> slow path
    def flush_ended(self, t, force=False):
        """Ended tracks wait merge_window s: a plate-less track that overlaps a plated one in time (trailer / second box of the
        same truck) gives its frames to that vehicle instead of becoming a record of its own."""
        keep = []
        for te, tr in self.ended:
            if not force and t - te < self.a.merge_window: keep.append((te, tr)); continue
            if not tr.votes:
                partners = [o for _, o in self.ended if o is not tr and o.votes] + [o for o in self.tracks if o.votes]
                partners = [o for o in partners if self.same_vehicle(tr, o)]
                if partners:
                    o = max(partners, key=lambda q: sum(q.nread.values()))
                    for j, fr in tr.frames:
                        if len(o.frames) < 80: fr = dict(fr); fr["idx"] = len(o.frames) + 1; fr["vbox"] = None; o.frames.append((j, fr))
                    self.log("track T%03d (no plate) merged into T%03d (same vehicle: overlapping box / trailer)" % (tr.id, o.id)); continue
            self.end_track(tr)
        self.ended = keep
    def same_vehicle(self, tr, o):
        """Plate-less track tr belongs to plated track o only if their boxes overlap at the same moment (second box of one
        vehicle) or tr is a truck/trailer body following truck o within 5 s. Two cars one behind the other are NOT merged."""
        for ta, ba in tr.boxes:
            for tb_, bb in o.boxes:
                if abs(ta - tb_) <= 0.3:
                    ix = max(0, min(ba[2], bb[2]) - max(ba[0], bb[0])) * max(0, min(ba[3], bb[3]) - max(ba[1], bb[1]))
                    sm = min((ba[2] - ba[0]) * (ba[3] - ba[1]), (bb[2] - bb[0]) * (bb[3] - bb[1]))
                    if sm > 0 and ix / sm >= 0.6: return True
        c1, c2 = tr.cls.most_common(1)[0][0], o.cls.most_common(1)[0][0]
        return c1 in ("truck", "bus") and c2 in ("truck", "bus") and o.t0 <= tr.t0 <= o.t_last + 5
    def direction(self, tr):
        if len(tr.boxes) < 2: return None
        a = lambda b: (b[2] - b[0]) * (b[3] - b[1])
        n = max(1, len(tr.boxes) // 4); a0 = np.median([a(b) for _, b in tr.boxes[:n]]); a1 = np.median([a(b) for _, b in tr.boxes[-n:]])
        x0 = np.median([(b[0] + b[2]) / 2 for _, b in tr.boxes[:n]]); x1 = np.median([(b[0] + b[2]) / 2 for _, b in tr.boxes[-n:]])
        lab = self.cfg.get("direction_labels", {})
        if self.cfg.get("direction_axis") == "x":      # v8: .4 overview sees trucks cross the frame; box area changes with occlusion, x does not
            d = ("left-to-right" if x1 > x0 else "right-to-left") if abs(x1 - x0) > 0.15 else "stationary"
            return lab.get(d, d)
        if a1 > a0 * 1.3: d = "approaching"
        elif a1 < a0 / 1.3: d = "departing"
        elif abs(x1 - x0) > 0.1: d = "left-to-right" if x1 > x0 else "right-to-left"
        else: d = "stationary"
        return lab.get(d, d)
    def end_track(self, tr):
        p, score, n = tr.leader()
        if not p and tr.boxes:
            ar = max((b[2] - b[0]) * (b[3] - b[1]) for _, b in tr.boxes)
            c = [((b[0] + b[2]) / 2, b[3]) for _, b in tr.boxes]; disp = max(abs(c[-1][0] - c[0][0]), abs(c[-1][1] - c[0][1]), max(abs(x[0] - c[0][0]) + abs(x[1] - c[0][1]) for x in c))
            if ar < self.cfg.get("plateless_min_area", 0.03) and disp < self.cfg.get("plateless_min_disp", 0.1):
                self.log("track T%03d dropped: plate-less, small (max area %.3f) and not travelling (%.2f) - distant / parked object" % (tr.id, ar, disp)); return
        if not tr.frames or (not p and tr.t_last - tr.t0 < self.cfg.get("min_track_s", 0.5)):
            if not p: self.log("track T%03d dropped: %s" % (tr.id, "no hi-res frames" if not tr.frames else "shorter than %.1fs" % self.cfg.get("min_track_s", 0.5)))
            return
        eid = self.eid(tr); self.t_track_end = time.time()
        try:
            bx = [b for _, b in tr.boxes]; step = max(1, len(bx) // 40)
            with open(os.path.join(self.out, "tracks.jsonl"), "a") as tf:
                tf.write(json.dumps({"eid": eid, "site": self.site, "t0": round(tr.t0, 2), "dur": round(tr.t_last - tr.t0, 2), "cls": tr.cls.most_common(1)[0][0] if tr.cls else None,
                                     "plate": bool(p), "pts": [[round((b[0] + b[2]) / 2, 4), round(b[3], 4), round(b[2] - b[0], 4), round(b[3] - b[1], 4)] for b in bx[::step]]}) + "\n")
        except Exception: pass
        id_support = {}
        for k, v in (tr.id_fields or {}).items():
            if k.endswith("_src") or not v: continue
            key = recog.norm(v)
            id_support[k] = len(set(it["src"] for it in tr.id_items if key and (key in it["n"] or (k == "company" and recog.company_supported(v, [it["text"]])))))
        d = os.path.join(self.out, "frames", eid); os.makedirs(d, exist_ok=True); fl = []
        for j, fr in tr.frames:
            fp = os.path.join(d, "%03d.jpg" % fr["idx"]); open(fp, "wb").write(j); fl.append({"path": fp, "fr": fr})
        job = {"eid": eid, "t0": tr.t0, "dur": tr.t_last - tr.t0, "frames": fl, "votes": dict(tr.nread), "vote_w": dict(tr.votes), "cls": dict(tr.cls), "queued": time.time(), "direction": self.direction(tr), "id_fields": tr.id_fields, "id_lat": tr.id_lat, "id_support": id_support}
        snap = tr.best or tr.big
        if snap is not None:
            img, vb, pb, ptxt, ts = snap; ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
            sp = os.path.join(d, "snapshot.jpg"); open(sp, "wb").write(j.tobytes()); job["snapshot"] = {"path": sp, "vbox": vb, "pbox": pb, "plate": ptxt, "t": ts}
        with open(os.path.join(self.qdir, eid + ".json"), "w") as f: json.dump(job, f, default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o))
        self.log("track %s ended after %.1fs: %d frames sampled, plate votes %s -> slow path" % (eid, tr.t_last - tr.t0, len(tr.frames), dict(tr.nread.most_common(3))))
        self.jobs.put(eid)
    def slow_worker(self):
        while True:
            eid = self.jobs.get(); p = os.path.join(self.qdir, eid + ".json")
            try:
                job = json.load(open(p)); frames = []
                for x in job["frames"]:
                    fr = x["fr"]; fr["_path"] = x["path"]; frames.append((open(x["path"], "rb").read(), fr))
                t = time.perf_counter()
                fi, _ = recog.select_and_decode(frames, self.R, self.cfg); rec, bi = self.R.finalise(fi)
                votes = collections.Counter(job.get("votes", {}))
                if votes:                                              # many-frame plate vote overrides the few-frame fusion when it is clear
                    top, nt = votes.most_common(1)[0]
                    second = sorted(votes.values())[-2] if len(votes) > 1 else 0
                    fp = rec.get("plate")
                    near = bool(fp) and fp != top and votes.get(fp, 0) * 5 < nt and nt >= 8 and _ld_swap(fp, top) and _ld_digit_to_letter(fp, top)
                    if nt >= 3 and nt >= 2 * second and (not fp or near):   # few-frame read (0KA117) vs 299-frame vote (DKA117): vote wins
                        rec["plate_fusion"] = rec.get("plate"); rec["plate"] = top; rec["plate_src"] = ["plate-ocr vote x%d" % nt]
                        if near and (rec.get("plate_region_src") or [None])[0] in ("format", "format+site-prior", "format-unique"):
                            rec["plate_region"] = None; rec["plate_region_conf"] = None; rec["plate_region_src"] = []
                            for rx, reg in self.cfg.get("region_formats", []):
                                if re.fullmatch(rx, top): rec["plate_region"], rec["plate_region_conf"], rec["plate_region_src"] = reg, 0.6, ["format"]; break
                        if fp and hasattr(recog, "format_regions"): rec["plate_format_ok"] = bool(recog.format_regions(top)) if recog.PLATE_FORMATS else None
                rec["plate_votes"] = dict(votes.most_common(5))
                for k in ("unit_number", "dot_number", "company"):        # stream-read IDs fill what the final pass left empty
                    if (job.get("id_fields") or {}).get(k) and not rec.get(k):
                        rec[k] = job["id_fields"][k]; rec[k + "_conf"] = 0.85; rec[k + "_src"] = list(job["id_fields"].get(k + "_src") or ["stream-ocr"])
                su = (job.get("id_fields") or {}).get("unit_number"); fu = rec.get("unit_number")
                if su and fu and su != fu and hasattr(recog, "LETTER_UNIT") and recog.LETTER_UNIT.fullmatch(recog.norm(su)) and recog.norm(fu).isdigit() and _lev(recog.norm(fu), recog.norm(su)) <= 2:
                    rec["unit_number_final_read"] = fu; rec["unit_number"] = su; rec["unit_number_src"] = list(rec.get("unit_number_src") or []) + ["stream letter form"]
                if su and hasattr(recog, "cab_unit") and recog.cab_unit(su) and (not fu or recog.trailer_style(fu) or recog.norm(fu).isdigit()):
                    if fu != su: rec["unit_number_final_read"] = fu; rec["unit_number"] = su; rec["unit_number_src"] = list((job.get("id_fields") or {}).get("unit_number_src") or ["stream-ocr"]) + ["stream cab unit kept"]
                st_ = (job.get("id_fields") or {}).get("trailer_number"); ft_ = rec.get("trailer_number")
                if st_ and hasattr(recog, "trailer_style") and recog.trailer_style(st_) and ft_ and recog.norm(ft_) != recog.norm(st_) and recog.norm(st_).startswith(recog.norm(ft_)) and len(recog.norm(ft_)) >= 4:
                    rec["trailer_number_short_read"] = ft_; rec["trailer_number"] = st_; rec["trailer_number_src"] = list(rec.get("trailer_number_src") or []) + ["stream partial trailer (full suffix)"]
                elif fu and hasattr(recog, "trailer_style") and recog.trailer_style(fu) and _role_of(self.out) in ("front", "side"):
                    rec["unit_number_trailer_style"] = fu; rec["unit_number"] = None; rec["unit_number_conf"] = None; rec["unit_number_src"] = []
                    if not rec.get("trailer_number") or recog.norm(rec["trailer_number"]) == recog.norm(fu)[:len(recog.norm(rec["trailer_number"]))]:
                        rec["trailer_number"] = fu; rec["trailer_number_conf"] = 0.8; rec["trailer_number_src"] = ["moved: trailer-style value read as unit"]
                if (rec.get("unit_number") and rec.get("trailer_number") and hasattr(recog, "unit_keys") and recog.norm(rec["trailer_number"]) != recog.norm(rec["unit_number"])
                        and recog.norm(rec["trailer_number"]) in recog.unit_keys(rec["unit_number"]) and not recog.trailer_style(rec["trailer_number"])):
                    rec["trailer_number_unverified"] = rec["trailer_number"]; rec["trailer_number"] = None; rec["trailer_number_conf"] = None; rec["trailer_number_src"] = []
                tn_ = recog.norm(rec.get("trailer_number") or "")
                if re.fullmatch(r"\d{3}6\d{2}", tn_):
                    want = tn_[:3] + "C" + tn_[4:]
                    seen_ = [recog.norm(x) for x in (rec.get("_vision_texts") or [])] + [recog.norm((job.get("id_fields") or {}).get(k) or "") for k in ("unit_number", "trailer_number")]
                    if want in seen_ or ("G" + want[1:]) in seen_:
                        rec["trailer_number_6_read"] = rec["trailer_number"]; rec["trailer_number"] = want; rec["trailer_number_src"] = list(rec.get("trailer_number_src") or []) + ["C read as 6"]
                fn = recog.fleet_fix_unit(rec, self.cfg, None, [x for x in [(job.get("id_fields") or {}).get("unit_number")] if x])
                if fn: self.log("fleet unit %s for %s (final)" % (fn, eid))
                if self.stk_ocr is not None and not car_like_cls(rec.get("vehicle_type")):
                    t_ = time.perf_counter(); tv, nf, nr = self.read_trailer_stacked(job)
                    self.timing["trailer_stacked"].append((time.perf_counter() - t_) * 1000)
                    if tv and not self.trailer_conflict(tv, rec) and _stacked_phantom(tv, rec):
                        self.log("stacked phantom %s rejected for %s" % (tv, eid)); tv = None
                    if tv and not self.trailer_conflict(tv, rec):
                        rec["trailer_number"] = tv; rec["trailer_number_conf"] = 0.9; rec["trailer_number_src"] = ["stacked-ocr x%d frames" % nf]
                    elif rec.get("trailer_number") and not tv and nr == 0: pass
                cl = recog.scrub_clock(rec, [job.get("t0")])
                if cl: self.log("clock-overlay value rejected for %s: %s" % (eid, cl))
                pl_ = recog.norm(rec.get("plate") or "")
                if pl_ and len(pl_) <= 5 and (rec.get("plate_conf") is None or rec.get("plate_conf") < 0.7):
                    rec["plate_partial"] = rec["plate"]; rec["plate"] = None; rec["plate_conf"] = None; rec["plate_src"] = ["rejected: short low-confidence partial"]
                rec["direction"] = job.get("direction")
                if not rec.get("plate"): rec["plate_status"] = "unreadable"
                if not rec.get("vehicle_type"):
                    cc = collections.Counter(job.get("cls") or {}); rec["vehicle_type"] = cc.most_common(1)[0][0] if cc else "vehicle"; rec["vehicle_type_src"] = ["yolo"]
                meta = {"engine": "v16-stream", "status": "final", "id_latency": job.get("id_lat", {}), "recognise_secs": round(time.perf_counter() - t, 1), "result_latency_s": round(time.time() - job["t0"] - job["dur"], 1)}
                meta["direction"] = rec.get("direction")
                id_items = rec.pop("_id_items", None) or {}
                try: _save_sources(self, eid, job, fi, rec, bi, id_items)
                except Exception as _e: self.log("source capture failed %s: %s %s" % (eid, type(_e).__name__, str(_e)[:120]))
                res = self.writer.write(eid, job["t0"], job["dur"], fi, rec, bi, best_jpeg=fi[bi][1].get("_jpeg") if bi is not None else None, meta=meta)
                if not str(res).startswith(("same vehicle", "no vehicle")) and self.cfg.get("dataset_enabled", True):
                    try:
                        import dataset; ds = dataset.save(eid, rec, fi, job, id_items, self.cfg, HOME, self.site)
                        if ds: self.log("dataset %s: %s" % (eid, ds))
                    except Exception as e:
                        import traceback; self.log("dataset save failed %s: %s %s" % (eid, type(e).__name__, traceback.format_exc().splitlines()[-2:]))
                if job.get("snapshot") and not str(res).startswith(("same vehicle", "no vehicle")): self.write_snapshot(eid, job["snapshot"], rec)
                if str(res).startswith(("same vehicle", "no vehicle")): self.writer.write_status(eid, job["t0"], rec, "retracted", meta={"reason": str(res)[:120]})   # drop its fast record too
                self.timing["slow_path_total"].append(meta["recognise_secs"] * 1000)
                self.log("FINAL %s (%.0fs): %s" % (eid, meta["recognise_secs"], res)); os.unlink(p)
            except Exception as e:
                import traceback; self.log("slow path failed for %s: %r %s" % (eid, e, traceback.format_exc()[-300:]))
    def read_trailer_stacked(self, job):
        """Trailer-nose number painted one character under another: read every 2nd sampled frame's trailer box, strict vote."""
        tb = self.cfg["trailer_box"]; reads = []; fr_ = job["frames"][::2][:30]
        for x in fr_:
            img = cv2.imread(x["path"])
            if img is None: continue
            h, w = img.shape[:2]; c = img[int(tb[1] * h):int(tb[3] * h), int(tb[0] * w):int(tb[2] * w)]
            with self.stk_lock: rs = self.stk.read_stacked(c, self.stk_ocr)
            reads += [(x["path"], r["text"]) for r in rs if r["n"] >= 5]
        tv, nf = self.stk.stacked_vote(reads)
        return tv, nf, len(reads)
    def trailer_conflict(self, tv, rec):
        n = recog.norm(tv)
        for k in ("plate", "unit_number", "dot_number"):
            v = recog.norm(rec.get(k) or "")
            if v and (recog.lev(n, v) <= 1 or (len(v) >= 4 and (v in n or n in v))): return True
        return False
    def write_snapshot(self, eid, sn, rec):
        """Event photo = this track's frame at its best plate read (else its largest full view), vehicle box drawn."""
        try:
            raw = open(sn["path"], "rb").read(); img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR); h, w = img.shape[:2]
            open(os.path.join(self.out, "events", eid + ".jpg"), "wb").write(raw)
            vb = sn["vbox"]; th = max(3, w // 600)
            cv2.rectangle(img, (int(vb[0] * w), int(vb[1] * h)), (int(vb[2] * w), int(vb[3] * h)), (0, 255, 0), th)
            lab = rec.get("plate") or "plate unreadable"
            if sn.get("pbox"):
                pb = sn["pbox"]; cv2.rectangle(img, (int(pb[0] * w), int(pb[1] * h)), (int(pb[2] * w), int(pb[3] * h)), (0, 0, 255), th)
            txt = "%s  %s  %s" % (lab, rec.get("vehicle_type") or "", rec.get("direction") or "")
            cv2.putText(img, txt, (int(vb[0] * w), max(40, int(vb[1] * h) - 15)), cv2.FONT_HERSHEY_SIMPLEX, w / 1600, (0, 255, 0), th)
            cv2.imwrite(os.path.join(self.out, "events", eid + "_annotated.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 88])
        except Exception as e: self.log("snapshot failed %s: %s" % (eid, type(e).__name__))
    # ---------------------------------------------------------------- loops
    def run_live(self):
        import signal
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop", True))      # finish: open tracks go to the on-disk queue
        a = self.a; self.user, self.pw = secret("user", a.host), secret("pass", a.host)
        q = lambda s: urllib.parse.quote(s, safe="")
        url = (lambda res, fps, comp: os.environ["CAMOCR_RTSP_TEMPLATE"].format(u=q(self.user), p=q(self.pw), host=a.host, sub=("1" if res == a.low_res else "0"))) if os.environ.get("CAMOCR_RTSP_TEMPLATE") else (lambda res, fps, comp: "rtsp://%s:%s@%s/axis-media/media.amp?resolution=%s&fps=%d&videocodec=h264&compression=%d" % (q(self.user), q(self.pw), a.host, res, fps, comp))
        hw = a.hwaccel if a.hwaccel != "auto" else ("videotoolbox" if platform.system() == "Darwin" else "cuda")
        mask = lambda s: s.replace(self.user, "***").replace(self.pw, "***").replace(q(self.pw), "***")
        low = Reader("low", url(a.low_res, a.low_fps, 40), self.lw, self.lh, hw, self.log, mask); hi = Reader("hi", url(a.hi_res, a.hi_fps, 30), self.hw_, self.hh, hw, self.log, mask)
        low.start(); hi.start();
        try:
            import clipbuf; clipbuf.start_buffer(self, hi)
        except Exception as _e: self.log("clip buffer not started: %s" % _e)
        self.log("v4 stream started: low %s@%d, hi %s@%d (warm), hwaccel %s, text OCR %s" % (a.low_res, a.low_fps, a.hi_res, a.hi_fps, hw, type(self.R.vision).__name__))
        threading.Thread(target=self.hi_loop, args=(hi,), daemon=True).start()
        self.t_prog = self.t_hiprog = time.time()
        def _wd(t_wd0=time.time()):
            # v8 watchdog: no frame for wd_frame_s -> kill ffmpeg (reader reconnects); processing loop (low or hi) without progress
            # for wd_dump_s -> thread dump to the log; for wd_exit_s -> kill ffmpeg children and TerminateProcess (nssm restarts us)
            import faulthandler, ctypes
            dumped = False
            while not self.stop:
                time.sleep(2); now = time.time()
                for r_ in (low, hi):
                    ts_ = getattr(r_, "t_spawn", t_wd0); last = max(r_.t, ts_)
                    lim_ = self.cfg.get("wd_frame_s", 10) if r_.t > ts_ else self.cfg.get("wd_first_s", 40)   # first frame after (re)connect: allow 40 s (3 fps cams, long GOP)
                    if now - last > lim_ and r_.p is not None and r_.p.poll() is None and now - getattr(r_, "_wd_kill", 0) > 15:
                        r_._wd_kill = now; self.log("watchdog: %s stream no frame for %.0fs - killing ffmpeg to reconnect" % (r_.name_, now - last))
                        try: r_.p.kill()
                        except Exception: pass
                stall = max(now - self.t_prog, (now - self.t_hiprog) if self.tracks else 0)
                if stall > self.cfg.get("wd_dump_s", 10) and not dumped:
                    dumped = True; self.log("watchdog: processing loop no progress for %.0fs (low %.0fs, hi %.0fs) - thread dump follows" % (stall, now - self.t_prog, now - self.t_hiprog))
                    try: sys.stdout.flush(); faulthandler.dump_traceback(file=sys.stdout, all_threads=True); sys.stdout.flush()
                    except Exception as e_: self.log("thread dump failed: %s" % e_)
                if stall < 5: dumped = False
                if stall > self.cfg.get("wd_exit_s", 30):
                    self.log("watchdog: processing loop stalled %.0fs - terminating worker so nssm restarts it" % stall)
                    for r_ in (low, hi):
                        try: r_.p.kill()
                        except Exception: pass
                    try: sys.stdout.flush()
                    except Exception: pass
                    k32 = ctypes.windll.kernel32
                    # a thread stuck inside the GPU driver keeps this process from dying, so also end the venv launcher
                    # (our parent, the process nssm watches): nssm then sees the exit and restarts the service
                    try:
                        hp = k32.OpenProcess(1, False, os.getppid())
                        if hp: k32.TerminateProcess(hp, 3); self.log("watchdog: ended launcher pid %d" % os.getppid())
                    except Exception as e_: self.log("watchdog: launcher kill failed %s" % e_)
                    k32.TerminateProcess(k32.GetCurrentProcess(), 3)
                    time.sleep(8)
        threading.Thread(target=_wd, daemon=True).start()
        ls, t_begin, t_stat = 0, time.time(), time.time()
        while not self.stop:
            self.t_prog = time.time()
            ls, t, f = low.get(ls, 2.0)
            if f is None: continue
            try: self.low_frame(f, t)
            except Exception as e:
                import traceback; self.log("low_frame error (continuing): %s %s" % (type(e).__name__, traceback.format_exc().splitlines()[-3:]))
            if time.time() - t_stat > 30:
                t_stat = time.time(); self.write_stats(low, hi)
            if a.runtime and time.time() - t_begin > a.runtime: break
        self.stop = True; low.stop = hi.stop = True
        for r in (low, hi):
            try: r.p.kill()
            except Exception: pass
        for tr in list(self.tracks): self.tracks.remove(tr); self.ended.append((0, tr))
        self.flush_ended(0, force=True)
        self.write_stats(low, hi)
    def hi_loop(self, hi):
        hs = 0
        while not self.stop:
            self.t_hiprog = time.time()
            if not self.tracks:
                if self.cfg.get("auto_static", True) and time.time() - self.t_learn > self.cfg.get("auto_static_every_s", 1800) and time.time() - self.t_track_end > 10:
                    self.t_learn = time.time(); hs, t, f = hi.get(hs, 2.0)
                    if f is not None: threading.Thread(target=self.learn_static, args=(f.copy(),), daemon=True).start()
                time.sleep(0.02); continue
            hs, t, f = hi.get(hs, 1.0)
            if f is None: continue
            try: self.hi_frame(f, t)
            except Exception as e:                      # never let one bad frame kill the hi-res thread
                import traceback; self.log("hi_frame error (continuing): %s %s" % (type(e).__name__, traceback.format_exc().splitlines()[-3:]))
    def learn_static(self, img):
        try:
            t0 = time.perf_counter(); st = self.R.learn_static(img, os.path.join(self.out, "static_learned_%s.json" % self.site))
            self.log("static text learned from the empty lane: %d entries (%.1fs) %s" % (len(st), time.perf_counter() - t0, [x[0] for x in st][:12]))
        except Exception as e: self.log("static learning failed: %s" % type(e).__name__)
    def run_replay(self, d):
        rr = ReplayReader(d, self.lw, self.lh); k = 0
        if self.a.bg:                                          # prime the background model with an empty-lane frame
            b = cv2.resize(cv2.imread(self.a.bg), (self.lw, self.lh), interpolation=cv2.INTER_AREA)
            for _ in range(60): self.mog.apply(b, learningRate=0.2)
        while True:
            img = rr.next()
            if img is None: break
            t = 1000.0 + k; k += 1                              # 1 s per saved frame
            self.low_frame(cv2.resize(img, (self.lw, self.lh), interpolation=cv2.INTER_AREA), t, lr=0.0); self.hi_frame(img, t)
        for tr in list(self.tracks): self.tracks.remove(tr); self.ended.append((0, tr))
        self.flush_ended(0, force=True)
        while self.a.slow_workers and (not self.jobs.empty() or any(f.endswith(".json") for f in os.listdir(self.qdir))): time.sleep(1)
        self.write_stats(None, None)
    def write_stats(self, low, hi):
        st = {k: {"median_ms": round(float(np.median(v)), 1), "p90_ms": round(float(np.percentile(v, 90)), 1), "n": len(v)} for k, v in self.timing.items() if v}
        if low: st["low_fps"] = round(low.fps, 1); st["hi_fps"] = round(hi.fps, 1)
        json.dump(st, open(os.path.join(self.out, "stream_stats.json"), "w"), indent=1); self.log("stats", json.dumps(st))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=""); ap.add_argument("--out", default=os.path.join(HOME, "v4out")); ap.add_argument("--config", default="")
    ap.add_argument("--low-res", default="640x360"); ap.add_argument("--low-fps", type=int, default=10)
    ap.add_argument("--hi-res", default="3840x2160"); ap.add_argument("--hi-fps", type=int, default=10)
    ap.add_argument("--hwaccel", default="auto"); ap.add_argument("--motion-thr", type=float, default=0.01)
    ap.add_argument("--track-timeout", type=float, default=2.0); ap.add_argument("--sample-every", type=float, default=0.33)
    ap.add_argument("--low-imgsz", type=int, default=640); ap.add_argument("--merge-window", type=float, default=4.0); ap.add_argument("--min-moving", type=int, default=5)
    ap.add_argument("--eid-prefix", default=""); ap.add_argument("--bg", default="")
    ap.add_argument("--slow-workers", type=int, default=2); ap.add_argument("--replay", default=""); ap.add_argument("--runtime", type=float, default=0)
    a = ap.parse_args(); s = Service(a)
    if a.replay: a.track_timeout = 2.5; s.run_replay(a.replay)
    else: s.run_live()


# ---- multicam source capture: for each field of the final record, save the exact frame that produced the winning read,
# with the camera, frame time and the bounding box of the detected text (fractions of that frame). Output: <out>/sources/<eid>.json
import glob as _glob
_SRC_FIELDS = ("plate", "unit_number", "trailer_number", "dot_number", "company", "vehicle_type")
def _n(s): return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())
def _lev(a, b):
    p = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        c = [i]
        for j, cb in enumerate(b, 1): c.append(min(p[j] + 1, c[j - 1] + 1, p[j - 1] + (ca != cb)))
        p = c
    return p[-1]
def _ld_swap(a, b):
    """Same plate except letter/digit look-alikes (0KA117 vs DKA117): the many-frame vote may replace the few-frame read."""
    a, b = _n(a), _n(b)
    if len(a) != len(b) or a == b: return False
    pairs = {frozenset(p) for p in ("0D", "0O", "0Q", "1I", "8B", "5S", "2Z", "6G")}
    return all(x == y or frozenset((x, y)) in pairs for x, y in zip(a, b))

def _ld_digit_to_letter(fp, top):
    """Only correct a digit->letter look-alike (0KA117 -> DKA117); never turn a letter read into a digit (DKA117 -> 0KA117)."""
    fp, top = _n(fp), _n(top)
    return len(fp) == len(top) and all(not (x.isalpha() and y.isdigit()) for x, y in zip(fp, top))

def _same_plate(a, b):
    a, b = _n(a), _n(b); return bool(a) and bool(b) and (a == b or _lev(a, b) <= 1)
_orig_stacked = Service.read_trailer_stacked
def _stacked_src(self, job):
    tb = self.cfg["trailer_box"]; reads = []; fr_ = job["frames"][::2][:30]
    for x in fr_:
        img = cv2.imread(x["path"])
        if img is None: continue
        if hasattr(recog, "mask_overlay_full"): img = recog.mask_overlay_full(img, self.cfg)
        h, w = img.shape[:2]; x0, y0 = int(tb[0] * w), int(tb[1] * h); c = img[y0:int(tb[3] * h), x0:int(tb[2] * w)]
        with self.stk_lock: rs = self.stk.read_stacked(c, self.stk_ocr)
        for r in rs:
            if r["n"] >= 5:
                b = r.get("box"); bb = None
                if b and c.size: bb = [(x0 + b[0]) / w, (y0 + b[1]) / h, (x0 + b[2]) / w, (y0 + b[3]) / h]
                reads.append((x["path"], r["text"], bb))
    tv, nf = self.stk.stacked_vote([(p, t) for p, t, _ in reads])
    self._stk_src = None
    if tv:
        hit = next(((p, bb) for p, t, bb in reads if _n(tv) in _n(self.stk.clean_stacked(t)) or _n(t).startswith(_n(tv))), None) if hasattr(self.stk, "clean_stacked") else None
        if hit is None: hit = next(((p, bb) for p, t, bb in reads if _n(tv)[:4] in _n(t)), None)
        if hit: self._stk_src = {"path": hit[0], "box": hit[1], "kind": "trailer nose (stacked)"}
    return tv, nf, len(reads)
Service.read_trailer_stacked = _stacked_src

def _save_sources(self, eid, job, fi, rec, bi, id_items):
    out = os.path.join(self.out, "sources"); os.makedirs(out, exist_ok=True)
    frames = {}
    for x in job.get("frames", []):
        fr = x["fr"]; frames[fr.get("idx")] = (x["path"], fr)
    res = {}
    def put(field, path, fr, box, kind):
        if not path or not os.path.exists(path): return
        dst = os.path.join(out, "%s_%s.jpg" % (eid, field))
        shutil.copyfile(path, dst)
        res[field] = {"file": os.path.basename(dst), "t": fr.get("t") if fr else None, "idx": fr.get("idx") if fr else None, "box": [round(float(v), 4) for v in box] if box else None, "kind": kind, "value": rec.get(field)}
    # plate: the sampled frame whose plate read equals the final plate, highest confidence
    if rec.get("plate"):
        best = None
        for img, fr in fi:
            for p in fr.get("plates", []) or []:
                if _same_plate(p.get("text"), rec["plate"]) and (best is None or p.get("conf", 0) > best[0]):
                    best = (p.get("conf", 0), fr, p)
        if best is None:
            for idx, (pth, fr) in frames.items():
                for p in fr.get("plates", []) or []:
                    if _same_plate(p.get("text"), rec["plate"]) and (best is None or p.get("conf", 0) > best[0]): best = (p.get("conf", 0), fr, p)
        if best:
            fr, p = best[1], best[2]; pth = frames.get(fr.get("idx"), (None,))[0]
            b = p.get("box"); box = None
            if b and len(b) == 4:
                img = cv2.imread(pth) if pth else None
                if img is not None:
                    h, w = img.shape[:2]; box = [b[0] / w, b[1] / h, (b[0] + b[2]) / w, (b[1] + b[3]) / h] if max(b) > 1.5 else [b[0], b[1], b[0] + b[2], b[1] + b[3]]
            put("plate", pth, fr, box, "plate read")
    # text IDs: the OCR item that contains the value (support list from finalise)
    for k in ("unit_number", "trailer_number", "dot_number", "company"):
        if not rec.get(k): continue
        if k == "trailer_number" and getattr(self, "_stk_src", None) and "stacked" in " ".join(rec.get("trailer_number_src") or []):
            s_ = self._stk_src; idx = None
            for i_, (pth, fr) in frames.items():
                if pth == s_["path"]: idx = i_
            put(k, s_["path"], frames.get(idx, (None, {}))[1], s_["box"], s_["kind"]); continue
        its = [it for it in (id_items.get(k) or []) if it.get("bw")]
        if k == "dot_number":
            dd = re.sub(r"\D", "", rec[k]); its = [it for it in its if dd and dd in re.sub(r"\D", "", it["text"])] or its
        elif k != "company":
            its = [it for it in its if _n(rec[k]) in it["n"]] or its
        if not its: continue
        it = max(its, key=lambda it: (it.get("conf") or 0.5) * (it.get("bh") or 0.01))
        m = re.search(r"(\d+)$", str(it.get("src", ""))); idx = int(m.group(1)) if m else None
        if idx not in frames: continue
        pth, fr = frames[idx]
        box = [it["cx"] - it["bw"] / 2, it["cy"] - it["bh"] / 2, it["cx"] + it["bw"] / 2, it["cy"] + it["bh"] / 2]
        put(k, pth, fr, box, "text read (%s)" % it.get("src"))
    # vehicle type: the frame the type was judged on, vehicle box
    if rec.get("vehicle_type") and bi is not None and bi < len(fi):
        fr = fi[bi][1]; pth = frames.get(fr.get("idx"), (None,))[0]
        vb = fr.get("vbox")
        if pth: put("vehicle_type", pth, fr, vb, "type frame")
    json.dump({"eid": eid, "camera": os.path.basename(self.out.rstrip("\\/")), "fields": res}, open(os.path.join(out, eid + ".json"), "w"))

_orig_finalise = recog.Recogniser.finalise
def _finalise(self, fi):
    rec, bi = _orig_finalise(self, fi); self._last_fi = (fi, bi); return rec, bi
recog.Recogniser.finalise = _finalise



# ---- stage 3 (instant gate): early records and early source frames. Nothing here waits for the track to end. ----
def _ring_frame(self, t):
    ring = os.path.join(self.out, "ring")
    try:
        names = [fn for fn in os.listdir(ring) if fn.endswith(".jpg") and fn[:13].isdigit()]
    except Exception:
        return None
    if not names: return None
    best = min(names, key=lambda fn: abs(int(fn[:13]) / 1000.0 - t))
    if abs(int(best[:13]) / 1000.0 - t) > 3.0: return None
    return os.path.join(ring, best)

def _early_put(self, eid, field, img, t, box, kind, value):
    out = os.path.join(self.out, "sources"); os.makedirs(out, exist_ok=True)
    dst = os.path.join(out, "%s_%s.jpg" % (eid, field))
    ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok: return
    with open(dst + ".tmp", "wb") as fh: fh.write(j.tobytes())
    os.replace(dst + ".tmp", dst)
    jp = os.path.join(out, eid + ".json")
    try: cur = json.load(open(jp))
    except Exception: cur = {"eid": eid, "camera": os.path.basename(self.out.rstrip("\\/")), "fields": {}}
    cur.setdefault("fields", {})[field] = {"file": os.path.basename(dst), "t": t, "idx": None, "box": [round(float(v), 4) for v in box] if box else None,
                                           "kind": kind, "value": value, "early": True}
    with open(jp + ".tmp", "w") as fh: json.dump(cur, fh)
    os.replace(jp + ".tmp", jp)

def _early_sources(self, tr, eid, rec, t, img_hint=None):
    """Save the source frame + box for each field already read, while the vehicle is still in view."""
    done = tr.__dict__.setdefault("early_src", {})
    hi = getattr(tr, "hi_last", None)
    # plate: the best plate frame seen so far
    if rec.get("plate") and tr.best is not None and done.get("plate") != rec.get("plate"):
        img, vb, pb, ptxt, ts = tr.best
        self._early_put(eid, "plate", img, ts, pb, "plate read (early)", rec.get("plate")); done["plate"] = rec.get("plate")
    for k in ("unit_number", "dot_number", "company", "trailer_number"):
        v = rec.get(k) or (tr.id_fields or {}).get(k)
        if not v or done.get(k) == v: continue
        key = recog.norm(v)
        its = [it for it in (tr.id_items or []) if key and key in (it.get("n") or "")]
        it = max(its, key=lambda it: (it.get("conf") or 0.5)) if its else None
        img = None; ts = t
        if it is not None and it.get("t"):
            ts = it["t"]
        if hi is not None and abs(hi[1] - ts) < 1.5: img = hi[0]
        if img is None:
            rp = self._ring_frame(ts)
            img = cv2.imread(rp) if rp else (hi[0] if hi is not None else None)
        if img is None: continue
        box = None
        if it is not None and it.get("bw"):
            box = [it["cx"] - it["bw"] / 2, it["cy"] - it["bh"] / 2, it["cx"] + it["bw"] / 2, it["cy"] + it["bh"] / 2]
        elif hi is not None or True:
            box = list(tr.box) if tr.box is not None else None
        self._early_put(eid, k, img, ts, box, "text read (early)", v); done[k] = v
    if "vehicle_type" not in done and hi is not None:
        self._early_put(eid, "vehicle_type", hi[0], hi[1], list(tr.box) if tr.box is not None else None, "type frame (early)", tr.cls.most_common(1)[0][0] if tr.cls else None)
        done["vehicle_type"] = True

def _arriving(self, tr, t):
    if getattr(tr, "arrived", False): return
    if t - tr.t0 < 0.4: return
    if getattr(tr, "moving", 0) < 1 and (t - tr.t0) < 1.5: return
    tr.arrived = True
    if not hasattr(tr, "t_first_seen"): tr.t_first_seen = tr.t0
    eid = self.eid(tr)
    rec = {"vehicle_type": tr.cls.most_common(1)[0][0] if tr.cls else None, "vehicle_type_src": ["yolo"]}
    rec.update({k: v for k, v in (tr.id_fields or {}).items()})
    meta = {"engine": "v16-stream", "t_emit": dt.datetime.now().isoformat(timespec="milliseconds"),
            "t_first_seen": dt.datetime.fromtimestamp(tr.t0).isoformat(timespec="milliseconds"), "held": False}
    self.writer.write_status(eid, tr.t0, rec, "arriving", meta=meta)

def _partial_trailer(self, tr, t):
    """Provisional trailer number during the pass: trailer/nose text read by the door/ID OCR on 2+ frames, not the plate/unit."""
    if t - getattr(tr, "ptr_last", -1e9) < 1.0: return
    tr.ptr_last = t
    u_ = (tr.id_fields or {}).get("unit_number"); t_ = (tr.id_fields or {}).get("trailer_number")
    if (u_ and t_ and hasattr(recog, "unit_keys") and recog.norm(t_) != recog.norm(u_) and recog.norm(t_) in recog.unit_keys(u_)
            and not (hasattr(recog, "trailer_style") and recog.trailer_style(t_))):   # only a letter-drop of the unit (224127 vs 2241P27)
        tr.id_fields.pop("trailer_number", None); tr.id_fields.pop("trailer_number_src", None); tr.ptr_val = None
        self.log("PTRDROP %s trailer_number=%s is unit %s" % (self.eid(tr), t_, u_)); self.maybe_emit(tr, t, force=True)
    role = CAMS_ROLE.get(os.path.basename(self.out.rstrip("\\/")))
    # 4-field cleanup: front / LPV / side cameras never emit a blind partial-OCR trailer number (P204: 428854 / 42885A = plate 42BB5A re-read)
    if role not in ("rear", "overview"): return
    c = tr.cls.most_common(1)[0][0] if tr.cls else ""
    if c in ("car", "motorcycle"): return
    plate = recog.norm(tr.leader()[0] or ""); unit = recog.norm((tr.id_fields or {}).get("unit_number") or "")
    plates_all = [q for q in ([tr.leader()[0]] + list(tr.nread)) if q]
    cnt = collections.Counter(); srcs = collections.defaultdict(set)
    lforms = set(recog.unit_letter_forms([it.get("n") or "" for it in tr.id_items or []])) if hasattr(recog, "unit_letter_forms") else set()
    for it in tr.id_items or []:
        n = recog.norm(it.get("n") or it.get("text") or "")
        if lforms and any(n != x and n in recog.unit_keys(x) for x in lforms): continue   # 224127 = unit 2241P27 without its letter
        if not (5 <= len(n) <= 8 and re.search(r"\d", n)): continue
        if plate and (recog.lev(n, plate) <= 1 or n in plate or plate in n): continue
        if hasattr(recog, "plate_lookalike") and recog.plate_lookalike(n, plates_all): continue   # OCR look-alike of any plate read on this track
        if _on_plate_box(tr, [it]): continue                                                        # text sitting on a detected plate box
        if hasattr(recog, "phone_fragment") and recog.phone_fragment(n, [x.get("text") or "" for x in tr.id_items or []]): continue
        if unit and (recog.lev(n, unit) <= 1 or n in unit): continue
        if recog.clock_like(n, [tr.t0, t]): continue
        if not re.fullmatch(r"\d{4,7}[A-Z]{0,2}|[A-Z]{1,4}\d{3,6}", n): continue
        cnt[n] += 1; srcs[n].add(it.get("src"))
    good = [k for k in cnt if len(srcs[k]) >= 2]
    if not good: return
    best = max(good, key=lambda k: len(srcs[k]))
    if getattr(tr, "ptr_val", None) == best: return
    tr.ptr_val = best
    tr.id_fields["trailer_number"] = best; tr.id_fields["trailer_number_src"] = ["partial-ocr x%d" % len(srcs[best])]
    self.log("PTREMIT %s trailer_number=%s" % (self.eid(tr), best))
    self.maybe_emit(tr, t, force=True)

Service._ring_frame = _ring_frame
Service._early_put = _early_put
Service._early_sources = _early_sources
Service._arriving = _arriving
Service._partial_trailer = _partial_trailer
try:
    CAMS_ROLE = {c["ip"].replace(".", "_"): c.get("role") for c in json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "cams.json")))["cams"]}
    CAMS_ROLE.update({c["ip"]: c.get("role") for c in json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "cams.json")))["cams"]})
except Exception:
    CAMS_ROLE = {}

# ---- worker OCR roles: a rear / overview camera sees the trailer doors, never the cab -> its painted number is the trailer number
def _role_of(out):
    return CAMS_ROLE.get(os.path.basename(str(out or "").rstrip("\\/")))
def _role_fix(out, rec):
    if not isinstance(rec, dict) or _role_of(out) not in ("rear", "overview"): return rec
    u = rec.get("unit_number")
    if u:
        if not rec.get("trailer_number"):
            rec["trailer_number"] = u; rec["trailer_number_conf"] = rec.get("unit_number_conf") or 0.85
            rec["trailer_number_src"] = list(rec.get("unit_number_src") or []) + ["rear-door"]
        rec["unit_number_rear_read"] = u; rec["unit_number"] = None; rec["unit_number_conf"] = None; rec["unit_number_src"] = ["moved: rear camera"]
    return rec
_orig_ew_write = recog.EventWriter.write; _orig_ew_status = recog.EventWriter.write_status
def _ew_write(self, ev_id, t0, duration, frames_imgs, rec, *a, **k):
    _role_fix(self.home, rec); return _orig_ew_write(self, ev_id, t0, duration, frames_imgs, rec, *a, **k)
def _ew_status(self, ev_id, t0, rec, *a, **k):
    _role_fix(self.home, rec); return _orig_ew_status(self, ev_id, t0, rec, *a, **k)
recog.EventWriter.write = _ew_write; recog.EventWriter.write_status = _ew_status
_orig_save_sources = _save_sources
def _save_sources(self, eid, job, fi, rec, bi, id_items):
    _role_fix(self.out, rec)
    if _role_of(self.out) in ("rear", "overview") and rec.get("trailer_number") and "rear-door" in (rec.get("trailer_number_src") or []):
        id_items = dict(id_items or {}); id_items.setdefault("trailer_number", id_items.get("unit_number") or [])
    return _orig_save_sources(self, eid, job, fi, rec, bi, id_items)

# ---- 4-field cleanup helpers ----
def _on_plate_box(tr, items):
    """True if the supporting OCR items (with cx/cy) all sit inside a plate box detected on this track (within 3 s of the item)."""
    pb = getattr(tr, "plate_boxes", None) or []
    its = [it for it in (items or []) if it.get("cx") is not None and it.get("cy") is not None and it.get("bw")]
    if not pb or not its: return False
    def inside(it):
        for (tp, x1, y1, x2, y2) in pb:
            if it.get("t") is not None and abs(float(it["t"]) - tp) > 3.0: continue
            w = x2 - x1; h = y2 - y1
            if x1 - 0.5 * w <= it["cx"] <= x2 + 0.5 * w and y1 - 0.5 * h <= it["cy"] <= y2 + 0.5 * h: return True
        return False
    return all(inside(it) for it in its)
def _stacked_phantom(tv, rec):
    """Pure-digit stacked-OCR read with one digit repeated (>= 5 of 6) or <= 2 distinct digits and no idreg trailer-box support (111101)."""
    n = recog.norm(tv)
    if not n.isdigit() or len(n) < 6: return False
    if (rec or {}).get("_rear_box_votes"): return False
    top = max(n.count(ch) for ch in set(n))
    return top >= len(n) - 1 or len(set(n)) <= 2


if __name__ == "__main__": main()

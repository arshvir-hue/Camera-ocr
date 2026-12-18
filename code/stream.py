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
            self.maybe_emit(tr, t)
        for tr in act:                                                # unit / DOT / company read frame by frame while in view
            if not self.id_wanted(tr) or t - tr.id_last < self.cfg.get("id_every_s", 0.3): continue
            tr.id_last = t
            if self.a.replay: self.id_step(tr, img, t)
            else:
                with self.id_lock: self.id_slots[tr.id] = (tr, img, t)
                self.id_ev.set()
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
                sup = [it for it in tr.id_items if (key and (key in it["n"] or recog.norm(v.split(" ")[-1]) in it["n"])) or (not key and recog.company_supported(v, [it["text"]]))]
                if len(set(it["src"] for it in sup)) < (3 if k == "unit_number" and re.fullmatch(r"\d+", recog.norm(v)) else 2): continue        # 2+ frames must agree (3+ for digits-only units)
                if k != "company" and recog.clock_like(recog.norm(v), [tr.t0, t]): continue                   # camera clock overlay
                if k == "unit_number" and recog.norm(v) in set(recog.norm(x) for x in self.cfg.get("bogus_ids", [])): continue   # known recurring misreads (site list)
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
        ready = (n >= 2 and strongest >= 0.8) or (n >= 1 and strongest >= 0.97)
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
        self.writer.write_status(eid, tr.t0, rec, "provisional", meta={"latency": lat, "id_latency": tr.id_lat, "engine": "v16-stream", "direction": rec["direction"]})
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
                    if nt >= 3 and nt >= 2 * second and not rec.get("plate"):
                        rec["plate_fusion"] = rec.get("plate"); rec["plate"] = top; rec["plate_src"] = ["plate-ocr vote x%d" % nt]
                rec["plate_votes"] = dict(votes.most_common(5))
                for k in ("unit_number", "dot_number", "company"):        # stream-read IDs fill what the final pass left empty
                    if (job.get("id_fields") or {}).get(k) and not rec.get(k):
                        rec[k] = job["id_fields"][k]; rec[k + "_conf"] = 0.85; rec[k + "_src"] = list(job["id_fields"].get(k + "_src") or ["stream-ocr"])
                fn = recog.fleet_fix_unit(rec, self.cfg, None, [x for x in [(job.get("id_fields") or {}).get("unit_number")] if x])
                if fn: self.log("fleet unit %s for %s (final)" % (fn, eid))
                if self.stk_ocr is not None and not car_like_cls(rec.get("vehicle_type")):
                    t_ = time.perf_counter(); tv, nf, nr = self.read_trailer_stacked(job)
                    self.timing["trailer_stacked"].append((time.perf_counter() - t_) * 1000)
                    if tv and not self.trailer_conflict(tv, rec):
                        rec["trailer_number"] = tv; rec["trailer_number_conf"] = 0.9; rec["trailer_number_src"] = ["stacked-ocr x%d frames" % nf]
                    elif rec.get("trailer_number") and not tv and nr == 0: pass
                cl = recog.scrub_clock(rec, [job.get("t0")])
                if cl: self.log("clock-overlay value rejected for %s: %s" % (eid, cl))
                rec["direction"] = job.get("direction")
                if not rec.get("plate"): rec["plate_status"] = "unreadable"
                if not rec.get("vehicle_type"):
                    cc = collections.Counter(job.get("cls") or {}); rec["vehicle_type"] = cc.most_common(1)[0][0] if cc else "vehicle"; rec["vehicle_type_src"] = ["yolo"]
                meta = {"engine": "v16-stream", "status": "final", "id_latency": job.get("id_lat", {}), "recognise_secs": round(time.perf_counter() - t, 1), "result_latency_s": round(time.time() - job["t0"] - job["dur"], 1)}
                meta["direction"] = rec.get("direction")
                id_items = rec.pop("_id_items", None) or {}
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
        url = lambda res, fps, comp: "rtsp://%s:%s@%s/axis-media/media.amp?resolution=%s&fps=%d&videocodec=h264&compression=%d" % (q(self.user), q(self.pw), a.host, res, fps, comp)
        hw = a.hwaccel if a.hwaccel != "auto" else ("videotoolbox" if platform.system() == "Darwin" else "cuda")
        mask = lambda s: s.replace(self.user, "***").replace(self.pw, "***").replace(q(self.pw), "***")
        low = Reader("low", url(a.low_res, a.low_fps, 40), self.lw, self.lh, hw, self.log, mask); hi = Reader("hi", url(a.hi_res, a.hi_fps, 30), self.hw_, self.hh, hw, self.log, mask)
        low.start(); hi.start(); self.log("v4 stream started: low %s@%d, hi %s@%d (warm), hwaccel %s, text OCR %s" % (a.low_res, a.low_fps, a.hi_res, a.hi_fps, hw, type(self.R.vision).__name__))
        threading.Thread(target=self.hi_loop, args=(hi,), daemon=True).start()
        ls, t_begin, t_stat = 0, time.time(), time.time()
        while not self.stop:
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
if __name__ == "__main__": main()

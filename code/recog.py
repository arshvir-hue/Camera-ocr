"""camocr recogniser v2: ROI-aware plate detection + plate OCR + local vision-language model, fused per vehicle pass.

Engines
  * plate detector : open-image-models YOLOv9 licence-plate model (ONNX, CoreML provider)
  * plate OCR      : fast-plate-ocr global models (cct-s-v2 + cct-xs-v2), run on the native-resolution 4K crop
  * VLM            : Ollama (qwen3-vl / qwen2.5vl) on the sharpest 2-3 frames -> strict JSON
Fusion: confidence-weighted voting across frames and engines -> ONE record per vehicle pass.
"""
import time
import base64, collections, io, json, os, re, threading, time, logging, warnings
import numpy as np, cv2, requests

warnings.filterwarnings("ignore")
logging.getLogger("open_image_models").setLevel(logging.ERROR)
HOME = os.environ.get("CAMOCR_HOME") or os.path.expanduser("~/camocr")
CONFIG_PATH = os.environ.get("CAMOCR_CONFIG") or os.path.join(HOME, "config.json")
ANALYSE_VERSION = "v3-tiles-1"

DEFAULT_CONFIG = {
    "_help": "Polygons are fractions of the frame (x, y), origin top-left. Edit, then restart camocr (ctl.sh stop; ctl.sh start). "
             "Run 'venv2/bin/python recog.py overlay' to redraw roi_overlay.jpg.",
    "motion_polygon": [[0.0, 0.25], [1.0, 0.25], [1.0, 1.0], [0.0, 1.0]],
    "plate_polygon":  [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]],
    "plate_tiles": True, "light_vlm_frames": 1, "continuation_gap_s": 30,
    "vehicle_model": "models/yolo11s.pt", "vehicle_conf": 0.30, "vehicle_imgsz": 1280, "vehicle_active_min": 0.30,
    "vlm_box": [0.05, 0.05, 0.95, 0.95],
    "plate_detector": "yolo-v9-s-608-license-plate-end2end",
    "idreg_model": "models/idreg_live.onnx",
    "idreg_imgsz": 1024,
    "plate_det_conf": 0.30,
    "plate_ocr_models": ["cct-s-v2-global-model", "cct-xs-v2-global-model"],
    "plate_min_len": 4,
    "onnx_providers": ["CPUExecutionProvider"],
    "vlm_enabled": True,
    "vlm_model": "qwen3-vl:8b",
    "vlm_fallback_model": "qwen2.5vl:7b",
    "vlm_frames": 2,
    "vlm_max_side": 2048,
    "vlm_timeout_s": 180,
    "ollama_url": "http://127.0.0.1:11434",
    "frames_keep": 6,
    "trailer_box": [0.20, 0.05, 0.95, 0.92],
    "trailer_frames": 2,
    "presence_min": 0.04,
    "max_pass_frames": 240,
    "vlm_detail_model": "qwen2.5vl:7b",
    "debug_save_frames": False,
    "placeholder_plates": ["ABC123", "ABT123", "ABC1234", "XYZ123", "AB123CD", "1ABC234"],
    "dedupe_secs": 300,
    "min_field_conf": 0.35
}

SITE_KEYS = ["camera_host", "motion_polygon", "watch_polygon", "plate_polygon", "vlm_box", "trailer_box", "trailer_edge_x",
             "static_text_boxes", "static_text", "region_formats", "region_priors", "placeholder_plates", "strong_unit_patterns",
             "door_from", "direction_labels", "dedupe_secs", "plateless_min_area", "plateless_min_disp", "min_track_s", "id_min_area",
             "plate_min_len", "auto_static", "auto_static_every_s", "dataset_enabled", "dataset_min_frames", "dataset_min_conf", "dataset_cap_gb"]
SITE_DEFAULTS = {"camera_host": None, "trailer_edge_x": None, "static_text_boxes": [], "static_text": [], "region_formats": [],
                 "region_priors": [], "strong_unit_patterns": [], "door_from": 0.35, "direction_labels": {}, "dedupe_secs": 20,
                 "plateless_min_area": 0.03, "plateless_min_disp": 0.1, "min_track_s": 0.5, "id_min_area": 0.25, "plate_min_len": 4,
                 "auto_static": True, "auto_static_every_s": 1800, "dataset_enabled": True, "dataset_min_frames": 20,
                 "dataset_min_conf": 0.9, "dataset_cap_gb": 20}
def site_name(cfg):
    return os.environ.get("CAMOCR_SITE") or cfg.get("site") or ""
def apply_site(cfg):
    """Merge the per-site file (HOME/config_site_<name>.json, name from env CAMOCR_SITE or cfg 'site') over the engine config.
    Site-independent defaults (SITE_DEFAULTS) fill anything neither file sets. The site file wins for every key it sets."""
    out = dict(SITE_DEFAULTS); out.update(cfg); name = site_name(cfg)
    if name:
        p = cfg.get("site_config") or os.path.join(HOME, "config_site_%s.json" % name)
        try:
            with open(p) as f: sc = json.load(f)
            out.update({k: v for k, v in sc.items() if not k.startswith("_")}); out["site"] = name; out["_site_file"] = p
        except FileNotFoundError: print("site config %s not found - using generic defaults" % p)
    return out

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH) as f: cfg.update(json.load(f))
        cfg = apply_site(cfg)
    except FileNotFoundError:
        with open(CONFIG_PATH, "w") as f: json.dump(DEFAULT_CONFIG, f, indent=2)
    except Exception as e:
        print("config.json unreadable, using defaults:", e)
    return cfg

def poly_px(poly, w, h):
    return np.array([[int(x * w), int(y * h)] for x, y in poly], dtype=np.int32)

def in_poly(poly, x, y):
    return cv2.pointPolygonTest(np.array(poly, dtype=np.float32), (float(x), float(y)), False) >= 0

def poly_mask(poly, w, h):
    m = np.zeros((h, w), dtype=np.uint8); cv2.fillPoly(m, [poly_px(poly, w, h)], 1); return m.astype(bool)

def norm(t):
    return re.sub(r"[^A-Z0-9]", "", str(t or "").upper())

# ---- 4-field cleanup (Dec 18 2026): OCR look-alike canonical form + phone-number fragments ----
_OCR_CANON_TBL = str.maketrans({"B": "8", "A": "4", "S": "5", "Z": "2", "G": "6", "O": "0", "D": "0", "Q": "0", "I": "1", "L": "1"})
def ocr_canon(t):
    """Canonical OCR form: look-alike characters collapse (B/8, A/4, S/5, Z/2, G/6, O/D/Q/0, I/L/1)."""
    return norm(t).translate(_OCR_CANON_TBL)
def edit_dist(a, b):
    """Full Levenshtein distance (recog.lev stops at 1)."""
    a, b = str(a or ""), str(b or "")
    if a == b: return 0
    p = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        c = [i]
        for j, cb in enumerate(b, 1): c.append(min(p[j] + 1, c[j - 1] + 1, p[j - 1] + (ca != cb)))
        p = c
    return p[-1]
def plate_lookalike(val, plates):
    """True if val is a plate (or its OCR look-alike re-read): canonical edit distance <= 1, or <= 2 when both have >= 6 chars
    (428854 / 42885A vs 42BB5A, 99889F vs 99BB4F)."""
    v = ocr_canon(val)
    if len(v) < 5: return False
    for p in plates or []:
        q = ocr_canon(p)
        if len(q) < 5: continue
        # canonical edit distance <= 1 (2 edits also hits real units that merely resemble a plate)
        if edit_dist(v, q) <= 1: return True
        if (v in q or q in v) and abs(len(v) - len(q)) <= 1: return True
    return False
def phone_fragment(val, texts):
    """True if a digit trailer/unit read is a fragment of a phone number painted on the vehicle (867 19 2495 -> 2495 / 192495,
    05-491-1996 -> 4911996, 905-49 of 905-491-1996). A 6+ digit read that starts a phone run (mudflap 905491 of 905-491-1996) is kept."""
    v = norm(val)
    if not v or not v.isdigit() or len(v) < 3: return False
    for t in texts or []:
        for m in re.finditer(r"\d[\d\s\-.()]{7,}\d", str(t or "")):
            r = re.sub(r"\D", "", m.group(0))
            if len(r) < 9 or v == r or v not in r: continue
            if r.endswith(v) or len(v) <= 5: return True
    return False

def sharpness(img_bgr, poly):
    h, w = img_bgr.shape[:2]
    small = cv2.resize(img_bgr, (w // 4, h // 4), interpolation=cv2.INTER_AREA)
    g = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    m = poly_mask(poly, g.shape[1], g.shape[0])
    lap = cv2.Laplacian(g, cv2.CV_64F)
    return float(lap[m].var()) if m.any() else float(lap.var())

# ------------------------------------------------------------------ plates
class _IdRegBox:
    __slots__ = ("x1", "y1", "x2", "y2")
    def __init__(self, x1, y1, x2, y2): self.x1, self.y1, self.x2, self.y2 = x1, y1, x2, y2

class _IdRegDet:
    __slots__ = ("bounding_box", "confidence")
    def __init__(self, box, conf): self.bounding_box = _IdRegBox(*box); self.confidence = conf

class _IdRegPlateDetector:
    """Drop-in ONNX plate detector using GH200-trained YOLO11s idreg model (class 0 = plate)."""
    def __init__(self, model_path, conf_thresh=0.30, providers=None, imgsz=1024):
        import onnxruntime as ort
        self.conf_thresh = float(conf_thresh)
        self.imgsz = int(imgsz)
        self.sess = ort.InferenceSession(model_path, providers=providers or ["CPUExecutionProvider"])
        self.inp_name = self.sess.get_inputs()[0].name
        self.model_path = model_path

    def predict(self, img_bgr):
        h, w = img_bgr.shape[:2]
        s = self.imgsz
        r = min(s / h, s / w)
        nw, nh = int(round(w * r)), int(round(h * r))
        dw, dh = (s - nw) / 2.0, (s - nh) / 2.0
        resized = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
        top, bottom = int(round(dh - 0.1)), int(round(dh + 0.1))
        left, right = int(round(dw - 0.1)), int(round(dw + 0.1))
        lb = cv2.copyMakeBorder(resized, top, bottom, left, right, cv2.BORDER_CONSTANT, value=(114, 114, 114))
        blob = np.ascontiguousarray(lb[:, :, ::-1].transpose(2, 0, 1), dtype=np.float32) * (1.0 / 255.0)
        out = self.sess.run(None, {self.inp_name: blob[None]})[0][0].T  # (N, 4 + num_classes)
        ps = out[:, 4]  # class 0 = plate
        m = ps >= self.conf_thresh
        if not m.any(): return []
        out, ps = out[m], ps[m]
        cx, cy, bw, bh = out[:, 0], out[:, 1], out[:, 2], out[:, 3]
        x1 = np.clip((cx - bw * 0.5 - left) / r, 0, w)
        y1 = np.clip((cy - bh * 0.5 - top) / r, 0, h)
        x2 = np.clip((cx + bw * 0.5 - left) / r, 0, w)
        y2 = np.clip((cy + bh * 0.5 - top) / r, 0, h)
        # Class-0 NMS
        areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
        order = ps.argsort()[::-1]
        keep = []
        while order.size > 0:
            i = order[0]; keep.append(i)
            xx1 = np.maximum(x1[i], x1[order[1:]]); yy1 = np.maximum(y1[i], y1[order[1:]])
            xx2 = np.minimum(x2[i], x2[order[1:]]); yy2 = np.minimum(y2[i], y2[order[1:]])
            inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
            ov = inter / (areas[i] + areas[order[1:]] - inter + 1e-6)
            order = order[1:][ov <= 0.45]
        return [_IdRegDet((float(x1[k]), float(y1[k]), float(x2[k]), float(y2[k])), float(ps[k])) for k in keep]

class PlateEngine:
    def __init__(self, cfg):
        from fast_plate_ocr import LicensePlateRecognizer
        self.cfg = cfg
        prov = cfg.get("onnx_providers") or ["CPUExecutionProvider"]     # CoreML EP threw intermittent inference errors live
        ir_rel = cfg.get("idreg_model")
        ir_path = (ir_rel if os.path.isabs(ir_rel) else os.path.join(HOME, ir_rel)) if ir_rel else None
        if ir_path and os.path.isfile(ir_path):
            self.det = _IdRegPlateDetector(ir_path, conf_thresh=cfg["plate_det_conf"], providers=prov, imgsz=cfg.get("idreg_imgsz", 1024))
            print(f"[PlateEngine] Loaded GH200 idreg ONNX plate detector: {ir_path} (imgsz={cfg.get('idreg_imgsz', 1024)}, providers={prov})", flush=True)
        else:
            from open_image_models import LicensePlateDetector
            self.det = LicensePlateDetector(detection_model=cfg["plate_detector"], conf_thresh=cfg["plate_det_conf"], providers=prov)
        self.ocrs = [(m, LicensePlateRecognizer(m, providers=prov)) for m in cfg["plate_ocr_models"]]
        self.lock = threading.Lock()

        self.static = []          # [(text, cx, cy)] plates seen on parked vehicles in an idle frame
    def set_static(self, img_bgr):
        self.static = []
        saved = self.cfg["plate_polygon"]; self.cfg["plate_polygon"] = [[0, 0], [1, 0], [1, 1], [0, 1]]
        try:
            h, w = img_bgr.shape[:2]
            for p in self.read(img_bgr):
                x, y, bw, bh = p["box"]; self.static.append((p["text"], (x + bw / 2) / w, (y + bh / 2) / h))
        finally:
            self.cfg["plate_polygon"] = saved
        return self.static
    def is_static(self, text, cx, cy):
        for t, sx, sy in self.static:
            if abs(sx - cx) < 0.02 and abs(sy - cy) < 0.02: return True      # same spot as a parked car's plate
        return False

    def read(self, img_bgr, regions=None):
        """Return list of plate reads inside plate_polygon: {text, conf, region, det_conf, box(px), votes}."""
        h, w = img_bgr.shape[:2]
        out = []
        tiles = [(0, 0, w, h)] if not regions else [tuple(int(v) for v in r) for r in regions]
        if not regions and self.cfg.get("plate_tiles", True) and w >= 2000:
            tiles += [(0, h // 5, w // 2 + w // 10, h), (w // 2 - w // 10, h // 5, w, h)]
        with self.lock:
            dets = []
            for tx0, ty0, tx1, ty1 in tiles:
                for d in self.det.predict(img_bgr[ty0:ty1, tx0:tx1]):
                    b = d.bounding_box; bx = (int(b.x1) + tx0, int(b.y1) + ty0, int(b.x2) + tx0, int(b.y2) + ty0); dc = float(d.confidence)
                    dup = [k for k, (ob, oc) in enumerate(dets) if iou(bx, ob) > 0.3]
                    if dup:
                        if dc > dets[dup[0]][1]: dets[dup[0]] = (bx, dc)
                        continue
                    dets.append((bx, dc))
            for (x1, y1, x2, y2), dconf in dets:
                cx, cy = (x1 + x2) / 2 / w, (y1 + y2) / 2 / h
                if not in_poly(self.cfg["plate_polygon"], cx, cy) or self.is_static(None, cx, cy): continue
                pw, ph = x2 - x1, y2 - y1
                if pw < 12 or ph < 6: continue
                crop = img_bgr[max(0, y1 - ph // 8):min(h, y2 + ph // 8), max(0, x1 - pw // 10):min(w, x2 + pw // 10)]
                if crop.size == 0: continue
                rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
                reads = []
                for name, r in self.ocrs:
                    try:
                        p = r.run(rgb, return_confidence=True)[0]
                        cp = getattr(p, "char_probs", None)
                        conf = float(np.min(cp)) if cp is not None and len(cp) else 0.5   # weakest character
                        reads.append({"engine": name, "text": norm(p.plate), "conf": conf, "region": getattr(p, "region", None)})
                    except Exception:
                        continue
                if not reads: continue
                best = max(reads, key=lambda r: r["conf"])
                agree = sum(1 for r in reads if r["text"] == best["text"])
                big = cv2.resize(crop, None, fx=max(1.0, 480.0 / crop.shape[1]), fy=max(1.0, 480.0 / crop.shape[1]), interpolation=cv2.INTER_CUBIC)
                out.append({"text": best["text"], "conf": round(best["conf"] * (1.0 if agree > 1 else 0.85), 3), "crop": big,
                            "region": best["region"], "det_conf": round(dconf, 3),
                            "box": [x1, y1, pw, ph], "engines": reads, "height_px": ph})
        return out

# ------------------------------------------------------------------ VLM
VLM_SCHEMA = {
    "type": "object",
    "properties": {
        "plate": {"type": ["string", "null"]}, "plate_region": {"type": ["string", "null"]},
        "unit_number": {"type": ["string", "null"]}, "trailer_number": {"type": ["string", "null"]},
        "dot_number": {"type": ["string", "null"]}, "company": {"type": ["string", "null"]},
        "vehicle_type": {"type": ["string", "null"]}, "confidence": {"type": "number"}
    },
    "required": ["plate", "plate_region", "unit_number", "trailer_number", "dot_number", "company", "vehicle_type", "confidence"]
}
VLM_PROMPT = ("You are reading identifiers off the vehicle in the FOREGROUND drive lane of a truck-yard gate camera "
              "(the largest, closest vehicle). Ignore cars parked behind the fence, building signs and on-screen timestamps. "
              "Return ONLY JSON with these keys: plate (licence plate characters exactly as printed, no spaces), plate_region "
              "(province/state if printed, e.g. Alberta, Ontario), unit_number (the truck/tractor fleet number, usually large "
              "digits on the hood, cab side or bumper), trailer_number (the trailer's fleet number if a trailer is visible), "
              "dot_number (USDOT/DOT, MC, CVOR or NSC number with its prefix), company (carrier name painted on the vehicle), "
              "vehicle_type (e.g. tractor, tractor with trailer, straight truck, pickup, car), confidence (0-1). "
              "Use null for anything not clearly legible. Never guess characters you cannot read.")

PLATE_SCHEMA = {"type": "object", "properties": {"plate": {"type": ["string", "null"]}, "plate_region": {"type": ["string", "null"]},
                "confidence": {"type": "number"}}, "required": ["plate", "plate_region", "confidence"]}
PLATE_PROMPT = ("This is a close-up of one vehicle licence plate. Return ONLY JSON: plate = the registration characters exactly as "
                "printed (letters and digits, no spaces or dashes; the digit zero and letter O differ - read carefully), "
                "plate_region = the province or state printed on the plate (use the slogan too, e.g. 'Wild Rose Country' = Alberta, "
                "'Yours to Discover' = Ontario), confidence 0-1. Use null for anything not legible.")

class _Resp:
    def __init__(self, d): self.d = d
    def json(self): return self.d
def _vlm_post(cfg, body):
    cdir = os.environ.get("CAMOCR_VLM_CACHE"); p = None
    if cdir:
        import hashlib
        p = os.path.join(cdir, hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest() + ".json")
        if os.path.exists(p):
            try: return _Resp(json.load(open(p)))
            except Exception: pass
    r = requests.post(cfg["ollama_url"] + "/api/chat", json=body, timeout=cfg["vlm_timeout_s"])
    d = r.json()
    if p and isinstance(d, dict) and d.get("message"):
        os.makedirs(cdir, exist_ok=True)
        with open(p, "w") as f: json.dump({"message": {"content": d["message"].get("content", "")}}, f)
    return _Resp(d)

def parse_json(txt):
    try: return json.loads(txt)
    except Exception:
        m = re.search(r"\{.*\}", txt or "", re.S)
        if m: return json.loads(m.group(0))
        raise

REGION_MAP = {"WILD ROSE COUNTRY": "Alberta", "AB": "Alberta", "YOURS TO DISCOVER": "Ontario", "ON": "Ontario", "ONT": "Ontario",
              "JE ME SOUVIENS": "Quebec", "QC": "Quebec", "BEAUTIFUL BRITISH COLUMBIA": "British Columbia", "BC": "British Columbia",
              "LAND OF LIVING SKIES": "Saskatchewan", "SK": "Saskatchewan", "FRIENDLY MANITOBA": "Manitoba", "MB": "Manitoba"}
def canon_region(s):
    if not s: return None
    u = re.sub(r"[^A-Z ]", "", str(s).upper()).strip()
    for k, v in REGION_MAP.items():
        if u == k or k in u and len(k) > 3: return v
    return str(s).strip().title()

CARRIERS_PATH = os.path.join(HOME, "carriers_seen.json")       # names seen before (auto)
CARRIER_MAP_PATH = os.path.join(HOME, "carriers.json")       # user-maintained mapping
CARRIER_MAP_TEMPLATE = {"_help": "Fill in to name the carrier when it is not readable. by_unit_prefix: longest matching prefix of the "
                        "unit number wins (e.g. '605C': 'Charger Logistics'); by_dot: DOT/NSC/CVOR digits; by_plate: exact plate; "
                        "names: official spellings that reads are snapped to.",
                        "by_unit_prefix": {}, "by_dot": {}, "by_plate": {}, "names": []}
def carrier_map():
    try:
        d = json.load(open(CARRIER_MAP_PATH))
        if "by_unit_prefix" not in d: raise ValueError
        return d
    except FileNotFoundError:
        with open(CARRIER_MAP_PATH, "w") as f: json.dump(CARRIER_MAP_TEMPLATE, f, indent=2)
    except Exception:
        pass
    return dict(CARRIER_MAP_TEMPLATE)
def _carriers():
    d = {}
    try: d = json.load(open(CARRIERS_PATH))
    except Exception: pass
    for n in carrier_map().get("names", []): d.setdefault(n, 99)
    return d
def carrier_from_map(rec):
    m = carrier_map()
    u = norm(rec.get("unit_number"))
    if u:
        best = max([p for p in m.get("by_unit_prefix", {}) if u.startswith(norm(p))], key=len, default=None)
        if best: return m["by_unit_prefix"][best], "map:unit_prefix"
    if u:
        for pat, name in m.get("by_unit_regex", {}).items():
            try:
                if re.fullmatch(pat, u, re.I): return name, "map:unit_regex"
            except re.error: pass
    for dot, name in m.get("by_dot", {}).items():
        if norm(dot) and norm(dot) in norm(rec.get("dot_number")): return name, "map:dot"
    p = norm(rec.get("plate"))
    if p and p in {norm(k): v for k, v in m.get("by_plate", {}).items()}:
        return {norm(k): v for k, v in m["by_plate"].items()}[p], "map:plate"
    return None, None

GENERIC = {"LOGISTICS", "TRANSPORT", "TRANSPORTATION", "TRUCKING", "FREIGHT", "LINES", "EXPRESS", "CARRIERS", "CANADA",
           "INC", "LTD", "LLC", "CORP", "COMPANY", "GROUP", "SERVICES", "THE", "AND"}
OVERLAY_DEFAULT = [[0.0, 0.0, 0.24, 0.055]]          # burned-in camera clock / LPV result text (top-left on every gate camera)
def mask_overlay(crop, region, cfg=None):
    """Grey out the camera's burned-in overlay (clock, LPV plate text) inside a crop taken at region (fractions of the frame)."""
    boxes = (cfg or {}).get("overlay_boxes", OVERLAY_DEFAULT) or []
    x0, y0, x1, y1 = region; H, W = crop.shape[:2]; out = crop
    for b in boxes:
        ix0, iy0, ix1, iy1 = max(x0, b[0]), max(y0, b[1]), min(x1, b[2]), min(y1, b[3])
        if ix1 <= ix0 or iy1 <= iy0: continue
        if out is crop: out = crop.copy()
        px0 = int((ix0 - x0) / max(1e-6, x1 - x0) * W); px1 = int(np.ceil((ix1 - x0) / max(1e-6, x1 - x0) * W))
        py0 = int((iy0 - y0) / max(1e-6, y1 - y0) * H); py1 = int(np.ceil((iy1 - y0) / max(1e-6, y1 - y0) * H))
        out[py0:py1, px0:px1] = 127
    return out
def mask_overlay_full(img, cfg=None):
    return mask_overlay(img, (0.0, 0.0, 1.0, 1.0), cfg)
def company_supported(name, tokens):
    """True when a distinctive word of the company name was also read by Apple Vision (fuzzy)."""
    import difflib
    words = [w for w in re.findall(r"[A-Z]{3,}", (name or "").upper()) if w not in GENERIC]
    toks = set()
    for t in tokens:
        toks |= set(re.findall(r"[A-Z]{3,}", t.upper()))
    for w in words:
        for t in toks:
            if difflib.SequenceMatcher(None, w, t).ratio() >= 0.8 or (len(w) >= 5 and (w in t or t in w) and len(t) >= 4): return True
    return False

class VisionOCR:
    """Apple Vision text recogniser (the vocr helper), used to cross-check VLM company names."""
    def __init__(self, exe=os.path.join(HOME, "vocr")):
        import subprocess, tempfile
        self.p = subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.dir = tempfile.mkdtemp(prefix="camocr-vision-"); self.lock = threading.Lock(); self.n = 0
    def texts(self, img_bgr):
        with self.lock:
            self.n += 1; p = os.path.join(self.dir, "v%d.jpg" % self.n)
            cv2.imwrite(p, img_bgr, [cv2.IMWRITE_JPEG_QUALITY, 95])
            try:
                self.p.stdin.write(p + "\n"); self.p.stdin.flush()
                d = json.loads(self.p.stdout.readline())
                return [i["text"] for i in d.get("items", []) if i.get("conf", 0) >= 0.3]
            except Exception:
                return []
            finally:
                try: os.unlink(p)
                except Exception: pass
def _vision_items(self, img_bgr):
    with self.lock:
        self.n += 1; p = os.path.join(self.dir, "v%d.jpg" % self.n)
        cv2.imwrite(p, img_bgr, [cv2.IMWRITE_JPEG_QUALITY, 95])
        try:
            self.p.stdin.write(p + "\n"); self.p.stdin.flush()
            d = json.loads(self.p.stdout.readline())
            return [i for i in d.get("items", []) if i.get("conf", 0) >= 0.3]
        except Exception:
            return []
        finally:
            try: os.unlink(p)
            except Exception: pass
VisionOCR.items = _vision_items

class EasyOCRBackend:
    """Portable text OCR backend (CUDA when available). items() returns the same shape as the Apple Vision helper:
    [{text, conf, x, y, w, h}] with x/y/w/h as fractions of the image, origin top-left."""
    def __init__(self, cfg):
        import easyocr
        self.r = easyocr.Reader(["en"], gpu=bool(cfg.get("text_ocr_gpu", True)), verbose=False); self.lock = threading.Lock()
    def items(self, img_bgr):
        h, w = img_bgr.shape[:2]; out = []
        with self.lock: res = self.r.readtext(img_bgr)
        for box, text, conf in res:
            xs = [p[0] for p in box]; ys = [p[1] for p in box]
            if conf >= 0.3: out.append({"text": text, "conf": float(conf), "x": min(xs) / w, "y": min(ys) / h, "w": (max(xs) - min(xs)) / w, "h": (max(ys) - min(ys)) / h})
        return out
    def texts(self, img_bgr): return [i["text"] for i in self.items(img_bgr)]
class PaddleOCRBackend(EasyOCRBackend):
    def __init__(self, cfg):
        from paddleocr import PaddleOCR
        self.r = PaddleOCR(use_angle_cls=True, lang="en", show_log=False); self.lock = threading.Lock()
    def items(self, img_bgr):
        h, w = img_bgr.shape[:2]; out = []
        with self.lock: res = self.r.ocr(img_bgr, cls=True) or [[]]
        for box, (text, conf) in (res[0] or []):
            xs = [p[0] for p in box]; ys = [p[1] for p in box]
            if conf >= 0.3: out.append({"text": text, "conf": float(conf), "x": min(xs) / w, "y": min(ys) / h, "w": (max(xs) - min(xs)) / w, "h": (max(ys) - min(ys)) / h})
        return out
class RapidOCRBackend(EasyOCRBackend):
    """PP-OCR det+rec models through ONNX Runtime (CPU here; CUDAExecutionProvider with onnxruntime-gpu on the server)."""
    def __init__(self, cfg):
        from rapidocr_onnxruntime import RapidOCR
        self.r = None
        if cfg.get("rapid_cuda"):                       # server: PP-OCR det/cls/rec on the GPU (needs onnxruntime-gpu)
            try: self.r = RapidOCR(det_use_cuda=True, cls_use_cuda=True, rec_use_cuda=True)
            except Exception: self.r = None
        self.r = self.r or RapidOCR(); self.lock = threading.Lock()
    def items(self, img_bgr):
        h, w = img_bgr.shape[:2]; out = []
        with self.lock: res, _ = self.r(img_bgr)
        for box, text, conf in (res or []):
            xs = [p[0] for p in box]; ys = [p[1] for p in box]
            if float(conf) >= 0.3: out.append({"text": text, "conf": float(conf), "x": min(xs) / w, "y": min(ys) / h, "w": (max(xs) - min(xs)) / w, "h": (max(ys) - min(ys)) / h})
        return out
def _plate_formats():
    try: return json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "plate_formats.json")))["formats"]
    except Exception: return {}
PLATE_FORMATS = _plate_formats()
def format_regions(plate):
    p = re.sub(r"[^0-9A-Z]", "", str(plate or "").upper())
    return [r for r, fs in PLATE_FORMATS.items() if any(re.fullmatch(x, p) for x in fs)]
PROVINCES_BASE = {"Ontario", "Quebec", "Manitoba", "Alberta", "Saskatchewan", "British Columbia", "Nova Scotia", "New Brunswick",
             "Newfoundland", "Prince Edward Island", "Michigan", "New York", "Ohio", "Illinois", "Texas", "Indiana", "Pennsylvania", "California"}
PROVINCES = set(PROVINCES_BASE) | set(PLATE_FORMATS)
def make_text_ocr(cfg):
    """Swappable scene-text OCR used to verify unit / trailer / DOT / company: 'apple' (macOS Vision helper, test box),
    'paddle' or 'easyocr' (Windows / Linux, CUDA), 'none'. 'auto' = apple on macOS, else paddle, else easyocr."""
    want = cfg.get("text_ocr", "auto"); import platform
    order = {"auto": (["apple"] if platform.system() == "Darwin" else []) + ["paddle", "easyocr"]}.get(want, [want])
    for b in order:
        try:
            if b == "apple": return VisionOCR()
            if b == "paddle": return PaddleOCRBackend(cfg)
            if b == "easyocr": return EasyOCRBackend(cfg)
            if b == "rapid": return RapidOCRBackend(cfg)
        except Exception as e:
            print("text OCR backend %s unavailable: %r" % (b, e)[:160])
    return None

def normalise_company(name, cfg=None):
    """Snap a read to a carrier seen before (carriers.json) when it is a near match."""
    import difflib
    if not name: return name
    known = _carriers(); key = re.sub(r"[^A-Z0-9 ]", "", name.upper()).strip()
    best, score = None, 0
    for k in known:
        r = difflib.SequenceMatcher(None, key, re.sub(r"[^A-Z0-9 ]", "", k.upper())).ratio()
        if r > score: best, score = k, r
    return best if best and score >= 0.82 else name.strip()
def remember_company(name):
    try:
        d = _carriers(); d[name] = d.get(name, 0) + 1
        with open(CARRIERS_PATH, "w") as f: json.dump(d, f, indent=1)
    except Exception: pass

def canon_plate(s):
    return (s or "").replace("O", "0").replace("I", "1")

TRAILER_SCHEMA = {"type": "object", "properties": {
    "trailer_visible": {"type": "boolean"}, "trailer_number": {"type": ["string", "null"]},
    "trailer_number_location": {"type": ["string", "null"]}, "company": {"type": ["string", "null"]},
    "confidence": {"type": "number"}}, "required": ["trailer_visible", "trailer_number", "trailer_number_location", "company", "confidence"]}
TRAILER_PROMPT = ("Full-resolution crop from a truck-yard gate camera. Look ONLY at the semi-trailer / container / box body "
                  "(not the tractor cab). trailer_visible = is a trailer body in view. trailer_number = the trailer's own fleet "
                  "or equipment number as printed on the trailer nose, side or rear (often digits plus letters, e.g. '53124', 'TR 5312', "
                  "'12345MH', or a container ID like 'ABCU 123456 7'; on trailer noses it is frequently printed VERTICALLY, one "
                  "character per line, down the front corner post - read it top to bottom). It is NOT the tractor's unit number on the cab/hood, NOT a "
                  "USDOT/MC/CVOR number, NOT a phone number, NOT a trailer length like 53'. trailer_number_location = where you read "
                  "it (nose/side/rear/door). company = the carrier or leasing company NAME painted on the trailer, exactly as "
                  "printed (a business name, not a slogan, web address or phone number). confidence 0-1. Use null for anything not clearly legible; never guess digits.")
COMPANY_PROMPT = ("Crop of a truck at a yard gate. TRANSCRIBE the carrier/company name that is literally painted or decaled "
                  "on the truck itself (cab door, cab side, sleeper, hood or trailer side), letter for letter, exactly as you can "
                  "read it. Do NOT infer, complete or guess a name from logos, colours, context or partial letters; do NOT use "
                  "building signs or anything not on the vehicle; do NOT return slogans, cities, phone numbers, web addresses or "
                  "the truck manufacturer (Freightliner, Volvo, Kenworth, Peterbilt, International, Mack, Western Star). If no "
                  "company name is fully legible return company = null. Return ONLY JSON: company, location (where on the "
                  "vehicle), confidence 0-1.")
COMPANY_SCHEMA = {"type": "object", "properties": {"company": {"type": ["string", "null"]}, "location": {"type": ["string", "null"]},
                  "confidence": {"type": "number"}}, "required": ["company", "location", "confidence"]}

SMALL_PROMPT = "Truck cab door. Return JSON: unit_number (large fleet number), company (carrier name painted on the door), null if not readable."
SMALL_SCHEMA = {"type": "object", "properties": {"unit_number": {"type": ["string", "null"]}, "company": {"type": ["string", "null"]}}, "required": ["unit_number", "company"]}
TYPE_PROMPT = "Vehicle in the foreground lane. Return JSON vehicle_type."
TYPE_SCHEMA = {"type": "object", "properties": {"vehicle_type": {"type": "string", "enum": ["car", "suv", "pickup truck", "van",
               "semi truck without trailer", "semi truck with trailer", "box truck", "tank truck", "tow truck", "bus"]}}, "required": ["vehicle_type"]}
TYPE_MAP = {"semi truck without trailer": "tractor (no trailer)", "semi truck with trailer": "tractor with trailer", "box truck": "straight truck",
            "tank truck": "straight truck (tanker)", "pickup truck": "pickup"}
class VLM:
    def __init__(self, cfg):
        self.cfg = cfg; self.model = None
    def ask(self, img_bgr, prompt, schema, max_side=None, num_predict=2048, model=None):
        m = model or self.pick_model()
        if not m: return None
        if max_side:
            s = max_side / max(img_bgr.shape[:2])
            if s < 1: img_bgr = cv2.resize(img_bgr, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
        ok, jpg = cv2.imencode(".jpg", img_bgr, [cv2.IMWRITE_JPEG_QUALITY, 93])
        body = {"model": m, "stream": False, "format": schema, "keep_alive": "60m",
                "options": {"temperature": 0, "num_ctx": int(self.cfg.get("vlm_num_ctx", 4096)), "num_batch": int(self.cfg.get("vlm_num_batch", 256)), "num_gpu": int(self.cfg.get("vlm_num_gpu", 0)), "num_thread": int(self.cfg.get("vlm_num_thread", 8)), "num_predict": num_predict},
                "messages": [{"role": "user", "content": prompt, "images": [base64.b64encode(jpg.tobytes()).decode()]}]}
        t = time.time()
        try:
            r = _vlm_post(self.cfg, body)
            d = parse_json(r.json().get("message", {}).get("content", "")); d["_secs"] = round(time.time() - t, 1); return d
        except Exception as e:
            return {"_error": type(e).__name__, "_secs": round(time.time() - t, 1)}
    def read_plate(self, crop_bgr):
        m = self.pick_model()
        if not m: return None
        ok, jpg = cv2.imencode(".jpg", crop_bgr, [cv2.IMWRITE_JPEG_QUALITY, 95])
        body = {"model": m, "stream": False, "format": PLATE_SCHEMA, "keep_alive": "60m",
                "options": {"temperature": 0, "num_ctx": int(self.cfg.get("vlm_num_ctx", 4096)), "num_batch": int(self.cfg.get("vlm_num_batch", 256)), "num_gpu": int(self.cfg.get("vlm_num_gpu", 0)), "num_thread": int(self.cfg.get("vlm_num_thread", 8)), "num_predict": 2048},
                "messages": [{"role": "user", "content": PLATE_PROMPT, "images": [base64.b64encode(jpg.tobytes()).decode()]}]}
        t = time.time()
        try:
            r = _vlm_post(self.cfg, body)
            d = parse_json(r.json().get("message", {}).get("content", "")); d["_secs"] = round(time.time() - t, 1); return d
        except Exception as e:
            return {"_error": type(e).__name__, "_secs": round(time.time() - t, 1)}
    def pick_model(self):
        if self.model: return self.model
        try:
            tags = requests.get(self.cfg["ollama_url"] + "/api/tags", timeout=5).json().get("models", [])
            names = {m.get("name") for m in tags}
            for m in (self.cfg["vlm_model"], self.cfg["vlm_fallback_model"]):
                if m in names or (m + ":latest") in names: self.model = m; return m
        except Exception:
            return None
        return None
    def read(self, img_bgr, box=None):
        m = self.pick_model()
        if not m: return None
        h, w = img_bgr.shape[:2]
        x0, y0, x1, y1 = box or self.cfg["vlm_box"]
        crop = img_bgr[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)]
        s = self.cfg["vlm_max_side"] / max(crop.shape[:2])
        if s < 1: crop = cv2.resize(crop, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
        ok, jpg = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 92])
        body = {"model": m, "stream": False, "format": VLM_SCHEMA, "keep_alive": "60m", 
                "options": {"temperature": 0, "num_ctx": int(self.cfg.get("vlm_num_ctx", 4096)), "num_batch": int(self.cfg.get("vlm_num_batch", 256)), "num_gpu": int(self.cfg.get("vlm_num_gpu", 0)), "num_thread": int(self.cfg.get("vlm_num_thread", 8)), "num_predict": 3072},
                "messages": [{"role": "user", "content": VLM_PROMPT, "images": [base64.b64encode(jpg.tobytes()).decode()]}]}
        t = time.time()
        try:
            r = _vlm_post(self.cfg, body)
            txt = r.json().get("message", {}).get("content", "")
            d = parse_json(txt)
            d["_secs"] = round(time.time() - t, 1); d["_model"] = m
            return d
        except Exception as e:
            return {"_error": type(e).__name__, "_secs": round(time.time() - t, 1)}

# ------------------------------------------------------------------ fusion
PLATE_RE_OK = re.compile(r"^[A-Z0-9]{4,8}$")
def clean_field(v, kind):
    if v is None: return None
    s = str(v).strip()
    if s.lower() in ("", "null", "none", "n/a", "unknown", "not visible"): return None
    if kind in ("plate", "unit_number", "trailer_number"):
        n = norm(s)
        if len(n) < (4 if kind in ("plate", "trailer_number") else 2) or len(n) > 12: return None
        if kind != "plate" and not re.search(r"\d", n): return None
        return n
    if kind == "region":
        return canon_region(s)
    if kind == "dot_number":
        n = re.sub(r"\s+", " ", s.upper()).strip()
        return n if re.search(r"\d{4,}", n) else None
    return s[:60]

def vote(cands):
    """cands: list of (value, weight, source). Returns (value, score 0-1, support list)."""
    agg = collections.defaultdict(float); src = collections.defaultdict(set); total = 0.0
    for v, wgt, s in cands:
        if not v: continue
        agg[v] += wgt; src[v].add(s); total += wgt
    if not agg: return None, 0.0, []
    # merge near-identical strings (1 char diff) into the stronger one
    keys = sorted(agg, key=lambda k: -agg[k])
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            if b in agg and a in agg and len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1:
                agg[a] += agg.pop(b) * 0.7; src[a] |= src.pop(b)
    best = max(agg, key=agg.get)
    share = agg[best] / total if total else 0                 # how dominant the winner is
    n = sum(1 for v, w, s in cands if v and (v == best or (len(v) == len(best) and sum(x != y for x, y in zip(v, best)) <= 1)))
    top = max([w for v, w, s in cands if v == best] or [0])   # strongest single supporting read
    conf = share * min(1.0, top / 0.8) * (1.0 if (n >= 2 or len(src[best]) >= 2) else 0.8)
    if len(src[best]) >= 2: conf = min(0.99, conf + 0.1)      # independent engines agree
    return best, round(min(conf, 0.99), 2), sorted(src[best])

class Fuser:
    def __init__(self, cfg): self.cfg = cfg
    def fuse(self, frames):
        """frames: list of dicts {plates:[...], vlm:{...}|None, sharp:float}"""
        pc, rc, uc, tc, dc, cc, vc = [], [], [], [], [], [], []
        for i, f in enumerate(frames):
            for p in f.get("plates", []):
                if len(p["text"]) >= self.cfg["plate_min_len"]:
                    w = p["conf"] * (0.6 + 0.4 * min(1.0, p["height_px"] / 40.0))
                    pc.append((p["text"], w, "plate-ocr"))
            for pv in f.get("vlm_plates", []):
                if pv and "_error" not in pv:
                    c = float(pv.get("confidence") or 0.5)
                    pc.append((clean_field(pv.get("plate"), "plate"), 0.6 * c, "vlm-plate"))
                    rc.append((clean_field(pv.get("plate_region"), "region"), 1.5 * c, "vlm-plate"))
            v = f.get("vlm") or {}
            if v and "_error" not in v:
                c = float(v.get("confidence") or 0.5)
                pc.append((clean_field(v.get("plate"), "plate"), 0.4 * c, "vlm"))
                rc.append((clean_field(v.get("plate_region"), "region"), c, "vlm"))
                uc.append((clean_field(v.get("unit_number"), "unit_number"), c, "vlm"))
                tc.append((clean_field(v.get("trailer_number"), "trailer_number"), c, "vlm"))
                dc.append((clean_field(v.get("dot_number"), "dot_number"), c, "vlm"))
                cc.append((clean_field(v.get("company"), "company"), c, "vlm"))
                vc.append((clean_field(v.get("vehicle_type"), "vehicle_type"), c, "vlm"))
        for f in frames:
            tv = f.get("vlm_trailer") or {}
            if tv and "_error" not in tv and tv.get("trailer_visible"):
                c = float(tv.get("confidence") or 0.5)
                tc.append((clean_field(tv.get("trailer_number"), "trailer_number"), 1.2 * c, "vlm-trailer"))
                cc.append((clean_field(tv.get("company"), "company"), c, "vlm-trailer"))
            cv_ = f.get("vlm_company") or {}
            if cv_ and "_error" not in cv_:
                cc.append((clean_field(cv_.get("company"), "company"), 1.2 * float(cv_.get("confidence") or 0.5), "vlm-company"))
        # the scene VLM call often mixes up trailer numbers; weight it down
        tc = [(v, (w * 0.4 if s == "vlm" else w), s) for v, w, s in tc]
        bad = set(norm(x) for x in self.cfg.get("placeholder_plates", []))
        pc = [(v, w, s) for v, w, s in pc if v and norm(v) not in bad]
        if not any(s in ("plate-ocr", "vlm-plate") for v, w, s in pc):
            pc = []          # no plate was physically detected: don't trust a scene-VLM plate (hallucination risk)
        cc = [(v, (w * 0.3 if s == "vlm" else w), s) for v, w, s in cc if v]   # scene call may pick up building signs
        cc = [(normalise_company(v, self.cfg), w, s) for v, w, s in cc]
        # group company spellings whose distinctive word is similar ("Charge" / "Charger" / "dCharger" / "Charger Logistics Inc.")
        import difflib
        def ckey(v):
            ws = [x for x in re.findall(r"[A-Z]{3,}", v.upper()) if x not in GENERIC]
            return ws[0] if ws else v.upper()
        groups = collections.defaultdict(list)
        for v, w, s in cc:
            k = ckey(v)
            hit = next((g for g in groups if difflib.SequenceMatcher(None, g, k).ratio() >= 0.8 or (len(k) >= 5 and len(g) >= 5 and (g in k or k in g))), None)
            groups[hit or k].append((v, w, s))
        cc2 = []
        for k, items in groups.items():
            full = max(items, key=lambda x: (sum(1 for y in items if y[0] == x[0]), len(x[0])))[0]
            cc2 += [(full, w, s) for v, w, s in items]
        cc = cc2
        # VLM plate strings that only differ from a plate-OCR read by O/0 or I/1 take the plate-OCR spelling
        ocr_plates = {canon_plate(v): v for v, w, s in pc if s == "plate-ocr" and v}
        pc = [(ocr_plates.get(canon_plate(v), v) if v else v, w, s) for v, w, s in pc]
        rec = {}
        for key, cands in (("plate", pc), ("plate_region", rc), ("unit_number", uc), ("trailer_number", tc),
                           ("dot_number", dc), ("company", cc), ("vehicle_type", vc)):
            val, conf, srcs = vote(cands)
            if val and conf < self.cfg["min_field_conf"] and key in ("unit_number", "trailer_number", "dot_number"): val = None
            rec[key] = val; rec[key + "_conf"] = conf if val else None; rec[key + "_src"] = srcs if val else []
        tn = rec.get("trailer_number") or ""
        dots = re.findall(r"\d{5,}", rec.get("dot_number") or "")
        if tn and any(len(set(re.findall(r"\d{5}", tn)) & set(d[i:i + 5] for i in range(len(d) - 4))) for d in dots):
            tn = rec["trailer_number"] = None; rec["trailer_number_conf"] = None; rec["trailer_number_src"] = []   # it was a DOT/NSC number
        if rec.get("trailer_number") and rec["trailer_number"] == rec.get("unit_number"):
            rec["trailer_number"] = None; rec["trailer_number_conf"] = None; rec["trailer_number_src"] = []
        if rec.get("company") and (rec.get("company_conf") or 0) < 0.3:
            rec["company"] = None; rec["company_conf"] = None; rec["company_src"] = []
        return rec

# ------------------------------------------------------------------ vehicles: detection, tracking, per-vehicle split
VEH_CLASSES = {2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}
def iou(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0])); iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1])); i = ix * iy
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - i
    return i / u if u > 0 else 0.0
def inside_box(b, x, y, pad=0.0):
    pw, ph = (b[2] - b[0]) * pad, (b[3] - b[1]) * pad
    return b[0] - pw <= x <= b[2] + pw and b[1] - ph <= y <= b[3] + ph
CAR_RE = re.compile(r"(?<![a-z])(car|sedan|suv|hatchback|wagon|minivan|van|pickup|pick-up|coupe|crossover|jeep|compact|suv/crossover)(?![a-z])", re.I)
TRUCKISH_RE = re.compile(r"tractor|semi|straight|trailer|box truck|cargo|dump|18|heavy|freight|tanker|flatbed", re.I)
def car_like(vtype):
    t = (vtype or "").strip()
    return bool(t) and bool(CAR_RE.search(t)) and not TRUCKISH_RE.search(t)

class VehicleDetector:
    """COCO YOLO vehicle detector (ultralytics, CPU, ~0.1 s per 4K frame at 1280 px)."""
    def __init__(self, cfg):
        self.cfg = cfg; self.model = None; self.lock = threading.Lock(); self.failed = False
    def device(self):
        d = self.cfg.get("vehicle_device", "auto")
        if d != "auto": return d
        try:
            import torch
            return "cuda:0" if torch.cuda.is_available() else "cpu"
        except Exception: return "cpu"
    def detect(self, img_bgr):
        if self.failed: return []
        with self.lock:
            try:
                if self.model is None:
                    from ultralytics import YOLO
                    p = self.cfg.get("vehicle_model", "models/yolo11s.pt")
                    self.model = YOLO(p if os.path.isabs(p) else os.path.join(HOME, p))
                r = self.model.predict(img_bgr, imgsz=self.cfg.get("vehicle_imgsz", 1280), conf=self.cfg.get("vehicle_conf", 0.30),
                                       classes=[2, 3, 5, 7], verbose=False, device=self.device())[0]
            except Exception as e:
                print("vehicle detector unavailable:", repr(e)[:120]); self.failed = True; return []
        out = []
        for b in r.boxes:
            x1, y1, x2, y2 = [round(v, 4) for v in b.xyxyn[0].tolist()]
            out.append({"box": [x1, y1, x2, y2], "cls": VEH_CLASSES.get(int(b.cls), "car"), "conf": round(float(b.conf), 3)})
        out.sort(key=lambda v: -v["conf"]); keep = []
        for v in out:
            if all(iou(v["box"], k["box"]) < 0.7 for k in keep): keep.append(v)
        return keep

def mark_vehicles(fr, dd, w, h, min_active=0.30):
    """Keep only vehicles that differ from the empty-lane background (parked cars drop out) and attribute each plate to a vehicle box."""
    vs = []
    for v in fr.get("vehicles_raw") or []:
        x1, y1, x2, y2 = v["box"]
        if (x2 - x1) * (y2 - y1) < 0.006: continue
        act = 1.0
        if dd is not None:
            reg = dd[int(y1 * 270):max(int(y1 * 270) + 1, int(y2 * 270)), int(x1 * 480):max(int(x1 * 480) + 1, int(x2 * 480))]
            act = float(reg.mean()) if reg.size else 0.0
            if act < min_active: continue
        vs.append(dict(v, active=round(act, 2)))
    fr["vehicles"] = vs
    for p in fr.get("plates", []):
        x, y, bw, bh = p["box"]; cx, cy = (x + bw / 2) / w, (y + bh / 2) / h
        cand = [(((v["box"][2] - v["box"][0]) * (v["box"][3] - v["box"][1])), i) for i, v in enumerate(vs) if inside_box(v["box"], cx, cy, 0.04)]
        if cand: p["v"] = min(cand)[1]; continue
        best, bd = None, 0.10                           # plate just outside a box (cropped bumper): nearest box within 10% of the frame
        for i, v in enumerate(vs):
            b = v["box"]; dx = max(b[0] - cx, 0, cx - b[2]); dy = max(b[1] - cy, 0, cy - b[3]); d = (dx * dx + dy * dy) ** 0.5
            if d < bd: best, bd = i, d
        p["v"] = best

def track_vehicles(frames):
    """Greedy IoU tracking of active vehicle boxes over the frames of a pass. Sets fr['tracks'] = {tid: box} and plate['tid']."""
    tracks = []
    for j, f in frames:
        idx = f["idx"]; vs = f.get("vehicles") or []; f["tracks"] = {}
        cands = []
        for vi, v in enumerate(vs):
            for t in tracks:
                if idx - t["lastidx"] > 4: continue
                i = iou(v["box"], t["last"])
                if i < 0.15:
                    dcx = abs((v["box"][0] + v["box"][2]) / 2 - (t["last"][0] + t["last"][2]) / 2); dcy = abs((v["box"][1] + v["box"][3]) / 2 - (t["last"][1] + t["last"][3]) / 2)
                    if dcx > 0.10 or dcy > 0.10: continue
                    i = 0.1
                cands.append((i, vi, t))
        cands.sort(key=lambda c: -c[0]); uv, ut = set(), set()
        for i, vi, t in cands:
            if vi in uv or id(t) in ut: continue
            uv.add(vi); ut.add(id(t)); vs[vi]["tid"] = t["id"]
        for vi, v in enumerate(vs):
            if vi not in uv:
                t = {"id": len(tracks), "last": v["box"], "lastidx": idx, "frames": {}, "cls": collections.Counter()}; tracks.append(t); v["tid"] = t["id"]
        for v in vs:
            t = tracks[v["tid"]]; t["last"] = v["box"]; t["lastidx"] = idx; t["frames"][idx] = v["box"]; t["cls"][v["cls"]] += 1; f["tracks"][t["id"]] = v["box"]
        for p in f.get("plates", []):
            p["tid"] = vs[p["v"]]["tid"] if p.get("v") is not None and p["v"] < len(vs) else None
    return [t for t in tracks if len(t["frames"]) >= 2]

def split_vehicles(frames, cfg):
    """Separate vehicles that share one pass (queued cars): every distinct plate track on a distinct vehicle track is one vehicle.
    Returns a list of per-vehicle frame lists, or None when the pass holds a single vehicle."""
    pm = cfg.get("presence_min", 0.04)
    tracks = track_vehicles(frames); tmap = {t["id"]: t for t in tracks}
    if len(tracks) < 2: return None
    clusters = []
    for j, f in frames:
        for p in f.get("plates", []):
            if p["conf"] < 0.6 or len(p["text"]) < 4 or p.get("tid") not in tmap: continue
            c = next((c for c in clusters if lev(p["text"], c["rep"]) <= 1), None)
            if c is None: c = {"rep": p["text"], "texts": collections.Counter(), "idx": set(), "tids": collections.Counter()}; clusters.append(c)
            c["texts"][p["text"]] += 1; c["idx"].add(f["idx"]); c["tids"][p["tid"]] += 1; c["rep"] = c["texts"].most_common(1)[0][0]
    clusters = [c for c in clusters if len(c["idx"]) >= 2]
    groups = {}
    for c in clusters:
        tid = c["tids"].most_common(1)[0][0]
        groups.setdefault(tid, []).append(c)
    if len(groups) < 2: return None
    order = sorted(groups, key=lambda t: min(tmap[t]["frames"]))
    # two "vehicles" whose plates differ by <= 2 characters are one vehicle seen as two tracks
    reps = {t: groups[t][0]["rep"] for t in order}
    for a in order:
        for b in order:
            if a < b and a in groups and b in groups and sum(x != y for x, y in zip(reps[a], reps[b])) + abs(len(reps[a]) - len(reps[b])) <= 2: return None
    segs = []
    for gi, tid in enumerate(order):
        t = tmap[tid]; others = set(order) - {tid}; last = max(t["frames"])
        nxt = min(tmap[order[gi + 1]]["frames"]) if gi + 1 < len(order) else 10 ** 9
        texts = [c["rep"] for c in groups[tid]]
        seg = []
        for j, f in frames:
            idx = f["idx"]; own = tid in f["tracks"]
            tail = idx > last and idx < nxt and f.get("presence", 1) >= pm and not any(o in f["tracks"] for o in others)
            if not own and not tail: continue
            f2 = dict(f)
            f2["plates"] = [p for p in f["plates"] if p.get("tid") == tid or (p.get("tid") is None and any(lev(p["text"], x) <= 1 for x in texts))]
            f2["vbox"] = f["tracks"].get(tid); f2["ycls"] = t["cls"].most_common(1)[0][0]
            seg.append((j, f2))
        if sum(1 for _, f in seg if f.get("vbox")) >= 2: segs.append(seg)
    return segs if len(segs) >= 2 else None

def trailer_geometry(frames, cfg):
    """Trailer attached? Camera-specific geometry: while the truck approaches (small box), an attached trailer extends the
    detected truck box to the occluding pillar on the right (cfg trailer_edge_x); a bobtail tractor's box stops short of it.
    Returns True / False, or None when there is no approach view (or trailer_edge_x is not configured)."""
    edge = cfg.get("trailer_edge_x")
    if not edge: return None
    xs = []
    for f in frames:
        own = [{"box": f["vbox"], "cls": f.get("ycls", "truck")}] if f.get("vbox") else (f.get("vehicles") or [])   # this track's own box only
        for v in own:
            b = v["box"]; w_ = b[2] - b[0]
            if v.get("cls") in ("truck", "bus") and cfg.get("trailer_geo_wmin", 0.08) <= w_ <= cfg.get("trailer_geo_wmax", 0.30): xs.append(b[2])   # short boxes count too (bobtail)
    if not xs: return None
    return float(np.mean(xs)) >= edge - cfg.get("trailer_edge_tol", 0.005)
def region_box(f, cfg, pad=0.06):
    """Crop region (fractions) for reading one vehicle: its own box when known, else the configured lane box."""
    vb = f.get("vbox")
    if vb:
        bw, bh = vb[2] - vb[0], vb[3] - vb[1]
        return [max(0.0, vb[0] - pad * bw), max(0.0, vb[1] - pad * bh), min(1.0, vb[2] + pad * bw), min(1.0, vb[3] + pad * bh)]
    return list(cfg["vlm_box"])
def main_vehicle(f):
    if f.get("vbox"): return {"box": f["vbox"], "cls": f.get("ycls", "car")}
    vs = f.get("vehicles") or []
    return max(vs, key=lambda v: (v["box"][2] - v["box"][0]) * (v["box"][3] - v["box"][1])) if vs else None

# ------------------------------------------------------------------ helpers
def overlay(src_img, out_path, cfg=None):
    cfg = cfg or load_config()
    im = cv2.imread(src_img); h, w = im.shape[:2]
    ov = im.copy()
    cv2.fillPoly(ov, [poly_px(cfg["motion_polygon"], w, h)], (0, 180, 0))
    im = cv2.addWeighted(ov, 0.25, im, 0.75, 0)
    cv2.polylines(im, [poly_px(cfg["motion_polygon"], w, h)], True, (0, 255, 0), max(2, w // 600))
    cv2.polylines(im, [poly_px(cfg["plate_polygon"], w, h)], True, (0, 200, 255), max(2, w // 800))
    x0, y0, x1, y1 = cfg["vlm_box"]
    cv2.rectangle(im, (int(x0 * w), int(y0 * h)), (int(x1 * w), int(y1 * h)), (255, 120, 0), max(2, w // 800))
    f = w / 1500
    cv2.putText(im, "green: motion ROI   orange: plate ROI   blue: VLM crop", (int(20 * f), int(h - 30 * f)), cv2.FONT_HERSHEY_SIMPLEX, 1.0 * f, (255, 255, 255), max(2, int(2 * f)))
    cv2.imwrite(out_path, im)

def annotate(img_bgr, frame, rec, out_path):
    im = img_bgr.copy(); h, w = im.shape[:2]; f = w / 1500
    vb = frame.get("vbox")
    if vb: cv2.rectangle(im, (int(vb[0] * w), int(vb[1] * h)), (int(vb[2] * w), int(vb[3] * h)), (0, 200, 0), max(2, int(4 * f)))
    for p in frame.get("plates", []):
        x, y, bw, bh = p["box"]
        cv2.rectangle(im, (x, y), (x + bw, y + bh), (0, 0, 255), max(2, int(3 * f)))
        cv2.putText(im, "%s %.2f" % (p["text"], p["conf"]), (x, max(20, y - int(10 * f))), cv2.FONT_HERSHEY_SIMPLEX, 0.9 * f, (0, 0, 255), max(2, int(2 * f)))
    lines = ["plate: %s %s" % (rec.get("plate") or "-", ("(%s)" % rec["plate_region"]) if rec.get("plate_region") else ""),
             "unit: %s   trailer: %s" % (rec.get("unit_number") or "-", rec.get("trailer_number") or "-"),
             "DOT/MC: %s" % (rec.get("dot_number") or "-"),
             "company: %s   type: %s" % (rec.get("company") or "-", rec.get("vehicle_type") or "-")]
    bh = int(46 * f * len(lines) + 20 * f)
    cv2.rectangle(im, (0, h - bh), (int(w * 0.62), h), (0, 0, 0), -1)
    for i, l in enumerate(lines):
        cv2.putText(im, l, (int(16 * f), h - bh + int((i + 1) * 46 * f)), cv2.FONT_HERSHEY_SIMPLEX, 1.2 * f, (255, 255, 255), max(2, int(2 * f)))
    cv2.imwrite(out_path, im, [cv2.IMWRITE_JPEG_QUALITY, 88])

class Recogniser:
    """Thread-safe facade used by camocr.py."""
    def __init__(self, cfg=None):
        self.cfg = cfg or load_config()
        self.plates = PlateEngine(self.cfg)
        self.vlm = VLM(self.cfg) if self.cfg.get("vlm_enabled") else None
        self.fuser = Fuser(self.cfg)
        self.veh = VehicleDetector(self.cfg)
        self.static_text = []                      # [(normalised text, cx, cy)] of the empty-lane baseline (building signs, banners ...)
        self.learned_static = []                   # [(normalised text, cx, cy)] auto-learned from empty-lane frames (learn_static)
        self.learn_hist = []                       # last snapshots' token lists; an entry counts once seen in 2 of the last 3
        self.cfg_static = [(norm(t), float(x), float(y)) for t, x, y in self.cfg.get("static_text", [])]   # fixed signage (e.g. lit building sign at night)
        self.vision = make_text_ocr(self.cfg)
    def analyse_frame(self, img_bgr):
        return {"plates": self.plates.read(img_bgr), "sharp": sharpness(img_bgr, self.cfg["motion_polygon"]), "vehicles_raw": self.veh.detect(img_bgr)}
    def set_static_text(self, items):
        self.static_text = [(i["n"], i["cx"], i["cy"]) for i in items if len(i.get("n", "")) >= 3]
    def learn_static(self, img_bgr, path=None):
        """Auto-learn fixed text (building signs, banners, painted bays) from an empty-lane frame: tiled OCR of the whole frame;
        a token is ignored on vehicles once it shows up at the same place in 2 of the last 3 empty-lane snapshots."""
        if not self.vision or img_bgr is None: return []
        h, w = img_bgr.shape[:2]; snap = []
        for ty in range(3):
            for tx in range(3):
                x0, x1, y0, y1 = tx * w // 3, (tx + 1) * w // 3, ty * h // 3, (ty + 1) * h // 3
                t = cv2.resize(img_bgr[y0:y1, x0:x1], None, fx=1.5, fy=1.5, interpolation=cv2.INTER_CUBIC)
                for it in self.vision.items(t):
                    n = norm(it["text"])
                    if len(n) >= 3: snap.append((n, round((x0 + (it["x"] + it["w"] / 2) * (x1 - x0)) / w, 3), round((y0 + (it["y"] + it["h"] / 2) * (y1 - y0)) / h, 3)))
        self.learn_hist = (self.learn_hist + [snap])[-3:]
        keep = []
        for n, x, y in snap:
            hits = sum(any(abs(x - x2) < 0.03 and abs(y - y2) < 0.03 and (n == n2 or n in n2 or n2 in n) for n2, x2, y2 in s2) for s2 in self.learn_hist)
            if hits >= min(2, len(self.learn_hist)) and (n, x, y) not in keep: keep.append((n, x, y))
        if len(self.learn_hist) >= 2: self.learned_static = keep
        if path:
            try: json.dump({"updated": time.strftime("%Y-%m-%dT%H:%M:%S"), "snapshots": len(self.learn_hist), "static": self.learned_static}, open(path, "w"), indent=1)
            except Exception: pass
        return self.learned_static
    def static_from_image(self, img_bgr):
        """Tiled Apple Vision read of the empty-lane frame -> static text with positions (used by replay.py)."""
        out = []
        if not self.vision: return out
        h, w = img_bgr.shape[:2]
        for ty in range(3):
            for tx in range(3):
                x0, x1, y0, y1 = tx * w // 3, (tx + 1) * w // 3, ty * h // 3, (ty + 1) * h // 3
                t = cv2.resize(img_bgr[y0:y1, x0:x1], None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
                for it in self.vision.items(t):
                    out.append({"n": norm(it["text"]), "cx": (x0 + (it["x"] + it["w"] / 2) * (x1 - x0)) / w, "cy": (y0 + (it["y"] + it["h"] / 2) * (y1 - y0)) / h})
        self.set_static_text(out); return out
    def is_static_token(self, text, cx, cy):
        import difflib
        n = norm(text)
        if any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in self.cfg.get("static_text_boxes", [])): return True   # fixed signage zone
        return any(abs(cx - sx) < 0.04 and abs(cy - sy) < 0.05 and difflib.SequenceMatcher(None, n, t).ratio() >= 0.8 for t, sx, sy in self.static_text + self.cfg_static + self.learned_static) or \
            (len(n) >= 3 and any(abs(cx - sx) < 0.05 and abs(cy - sy) < 0.05 and n in t for t, sx, sy in self.cfg_static + self.learned_static))
    def frame_score(self, fr):
        s = np.log1p(fr["sharp"])
        if fr["plates"]: s += 2.0 + max(p["conf"] for p in fr["plates"]) + min(2.0, max(p["height_px"] for p in fr["plates"]) / 50.0)
        mv = main_vehicle(fr)
        if mv:
            b = mv["box"]; area = (b[2] - b[0]) * (b[3] - b[1])
            if b[0] > 0.01 and b[2] < 0.99 and b[3] < 0.995: s += 1.5 + min(1.0, area * 3)     # whole vehicle in frame
            elif area > 0.5: s -= 1.0                                                          # too close / cut off
        return float(s)
    def vision_tokens(self, img, f, region, boxes):
        """Apple Vision text in region (fractions) of img: only text lying inside one of boxes (the vehicle) and not part of the static baseline."""
        if not self.vision: return []
        h, w = img.shape[:2]; x0, y0, x1, y1 = region; out = []
        for it in self.vision.items(img[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)]):
            cx = x0 + (it["x"] + it["w"] / 2) * (x1 - x0); cy = y0 + (it["y"] + it["h"] / 2) * (y1 - y0)
            if boxes and not any(inside_box(b, cx, cy, 0.03) for b in boxes): continue
            if self.is_static_token(it["text"], cx, cy): continue
            out.append(it["text"])
        return out
    def vision_items(self, img, f, region, boxes, scale=1.0, tag="", rotate=None):
        """Apple Vision items inside region (fractions) of img, kept only when inside one of boxes (the vehicle) and not static signage."""
        if not self.vision or img is None: return []
        h, w = img.shape[:2]; x0, y0, x1, y1 = [max(0.0, min(1.0, v)) for v in region]; out = []
        crop = img[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)]
        if crop.size == 0: return []
        crop = mask_overlay(crop, (x0, y0, x1, y1), self.cfg)
        if scale != 1.0:
            s = min(scale, 4000.0 / max(crop.shape[:2]))
            if s > 1.05: crop = cv2.resize(crop, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
        if rotate is not None:                        # vertical text (trailer nose): read the crop turned 90 degrees; positions approximate
            for it in self.vision.items(cv2.rotate(crop, rotate)):
                out.append({"text": it["text"], "n": norm(it["text"]), "cx": round((x0 + x1) / 2, 4), "cy": round((y0 + y1) / 2, 4), "conf": it.get("conf"), "src": tag + "r"})
            return out
        for it in self.vision.items(crop):
            cx = x0 + (it["x"] + it["w"] / 2) * (x1 - x0); cy = y0 + (it["y"] + it["h"] / 2) * (y1 - y0)
            if boxes and not any(inside_box(b, cx, cy, 0.03) for b in boxes): continue
            if self.is_static_token(it["text"], cx, cy): continue
            out.append({"text": it["text"], "n": norm(it["text"]), "cx": round(cx, 4), "cy": round(cy, 4), "bw": round(it["w"] * (x1 - x0), 4), "bh": round(it["h"] * (y1 - y0), 4), "conf": it.get("conf"), "src": tag})
        return out
    def finalise(self, frames_imgs):
        """frames_imgs: list of (img_bgr, frame_dict). Runs VLM on the best N, fuses. Returns (record, best_index)."""
        order = sorted([i for i in range(len(frames_imgs)) if frames_imgs[i][0] is not None and not frames_imgs[i][1].get("trailer_only")],
                       key=lambda i: -(self.frame_score(frames_imgs[i][1]) + 4 * frames_imgs[i][1].get("presence", 0)))
        # vehicle class from the detector (majority over the chosen frames)
        yc = collections.Counter()
        for i in order[:4]:
            mv = main_vehicle(frames_imgs[i][1])
            if mv: yc[mv["cls"]] += 1
        ycls = yc.most_common(1)[0][0] if yc else None
        scene_car = False
        if self.vlm:
            nscene = self.cfg["vlm_frames"] if ycls not in ("car", "motorcycle") else self.cfg.get("light_vlm_frames", 1)
            for i in order[: nscene]:
                f = frames_imgs[i][1]
                frames_imgs[i][1]["vlm"] = self.vlm.read(frames_imgs[i][0], box=region_box(f, self.cfg) if f.get("vbox") else None)
            types = [(f.get("vlm") or {}).get("vehicle_type") for _, f in frames_imgs if f.get("vlm")]
            scene_car = bool(types) and sum(car_like(t) for t in types) * 2 >= len(types)
            plates = sorted([(p["conf"] * p["height_px"], i, k) for i, (_, f) in enumerate(frames_imgs) for k, p in enumerate(f["plates"])], reverse=True)
            for _, i, k in plates[:2]:
                frames_imgs[i][1].setdefault("vlm_plates", []).append(self.vlm.ask(plate_crop_of(frames_imgs[i], k), PLATE_PROMPT, PLATE_SCHEMA, model=self.cfg.get("vlm_detail_model")))
            if not scene_car:
                # trailer: dedicated full-res crop of the trailer path, on the frames picked for it (later in the pass)
                tb = self.cfg["trailer_box"]
                tfr = [i for i, (im_, f) in enumerate(frames_imgs) if f.get("is_trailer_frame") and im_ is not None]
                if not tfr: tfr = order[-1:]                        # fall back to the latest-scored frame
                for i in tfr[: self.cfg.get("trailer_frames", 2)]:
                    img = frames_imgs[i][0]; h, w = img.shape[:2]
                    crop = img[int(tb[1] * h):int(tb[3] * h), int(tb[0] * w):int(tb[2] * w)]
                    frames_imgs[i][1]["vlm_trailer"] = self.vlm.ask(crop, TRAILER_PROMPT, TRAILER_SCHEMA, max_side=2048, model=self.cfg.get("vlm_detail_model"))
                # company: vehicle crop of the best frame with a company-only prompt
                if order:
                    img = frames_imgs[order[0]][0]; h, w = img.shape[:2]; x0, y0, x1, y1 = region_box(frames_imgs[order[0]][1], self.cfg)
                    frames_imgs[order[0]][1]["vlm_company"] = self.vlm.ask(img[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)], COMPANY_PROMPT, COMPANY_SCHEMA, max_side=2048, model=self.cfg.get("vlm_detail_model"))
        for _, f in frames_imgs:                       # crops are only needed for the VLM pass
            for p in f["plates"]: p.pop("crop", None)
        rec = self.fuser.fuse([f for _, f in frames_imgs])
        # Apple Vision over the vehicle's own box (best cab frames + a 2x door/hood crop + trailer frames); static signage excluded
        items = []
        sm = self.cfg.get("vlm_small_model")
        if sm and self.cfg.get("vlm_type", True) and not rec.get("vehicle_type") and order:            # vehicle class from a small VLM on a <=768 px vehicle crop (v8.1: off on the plate cams)
            img, f = frames_imgs[order[0]]; mv = main_vehicle(f)
            if img is not None:
                h, w = img.shape[:2]; x0, y0, x1, y1 = region_box(f, self.cfg) if mv else self.cfg["vlm_box"]
                t_ = time.time(); d = VLM(self.cfg).ask(img[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)], TYPE_PROMPT, TYPE_SCHEMA, max_side=768, num_predict=32, model=sm)
                rec["_vlm_type_secs"] = round(time.time() - t_, 2)
                if d and d.get("vehicle_type"): rec["vehicle_type"] = TYPE_MAP.get(d["vehicle_type"], d["vehicle_type"]); rec["vehicle_type_conf"] = 0.7; rec["vehicle_type_src"] = ["vlm-small"]
        geo = trailer_geometry([f for _, f in frames_imgs], self.cfg)
        rec["_trailer_geometry"] = geo
        vt = (rec.get("vehicle_type") or "").lower()
        if geo is not None and ("tractor" in vt or "semi" in vt or vt in ("truck",)) and "tow" not in vt:
            rec["vehicle_type"] = "tractor with trailer" if geo else "tractor (no trailer)"; rec["vehicle_type_src"] = list(rec.get("vehicle_type_src") or []) + ["geometry"]
        is_car = car_like(rec.get("vehicle_type")) or scene_car or (ycls == "car" and not rec.get("vehicle_type"))
        if self.vision:
            tb = self.cfg["trailer_box"]
            for i in order[: self.cfg.get("ocr_frames", 3)]:
                img, f = frames_imgs[i]; mv = main_vehicle(f)
                items += self.vision_items(img, f, region_box(f, self.cfg), [mv["box"]] if mv else None, tag="cab%d" % f.get("idx", i))
            full = [i for i in order[:4] if main_vehicle(frames_imgs[i][1])]
            if full and not is_car:
                i = max(full, key=lambda k: self.frame_score(frames_imgs[k][1]))
                img, f = frames_imgs[i]; b = main_vehicle(f)["box"]; bw = b[2] - b[0]
                items += self.vision_items(img, f, [b[0] + self.cfg.get("door_from", 0.35) * bw, b[1], b[2], b[3]], [b], scale=2.0, tag="door%d" % f.get("idx", i))
            if not is_car:
                for i, (img, f) in enumerate(frames_imgs):
                    if img is not None and f.get("is_trailer_frame"):
                        items += self.vision_items(img, f, tb, [v["box"] for v in f.get("vehicles") or []] or None, scale=1.5, tag="trl%d" % f.get("idx", i))
                        for rot in ((cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE) if self.cfg.get("vision_rotate") else ()):
                            items += self.vision_items(img, f, tb, None, tag="trl%d" % f.get("idx", i), rotate=rot)
        tokens = [it["text"] for it in items]
        if not rec.get("plate_region") and rec.get("plate"):
            regs = [(canon_region(p.get("region")), p["conf"], "plate-ocr") for _, f in frames_imgs for p in f.get("plates", []) if p.get("region") and lev(p["text"], rec["plate"]) <= 1]
            for it in items:
                cr = canon_region(it["text"]) if re.fullmatch(r"[A-Za-z .]{4,25}", it["text"].strip()) else None
                if cr and cr in PROVINCES: regs.append((cr, 0.6, "ocr"))
            r_, c_, s_ = vote([x for x in regs if x[0] in PROVINCES])
            if r_: rec["plate_region"], rec["plate_region_conf"], rec["plate_region_src"] = r_, c_, s_
        if not rec.get("plate_region") and rec.get("plate") and self.cfg.get("region_format_prior", True):
            for rx, reg in self.cfg.get("region_formats", []):
                if re.fullmatch(rx, rec["plate"]): rec["plate_region"], rec["plate_region_conf"], rec["plate_region_src"] = reg, 0.6, ["format"]; break
            if not rec.get("plate_region"):                  # generic table: only when the format points to a single region
                fr = format_regions(rec["plate"]); pri = [r for r in self.cfg.get("region_priors", []) if r in fr]
                if pri and len(pri) == 1: rec["plate_region"], rec["plate_region_conf"], rec["plate_region_src"] = pri[0], 0.5, ["format+site-prior"]
                elif not self.cfg.get("region_priors") and len(fr) == 1: rec["plate_region"], rec["plate_region_conf"], rec["plate_region_src"] = fr[0], 0.5, ["format-unique"]
        if rec.get("plate"): rec["plate_format_ok"] = bool(format_regions(rec["plate"])) if PLATE_FORMATS else None
        if not rec.get("vehicle_type") and ycls and not (sm and self.cfg.get("vlm_type", True)):
            rec["vehicle_type"] = ycls; rec["vehicle_type_conf"] = 0.5; rec["vehicle_type_src"] = ["yolo"]
        plate_texts = [rec.get("plate")] + [p["text"] for _, f in frames_imgs for p in f.get("plates", []) if p["conf"] >= 0.5]
        verify_ids(rec, items, plate_texts, is_car, [f for _, f in frames_imgs], self.cfg)
        # async-style fallback: small VLM on a <=768 px door crop, only for fields OCR left empty; answers still need OCR support
        sm = self.cfg.get("vlm_small_model")
        if sm and not is_car and locals().get("full") and (not rec.get("unit_number") or not rec.get("company")):
            i = max(full, key=lambda k: self.frame_score(frames_imgs[k][1])); img, f = frames_imgs[i]
            if img is None: img = cv2.imdecode(np.frombuffer(f["_jpeg"], np.uint8), cv2.IMREAD_COLOR)
            b = main_vehicle(f)["box"]; h, w = img.shape[:2]; bw = b[2] - b[0]
            crop = img[int(b[1] * h):int(b[3] * h), int((b[0] + 0.35 * bw) * w):int(b[2] * w)]
            t_ = time.time()
            f["vlm_small"] = VLM(self.cfg).ask(crop, SMALL_PROMPT, SMALL_SCHEMA, max_side=768, num_predict=64, model=sm)
            rec["_vlm_small_secs"] = round(time.time() - t_, 2)
            verify_ids(rec, items, plate_texts, is_car, [f for _, f in frames_imgs], self.cfg)
        if not is_car and not rec.get("company"):
            name, how = carrier_from_map(rec)
            if name and how == "map:unit_regex":
                cm = carrier_map(); un = norm(rec.get("unit_number"))
                exc = {norm(k): v for k, v in (cm.get("by_unit_exceptions") or {}).items()}
                other = [n for n in (cm.get("names") or []) if norm(n) != norm(name) and "CHARGER" not in norm(n) and company_supported(n, tokens)]
                if un in exc: name, how = exc[un], "map:unit_exception"
                elif other: name, how = other[0], "ocr:name"
            if name: rec["company"] = name; rec["company_conf"] = 0.6; rec["company_src"] = [how]
        if is_car and not car_like(rec.get("vehicle_type")) and (rec.get("dot_number") or rec.get("company") or rec.get("unit_number") or rec.get("trailer_number")):
            is_car = False; rec["_car_override"] = "truck text read (DOT / company / unit)"   # LPV camera YOLO says car, but truck IDs were read
        rec["_vision_tokens"] = len(tokens); rec["_yolo_class"] = ycls; rec["_car"] = bool(is_car)
        # COB-31: rear / overview cameras - when the door OCR left the trailer number empty, read the idreg trailer boxes enlarged
        try:
            if (not rec.get("trailer_number") and not is_car and self.cfg.get("rear_trailer_box_ocr", True)
                    and _cam_role_for_cfg(self.cfg) in ("rear", "overview")):
                _tv, _nf, _votes = rear_trailer_box_read(self, frames_imgs, self.cfg)
                rec["_rear_box_votes"] = _votes
                if _tv and norm(_tv) != norm(rec.get("plate") or "") and norm(_tv) != norm(rec.get("unit_number") or ""):
                    rec["trailer_number"] = _tv; rec["trailer_number_conf"] = 0.85
                    rec["trailer_number_src"] = ["rear-door idreg-box ocr x%d" % _nf]
        except Exception as _e:
            rec["_rear_box_err"] = repr(_e)[:200]
        return rec, (order[0] if order else None)


# ---- COB-31 (Dec 18 2026): rear-camera trailer-door number from idreg 'trailer' boxes (class 2) ----
_IDREG_TRAILER_CLS = 2
_REAR_ROLE_CACHE = {}
def _cam_role_for_cfg(cfg):
    host = str((cfg or {}).get("camera_host") or "")
    if not host: return None
    if host in _REAR_ROLE_CACHE: return _REAR_ROLE_CACHE[host]
    role = None
    try:
        cj = json.load(open(os.path.join(HOME, "multicam", "cams.json"), encoding="utf-8"))
        for c in cj.get("cams", []):
            if c.get("ip") == host: role = c.get("role"); break
    except Exception:
        role = None
    _REAR_ROLE_CACHE[host] = role
    return role

def _idreg_trailer_boxes(sess, img, thr=0.25, imgsz=1024):
    """Class-2 (trailer number) boxes of idreg_live.onnx: list of (conf, x1, y1, x2, y2) in pixels, NMS 0.45."""
    h, w = img.shape[:2]; S = int(imgsz)
    r = min(S / h, S / w); nw, nh = int(round(w * r)), int(round(h * r))
    dw, dh = (S - nw) / 2.0, (S - nh) / 2.0
    top, left = int(round(dh - 0.1)), int(round(dw - 0.1))
    lb = cv2.copyMakeBorder(cv2.resize(img, (nw, nh)), top, S - nh - top, left, S - nw - left, cv2.BORDER_CONSTANT, value=(114, 114, 114))
    blob = np.ascontiguousarray(lb[:, :, ::-1].transpose(2, 0, 1), dtype=np.float32) / 255.0
    out = sess.run(None, {sess.get_inputs()[0].name: blob[None]})[0][0].T
    sc = out[:, 4 + _IDREG_TRAILER_CLS]
    cand = []
    for k in np.where(sc >= thr)[0]:
        cx, cy, bw, bh = out[k, :4]
        cand.append((float(sc[k]), float((cx - bw / 2 - left) / r), float((cy - bh / 2 - top) / r), float((cx + bw / 2 - left) / r), float((cy + bh / 2 - top) / r)))
    cand.sort(reverse=True); keep = []
    for b in cand:
        dup = False
        for q in keep:
            ix = max(0.0, min(b[3], q[3]) - max(b[1], q[1])); iy = max(0.0, min(b[4], q[4]) - max(b[2], q[2]))
            inter = ix * iy; ua = (b[3] - b[1]) * (b[4] - b[2]) + (q[3] - q[1]) * (q[4] - q[2]) - inter
            if inter / (ua + 1e-6) > 0.45: dup = True; break
        if not dup: keep.append(b)
    return keep

_REAR_TN_RE = re.compile(r"\d{3,7}[A-Z]{1,3}|[A-Z]{1,3}\d{3,7}")

def rear_trailer_box_read(R, frames_imgs, cfg, max_frames=6, scale=3.0, pad=0.15):
    """Rear / overview camera: OCR the idreg trailer-number boxes (padded, enlarged) on up to max_frames sampled frames.
    Returns (value, n_frames, votes) or (None, 0, {})."""
    sess = getattr(getattr(getattr(R, "plates", None), "det", None), "sess", None)
    if sess is None or not getattr(R, "vision", None): return None, 0, {}
    imgs = []
    for img, f in frames_imgs:
        if img is None and f.get("_jpeg") is not None:
            try: img = cv2.imdecode(np.frombuffer(f["_jpeg"], np.uint8), cv2.IMREAD_COLOR)
            except Exception: img = None
        if img is not None: imgs.append(img)
    if not imgs: return None, 0, {}
    step = max(1, len(imgs) // max_frames)
    pick = imgs[::step][:max_frames]
    votes = collections.Counter(); frames_of = collections.defaultdict(set); best_box = {}
    for fi_, img in enumerate(pick):
        h, w = img.shape[:2]
        try: boxes = _idreg_trailer_boxes(sess, img, thr=float(cfg.get("rear_trailer_box_conf", 0.25)), imgsz=cfg.get("idreg_imgsz", 1024))
        except Exception: continue
        for b in boxes[:3]:
            _, x1, y1, x2, y2 = b
            pw = (x2 - x1) * pad; ph = (y2 - y1) * pad
            X1 = int(max(0, x1 - pw)); Y1 = int(max(0, y1 - ph)); X2 = int(min(w, x2 + pw)); Y2 = int(min(h, y2 + ph))
            crop = img[Y1:Y2, X1:X2]
            if crop.size == 0: continue
            crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            try: its = R.vision.items(crop)
            except Exception: continue
            parts = []
            for it in its:
                n = norm(it.get("text") or "")
                if float(it.get("conf") or 0) < 0.6 or not n: continue
                parts.append((float(it.get("x") or 0), n))
            cands = [n for _, n in parts]
            if len(parts) >= 2:   # suffix read as its own token (e.g. '231697' + 'MXS')
                cands.append("".join(n for _, n in sorted(parts)))
            for n in cands:
                if 4 <= len(n) <= 10 and re.search(r"\d", n) and _REAR_TN_RE.fullmatch(n):
                    if fi_ not in frames_of[n]:
                        frames_of[n].add(fi_); votes[n] += 1
                    best_box.setdefault(n, [round(X1 / w, 4), round(Y1 / h, 4), round(X2 / w, 4), round(Y2 / h, 4)])
    if not votes: return None, 0, {}
    # a longer read that extends a shorter one (10524WLA vs 10524LA / 10524WL) wins when it was seen on 2+ frames
    for n in sorted(votes, key=lambda k: -len(k)):
        if len(frames_of[n]) < 2: continue
        group = [m for m in votes if m == n or (len(m) >= 4 and (n.startswith(m) or n.endswith(m)))]
        tot = sum(votes[m] for m in group)
        if tot >= 2 and votes[n] >= 0.3 * tot:
            return n, len(frames_of[n]), dict(votes)
    best, nv = max(votes.items(), key=lambda kv: (kv[1], len(kv[0])))
    if len(frames_of[best]) >= 2:
        return best, len(frames_of[best]), dict(votes)
    return None, 0, dict(votes)

def split_passes(frames, cfg):
    """Split one motion event into separate vehicle passes at gaps where the lane is empty for >= 3 frames."""
    pm = cfg.get("presence_min", 0.04); segs, cur, gap = [], [], 0
    for j, f in frames:
        if f.get("presence", 1) >= pm:
            if gap >= 3 and cur: segs.append(cur); cur = []
            cur.append((j, f)); gap = 0
        else:
            gap += 1
            if cur: cur.append((j, f))
    if cur: segs.append(cur)
    segs = [s for s in segs if sum(1 for _, f in s if f.get("presence", 1) >= pm) >= 2]
    return segs or [frames]

def select_and_decode(frames, R, cfg):
    """frames: [(jpeg, fr)] for the whole pass. Picks CAB frames (vehicle present, plates / sharp, before the trailer)
    and TRAILER frames (after the cab, trailer path occupied, sharpest), decodes only those. Returns ([(img|None, fr)], None)."""
    frs = [f for _, f in frames]
    for (j, f) in frames: f["_jpeg"] = j
    present = [f for f in frs if f.get("presence", 1) >= cfg.get("presence_min", 0.04)] or frs
    plate_idx = [f["idx"] for f in present if f["plates"]]
    if plate_idx:
        cab_pool = [f for f in present if f["idx"] <= max(plate_idx) + 3]
    else:
        n = max(1, int(len(present) * 0.6)); cab_pool = sorted(present, key=lambda f: f["idx"])[:n]
    cab = sorted(cab_pool, key=lambda f: -(R.frame_score(f) + 4 * f.get("presence", 0)))[: cfg.get("frames_keep", 6)]
    last_cab = max(plate_idx) if plate_idx else (max(f["idx"] for f in cab) if cab else 0)
    tpool = [f for f in present if f["idx"] > last_cab and f.get("trailer_presence", 1) >= 0.08] or \
            [f for f in present if f.get("trailer_presence", 1) >= 0.08 and id(f) not in set(map(id, cab))]
    trl = sorted(tpool, key=lambda f: -f.get("trailer_sharp", 0))[: cfg.get("trailer_frames", 2)]
    cab_ids = set(id(f) for f in cab); trl_ids = set(id(f) for f in trl)
    out = []
    for j, f in frames:
        img = None
        if id(f) in cab_ids or id(f) in trl_ids:
            img = cv2.imdecode(np.frombuffer(j, np.uint8), cv2.IMREAD_COLOR)
        if id(f) in trl_ids:
            f["is_trailer_frame"] = True
            if id(f) not in cab_ids: f["trailer_only"] = True
        out.append((img, f))
    return out, None

# ------------------------------------------------------------------ strict verification (v3)
MAKERS_RE = re.compile(r"^\W*(FREIGHTLINER|VOLVO|KENWORTH|PETERBILT|INTERNATIONAL|NAVISTAR|MACK|WESTERN ?STAR|FORD|CHEVROLET|CHEVY|GMC|RAM|DODGE|TOYOTA|HONDA|HINO|ISUZU|STERLING|CASCADIA|GREAT ?DANE|UTILITY|WABASH|STOUGHTON|HYUNDAI|MANAC|VANGUARD|SKYJACK|WRECKMASTER|JC ?TRAILERS|DETROIT|CUMMINS|PACCAR|LINCOLN|NISSAN|BMW|MAZDA|KIA|JEEP|TESLA|THERMO ?KING|CARRIER|TRANSIT)\b", re.I)
EQUIP_RE = re.compile(r"SKYJACK|SJIII|\bSJ ?\d|GENIE|\bJLG\b|THERMO|REEFER|CERTIFIED|CLEAN ?IDLE|\bPSI\b|\bGVWR?\b|\bKG\b|\bLBS?\b", re.I)
DOT_RE = re.compile(r"(U\.?\s?S\.?\s?D\.?[O0Q]\.?T\.?|USD[O0Q]T|\bD[O0]T|\bNSC|\bCV[O0]R|\bMC)\s*(?:NO\.?|#|:|-)?\s*([A-Z]{0,2}\s?[0-9OIl][0-9OIl ]{4,11})", re.I)
LEGAL_RE = re.compile(r"\d{5,}\s*(MANITOBA|ONTARIO|ALBERTA|QUEBEC|CANADA|B\.?C\.?)?\s*(LTD|INC|CORP|LIMITED)", re.I)
UNIT_PATTERNS = [r"\d{3}[A-Z]\d{2}", r"\d{4}[A-Z]\d{2,3}", r"[A-Z]{1,3}\d{2,4}[A-Z]\d{2}", r"[A-Z]{1,4}\d{2,5}", r"\d{2,6}[A-Z]{0,3}", r"[A-Z]{2,4}\d{3,4}"]
STRONG_UNIT = [r"\d{3}C\d{2}"]
DOT_PRIO = {"US DOT": 0, "NSC": 1, "CVOR": 2, "MC": 3}
def _fmt_dot(kind, num):
    kind = re.sub(r"[0Q]", "O", kind.upper()) if kind else kind
    return _fmt_dot0(kind, num)
def _fmt_dot0(kind, num):
    k = re.sub(r"[^A-Z]", "", kind.upper()); k = "US DOT" if k in ("USDOT", "DOT") else k
    num = re.sub(r"\s", "", num.upper())
    m = re.match(r"([A-Z]{0,2})(.*)", num); pre, dig = m.group(1), m.group(2).replace("O", "0").replace("I", "1").replace("L", "1")
    if k == "NSC" and pre == "A" and dig.startswith("8") and len(dig) == 8: pre, dig = "AB", dig[1:]   # B read as 8
    return ("%s %s%s" % (k, pre, dig)) if len(re.sub(r"\D", "", dig)) >= 5 and dig.isdigit() else None
def _raw_cands(frames, keys):
    out = []
    for f in frames:
        for src in ("vlm", "vlm_trailer", "vlm_company", "vlm_small"):
            d = f.get(src) or {}
            if "_error" in d: continue
            for k in keys:
                if d.get(k) and str(d[k]).strip().lower() not in ("null", "none", "n/a", "unknown"): out.append(str(d[k]))
    return out
LETTER_UNIT = re.compile(r"\d{3,4}[A-Z]\d{2,3}")
def unit_letter_forms(cands):
    return [norm(c) for c in cands if LETTER_UNIT.fullmatch(norm(c))]
def letter_variant_of(c, u):
    """True when letter form c (2241P27) is u with the letter dropped (224127) or read as a digit (2241927 / 2241027)."""
    m = re.search(r"[A-Z]", c)
    if not m: return False
    i = m.start()
    return (c[:i] + c[i + 1:] == u) or (len(c) == len(u) and c[:i] == u[:i] and c[i + 1:] == u[i + 1:] and u[i].isdigit())
def prefer_letter_unit(v, cands):
    """OCR often loses the letter of units like 2241P27 / 1924P25. If a letter form of the digits-only value v was read, return it."""
    u = norm(v)
    if not u or not u.isdigit() or not 5 <= len(u) <= 8: return v
    cnt = collections.Counter(c for c in unit_letter_forms(cands) if letter_variant_of(c, u))
    return cnt.most_common(1)[0][0] if cnt else v
def unit_keys(v):
    """Strings that count as support for unit v (the letter form also counts its letter-dropped / letter-as-digit reads)."""
    u = norm(v); ks = {u}
    m = re.search(r"[A-Z]", u) if u and LETTER_UNIT.fullmatch(u) else None
    if m:
        i = m.start(); ks.add(u[:i] + u[i + 1:]); ks |= {u[:i] + d + u[i + 1:] for d in "0123456789"}
    return ks
TRAILER_STYLE = re.compile(r"\d{3,7}(?:TP|MH|VL|ME|NH|TH|CH|TL|TR|XL|[A-Z])")
CAB_UNIT = re.compile(r"[A-Z]{2,4}\d{2,5}|\d{3}[A-Z]\d{2}|\d{4}[A-Z]\d{2,3}")
def trailer_style(t):
    """Trailer-nose / rear-door style number: digits followed by letters (36924MH, 2052TP, 14000VL)."""
    t = norm(t); return bool(t) and bool(TRAILER_STYLE.fullmatch(t)) and not CAB_UNIT.fullmatch(t)
def cab_unit(t):
    t = norm(t); return bool(t) and bool(CAB_UNIT.fullmatch(t))
def prefer_cab_unit(vt, counts):
    """A trailer-style value must not be the unit when a cab-style unit (MW7193, 547C24, 2241P27) was read on 2+ items."""
    if not vt or not trailer_style(vt): return vt
    c = [t for t, n in counts.items() if n >= 2 and cab_unit(t)]
    return max(c, key=lambda t: counts[t]) if c else vt
MW_UNIT = re.compile(r"MW\d{4}|MW\d{3}[A-Z]\d{2}")
def restore_mw_unit(v, cands):
    u = norm(v)
    if not u or MW_UNIT.fullmatch(u): return v
    full = [norm(c) for c in cands if MW_UNIT.fullmatch(norm(c))]
    hit = [c for c in full if len(u) >= 4 and c.endswith(u)]
    return max(set(hit), key=hit.count) if hit else v
def recog_junk(t):
    d = re.sub(r"\D", "", str(t or ""))
    return len(d) >= 3 and len(set(d)) <= 1 and len(re.sub(r"[^0-9A-Z]", "", str(t).upper())) == len(d)
CLOCK_OFFSETS_H = [int(x) for x in os.environ.get("CAMOCR_CLOCK_OFFSETS_H", "0,3,-3").split(",") if x.strip()]
def clock_like(t, refs=None, window_s=900):
    """True when t is only digits and equals the camera clock overlay (HHMM or HHMMSS) within +-window_s of a reference time
    (default now): the burned-in timestamp gets read as a unit / trailer number otherwise."""
    import time as _t, datetime as _dt
    t = re.sub(r"[^0-9A-Z]", "", str(t or "").upper())
    if not t.isdigit() or len(t) not in (4, 6): return False
    refs = [r for r in (refs or []) if r] or [_t.time()]          # event time when known, else now (live slow path)
    for r in refs:
        for off in [o + 3600 * hh for hh in CLOCK_OFFSETS_H for o in range(-window_s, window_s + 1, 60)]:
            if r + off < 172800: continue            # replay / bogus reference times
            d = _dt.datetime.fromtimestamp(r + off)
            if t[:4] == d.strftime("%H%M") and (len(t) == 4 or int(t[4:]) < 60): return True
    return False
def scrub_clock(rec, refs=None):
    """Blank unit / trailer / DOT values that are really the clock overlay; returns the list of fields cleared."""
    out = []
    for k in ("unit_number", "trailer_number", "dot_number"):
        v = rec.get(k)
        if v and clock_like(re.sub(r"\D", "", v) if k == "dot_number" and re.fullmatch(r"\D*\d{4,6}", v) else v, refs):
            rec[k + "_unverified"] = v; rec[k] = None; rec[k + "_conf"] = None; rec[k + "_src"] = ["rejected: clock overlay"]; out.append(k)
    return out

def fleet_patterns(cfg):
    return list((cfg or {}).get("fleet_unit_patterns") or [])
def _is_fleet(u, pats):
    return any(re.fullmatch(p, u) for p in pats)
def fleet_context(rec, cfg, items=None):
    """Charger (fleet) vehicle? company mentions a fleet word, or a DOT / NSC number on the site's fleet list."""
    words = [w.upper() for w in (cfg or {}).get("fleet_company_words", [])]
    blob = " ".join(str(rec.get(k) or "") for k in ("company", "company_painted")).upper()
    if any(w in blob for w in words): return True
    ids = set(str(x) for x in (cfg or {}).get("fleet_dot_ids", []))
    txt = " ".join([str(rec.get("dot_number") or "")] + [str(x) for x in rec.get("dot_numbers_all") or []] + [str(it.get("text", "")) for it in (items or [])])
    digits = set(re.findall(r"\d{5,}", txt))
    return bool(ids & digits)
def fleet_fix_unit(rec, cfg, items=None, track_units=None):
    """Charger fleet units are dddCdd (site config fleet_unit_patterns). The C is often read as 6 (ddd6dd), as 0 (ddd0dd) or dropped
    (ddddd). Prefer a dddCdd read from the same track; otherwise, only on a fleet vehicle, map the confused form to dddCdd.
    Returns a short note or None."""
    pats = fleet_patterns(cfg); u = norm(rec.get("unit_number") or "")
    if not pats or not u or _is_fleet(u, pats): return None
    cands = [norm(x) for x in (track_units or [])] + [norm(it.get("n") or it.get("text") or "") for it in (items or [])]
    fleet = [c for c in cands if _is_fleet(c, pats)]
    pick = None
    if fleet:
        close = [c for c in fleet if lev(c, u) <= 2 or (len(u) == 5 and c[:3] == u[:3] and c[4:] == u[3:])]
        if close: pick = max(set(close), key=close.count)
    confused = re.fullmatch(r"\d{3}[60]\d{2}", u) or (len(u) == 5 and u.isdigit())
    if not pick and confused and fleet_context(rec, cfg, items):
        pick = u[:3] + "C" + u[-2:]
        if not _is_fleet(pick, pats): pick = None
    if not pick or pick == u: return None
    rec["unit_number_unverified"] = rec.get("unit_number"); rec["unit_number"] = pick
    rec["unit_number_src"] = list(rec.get("unit_number_src") or []) + ["fleet-pattern"]
    return "%s -> %s" % (u, pick)

def verify_ids(rec, items, plate_texts, is_car, frames, cfg=None):
    """Accept unit / trailer / DOT / company only when Apple Vision read matching text inside this vehicle's box.
    Vision's characters win over the VLM's; anything unverified is blanked and kept in <field>_unverified."""
    def setv(k, v, src, conf):
        rec[k] = v; rec[k + "_conf"] = conf; rec[k + "_src"] = src
    def clear(k):
        if rec.get(k): rec[k + "_unverified"] = rec[k]
        rec[k] = None; rec[k + "_conf"] = None; rec[k + "_src"] = []
    for k in ("unit_number", "trailer_number", "dot_number", "company"): rec[k + "_unverified"] = None
    pl = [norm(p) for p in plate_texts if p and len(norm(p)) >= 4]
    dots = []
    for it in items:
        for m in DOT_RE.finditer(it["text"].upper()):
            d = _fmt_dot(m.group(1), m.group(2))
            if d: dots.append(d)
    dot_digits = set(re.sub(r"\D", "", d.split(" ")[-1]) for d in dots)
    legal = set(re.sub(r"\D", "", m.group(0)) for it in items for m in LEGAL_RE.finditer(it["text"]))
    def bad_id(t):
        dg = re.sub(r"\D", "", t)
        if any(lev(t, p) <= 1 or (len(t) >= 4 and t in p) or any(t[i:i + 4] in p for i in range(len(t) - 3)) for p in pl): return True
        if plate_lookalike(t, pl): return True                  # 4-field cleanup: OCR look-alike re-read of a plate (428854 vs 42BB5A)
        if len(set(dg)) <= 1 and len(dg) >= 3: return True             # 000000 / 11111 junk
        if clock_like(t, [(cfg or {}).get("_t0")]): return True                  # camera clock overlay (HHMM / HHMMSS)
        if len(dg) >= 5 and dg == t and any(re.match(r"20[2-3]\d(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])", pre + dg) for pre in ("", "2", "20", "202")): return True   # camera date overlay
        if len(dg) >= 5 and any(dg in x or x in dg for x in (dot_digits | legal) if x): return True
        return len(dg) >= 10
    toks = []
    for it in items:
        tx = it["text"].upper()
        if DOT_RE.search(tx) or LEGAL_RE.search(tx) or EQUIP_RE.search(tx): continue
        for w in set(re.split(r"[\s/|,]+", tx) + [tx]):
            t = norm(w)
            if 3 <= len(t) <= 10 and re.search(r"\d", t) and not bad_id(t): toks.append(t)
    # vertical IDs (trailer nose: one character per line) -> join stacked 1-2 char items of the same crop
    by_src = collections.defaultdict(list)
    for it in items:
        if 1 <= len(it["n"]) <= 2: by_src[it.get("src")].append(it)
    for src_, its in by_src.items():
        its.sort(key=lambda i: i["cy"]); used = set()
        for a in range(len(its)):
            if a in used: continue
            col = [its[a]]
            for b in range(a + 1, len(its)):
                if b not in used and abs(its[b]["cx"] - col[-1]["cx"]) < 0.01 and 0 < its[b]["cy"] - col[-1]["cy"] < 0.05: col.append(its[b]); used.add(b)
            if len(col) >= 4:
                t = "".join(i["n"] for i in col)
                if 4 <= len(t) <= 10 and re.search(r"\d", t) and not bad_id(t): toks.append(t)
    tc = collections.Counter(toks)
    # unit number
    strong = list((cfg or {}).get("strong_unit_patterns", STRONG_UNIT)) + list(carrier_map().get("by_unit_regex", {}).keys())
    ucs = [norm(rec.get("unit_number"))] + [norm(x) for x in _raw_cands(frames, ["unit_number"])]
    ucs = [u for i, u in enumerate(ucs) if u and u not in ucs[:i]]
    vt = None
    for u in ucs:
        c = [t for t in tc if lev(t, u) <= 1 and any(re.fullmatch(p, t) for p in UNIT_PATTERNS)]
        if not c:
            ud = re.findall(r"\d{3,}", u)
            c = [t for t in tc if ud and re.findall(r"\d{3,}", t)[-1:] == ud[-1:] and abs(len(t) - len(u)) <= 1 and any(re.fullmatch(p, t) for p in UNIT_PATTERNS)]
        if c:
            fleet = lambda t: any(re.fullmatch(p, t, re.I) for p in strong)
            if u in c: vt = u                                              # exact agreement
            elif fleet(u) and not any(fleet(t) for t in c): vt = u         # Vision dropped a fleet letter (C read as 6): keep the VLM spelling it confirms
            else: vt = max(c, key=lambda t: (fleet(t), tc[t], -lev(t, u)))   # otherwise Vision's exact characters win
            break
    if not vt and not is_car:
        c = [t for t in tc if tc[t] >= 2 and any(re.fullmatch(p, t, re.I) for p in strong)]
        if not c and (cfg or {}).get("ocr_only_ids", True):
            c = [t for t in tc if tc[t] >= 3 and any(re.fullmatch(p, t) for p in UNIT_PATTERNS) and not re.search(r"(SD|HD|XL|PLUS|HP|KW|CC|MM|KG|LB)$", t) and 4 <= len(t) <= 7]
        if c: vt = max(c, key=lambda t: tc[t])
    if vt:
        lv = prefer_letter_unit(vt, list(tc) + [it.get("n") or norm(it.get("text")) for it in items])
        if lv != vt: rec["unit_number_letter_from"] = vt; vt = lv
    if vt:
        mv_ = restore_mw_unit(vt, list(tc) + [it.get("n") or norm(it.get("text")) for it in items])
        if mv_ != vt: rec["unit_number_prefix_from"] = vt; vt = mv_
        cv_ = prefer_cab_unit(vt, tc)
        if cv_ != vt: rec["unit_number_trailer_style"] = vt; vt = cv_
    if vt: setv("unit_number", vt, ["vision"] + (["vlm"] if ucs else []), 0.95 if ucs else 0.8)
    else: clear("unit_number")
    unit = norm(rec.get("unit_number"))
    # trailer number
    tcs = [norm(rec.get("trailer_number"))] + [norm(x) for x in _raw_cands(frames, ["trailer_number"])]
    tcs = [t for i, t in enumerate(tcs) if t and t not in tcs[:i] and len(t) >= 5 and not re.fullmatch(r"(28|40|45|48|53)[A-Z]{0,2}", t)]
    tv = None
    if not is_car:
        for tn in tcs:
            c = [t for t in tc if len(t) >= 5 and lev(t, tn) <= 1 and (not unit or lev(t, unit) > 1)]
            if c: tv = max(c, key=lambda t: tc[t]); break
    if not tv and not is_car and (cfg or {}).get("ocr_only_ids", True):
        trl_toks = collections.Counter(t for t in toks)
        c = [t for t in trl_toks if trl_toks[t] >= 2 and len(t) >= 5 and (re.fullmatch(r"\d{4,7}[A-Z]{0,3}", t) or re.fullmatch(r"[A-Z]{1,4}\d{4,7}", t))
             and (not unit or lev(t, unit) > 1) and not re.fullmatch(r"(28|40|45|48|53)\D*", t)]
        if c: tv = max(c, key=lambda t: trl_toks[t]); tcs = []
    if tv: setv("trailer_number", tv, ["ocr"] + (["vlm"] if tcs else []), 0.9)
    else: clear("trailer_number")
    # DOT / NSC / CVOR / MC: prefix required, read by Vision
    if dots and not is_car:
        vd = re.sub(r"\D", "", rec.get("dot_number") or "")
        sc = {d: dots.count(d) + (2 if vd and lev(re.sub(r"\D", "", d.split(" ")[-1]), vd) <= 1 else 0) for d in set(dots)}
        uniq = sorted(sc, key=lambda d: (-sc[d], DOT_PRIO.get(d.rsplit(" ", 1)[0], 9)))
        ok = [d for d in uniq if sc[d] >= 2]           # read twice by Vision, or Vision + VLM agree
        if ok: setv("dot_number", ok[0], ["vision"], 0.95); rec["dot_numbers_all"] = ok
        else: clear("dot_number"); rec["dot_number_unverified"] = rec.get("dot_number_unverified") or uniq[0]
    else:
        clear("dot_number")
    # company: a VLM name whose distinctive word Vision also read on the vehicle, or a known carrier Vision read
    ccs = [rec.get("company")] + _raw_cands(frames, ["company"])
    ccs = [c.strip() for i, c in enumerate(ccs) if c and c not in ccs[:i]]
    ccs = [c for c in ccs if not MAKERS_RE.match(c) and not LEGAL_RE.search(c) and not re.search(r"\d{4,}", c) and len(c) >= 3]
    comp = None
    if not is_car:
        comp = next((c for c in ccs if company_supported(c, [it["text"] for it in items])), None)
        if not comp:
            known = list(carrier_map().get("names", []))
            try: known += [k for k, v in json.load(open(CARRIERS_PATH)).items() if isinstance(v, int) and v >= 2]
            except Exception: pass
            known = [k for k in known if not MAKERS_RE.match(k)]
            comp = next((k for k in known if company_supported(k, [it["text"] for it in items])), None)
    if comp: setv("company", normalise_company(comp), ["vision"] + (["vlm"] if comp in ccs else ["known"]), 0.9); (None if (cfg or {}).get("_no_remember") else remember_company(rec["company"]))
    else: clear("company")
    if rec.get("company_unverified") is None and ccs and not comp: rec["company_unverified"] = ccs[0]
    # company of record from the USDOT number (FMCSA), painted name kept as a cross-check
    usdot = [re.sub(r"\D", "", d) for d in (rec.get("dot_numbers_all") or ([rec["dot_number"]] if rec.get("dot_number") else [])) if d.startswith("US DOT")]
    if usdot and not is_car and (cfg or {}).get("fmcsa_lookup", True):
        nm = fmcsa_carrier(usdot[0], cfg)
        if nm:
            painted = rec.get("company"); rec["company_painted"] = painted
            setv("company", nm, ["fmcsa:" + usdot[0]] + (["painted-agrees"] if painted and company_supported(painted, [nm]) else (["painted:" + painted] if painted else [])), 0.98)
    scrub_clock(rec, [(cfg or {}).get("_t0")])
    for k in ("unit_number", "trailer_number"):
        if rec.get(k) and (recog_junk(rec[k]) or (k == "unit_number" and norm(rec[k]) in set(norm(x) for x in (cfg or {}).get("bogus_ids", [])))):
            rec[k + "_unverified"] = rec[k]; rec[k] = None; rec[k + "_conf"] = None; rec[k + "_src"] = ["rejected: junk / known misread"]
    try:
        sup = {}
        for k in ("unit_number", "trailer_number"):
            if rec.get(k): sup[k] = [it for it in items if norm(rec[k]) in it["n"]]
        if rec.get("dot_number"):
            dd = re.sub(r"\D", "", rec["dot_number"]); sup["dot_number"] = [it for it in items if dd and dd in re.sub(r"\D", "", it["text"])]
        if rec.get("company") and "vision" in (rec.get("company_src") or []):
            sup["company"] = [it for it in items if company_supported(rec["company"], [it["text"]])]
        rec["_id_items"] = {k: v for k, v in sup.items() if v}
    except Exception: rec["_id_items"] = {}
    rec["_vision_items"] = len(items); rec["_vision_texts"] = sorted(set(it["text"] for it in items))[:80]
    # 4-field cleanup: a unit / trailer number that is an OCR look-alike of a plate, or a phone-number fragment, is rejected
    try:
        _txts = [it.get("text") or "" for it in items]
        for k in ("unit_number", "trailer_number"):
            if not rec.get(k): continue
            why = None
            if plate_lookalike(rec[k], pl): why = "rejected: OCR look-alike of plate"
            elif k == "trailer_number" and phone_fragment(rec[k], _txts): why = "rejected: phone-number fragment"
            if why:
                rec[k + "_unverified"] = rec[k]; rec[k] = None; rec[k + "_conf"] = None; rec[k + "_src"] = [why]
    except Exception: pass
    return rec

def plate_crop_of(fi, k):
    """Plate crop for the VLM plate read; rebuilt from the frame when the job was resumed from disk (crops are not persisted)."""
    img, f = fi; p = f["plates"][k]
    if p.get("crop") is not None: return p["crop"]
    if img is None:
        j = f.get("_jpeg")
        if j is None and f.get("_path"): j = open(f["_path"], "rb").read()
        img = cv2.imdecode(np.frombuffer(j, np.uint8), cv2.IMREAD_COLOR)
    x1, y1, pw, ph = [int(v) for v in p["box"]]; h, w = img.shape[:2]; x2, y2 = x1 + pw, y1 + ph
    crop = img[max(0, y1 - ph // 8):min(h, y2 + ph // 8), max(0, x1 - pw // 10):min(w, x2 + pw // 10)]
    return cv2.resize(crop, None, fx=max(1.0, 480.0 / crop.shape[1]), fy=max(1.0, 480.0 / crop.shape[1]), interpolation=cv2.INTER_CUBIC)

def fast_record(frames, R, cfg):
    """Immediate record from plate OCR + vehicle detector only (no VLM): plate, region, coarse vehicle type, best frame index."""
    fr = [f for _, f in frames]
    rec = R.fuser.fuse([{"plates": f.get("plates", [])} for f in fr])
    regs = [(canon_region(p.get("region")), p["conf"], "plate-ocr") for f in fr for p in f.get("plates", []) if p.get("region") and rec.get("plate") and lev(p["text"], rec["plate"]) <= 1]
    r, c, s = vote([x for x in regs if x[0]])
    rec["plate_region"], rec["plate_region_conf"], rec["plate_region_src"] = r, (c if r else None), s
    yc = collections.Counter(main_vehicle(f)["cls"] for f in fr if main_vehicle(f))
    yl = yc.most_common(1)[0][0] if yc else None
    rec["vehicle_type"] = yl; rec["vehicle_type_conf"] = 0.5 if yl else None; rec["vehicle_type_src"] = ["yolo"] if yl else []
    order = sorted(range(len(frames)), key=lambda i: -(R.frame_score(frames[i][1]) + 4 * frames[i][1].get("presence", 0)))
    return rec, (order[0] if order else None)

FMCSA_CACHE = os.path.join(HOME, "carriers_dot_cache.json"); _fm_lock = threading.Lock()
def fmcsa_carrier(dot, cfg=None, timeout=3.0):
    """USDOT -> carrier name (DBA, else legal name). QCMobile API when FMCSA_WEBKEY is set (needs a free webKey), else the public
    SAFER company snapshot. Cached on disk forever (refresh by deleting the file); never blocks more than timeout."""
    dot = re.sub(r"\D", "", str(dot or ""))
    if not dot: return None
    with _fm_lock:
        try: cache = json.load(open(FMCSA_CACHE))
        except Exception: cache = {}
    if dot in cache: return cache[dot].get("name")
    name, legal, dba = None, None, None
    try:
        key = os.environ.get("FMCSA_WEBKEY") or (cfg or {}).get("fmcsa_webkey")
        if key:
            d = requests.get("https://mobile.fmcsa.dot.gov/qc/services/carriers/%s" % dot, params={"webKey": key}, timeout=timeout).json()
            c = (d.get("content") or {}).get("carrier") or {}; legal, dba = c.get("legalName"), c.get("dbaName")
        else:
            t = requests.get("https://safer.fmcsa.dot.gov/query.asp", params={"searchtype": "ANY", "query_type": "queryCarrierSnapshot",
                             "query_param": "USDOT", "query_string": dot}, timeout=timeout,
                             headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"}).text
            t = re.sub(r"\s+", " ", re.sub(r"&nbsp;", " ", re.sub(r"<[^>]+>", " ", t)))
            m = re.search(r"Legal Name: (.*?) DBA Name: (.*?) Physical Address", t)
            if m: legal, dba = m.group(1).strip() or None, m.group(2).strip() or None
        name = dba or legal
        if not name: return None                      # blocked / not found: do not cache
    except Exception:
        return None                                   # offline / timeout: try again next time
    with _fm_lock:
        try: cache = json.load(open(FMCSA_CACHE))
        except Exception: cache = {}
        cache[dot] = {"name": name, "legal": legal, "dba": dba, "t": time.time()}
        with open(FMCSA_CACHE, "w") as f: json.dump(cache, f, indent=1)
    return name

def split_by_approach(frames, cfg):
    """Split a pass where a NEW vehicle approaches (its track starts small and grows) while an earlier vehicle was in view
    (tow / lowboy / trailer tail followed by the next truck). Returns per-vehicle frame lists or None."""
    tracks = [t for t in track_vehicles(frames) if len(t["frames"]) >= 3]
    if len(tracks) < 2: return None
    area = lambda b: (b[2] - b[0]) * (b[3] - b[1])
    tracks.sort(key=lambda t: min(t["frames"]))
    bounds = []
    for t in tracks[1:]:
        s = min(t["frames"]); a0 = area(t["frames"][s]); amax = max(area(b) for b in t["frames"].values())
        earlier = [o for o in tracks if min(o["frames"]) <= s - 3 and o is not t]
        if a0 < 0.12 and amax >= 2 * a0 and earlier and not any(iou(o["frames"].get(s - 1, [0, 0, 0, 0]), t["frames"][s]) > 0.3 for o in earlier):
            if not bounds or s - bounds[-1] >= 3: bounds.append(s)
    if not bounds: return None
    idxs = [f["idx"] for _, f in frames]; cuts = [min(idxs)] + bounds + [max(idxs) + 1]; segs = []
    for a, b in zip(cuts, cuts[1:]):
        seg = [(j, f) for j, f in frames if a <= f["idx"] < b]
        if not seg: continue
        own = max(tracks, key=lambda t: sum(1 for i in t["frames"] if a <= i < b) + (2 if a <= min(t["frames"]) < b else 0))
        seg2 = []
        for j, f in seg:
            f2 = dict(f); vb = own["frames"].get(f["idx"])
            if vb:
                f2["vbox"] = vb; f2["ycls"] = own["cls"].most_common(1)[0][0]
                f2["plates"] = [p for p in f.get("plates", []) if p.get("tid") in (None, own["id"])]
            seg2.append((j, f2))
        segs.append(seg2)
    return segs if len(segs) >= 2 else None

def segment_pass(frames, cfg, prev_gap_s=999.0, log=print):
    """One motion event -> list of per-vehicle frame lists. Drops segments with no vehicle and the tail of the previous
    event's vehicle (lane already occupied when the event started, nothing new approaching, previous event just ended)."""
    segs = []
    for s0 in split_passes(frames, cfg):
        sub = None
        try: sub = split_vehicles(s0, cfg)
        except Exception as e: log("vehicle split failed: %r" % e)
        if not sub:
            try: sub = split_by_approach(s0, cfg)
            except Exception as e: log("approach split failed: %r" % e)
        segs += sub or [s0]
    first_idx = min(f["idx"] for _, f in frames) if frames else 1
    out = []
    for k, s in enumerate(segs):
        fr = [f for _, f in s]
        good = set(f["idx"] for f in fr for p in f.get("plates", []) if p["conf"] >= 0.6 and len(p["text"]) >= 4)
        vfr = sum(1 for f in fr if f.get("vehicles") or f.get("vbox"))
        if len(fr) > 1 and vfr < 2 and len(good) < 2:
            log("segment %d: no moving vehicle (%d vehicle frames, %d plate frames) - dropped" % (k, vfr, len(good))); continue
        f0 = fr[0]
        occupied = f0["idx"] == first_idx and f0.get("presence", 0) >= 0.10
        def small(f): return any((v["box"][2] - v["box"][0]) * (v["box"][3] - v["box"][1]) < 0.20 for v in (f.get("vehicles") or []))
        approaching = any(small(f) for f in fr[:3])
        if k == 0 and occupied and not approaching and prev_gap_s <= cfg.get("continuation_gap_s", 120):
            log("segment %d: lane occupied at start, nothing approaching, previous event ended %.0fs before - tail of previous vehicle, dropped" % (k, prev_gap_s)); continue
        out.append(s)
    return out

# ------------------------------------------------------------------ output
import csv, datetime as dt
FIELDS = [("plate", "licence_plate"), ("unit_number", "unit_number"), ("trailer_number", "trailer_number"),
          ("dot_number", "dot_number"), ("company", "company"), ("vehicle_type", "vehicle_type")]

def lev(a, b):
    if a == b: return 0
    if abs(len(a) - len(b)) > 1: return 9
    if len(a) == len(b): return sum(x != y for x, y in zip(a, b))
    if len(a) > len(b): a, b = b, a
    return 1 if any(a == b[:i] + b[i + 1:] for i in range(len(b))) else 9

def vision_support(rec, vision_texts):
    """Boost unit/trailer/plate when Apple Vision OCR independently read the same string (<=1 char diff)."""
    vt = [norm(t) for t in vision_texts if len(norm(t)) >= 3]
    for key in ("unit_number", "trailer_number", "plate"):
        v = rec.get(key)
        if not v: continue
        if any(lev(v, t) <= 1 or (len(v) >= 5 and v in t) for t in vt):
            rec[key + "_conf"] = round(min(0.99, (rec.get(key + "_conf") or 0) + 0.15), 2)
            if "vision" not in rec[key + "_src"]: rec[key + "_src"] = rec[key + "_src"] + ["vision"]
    return rec

class EventWriter:
    def __init__(self, home=HOME, dedupe_secs=300):
        self.home = home; self.dedupe = dedupe_secs; self.recent = []     # (time, plate, unit, event_id)
        self.csv_path = os.path.join(home, "detections.csv"); self.jsonl_path = os.path.join(home, "events.jsonl")
        os.makedirs(os.path.join(home, "events"), exist_ok=True)
        if not os.path.exists(self.csv_path):
            with open(self.csv_path, "w", newline="") as f:
                csv.writer(f).writerow(["timestamp", "event_id", "text", "type", "confidence", "frames_seen", "source", "snapshot"])
        self.lock = threading.Lock()
    def repeat_of(self, rec, t):
        for (tt, p, u, eid) in reversed(self.recent):
            if t - tt > self.dedupe: break
            if (rec.get("plate") and p and lev(rec["plate"], p) <= 1) or (rec.get("unit_number") and u and rec["unit_number"] == u): return eid
        return None
    def write_status(self, ev_id, t0, rec, status, best_jpeg=None, frame=None, meta=None):
        """Provisional (fast-path) or retracted record; the final write for the same event id supersedes it."""
        with self.lock:
            if status == "provisional":
                if self.repeat_of(rec, t0): return "repeat - provisional not shown"
                if best_jpeg is not None:
                    with open(os.path.join(self.home, "events", ev_id + ".jpg"), "wb") as f: f.write(best_jpeg)
                    if frame is not None:
                        try:
                            img = cv2.imdecode(np.frombuffer(best_jpeg, np.uint8), cv2.IMREAD_COLOR)
                            annotate(img, frame, rec, os.path.join(self.home, "events", ev_id + "_annotated.jpg"))
                        except Exception: pass
            dets = []
            for key, typ in FIELDS:
                v = rec.get(key)
                if v: dets.append({"text": v + (" (%s)" % rec["plate_region"] if key == "plate" and rec.get("plate_region") else ""), "type": typ,
                                   "conf": rec.get(key + "_conf"), "frames": None, "source": "+".join(rec.get(key + "_src") or [])})
            out = {"event": ev_id, "start": dt.datetime.fromtimestamp(t0).isoformat(timespec="seconds"), "status": status, "engine": "v3",
                   "vehicle": {k: v for k, v in rec.items() if not k.startswith("_")}, "detections": dets, "snapshot": ev_id + ".jpg"}
            out.update(meta or {})
            with open(self.jsonl_path, "a") as f: f.write(json.dumps(out, default=str) + "\n")
            return "%s: %s" % (status, ", ".join("%s=%s" % (d["type"], d["text"]) for d in dets))
    def write(self, ev_id, t0, duration, frames_imgs, rec, best_i, best_jpeg=None, meta=None, reprocessed=False, write_images=True):
        with self.lock:
            has_id = any(rec.get(k) for k in ("plate", "unit_number", "trailer_number", "dot_number"))
            if not has_id and not rec.get("vehicle_type"):
                return "no vehicle identified"
            rep = None if reprocessed else self.repeat_of(rec, t0)
            if rep:
                return "same vehicle as %s (within %ds) - not logged again" % (rep, self.dedupe)
            self.recent.append((t0, rec.get("plate"), rec.get("unit_number"), ev_id))
            snap = ev_id + ".jpg"
            if write_images and best_i is not None:
                img, fr = frames_imgs[best_i]
                p = os.path.join(self.home, "events", snap)
                if best_jpeg is not None:
                    with open(p, "wb") as f: f.write(best_jpeg)
                else:
                    cv2.imwrite(p, img, [cv2.IMWRITE_JPEG_QUALITY, 92])
                annotate(img, fr, rec, os.path.join(self.home, "events", ev_id + "_annotated.jpg"))
            n_frames = len(frames_imgs)
            dets = []
            for key, typ in FIELDS:
                v = rec.get(key)
                if not v: continue
                text = v + (" (%s)" % rec["plate_region"] if key == "plate" and rec.get("plate_region") else "")
                dets.append({"text": text, "type": typ, "conf": rec.get(key + "_conf"), "frames": n_frames, "source": "+".join(rec.get(key + "_src") or [])})
            ts = dt.datetime.fromtimestamp(t0).isoformat(timespec="seconds")
            vlm_runs = [f.get("vlm") for _, f in frames_imgs if f.get("vlm")]
            for _, f in frames_imgs: f.pop("_jpeg", None)
            out = {"event": ev_id, "start": ts, "duration_s": round(duration, 1) if duration is not None else None, "engine": "v2",
                   "reprocessed": reprocessed, "vehicle": rec, "detections": dets, "snapshot": snap,
                   "frames_analysed": n_frames, "vlm_runs": len(vlm_runs),
                   "vlm_secs": round(sum(v.get("_secs", 0) for v in vlm_runs), 1)}
            out.update(meta or {})
            with open(self.jsonl_path, "a") as f: f.write(json.dumps(out) + "\n")
            with open(self.csv_path, "a", newline="") as f:
                w = csv.writer(f)
                for d in dets:
                    w.writerow([ts, ev_id, d["text"], d["type"], "%.2f" % (d["conf"] or 0), d["frames"], d["source"], snap])
            return ", ".join("%s=%s(%.2f)" % (d["type"], d["text"], d["conf"] or 0) for d in dets)

if __name__ == "__main__":
    import sys, glob
    cfg = load_config()
    if len(sys.argv) > 1 and sys.argv[1] == "overlay":
        src = sys.argv[2] if len(sys.argv) > 2 else sorted(glob.glob(os.path.join(HOME, "events", "*[0-9].jpg")))[-1]
        overlay(src, os.path.join(HOME, "roi_overlay.jpg"), cfg); print("wrote roi_overlay.jpg")
    elif len(sys.argv) > 1 and sys.argv[1] == "eval":
        R = Recogniser(cfg)
        groups = collections.OrderedDict()
        for p in sys.argv[2:]:
            groups.setdefault(p, []).append(p)
        for name, paths in groups.items():
            fi = []
            for p in paths:
                im = cv2.imread(p); t = time.time(); fr = R.analyse_frame(im); fr["t_plate"] = round(time.time() - t, 2); fi.append((im, fr))
            t = time.time(); rec, bi = R.finalise(fi); dt = round(time.time() - t, 1)
            v = [f.get("vlm") for _, f in fi if f.get("vlm")] + [x for _, f in fi for x in f.get("vlm_plates", [])]
            print(json.dumps({"image": os.path.basename(name), "record": rec, "plates": [[(p["text"], p["conf"], p["region"], p["height_px"]) for p in f["plates"]] for _, f in fi], "vlm": v, "finalise_s": dt}))
            out = os.path.join(HOME, "rework", os.path.basename(name).replace(".jpg", "_v2.jpg"))
            annotate(fi[bi][0], fi[bi][1], rec, out)

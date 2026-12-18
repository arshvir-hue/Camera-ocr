"""Auto-labelled training samples for later fine-tuning (plates, unit / trailer / DOT / MC / company text) plus full-vehicle
frames with YOLO boxes for an "ID text location" detector (every accepted ID visible in a saved frame is boxed, so the
detector is not taught that a real ID is background). Crops are saved only for high-agreement reads (cfg dataset_min_frames, default 20
agreeing frames; plate conf >= dataset_min_conf). Disk is capped (dataset_cap_gb, default 20): the oldest samples are deleted.

Layout (HOME/dataset):
  crops/<field>/<eid>_<n>.jpg   + labels.tsv   (path, text, field, location, conf, agree_frames, verified, site, eid)
  yolo/images/<eid>_<idx>.jpg   yolo/labels/<eid>_<idx>.txt  (class cx cy w h, normalised)   yolo/meta/<eid>_<idx>.json
  yolo/classes.txt
"""
import os, re, json, time, threading, glob
import cv2, numpy as np
CLASSES = ["plate", "unit", "trailer", "dot", "mc", "company", "vehicle"]
FIELD_OF = {"plate": "plate", "unit_number": "unit", "trailer_number": "trailer", "company": "company"}
LOCATIONS = ["plate area", "cab door", "hood", "bumper", "roof fairing", "trailer rear", "trailer front corner", "trailer side", "unknown"]
_lock = threading.Lock(); _size = {"bytes": None, "n": 0}

def _root(cfg, home):
    return cfg.get("dataset_dir") or os.path.join(home, "dataset")

def _du(root):
    tot = 0
    for dp, _, fs in os.walk(root):
        for f in fs:
            try: tot += os.path.getsize(os.path.join(dp, f))
            except OSError: pass
    return tot

def _enforce_cap(root, cap):
    """Delete the oldest samples (by file mtime) until the dataset is under 95% of the cap."""
    files = []
    for dp, _, fs in os.walk(root):
        for f in fs:
            if f.endswith((".jpg", ".txt", ".json")) and f != "classes.txt":
                p = os.path.join(dp, f)
                try: st = os.stat(p); files.append((st.st_mtime, st.st_size, p))
                except OSError: pass
    tot = sum(s for _, s, _ in files); files.sort()
    while files and tot > 0.95 * cap:
        _, s, p = files.pop(0)
        try: os.unlink(p); tot -= s
        except OSError: pass
    return tot

def _account(root, cfg, added):
    cap = float(cfg.get("dataset_cap_gb", 20)) * 1e9
    with _lock:
        if _size["bytes"] is None or _size["n"] % 200 == 0: _size["bytes"] = _du(root)
        _size["bytes"] += added; _size["n"] += 1
        if _size["bytes"] > cap: _size["bytes"] = _enforce_cap(root, cap)

def dot_kind(v):
    v = (v or "").upper()
    if v.startswith("MC") or v.startswith("MX") or " MC" in v[:6]: return "mc"
    return "dot"

def location_of(item, vbox, field, direction=None):
    """Where on the vehicle an ID was read. Heuristic from the OCR crop tag and the text position inside the vehicle box
    (camera sees the truck front-left: the front/hood is on the box's left part, the cab door on its right part)."""
    src = str(item.get("src") or "")
    if field == "plate": return "plate area"
    if src.startswith("stk") or src.endswith("r"): return "trailer front corner"
    if src.startswith("trl"): return "trailer rear" if direction == "departing" else "trailer side"
    if not vbox: return "unknown"
    x0, y0, x1, y1 = vbox; w = max(1e-6, x1 - x0); h = max(1e-6, y1 - y0)
    rx = (item["cx"] - x0) / w; ry = (item["cy"] - y0) / h
    if ry < 0.18: return "roof fairing"
    if ry > 0.82: return "bumper"
    return "cab door" if rx >= 0.45 else "hood"

def _frame_of(fi, idx):
    for img, f in fi:
        if f.get("idx") == idx: return img, f
    return None, None

def _load(img, f):
    if img is not None: return img
    try:
        if f.get("_path"): return cv2.imread(f["_path"])
        if f.get("_jpeg") is not None: return cv2.imdecode(np.frombuffer(f["_jpeg"], np.uint8), cv2.IMREAD_COLOR)
    except Exception: return None
    return None

def save(eid, rec, fi, job, id_items, cfg, home, site=""):
    """Called after a FINAL record is written. Returns a short summary string (or '' when nothing qualified)."""
    if not cfg.get("dataset_enabled", True): return ""
    root = _root(cfg, home); minf = int(cfg.get("dataset_min_frames", 20)); minc = float(cfg.get("dataset_min_conf", 0.9))
    os.makedirs(os.path.join(root, "yolo", "images"), exist_ok=True); os.makedirs(os.path.join(root, "yolo", "labels"), exist_ok=True)
    os.makedirs(os.path.join(root, "yolo", "meta"), exist_ok=True)
    cp = os.path.join(root, "yolo", "classes.txt")
    if not os.path.exists(cp): open(cp, "w").write("\n".join(CLASSES) + "\n")
    labels = []          # (frame idx, class, box[x0,y0,x1,y1] fractions, text, field, location, verified)
    crops = []           # (field, img, box px, text, location, conf, agree, verified, idx)
    norm = lambda s: re.sub(r"[^0-9A-Z]", "", str(s or "").upper())
    # plate: many agreeing reads at high confidence
    plate = rec.get("plate"); votes = job.get("votes") or {}
    plate_ok = bool(plate) and votes.get(plate, 0) >= minf and (rec.get("plate_conf") or 0) >= minc
    if plate:
        n = 0
        for img, f in fi:
            for p in f.get("plates") or []:
                if norm(p.get("text")) == norm(plate) and p.get("conf", 0) >= (minc if plate_ok else 0.5):
                    im = _load(img, f)
                    if im is None: continue
                    H, W = im.shape[:2]; x, y, pw, ph = [float(v) for v in p["box"]]
                    b = [x / W, y / H, (x + pw) / W, (y + ph) / H]
                    labels.append((f.get("idx"), "plate", b, plate, "plate", "plate area", False))
                    if plate_ok and n < 4: crops.append(("plate", im, b, plate, "plate area", p.get("conf"), votes.get(plate), False, f.get("idx"))); n += 1
    # IDs: agreeing frames = max(stream per-frame support, final-pass items)
    sup = job.get("id_support") or {}
    fm = [str(x)[6:] for x in rec.get("company_src") or [] if str(x).startswith("fmcsa:")]
    for k, its in (id_items or {}).items():
        v = rec.get(k)
        if not v or not its: continue
        field = FIELD_OF.get(k) or (dot_kind(v) if k == "dot_number" else None)
        if not field: continue
        agree = max(int(sup.get(k, 0)), len(set(i.get("src") for i in its)))
        verified = bool(k == "dot_number" and fm and re.sub(r"\D", "", v) == fm[0] and v.upper().startswith("US DOT"))   # FMCSA confirmed this USDOT
        strong = agree >= minf
        for it in its[:6]:
            m = re.search(r"(\d+)r?$", str(it.get("src") or "")); idx = int(m.group(1)) if m else None
            img, f = _frame_of(fi, idx)
            if f is None: continue
            im = _load(img, f)
            if im is None or not it.get("bw"): continue
            b = [it["cx"] - it["bw"] / 2, it["cy"] - it["bh"] / 2, it["cx"] + it["bw"] / 2, it["cy"] + it["bh"] / 2]
            loc = location_of(it, f.get("vbox"), field, rec.get("direction"))
            labels.append((idx, field, b, it["text"], field, loc, verified))
            if strong: crops.append((field, im, b, it["text"] if field != "dot" else v, loc, it.get("conf"), agree, verified, idx))
    if not crops: return ""
    added = 0; tsv = os.path.join(root, "labels.tsv"); new_tsv = not os.path.exists(tsv)
    with open(tsv, "a") as T:
        if new_tsv: T.write("path\ttext\tfield\tlocation\tconf\tagree_frames\tverified\tsite\teid\n")
        for n, (field, im, b, text, loc, conf, agree, ver, idx) in enumerate(crops):
            H, W = im.shape[:2]; x0, y0, x1, y1 = b; pw, ph = (x1 - x0) * W, (y1 - y0) * H
            c = im[max(0, int(y0 * H - 0.15 * ph)):min(H, int(y1 * H + 0.15 * ph)), max(0, int(x0 * W - 0.08 * pw)):min(W, int(x1 * W + 0.08 * pw))]
            if c.size == 0: continue
            d = os.path.join(root, "crops", field); os.makedirs(d, exist_ok=True); p = os.path.join(d, "%s_%d.jpg" % (eid, n))
            cv2.imwrite(p, c, [cv2.IMWRITE_JPEG_QUALITY, 95]); added += os.path.getsize(p)
            T.write("%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n" % (os.path.relpath(p, root), text, field, loc, conf, agree, ver, site, eid))
    # full-vehicle frames with all boxes of that frame (YOLO), at most 2 per vehicle, long side <= 1920 px
    by_idx = {}
    for idx, cls, b, text, field, loc, ver in labels: by_idx.setdefault(idx, []).append((cls, b, text, loc, ver))
    crop_idx = set(c[8] for c in crops)                   # full frames: those with a qualifying crop; every accepted ID in them is boxed
    for idx in sorted([i for i in by_idx if i in crop_idx], key=lambda i: -len(by_idx[i]))[:2]:
        img, f = _frame_of(fi, idx)
        im = _load(img, f) if f is not None else None
        if im is None: continue
        rows = list(by_idx[idx])
        if f.get("vbox"): rows.append(("vehicle", list(f["vbox"]), rec.get("vehicle_type") or "", "", False))
        s = min(1.0, 1920.0 / max(im.shape[:2])); im2 = cv2.resize(im, None, fx=s, fy=s, interpolation=cv2.INTER_AREA) if s < 1 else im
        stem = "%s_%s" % (eid, idx); ip = os.path.join(root, "yolo", "images", stem + ".jpg"); cv2.imwrite(ip, im2, [cv2.IMWRITE_JPEG_QUALITY, 92])
        with open(os.path.join(root, "yolo", "labels", stem + ".txt"), "w") as L:
            for cls, b, *_ in rows:
                x0, y0, x1, y1 = [min(1.0, max(0.0, v)) for v in b]
                if x1 > x0 and y1 > y0: L.write("%d %.6f %.6f %.6f %.6f\n" % (CLASSES.index(cls), (x0 + x1) / 2, (y0 + y1) / 2, x1 - x0, y1 - y0))
        json.dump({"eid": eid, "site": site, "frame_idx": idx, "saved": time.strftime("%Y-%m-%dT%H:%M:%S"), "vehicle_type": rec.get("vehicle_type"),
                   "boxes": [{"class": cls, "box_xyxy": b, "text": text, "location": loc, "verified": ver} for cls, b, text, loc, ver in rows]},
                  open(os.path.join(root, "yolo", "meta", stem + ".json"), "w"), indent=1)
        added += os.path.getsize(ip)
    _account(root, cfg, added)
    return "%d crops (%s)" % (len(crops), ",".join(sorted(set(c[0] for c in crops))))

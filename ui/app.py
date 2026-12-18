r"""Gate Recognition - read-only web UI for the truck gate (default port 8090).

Reads the same files as multicam/live.py (events.jsonl, cams/<ip>/{events,sources,ring,ring_boxes.jsonl,status.json,stream_stats.json},
clips/<pass>/clip.json). It never writes into <repo>\multicam and never talks to cameras or NVRs.
Its own files: <repo>\ui\cache (resized pictures, posters) and <repo>\ui\data\detections (per-frame boxes saved for clips).
Settings: <repo>\ui\.env (see .env.example). Uses CPU only (OpenCV for resizing); no GPU.
"""
import os, sys, re, json, time, threading, datetime as dt, hmac, hashlib, secrets, ipaddress, io, zipfile, csv, urllib.parse, subprocess, glob, logging
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import cv2
try:
    import psutil
except Exception:
    psutil = None
from zoneinfo import ZoneInfo
TZ_E, TZ_S = ZoneInfo("America/Toronto"), ZoneInfo("America/Los_Angeles")
cv2.setNumThreads(1)

UI = os.path.dirname(os.path.abspath(__file__))
def load_env(p):
    env = {}
    try:
        for l in open(p, encoding="utf-8-sig"):
            l = l.strip()
            if not l or l.startswith("#") or "=" not in l: continue
            k, v = l.split("=", 1); env[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return env
ENV = load_env(os.path.join(UI, ".env"))
def cfg(k, d=""): return os.environ.get(k) or ENV.get(k) or d
MC = cfg("CAMOCR_MULTICAM", os.path.join(os.path.dirname(UI), "multicam"))
PORT = int(cfg("UI_PORT", "8090")); BIND = cfg("UI_BIND", "0.0.0.0")
YARD = cfg("UI_YARD", "Main yard")
CACHE = os.path.join(UI, "cache"); THUMBS = os.path.join(CACHE, "thumbs"); POSTERS = os.path.join(CACHE, "posters")
DETS = os.path.join(UI, "data", "detections"); STATIC = os.path.join(UI, "static")
for d_ in (THUMBS, POSTERS, DETS): os.makedirs(d_, exist_ok=True)
LOGIN_REQUIRED = cfg("UI_LOGIN_REQUIRED", "false").lower() in ("1", "true", "yes", "on")
UI_USER = cfg("UI_USERNAME"); UI_PASS = cfg("UI_PASSWORD")
SECRET = (cfg("UI_SESSION_SECRET") or secrets.token_hex(32)).encode()
TRUSTED = []
for x_ in cfg("UI_TRUSTED_NETS", "127.0.0.0/8").split(","):
    try: TRUSTED.append(ipaddress.ip_network(x_.strip(), strict=False))
    except ValueError: pass
ALLOWED = []
for x_ in cfg("UI_ALLOWED_NETS", "127.0.0.0/8,10.0.0.0/8,192.168.0.0/16").split(","):
    try: ALLOWED.append(ipaddress.ip_network(x_.strip(), strict=False))
    except ValueError: pass
def allowed(ip):
    try: a = ipaddress.ip_address(ip); return any(a in net for net in ALLOWED)
    except ValueError: return False
RET_CLIPS = cfg("UI_RETENTION_CLIPS_DAYS", "7"); RET_PICS = cfg("UI_RETENTION_PICTURES_DAYS", "not set")
logging.basicConfig(filename=os.path.join(UI, "ui.log"), level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ui")

# ---------------------------------------------------------------- cameras and lanes
CAMS = {  # ip: (lane, short name, full name)
    "192.0.2.10": ("entry", "Truck front", "Entry truck front"),
    "192.0.2.131": ("entry", "Plate camera", "Entry plate camera"),
    "192.0.2.4": ("entry", "Trailer back", "Entry trailer back"),
    "192.0.2.8": ("exit", "Truck front", "Exit truck front"),
    "192.0.2.118": ("exit", "Plate camera", "Exit plate camera"),
    "192.0.2.66": ("exit", "Trailer back", "Exit trailer back"),
    "192.0.2.5": ("exit", "Trailer side", "Exit trailer side"),
    # Charger - Laredo 01 (live since Dec 17, 2026)
    "198.51.100.199": ("entry", "Front LPR", "Laredo Entry L1 front LPR"),
    "198.51.100.116": ("entry", "Unit / front", "Laredo Entry L1 unit/front"),
    "198.51.100.12": ("entry", "Rear LPR", "Laredo Entry L1 rear"),
    "198.51.100.231": ("exit", "Front LPR", "Laredo Exit front LPR"),
    "198.51.100.124": ("exit", "Side / unit", "Laredo Exit side/unit"),
    "198.51.100.140": ("exit", "Rear / corner", "Laredo Exit rear/corner"),
 # QRO Queretaro (live since Dec 18, 2026)
 "203.0.113.69": ("entry", "Front LPR", "QRO Entry L2 front LPR"),
 "203.0.113.103": ("entry", "Unit / front", "QRO Entry L2 unit/front"),
 "203.0.113.109": ("entry", "Rear LPR", "QRO Entry L2 rear"),
 "203.0.113.66": ("exit", "Front LPR", "QRO Exit L1 front LPR"),
 "203.0.113.100": ("exit", "Side / unit", "QRO Exit L1 side/unit"),
 "203.0.113.107": ("exit", "Rear LPR", "QRO Exit L1 rear"),
 # NLD Nuevo Laredo (live since Dec 18, 2026)
 "203.0.113.62": ("entry", "Front LPR", "NLD Entry L1 front LPR"),
 "203.0.113.133": ("entry", "Unit / front", "NLD Entry L1 unit/front"),
 "203.0.113.119": ("entry", "Rear LPR", "NLD Entry L1 rear"),
 "203.0.113.63": ("exit", "Front LPR", "NLD Exit L1 front LPR"),
 "203.0.113.128": ("exit", "Side / unit", "NLD Exit L1 side/unit"),
 "203.0.113.117": ("exit", "Rear LPR", "NLD Exit L1 rear"),
}
NAMES = {ip: v[2] for ip, v in CAMS.items()}

def _active_cams():
    """IPs with active != false in multicam/cams.json (falls back to every known camera)."""
    try:
        cj = json.load(open(os.path.join(MC, "cams.json"), encoding="utf-8"))
        act = {c["ip"] for c in cj["cams"] if c.get("active", True)}
        return act or set(CAMS)
    except Exception:
        return set(CAMS)
try:   # register every camera in multicam/cams.json so cameras not listed above are shown too
    _ROLE_SHORT = {"front": "Truck front", "lpv": "Plate camera", "rear": "Trailer back", "side": "Trailer side", "overview": "Overview", "face": "Face"}
    for _c in json.load(open(os.path.join(MC, "cams.json"), encoding="utf-8"))["cams"]:
        if _c["ip"] not in CAMS:
            CAMS[_c["ip"]] = (_c.get("lane", "entry"), _ROLE_SHORT.get(_c.get("role"), _c.get("role", "")), _c.get("label") or _c["ip"])
except Exception:
    pass
NAMES = {ip: v[2] for ip, v in CAMS.items()}

LANES = {"entry": {"name": "Entry", "direction": "Inbound", "main": "203.0.113.133"},
         "exit": {"name": "Exit", "direction": "Outbound", "main": "203.0.113.63"}}
PHOTO_PREF = ["203.0.113.63", "203.0.113.133", "203.0.113.62", "203.0.113.128", "203.0.113.119", "203.0.113.117", "203.0.113.66", "203.0.113.103", "203.0.113.69", "203.0.113.100", "203.0.113.109", "203.0.113.107", "198.51.100.231", "198.51.100.116", "198.51.100.199", "198.51.100.124", "198.51.100.12", "198.51.100.140", "192.0.2.8", "192.0.2.10", "192.0.2.118", "192.0.2.131", "192.0.2.5", "192.0.2.66", "192.0.2.4"]
REAR = {"192.0.2.66", "192.0.2.4", "198.51.100.12", "198.51.100.140", "203.0.113.109", "203.0.113.107", "203.0.113.119", "203.0.113.117"}
FIELDS = ("plate", "trailer_plate", "unit_number", "trailer_number", "dot_number", "company", "vehicle_type")
SHOW = ("plate", "trailer_plate", "unit_number", "trailer_number", "dot_number", "company")
FLAB = {"plate": "Truck plate", "trailer_plate": "Trailer plate", "unit_number": "Truck unit #", "trailer_number": "Trailer unit #",
        "dot_number": "USDOT / MC", "company": "Company", "vehicle_type": "Vehicle type"}
IP_RE = r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}"   # camera ip (folder name under multicam/cams)

# ---------------------------------------------------------------- same cleaning / merging rules as live.py (read-only copy)
def n(s): return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())
def clean(f, v, conf):
    v = str(v or "").strip(); k = n(v)
    if not v or (conf is not None and conf < 0.3): return ""
    if f == "plate": return v if 5 <= len(k) <= 8 and re.search(r"\d", k) else ""   # v9: all-digit plates (3746886) are real
    if f == "trailer_plate": return v if 5 <= len(k) <= 8 and re.search(r"\d", k) else ""  # trailer plates can be all digits
    if f in ("unit_number", "trailer_number"): return v if 3 <= len(k) <= 10 and re.search(r"\d", k) else ""
    if f == "dot_number":
        d = re.sub(r"\D", "", v); return ("MC " if "MC" in v.upper() else "DOT ") + d if 5 <= len(d) <= 8 else ""
    if f == "company": return v if len(re.sub(r"[^A-Za-z]", "", v)) >= 3 else ""
    return v
def lev(a, b):
    p = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        c = [i]
        for j, cb in enumerate(b, 1): c.append(min(p[j] + 1, c[j - 1] + 1, p[j - 1] + (ca != cb)))
        p = c
    return p[-1]
def plate_same(a, b):
    a, b = n(a), n(b)
    return bool(a) and bool(b) and lev(a, b) <= (1 if min(len(a), len(b)) >= 5 else 0)
UNIT_PATTERNS = [r"\d{3}[A-Z]\d{2}", r"[A-Z]{1,3}\d{2,4}[A-Z]\d{2}", r"[A-Z]{1,4}\d{2,5}", r"\d{2,6}[A-Z]{0,3}", r"[A-Z]{2,4}\d{3,4}", r"\d{3,4}[A-Z]{1,2}\d{2}"]
def unit_ok(u, plates):
    k = n(u)
    if not k or k in ("1680", "1500"): return False
    if not any(re.fullmatch(p_, k) for p_ in UNIT_PATTERNS): return False
    for pl in plates:
        q = n(pl)
        if q and len(k) >= 3 and (k in q or q in k): return False
    return True
def fix_row(row):
    if row["trailer_plate"] and not clean("trailer_plate", row["trailer_plate"], None): row["trailer_plate"] = ""
    if row["unit_number"] and not unit_ok(row["unit_number"], [row["plate"], row["trailer_plate"], row.get("_tp")]): row["unit_number"] = ""
    if row["plate"] and row["trailer_plate"] and lev(n(row["plate"]), n(row["trailer_plate"])) <= 1:
        src = set(row["_src"].get("plate") or []); cams = set(row["_photos"])
        if (src and src <= REAR) or (cams and cams <= REAR): row["plate"] = ""
    if row["trailer_number"] and row["unit_number"] and n(row["trailer_number"]) == n(row["unit_number"]): row["trailer_number"] = ""
    return row
def to_eastern(iso):
    return dt.datetime.fromisoformat(iso).replace(tzinfo=TZ_S).astimezone(TZ_E)
def merge_rows(rows):
    out = []
    for r in rows:
        tgt = None
        for o in reversed(out[-40:]):
            if o["lane"] != r["lane"] or abs(o["_dt"].timestamp() - r["_dt"].timestamp()) > 25: continue
            if plate_same(o["plate"], r["plate"]) or (o.get("_tp") and plate_same(o["_tp"], r["plate"])) or (r.get("_tp") and plate_same(r["_tp"], o["plate"])) \
               or (o.get("_p2") and plate_same(o["_p2"], r["plate"])) or (r.get("_p2") and plate_same(r["_p2"], o["plate"])):
                tgt = o; break
        if tgt is None: out.append(r); continue
        if r.get("_p2") and not tgt.get("_p2") and not plate_same(r["_p2"], tgt["plate"]): tgt["_p2"] = r["_p2"]; tgt["_p2r"] = r.get("_p2r"); tgt["_p1r"] = tgt.get("_p1r") or r.get("_p1r")
        for ip, ph in r["_photos"].items(): tgt["_photos"].setdefault(ip, ph)
        for k in FIELDS:
            if not tgt[k] and r[k]:
                tgt[k] = r[k]
                for kk in ("_src", "_conf", "_chk", "_fsrc", "_foth", "_alt"): tgt[kk][k] = r[kk].get(k)
        if r["_dt"] < tgt["_dt"]: tgt["_dt"] = r["_dt"]
        for m in r["_members"]:
            if m not in tgt["_members"]: tgt["_members"].append(m)
        for pid in r["_pids"]:
            if pid not in tgt["_pids"]: tgt["_pids"].append(pid)
        for ip, d in r["_percam"].items(): tgt["_percam"].setdefault(ip, {}).update(d)
        tgt["_bobtail"] = tgt["_bobtail"] or r["_bobtail"]
        tgt["_lat"] = tgt["_lat"] if tgt["_lat"] is not None else r["_lat"]
    return out

# ---------------------------------------------------------------- events cache
class Store:
    def __init__(self):
        self.lock = threading.Lock(); self.last = {}; self.off = 0; self.buf = b""; self.sig = None
        self.rows = []; self.by_pid = {}; self.built = 0.0; self.updated = None
    def _read_new(self):
        p = os.path.join(MC, "events.jsonl")
        try: st = os.stat(p)
        except FileNotFoundError: return False
        if st.st_size < self.off: self.last, self.off, self.buf = {}, 0, b""  # file was rotated
        if st.st_size == self.off: return False
        with open(p, "rb") as f:
            f.seek(self.off); data = self.buf + f.read(); self.off = f.tell()
        lines = data.split(b"\n"); self.buf = lines.pop()
        for l in lines:
            try: r = json.loads(l); self.last[r["pass"]] = r
            except Exception: pass
        self.updated = dt.datetime.fromtimestamp(st.st_mtime, TZ_E)
        return True
    def get(self):
        with self.lock:
            if time.time() - self.built > 2:
                self.built = time.time()
                if self._read_new() or not self.rows: self._build()
            return self.rows, self.by_pid
    def _build(self):
        out = []
        for r in sorted(self.last.values(), key=lambda r: r["start"], reverse=True):
            if r.get("status") == "merged": continue
            F = r.get("fields") or {}
            row = {k: clean(k, (F.get(k) or {}).get("value"), (F.get(k) or {}).get("conf")) for k in FIELDS}
            if row["trailer_number"] and row["unit_number"] and n(row["trailer_number"]) == n(row["unit_number"]): row["trailer_number"] = ""
            if not (row["plate"] or row["trailer_plate"] or row["unit_number"] or row["trailer_number"] or row["dot_number"]): continue
            _P2 = F.get("plate_2") or {}; _p2 = clean("plate", _P2.get("value"), _P2.get("conf"))
            row["_p2"] = _p2 if _p2 and not plate_same(_p2, row["plate"]) else ""; row["_p2r"] = _P2.get("region"); row["_p1r"] = (F.get("plate") or {}).get("region")
            bt = (F.get("bobtail") or {}).get("value")
            try: dte = to_eastern(r["start"])
            except Exception: continue
            row.update(_dt=dte, lane="entry" if r.get("lane") == "entry" else "exit",
                       _photos={ip: v for ip, v in (r.get("photos") or {}).items() if ip in NAMES},
                       _src={k: list((F.get(k) or {}).get("src") or []) for k in FIELDS},
                       _conf={k: (F.get(k) or {}).get("conf") for k in FIELDS},
                       _chk={k: [(F.get(k) or {}).get("check"), (F.get(k) or {}).get("other")] for k in FIELDS},
                       _fsrc={k: (F.get(k) or {}).get("sources") for k in FIELDS},
                       _foth={k: (F.get(k) or {}).get("sources_other") for k in FIELDS},
                       _alt={k: (F.get(k) or {}).get("alt") for k in FIELDS},
                       _pids=[r["pass"]], _members=[list(m) for m in (r.get("members") or [])],
                       _percam={ip: {e: v for e, v in d.items()} for ip, d in (r.get("per_cam") or {}).items()},
                       _bobtail=str(bt).lower() in ("yes", "true", "1"), _status=r.get("status"),
                       _lat=(r.get("latency_from_first_seen_s") or {}).get("plate"),
                       _tp=clean("plate", (F.get("trailer_plate") or {}).get("value"), None))
            out.append(row)
        for x in out: x["_yard"] = YARD if any(str(m[0]) in _active_cams() for m in x["_members"]) else "History"   # Laredo switch: yard tag per pass
        out = merge_rows(out)
        for row in out:
            fix_row(row); derive(row)
        self.rows = out; self.by_pid = {}
        for row in out:
            for pid in row["_pids"]: self.by_pid[pid] = row
STORE = Store()

def vtype(row):
    v = str(row.get("vehicle_type") or "").lower()
    if v in ("car", "van", "pickup", "bus"): return {"car": "Car", "van": "Van", "pickup": "Pickup", "bus": "Bus"}[v]
    if row["_bobtail"]: return "Bobtail"
    if row["trailer_number"] or row["trailer_plate"]: return "Truck + trailer"
    if v == "truck": return "Truck"
    return "Unknown"
def level(c):
    if c is None: return "unknown"
    return "high" if c >= 0.85 else ("medium" if c >= 0.6 else "low")
def derive(row):
    row["id"] = row["_pids"][0]; row["type"] = vtype(row)
    cs = [row["_conf"].get(k) for k in SHOW if row.get(k) and row["_conf"].get(k) is not None]
    row["conf"] = min(cs) if cs else None
    lv = level(row["conf"])
    row["needs_review"] = lv in ("low", "unknown") or (not row["plate"] and row["type"] not in ("Truck + trailer",))
    ip = next((i for i in PHOTO_PREF if i in row["_photos"]), None)
    row["_thumb"] = row["_photos"][ip] if ip else None
    row["_search"] = " ".join(n(row.get(k)) for k in SHOW) + " " + str(row.get("company") or "").upper()

def iso(d): return d.isoformat(timespec="seconds") if d else None
def conf_obj(c): return {"value": None if c is None else round(float(c), 2), "level": level(c)}
def row_summary(row):
    return {"id": row["id"], "time": iso(row["_dt"]), "yard": row.get("_yard", YARD), "lane": LANES[row["lane"]]["name"], "lane_id": row["lane"],
            "direction": LANES[row["lane"]]["direction"], "type": row["type"],
            "truck_plate": row["plate"], "truck_plate_2": row.get("_p2") or None, "truck_plate_region": row.get("_p1r"), "truck_plate_2_region": row.get("_p2r"),
            "trailer_plate": row["trailer_plate"], "truck_unit": row["unit_number"],
            "trailer_unit": row["trailer_number"], "company": row["company"], "usdot_mc": row["dot_number"],
            "confidence": conf_obj(row["conf"]), "needs_review": row["needs_review"],
            "thumbnail": ("/media/event/%s?w=160" % row["_thumb"]) if row["_thumb"] else None,
            "cameras": len(row["_photos"]), "final": row["_status"] == "final"}

def filtered(qs):
    rows, _ = STORE.get()
    g = lambda k: (qs.get(k) or [""])[0].strip()
    yard = g("yard") or YARD   # default yard = UI_YARD; "all" shows every yard
    q = n(g("q")); qraw = g("q").upper(); lane = g("lane").lower(); direction = g("direction").lower(); typ = g("type"); review = g("review") in ("1", "true", "yes")
    d0 = g("from"); d1 = g("to")
    try: d0 = dt.date.fromisoformat(d0) if d0 else None
    except ValueError: d0 = None
    try: d1 = dt.date.fromisoformat(d1) if d1 else None
    except ValueError: d1 = None
    types = [t for t in typ.split(",") if t]
    out = []
    for r in rows:
        if yard.lower() != "all" and r.get("_yard", YARD).lower() != yard.lower(): continue
        d = r["_dt"].date()
        if d0 and d < d0: continue
        if d1 and d > d1: continue
        if lane and r["lane"] != lane: continue
        if direction and LANES[r["lane"]]["direction"].lower() != direction: continue
        if types:
            grp = {"Car": "Car", "Van": "Van", "Pickup": "Pickup", "Bus": "Bus"}.get(r["type"], r["type"])
            if grp not in types and not ("Trucks" in types and r["type"] in ("Bobtail", "Truck + trailer", "Truck")) and not ("Cars & vans" in types and r["type"] in ("Car", "Van", "Pickup")): continue
        if review and not r["needs_review"]: continue
        if q and q not in r["_search"] and qraw not in r["_search"]: continue
        out.append(r)
    return out

# ---------------------------------------------------------------- detail
def src_json(ip, eid):
    try: return json.load(open(os.path.join(MC, "cams", ip, "sources", eid + ".json"))).get("fields", {})
    except Exception: return {}
def field_sources(row, k):
    srcs = list(row["_fsrc"].get(k) or [])
    if srcs or not row.get(k): return srcs
    want = n(row[k])
    for m in row["_members"]:
        if len(m) < 2 or m[0] not in NAMES: continue
        sj = src_json(m[0], m[1])
        keys = ["plate"] if k in ("plate", "trailer_plate") else [k] + (["trailer_number"] if k == "unit_number" else []) + (["unit_number"] if k == "trailer_number" else [])
        for kk in keys:
            v = sj.get(kk)
            if not v or not v.get("file"): continue
            sv = n(v.get("value"))
            ok = (re.sub(r"\D", "", str(v.get("value"))) == re.sub(r"\D", "", row[k])) if k == "dot_number" else (bool(sv) and lev(sv, want) <= 1)
            if ok:
                srcs.append({"camera": m[0], "eid": m[1], "url": "%s/%s" % (m[0], v["file"]), "t": v.get("t"), "box": v.get("box"), "kind": v.get("kind"), "value": v.get("value")}); break
    return srcs
def other_text(row):
    seen = set(n(row.get(k)) for k in SHOW if row.get(k)); out = []
    def add(val, where, field):
        k = n(val)
        if not k or k in seen or len(k) < 3: return
        seen.add(k); out.append({"text": str(val), "where": where, "field": FLAB.get(field, field)})
    for k in SHOW:
        chk, oth = row["_chk"].get(k) or [None, None]
        if oth: add(oth if isinstance(oth, str) else json.dumps(oth), "Second reading", k)
        alt = row["_alt"].get(k)
        if isinstance(alt, (str, int)): add(alt, "Second reading", k)
        elif isinstance(alt, list):
            for a in alt[:3]: add(a if isinstance(a, str) else (a.get("value") if isinstance(a, dict) else str(a)), "Second reading", k)
        for s in row["_foth"].get(k) or []:
            if isinstance(s, dict): add(s.get("value"), NAMES.get(s.get("camera"), "Camera"), k)
    for ip, evs in row["_percam"].items():
        for eid, d in evs.items():
            for k, v in d.items():
                if k.startswith("_") or k in ("vehicle_type", "bobtail") or not isinstance(v, (str, int)): continue
                add(v, NAMES.get(ip, ip), k)
    return out
def clips_for(row):
    out = []; seen = set()
    for pid in row["_pids"]:
        try: cj = json.load(open(os.path.join(MC, "clips", pid, "clip.json")))
        except Exception: continue
        for c in cj.get("fields", []):
            ip = c.get("camera"); fn = c.get("file") or ""
            if ip not in NAMES or not re.fullmatch(r"[\w.\-]+\.mp4", fn): continue
            if (ip, c.get("field")) in seen or not os.path.isfile(os.path.join(MC, "clips", pid, fn)): continue
            seen.add((ip, c.get("field")))
            out.append({"id": "%s/%s" % (pid, fn[:-4]), "camera": NAMES[ip], "camera_ip": ip, "field": FLAB.get(c.get("field"), c.get("field")),
                        "value": c.get("value"), "confidence": conf_obj(c.get("conf")),
                        "url": "/media/clip/%s/%s" % (pid, fn), "poster": "/media/poster/%s/%s" % (pid, fn[:-4]),
                        "detections": "/api/clips/%s/%s/detections" % (pid, fn[:-4]),
                        "start": c.get("start"), "end": c.get("end"), "frames": c.get("frames"), "fps": c.get("fps"),
                        "read_at": c.get("t"), "box": c.get("box"), "length_s": round((c.get("frames") or 0) / (c.get("fps") or 1), 1),
                        "_o": PHOTO_PREF.index(ip) if ip in PHOTO_PREF else 99})
        if not cj.get("fields"):
            for c in cj.get("clips", []):
                ip = c.get("camera")
                if ip in NAMES and ip not in seen and os.path.isfile(os.path.join(MC, "clips", pid, ip + ".mp4")):
                    seen.add(ip)
                    out.append({"id": "%s/%s" % (pid, ip), "camera": NAMES[ip], "camera_ip": ip, "field": "Vehicle", "value": None, "confidence": conf_obj(None),
                                "url": "/media/clip/%s/%s.mp4" % (pid, ip), "poster": "/media/poster/%s/%s" % (pid, ip), "detections": "/api/clips/%s/%s/detections" % (pid, ip),
                                "start": c.get("start"), "end": c.get("end"), "frames": c.get("frames"), "fps": c.get("fps"), "read_at": None, "box": None,
                                "length_s": None, "_o": PHOTO_PREF.index(ip) if ip in PHOTO_PREF else 99})
    out.sort(key=lambda x: x["_o"])
    for x in out: x.pop("_o")
    return out
def detail(row):
    d = row_summary(row)
    d["fields"] = []
    for k in FIELDS:
        v = row.get(k)
        if k == "vehicle_type": v = row["type"]
        srcs = field_sources(row, k) if k != "vehicle_type" else []
        d["fields"].append({"key": k, "label": FLAB[k], "value": v or None, "confidence": conf_obj(row["_conf"].get(k) if row.get(k) else None),
                            "cameras": [NAMES.get(ip, ip) for ip in (row["_src"].get(k) or []) if ip in NAMES],
                            "copy": k in ("plate", "trailer_plate", "unit_number", "trailer_number"),
                            "pictures": [{"url": "/media/source/%s" % s["url"], "camera": NAMES.get(s.get("camera"), s.get("camera")), "box": s.get("box"), "value": s.get("value")}
                                         for s in srcs if isinstance(s, dict) and s.get("url") and re.fullmatch(IP_RE + r"/[\w\-]+\.jpg", s["url"])]})
    if row.get("_p2"):       # v9: second cab plate (US + Mexico)
        d["fields"].insert(1, {"key": "plate_2", "label": "Second truck plate" + (" (%s)" % row["_p2r"] if row.get("_p2r") else ""), "value": row["_p2"],
                               "confidence": conf_obj(0.8), "cameras": [], "copy": True, "pictures": []})
        if row.get("_p1r"): d["fields"][0]["label"] = "%s (%s)" % (d["fields"][0]["label"], row["_p1r"])
    pics = []; unused = []
    for f in d["fields"]:
        for p in f["pictures"]:
            if f["value"]:
                pics.append({"url": p["url"], "thumb": p["url"] + "?w=200", "title": "%s: %s" % (f["label"], p.get("value") or f["value"]), "camera": p["camera"], "box": p["box"], "kind": "read"})
            else:
                unused.append({"url": p["url"], "thumb": p["url"] + "?w=200", "title": "Not used (%s): %s" % (f["label"].lower(), p.get("value") or ""), "camera": p["camera"], "box": p["box"], "kind": "read"})
        if not f["value"]: f["pictures"] = []
    for ip in sorted(row["_photos"], key=lambda i: PHOTO_PREF.index(i) if i in PHOTO_PREF else 99):
        ph = row["_photos"][ip]
        pics.append({"url": "/media/event/%s?w=1600" % ph, "thumb": "/media/event/%s?w=200" % ph, "title": NAMES[ip], "camera": NAMES[ip], "box": None, "kind": "camera"})
    d["pictures"] = pics + unused; d["other_text"] = other_text(row)
    seen_o = {n(o["text"]) for o in d["other_text"]}
    for u in unused:
        val = u["title"].split(": ", 1)[-1]
        if val and n(val) not in seen_o: seen_o.add(n(val)); d["other_text"].append({"text": val, "where": "%s, low confidence - not used" % u["camera"], "field": u["title"].split("(")[1].split(")")[0].capitalize()})
    try: d["clips"] = clips_for(row)
    except Exception: log.exception("clips_for %s", row.get("id")); d["clips"] = []
    d["passes"] = row["_pids"]; d["zip"] = "/api/captures/%s/zip" % row["id"]
    return d

# ---------------------------------------------------------------- per-frame boxes for clips (from the workers' ring_boxes.jsonl, read-only)
def read_ring_boxes(ip, t0, t1, tail=6_000_000):
    p = os.path.join(MC, "cams", ip, "ring_boxes.jsonl"); out = []; first = None
    try:
        sz = os.path.getsize(p)
        with open(p, "rb") as f:
            f.seek(max(0, sz - tail)); data = f.read()
        lines = data.split(b"\n")[1:] if sz > tail else data.split(b"\n")
        for l in lines:
            try: r = json.loads(l)
            except Exception: continue
            t = r.get("t")
            if t is None: continue
            if first is None: first = t
            if t0 <= t <= t1: out.append(r)
    except Exception: pass
    return out, first
def clip_meta(pid, name):
    try: cj = json.load(open(os.path.join(MC, "clips", pid, "clip.json")))
    except Exception: return None
    for c in cj.get("fields", []):
        if (c.get("file") or "")[:-4] == name: return c
    for c in cj.get("clips", []):
        if c.get("camera") == name: return c
    return None
def detections(pid, name, save=True):
    if not re.fullmatch(r"[\w\-]+", pid) or not re.fullmatch(r"[\w.\-]+", name) or ".." in name: return None
    cp = os.path.join(DETS, "%s__%s.json" % (pid, name))
    if os.path.isfile(cp):
        try: return json.load(open(cp))
        except Exception: pass
    c = clip_meta(pid, name)
    if not c or c.get("start") is None or c.get("end") is None: return {"frames": [], "source": "none", "note": "No timing for this clip."}
    ip = c.get("camera") or name.split("__")[0]; t0, t1 = float(c["start"]), float(c["end"])
    # clipper writes frame k (time t0 + k*span/(n-1)) at video time k/fps
    scale = 1.0; n_ = c.get("frames") or 0
    if n_ > 1 and c.get("fps") and t1 > t0: scale = ((n_ - 1) / (t1 - t0)) / float(c["fps"])
    exact = c.get("from") == "ring"  # "saved" frames have estimated times, so only the read box is drawn for them
    recs, first = read_ring_boxes(ip, t0 - 0.5, t1 + 0.5) if exact else ([], None)
    frames = []
    for r in recs:
        bx = []
        for b in r.get("boxes") or []:
            if not b.get("box"): continue
            bx.append({"box": b["box"], "label": b.get("label") or "", "kind": "Plate" if b.get("plate") else "Vehicle"})
        frames.append({"t": round((r["t"] - t0) * scale, 3), "boxes": bx})
    if c.get("t") is not None and c.get("box"):
        lab = "%s: %s" % (FLAB.get(c.get("field"), "Read"), c.get("value") or "")
        tt = (float(c["t"]) - t0) * scale; step = 1.0 / float(c.get("fps") or 2)
        k = -1.0
        while k <= 1.0001:
            frames.append({"t": round(tt + k, 3), "boxes": [{"box": c["box"], "label": lab, "kind": "Read"}], "read": True}); k += min(step, 0.25)
    frames.sort(key=lambda f: f["t"])
    complete = (first is not None and first <= t0) or not exact
    res = {"clip": "%s/%s" % (pid, name), "camera": NAMES.get(ip, ip), "start": t0, "end": t1, "scale": round(scale, 4),
           "source": "camera boxes" if recs else ("read box only" if frames else "none"), "complete": complete, "frames": frames}
    if save and complete and time.time() - t1 > 30:
        try:
            with open(cp + ".tmp", "w") as f: json.dump(res, f)
            os.replace(cp + ".tmp", cp)
        except Exception: pass
    return res
def det_saver():
    """Every 2 min, save per-frame boxes for new clips while the workers' ring_boxes.jsonl still covers them."""
    while True:
        try:
            cut = time.time() - 3 * 3600
            for d in os.scandir(os.path.join(MC, "clips")):
                if not d.is_dir() or d.stat().st_mtime < cut: continue
                try: cj = json.load(open(os.path.join(d.path, "clip.json")))
                except Exception: continue
                for c in cj.get("fields", []):
                    nm = (c.get("file") or "")[:-4]
                    if nm and not os.path.isfile(os.path.join(DETS, "%s__%s.json" % (d.name, nm))):
                        detections(d.name, nm); time.sleep(0.2)
        except Exception as e: log.warning("det_saver: %s", e)
        time.sleep(120)

# ---------------------------------------------------------------- pictures
def resized(src, w, cache_dir, key):
    if not os.path.isfile(src): return None
    if not w: return src
    dst = os.path.join(cache_dir, "%d_%s" % (w, key))
    if not os.path.isfile(dst) or os.path.getmtime(dst) < os.path.getmtime(src):
        flag = cv2.IMREAD_REDUCED_COLOR_2 if w <= 700 else cv2.IMREAD_COLOR
        img = cv2.imread(src, flag)
        if img is None: return None
        h0, w0 = img.shape[:2]
        if w0 > w: img = cv2.resize(img, (w, max(1, int(h0 * w / w0))), interpolation=cv2.INTER_AREA)
        cv2.imwrite(dst + ".tmp.jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 82]); os.replace(dst + ".tmp.jpg", dst)
    return dst
def poster(pid, name):
    fp = os.path.join(MC, "clips", pid, name + ".mp4")
    if not os.path.isfile(fp): return None
    dst = os.path.join(POSTERS, "%s__%s.jpg" % (pid, name))
    if not os.path.isfile(dst):
        cap = cv2.VideoCapture(fp); nfr = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if nfr > 2: cap.set(cv2.CAP_PROP_POS_FRAMES, nfr // 3)
        ok, img = cap.read(); cap.release()
        if not ok or img is None: return None
        h0, w0 = img.shape[:2]; img = cv2.resize(img, (320, max(1, int(h0 * 320 / w0))), interpolation=cv2.INTER_AREA)
        cv2.imwrite(dst, img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return dst
LIVE_CACHE = {}; LIVE_LOCK = threading.Lock()
def newest_ring(ip):
    d = os.path.join(MC, "cams", ip, "ring"); best = None
    try:
        for e in os.scandir(d):
            if e.name.endswith(".jpg"):
                m = e.stat().st_mtime
                if best is None or m > best[0]: best = (m, e.path)
    except Exception: pass
    return best
def live_snapshot(ip):
    with LIVE_LOCK:
        c = LIVE_CACHE.get(ip)
        if c and time.time() - c[0] < 1.5: return c[1], c[2]
        nb = newest_ring(ip)
        if not nb: return None, None
        img = cv2.imread(nb[1], cv2.IMREAD_REDUCED_COLOR_2)
        if img is None: return (c[1], c[2]) if c else (None, None)
        h0, w0 = img.shape[:2]
        if w0 > 960: img = cv2.resize(img, (960, int(h0 * 960 / w0)), interpolation=cv2.INTER_AREA)
        ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 72])
        LIVE_CACHE[ip] = (time.time(), j.tobytes(), nb[0]); return j.tobytes(), nb[0]
def last_ring_boxes(ip):
    p = os.path.join(MC, "cams", ip, "ring_boxes.jsonl")
    try:
        sz = os.path.getsize(p)
        with open(p, "rb") as f:
            f.seek(max(0, sz - 4096)); ls = f.read().split(b"\n")
        for l in reversed(ls):
            try: r = json.loads(l)
            except Exception: continue
            if time.time() - r.get("t", 0) < 4:
                return [{"box": b["box"], "label": b.get("label") or "", "kind": "Plate" if b.get("plate") else "Vehicle"} for b in r.get("boxes") or [] if b.get("box")]
            return []
    except Exception: pass
    return []

# ---------------------------------------------------------------- health and system
def cam_health(ip):
    d = os.path.join(MC, "cams", ip); res = {"ip": ip, "name": NAMES[ip], "short": CAMS[ip][1], "online": False, "fps": None, "fps_low": None, "stats": {}}
    try:
        s = json.load(open(os.path.join(d, "status.json"))); sp = os.path.join(d, "stream_stats.json"); ss = json.load(open(sp))
        res["online"] = s.get("state") == "up" and time.time() - os.path.getmtime(sp) < 120 and (ss.get("hi_fps") or 0) >= 2
        res["fps"] = ss.get("hi_fps"); res["fps_low"] = ss.get("low_fps"); res["stats"] = ss
        res["resolution"] = s.get("hi"); res["model"] = s.get("model"); res["gpu"] = s.get("gpu")
    except Exception: pass
    nb = newest_ring(ip)
    res["last_frame_age_s"] = round(time.time() - nb[0], 1) if nb else None
    if nb and time.time() - nb[0] > 60: res["online"] = False
    try: res["waiting"] = len(os.listdir(os.path.join(d, "queue")))
    except Exception: res["waiting"] = None
    return res
SYS_CACHE = {}
def cached(key, ttl, fn):
    c = SYS_CACHE.get(key)
    if c and time.time() - c[0] < ttl: return c[1]
    v = fn(); SYS_CACHE[key] = (time.time(), v); return v
def gpu_info():
    try:
        o = subprocess.run(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=5, creationflags=0x08000000).stdout
        out = []
        for l in o.strip().splitlines():
            p = [x.strip() for x in l.split(",")]
            out.append({"name": p[0], "load_pct": float(p[1]), "mem_used_mb": float(p[2]), "mem_total_mb": float(p[3]), "temp_c": float(p[4])})
        return out
    except Exception: return []
def clip_storage():
    total = 0; oldest = None; count = 0
    try:
        for d in os.scandir(os.path.join(MC, "clips")):
            if not d.is_dir(): continue
            count += 1
            if oldest is None or d.name < oldest: oldest = d.name
            for f in os.scandir(d.path):
                try: total += f.stat().st_size
                except Exception: pass
    except Exception: pass
    od = None
    if oldest:
        try: od = iso(dt.datetime.strptime(oldest[:15], "%Y%m%d-%H%M%S").replace(tzinfo=TZ_S).astimezone(TZ_E))
        except Exception: od = None
    return {"bytes": total, "passes_with_clips": count, "oldest": od}
def models():
    """Models named in recog.py / stream_mc.py settings, plus model files in the usual folders (no deep disk scan)."""
    used = []
    for fn in ("recog.py", "stream_mc.py"):
        fp = next((x for x in (os.path.join(MC, fn), os.path.join(os.path.dirname(MC), "code", fn)) if os.path.isfile(x)), None)
        try: txt = open(fp, encoding="utf-8", errors="replace").read()
        except Exception: continue
        for m in re.finditer(r'"(\w*(?:model|detector|models)\w*)"\s*:\s*("[^"\n]*"|\[[^\]\n]*\])', txt):
            item = {"setting": m.group(1), "value": m.group(2).strip('"'), "file": fn}
            if item not in used: used.append(item)
        for m in re.finditer(r'[\w\\/.\-]*(?:idreg|vtype)[\w.\-]*\.(?:pt|onnx)', txt):
            item = {"setting": "model file", "value": m.group(0), "file": fn}
            if item not in used: used.append(item)
    files = []
    for pat in (os.path.join(os.path.dirname(UI), "models", "*.*"), os.path.join(os.path.dirname(UI), "models", "*", "*.*"), os.path.join(os.path.dirname(UI), "models", "*", "*", "*.*")):
        for p in glob.glob(pat):
            if not p.lower().endswith((".pt", ".onnx")): continue
            try: files.append({"file": os.path.basename(p), "folder": os.path.dirname(p), "date": iso(dt.datetime.fromtimestamp(os.path.getmtime(p), TZ_E)), "mb": round(os.path.getsize(p) / 1e6, 1)})
            except Exception: pass
    files.sort(key=lambda x: x["date"] or "", reverse=True)
    libs = {}
    try:
        from importlib import metadata
        for lib in ("ultralytics", "fast-plate-ocr", "open-image-models", "rapidocr", "rapidocr-onnxruntime", "onnxruntime-gpu", "onnxruntime", "torch", "opencv-python"):
            try: libs[lib] = metadata.version(lib)
            except Exception: pass
    except Exception: pass
    return {"in_use": used[:30], "files": files[:40], "libraries": libs}
def services():
    out = []
    if psutil and hasattr(psutil, "win_service_iter"):
        for s in psutil.win_service_iter():
            try:
                if s.name().startswith("camocr"):
                    d = s.as_dict(); out.append({"name": d["name"], "status": d["status"], "start": d["start_type"]})
            except Exception: pass
    return sorted(out, key=lambda x: x["name"])
def delays():
    rows, _ = STORE.get(); cut = time.time() - 3600; vals = {"entry": [], "exit": []}
    for r in rows:
        if r["_dt"].timestamp() < cut: break
        if r["_lat"] is not None: vals[r["lane"]].append(r["_lat"])
    med = lambda v: round(sorted(v)[len(v) // 2], 1) if v else None
    return {k: {"plate_median_s": med(v), "passes": len(v)} for k, v in vals.items()}
def system():
    cams = [cam_health(ip) for ip in CAMS if ip in _active_cams()]   # live NLD cameras only
    for c in cams:
        ss = c.pop("stats") or {}
        c["lane"] = LANES[CAMS[c["ip"]][0]]["name"]
        c["processing_ms"] = {k: v.get("median_ms") for k, v in ss.items() if isinstance(v, dict) and "median_ms" in v}
        c["dropped_frames"] = ss.get("dropped") or ss.get("dropped_frames")
    res = {"cameras": cams, "gpu": cached("gpu", 10, gpu_info), "storage": cached("clips", 300, clip_storage),
           "models": cached("models", 3600, models), "services": cached("svc", 30, services), "delay": cached("delay", 30, delays),
           "retention": {"clips_days": RET_CLIPS, "pictures_days": RET_PICS, "note": "Read-only. Clean-up is done by the recognition service (clipper keeps 7 days). Changing it needs approval."},
           "app": {"port": PORT, "login_required": LOGIN_REQUIRED, "data": MC}}
    if psutil:
        res["cpu_pct"] = psutil.cpu_percent(interval=None); vm = psutil.virtual_memory(); res["ram"] = {"used_gb": round(vm.used / 1e9, 1), "total_gb": round(vm.total / 1e9, 1), "pct": vm.percent}
        try: du = psutil.disk_usage(MC[:3]); res["disk"] = {"free_gb": round(du.free / 1e9, 1), "total_gb": round(du.total / 1e9, 1), "pct": du.percent}
        except Exception: pass
        try: res["ui_process"] = {"cpu_pct": PROC.cpu_percent(interval=None), "ram_mb": round(PROC.memory_info().rss / 1e6)}
        except Exception: pass
    return res
PROC = psutil.Process() if psutil else None
def lane_info(lane):
    rows, _ = STORE.get(); L = LANES[lane]
    cams = [cam_health(ip) for ip in CAMS if CAMS[ip][0] == lane and str(ip) in _active_cams()]   # live NLD cameras only
    for c in cams: c.pop("stats", None)
    today = dt.datetime.now(TZ_E).date(); lr = [r for r in rows if r["lane"] == lane and r.get("_yard") == YARD]
    on = sum(1 for c in cams if c["online"])
    return {"id": lane, "name": L["name"], "direction": L["direction"], "yard": YARD,
            "status": "Online" if on == len(cams) else ("Offline" if on == 0 else "Partly online"),
            "cameras": [dict(c, snapshot="/media/live/%s.jpg" % c["ip"]) for c in cams],
            "main_camera": L["main"], "today_count": sum(1 for r in lr if r["_dt"].date() == today),
            "last_vehicle": row_summary(lr[0]) if lr else None}

# ---------------------------------------------------------------- CSV / zip
CSV_COLS = [("time", "Time (ET)"), ("lane", "Lane"), ("direction", "Direction"), ("type", "Type"), ("truck_plate", "Truck plate"), ("truck_unit", "Truck unit #"),
            ("trailer_plate", "Trailer plate"), ("trailer_unit", "Trailer unit #"), ("company", "Company"), ("usdot_mc", "USDOT / MC"), ("confidence", "Confidence"), ("needs_review", "Needs review"), ("id", "Capture ID")]
def to_csv(rows):
    s = io.StringIO(); w = csv.writer(s); w.writerow([h for _, h in CSV_COLS])
    for r in rows:
        d = row_summary(r); d["confidence"] = "" if d["confidence"]["value"] is None else "%d%%" % round(d["confidence"]["value"] * 100)
        d["time"] = r["_dt"].strftime("%Y-%m-%d %I:%M:%S %p"); d["needs_review"] = "yes" if d["needs_review"] else ""
        w.writerow([d.get(k, "") for k, _ in CSV_COLS])
    return s.getvalue().encode("utf-8-sig")
def make_zip(row):
    d = detail(row); b = io.BytesIO(); n_ = 0
    with zipfile.ZipFile(b, "w", zipfile.ZIP_STORED) as z:
        z.writestr("capture.json", json.dumps(d, indent=1))
        for p in d["pictures"]:
            fp = media_path(p["url"].split("?")[0])
            if fp and os.path.isfile(fp): n_ += 1; z.write(fp, "pictures/%02d_%s_%s" % (n_, re.sub(r"\W+", "_", p["title"])[:40], os.path.basename(fp)))
        for c in d["clips"]:
            fp = media_path(c["url"])
            if fp and os.path.isfile(fp): z.write(fp, "clips/%s" % os.path.basename(fp).replace("__", "_"))
    return b.getvalue()
def media_path(url):
    m = re.fullmatch(r"/media/event/(%s)/([\w\-]+\.jpg)" % IP_RE, url)
    if m and m.group(1) in NAMES:
        fp = os.path.join(MC, "cams", m.group(1), "events", m.group(2))
        return fp if os.path.isfile(fp) else fp.replace("_annotated.jpg", ".jpg")
    m = re.fullmatch(r"/media/source/(%s)/([\w\-]+\.jpg)" % IP_RE, url)
    if m and m.group(1) in NAMES: return os.path.join(MC, "cams", m.group(1), "sources", m.group(2))
    m = re.fullmatch(r"/media/clip/([\w\-]+)/([\w.\-]+\.mp4)", url)
    if m and ".." not in m.group(2) and m.group(2).split("__")[0].replace(".mp4", "") in NAMES: return os.path.join(MC, "clips", m.group(1), m.group(2))
    return None

# ---------------------------------------------------------------- auth
def sign(user, exp): return hmac.new(SECRET, ("%s|%d" % (user, exp)).encode(), hashlib.sha256).hexdigest()
def trusted(ip):
    try: a = ipaddress.ip_address(ip); return any(a in net for net in TRUSTED)
    except ValueError: return False
LOGIN_HTML = """<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>Sign in - Gate Recognition</title>
<link rel=stylesheet href=/static/fonts.css><link rel=stylesheet href=/static/theme.css><link rel=stylesheet href=/static/app.css></head>
<body class=login-page><main class="ops-card login-card"><div class=ops-card__body><div class=brand><span class=brand__mark aria-hidden=true>C</span><span class="brand__name ops-display">Gate Recognition</span></div>
<h1 class=ops-display>Sign in to Gate Recognition</h1>%s<form method=post action=/login><label for=u>Username</label><input class=ops-control id=u name=u autocomplete=username required>
<label for=p>Password</label><input class=ops-control id=p name=p type=password autocomplete=current-password required><button class="ops-button ops-button--primary" type=submit>Sign in</button></form></div></main></body></html>"""

# ---------------------------------------------------------------- HTTP
CT = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".woff2": "font/woff2", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json"}
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *a): pass
    def send(self, code, body, ct="application/json", extra=None):
        if isinstance(body, str): body = body.encode()
        self.send_response(code); self.send_header("Content-Type", ct); self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(body)
    def js(self, obj, code=200, cache="no-store"): self.send(code, json.dumps(obj, default=str), "application/json", {"Cache-Control": cache})
    def file(self, fp, ct, cache="max-age=86400"):
        try:
            size = os.path.getsize(fp); rng = self.headers.get("Range")
            with open(fp, "rb") as f:
                if rng and (m := re.match(r"bytes=(\d*)-(\d*)", rng)):
                    a0 = int(m.group(1)) if m.group(1) else max(0, size - int(m.group(2) or 0)); b0 = int(m.group(2)) if m.group(1) and m.group(2) else size - 1
                    b0 = min(b0, size - 1); f.seek(a0); chunk = f.read(b0 - a0 + 1)
                    self.send_response(206); self.send_header("Content-Type", ct); self.send_header("Accept-Ranges", "bytes"); self.send_header("Cache-Control", cache)
                    self.send_header("Content-Range", "bytes %d-%d/%d" % (a0, b0, size)); self.send_header("Content-Length", str(len(chunk))); self.end_headers()
                    if self.command != "HEAD": self.wfile.write(chunk)
                    return
                data = f.read()
            self.send(200, data, ct, {"Accept-Ranges": "bytes", "Cache-Control": cache})
        except FileNotFoundError: self.send(404, b'{"error":"not found"}')
    def authed(self):
        if not LOGIN_REQUIRED or trusted(self.client_address[0]): return True
        ck = self.headers.get("Cookie") or ""
        m = re.search(r"gr_session=([^;]+)", ck)
        if not m: return False
        try:
            user, exp, sig = urllib.parse.unquote(m.group(1)).split("|")
            return int(exp) > time.time() and hmac.compare_digest(sig, sign(user, int(exp)))
        except Exception: return False
    def do_HEAD(self): self.do_GET()
    def do_POST(self):
        if not allowed(self.client_address[0]): return self.send(403, b"Company network only", "text/plain")
        if self.path.split("?")[0] != "/login": return self.send(404, b'{"error":"not found"}')
        ln = min(int(self.headers.get("Content-Length") or 0), 4096); form = urllib.parse.parse_qs(self.rfile.read(ln).decode(errors="replace"))
        u = (form.get("u") or [""])[0]; p = (form.get("p") or [""])[0]
        if UI_USER and UI_PASS and hmac.compare_digest(u, UI_USER) and hmac.compare_digest(p, UI_PASS):
            exp = int(time.time()) + 12 * 3600; tok = urllib.parse.quote("%s|%d|%s" % (u, exp, sign(u, exp)))
            log.info("sign-in ok from %s", self.client_address[0])
            return self.send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": "gr_session=%s; HttpOnly; SameSite=Lax; Path=/; Max-Age=43200" % tok})
        log.info("sign-in failed from %s", self.client_address[0])
        self.send(401, LOGIN_HTML % '<p class=form-error role=alert>That username and password did not match. Try again.</p>', "text/html; charset=utf-8")
    def do_GET(self):
        try: self.route()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError): pass
        except Exception as e:
            log.exception("GET %s", self.path.split("?")[0])
            try: self.js({"error": "Something went wrong on the server. Try again."}, 500)
            except Exception: pass
    def route(self):
        if not allowed(self.client_address[0]):  # company network only (Windows Firewall is off on this server)
            return self.send(403, b"Company network only", "text/plain")
        path, _, query = self.path.partition("?"); qs = urllib.parse.parse_qs(query)
        if path.startswith("/static/"):
            fp = os.path.normpath(os.path.join(STATIC, path[8:]))
            if fp.startswith(STATIC) and os.path.isfile(fp): return self.file(fp, CT.get(os.path.splitext(fp)[1], "application/octet-stream"), "max-age=604800" if fp.endswith(".woff2") else "no-cache")
            return self.send(404, b"not found", "text/plain")
        if path == "/login": return self.send(200, LOGIN_HTML % "", "text/html; charset=utf-8")
        if path == "/logout": return self.send(303, b"", "text/plain", {"Location": "/login", "Set-Cookie": "gr_session=; Path=/; Max-Age=0"})
        if not self.authed():
            if path.startswith("/api/") or path.startswith("/media/"): return self.js({"error": "Sign in first."}, 401)
            return self.send(303, b"", "text/plain", {"Location": "/login"})
        if path in ("/", "/index.html"): return self.file(os.path.join(STATIC, "index.html"), CT[".html"], "no-cache")
        if path == "/favicon.ico": return self.file(os.path.join(STATIC, "favicon.svg"), CT[".svg"])
        # ---- API
        if path == "/api/captures" or path == "/api/captures.csv":
            rows = filtered(qs)
            if path.endswith(".csv"):
                return self.send(200, to_csv(rows), "text/csv; charset=utf-8", {"Content-Disposition": 'attachment; filename="gate-captures-%s.csv"' % dt.datetime.now(TZ_E).strftime("%Y%m%d-%H%M")})
            try: off = max(0, int((qs.get("offset") or ["0"])[0])); lim = min(200, max(1, int((qs.get("limit") or ["50"])[0])))
            except ValueError: off, lim = 0, 50
            return self.js({"total": len(rows), "offset": off, "limit": lim, "items": [row_summary(r) for r in rows[off:off + lim]],
                            "updated": iso(STORE.updated), "now": iso(dt.datetime.now(TZ_E)), "yard": YARD})
        m = re.fullmatch(r"/api/captures/([\w\-]+)(/zip)?", path)
        if m:
            _, by = STORE.get(); row = by.get(m.group(1))
            if not row: return self.js({"error": "We could not find that vehicle."}, 404)
            if m.group(2):
                return self.send(200, make_zip(row), "application/zip", {"Content-Disposition": 'attachment; filename="vehicle-%s-%s.zip"' % (re.sub(r"\W", "", row["plate"] or row["unit_number"] or "unknown"), row["id"])})
            return self.js(detail(row))
        m = re.fullmatch(r"/api/clips/([\w\-]+)", path)
        if m:
            _, by = STORE.get(); row = by.get(m.group(1))
            if not row: return self.js({"error": "We could not find that vehicle."}, 404)
            return self.js({"id": row["id"], "clips": clips_for(row)})
        m = re.fullmatch(r"/api/clips/([\w\-]+)/([\w.\-]+)/detections", path)
        if m:
            d = detections(m.group(1), m.group(2))
            return self.js(d if d is not None else {"error": "not found"}, 200 if d is not None else 404)
        m = re.fullmatch(r"/api/live(?:/(entry|exit))?", path)
        if m:
            if m.group(1): return self.js(dict(lane_info(m.group(1)), boxes=last_ring_boxes(LANES[m.group(1)]["main"]), now=iso(dt.datetime.now(TZ_E))))
            return self.js({"yard": YARD, "lanes": [lane_info(l) for l in LANES], "now": iso(dt.datetime.now(TZ_E))})
        if path == "/api/yards":
            ls = [lane_info(l) for l in LANES]
            for l in ls: l.pop("cameras", None)
            return self.js({"yards": [{"name": YARD, "lanes": ls, "status": "Online" if all(l["status"] == "Online" for l in ls) else "Needs attention",
                                       "today_count": sum(l["today_count"] for l in ls)}], "now": iso(dt.datetime.now(TZ_E))})
        if path == "/api/system": return self.js(dict(system(), now=iso(dt.datetime.now(TZ_E))))
        if path == "/api/health": return self.js({"ok": True, "now": iso(dt.datetime.now(TZ_E))})
        # ---- media
        m = re.fullmatch(r"/media/live/(%s)\.jpg" % IP_RE, path)
        if m and m.group(1) in NAMES:
            b, t = live_snapshot(m.group(1))
            if b is None: return self.send(404, b"no picture", "text/plain")
            return self.send(200, b, "image/jpeg", {"Cache-Control": "no-store", "X-Frame-Time": str(t)})
        m = re.fullmatch(r"/media/poster/([\w\-]+)/([\w.\-]+)", path)
        if m and ".." not in m.group(2):
            fp = poster(m.group(1), m.group(2))
            return self.file(fp, "image/jpeg") if fp else self.send(404, b"no poster", "text/plain")
        if path.startswith("/media/"):
            fp = media_path(path)
            if fp:
                if fp.endswith(".mp4"): return self.file(fp, "video/mp4", "max-age=3600")
                try: w = min(2400, int((qs.get("w") or ["0"])[0] or 0))
                except ValueError: w = 0
                kind = "src" if "/source/" in path else "ev"
                rp = resized(fp, w, THUMBS, "%s_%s_%s" % (kind, path.split("/")[3], os.path.basename(fp))) if w else (fp if os.path.isfile(fp) else None)
                if rp: return self.file(rp, "image/jpeg")
            return self.send(404, b"not found", "text/plain")
        self.send(404, b"not found", "text/plain")

def thumb_cleanup():
    while True:
        try:
            cut = time.time() - 3 * 86400
            for d in (THUMBS, POSTERS):
                for e in os.scandir(d):
                    if e.stat().st_mtime < cut: os.remove(e.path)  # only our own resized copies
        except Exception: pass
        time.sleep(3600)

if __name__ == "__main__":
    if psutil:
        try: PROC.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)  # never compete with the recognition workers
        except Exception: pass
    STORE.get()
    if psutil: psutil.cpu_percent(interval=None); PROC.cpu_percent(interval=None)
    threading.Thread(target=det_saver, daemon=True).start()
    threading.Thread(target=thumb_cleanup, daemon=True).start()
    log.info("Gate Recognition UI on %s:%d, data %s, login required: %s", BIND, PORT, MC, LOGIN_REQUIRED)
    class Srv(ThreadingHTTPServer):
        daemon_threads = True
        def handle_error(self, request, client_address):
            e = sys.exc_info()[1]
            if not isinstance(e, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)): log.exception("request from %s", client_address[0])
    srv = Srv((BIND, PORT), H)
    threading.Thread(target=lambda: (cached("models", 3600, models), cached("clips", 300, clip_storage)), daemon=True).start()
    srv.serve_forever()

r"""camocr live page (port 8088): one row per fused truck pass, newest first. Read-only.
Each row: a thumbnail from every camera in the pass (plain names), and under each field the frame from the camera that read it.
Times shown in Eastern (America/Toronto). Thumbnails are resized server-side and lazy-loaded.
usage: live.py PORT | live.py PORT --redirect (8091 -> :8088)"""
import json, os, re, sys, html, time, threading, datetime as dt, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import cv2, numpy as np
try:
    from zoneinfo import ZoneInfo; TZ_E, TZ_S = ZoneInfo("America/Toronto"), ZoneInfo("America/Los_Angeles")
except Exception: TZ_E = TZ_S = None
H = os.environ.get("CAMOCR_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))); MC = os.path.join(H, "multicam")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8088; REDIRECT = "--redirect" in sys.argv
NAMES = {"192.0.2.8": "Exit truck front", "192.0.2.118": "Exit plate camera", "192.0.2.66": "Exit trailer back", "192.0.2.5": "Exit trailer side",
         "192.0.2.10": "Entry truck front", "192.0.2.131": "Entry plate camera", "192.0.2.4": "Entry trailer back",
          "198.51.100.199": "Laredo Entry L1 front LPR", "198.51.100.116": "Laredo Entry L1 unit/front", "198.51.100.12": "Laredo Entry L1 rear",
          "198.51.100.231": "Laredo Exit front LPR", "198.51.100.124": "Laredo Exit side/unit", "198.51.100.140": "Laredo Exit rear/corner",
         "203.0.113.69": "QRO Entry L2 front LPR", "203.0.113.103": "QRO Entry L2 unit/front", "203.0.113.109": "QRO Entry L2 rear", "203.0.113.66": "QRO Exit L1 front LPR", "203.0.113.100": "QRO Exit L1 side/unit", "203.0.113.107": "QRO Exit L1 rear",
         "203.0.113.62": "NLD Entry L1 front LPR", "203.0.113.133": "NLD Entry L1 unit/front", "203.0.113.119": "NLD Entry L1 rear", "203.0.113.63": "NLD Exit L1 front LPR", "203.0.113.128": "NLD Exit L1 side/unit", "203.0.113.117": "NLD Exit L1 rear"}   # + QRO Dec 18, NLD
try:   # names/labels for every camera in cams.json (example cameras not listed above still show up)
    for _c in json.load(open(os.path.join(MC, "cams.json"), encoding="utf-8"))["cams"]:
        NAMES.setdefault(_c["ip"], _c.get("label") or _c["ip"])
except Exception: pass
def _active_cams():
    """IPs with active != false in multicam/cams.json (falls back to all named cameras)."""
    try:
        act = {c["ip"] for c in json.load(open(os.path.join(MC, "cams.json"), encoding="utf-8"))["cams"] if c.get("active", True)}
        return act or set(NAMES)
    except Exception:
        return set(NAMES)
PHOTO_PREF = ["203.0.113.63", "203.0.113.133", "203.0.113.62", "203.0.113.128", "203.0.113.119", "203.0.113.117", "203.0.113.66", "203.0.113.103", "203.0.113.69", "203.0.113.100", "203.0.113.109", "203.0.113.107", "198.51.100.231", "198.51.100.116", "198.51.100.199", "198.51.100.124", "198.51.100.12", "198.51.100.140", "192.0.2.8", "192.0.2.10", "192.0.2.118", "192.0.2.131", "192.0.2.5", "192.0.2.66", "192.0.2.4"]
THUMBS = os.path.join(MC, "thumbs"); os.makedirs(THUMBS, exist_ok=True)
FIELDS = ("plate", "trailer_plate", "unit_number", "trailer_number", "dot_number", "company", "vehicle_type")
SHOW = ("plate", "trailer_plate", "unit_number", "trailer_number", "dot_number", "company")
def n(s): return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())
def clean(f, v, conf):
    v = str(v or "").strip(); k = n(v)
    if not v or (conf is not None and conf < 0.3): return ""
    if f == "trailer_plate" and re.fullmatch(r"\d{5,8}", k) and (conf is None or conf >= 0.3): return v
    if f in ("plate", "trailer_plate"): return v if 5 <= len(k) <= 8 and re.search(r"\d", k) else ""   # v9: all-digit plates (3746886) are real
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
UNIT_PATTERNS = [r"\d{3,4}[A-Z]\d{2}", r"[A-Z]{1,3}\d{2,4}[A-Z]\d{2}", r"[A-Z]{1,4}\d{2,5}", r"\d{2,6}[A-Z]{0,3}", r"[A-Z]{2,4}\d{3,4}"]
REAR = {"192.0.2.66", "192.0.2.4", "198.51.100.12", "198.51.100.140", "203.0.113.109", "203.0.113.107", "203.0.113.119", "203.0.113.117"}
def unit_ok(u, plates):
    k = n(u)
    if not k or k in ("1680", "1500"): return False
    if not any(re.fullmatch(p_, k) for p_ in UNIT_PATTERNS): return False
    for pl in plates:
        q = n(pl)
        if q and len(k) >= 3 and (k in q or q in k): return False
    return True
def plate_fmt(v):
    k = n(v); return 5 <= len(k) <= 8 and bool(re.search(r"\d", k)) and bool(re.search(r"[A-Z]", k))
def fix_row(row):
    if row["trailer_plate"] and (not plate_fmt(row["trailer_plate"])) and not re.fullmatch(r"\d{5,8}", n(row["trailer_plate"])):   # stage 4: all-digit trailer plates are shown
        row["trailer_plate"] = ""
    if row["unit_number"] and not unit_ok(row["unit_number"], [row["plate"], row["trailer_plate"], row.get("_tp")]):
        row["unit_number"] = ""
    if row["plate"] and row["trailer_plate"] and lev(n(row["plate"]), n(row["trailer_plate"])) <= 1:
        src = set((row.get("_src") or {}).get("plate") or [])
        cams = set(row.get("_photos") or {})
        if (src and src <= REAR) or (not src and cams and cams <= REAR) or (cams and cams <= REAR):
            row["plate"] = ""
    return row
def to_eastern(iso):
    t = dt.datetime.fromisoformat(iso)
    if TZ_E: t = t.replace(tzinfo=TZ_S).astimezone(TZ_E)
    else: t = t + dt.timedelta(hours=3)
    return t
def secs(t): return t.timestamp()
def merge_rows(rows):
    out = []
    for r in rows:
        tgt = None
        for o in out:
            if o["lane"] != r["lane"] or abs(secs(o["_dt"]) - secs(r["_dt"])) > 25: continue
            if plate_same(o["plate"], r["plate"]) or (o.get("_tp") and plate_same(o["_tp"], r["plate"])) or (r.get("_tp") and plate_same(r["_tp"], o["plate"])) \
               or (o.get("_p2") and plate_same(o["_p2"], r["plate"])) or (r.get("_p2") and plate_same(r["_p2"], o["plate"])):
                tgt = o; break
        if tgt is None: out.append(r); continue
        if r.get("_p2") and not tgt.get("_p2") and not plate_same(r["_p2"], tgt["plate"]): tgt["_p2"] = r["_p2"]; tgt["_p2r"] = r.get("_p2r"); tgt["_p1r"] = tgt.get("_p1r") or r.get("_p1r")
        for ip, ph in r["_photos"].items(): tgt["_photos"].setdefault(ip, ph)
        tgt["seen"] = len(tgt["_photos"]) or max(tgt["seen"], r["seen"])
        for k in FIELDS:
            if not tgt[k] and r[k]: tgt[k] = r[k]; tgt["_src"][k] = r["_src"].get(k, []); tgt["_chk"][k] = r["_chk"].get(k, (None, None)); tgt["_fsrc"][k] = r["_fsrc"].get(k); tgt["_foth"][k] = r["_foth"].get(k)
        if r["_dt"] < tgt["_dt"]: tgt["_dt"] = r["_dt"]
        if r.get("_fs") and (not tgt.get("_fs") or r["_fs"] < tgt["_fs"]): tgt["_fs"] = r["_fs"]
        for m in r.get("_members", []):
            if m not in tgt.setdefault("_members", []): tgt["_members"].append(m)
        for pid in r.get("_pids", []):
            if pid not in tgt.setdefault("_pids", []): tgt["_pids"].append(pid)
    return out
def passes(limit=50):
    p = os.path.join(MC, "events.jsonl"); last = {}
    if not os.path.exists(p): return []
    with open(p, "rb") as f:
        f.seek(max(0, os.path.getsize(p) - 4000000)); lines = f.read().decode(errors="replace").splitlines()
    bf = {}
    for l in lines:
        try:
            r = json.loads(l)
            if r.get("source") == "backfill":          # OCR backfill: field corrections that later fuse records must not overwrite
                F = r.get("fields") if isinstance(r.get("fields"), dict) else ({r["field"]: {"value": r.get("value"), "conf": r.get("conf", 0.9)}} if r.get("field") else {})
                bf.setdefault(r["pass"], {}).update({k: (v if isinstance(v, dict) else {"value": v, "conf": 0.9}) for k, v in F.items() if v})
                continue
            last[r["pass"]] = r
        except Exception: pass
    for _p, _F in bf.items():
        if _p in last and last[_p].get("status") != "merged": last[_p] = dict(last[_p], fields=dict(last[_p].get("fields") or {}, **_F))
    out = []
    for r in sorted(last.values(), key=lambda r: r["start"], reverse=True):
        F = r.get("fields", {}); row = {k: clean(k, (F.get(k) or {}).get("value"), (F.get(k) or {}).get("conf")) for k in FIELDS}
        if row["trailer_number"] and row["unit_number"] and n(row["trailer_number"]) == n(row["unit_number"]): row["trailer_number"] = ""
        if not (row["plate"] or row["trailer_plate"] or row["unit_number"] or row["trailer_number"] or row["dot_number"]): continue
        photos = {ip: v for ip, v in (r.get("photos") or {}).items() if ip in NAMES}
        row.update(_dt=to_eastern(r["start"]), lane="Entry" if r.get("lane") == "entry" else "Exit", _photos=photos, seen=len(photos) or len(set(r.get("cams") or [])),
                   _src={k: list((F.get(k) or {}).get("src") or []) for k in FIELDS}, _chk={k: ((F.get(k) or {}).get("check"), (F.get(k) or {}).get("other")) for k in FIELDS}, _fsrc={k: (F.get(k) or {}).get("sources") for k in FIELDS}, _foth={k: (F.get(k) or {}).get("sources_other") for k in FIELDS}, _pids=[r["pass"]], _fs=to_eastern(r.get("first_seen") or r["start"]), _wr=r.get("written"), _st=r.get("status"), _bob=((F.get("bobtail") or {}).get("value")), _members=[list(m) for m in (r.get("members") or [])], _tp=clean("plate", (F.get("trailer_plate") or {}).get("value"), None))
        row["_mem"] = [list(m) for m in (r.get("members") or [])]
        _P2 = F.get("plate_2") or {}; _p2 = clean("plate", _P2.get("value"), _P2.get("conf"))
        row["_p2"] = _p2 if _p2 and not plate_same(_p2, row["plate"]) else ""; row["_p2r"] = _P2.get("region"); row["_p1r"] = (F.get("plate") or {}).get("region")
        if not any(str(m[0]) in _active_cams() for m in row["_mem"]): continue   # NLD switch Dec 18: NLD passes only
        out.append(row)
    out = merge_rows(out)[:limit]
    for row in out: fix_row(row)
    for row in out: fill_sources(row)
    for row in out:
        if row["trailer_number"] and row["unit_number"] and n(row["trailer_number"]) == n(row["unit_number"]): row["trailer_number"] = ""
    return out
def fill_sources(row):
    fs = row.setdefault("_fsrc", {})
    for k in SHOW:
        if not row.get(k) or fs.get(k) or k == "company": continue
        want = n(row[k]); found = []
        for m in row.get("_members") or []:
            try: ip, eid = m[0], m[1]
            except Exception: continue
            if ip not in NAMES: continue
            try: sj = json.load(open(os.path.join(MC, "cams", ip, "sources", eid + ".json"))).get("fields", {})
            except Exception: continue
            keys = ["plate"] if k in ("plate", "trailer_plate") else [k] + (["trailer_number"] if k == "unit_number" else []) + (["unit_number"] if k == "trailer_number" else [])
            for kk in keys:
                v = sj.get(kk)
                if not v or not v.get("file"): continue
                sv = n(v.get("value"))
                if k == "dot_number": ok = re.sub(r"\D", "", str(v.get("value"))) == re.sub(r"\D", "", row[k])
                else: ok = bool(sv) and (sv == want or lev(sv, want) <= 1)
                if ok:
                    found.append({"camera": ip, "eid": eid, "url": "%s/%s" % (ip, v["file"]), "t": v.get("t"), "box": v.get("box"), "kind": v.get("kind"), "value": v.get("value")}); break
        if found: fs[k] = found
CLIPS = os.path.join(MC, "clips")
FLAB = {"plate": "Plate", "trailer_plate": "Trailer plate", "unit_number": "Unit", "trailer_number": "Trailer", "dot_number": "DOT/MC", "company": "Company"}
def clips_for(pids):
    out = []; seen = set(); fields = []
    for pid in pids or []:
        try: cj = json.load(open(os.path.join(CLIPS, pid, "clip.json")))
        except Exception: continue
        for c in cj.get("fields", []):
            ip = c.get("camera"); fn = c.get("file") or ""
            if ip not in NAMES or not fn.endswith(".mp4") or "/" in fn: continue
            if (ip, c.get("field")) in seen or not os.path.isfile(os.path.join(CLIPS, pid, fn)): continue
            seen.add((ip, c.get("field")))
            lab = "%s - %s %s" % (NAMES[ip], FLAB.get(c.get("field"), c.get("field")), c.get("value") or "")
            fields.append((PHOTO_PREF.index(ip) if ip in PHOTO_PREF else 99, "/clip/%s/%s" % (pid, fn), lab.strip()))
    if fields:
        fields.sort(key=lambda x: x[0]); return [(u, l) for _, u, l in fields]
    for pid in pids or []:
        try: cj = json.load(open(os.path.join(CLIPS, pid, "clip.json")))
        except Exception: continue
        for c in cj.get("clips", []):
            ip = c["camera"]
            if ip in seen or ip not in NAMES: continue
            if os.path.isfile(os.path.join(CLIPS, pid, ip + ".mp4")):
                seen.add(ip); out.append((pid, ip))
    out.sort(key=lambda x: PHOTO_PREF.index(x[1]) if x[1] in PHOTO_PREF else 99)
    return [("/clip/%s/%s.mp4" % (pid, ip), NAMES[ip]) for pid, ip in out]
def health():
    cells = []
    for ip, name in NAMES.items():
        if not str(ip) in _active_cams(): continue   # live NLD cameras only
        d = os.path.join(MC, "cams", ip); ok = False
        try:
            s = json.load(open(os.path.join(d, "status.json"))); sp = os.path.join(d, "stream_stats.json")
            ss = json.load(open(sp)); ok = s.get("state") == "up" and time.time() - os.path.getmtime(sp) < 120 and (ss.get("hi_fps") or 0) >= 2
        except Exception: pass
        cells.append('<span class="cam %s">%s</span>' % ("ok" if ok else "bad", html.escape(name)))
    return "".join(cells)
def thumb(photo, w):
    ip, fn = photo.split("/", 1); src = os.path.join(MC, "cams", ip, "events", fn)
    if not os.path.isfile(src): return None
    dst = os.path.join(THUMBS, "%s_%d_%s" % (ip, w, fn))
    if not os.path.isfile(dst) or os.path.getmtime(dst) < os.path.getmtime(src):
        img = cv2.imread(src)
        if img is None: return None
        h0, w0 = img.shape[:2]; img = cv2.resize(img, (w, max(1, int(h0 * w / w0))), interpolation=cv2.INTER_AREA)
        cv2.imwrite(dst + ".tmp.jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80]); os.replace(dst + ".tmp.jpg", dst)
    return dst
CSS = """body{font:15px -apple-system,Segoe UI,Arial,sans-serif;margin:0;background:#f4f5f7;color:#222}
header{background:#0b3d91;color:#fff;padding:10px 16px;font-size:18px}header small{opacity:.8;font-size:13px;margin-left:10px}
.strip{padding:8px 16px;background:#fff;border-bottom:1px solid #ddd}.cam{display:inline-block;margin:2px 10px 2px 0;font-size:13px}
.gate{display:flex;gap:12px;padding:8px 16px;background:#fffbe8;border-bottom:1px solid #e6d98a;flex-wrap:wrap}
.gb{flex:1;min-width:320px;border:1px solid #e0d58f;border-radius:6px;padding:6px 10px;background:#fff}.gb b{font-size:14px}.gb .gv{font-family:Consolas,monospace;font-weight:600}
.flt{padding:6px 16px;background:#fff;border-bottom:1px solid #ddd;font-size:13px}.flt button{margin-right:6px;padding:3px 10px;cursor:pointer;border:1px solid #bbb;background:#f4f5f7;border-radius:4px}.flt button.on{background:#0b3d91;color:#fff;border-color:#0b3d91}
.fs{font-size:11px;color:#777}
.cam:before{content:'';display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:5px;vertical-align:-1px}.ok:before{background:#1a9e3f}.bad:before{background:#d33}
table{border-collapse:collapse;width:100%;background:#fff}th{text-align:left;font-size:12px;color:#666;text-transform:uppercase;padding:8px;border-bottom:2px solid #ddd}
td{padding:8px;border-bottom:1px solid #eee;vertical-align:top}figure{display:inline-block;margin:0 6px 4px 0;text-align:center}figure img{height:72px;border-radius:4px;display:block}
figcaption{font-size:11px;color:#666;max-width:110px}.lane{font-weight:600}.Entry{color:#0a7d2c}.Exit{color:#b5480b}
.v{font-weight:600;font-family:Consolas,monospace;font-size:16px}.src{margin-top:4px}.src img{height:52px;border-radius:3px;border:2px solid #cfd8ea}.src small{display:block;font-size:10px;color:#777}
.vrow td{background:#fafbfe;padding:4px 8px 8px}.vl{font-size:12px;color:#666;margin-right:8px;vertical-align:top;display:inline-block;padding-top:24px}figure.vid video{height:120px;background:#000;border-radius:4px;display:block}
.nosrc{font-size:11px;color:#aaa;font-style:italic;margin-top:4px}.src a{display:inline-block;margin-right:3px}.seen{color:#888;font-size:12px}
#lb{position:fixed;inset:0;background:rgba(0,0,0,.92);z-index:99;display:none}
#bar{display:flex;gap:8px;align-items:center;padding:8px 12px;color:#fff;background:#111;font-size:14px}#bar button{font-size:16px;padding:2px 10px;cursor:pointer}#cnt{color:#aaa;margin-left:auto}
#stage{position:absolute;top:44px;left:0;right:0;bottom:0;overflow:hidden;display:flex;align-items:center;justify-content:center;touch-action:none;cursor:grab}
#lbi{max-width:none;max-height:none;transform-origin:center center;user-select:none}
.nav{position:absolute;top:50%;z-index:100;font-size:34px;background:rgba(255,255,255,.15);color:#fff;border:0;padding:10px 14px;cursor:pointer;border-radius:6px}#pv{left:10px}#nx{right:10px}#lb{display:none;position:fixed;inset:0;background:rgba(0,0,0,.85);align-items:center;justify-content:center;z-index:9;cursor:zoom-out}#lb img{max-width:96vw;max-height:92vh}"""
JS = """<div id=lb>
 <div id=bar><span id=cap></span><span id=cnt></span>
  <button id=zm title="Zoom out">&#8722;</button><button id=zp title="Zoom in">+</button><button id=zf title="Fit">Fit</button><button id=z1 title="100%">100%</button>
  <button id=cl title="Close (Esc)">&#10005;</button></div>
 <button class=nav id=pv title="Previous">&#10094;</button><button class=nav id=nx title="Next">&#10095;</button>
 <div id=stage><img id=lbi draggable=false></div>
</div>
<script>
(function(){
var lb=document.getElementById('lb'),img=document.getElementById('lbi'),stage=document.getElementById('stage');
var list=[],idx=0,scale=1,fit=1,tx=0,ty=0,open=false,drag=null,pinch=null,pts={};
function apply(){img.style.transform='translate('+tx+'px,'+ty+'px) scale('+scale+')';}
function fitView(){var sw=stage.clientWidth,sh=stage.clientHeight,nw=img.naturalWidth||sw,nh=img.naturalHeight||sh;fit=Math.min(sw/nw,sh/nh,1);scale=fit;tx=0;ty=0;apply();}
function zoomAt(f,cx,cy){var ns=Math.max(fit*0.5,Math.min(8,scale*f));var r=stage.getBoundingClientRect();var px=cx-r.left-r.width/2,py=cy-r.top-r.height/2;tx=px-(px-tx)*(ns/scale);ty=py-(py-ty)*(ns/scale);scale=ns;apply();}
function show(i){if(!list.length)return;idx=(i+list.length)%list.length;var a=list[idx];img.onload=fitView;img.src=a.getAttribute('data-full');document.getElementById('cap').textContent=a.getAttribute('data-cap')||'';document.getElementById('cnt').textContent=(idx+1)+' / '+list.length;}
function openViewer(a){var tr=a.closest('tr');list=[].slice.call(tr.querySelectorAll('a.z'));var seen={},u=[];list.forEach(function(x){var k=x.getAttribute('data-full');if(!seen[k]){seen[k]=1;u.push(x);}});var k0=a.getAttribute('data-full');list=u;open=true;lb.style.display='block';document.body.style.overflow='hidden';show(list.findIndex(function(x){return x.getAttribute('data-full')===k0;}));}
function closeViewer(){open=false;lb.style.display='none';document.body.style.overflow='';img.src='';}
document.addEventListener('click',function(e){var a=e.target.closest('a.z');if(a){e.preventDefault();openViewer(a);return;}
 if(!open)return;var t=e.target;if(t===stage||t===lb){closeViewer();}});
document.getElementById('cl').onclick=function(e){e.stopPropagation();closeViewer();};
document.getElementById('pv').onclick=function(e){e.stopPropagation();show(idx-1);};
document.getElementById('nx').onclick=function(e){e.stopPropagation();show(idx+1);};
document.getElementById('zp').onclick=function(e){e.stopPropagation();var r=stage.getBoundingClientRect();zoomAt(1.3,r.left+r.width/2,r.top+r.height/2);};
document.getElementById('zm').onclick=function(e){e.stopPropagation();var r=stage.getBoundingClientRect();zoomAt(1/1.3,r.left+r.width/2,r.top+r.height/2);};
document.getElementById('zf').onclick=function(e){e.stopPropagation();fitView();};
document.getElementById('z1').onclick=function(e){e.stopPropagation();scale=1;tx=0;ty=0;apply();};
document.addEventListener('keydown',function(e){if(!open)return;if(e.key==='Escape')closeViewer();else if(e.key==='ArrowLeft')show(idx-1);else if(e.key==='ArrowRight')show(idx+1);else if(e.key==='+'||e.key==='='){var r=stage.getBoundingClientRect();zoomAt(1.3,r.left+r.width/2,r.top+r.height/2);}else if(e.key==='-'){var r=stage.getBoundingClientRect();zoomAt(1/1.3,r.left+r.width/2,r.top+r.height/2);}});
stage.addEventListener('wheel',function(e){if(!open)return;e.preventDefault();zoomAt(Math.exp(-e.deltaY*0.002),e.clientX,e.clientY);},{passive:false});
stage.addEventListener('dblclick',function(e){e.preventDefault();if(Math.abs(scale-fit)<0.01){var r=stage.getBoundingClientRect();var ns=1;var px=e.clientX-r.left-r.width/2,py=e.clientY-r.top-r.height/2;tx=px-(px-tx)*(ns/scale);ty=py-(py-ty)*(ns/scale);scale=ns;apply();}else fitView();});
stage.addEventListener('pointerdown',function(e){pts[e.pointerId]=e;stage.setPointerCapture(e.pointerId);var ids=Object.keys(pts);
 if(ids.length===1)drag={x:e.clientX,y:e.clientY,tx:tx,ty:ty,moved:false,t:Date.now()};
 else if(ids.length===2){var a=pts[ids[0]],b=pts[ids[1]];pinch={d:Math.hypot(a.clientX-b.clientX,a.clientY-b.clientY)};drag=null;}});
stage.addEventListener('pointermove',function(e){if(!(e.pointerId in pts))return;pts[e.pointerId]=e;var ids=Object.keys(pts);
 if(pinch&&ids.length===2){var a=pts[ids[0]],b=pts[ids[1]];var d=Math.hypot(a.clientX-b.clientX,a.clientY-b.clientY);if(pinch.d>0)zoomAt(d/pinch.d,(a.clientX+b.clientX)/2,(a.clientY+b.clientY)/2);pinch.d=d;return;}
 if(drag){var dx=e.clientX-drag.x,dy=e.clientY-drag.y;if(Math.abs(dx)+Math.abs(dy)>4)drag.moved=true;tx=drag.tx+dx;ty=drag.ty+dy;apply();}});
function up(e){delete pts[e.pointerId];if(Object.keys(pts).length<2)pinch=null;if(drag&&!drag.moved&&e.target===stage){closeViewer();}drag=null;}
stage.addEventListener('pointerup',up);stage.addEventListener('pointercancel',function(e){delete pts[e.pointerId];drag=null;pinch=null;});
async function refresh(){if(open)return;var vs=document.querySelectorAll('video');for(var i=0;i<vs.length;i++){if(!vs[i].paused&&!vs[i].ended)return;}try{var r=await fetch('/rows',{cache:'no-store'});if(!r.ok)return;var h=await r.text();if(open)return;var d=new DOMParser().parseFromString(h,'text/html');
 var y=window.scrollY;document.getElementById('rows').innerHTML=d.getElementById('rows').innerHTML;document.getElementById('strip').innerHTML=d.getElementById('strip').innerHTML;document.getElementById('upd').textContent=d.getElementById('upd').textContent;var g=document.getElementById('gate');if(g&&d.getElementById('gate'))g.innerHTML=d.getElementById('gate').innerHTML;window.scrollTo(0,y);applyFilter();}catch(e){}}
setInterval(refresh,5000);
var FLT=localStorage.getItem('gateflt')||'all';
function applyFilter(){document.querySelectorAll('#rows tr').forEach(function(tr){if(tr.classList.contains('vrow'))return;var t=(tr.getAttribute('data-type')||'');var small=/^(car|suv|van|pickup|motorcycle|minivan|sedan)$/.test(t);
 var show=FLT=='all'||(FLT=='small'&&small)||(FLT=='truck'&&!small);tr.style.display=show?'':'none';var nx=tr.nextElementSibling;if(nx&&nx.classList.contains('vrow'))nx.style.display=show?'':'none';});
 document.querySelectorAll('.flt button').forEach(function(b){b.classList.toggle('on',b.getAttribute('data-f')==FLT);});}
document.addEventListener('click',function(e){var b=e.target.closest('.flt button');if(!b)return;FLT=b.getAttribute('data-f');localStorage.setItem('gateflt',FLT);applyFilter();});
applyFilter();
try{var es=new EventSource('/events');es.onmessage=function(){refresh().then(applyFilter);};es.onerror=function(){};}catch(e){}
})();
</script>"""
def fig(photo, label, cls=""):
    return '<figure class="%s"><a class=z href="/full/%s" data-full="/full/%s" data-cap="%s"><img loading=lazy src="/img/%s/240" alt=""></a><figcaption>%s</figcaption></figure>' % (cls, photo, photo, html.escape(label), photo, html.escape(label))
SMALL_T = {"car", "suv", "van", "pickup", "motorcycle", "minivan", "sedan"}
def gate_banner(rows):
    now = dt.datetime.now(TZ_E) if TZ_E else dt.datetime.now() + dt.timedelta(hours=3)
    out = []
    for lane in ("Entry", "Exit"):
        cand = [r for r in rows if r["lane"] == lane and (r.get("plate") or r.get("trailer_plate") or r.get("unit_number") or r.get("trailer_number"))]
        if not cand: out.append('<div class=gb><b>%s</b>: <span class=fs>nothing at the gate yet</span></div>' % lane); continue
        r = cand[0]
        age = (now.replace(tzinfo=None) - (r.get("_fs") or r["_dt"]).replace(tzinfo=None)).total_seconds()
        state = "at gate now" if age <= 90 else "last vehicle"
        bits = []
        for k, lab in (("plate", "Plate"), ("trailer_plate", "Trailer plate"), ("unit_number", "Unit"), ("trailer_number", "Trailer"), ("dot_number", "DOT")):
            if r.get(k):
                val = r[k]
                if k == "unit_number" and (r.get("_chk") or {}).get(k, (None, None))[0] == "disagree": val += " ?"
                bits.append("%s <span class=gv>%s</span>" % (lab, html.escape(val)))
        if r.get("vehicle_type"): bits.append("Type <span class=gv>%s</span>" % html.escape(r["vehicle_type"]))
        if r.get("_bob") and str(r.get("vehicle_type") or "").lower() not in SMALL_T: bits.append("Bobtail <span class=gv>%s</span>" % html.escape(str(r["_bob"])))
        t = (r.get("_fs") or r["_dt"]).strftime("%I:%M:%S %p").lstrip("0")
        out.append('<div class=gb><b class="%s">%s</b> &middot; %s &middot; first seen %s ET (%ds ago)<br>%s</div>' % (lane, lane, state, t, max(0, int(age)), " &nbsp;|&nbsp; ".join(bits)))
    return '<div class=gate id=gate>' + "".join(out) + '</div>'
def _iso_et(t):
    return t.isoformat(timespec="seconds") if t else None
def gate_json_row(r):
    chk = (r.get("_chk") or {}).get("unit_number", (None, None))
    unit = r.get("unit_number") or None
    return {"lane": r["lane"].lower(), "first_seen_et": _iso_et(r.get("_fs") or r["_dt"]), "track_start_et": _iso_et(r["_dt"]),
            "plate": r.get("plate") or None, "plate_2": r.get("_p2") or None, "plate_region": r.get("_p1r"), "plate_2_region": r.get("_p2r"), "trailer_plate": r.get("trailer_plate") or None,
            "unit_number": unit, "unit_check": chk[0], "unit_other": chk[1], "unit_display": (unit + " ?") if unit and chk[0] == "disagree" else unit,
            "trailer_number": r.get("trailer_number") or None, "dot_number": r.get("dot_number") or None, "company": r.get("company") or None,
            "vehicle_type": r.get("vehicle_type") or None, "bobtail": r.get("_bob"), "status": r.get("_st"), "last_written_pt": r.get("_wr"),
            "cameras": sorted(NAMES.get(ip, ip) for ip in (r.get("_photos") or {})), "passes": r.get("_pids")}
def gate_rows(limit=50):
    return [r for r in passes(limit) if (r.get("plate") or r.get("trailer_plate") or r.get("unit_number") or r.get("trailer_number") or r.get("dot_number"))]
def gate_now(lane=None):
    now = dt.datetime.now(TZ_E) if TZ_E else dt.datetime.now() + dt.timedelta(hours=3)
    rows = gate_rows(50); out = {}
    for ln in ("entry", "exit"):
        if lane and ln != lane: continue
        c = [r for r in rows if r["lane"].lower() == ln]
        if not c: out[ln] = None; continue
        j = gate_json_row(c[0]); fs = c[0].get("_fs") or c[0]["_dt"]
        j["age_s"] = max(0, int((now.replace(tzinfo=None) - fs.replace(tzinfo=None)).total_seconds()))
        j["at_gate_now"] = j["age_s"] <= 90
        out[ln] = j
    res = {"now_et": _iso_et(now), "lanes": out}
    return res
def page():
    rows = []
    for r in passes(50):
        ph = r["_photos"]; order = sorted(ph, key=lambda ip: PHOTO_PREF.index(ip) if ip in PHOTO_PREF else 99)
        thumbs = "".join(fig(ph[ip], NAMES[ip]) for ip in order)
        tds = []
        for k in SHOW:
            if not r[k]: tds.append("<td></td>"); continue
            chk, oth = (r.get("_chk") or {}).get(k, (None, None)); mark = ""
            if k in ("unit_number", "trailer_number"):
                if chk == "confirmed": mark = ' <span style="color:#1a9e3f" title="confirmed: cameras agree">&#10003;</span>'
                elif chk == "disagree": mark = ' <span style="color:#c60" title="cameras disagree - other read: %s">?</span>' % html.escape(", ".join(oth or []))
            srcs = (r.get("_fsrc") or {}).get(k) or []
            oths = (r.get("_foth") or {}).get(k) or []
            snips = ""
            for x in (srcs[:2] + [dict(o, _other=True) for o in oths[:1]]):
                if not x or not x.get("url"): continue
                bx = x.get("box"); lab = "%s: %s%s" % ({"plate": "Plate", "trailer_plate": "Trailer plate", "unit_number": "Unit", "trailer_number": "Trailer", "dot_number": "DOT/MC", "company": "Company"}.get(k, k), x.get("value") or r[k], " (other read)" if x.get("_other") else "")
                q = "?box=%s&label=%s" % (",".join("%.4f" % float(v) for v in bx) if bx else "", urllib.parse.quote(lab))
                snips += '<a class=z href="/src/%s%s" data-full="/src/%s%s" data-cap="%s - %s"><img loading=lazy src="/src/%s%s&w=260" alt=""></a>' % (x["url"], q, x["url"], q, html.escape(NAMES.get(x["camera"], x["camera"])), html.escape(lab), x["url"], q)
            if snips: snips = '<div class=src>' + snips + '<small>%s</small></div>' % html.escape(", ".join(sorted(set(NAMES.get(x["camera"], x["camera"]) for x in srcs[:2]))))
            else: snips = '<div class=nosrc>no source photo</div>'
            _vh = html.escape(r[k])
            if k == "plate" and r.get("_p2"):     # v9: two cab plates (US + Mexico)
                _vh = "%s%s</span><br><span class=v>%s%s" % (_vh, (" <small>%s</small>" % html.escape(r["_p1r"])) if r.get("_p1r") else "", html.escape(r["_p2"]), (" <small>%s</small>" % html.escape(r["_p2r"])) if r.get("_p2r") else "")
            tds.append('<td><span class=v>%s</span>%s%s</td>' % (_vh, mark, snips))
        fs_ = r.get("_fs") or r["_dt"]
        extra_t = '' if fs_.strftime("%H:%M:%S") == r["_dt"].strftime("%H:%M:%S") else '<br><span class=fs>track start %s</span>' % r["_dt"].strftime("%I:%M:%S %p").lstrip("0")
        rows.append("<tr data-type='%s'><td>%s<br><small>%s</small>%s</td><td class='lane %s'>%s</td><td>%s</td>%s<td>%s</td><td class=seen>%d camera%s</td></tr>" % (
            html.escape(str(r["vehicle_type"] or "").lower()), fs_.strftime("%I:%M:%S %p").lstrip("0"), fs_.strftime("%b %d"), extra_t, r["lane"], r["lane"], thumbs, "".join(tds),
            html.escape(r["vehicle_type"]), r["seen"], "" if r["seen"] == 1 else "s"))
        cl = clips_for(r.get("_pids"))
        if cl:
            vids = "".join('<figure class=vid><video controls preload=none playsinline src="%s"></video><figcaption>%s</figcaption></figure>' % (u, html.escape(l)) for u, l in cl)
            rows[-1] = rows[-1][:-5] + '</tr><tr class=vrow><td></td><td></td><td colspan=9><span class=vl>Video</span>' + vids + '</td></tr>'
    body = "".join(rows) or "<tr><td colspan=11>No trucks yet.</td></tr>"
    now = dt.datetime.now(TZ_E) if TZ_E else dt.datetime.now() + dt.timedelta(hours=3)
    return ("<!doctype html><meta charset=utf-8><title>Gate live - Entry / Exit</title><style>%s</style>"
            "<header>Gate live - Entry / Exit<small id=upd>updated %s ET</small></header><div class=strip id=strip>%s</div>"
            "%s<div class=flt>Show: <button data-f=all>All</button><button data-f=truck>Trucks</button><button data-f=small>Cars / vans / pickups</button></div>"
            "<table><tr><th>First seen (ET)</th><th>Lane</th><th>Cameras</th><th>Plate</th><th>Trailer plate</th><th>Unit</th><th>Trailer</th><th>DOT/MC</th><th>Company</th><th>Type</th><th>Seen by</th></tr><tbody id=rows>%s</tbody></table>%s"
            % (CSS, now.strftime("%I:%M:%S %p").lstrip("0"), health(), gate_banner(passes(50)), body, JS))
class Hd(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, code, body, ct, extra=None):
        self.send_response(code); self.send_header("Content-Type", ct); self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        if REDIRECT:
            host = (self.headers.get("Host") or "127.0.0.1").split(":")[0]
            return self.send(302, b"", "text/plain", {"Location": "http://%s:8088/" % host})
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"): return self.send(200, page().encode(), "text/html; charset=utf-8")
        if p == "/rows": return self.send(200, page().encode(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})
        if p == "/gate/now" or p.startswith("/gate/now/"):
            lane = p[len("/gate/now/"):] if p.startswith("/gate/now/") else None
            if lane and lane not in ("entry", "exit"): return self.send(404, b'{"error":"lane must be entry or exit"}', "application/json")
            return self.send(200, json.dumps(gate_now(lane), default=str).encode(), "application/json", {"Cache-Control": "no-store"})
        if p == "/gate/passes":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            try: lim = max(1, min(200, int((qs.get("limit") or ["50"])[0])))
            except Exception: lim = 50
            lane = (qs.get("lane") or [""])[0].lower()
            rows = [gate_json_row(r) for r in gate_rows(200) if not lane or r["lane"].lower() == lane][:lim]
            return self.send(200, json.dumps({"passes": rows}, default=str).encode(), "application/json", {"Cache-Control": "no-store"})
        if p == "/gate/stream":
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Cache-Control", "no-store"); self.send_header("Connection", "keep-alive"); self.end_headers()
            ev = os.path.join(MC, "events.jsonl"); last = None; beat = time.time()
            try:
                self.wfile.write(b"retry: 2000\n\n"); self.wfile.flush()
                while True:
                    try: sig = (os.path.getmtime(ev), os.path.getsize(ev))
                    except Exception: sig = None
                    if sig != last:
                        last = sig
                        try: payload = json.dumps(gate_now(), default=str)
                        except Exception as e: payload = json.dumps({"error": str(e)})
                        self.wfile.write(("event: gate\ndata: " + payload + "\n\n").encode()); self.wfile.flush(); beat = time.time()
                    elif time.time() - beat > 15:
                        self.wfile.write(b": ping\n\n"); self.wfile.flush(); beat = time.time()
                    time.sleep(0.3)
            except Exception:
                return
        if p == "/events":
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Cache-Control", "no-store"); self.send_header("Connection", "keep-alive"); self.end_headers()
            ev = os.path.join(MC, "events.jsonl"); last = None; beat = time.time()
            try:
                self.wfile.write(b"retry: 2000\n\n"); self.wfile.flush()
                while True:
                    try: sig = (os.path.getmtime(ev), os.path.getsize(ev))
                    except Exception: sig = None
                    if sig != last:
                        last = sig; self.wfile.write(b"data: change\n\n"); self.wfile.flush(); beat = time.time()
                    elif time.time() - beat > 15:
                        self.wfile.write(b": ping\n\n"); self.wfile.flush(); beat = time.time()
                    time.sleep(0.3)
            except Exception:
                return
        m = re.fullmatch(r"/src/(\d+\.\d+\.\d+\.\d+)/([\w\-]+\.jpg)", p)
        if m and m.group(1) in NAMES:
            fp = os.path.join(MC, "cams", m.group(1), "sources", m.group(2))
            if os.path.isfile(fp):
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                img = cv2.imread(fp)
                if img is not None:
                    h0, w0 = img.shape[:2]; bx = (qs.get("box") or [""])[0]
                    if bx:
                        try:
                            x1, y1, x2, y2 = [float(v) for v in bx.split(",")]
                            th = max(2, w0 // 500); cv2.rectangle(img, (int(x1 * w0), int(y1 * h0)), (int(x2 * w0), int(y2 * h0)), (0, 200, 255), th)
                            lab = (qs.get("label") or [""])[0]
                            if lab:
                                fs = max(0.6, w0 / 1400); yy = max(int(30 * fs) + 4, int(y1 * h0) - 8)
                                cv2.putText(img, lab, (int(x1 * w0), yy), cv2.FONT_HERSHEY_SIMPLEX, fs, (0, 0, 0), th + 3); cv2.putText(img, lab, (int(x1 * w0), yy), cv2.FONT_HERSHEY_SIMPLEX, fs, (0, 200, 255), th)
                        except Exception: pass
                    ww = int((qs.get("w") or ["0"])[0] or 0)
                    if ww and w0 > ww: img = cv2.resize(img, (ww, int(h0 * ww / w0)), interpolation=cv2.INTER_AREA)
                    ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
                    return self.send(200, j.tobytes(), "image/jpeg", {"Cache-Control": "max-age=600"})
        m = re.fullmatch(r"/clip/([A-Za-z0-9_\-]+)/([A-Za-z0-9_.\-]+)[.]mp4", p)
        if m and m.group(2).split("__")[0] in NAMES and ".." not in m.group(2):
            fp = os.path.join(MC, "clips", m.group(1), m.group(2) + ".mp4")
            if os.path.isfile(fp):
                data = open(fp, "rb").read(); rng = self.headers.get("Range")
                if rng:
                    mm = re.match(r"bytes=(\d*)-(\d*)", rng)
                    a0 = int(mm.group(1)) if mm and mm.group(1) else 0; b0 = int(mm.group(2)) if mm and mm.group(2) else len(data) - 1
                    b0 = min(b0, len(data) - 1); chunk = data[a0:b0 + 1]
                    self.send_response(206); self.send_header("Content-Type", "video/mp4"); self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", "bytes %d-%d/%d" % (a0, b0, len(data))); self.send_header("Content-Length", str(len(chunk))); self.end_headers(); self.wfile.write(chunk); return
                return self.send(200, data, "video/mp4", {"Accept-Ranges": "bytes", "Cache-Control": "max-age=3600"})
            return self.send(404, b"no clip", "text/plain")
        m = re.fullmatch(r"/full/(\d+\.\d+\.\d+\.\d+)/([\w\-]+\.jpg)", p)
        if m and m.group(1) in NAMES:
            fp = os.path.join(MC, "cams", m.group(1), "events", m.group(2))
            if not os.path.isfile(fp): fp = fp.replace("_annotated.jpg", ".jpg")
            if os.path.isfile(fp): return self.send(200, open(fp, "rb").read(), "image/jpeg", {"Cache-Control": "max-age=86400"})
        m = re.fullmatch(r"/img/(\d+\.\d+\.\d+\.\d+)/([\w\-]+\.jpg)/(240|1400)", p)
        if m and m.group(1) in NAMES:
            try:
                fp = thumb(m.group(1) + "/" + m.group(2), int(m.group(3)))
                if fp: return self.send(200, open(fp, "rb").read(), "image/jpeg", {"Cache-Control": "max-age=86400"})
            except Exception: pass
        self.send(404, b"not found", "text/plain")
def cleanup():
    while True:
        try:
            cut = time.time() - 3 * 86400
            for f in os.listdir(THUMBS):
                fp = os.path.join(THUMBS, f)
                if os.path.getmtime(fp) < cut: os.remove(fp)
        except Exception: pass
        time.sleep(3600)
threading.Thread(target=cleanup, daemon=True).start()
ThreadingHTTPServer(("0.0.0.0", PORT), Hd).serve_forever()


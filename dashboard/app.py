#!/usr/bin/env python3
"""camocr dashboard - read-only local viewer for ~/camocr data. Binds 127.0.0.1 only. Never reads the Keychain."""
import csv, datetime as dt, json, os, re, sys, time
from flask import Flask, jsonify, send_from_directory, abort, Response

BASE = os.environ.get("CAMOCR_DIR", os.path.expanduser("~/camocr"))
EVENTS_DIR = os.path.join(BASE, "events")
app = Flask(__name__)
EVENT_RE = re.compile(r"^\d{8}-\d{6}-(?:\d{3}|T\d{3,6})[a-j]?$")
IMG_RE = re.compile(r"^\d{8}-\d{6}-(?:\d{3}|T\d{3,6})[a-j]?(_annotated)?\.jpg$")

def rd_jsonl(path):
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line: continue
                try:
                    d = json.loads(line)
                    if isinstance(d, dict): out.append(d)
                except Exception:
                    continue          # partial / corrupt line
    except Exception:
        pass
    return out

def rd_csv(path):
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as f:
            return [r for r in csv.DictReader(f) if r]
    except Exception:
        return []

def clean(t):
    return re.sub(r"[^\x20-\x7E]", "", str(t or "")).strip()

def load_events():
    evs = {}; retracted = set()
    for d in rd_jsonl(os.path.join(BASE, "events.jsonl")):
        eid = str(d.get("event", ""))
        if not EVENT_RE.match(eid): continue
        if d.get("status") == "retracted":           # fast-path record withdrawn (no vehicle / repeat of an earlier one)
            evs.pop(eid, None); retracted.add(eid); continue
        retracted.discard(eid)
        dets = []
        for x in d.get("detections") or []:
            if isinstance(x, dict):
                dets.append({"text": clean(x.get("text")), "type": str(x.get("type", "other")), "conf": x.get("conf", ""),
                             "frames": x.get("frames", ""), "source": str(x.get("source", ""))})
        veh = d.get("vehicle") or {}
        for k in ("unit_number", "trailer_number", "dot_number", "company"):
            if veh.get(k + "_unverified") and not veh.get(k):
                dets.append({"text": clean(veh[k + "_unverified"]) + " (unverified - not on the vehicle per Apple Vision)", "type": k + "_unverified", "conf": "", "frames": "", "source": "vlm only"})
        if not veh.get("plate") and (veh.get("plate_status") == "unreadable" or d.get("engine", "").startswith("v6")):
            dets.insert(0, {"text": "plate unreadable", "type": "licence_plate", "conf": "", "frames": "", "source": "no readable plate in any frame"})
        if d.get("direction") or veh.get("direction"):
            dets.append({"text": str(d.get("direction") or veh.get("direction")), "type": "direction", "conf": "", "frames": "", "source": "track motion"})
        lv = d.get("lpv") or {}
        if lv.get("lpv_agree") is not None:            # optional Axis License Plate Verifier cross-check
            dets.append({"text": "Axis LPV: %s - %s" % (clean(lv.get("lpv_plate")), "AGREE" if lv["lpv_agree"] else "DISAGREE"), "type": "lpv_check", "conf": "", "frames": "", "source": "axis-lpv"})
        lat = d.get("latency") or {}
        if lat.get("since_first_plate_read_s") is not None and d.get("status") == "provisional":
            dets.append({"text": "plate emitted %.1fs after first readable frame" % lat["since_first_plate_read_s"], "type": "latency", "conf": "", "frames": "", "source": "v4"})
        if d.get("status") == "provisional":
            dets.append({"text": "fast result - unit / trailer / DOT / company still being read", "type": "status", "conf": "", "frames": "", "source": "pending"})
        evs[eid] = {"id": eid, "start": str(d.get("start", "")), "duration_s": d.get("duration_s"), "peak_motion": d.get("peak_motion"),
                    "engine": str(d.get("engine", "v1")), "reprocessed": bool(d.get("reprocessed")), "frames_analysed": d.get("frames_analysed"),
                    "ocr_frames": d.get("ocr_frames"), "hires_frames": d.get("hires_frames"), "detections": dets, "csv": [],
                    "status": d.get("status") or "final", "direction": d.get("direction") or veh.get("direction")}
    for r in rd_csv(os.path.join(BASE, "detections.csv")):
        eid = (r.get("event_id") or "").strip()
        if not EVENT_RE.match(eid) or eid in retracted: continue
        e = evs.get(eid)
        if e is None:
            e = evs[eid] = {"id": eid, "start": r.get("timestamp", ""), "duration_s": None, "peak_motion": None,
                            "ocr_frames": None, "hires_frames": None, "detections": [], "csv": [], "engine": "v1", "reprocessed": False, "frames_analysed": None}
        e["csv"].append({"text": clean(r.get("text")), "type": (r.get("type") or "other"), "conf": r.get("confidence", ""),
                         "frames": r.get("frames_seen", ""), "source": r.get("source", "")})
    for e in evs.values():
        if not e["detections"] and e["csv"]: e["detections"] = e["csv"]
        del e["csv"]
        if not e["start"]: e["start"] = "%s-%s-%sT%s:%s:%s" % (e["id"][:4], e["id"][4:6], e["id"][6:8], e["id"][9:11], e["id"][11:13], e["id"][13:15])
        e["start"] = e["start"].replace(" ", "T")
        raw = e["id"] + ".jpg"; ann = e["id"] + "_annotated.jpg"
        e["raw"] = raw if os.path.isfile(os.path.join(EVENTS_DIR, raw)) else None
        e["annotated"] = ann if os.path.isfile(os.path.join(EVENTS_DIR, ann)) else None
    groups = {}
    for e in evs.values(): groups.setdefault(e["id"][:19], []).append(e["id"])
    for e in evs.values():
        sib = sorted(groups[e["id"][:19]])
        e["vehicle_tag"] = ("vehicle %d of %d in this event" % (sib.index(e["id"]) + 1, len(sib))) if len(sib) > 1 else ""
    return sorted(evs.values(), key=lambda e: e["start"], reverse=True)

def proc_alive(pid):
    try: os.kill(int(pid), 0); return True
    except PermissionError: return True
    except Exception: return False

def status():
    st = {}
    try:
        with open(os.path.join(BASE, "state.json")) as f: st = json.load(f)
    except Exception: st = {}
    pid = None
    try: pid = int(open(os.path.join(BASE, "camocr.pid")).read().strip())
    except Exception: pid = st.get("pid")
    alive = bool(pid) and proc_alive(pid)
    up = None
    if alive and pid:
        try:
            import subprocess
            up = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True).stdout.strip() or None
        except Exception: pass
    now = time.time()
    age = round(now - st["ts"], 1) if isinstance(st.get("ts"), (int, float)) else None
    evs = load_events()
    today = dt.date.today().isoformat()
    return {"running": alive, "pid": pid if alive else None, "mode": st.get("mode") if alive else "stopped",
            "uptime": up, "state_age_s": age, "last_event_no": st.get("event"),
            "events_today": sum(1 for e in evs if e["start"].startswith(today)), "events_total": len(evs),
            "detections_today": sum(len(e["detections"]) for e in evs if e["start"].startswith(today)),
            "seconds": st.get("seconds") or {}, "state_missing": not bool(st), "now": dt.datetime.now().isoformat(timespec="seconds")}

def safe_log(n=60):
    lines = []
    try:
        with open(os.path.join(BASE, "camocr.log"), "rb") as f:
            f.seek(0, 2); size = f.tell(); f.seek(max(0, size - 200000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except Exception:
        return []
    out = []
    for l in lines[-400:]:
        if re.search(r"rtsp://", l, re.I) or re.search(r"://[^\s/]*:[^\s/]*@", l):
            continue                     # could carry credentials
        out.append(l)
    return out[-n:]

@app.after_request
def hdrs(r):
    r.headers["Cache-Control"] = "no-store"
    r.headers["X-Content-Type-Options"] = "nosniff"
    return r

@app.route("/")
def index():
    return Response(INDEX, mimetype="text/html")

@app.route("/api/status")
def api_status():
    try: return jsonify(status())
    except Exception as e: return jsonify({"error": type(e).__name__}), 200

@app.route("/api/events")
def api_events():
    try: evs = load_events()
    except Exception: evs = []
    import datetime as _dt, collections as _c
    today = _dt.date.today().isoformat(); hours = _c.Counter(); dirs = _c.Counter()
    for e in evs:
        if e["start"][:10] == today: hours[e["start"][11:13] + ":00"] += 1; dirs[e.get("direction") or "unknown"] += 1
    return jsonify({"events": evs[:500], "counts": {"today_total": sum(hours.values()), "per_hour": dict(sorted(hours.items())), "per_direction": dict(dirs)}})

@app.route("/api/log")
def api_log():
    return jsonify({"lines": safe_log(60)})

@app.route("/img/<name>")
def img(name):
    if not IMG_RE.match(name): abort(404)
    if not os.path.isfile(os.path.join(EVENTS_DIR, name)): abort(404)
    return send_from_directory(EVENTS_DIR, name, mimetype="image/jpeg")

INDEX = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>camocr dashboard</title><style>
:root{--bg:#0e1116;--card:#161b22;--card2:#1c232d;--bd:#2a3340;--tx:#e6edf3;--mut:#8b98a8;--acc:#4da3ff;--ok:#3fb950;--warn:#d29922;--bad:#f85149}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
header{position:sticky;top:0;z-index:5;background:rgba(14,17,22,.94);backdrop-filter:blur(8px);border-bottom:1px solid var(--bd);padding:12px 20px}
.hrow{display:flex;align-items:center;gap:14px;flex-wrap:wrap}h1{font-size:18px;margin:0 10px 0 0}
.stats{display:flex;gap:10px;flex-wrap:wrap;margin-top:10px}
.stat{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:8px 14px;min-width:120px}
.stat .k{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.06em}.stat .v{font-size:20px;font-weight:600}
.pill{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:99px;font-weight:600;font-size:12px;border:1px solid var(--bd)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--mut)}.on .dot{background:var(--ok)}.off .dot{background:var(--bad)}
.m-idle{color:var(--ok)}.m-active{color:var(--warn)}.m-stopped{color:var(--bad)}
main{padding:18px 20px;max-width:1500px;margin:0 auto}
.tabs{display:flex;gap:6px;margin-bottom:14px}.tabs button{background:var(--card);color:var(--tx);border:1px solid var(--bd);padding:7px 14px;border-radius:8px;cursor:pointer}
.tabs button.sel{background:var(--acc);border-color:var(--acc);color:#fff}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;overflow:hidden;display:flex;flex-direction:column}
.card img{width:100%;aspect-ratio:16/9;object-fit:cover;background:#000;cursor:zoom-in;display:block}
.noimg{width:100%;aspect-ratio:16/9;display:flex;align-items:center;justify-content:center;color:var(--mut);background:#0a0d11}
.body{padding:10px 12px}.meta{display:flex;justify-content:space-between;color:var(--mut);font-size:12px;margin-bottom:6px;gap:8px;flex-wrap:wrap}
.read{display:flex;align-items:center;gap:8px;padding:4px 0;border-top:1px dashed #232c38}
.read .t{font-family:ui-monospace,Menlo,monospace;font-size:16px;font-weight:600;flex:1;word-break:break-all}
.tag{font-size:11px;padding:2px 8px;border-radius:6px;background:var(--card2);border:1px solid var(--bd);white-space:nowrap}
.ty-licence_plate{background:#123524;color:#7ee2a8}.ty-unit_number{background:#13293d;color:#8cc4ff}
.ty-trailer_number{background:#2c1f3d;color:#c9a6ff}.ty-dot_number{background:#3a2a12;color:#f0c37a}.ty-company{background:#1f2a2a;color:#9fe0d8}.ty-vehicle_type{background:#222;color:#bbb}.badge{font-size:10px;padding:1px 6px;border-radius:5px;background:#30363d;color:#c9d1d9;margin-left:6px}.ty-container_number{background:#3a1a2a;color:#ffa6d1}
.conf{color:var(--mut);font-size:12px;width:40px;text-align:right}.none{color:var(--mut);font-style:italic;padding:4px 0}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--bd)}
th,td{padding:7px 10px;text-align:left;border-bottom:1px solid #232c38}th{color:var(--mut);font-size:12px;background:var(--card2)}
td.mono{font-family:ui-monospace,Menlo,monospace;font-weight:600}
.filters{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px;align-items:center}input,select{background:var(--card);color:var(--tx);border:1px solid var(--bd);border-radius:8px;padding:7px 10px;font:inherit}
.bars{display:flex;gap:6px;align-items:flex-end;height:150px;background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:10px}
.bars .b{flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;height:100%;font-size:10px;color:var(--mut)}
.bars .f{width:70%;background:var(--acc);border-radius:3px 3px 0 0;min-height:1px}.chips{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px;align-items:center}
.links a{color:var(--acc);font-size:12px;margin-right:8px}
pre{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:10px;overflow:auto;max-height:340px;font-size:12px;color:#c9d4e0}
#lb{position:fixed;inset:0;background:rgba(0,0,0,.9);display:none;align-items:center;justify-content:center;flex-direction:column;z-index:20;cursor:zoom-out}
#lb img{max-width:96vw;max-height:88vh}#lb .sw{position:absolute;top:14px;left:14px;display:flex;gap:8px}
#lb button{background:var(--card);color:var(--tx);border:1px solid var(--bd);padding:6px 12px;border-radius:8px;cursor:pointer}
.small{color:var(--mut);font-size:12px}
</style></head><body>
<header><div class="hrow"><h1>camocr dashboard</h1><span id="run" class="pill"><span class="dot"></span><span id="runtxt">â€¦</span></span>
<span id="mode" class="pill">mode: â€¦</span><span class="small" id="upd"></span></div>
<div class="stats" id="stats"></div><div class="small" id="counts" style="margin-top:6px"></div></header>
<main>
<div class="tabs"><button data-t="events" class="sel">Events</button><button data-t="table">All detections</button><button data-t="chart">Counts</button><button data-t="log">Log</button></div>
<section id="t-events"><div class="grid" id="cards"></div></section>
<section id="t-table" hidden><div class="filters"><input id="q" placeholder="Search textâ€¦"><select id="ftype"><option value="">All types</option></select><input id="fdate" type="date"><button id="clr" style="background:var(--card);color:var(--tx);border:1px solid var(--bd);border-radius:8px;padding:7px 12px;cursor:pointer">Clear</button><span class="small" id="cnt"></span></div>
<table><thead><tr><th>Time</th><th>Event</th><th>Text</th><th>Type</th><th>Confidence</th><th>Frames</th><th>Source</th><th>Image</th></tr></thead><tbody id="tb"></tbody></table></section>
<section id="t-chart" hidden><h3>Detections by type</h3><div class="chips" id="chips"></div><h3>Detections by hour (all days)</h3><div class="bars" id="hours"></div></section>
<section id="t-log" hidden><pre id="log"></pre></section>
</main>
<div id="lb"><div class="sw"><button id="lba">Annotated</button><button id="lbr">Raw</button><button id="lbx">Close âœ•</button></div><img id="lbi"></div>
<script>
const $=s=>document.querySelector(s);let EV=[],LB={};
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const tname=t=>({"licence_plate":"plate","licence_plate?":"plate? (guess)","unit_number":"unit","trailer_number":"trailer","container_number":"container","dot_number":"DOT","mc_number":"MC","cvor_nsc":"CVOR/NSC","company":"company","company_unverified":"company? (unverified)","vehicle_type":"vehicle","other":"other"}[t]||t);
const tag=t=>'<span class="tag ty-'+esc(t)+'">'+esc(tname(t))+'</span>';
const fmt=(s,n=1)=>{const x=parseFloat(s);return isNaN(x)?"â€“":x.toFixed(n)};
async function j(u){try{const r=await fetch(u,{cache:"no-store"});return await r.json()}catch(e){return null}}
function secs(s){s=Math.round(s||0);const h=Math.floor(s/3600),m=Math.floor(s%3600/60);return h?h+"h "+m+"m":m?m+"m "+(s%60)+"s":s+"s"}
async function status(){const s=await j("/api/status");if(!s){$("#runtxt").textContent="dashboard: no response";return}
 $("#run").className="pill "+(s.running?"on":"off");$("#runtxt").textContent=s.running?"pipeline running (pid "+s.pid+")":"pipeline not running";
 $("#mode").innerHTML='mode: <span class="m-'+esc(s.mode||"stopped")+'">'+esc(s.mode||"?")+'</span>';
 $("#upd").textContent="updated "+(s.now||"")+(s.state_age_s!=null&&s.running?" Â· state "+s.state_age_s+"s old":"");
 const sec=s.seconds||{};$("#stats").innerHTML=[["Uptime",s.uptime||"â€“"],["Events today",s.events_today??0],["Reads today",s.detections_today??0],["Events total",s.events_total??0],["Idle time (session)",secs(sec.idle)],["Active time (session)",secs(sec.active)]].map(([k,v])=>'<div class="stat"><div class="k">'+k+'</div><div class="v">'+esc(v)+'</div></div>').join("")}
function thumb(e){const n=e.annotated||e.raw;return n?'<img loading="lazy" src="/img/'+esc(n)+'" alt="event '+esc(e.id)+'" onclick="openlb(\''+esc(e.id)+'\')">':'<div class="noimg">no snapshot saved</div>'}
function reads(e){if(!e.detections||!e.detections.length)return '<div class="none">no OCR reads logged</div>';
 return e.detections.map(d=>'<div class="read"><span class="t">'+(esc(d.text)||"(blank)")+'</span>'+tag(d.type)+'<span class="conf">'+fmt(d.conf,2)+'</span></div>').join("")}
async function events(){const d=await j("/api/events");if(!d)return;EV=d.events||[];
 const c=d.counts||{};$("#counts").innerHTML="<b>Vehicles today: "+(c.today_total||0)+"</b> &nbsp; by direction: "+Object.entries(c.per_direction||{}).map(([k,v])=>esc(k)+" "+v).join(" Â· ")+" &nbsp; | &nbsp; per hour: "+Object.entries(c.per_hour||{}).map(([k,v])=>esc(k)+" <b>"+v+"</b>").join(" Â· ");
 $("#cards").innerHTML=EV.length?EV.map(e=>'<div class="card">'+thumb(e)+'<div class="body"><div class="meta"><span>'+esc(e.start.replace("T"," "))+'</span><span>'+esc(e.id)+(e.engine==="v2"?'<span class="badge">v2</span>':"")+(e.vehicle_tag?'<span class="badge">'+esc(e.vehicle_tag)+'</span>':"")+(e.reprocessed?'<span class="badge">re-read from saved image</span>':"")+(e.status==="provisional"?'<span class="badge">fast result</span>':"")+'</span></div>'+
 '<div class="meta"><span>'+(e.duration_s!=null?"duration "+e.duration_s+" s":"")+'</span><span>'+(e.frames_analysed!=null?"frames analysed "+e.frames_analysed:(e.ocr_frames!=null?"OCR frames "+e.ocr_frames:""))+'</span></div>'+reads(e)+
 '<div class="links" style="margin-top:6px">'+(e.raw?'<a href="/img/'+esc(e.raw)+'" target="_blank">raw image</a>':"")+(e.annotated?'<a href="/img/'+esc(e.annotated)+'" target="_blank">annotated</a>':"")+'</div></div></div>').join(""):'<p class="small">No events recorded yet.</p>';
 table();chart()}
function rows(){const out=[];EV.forEach(e=>(e.detections||[]).forEach(d=>out.push({e,d})));return out}
function table(){const q=$("#q").value.toLowerCase(),ty=$("#ftype").value,da=$("#fdate").value;
 const all=rows();const types=[...new Set(all.map(r=>r.d.type))].sort();const sel=$("#ftype");const cur=sel.value;
 sel.innerHTML='<option value="">All types</option>'+types.map(t=>'<option value="'+esc(t)+'">'+esc(tname(t))+'</option>').join("");sel.value=cur;
 const f=all.filter(r=>(!q||(r.d.text||"").toLowerCase().includes(q))&&(!ty||r.d.type===ty)&&(!da||r.e.start.startsWith(da)));
 $("#cnt").textContent=f.length+" of "+all.length+" reads";
 $("#tb").innerHTML=f.map(r=>'<tr><td>'+esc(r.e.start.replace("T"," "))+'</td><td>'+esc(r.e.id)+'</td><td class="mono">'+esc(r.d.text)+'</td><td>'+tag(r.d.type)+'</td><td>'+fmt(r.d.conf,2)+'</td><td>'+esc(r.d.frames)+'</td><td>'+esc(r.d.source)+'</td><td class="links">'+((r.e.annotated||r.e.raw)?'<a href="#" onclick="openlb(\''+esc(r.e.id)+'\');return false">view</a>':"")+'</td></tr>').join("")||'<tr><td colspan="8" class="small">No matching detections.</td></tr>'}
function chart(){const all=rows();const by={};all.forEach(r=>by[r.d.type]=(by[r.d.type]||0)+1);
 $("#chips").innerHTML=Object.entries(by).sort((a,b)=>b[1]-a[1]).map(([t,n])=>tag(t)+' <b style="margin-right:10px">'+n+'</b>').join("")||'<span class="small">no data</span>';
 const hr=Array(24).fill(0);all.forEach(r=>{const h=parseInt(r.e.start.slice(11,13));if(!isNaN(h))hr[h]++});const mx=Math.max(1,...hr);
 $("#hours").innerHTML=hr.map((n,h)=>'<div class="b" title="'+h+':00 â€“ '+n+'"><span>'+(n||"")+'</span><div class="f" style="height:'+(n/mx*100)+'%"></div><span>'+h+'</span></div>').join("")}
async function log(){const d=await j("/api/log");if(d)$("#log").textContent=(d.lines||[]).join("\n")||"(log empty)"}
function openlb(id){const e=EV.find(x=>x.id===id);if(!e)return;LB=e;showlb(e.annotated?"a":"r");$("#lb").style.display="flex"}
function showlb(k){const n=k==="a"?(LB.annotated||LB.raw):(LB.raw||LB.annotated);if(n)$("#lbi").src="/img/"+n}
window.openlb=openlb;
$("#lba").onclick=e=>{e.stopPropagation();showlb("a")};$("#lbr").onclick=e=>{e.stopPropagation();showlb("r")};
$("#lb").onclick=()=>$("#lb").style.display="none";document.addEventListener("keydown",e=>{if(e.key==="Escape")$("#lb").style.display="none"});
document.querySelectorAll(".tabs button").forEach(b=>b.onclick=()=>{document.querySelectorAll(".tabs button").forEach(x=>x.classList.toggle("sel",x===b));["events","table","chart","log"].forEach(t=>$("#t-"+t).hidden=t!==b.dataset.t);if(b.dataset.t==="log")log()});
["q","ftype","fdate"].forEach(i=>$("#"+i).addEventListener("input",table));$("#clr").onclick=()=>{$("#q").value="";$("#ftype").value="";$("#fdate").value="";table()};
function tick(){status();events();if(!$("#t-log").hidden)log()}tick();setInterval(tick,5000);
</script></body></html>"""

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8088
    from werkzeug.serving import make_server
    srv = make_server("0.0.0.0", port, app, threaded=True)
    print("camocr dashboard on http://127.0.0.1:%d" % port, flush=True)
    srv.serve_forever()


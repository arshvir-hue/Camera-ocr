#!/usr/bin/env python3
"""multicam shadow dashboard (read-only): latest fused passes + one photo per camera. Port 8091 on the LAN. Serves only
multicam/events.jsonl, the per-camera event photos and the live v16 event photos."""
import json, os, re, sys, html, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
H = os.environ.get("CAMOCR_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))); MC = os.path.join(H, "multicam"); PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8091
CAMS = {c["ip"]: c for c in json.load(open(os.path.join(MC, "cams.json")))["cams"]}
def pdir(ip): return os.path.join(H, "events") if not CAMS[ip].get("worker") else os.path.join(MC, "cams", ip, "events")
def load(n=60):
    p = os.path.join(MC, "events.jsonl"); last = {}
    if not os.path.exists(p): return []
    with open(p, "rb") as f:
        f.seek(max(0, os.path.getsize(p) - 3000000)); data = f.read().decode(errors="replace").splitlines()
    for l in data:
        try: r = json.loads(l); last[r["pass"]] = r
        except Exception: pass
    return sorted(last.values(), key=lambda r: r["start"], reverse=True)[:n]
NAMES = {"plate": "Plate", "trailer_plate": "Trailer plate", "unit_number": "Unit", "trailer_number": "Trailer", "dot_number": "DOT", "company": "Company", "vehicle_type": "Type"}
def page(lane):
    rows = []
    for r in load(150):
        if lane and r["lane"] != lane: continue
        f = r["fields"]; cells = []
        for k, nm in NAMES.items():
            x = f.get(k)
            cells.append("<td>%s</td>" % ("<b>%s</b><br><small>%s · %ss</small>" % (html.escape(str(x["value"])), html.escape(", ".join(s.replace("192.0.2.", ".") for s in x["src"])), r.get("latency_from_first_seen_s", {}).get(k, "?")) if x else "<span class=m>–</span>"))
        ph = "".join('<a href="/photo/%s" target=_blank><img src="/photo/%s" title="%s"><br><small>%s</small></a>' % (v, v, html.escape(CAMS.get(ip, {}).get("label", ip)), ip.replace("192.0.2.", ".")) for ip, v in sorted(r.get("photos", {}).items()))
        rows.append("<tr><td>%s<br><small>%s · %s</small></td>%s<td class=ph>%s</td></tr>" % (r["start"][11:], r["lane"], r["status"], "".join(cells), ph))
    st = []
    for ip, c in sorted(CAMS.items()):
        try: s = json.load(open(os.path.join(MC, "cams", ip, "status.json")))
        except Exception: s = {}
        try: ss = json.load(open(os.path.join(MC, "cams", ip, "stream_stats.json"))); fps = "%s/%s fps" % (ss.get("low_fps"), ss.get("hi_fps")); age = int(time.time() - os.path.getmtime(os.path.join(MC, "cams", ip, "stream_stats.json")))
        except Exception: fps, age = "-", None
        up = s.get("state") == "up" and age is not None and age < 120
        st.append("<span style='margin-right:10px;color:%s'>%s %s %s</span>" % ("#6d6" if up else "#d66", ip.replace("192.0.2.", "."), c.get("lane"), fps if up else (s.get("state") or "down")))
    tabs = "".join(st) + "<br>" + " · ".join('<a href="/?lane=%s">%s</a>' % (l, l or "all") for l in ("", "entry", "exit"))
    return """<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=5><title>camocr multicam </title>
<style>body{font:13px -apple-system,Segoe UI,sans-serif;margin:12px;background:#111;color:#eee}table{border-collapse:collapse;width:100%%}td,th{border-bottom:1px solid #333;padding:4px;vertical-align:top}
.m{color:#555}small{color:#9a9}img{height:70px;margin:2px;border-radius:3px}.ph a{display:inline-block;text-align:center;color:#9a9}a{color:#8cf}</style>
<h3>camocr multi-camera passes <small>(server, 9-camera fusion) · %s · refreshed %s</small></h3>
<table><tr><th>Start</th>%s<th>Photos</th></tr>%s</table>""" % (tabs, time.strftime("%H:%M:%S"), "".join("<th>%s</th>" % n for n in NAMES.values()), "".join(rows))
class Hd(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, code, body, ct):
        self.send_response(code); self.send_header("Content-Type", ct); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        p = self.path.split("?")[0]; q = self.path.split("?")[1] if "?" in self.path else ""
        if p == "/" or p == "/index.html":
            lane = (re.search(r"lane=(entry|exit)", q) or [None, ""])[1] if "lane=" in q else ""
            return self.send(200, page(lane).encode(), "text/html; charset=utf-8")
        if p == "/api/passes": return self.send(200, json.dumps(load(100)).encode(), "application/json")
        m = re.fullmatch(r"/photo/(\d+\.\d+\.\d+\.\d+)/([\w\-]+\.jpg)", p)
        if m and m.group(1) in CAMS:
            fp = os.path.join(pdir(m.group(1)), m.group(2))
            if os.path.isfile(fp): return self.send(200, open(fp, "rb").read(), "image/jpeg")
        self.send(404, b"not found", "text/plain")
ThreadingHTTPServer(("0.0.0.0", PORT), Hd).serve_forever()


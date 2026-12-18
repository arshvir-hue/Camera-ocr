#!/usr/bin/env python3
"""Auto lane calibration (prototype): propose motion_polygon from where tracks actually drive.
Input: tracks.jsonl written by stream.py v12+ (one line per ended track: normalised bottom-centre points + box widths), or
recall/*/tracks*.json from the ByteTrack recall audit (--recall). Moving tracks only (displacement >= 0.1 of the frame).
Output: config_site_<name>.proposed.json (motion_polygon_proposed + stats) and lane_proposed.jpg overlay (green = current,
red = proposed). Never edits the live config; copy the polygon into config_site_<name>.json after a look at the overlay.
usage: lane_calib.py --site gate1 [--tracks tracks.jsonl] [--recall recall/rec2/tracks.pkl] [--image events/x.jpg]"""
import argparse, json, os, glob, pickle, math
import numpy as np, cv2
H = os.environ.get("CAMOCR_HOME") or os.path.expanduser("~/camocr")
ap = argparse.ArgumentParser(); ap.add_argument("--site", default="gate1"); ap.add_argument("--tracks", default=os.path.join(H, "tracks.jsonl"))
ap.add_argument("--recall", nargs="*", default=[]); ap.add_argument("--audit", nargs="*", default=[]); ap.add_argument("--image", default=""); ap.add_argument("--grid", type=int, default=64)
ap.add_argument("--min-tracks", type=int, default=3); A = ap.parse_args()
tracks = []                                           # list of [(x, y_bottom, w, h)] normalised
if os.path.exists(A.tracks):
    for l in open(A.tracks):
        try: d = json.loads(l); tracks.append([tuple(p) for p in d["pts"]])
        except Exception: pass
for rp in A.recall:
    d = pickle.load(open(rp, "rb"))
    for tid, pts in (d.items() if isinstance(d, dict) else []):
        tracks.append([tuple(p) for p in pts])
for apath in A.audit:                                # recall audit (first / last box per ByteTrack track) -> interpolated path
    for d in json.load(open(apath)):
        f, l = d.get("first"), d.get("last")
        if not f or not l: continue
        pts = []
        for k in range(6):
            a = k / 5.0; b = [f[i] + (l[i] - f[i]) * a for i in range(4)]
            pts.append(((b[0] + b[2]) / 2, b[3], b[2] - b[0], b[3] - b[1]))
        tracks.append(pts)
mov = []
for t in tracks:
    if len(t) < 3: continue
    xs = [p[0] for p in t]; ys = [p[1] for p in t]
    if math.hypot(max(xs) - min(xs), max(ys) - min(ys)) >= 0.1: mov.append(t)
print("tracks", len(tracks), "moving", len(mov))
G = A.grid; gh = int(G * 9 / 16); occ = np.zeros((gh, G), np.float32)
for t in mov:
    seen = np.zeros_like(occ, dtype=bool)
    for p in t:
        x, yb = p[0], p[1]; w = p[2] if len(p) > 2 else 0.05; h = p[3] if len(p) > 3 else 0.05
        # the vehicle footprint: a band at the bottom of the box (ground contact), as wide as the box
        x0, x1 = int(max(0, (x - w / 2)) * G), int(min(0.999, (x + w / 2)) * G); y0, y1 = int(max(0, yb - 0.25 * h) * gh), int(min(0.999, yb) * gh)
        seen[y0:y1 + 1, x0:x1 + 1] = True
    occ += seen
thr = max(A.min_tracks, 0.05 * len(mov)); m = (occ >= thr).astype(np.uint8) * 255
m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8), iterations=2)
n, lab, st, _ = cv2.connectedComponentsWithStats(m)
if n <= 1: raise SystemExit("not enough moving tracks to propose a lane (need >= %d through the same area)" % A.min_tracks)
k = 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA])); comp = (lab == k).astype(np.uint8) * 255
cs, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE); hull = cv2.convexHull(max(cs, key=cv2.contourArea))
eps = 0.01 * cv2.arcLength(hull, True); poly = cv2.approxPolyDP(hull, eps, True)[:, 0, :]
poly_n = [[round(float(x + 0.5) / G, 3), round(float(y + 0.5) / gh, 3)] for x, y in poly]
# pad 3% outward so bumpers at the edge still count
cx = np.mean([p[0] for p in poly_n]); cy = np.mean([p[1] for p in poly_n])
poly_n = [[round(min(1, max(0, cx + (x - cx) * 1.06)), 3), round(min(1, max(0, cy + (y - cy) * 1.06)), 3)] for x, y in poly_n]
out = {"site": A.site, "motion_polygon_proposed": poly_n, "moving_tracks": len(mov), "threshold_tracks": thr,
       "note": "proposal only - review lane_proposed.jpg, then copy into config_site_%s.json as motion_polygon" % A.site}
sp = os.path.join(H, "config_site_%s.json" % A.site); cur = json.load(open(sp)).get("motion_polygon") if os.path.exists(sp) else None
json.dump(out, open(os.path.join(H, "config_site_%s.proposed.json" % A.site), "w"), indent=1)
img = cv2.imread(A.image) if A.image else None
if img is None:
    ev = sorted(glob.glob(os.path.join(H, "events", "*-T*[0-9].jpg"))); img = cv2.imread(ev[-1]) if ev else np.zeros((1080, 1920, 3), np.uint8)
h, w = img.shape[:2]; heat = cv2.resize((occ / max(1, occ.max()) * 255).astype(np.uint8), (w, h)); img = cv2.addWeighted(img, 0.75, cv2.applyColorMap(heat, cv2.COLORMAP_JET), 0.25, 0)
if cur: cv2.polylines(img, [np.array([[int(x * w), int(y * h)] for x, y in cur], np.int32)], True, (0, 255, 0), 4)
cv2.polylines(img, [np.array([[int(x * w), int(y * h)] for x, y in poly_n], np.int32)], True, (0, 0, 255), 4)
cv2.imwrite(os.path.join(H, "lane_proposed.jpg"), cv2.resize(img, (1280, int(1280 * h / w))))
print(json.dumps(out))

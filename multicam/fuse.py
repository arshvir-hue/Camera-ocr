#!/usr/bin/env python3
"""camocr multicam fusion (shadow). Tails each camera's events.jsonl (multicam workers + the live v16 file, read-only),
groups camera records of one lane into a pass, votes each field (conf x role weight) and writes pass records to
~/camocr/multicam/events.jsonl. Never touches the live engine. No credentials here."""
import json, os, re, time, glob, collections, datetime as dt
H = os.environ.get("CAMOCR_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))); MC = os.path.join(H, "multicam")
CFG = json.load(open(os.path.join(MC, "cams.json"))); CAMS = {c["ip"]: c for c in CFG["cams"]}
RW = CFG["role_weights"]; OUT = os.path.join(MC, "events.jsonl"); XM = os.path.join(MC, "xcam_matches.jsonl")
FIELDS = ["plate", "trailer_plate", "unit_number", "trailer_number", "dot_number", "company", "vehicle_type"]
ID_FIELDS = ("plate", "unit_number", "trailer_number", "dot_number", "trailer_plate")
def src_path(ip): return os.path.join(H, "events.jsonl") if not CAMS[ip].get("worker") else os.path.join(MC, "cams", ip, "events.jsonl")
def photo_dir(ip): return os.path.join(H, "events") if not CAMS[ip].get("worker") else os.path.join(MC, "cams", ip, "events")
def norm(s): return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())
def lev(a, b):
    if a == b: return 0
    if abs(len(a) - len(b)) > 2: return 9
    p = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        c = [i]
        for j, cb in enumerate(b, 1): c.append(min(p[j] + 1, c[j - 1] + 1, p[j - 1] + (ca != cb)))
        p = c
    return p[-1]
def same(f, a, b):
    a, b = norm(a), norm(b)
    if not a or not b: return False
    if f in ("company", "vehicle_type"): return a == b or a in b or b in a
    return lev(a, b) <= (1 if len(a) >= 5 else 0)
try: DOTC = json.load(open(os.path.join(H, "carriers_dot_cache.json")))
except Exception: DOTC = {}
def dot_company(dot):
    v = DOTC.get(norm(dot)) or DOTC.get(str(dot))
    if isinstance(v, dict): v = v.get("name") or v.get("legal_name") or v.get("company")
    return v if isinstance(v, str) and v else None
T_START = time.time()
offs = {}; camrec = {}          # (ip, eid) -> {"rec","status","t0","arr":{field: wall}}
passes = []; pid_n = [0]; ev2pass = {}
for ip in CAMS:                 # start at the end of each file: only live traffic from now on
    p = src_path(ip); offs[ip] = os.path.getsize(p) if os.path.exists(p) else 0
    try:      # v6: resume where the previous fuse stopped (state < 5 min old), so camera lines written during a restart are not lost
        _st = json.load(open(os.path.join(MC, "fuse_offs.json")))
        if time.time() - _st["t"] < 300 and 0 < int(_st["offs"].get(ip, 0)) <= offs[ip]: offs[ip] = int(_st["offs"][ip])
    except Exception: pass
def cam_fields(ip, v):
    role = CAMS[ip]["role"]; out = {}
    for k in ("plate", "unit_number", "trailer_number", "dot_number", "company", "vehicle_type"):
        val = v.get(k)
        if not val: continue
        f = "trailer_plate" if (k == "plate" and role in ("rear", "overview")) else k
        w = RW.get(role, {}).get(f, 0)
        if w <= 0: continue
        c = v.get(k + "_conf"); c = float(c) if isinstance(c, (int, float)) else 0.7
        out[f] = (str(val), c * w)
    return out
# ---- stage 2 (instant gate): time a camera record by when it was SEEN, not by when its track started ----
HOLD_GAP_S = 20.0     # provisional emitted > 20 s after the first plate read: the vehicle stayed in view (held track)
HELD_START_S = 120.0  # or > 120 s after the track start
ID_JOIN_S = 600.0     # same ID on the same lane within 10 min = same visit (truck waited near the gate)
PRESENCE_S = 60.0     # lane presence: the pass's last observation is within this many seconds of this track's start
LANE_OPEN = {}        # lane -> set of (ip, eid) camera tracks seen moving but not yet finished (arriving / open tracks)
def seen_time(r, t0, now):
    """Observation time of a camera record. Provisional: frame time of the emit. Final: track start, unless the track was held."""
    lat = r.get("latency") or {}
    if (r.get("status") or "final") == "provisional" and "since_track_start_s" in lat:
        t_seen = t0 + float(lat["since_track_start_s"]) - float(lat.get("emit_wall_lag_s") or 0)
        held = float(lat.get("since_first_plate_read_s") or 0) > HOLD_GAP_S or float(lat["since_track_start_s"]) > HELD_START_S
        return min(t_seen, now), held
    if r.get("t_emit"):
        try: return dt.datetime.fromisoformat(r["t_emit"]).timestamp(), bool(r.get("held"))
        except Exception: pass
    return None, None
def _pconf(rec):
    c = (rec or {}).get("plate_conf"); return float(c) if isinstance(c, (int, float)) else 0.7
def conflict(ps, ip, cf, rec_new=None):
    for (oip, oeid) in ps["members"]:
        o = camrec.get((oip, oeid))
        if not o: continue
        of = cam_fields(oip, o["rec"])
        for f in ("plate", "unit_number"):
            if f == "plate" and (_pconf(o["rec"]) < 0.5 or _pconf(rec_new) < 0.5): continue    # fix 1: weak reads never conflict
            if f in cf and f in of and CAMS[oip]["role"] in ("front", "lpv") and CAMS[ip]["role"] in ("front", "lpv") and not same(f, cf[f][0], of[f][0]): return True
        if "trailer_plate" in cf and "trailer_plate" in of and CAMS[oip]["role"] == "rear" and CAMS[ip]["role"] == "rear" and _pconf(o["rec"]) >= 0.5 and _pconf(rec_new) >= 0.5 and not same("trailer_plate", cf["trailer_plate"][0], of["trailer_plate"][0]): return True
    return False
def id_match(ps, cf):
    for (oip, oeid) in ps["members"]:
        o = camrec.get((oip, oeid))
        if not o: continue
        of = cam_fields(oip, o["rec"])
        for f in ID_FIELDS:
            if f in cf and f in of and len(norm(cf[f][0])) >= 4 and same(f, cf[f][0], of[f][0]): return (oip, f)
        for fa, fb in (("plate", "trailer_plate"), ("trailer_plate", "plate")):
            if fa in cf and fb in of and len(norm(cf[fa][0])) >= 5 and norm(cf[fa][0]) == norm(of[fb][0]): return (oip, fa + "=" + fb)
    return None
SMALL_TYPES = {"car", "suv", "van", "pickup", "motorcycle", "sedan", "minivan"}
TRAILER_ROLES = ("rear", "side", "overview")
TRAILER_BACK_S = 150.0   # a trailer camera may report (final only) well after the cab passed
def vtype_of(ip, eid):
    o = camrec.get((ip, eid)) or {}
    return norm((o.get("rec") or {}).get("vehicle_type")).lower()
def is_small(ip, eid):
    return vtype_of(ip, eid) in SMALL_TYPES
def plates_of(ip, eid):
    """Confident plate reads of a camera record: (truck plate or None, trailer/rear plate or None)."""
    o = camrec.get((ip, eid))
    if not o or o.get("status") == "retracted": return None, None
    cf = cam_fields(ip, o["rec"])
    pc = (o["rec"] or {}).get("plate_conf"); pc = float(pc) if isinstance(pc, (int, float)) else 0.7
    if pc < 0.5: return None, None          # weak plate reads are not "confident": they neither match nor conflict
    p = norm(cf["plate"][0]) if "plate" in cf else None
    tp = norm(cf["trailer_plate"][0]) if "trailer_plate" in cf else None
    return (p if p and len(p) >= 5 else None), (tp if tp and len(tp) >= 5 else None)
def plate_conflict(ps, ip, eid):
    """Never merge two different confident plates of the same kind into one pass."""
    p, tp = plates_of(ip, eid)
    role = CAMS[ip]["role"]
    for (oip, oeid) in ps["members"]:
        if (oip, oeid) == (ip, eid): continue
        op, otp = plates_of(oip, oeid)
        if p and op and not same("plate", p, op): return True
        # a trailer/back camera plate that differs from the pass plate is a trailer plate (fine) unless the record is a small vehicle
        if role in TRAILER_ROLES and tp and op and not same("plate", tp, op) and is_small(ip, eid): return True
        if CAMS[oip]["role"] in TRAILER_ROLES and otp and p and not same("plate", otp, p) and is_small(oip, oeid): return True
        if tp and otp and CAMS[oip]["role"] in TRAILER_ROLES and not same("plate", tp, otp) and (is_small(ip, eid) or is_small(oip, oeid)): return True
    return False
def pass_articulated(ps):
    """A pass can own trailer-camera views only if it is an articulated vehicle (truck/bus seen by a cab camera)."""
    cab = [m for m in ps["members"] if CAMS[m[0]]["role"] in ("front", "lpv")]
    if not cab: return False
    types = [vtype_of(*m) for m in cab if (camrec.get(tuple(m)) or {}).get("status") != "retracted"]
    # a cab camera whose detector saw a car/van/pickup but whose vtype says truck is still a small vehicle (BVRD897: .8 final vt=truck, yolo=car)
    if any(t in ("truck", "bus") for t in types) and not all(small_record((camrec.get(tuple(m)) or {}).get("rec")) for m in cab if (camrec.get(tuple(m)) or {}).get("status") != "retracted"): return True
    if types and all(small_record((camrec.get(tuple(m)) or {}).get("rec")) for m in cab):
        # v7: ...unless a cab track is typed truck/bus AND carries a unit number (CPP307 P794: .10 vt=truck, yolo=car, unit CPP307)
        if any(vtype_of(*m) in ("truck", "bus") and norm(((camrec.get(tuple(m)) or {}).get("rec") or {}).get("unit_number")) for m in cab): return True
        return False
    if types and all(t in SMALL_TYPES for t in types): return False
    return True
def cab_plate_equals(ps, ip, eid):
    """Bobtail: the back camera reads the tractor plate, which equals the cab plate (even if the cab was typed 'car')."""
    _, tp = plates_of(ip, eid)
    if not tp: return False
    for m in ps["members"]:
        p, _ = plates_of(*m)
        if p and CAMS[m[0]]["role"] in ("front", "lpv") and norm(p) == norm(tp): return True
    return False
def cab_time(ps):
    ts_ = [(camrec.get(tuple(m)) or {}).get("t0", ps["t0"]) for m in ps["members"] if CAMS[m[0]]["role"] in ("front", "lpv")]
    return min(ts_) if ts_ else ps["t0"]
def assign(ip, eid, t0):
    if (ip, eid) in ev2pass: return ev2pass[(ip, eid)].get("merged_into") or ev2pass[(ip, eid)]
    for _pid, _rp in list(RECENT.items()):
        if (ip, eid) in _rp["members"]:
            ps = _revive(_pid)
            if ps is not None:
                if (ip, eid) in ps["members"]: ps["members"].remove((ip, eid))
                return ps
            break
    o_ = camrec[(ip, eid)]
    ta = o_.get("ta", t0)                      # association time: seen time for held tracks, track start otherwise
    lane = CAMS[ip]["lane"]; cf = cam_fields(ip, o_["rec"]); best = None
    live_passes = [p_ for p_ in passes if not p_.get("merged_into")]
    for ps in reversed(live_passes):
        if min(abs(t0 - ps["t0"]), abs(ta - ps.get("seen", ps["t0"])), abs(ta - ps.get("seen_last", ps["t0"]))) > 180 and \
           not (ps["lane"] == lane and (o_.get("held") or ps.get("held")) and abs(ta - ps.get("seen_last", ps["t0"])) <= ID_JOIN_S): continue
        m = id_match(ps, cf)
        if m and ps["lane"] != lane:
            open(XM, "a").write(json.dumps({"t": time.time(), "a": ip, "b": m[0], "field": m[1], "lane_a": lane, "lane_b": ps["lane"], "dt_s": round(t0 - ps["t0"], 1), "merged": False}) + "\n"); continue
        if m and plate_conflict(ps, ip, eid): m = None
        if m and CAMS[ip]["role"] in TRAILER_ROLES and not is_small(ip, eid) and not pass_articulated(ps) and not cab_plate_equals(ps, ip, eid) \
           and any(CAMS[x[0]]["role"] in ("front", "lpv") for x in ps["members"]): m = None
        if m:
            best = ps; open(XM, "a").write(json.dumps({"t": time.time(), "a": ip, "b": m[0], "field": m[1], "lane_a": lane, "lane_b": ps["lane"], "dt_s": round(t0 - ps["t0"], 1)}) + "\n"); break
    role_ = CAMS[ip]["role"]
    if best is None and role_ in TRAILER_ROLES and not is_small(ip, eid):
        # trailer side/back view: belongs to the articulated vehicle whose cab passed just before it (lane order)
        cabs = [ps for ps in live_passes if ps["lane"] == lane and (pass_articulated(ps) or cab_plate_equals(ps, ip, eid)) and not plate_conflict(ps, ip, eid)
                and -5 <= t0 - cab_time(ps) <= TRAILER_BACK_S]
        # held cab track: its track start is stale, use when it was seen
        if not cabs:
            cabs = [ps for ps in live_passes if ps["lane"] == lane and ps.get("held") and (pass_articulated(ps) or cab_plate_equals(ps, ip, eid)) and not plate_conflict(ps, ip, eid)
                    and -5 <= t0 - ps.get("seen", ps["t0"]) <= TRAILER_BACK_S]
        if cabs:
            best = max(cabs, key=cab_time)
    if best is None and not (role_ in TRAILER_ROLES and not is_small(ip, eid)):
        W = CFG["pass_window_s"].get(lane, 30)
        ta_last_ps = lambda ps: max([ (camrec.get(tuple(m)) or {}).get("ta", ps["ta0"]) for m in ps["members"]] or [ps["ta0"]])
        cands = [ps for ps in live_passes if ps["lane"] == lane and not ps["closed"] and not conflict(ps, ip, cf, o_.get("rec")) and not plate_conflict(ps, ip, eid) and (not any(m[0] == ip for m in ps["members"]) or samecam_dup(ps, ip, eid, t0))
                 and (ta >= ps["ta0"] - W and ta <= ta_last_ps(ps) + W)]   # order-independent: either camera may report first
        if role_ in TRAILER_ROLES:
            if not is_small(ip, eid): cands = []   # a trailer-camera view with no articulated cab before it starts its own pass
            else: cands = [ps for ps in cands if not pass_articulated(ps)]   # a small vehicle seen by the back camera joins a small vehicle, never a truck
        if not cands and not o_.get("held"):   # lane presence: an earlier track of this lane is still open (vehicle waiting) -> same visit
            opens = LANE_OPEN.get(lane) or set()
            def present(ps):
                return any(tuple(m) in opens and (camrec.get(tuple(m)) or {}).get("t0", 1e18) <= t0 + 1 for m in ps["members"])
            cands = [ps for ps in live_passes if ps["lane"] == lane and not ps["closed"] and present(ps)
                     and -5 <= t0 - ps.get("seen_last", ps["ta0"]) <= PRESENCE_S and not conflict(ps, ip, cf, o_.get("rec")) and not plate_conflict(ps, ip, eid)
                     and not any(m[0] == ip for m in ps["members"])]
        if cands: best = min(cands, key=lambda ps: abs(ta - ps["ta0"]))
    if best is None:
        pid_n[0] += 1
        best = {"id": dt.datetime.fromtimestamp(t0).strftime("%Y%m%d-%H%M%S") + "-%s-P%03d" % (lane[:2].upper(), pid_n[0] % 1000), "lane": lane, "t0": t0, "members": [],
                "closed": False, "last": time.time(), "arr": {}, "written": None, "ta0": ta, "seen": ta, "seen_last": ta}
        passes.append(best)
    best["members"].append((ip, eid)); best["t0"] = min(best["t0"], t0)
    if o_.get("held"): best["held"] = True
    best["ta0"] = min(best.get("ta0", ta), ta); best["seen"] = min(best.get("seen", ta), o_.get("t_seen") or ta); best["seen_last"] = max(best.get("seen_last", ta), ta)
    ev2pass[(ip, eid)] = best; return best
PAIR_PATH = os.path.join(MC, "unit_trailer_pairs.json")
try: PAIRS = json.load(open(PAIR_PATH))
except Exception: PAIRS = {}
BACK = ("rear", "overview"); FRONTISH = ("front", "lpv", "side")
def eq(x, y):
    x, y = norm(x), norm(y)
    return bool(x) and bool(y) and (x == y or lev(x, y) <= (1 if min(len(x), len(y)) >= 5 else 0))
def pick(cands, longest=False):
    """cands: list of (value, conf, ip). Group near-equal reads; return (value, score, [ips], conf) of the strongest group.
    v8 longest=True (units): the group shows its LONGEST read, then the front/side camera, then the highest confidence
    (OCR drops a digit, never adds one: .118 MW140 + .5 MW7140 -> MW7140, not the first read)."""
    groups = []
    for v, c, ip in cands:
        g = next((g for g in groups if eq(g["value"], v)), None)
        if g is None: g = {"value": v, "score": 0.0, "conf": 0.0, "ips": set(), "m": []}; groups.append(g)
        g["score"] += c; g["conf"] = max(g["conf"], c); g["ips"].add(ip); g["m"].append((v, c, ip))
    if not groups: return None
    g = max(groups, key=lambda g: g["score"])
    if longest and len(g["m"]) > 1:
        g["value"] = max(g["m"], key=lambda t: (len(norm(t[0])), CAMS.get(t[2], {}).get("role") in ("front", "side"), t[1]))[0]
    return g["value"], g["score"], sorted(g["ips"]), g["conf"]
STATIC_PLATE_ZONES = {"192.0.2.66": [(0.79, 0.27, 0.05, 0.04), (0.62, 0.24, 0.05, 0.04)]}
def _src_plate_box(ip, eid):
    try:
        f = json.load(open(os.path.join(MC, "cams", ip, "sources", eid + ".json"))).get("fields", {}).get("plate") or {}
        return f.get("box")
    except Exception:
        return None
def parked_plate(ip, eid, v):
    """(b) a plate read whose box sits in a static parked-vehicle zone of a back camera is not this vehicle's plate."""
    zones = STATIC_PLATE_ZONES.get(ip)
    if not zones: return False
    b = _src_plate_box(ip, eid)
    if not b or len(b) != 4: return False
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    return any(abs(cx - zx) <= zw and abs(cy - zy) <= zh for zx, zy, zw, zh in zones)
def small_record(v):
    """vehicle class from the detector (yolo class) and the vtype: car / van / pickup / suv."""
    y = norm((v or {}).get("_yolo_class")).lower(); t = norm((v or {}).get("vehicle_type")).lower()
    return y in SMALL_TYPES or t in SMALL_TYPES or bool((v or {}).get("_car"))
def no_trailer_text(v):
    t = [norm(x) for x in ((v or {}).get("_vision_texts") or [])]
    if not any("NOTRAILER" in x for x in t): return False
    # v7f: the yard sign "NO TRAILER PARKING ON THIS SPOT" behind the .66 rear camera is not a bobtail sticker
    if any(w in x for x in t for w in ("PARKING", "ONTHIS", "THISSPOT", "SPOT")): return False
    if norm((v or {}).get("trailer_number")): return False      # the same camera reads a trailer number -> a trailer is there
    return True
def clock_read(ip, eid, f, val):
    """A 6-digit 'trailer/unit number' whose source box is the camera clock overlay (top edge) and equals the overlay time HHMMSS (+/-90 s)."""
    d = re.sub(r"\D", "", str(val or ""))
    if len(d) != 6: return False
    if int(d[:2]) > 23 or int(d[2:4]) > 59 or int(d[4:]) > 59: return False   # 4-field cleanup: not a HHMMSS clock (553498)
    try: fb = json.load(open(os.path.join(MC, "cams", ip, "sources", eid + ".json"))).get("fields", {}).get(f) or {}
    except Exception: return False
    b = fb.get("box"); t = fb.get("t")
    if not b or len(b) != 4 or b[1] > 0.06 or not t: return False
    v = int(d[:2]) * 3600 + int(d[2:4]) * 60 + int(d[4:])
    for off in (-5 * 3600, -4 * 3600, -3 * 3600, 0):
        lt = time.localtime(t + off) if off == 0 else time.gmtime(t + off)
        c = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
        if min(abs(v - c), 86400 - abs(v - c)) <= 90: return True
    return False
def load_sources(ip, eid):
    try: return json.load(open(os.path.join(MC, "cams", ip, "sources", eid + ".json"))).get("fields", {})
    except Exception: return {}
def _dup_plate_elsewhere(ps, me):
    """True if some other, not-withdrawn member of the pass carries a confident plate."""
    for m in ps["members"]:
        if tuple(m) == tuple(me): continue
        o = camrec.get(tuple(m)) or {}
        if o.get("status") in ("retracted", "retracted_dup"): continue
        v = o.get("rec") or {}
        if v.get("plate") and _pconf(v) >= 0.5: return True
    return False
def _v7f_strong_plates(ps):
    """plate reads of this pass's tracks with conf >= 0.6 (junk / weak plate guesses do not veto a unit number)"""
    out = []
    for m in ps["members"]:
        o = camrec.get(tuple(m)) or {}
        if o.get("status") == "retracted": continue
        v = o.get("rec") or {}
        if v.get("plate") and _pconf(v) >= 0.6: out.append(norm(v.get("plate")))
    return out
def fuse(ps):
    votes = collections.defaultdict(lambda: collections.defaultdict(float)); srcs = collections.defaultdict(lambda: collections.defaultdict(set)); rep = collections.defaultdict(dict)
    per_cam = {}; photos = {}; units = []; units_all = []; tr_back = []; tr_nose = []; _v8_trstyle = []
    for (ip, eid) in ps["members"]:
        o = camrec.get((ip, eid))
        if not o or o["status"] == "retracted": continue
        dup_novote = o["status"] == "retracted_dup" and _dup_plate_elsewhere(ps, (ip, eid))
        v = o["rec"]; mul = 1.0 if o["status"] == "final" else 0.85; role = CAMS[ip]["role"]
        per_cam.setdefault(ip, {})[eid] = {k: v.get(k) for k in ("plate", "unit_number", "trailer_number", "dot_number", "company", "vehicle_type") if v.get(k)}
        per_cam[ip][eid]["_status"] = o["status"]
        for ph in (eid + "_annotated.jpg", eid + ".jpg"):
            if os.path.exists(os.path.join(photo_dir(ip), ph)): photos.setdefault(ip, "%s/%s" % (ip, ph)); break
        cf = lambda k: float(v.get(k + "_conf")) if isinstance(v.get(k + "_conf"), (int, float)) else 0.7
        if v.get("unit_number"):
            _uk = norm(v["unit_number"])
            if role in BACK and not v.get("trailer_number") and (re.fullmatch(r"\d{3,5}[A-Z]{1,3}", _uk) or re.fullmatch(r"\d{6}", _uk)):
                tr_back.append((str(v["unit_number"]), cf("unit_number") * mul * 0.8, ip))
            elif role in FRONTISH and re.fullmatch(r"\d{5,6}[A-Z]{1,3}", _uk):   # v8.6: 3-letter suffix too (14970MSM, 11968WLA)
                # v8: trailer-style number (36924MH, 449271H) read by a front/side camera is the trailer nose number, not the unit
                tr_nose.append((str(v["unit_number"]), cf("unit_number") * mul * 0.9, ip)); _v8_trstyle.append(_uk)
            else:
                units_all.append(str(v["unit_number"]))
                if role in FRONTISH: units.append((str(v["unit_number"]), cf("unit_number") * mul * (1.0 if role in ("front", "side") else 0.7), ip))
        if v.get("trailer_number") and clock_read(ip, eid, "trailer_number", v.get("trailer_number")):
            v = dict(v); v["trailer_number"] = None      # camera clock overlay (e.g. 17:34:41 -> 173441), not a trailer number
        if v.get("trailer_number"):
            tv = str(v["trailer_number"]); src = " ".join(v.get("trailer_number_src") or [])
            if role in BACK: tr_back.append((tv, cf("trailer_number") * mul, ip))
            elif role in FRONTISH: tr_nose.append((tv, cf("trailer_number") * mul * (1.0 if "stacked" in src else 0.8), ip))
        for f, (val, w) in cam_fields(ip, v).items():
            if f in ("plate", "trailer_plate") and _pconf(v) < 0.3: continue   # fix 1: junk plate reads are not shown
            if f in ("plate", "trailer_plate") and parked_plate(ip, eid, v): continue   # (b) parked car behind the fence
            if dup_novote and f in ("plate", "trailer_plate"): continue   # withdrawn duplicate track (0FB843 read as 0FBB43 on .118 T330)
            if f == "trailer_plate" and small_record(v):
                # fix 5: a car/van/pickup seen by the back camera shows its OWN plate, never a trailer plate
                f = "plate"
            if f in ("unit_number", "trailer_number"): continue          # handled by the per-field rules below
            if f == "plate" and role not in ("front", "lpv") and not (role in ("rear", "overview") and small_record(v)): continue     # truck plate: front cameras (back camera only for a small vehicle's own plate)
            if f == "trailer_plate" and role not in ("rear", "overview"): continue   # trailer plate: back camera (.66 rear, .4 overview)
            key = next((k for k in votes[f] if same(f, k, val)), val)
            votes[f][key] += w * mul; srcs[f][key].add(ip); rep[f][key] = val
    fields = {}
    for f in FIELDS:
        if f in ("unit_number", "trailer_number") or not votes.get(f): continue
        k, w = max(votes[f].items(), key=lambda kv: kv[1]); tot = sum(votes[f].values())
        fields[f] = {"value": rep[f][k], "conf": round(min(0.99, w / max(tot, 1e-6) * min(1.0, w)), 2), "src": sorted(srcs[f][k]), "votes": len(votes[f])}
        fields[f]["alt"] = {rep[f][kk]: round(ww, 2) for kk, ww in votes[f].items() if kk != k} or None
    # unit: side + front cameras; confirmed when 2+ cameras agree, "?" when cameras disagree
    _plates = _v7f_strong_plates(ps) + [norm((fields.get(f_) or {}).get("value")) for f_ in ("plate", "trailer_plate") if fields.get(f_)]   # v7f: weak plate guesses (< 0.6) no longer veto a unit
    ub = [u for u in units if norm(u[0]) not in set(norm(x) for x in CFG.get("bogus_ids", ["1680", "1500"]))
          and not any(q and len(norm(u[0])) >= 3 and norm(u[0]) in q for q in _plates)]
    ub = _v7h_prefix(ub, ps)
    ub = [x for x in ub if not any(len(norm(x[0])) >= 4 and q.endswith(norm(x[0])) for q in _v8_trstyle)]   # v8: 724MH = truncated 36924MH
    u = pick(ub, longest=True)
    if u:
        others = [x for x in ub if not eq(x[0], u[0])]
        agree = len(u[2]) >= 2 and not others
        fields["unit_number"] = {"value": u[0], "conf": round(min(0.99, u[3]), 2), "src": u[2], "votes": len(u[2]),
                                 "check": "confirmed" if agree else ("disagree" if others else "single"),
                                 "other": sorted(set(x[0] for x in others)) or None}
    unit_vals = units_all + ([u[0]] if u else [])
    not_unit = lambda t: not any(eq(t[0], x) or (len(norm(x)) >= 4 and norm(x) in norm(t[0])) for x in unit_vals)
    tb = pick([t for t in tr_back if not_unit(t)]); tn = pick([t for t in tr_nose if not_unit(t)])
    t = None
    if tb and tn:
        if eq(tb[0], tn[0]): t = {"value": tb[0], "conf": round(min(0.99, max(tb[3], tn[3]) + 0.05), 2), "src": sorted(set(tb[2] + tn[2])), "check": "confirmed", "other": None, "reads": {"back": tb[0], "nose": tn[0]}}
        else:
            w_, l_ = (tb, tn) if tb[1] >= tn[1] else (tn, tb)
            pu = PAIRS.get(norm(u[0])) if u else None
            if pu and abs(tb[1] - tn[1]) < 0.15 and eq(pu, l_[0]) and not eq(pu, w_[0]): w_, l_ = l_, w_
            # COB-31: a clean rear-door read (digits + 2-3 letter suffix, e.g. 10915MSM) beats a partial / truncated
            # front-camera nose read (e.g. 09155, all digits or a cut-off piece of the rear read)
            _b, _n = norm(tb[0]), norm(tn[0])
            if w_ is tn and re.fullmatch(r"\d{4,7}[A-Z]{2,3}", _b) and (_n.isdigit() or (len(_n) < len(_b) and (_b.startswith(_n) or _b.endswith(_n) or _n in _b))):
                w_, l_ = tb, tn
            # 4-field cleanup: a clean rear-door read (incl. all-digit 553498 / 905491) beats a front/LPV read that is only a
            # blind partial-OCR read or an OCR look-alike of a cab plate
            if w_ is tn and not eq(tb[0], tn[0]) and _f4_nose_weak(ps, tn[0], _plates) and _f4_rear_clean(ps, tb[0], _plates):
                w_, l_ = tb, tn
            t = {"value": w_[0], "conf": round(min(0.99, w_[3]), 2), "src": w_[2], "check": "disagree", "other": [l_[0]], "reads": {"back": tb[0], "nose": tn[0]}}
    elif tb or tn:
        x = tb or tn; t = {"value": x[0], "conf": round(min(0.99, x[3]), 2), "src": x[2], "check": "single", "other": None, "reads": {"back": tb[0] if tb else None, "nose": tn[0] if tn else None}}
    if t:
        t["votes"] = len(t["src"]); fields["trailer_number"] = t
        if t["check"] == "confirmed" and u:
            PAIRS[norm(u[0])] = t["value"]
            try: json.dump(PAIRS, open(PAIR_PATH, "w"), indent=1)
            except Exception: pass
    # unit must match a unit pattern and never be (part of) a plate
    if "unit_number" in fields:
        uk = norm(fields["unit_number"]["value"])
        pats = [r"\d{3,4}[A-Z]\d{2}", r"[A-Z]{1,3}\d{2,4}[A-Z]\d{2}", r"[A-Z]{1,4}\d{2,5}", r"\d{2,6}[A-Z]{0,3}", r"[A-Z]{2,4}\d{3,4}"]
        pls = [norm((fields.get(f) or {}).get("value")) for f in ("plate", "trailer_plate")]
        pls += _v7f_strong_plates(ps)
        if not any(re.fullmatch(p_, uk) for p_ in pats) or any(q and len(uk) >= 3 and (uk in q or q in uk or (len(q) >= 5 and len(uk) >= 5 and look_same(uk, q))) for q in pls):
            del fields["unit_number"]
    # trailer plate: plate-format only
    if "trailer_plate" in fields:
        tk = norm(fields["trailer_plate"]["value"])
        if not ((5 <= len(tk) <= 8 and re.search(r"\d", tk) and re.search(r"[A-Z]", tk)) or re.fullmatch(r"\d{5,7}", tk)): del fields["trailer_plate"]   # v7b: 5-digit numeric trailer plates are real (55019 P836, 75850 P077, 02747/57223 P381)
    # truck plate within 1 char of the trailer plate and read only from a rear view: drop it
    if "plate" in fields and "trailer_plate" in fields and lev(norm(fields["plate"]["value"]), norm(fields["trailer_plate"]["value"])) <= 1:
        if set(fields["plate"].get("src") or []) <= {ip for ip in CAMS if CAMS[ip]["role"] in ("rear", "overview")}: del fields["plate"]
    # exact source frames (saved by the camera worker) for each field
    SR = {}
    for (ip, eid) in ps["members"]:
        for f, sdat in load_sources(ip, eid).items(): SR.setdefault(f, []).append(dict(sdat, camera=ip, eid=eid, url="%s/%s" % (ip, sdat["file"])))
    for f, fd in fields.items():
        key = "plate" if f == "trailer_plate" else f
        cands = [x for x in SR.get(key, []) if x["camera"] in (fd.get("src") or []) or (f in ("trailer_number", "unit_number"))]
        if f == "trailer_plate": cands = [x for x in SR.get("plate", []) if CAMS.get(x["camera"], {}).get("role") in ("rear", "overview")]
        if f == "plate": cands = [x for x in cands if CAMS.get(x["camera"], {}).get("role") in ("front", "lpv")]
        ok = [x for x in cands if f in ("company", "vehicle_type") or not x.get("value") or eq(x.get("value"), fd["value"]) or (f == "dot_number" and re.sub(r"\D", "", str(x.get("value"))) == re.sub(r"\D", "", fd["value"]))]
        if f == "company": ok = [x for x in cands if not str(x.get("kind", "")).startswith("fmcsa")]
        fd["sources"] = [{k: x.get(k) for k in ("camera", "eid", "url", "t", "box", "kind", "value")} for x in ok]
        if f == "trailer_number":
            rd = fd.get("reads") or {}
            fd["sources_other"] = [{k: x.get(k) for k in ("camera", "eid", "url", "t", "box", "kind", "value")} for x in SR.get("trailer_number", []) if x.get("value") and not eq(x.get("value"), fd["value"])]
        if f == "unit_number" and fd.get("other"):
            fd["sources_other"] = [{k: x.get(k) for k in ("camera", "eid", "url", "t", "box", "kind", "value")} for x in SR.get("unit_number", []) if x.get("value") and not eq(x.get("value"), fd["value"])]
    # bobtail (stage 1 rule): a tractor with no trailer. The back camera of a bobtail reads the TRACTOR plate, which equals
    # the truck plate (exact match or containment, >= 5 chars; near-matches like CTFK249/CYFK249 are NOT bobtail).
    _pl = norm((fields.get("plate") or {}).get("value")); _tp = norm((fields.get("trailer_plate") or {}).get("value"))
    _tn = norm((fields.get("trailer_number") or {}).get("value")); _un = norm((fields.get("unit_number") or {}).get("value"))
    _types = set()
    for (ip_, eid_) in ps["members"]:
        _o = camrec.get((ip_, eid_))
        if _o: _types.add(norm((_o["rec"] or {}).get("vehicle_type")))
    _is_truck = "TRUCK" in _types
    _tp_tractor = bool(_tp and _pl and len(_pl) >= 5 and (_tp == _pl or (len(_tp) >= 5 and (_tp in _pl or _pl in _tp))))
    _tn_real = bool(_tn) and not (_pl and (lev(_tn, _pl) <= 1 or _tn in _pl or _pl in _tn)) and not (_un and _tn == _un)
    _trailer_ev = (bool(_tp) and not _tp_tractor) or _tn_real
    _back_seen = any(CAMS.get(ip_, {}).get("role") in ("side", "rear") for ip_, _ in ps["members"])
    if _tp_tractor: fields["trailer_plate"]["note"] = "same as truck plate (bobtail tractor plate)"
    _bob = "no" if _trailer_ev else ("yes" if _tp_tractor else ("likely" if _is_truck and _back_seen else ("unknown" if _is_truck else None)))
    if _bob: fields["bobtail"] = {"value": _bob, "conf": 0.7 if _bob in ("yes", "no") else 0.4, "src": []}
    _vt = norm((fields.get("vehicle_type") or {}).get("value")).lower()
    _cab_small = [vtype_of(*m) for m in ps["members"] if CAMS[m[0]]["role"] in ("front", "lpv")]
    _small_pass = _vt in SMALL_TYPES and not _is_truck and (_cab_small and all(t in SMALL_TYPES or not t for t in _cab_small))
    # entry overview (.4) sees the whole truck + trailer: if it says truck/bus, an lpv close-up typed 'car' does not make a small pass (T4109C)
    _ov_truck = False
    for (ip_, eid_) in ps["members"]:
        _o = camrec.get((ip_, eid_))
        if _o and CAMS.get(ip_, {}).get("role") in ("rear", "overview") and _o.get("status") != "retracted":
            _rv = _o.get("rec") or {}
            if norm(_rv.get("_yolo_class")).lower() in ("truck", "bus") or norm(_rv.get("vehicle_type")).lower() in ("truck", "bus"): _ov_truck = True
    if (_small_pass or _vt in SMALL_TYPES) and _ov_truck and not any(plates_of(*m)[0] for m in ps["members"] if CAMS[m[0]]["role"] in ("front", "lpv")):
        _small_pass = False
        if "vehicle_type" in fields: fields["vehicle_type"] = dict(fields["vehicle_type"], value="truck", note="overview/back camera sees a truck")
        if not fields.get("bobtail") and _bob: fields["bobtail"] = {"value": _bob, "conf": 0.4, "src": []}
    if _small_pass:
        fields.pop("trailer_plate", None); fields.pop("bobtail", None)     # fix 5: a car/van/pickup has no trailer plate
    # (c)/(d) bobtail: the back camera (or side) reads "NO TRAILER" on the cab -> no trailer, so no trailer plate
    _no_tr = False
    for (ip_, eid_) in ps["members"]:
        _o = camrec.get((ip_, eid_))
        if _o and CAMS.get(ip_, {}).get("role") in ("rear", "overview", "side") and no_trailer_text(_o.get("rec")): _no_tr = True
    if _no_tr and not _small_pass:
        fields.pop("trailer_plate", None)
        fields["bobtail"] = {"value": "yes", "conf": 0.8, "src": [], "note": "back camera reads NO TRAILER"}
    # never let a trailer plate equal the plate
    if fields.get("trailer_plate") and fields.get("plate") and lev(norm(fields["trailer_plate"]["value"]), norm(fields["plate"]["value"])) <= 1:
        fields.pop("trailer_plate", None)      # a trailer plate never equals the plate (bobtail tractor plate stays in bobtail=yes)
        if not _small_pass and _is_truck: fields["bobtail"] = {"value": "yes", "conf": 0.7, "src": []}
    if "company" not in fields and "dot_number" in fields:
        c = dot_company(fields["dot_number"]["value"])
        if c: fields["company"] = {"value": c, "conf": 0.8, "src": ["fmcsa-cache(" + ",".join(fields["dot_number"]["src"]) + ")"], "votes": 1}
    now = time.time()
    for f in fields:
        if f not in ps["arr"]: ps["arr"][f] = now
    return fields, per_cam, photos
def _v85_phantom(ps, fields):
    """v8.5 phantom exit pass: exit lane, members only .118 or .118+.66, no ID field at all, and every .118 type box < 0.15 of frame height
    (a far background vehicle in the .118 view, never at the gate). Tagged only; never deleted."""
    if ps.get("lane") != "exit" or not ps.get("members"): return None
    cams = set(m[0].split(".")[-1] for m in ps["members"])
    if not cams <= {"118", "66"} or "118" not in cams: return None
    if any(fields.get(k) for k in ("plate", "unit_number", "trailer_number", "trailer_plate", "dot_number", "company")): return None
    for ip, eid in ps["members"]:          # tightened: no member track may carry any raw ID read (P094 / P137 lost their .66 plate in fusion)
        rv = (camrec.get((ip, eid)) or {}).get("rec") or {}
        if any(rv.get(k) for k in ("plate", "unit_number", "trailer_number", "trailer_plate", "dot_number", "company")): return None
    hs = []
    for ip, eid in ps["members"]:
        if not ip.endswith(".118"): continue
        try: b = (json.load(open(os.path.join(MC, "cams", ip, "sources", eid + ".json"))).get("fields", {}).get("vehicle_type") or {}).get("box")
        except Exception: b = None
        if not b or len(b) != 4: return None          # no box -> not tagged (conservative)
        hs.append(b[3] - b[1])
    if hs and max(hs) < 0.15: return "v8.5 phantom: .118/.118+66 only, no ID fields, max .118 box height %.3f < 0.15" % max(hs)
    return None
def write(ps, status):
    if ps.get("merged_into"): return          # v6: a merged-away pass already has its "merged" record; never write an empty final after it
    fields, per_cam, photos = fuse(ps)
    try:
        for f_, v_ in _bf_fields(ps).items():
            if _bf_ok(fields, f_, v_): fields[f_] = v_          # backfill wins: never overwritten by fuse
    except Exception: pass
    try: _v7e_static(ps, fields)
    except Exception: pass
    _f4_tn0 = norm((fields.get("trailer_number") or {}).get("value"))
    try: _v7g_clean(ps, fields)
    except Exception as e: print(time.strftime("%H:%M:%S"), "v7g failed", type(e).__name__, e, flush=True)
    try: _v7i_cabrear(ps, fields)
    except Exception as e: print(time.strftime("%H:%M:%S"), "v7i failed", type(e).__name__, e, flush=True)
    try: _v8_final(ps, fields)
    except Exception as e: print(time.strftime("%H:%M:%S"), "v8 failed", type(e).__name__, e, flush=True)
    try: _v9_laredo(ps, fields)
    except Exception as e: print(time.strftime("%H:%M:%S"), "v9 failed", type(e).__name__, e, flush=True)
    try:
        _f4_tn1 = norm((fields.get("trailer_number") or {}).get("value"))
        if _f4_tn0 and not _f4_tn1: ps.setdefault("_f4_tn_dropped", set()).add(_f4_tn0)
        _f4_clean(ps, fields, ps.get("_f4_tn_dropped") or set())
    except Exception as e: print(time.strftime("%H:%M:%S"), "4field failed", type(e).__name__, e, flush=True)
    if not fields and status != "final": return
    lat = {f: round(ps["arr"][f] - ps["t0"], 1) for f in fields if f in ps["arr"]}
    lat_seen = {f: round(ps["arr"][f] - ps.get("seen", ps["t0"]), 1) for f in fields if f in ps["arr"]}
    cam_lat = {}
    for (ip, eid) in ps["members"]:
        o = camrec.get((ip, eid)) or {}
        for f, w in (o.get("arr") or {}).items():
            d = cam_lat.setdefault(ip, {}); d[f] = round(min(d.get(f, 1e9), w - ps["t0"]), 1)
    sig = json.dumps([status, {f: (x["value"], x["src"]) for f, x in fields.items()}, sorted(photos)], sort_keys=True)
    if sig == ps["written"]: return
    ps["written"] = sig
    rec = {"pass": ps["id"], "lane": ps["lane"], "start": dt.datetime.fromtimestamp(ps["t0"]).isoformat(timespec="seconds"), "status": status, "engine": "multicam-v1-server",
           "fields": fields, "cams": sorted(set(ip for ip, _ in ps["members"])), "members": [[ip, e] for ip, e in ps["members"]], "per_cam": per_cam, "photos": photos,
           "latency_from_first_seen_s": lat, "latency_from_seen_s": lat_seen, "cam_latency_s": cam_lat, "written": dt.datetime.now().isoformat(timespec="seconds"),
           "first_seen": dt.datetime.fromtimestamp(ps.get("seen", ps["t0"])).isoformat(timespec="seconds"),
           "last_seen": dt.datetime.fromtimestamp(ps.get("seen_last", ps["t0"])).isoformat(timespec="seconds"),
           "track_start": dt.datetime.fromtimestamp(ps["t0"]).isoformat(timespec="seconds"),
           "held_track": any((camrec.get(tuple(m)) or {}).get("held") for m in ps["members"])}
    if ps["lane"] == "exit" and ps["members"] and all(CAMS[m[0]]["role"] == "overview" for m in ps["members"]): rec["flags"] = ["exit-cam-missed"]
    try:
        _ph = _v85_phantom(ps, fields) if status == "final" else None
        if _ph:
            rec["phantom"] = True; rec["phantom_reason"] = _ph; rec["flags"] = sorted(set((rec.get("flags") or []) + ["phantom"]))
    except Exception as e: print(time.strftime("%H:%M:%S"), "v8.5 failed", type(e).__name__, e, flush=True)
    with open(OUT, "a") as f: f.write(json.dumps(rec, default=str) + "\n")
    ps["_rec"] = rec; PID2PASS[ps["id"]] = ps
changed_re = set()
def reassign_back():
    """A back-camera view can be reported before the cab of its own vehicle. Once a cab pass appears whose plate equals
    the back view's plate, move the back view there (a following car/van seen from behind belongs to its own pass)."""
    global changed_re
    for (bip, beid), bps in list(ev2pass.items()):
        bps = bps.get("merged_into") or bps
        if CAMS[bip]["role"] not in TRAILER_ROLES: continue
        bo = camrec.get((bip, beid))
        if not bo or bo.get("status") == "retracted": continue
        bp, btp = plates_of(bip, beid)
        vals = [x for x in (bp, btp) if x and len(x) >= 5]
        if not vals: continue
        bt0 = bo.get("t0", 0)
        here = False
        for m in bps["members"]:
            if CAMS[m[0]]["role"] in ("front", "lpv"):
                cp, _ = plates_of(*m)
                if cp and any(same("plate", cp, v) for v in vals): here = True
        if here: continue          # already with a cab of the same plate
        target = None
        for ps in passes:
            if ps.get("merged_into"): continue
            if ps is bps or ps["lane"] != bps["lane"]: continue
            if any(m[0] == bip for m in ps["members"]): continue
            hit = False
            for m in ps["members"]:
                if CAMS[m[0]]["role"] not in ("front", "lpv"): continue
                cp, _ = plates_of(*m)
                if cp and any(same("plate", cp, v) for v in vals): hit = True
            if not hit: continue
            ct = cab_time(ps)
            if not (-20 <= bt0 - ct <= 90): continue
            if target is None or abs(bt0 - ct) < abs(bt0 - cab_time(target)): target = ps
        if target is None: continue
        # already with the right vehicle if its own pass holds that plate
        bps["members"].remove((bip, beid)); target["members"].append((bip, beid)); ev2pass[(bip, beid)] = target
        target["last"] = time.time(); bps["last"] = time.time()
        changed_re.update({id(target), id(bps)})
        open(XM, "a").write(json.dumps({"t": time.time(), "a": bip, "b": target["id"], "field": "reassign_back_plate", "from": bps["id"]}) + "\n")

def _raw_plates(ip, eid):
    o = camrec.get((ip, eid)) or {}
    v = o.get("rec") or {}
    return [norm(x) for x in (v.get("plate"),) if x]
def samecam_dup(ps, ip, eid, t0):
    """fix 3: the same cab camera tracked one vehicle twice; join when a plate nearly matches and starts are within 15 s."""
    if CAMS[ip]["role"] not in ("front", "lpv"): return False
    mine = _raw_plates(ip, eid)
    if not mine: return False
    for m in ps["members"]:
        if m[0] != ip: continue
        ot = (camrec.get(tuple(m)) or {}).get("t0", 0)
        if abs(ot - t0) > 15: continue
        for a in mine:
            for b in _raw_plates(*m):
                if len(a) >= 5 and len(b) >= 5 and lev(a, b) <= 1: return True
    return False
def _merge_into(keep, drop, why):
    global changed_re
    for m in list(drop["members"]):
        if m not in keep["members"]: keep["members"].append(m)
        ev2pass[tuple(m)] = keep
    drop["members"] = []; drop["merged_into"] = keep; drop["closed"] = True
    keep["t0"] = min(keep["t0"], drop["t0"]); keep["ta0"] = min(keep.get("ta0", keep["t0"]), drop.get("ta0", drop["t0"]))
    keep["seen"] = min(keep.get("seen", keep["t0"]), drop.get("seen", drop["t0"]))
    keep["seen_last"] = max(keep.get("seen_last", keep["t0"]), drop.get("seen_last", drop["t0"]))
    keep["last"] = time.time(); changed_re.add(id(keep)); changed_re.add(id(drop))
    try:
        with open(OUT, "a") as f_:
            f_.write(json.dumps({"pass": drop["id"], "lane": drop["lane"], "start": dt.datetime.fromtimestamp(drop["t0"]).isoformat(timespec="seconds"), "status": "merged", "merged_into": keep["id"], "engine": "multicam-v1-server", "fields": {}, "cams": [], "members": [], "per_cam": {}, "photos": {}, "written": dt.datetime.now().isoformat(timespec="seconds")}) + "\n")
    except Exception: pass
    open(XM, "a").write(json.dumps({"t": time.time(), "a": drop["id"], "b": keep["id"], "field": why}) + "\n")
def fold_withdrawn():
    """fix 2: a track withdrawn as 'same vehicle as X' belongs to X's pass; a pass made only of withdrawn tracks is hidden."""
    for (ip, eid), o in list(camrec.items()):
        tgt = o.get("dup_of")
        if not tgt: continue
        a = ev2pass.get((ip, eid)); b = ev2pass.get((ip, tgt))
        if a is None or b is None: continue
        a = a.get("merged_into") or a; b = b.get("merged_into") or b
        if a is b: continue
        if not a["members"]: continue
        _merge_into(b, a, "fold_withdrawn_dup")
        ALIAS[a["id"]] = b["id"]
    for ps in passes:
        if ps.get("merged_into") or not ps["members"] or ps.get("hidden_withdrawn"): continue
        if all((camrec.get(tuple(m)) or {}).get("status") in ("retracted", "retracted_dup") for m in ps["members"]):
            ps["hidden_withdrawn"] = True
            try:
                with open(OUT, "a") as f_:
                    f_.write(json.dumps({"pass": ps["id"], "lane": ps["lane"], "start": dt.datetime.fromtimestamp(ps["t0"]).isoformat(timespec="seconds"), "status": "merged", "engine": "multicam-v1-server", "fields": {}, "cams": [], "members": [], "per_cam": {}, "photos": {}, "written": dt.datetime.now().isoformat(timespec="seconds")}) + "\n")
            except Exception: pass
def _pass_plates(ps, roles):
    out = []
    for m in ps["members"]:
        if CAMS[m[0]]["role"] not in roles: continue
        o = camrec.get(tuple(m)) or {}
        if o.get("status") == "retracted" or _pconf(o.get("rec")) < 0.4: continue
        v = o.get("rec") or {}
        if v.get("plate"): out.append(norm(v["plate"]))
    return out
def merge_waiting():
    """fix 4: a vehicle waiting at the gate can be tracked early by one camera. Join passes of one lane within 120 s when
    the back/side plate of one nearly equals the plate of the other (or equals it), unless confident cab plates differ."""
    ps_list = [ps for ps in passes if ps["members"] and not ps.get("merged_into")]
    for i, a in enumerate(ps_list):
        if not a["members"]: continue
        for b in ps_list[i + 1:]:
            if not b["members"] or a["lane"] != b["lane"] or b.get("merged_into"): continue
            if abs(a["t0"] - b["t0"]) > 120: continue
            ca, cb = cab_plates(a), cab_plates(b)
            if ca and cb and not any(same("plate", x, y) for x in ca for y in cb): continue
            back_a = _pass_plates(a, ("rear", "overview", "side")); back_b = _pass_plates(b, ("rear", "overview", "side"))
            all_a = _pass_plates(a, ("front", "lpv", "rear", "overview", "side")); all_b = _pass_plates(b, ("front", "lpv", "rear", "overview", "side"))
            hit = any(len(x) >= 5 and len(y) >= 5 and lev(x, y) <= 1 for x in back_a for y in all_b) or                   any(len(x) >= 5 and len(y) >= 5 and lev(x, y) <= 1 for x in back_b for y in all_a)
            if not hit: continue
            cams_a = {m[0] for m in a["members"] if CAMS[m[0]]["role"] in ("front", "lpv")}
            cams_b = {m[0] for m in b["members"] if CAMS[m[0]]["role"] in ("front", "lpv")}
            if cams_a & cams_b and not (ca and cb): continue
            keep, drop = (a, b) if a["t0"] <= b["t0"] else (b, a)
            _merge_into(keep, drop, "merge_waiting")
            if drop is a: break
def _near_plates(ps):
    out = []
    for m in ps["members"]:
        if CAMS[m[0]]["role"] not in ("front", "lpv"): continue      # side-camera reads are weak; front/lpv only
        o = camrec.get(tuple(m)) or {}
        if o.get("status") in ("retracted", "retracted_dup"): continue
        p = norm((o.get("rec") or {}).get("plate"))
        if len(p) >= 6: out.append((p, _pconf(o.get("rec"))))
    return out
def _pass_small(ps):
    recs = [(camrec.get(tuple(m)) or {}) for m in ps["members"]]
    recs = [o.get("rec") for o in recs if o.get("status") not in ("retracted", "retracted_dup")]
    return bool(recs) and all(small_record(r_) for r_ in recs)
def merge_near_split():
    """Same lane, starts within 20 s, both small vehicles, plates 2 characters apart (OCR variants such as BIRDTI1 / BIRDI11),
    at least one read weak (< 0.5): one vehicle tracked twice -> one pass."""
    ps_list = [ps for ps in passes if ps["members"] and not ps.get("merged_into")]
    for i, a in enumerate(ps_list):
        if not a["members"] or a.get("merged_into"): continue
        for b in ps_list[i + 1:]:
            if not b["members"] or b.get("merged_into") or a["lane"] != b["lane"]: continue
            if abs(a["t0"] - b["t0"]) > 20: continue
            if not (_pass_small(a) and _pass_small(b)): continue
            pa, pb = _near_plates(a), _near_plates(b)
            # confident front/lpv plates that disagree (> 2 apart) = two different vehicles
            sa = [x for x, c in pa if c >= 0.5]; sb = [y for y, c in pb if c >= 0.5]
            if sa and sb and not any(lev(x, y) <= 2 for x in sa for y in sb): continue
            hit = any(lev(x, y) <= 2 and (cx < 0.5 or cy < 0.5) for x, cx in pa for y, cy in pb)
            if not hit: continue
            keep, drop = (a, b) if a["t0"] <= b["t0"] else (b, a)
            _merge_into(keep, drop, "merge_near_split")
            if drop is a: break
def _cam_conf_plates(ps, ip):
    out = []
    for m in ps["members"]:
        if m[0] != ip: continue
        o = camrec.get(tuple(m)) or {}
        if o.get("status") in ("retracted", "retracted_dup"): continue
        p = norm((o.get("rec") or {}).get("plate"))
        if len(p) >= 5 and _pconf(o.get("rec")) >= 0.5: out.append(p)
    return out
def _any_plates(ps):
    out = []
    for m in ps["members"]:
        o = camrec.get(tuple(m)) or {}
        if o.get("status") in ("retracted", "retracted_dup"): continue
        for k in ("plate",):
            p = norm((o.get("rec") or {}).get(k))
            if len(p) >= 5 and _pconf(o.get("rec")) >= 0.4: out.append(p)
    return out
def merge_dup_track():
    """One vehicle tracked twice by the same cab camera: two passes of one lane, starts within 45 s, that share a cab camera.
    Join when (a) both passes carry the same plate (lev <= 1) and the shared camera's track in one of them has no confident plate
    (CWMT647), or (b) the shared camera read plates 1 character apart and the other cab camera / side agrees with one of them
    (DHCN275 / DBCN275)."""
    ps_list = [ps for ps in passes if ps["members"] and not ps.get("merged_into")]
    for i, a in enumerate(ps_list):
        if not a["members"] or a.get("merged_into"): continue
        for b in ps_list[i + 1:]:
            if not b["members"] or b.get("merged_into") or a["lane"] != b["lane"]: continue
            if abs(a["t0"] - b["t0"]) > 45: continue
            shared = {m[0] for m in a["members"] if CAMS[m[0]]["role"] in ("front", "lpv")} & {m[0] for m in b["members"] if CAMS[m[0]]["role"] in ("front", "lpv")}
            if not shared: continue
            pa, pb = _any_plates(a), _any_plates(b)
            if not pa or not pb: continue
            same_plate = any(lev(x, y) <= 1 for x in pa for y in pb)
            hit = False
            for ip in shared:
                ca, cb = _cam_conf_plates(a, ip), _cam_conf_plates(b, ip)
                if same_plate and (not ca or not cb): hit = True
                if ca and cb and all(lev(x, y) == 1 for x in ca for y in cb) and any(lev(x, y) <= 1 for x in pa for y in pb):
                    # the other views must not contradict: every other confident plate is within 1 of one shared-camera read
                    others = [p for p in pa + pb if p not in ca + cb]
                    if all(any(lev(p, q) <= 1 for q in ca + cb) for p in others): hit = True
            if not hit: continue
            # confident plates more than 1 apart anywhere = different vehicles
            if any(lev(x, y) > 1 for x in pa for y in pb): continue
            keep, drop = (a, b) if a["t0"] <= b["t0"] else (b, a)
            _merge_into(keep, drop, "merge_dup_track"); ALIAS[drop["id"]] = keep["id"]
            if drop is a: break
def _cab_plate_set(ps):
    out = set()
    for m in ps["members"]:
        if CAMS[m[0]]["role"] not in ("front", "lpv"): continue
        o = camrec.get(tuple(m)) or {}
        if o.get("status") in ("retracted", "retracted_dup"): continue
        p = norm((o.get("rec") or {}).get("plate"))
        if len(p) >= 5 and _pconf(o.get("rec")) >= 0.5: out.add(p)
    return out
def _cab_has_blank_track(ps, ip):
    for m in ps["members"]:
        if m[0] != ip: continue
        o = camrec.get(tuple(m)) or {}
        if o.get("status") in ("retracted", "retracted_dup"): continue
        if not norm((o.get("rec") or {}).get("plate")): return True
    return False
def merge_dup_track():
    """CWMT647: one small vehicle tracked twice by the same cab camera. Two passes of one lane whose starts are within 12 s,
    whose cab cameras read exactly the same plate, that share a cab camera, where that camera's track in one pass never got a plate."""
    ps_list = [ps for ps in passes if ps["members"] and not ps.get("merged_into")]
    for i, a in enumerate(ps_list):
        if not a["members"] or a.get("merged_into"): continue
        for b in ps_list[i + 1:]:
            if not b["members"] or b.get("merged_into") or a["lane"] != b["lane"]: continue
            if abs(a["t0"] - b["t0"]) > 12: continue
            pa, pb = _cab_plate_set(a), _cab_plate_set(b)
            if not pa or not pb or not (pa & pb): continue
            if len(pa | pb) > 1 and not all(lev(x, y) <= 0 for x in pa for y in pb): continue
            shared = {m[0] for m in a["members"] if CAMS[m[0]]["role"] in ("front", "lpv")} & {m[0] for m in b["members"] if CAMS[m[0]]["role"] in ("front", "lpv")}
            if not any(_cab_has_blank_track(a, ip) or _cab_has_blank_track(b, ip) for ip in shared): continue
            keep, drop = (a, b) if a["t0"] <= b["t0"] else (b, a)
            _merge_into(keep, drop, "merge_dup_track")
            if drop is a: break
def cab_plates(ps):
    out = []
    for m in ps["members"]:
        if CAMS[m[0]]["role"] in ("front", "lpv"):
            cp, _ = plates_of(*m)
            if cp and len(cp) >= 5: out.append(cp)
    return out
def merge_same_plate():
    """Two passes of one lane whose cab cameras read the same plate within the pass window are one vehicle
    (e.g. the plate camera and the front camera were split because a back view arrived between them)."""
    global changed_re
    W = 45.0
    ps_list = [ps for ps in passes if ps["members"] and not ps.get("merged_into")]
    for i, a in enumerate(ps_list):
        if not a["members"]: continue
        for b in ps_list[i + 1:]:
            if not b["members"] or a["lane"] != b["lane"]: continue
            pa, pb = cab_plates(a), cab_plates(b)
            if not pa or not pb: continue
            if not any(same("plate", x, y) for x in pa for y in pb): continue
            if abs(cab_time(a) - cab_time(b)) > W: continue
            cams_a = {m[0] for m in a["members"] if CAMS[m[0]]["role"] in ("front", "lpv")}
            cams_b = {m[0] for m in b["members"] if CAMS[m[0]]["role"] in ("front", "lpv")}
            if cams_a & cams_b: continue      # same cab camera twice: a second visit / second track, keep apart
            keep, drop = (a, b) if a["t0"] <= b["t0"] else (b, a)
            for m in list(drop["members"]):
                keep["members"].append(m); ev2pass[tuple(m)] = keep
            drop["members"] = []; drop["merged_into"] = keep; drop["closed"] = True
            try:
                with open(OUT, "a") as f_:
                    f_.write(json.dumps({"pass": drop["id"], "lane": drop["lane"], "start": dt.datetime.fromtimestamp(drop["t0"]).isoformat(timespec="seconds"), "status": "merged", "merged_into": keep["id"], "engine": "multicam-v1-server", "fields": {}, "cams": [], "members": [], "per_cam": {}, "photos": {}, "written": dt.datetime.now().isoformat(timespec="seconds")}) + "\n")
            except Exception: pass
            keep["t0"] = min(keep["t0"], drop["t0"]); keep["ta0"] = min(keep.get("ta0", keep["t0"]), drop.get("ta0", drop["t0"]))
            keep["seen"] = min(keep.get("seen", keep["t0"]), drop.get("seen", drop["t0"]))
            keep["seen_last"] = max(keep.get("seen_last", keep["t0"]), drop.get("seen_last", drop["t0"]))
            keep["last"] = time.time()
            changed_re.add(id(keep))
            open(XM, "a").write(json.dumps({"t": time.time(), "a": drop["id"], "b": keep["id"], "field": "merge_same_plate"}) + "\n")
            if drop is a: break

# ---- v5 grouping (20:55 ET): look-alike plates, ID joins, late trailer views, mixed-pass split ----
_LOOK = str.maketrans({"D": "0", "O": "0", "B": "8", "G": "8", "S": "5", "M": "H"})
def canon(s): return norm(s).translate(_LOOK)
def look_same(a, b):
    """same plate allowing look-alike characters (0/D, 8/B, B/G, 5/S, H/M), a dropped edge character, or one other difference (6+ chars)"""
    a, b = norm(a), norm(b)
    if len(a) < 5 or len(b) < 5: return False
    ca, cb = canon(a), canon(b)
    if ca == cb: return True
    if len(ca) != len(cb) and (ca in cb or cb in ca): return True
    if len(ca) == len(cb) and len(ca) >= 6:
        d = [(x, y) for x, y in zip(ca, cb) if x != y]
        return len(d) == 1 and not (d[0][0].isdigit() and d[0][1].isdigit())   # BZ79387 / BZ79384 are two vehicles
    return False
def id_close(a, b):
    """same unit / trailer number allowing one character (never a digit-for-digit change: MW7103 vs MW7107 are two trucks)"""
    a, b = canon(a), canon(b)
    if len(a) < 4 or len(b) < 4: return False
    if a == b: return True
    if min(len(a), len(b)) >= 5 and len(a) != len(b) and (a in b or b in a): return True
    if len(a) == len(b) and len(a) >= 5:
        d = [(x, y) for x, y in zip(a, b) if x != y]
        return len(d) == 1 and not (d[0][0].isdigit() and d[0][1].isdigit())
    return False
def _v5_live(o): return bool(o) and o.get("status") not in ("retracted", "retracted_dup")
def _v5_cab_conf(ps):
    out = []
    for m in ps["members"]:
        if CAMS[m[0]]["role"] not in ("front", "lpv"): continue
        o = camrec.get(tuple(m))
        if not _v5_live(o): continue
        p = norm((o.get("rec") or {}).get("plate"))
        if len(p) >= 5 and _pconf(o.get("rec")) >= 0.5: out.append(p)
    return out
def _v5_plates(ps):
    out = []
    for m in ps["members"]:
        o = camrec.get(tuple(m))
        if not _v5_live(o): continue
        p = norm((o.get("rec") or {}).get("plate"))
        if len(p) >= 5: out.append((p, _pconf(o.get("rec")), CAMS[m[0]]["role"] in ("front", "lpv")))
    return out
def _v5_ids(ps):
    out = []; bog = set(norm(x) for x in CFG.get("bogus_ids", ["1680", "1500"]))
    for m in ps["members"]:
        o = camrec.get(tuple(m))
        if not o or o.get("status") == "retracted": continue
        v = o.get("rec") or {}
        for f in ("unit_number", "trailer_number"):
            x = norm(v.get(f))
            if len(x) < 4 or x in bog or not re.search(r"\d", x): continue
            try:
                if clock_read(m[0], m[1], f, v.get(f)): continue
            except Exception: pass
            out.append(x)
    return out
def _v5_first(ps): return min([(camrec.get(tuple(m)) or {}).get("t0", ps["t0"]) for m in ps["members"]] or [ps["t0"]])
def _v5_last(ps): return max([(camrec.get(tuple(m)) or {}).get("t0", ps["t0"]) for m in ps["members"]] or [ps["t0"]])
def _v5_agree(pa, pb):
    return all(any(look_same(x, y) for y in pb) for x in pa) and all(any(look_same(x, y) for x in pa) for y in pb)
def _v5_cab_members(ps): return [m for m in ps["members"] if CAMS[m[0]]["role"] in ("front", "lpv")]
def _v5_trailer_view(ps):
    """a pass that is only a trailer/back/side view: no cab track with a plate or unit, and a non-small trailer-camera track with an ID"""
    for m in _v5_cab_members(ps):
        v = (camrec.get(tuple(m)) or {}).get("rec") or {}
        if norm(v.get("plate")) or norm(v.get("unit_number")): return False
    for m in ps["members"]:
        if CAMS[m[0]]["role"] not in TRAILER_ROLES or is_small(*m): continue
        v = (camrec.get(tuple(m)) or {}).get("rec") or {}
        if norm(v.get("trailer_number")) or norm(v.get("unit_number")) or len(norm(v.get("plate"))) >= 5 or v.get("company"): return True
    return False
def _v5_between(a, b, t_lo, t_hi, trucks=False):
    """another vehicle passed between: a confident cab plate matching neither pass (or, for trailer views, any articulated cab)"""
    pool = [p for p, c, k in _v5_plates(a) + _v5_plates(b)]
    for c in passes:
        if c is a or c is b or c.get("merged_into") or not c["members"] or c["lane"] != a["lane"]: continue
        if not _v5_cab_members(c): continue
        ct = cab_time(c)
        if not (t_lo + 1 < ct < t_hi - 1): continue
        cp = _v5_cab_conf(c)
        if cp and not any(look_same(x, y) for x in cp for y in pool): return True
        if trucks and pass_articulated(c) and (cp or any(norm(((camrec.get(tuple(m)) or {}).get("rec") or {}).get("unit_number")) for m in c["members"])): return True
    return False
V5_JOIN_S = 180.0
def merge_split_v5():
    ps_list = sorted([ps for ps in passes if ps["members"] and not ps.get("merged_into")], key=_v5_first)
    for i, a in enumerate(ps_list):
        if not a["members"] or a.get("merged_into"): continue
        for b in ps_list[i + 1:]:
            if not a["members"] or a.get("merged_into"): break
            if not b["members"] or b.get("merged_into") or b["lane"] != a["lane"]: continue
            fb = _v5_first(b)
            if fb - _v5_last(a) > V5_JOIN_S: continue
            ca, cb = _v5_cab_conf(a), _v5_cab_conf(b)
            if ca and cb and not _v5_agree(ca, cb): continue        # confident cab plates truly differ: never join
            if (ca and not _v5_agree(ca, ca)) or (cb and not _v5_agree(cb, cb)): continue   # a mixed pass never absorbs more
            pa, pb = _v5_plates(a), _v5_plates(b)
            why = None
            if any(look_same(x, y) and max(cx, cy) >= 0.5 and (kx or ky) for x, cx, kx in pa for y, cy, ky in pb): why = "v5_plate"
            if not why:
                ia, ib = _v5_ids(a), _v5_ids(b)
                if any(id_close(x, y) for x in ia for y in ib): why = "v5_id"
                elif any(look_same(x, p) for x in ia for p, c, k in pb if c >= 0.5 and k) or any(look_same(x, p) for x in ib for p, c, k in pa if c >= 0.5 and k): why = "v5_unit_is_plate"
            trucks = False
            if not why and pass_articulated(a) and _v7_truck_cab(a) and not _v7_cab_identified(b) and _v5_trailer_view(b) and _v5_identified(a):
                lim = 90.0 if any(CAMS[m[0]]["role"] == "overview" for m in b["members"]) else 60.0   # side +3 s median, rear -14..0 s, overview slower
                if 0 <= fb - cab_time(a) <= lim: why = "v5_trailer_view"; trucks = True
            if not why: continue
            if _v5_between(a, b, cab_time(a) if _v5_cab_members(a) else _v5_first(a), fb, trucks): continue
            if why == "v5_trailer_view" and _v7_between_vehicle(a, b, cab_time(a) if _v5_cab_members(a) else _v5_first(a), fb): continue
            if why == "v5_trailer_view" and (_v7_trailer_conflict(a, b) or _v7_other_cab_near(a, b)): continue
            if any(plate_conflict(a, *m) for m in b["members"]): continue
            _merge_into(a, b, why); ALIAS[b["id"]] = a["id"]
_SPLIT_TRIED = set()
def split_mixed():
    """a pass whose cab cameras read two truly different confident plates holds two vehicles: move the minority plate's tracks
    to the pass of that plate (CPYM803 / GVVA762, DEZF170 / CLBV073)"""
    global changed_re
    for ps in list(passes):
        if ps.get("merged_into") or len(ps["members"]) < 2: continue
        cab = []
        for m in ps["members"]:
            if CAMS[m[0]]["role"] not in ("front", "lpv"): continue
            o = camrec.get(tuple(m))
            if not _v5_live(o): continue
            p = norm((o.get("rec") or {}).get("plate"))
            if len(p) >= 5 and _pconf(o.get("rec")) >= 0.5: cab.append((tuple(m), p, o.get("t0", ps["t0"])))
        if len(cab) < 2: continue
        clusters = []
        for x in cab:
            for c in clusters:
                if look_same(c[0][1], x[1]): c.append(x); break
            else: clusters.append([x])
        if len(clusters) < 2: continue
        def _sup(c):
            n = 0
            for m in ps["members"]:
                if tuple(m) in [x[0] for x in c]: continue
                o = camrec.get(tuple(m))
                if not o or o.get("status") == "retracted": continue
                p = norm((o.get("rec") or {}).get("plate")); cab_ = CAMS[m[0]]["role"] in ("front", "lpv")
                if len(p) >= 5 and _pconf(o.get("rec")) >= (0.3 if cab_ else 0.5) and look_same(p, c[0][1]): n += 1   # weak / withdrawn cab reads and side reads support a plate
            return n
        keep = max(clusters, key=lambda c: (len(c) + 0.5 * _sup(c), -min(t for _, _, t in c)))
        for c in clusters:
            if c is keep: continue
            if any(m in _SPLIT_TRIED for m, _, _ in c): continue      # split once per track: never ping-pong with merge_same_plate
            cp = c[0][1]; ct = min(t for _, _, t in c); tgt = None
            for q in passes:
                if q is ps or q.get("merged_into") or not q["members"] or q["lane"] != ps["lane"]: continue
                qc = _v5_cab_conf(q)
                if qc and not all(look_same(x, cp) for x in qc): continue
                qw = [p for p, c_, k in _v5_plates(q) if k and c_ >= 0.4]
                if not any(look_same(x, cp) for x in qw): continue
                if abs(cab_time(q) - ct) > 60: continue
                if tgt is None or abs(cab_time(q) - ct) < abs(cab_time(tgt) - ct): tgt = q
            if tgt is None:
                # two strong, truly different cab plates and no pass for the second one: it starts its own pass
                cc = [_pconf((camrec.get(m) or {}).get("rec")) for m, _, _ in c + keep]
                if min(cc) < 0.85 or len(cp) < 6 or len(keep[0][1]) < 6: continue
                pid_n[0] += 1
                tgt = {"id": dt.datetime.fromtimestamp(ct).strftime("%Y%m%d-%H%M%S") + "-%s-P%03d" % (ps["lane"][:2].upper(), pid_n[0] % 1000), "lane": ps["lane"], "t0": ct, "members": [],
                       "closed": ps["closed"], "last": time.time(), "arr": {}, "written": None, "ta0": ct, "seen": ct, "seen_last": ct}
                passes.append(tgt)
            movers = [m for m, _, _ in c]
            _SPLIT_TRIED.update(movers)
            for m in ps["members"]:
                m = tuple(m)
                if CAMS[m[0]]["role"] in ("front", "lpv") or m in movers: continue
                o = camrec.get(m)
                if not _v5_live(o): continue
                p = norm((o.get("rec") or {}).get("plate"))
                if len(p) >= 5 and _pconf(o.get("rec")) >= 0.5 and look_same(p, cp) and not any(look_same(p, k[1]) for k in keep): movers.append(m)
            ps["members"] = [x for x in ps["members"] if tuple(x) not in movers]
            for m in movers:
                tgt["members"].append(m); ev2pass[m] = tgt
            tgt["last"] = ps["last"] = time.time(); changed_re.update({id(tgt), id(ps)})
            open(XM, "a").write(json.dumps({"t": time.time(), "a": ps["id"], "b": tgt["id"], "field": "v5_split_mixed", "moved": [list(m) for m in movers]}) + "\n")
def side_fix_v5():
    """the side camera (.5, about +3 s after the front camera) sometimes lands on the next vehicle's pass: move a side view
    whose own confident plate read matches another pass's cab plate (track start within -10..+20 s of that cab)"""
    global changed_re
    for ps in list(passes):
        if ps.get("merged_into"): continue
        mine = _v5_cab_conf(ps)
        for m in list(ps["members"]):
            m = tuple(m)
            role_ = CAMS[m[0]]["role"]
            if role_ not in ("side", "rear"): continue
            lo, hi = (-10, 20) if role_ == "side" else (-60, 15)   # measured: side +3 s median (p90 +8), rear -14 s median (p10 -53)
            o = camrec.get(m)
            if not _v5_live(o): continue
            p = norm((o.get("rec") or {}).get("plate"))
            if len(p) < 5 or _pconf(o.get("rec")) < 0.5 or any(look_same(p, q) for q in mine): continue
            v_ = o.get("rec") or {}
            own = [norm(v_.get(f)) for f in ("unit_number", "trailer_number") if len(norm(v_.get(f))) >= 4]
            others = _v5_ids({"members": [x for x in ps["members"] if tuple(x) != m]})
            if own and any(id_close(x, y) for x in own for y in others): continue   # its unit / trailer number ties it to this pass (0FB738 rear MW7209)
            tgt = None
            for q in passes:
                if q is ps or q.get("merged_into") or not q["members"] or q["lane"] != ps["lane"]: continue
                qc = _v5_cab_conf(q)
                if not qc or not all(look_same(x, p) for x in qc): continue
                d = o.get("t0", 0) - cab_time(q)
                if lo <= d <= hi and (tgt is None or abs(d) < abs(o.get("t0", 0) - cab_time(tgt))): tgt = q
            if tgt is None: continue
            ps["members"] = [x for x in ps["members"] if tuple(x) != m]; tgt["members"].append(m); ev2pass[m] = tgt
            tgt["last"] = ps["last"] = time.time(); changed_re.update({id(tgt), id(ps)})
            open(XM, "a").write(json.dumps({"t": time.time(), "a": ps["id"], "b": tgt["id"], "field": "v5_side_fix", "moved": list(m)}) + "\n")
def _v7_truck_cab(ps):
    """v7: the cab pass is a truck/bus by its own identified cab tracks (a car pass with a stray blank 'truck' track is not: DDBT074 P911)"""
    ids = []
    for m in _v5_cab_members(ps):
        o = camrec.get(tuple(m)) or {}
        if o.get("status") == "retracted": continue
        v = o.get("rec") or {}
        if norm(v.get("plate")) or norm(v.get("unit_number")): ids.append((m, v))
    if not ids: return pass_articulated(ps)
    for m, v in ids:
        if norm(v.get("unit_number")): return True
        if vtype_of(*m) in ("truck", "bus") and not small_record(v): return True
        if vtype_of(*m) in ("truck", "bus") and norm(v.get("unit_number")): return True
    return False
def _v7_between_vehicle(a, b, t_lo, t_hi):
    """v7: another vehicle between the cab and its trailer view: a pass with a cab-camera track typed truck/bus, or any confident cab plate"""
    for c in passes:
        if c is a or c is b or c.get("merged_into") or not c["members"] or c["lane"] != a["lane"]: continue
        cab = _v5_cab_members(c)
        if not cab: continue
        ct = cab_time(c)
        if not (t_lo + 1 < ct < t_hi - 1): continue
        if _v5_cab_conf(c): return True
        if any(_v5_ids(x) for x in (a, b)) and _v5_ids(c): return True      # an identified truck between (P141 MW7103 between bobtail P140 and P146)
    return False
def _v7_trailer_ids(ps):
    """v7c: confident trailer plates / trailer numbers read by trailer-role cameras of the pass"""
    tp, tn = set(), set()
    for m in ps["members"]:
        if CAMS[m[0]]["role"] not in ("rear", "overview"): continue   # side camera plates are cab/door reads
        o = camrec.get(tuple(m))
        if not o or o.get("status") in ("retracted", "retracted_dup"): continue
        v = o.get("rec") or {}
        if is_small(*m): continue
        p = norm(v.get("plate"))
        if len(p) >= 5 and _pconf(v) >= 0.5: tp.add(p)
    return tp, tn
def _v7_trailer_conflict(a, b):
    """v7c: both passes carry trailer plates (or trailer numbers) and none agree: different trailers (0GW100 5204529 vs V29335)"""
    ta, na = _v7_trailer_ids(a); tb, nb = _v7_trailer_ids(b)
    if ta and tb and not any(same("plate", x, y) for x in ta for y in tb): return True
    return False
def _v7_front_members(ps): return [m for m in ps["members"] if CAMS[m[0]]["role"] == "front"]
def _v7_other_cab_near(a, b):
    """v7c: b has its own front-camera track and another identified cab starts within 6 s of b: b belongs to that cab (MW7135 P089 next to CRE897)"""
    if not _v7_front_members(b): return False
    fb = _v5_first(b)
    for c in passes:
        if c is a or c is b or c.get("merged_into") or not c["members"] or c["lane"] != b["lane"]: continue
        if not _v5_cab_conf(c): continue
        if abs(_v5_first(c) - fb) <= 6.0: return True
    return False
def _v7_cab_identified(ps):
    """v7: the pass has a cab-camera track with a plate or unit (blank .131 tracks next to a .4 trailer view do not count)"""
    for m in _v5_cab_members(ps):
        o = camrec.get(tuple(m)) or {}
        if o.get("status") in ("retracted",): continue
        v = o.get("rec") or {}
        if norm(v.get("plate")) or norm(v.get("unit_number")): return True
    return False
def _v5_identified(ps):
    if _v5_cab_conf(ps): return True
    return any(norm(((camrec.get(tuple(m)) or {}).get("rec") or {}).get("unit_number")) for m in _v5_cab_members(ps))
def _v5_side_ok(ps, m):
    o = camrec.get(tuple(m))
    if not _v5_live(o): return False
    p = norm((o.get("rec") or {}).get("plate"))
    return bool(p) and any(look_same(p, q) for q in _v5_cab_conf(ps))

# ---- late results / restarts: remember finished passes (KEEP_S) and rebuild that memory from events.jsonl at startup ----
KEEP_S = 900.0          # finished passes stay in memory 15 min (late .4/.66/.5 finals arrive up to ~14 min after the pass)
ALIAS = {}              # merged-away pass id -> kept pass id
RECENT = {}             # pass id -> stored record of a pass dropped from memory (late result -> fold into it, never a new pass)
PID2PASS = {}           # pass id -> live pass object
def _remember(ps):
    rec = ps.get("_rec")
    if rec and ps.get("members"): RECENT[ps["id"]] = {"rec": rec, "members": [tuple(m) for m in ps["members"]], "lane": ps["lane"], "t0": ps["t0"]}
def _apply_cam_line(ip, r):
    """Same camera-record update as poll(), without assigning to a pass."""
    eid = r.get("event"); st = r.get("status") or "final"
    if not eid: return None
    if r.get("source") == "backfill": _bfcam_add(ip, r)
    try: t0 = dt.datetime.fromisoformat(r["start"]).timestamp()
    except Exception: t0 = time.time()
    o = camrec.setdefault((ip, eid), {"rec": {}, "status": st, "t0": t0})
    if o["status"] == "final" and st == "provisional": return None
    if st == "retracted":
        _m = re.search(r"same vehicle as (\S+)", str(r.get("reason") or ""))
        if _m: o["dup_of"] = _m.group(1)
    if st == "retracted" and o.get("rec"):
        _rv = r.get("vehicle") or {}
        _dup = "same vehicle as" in str(r.get("reason") or "")
        if _dup and any(_rv.get(k) for k in ("plate", "unit_number", "trailer_number", "trailer_plate", "dot_number", "company")):
            # v7h: keep the withdrawn duplicate's own final read
            _m = dict(o.get("rec") or {})
            for _k, _v in _rv.items():
                if _v not in (None, "", []): _m[_k] = _v
            o["rec"] = _m; o["status"] = "retracted_dup"
        else:
            o["status"] = "retracted_dup" if any((o["rec"] or {}).get(k) for k in ("plate", "unit_number", "trailer_number", "dot_number")) else "retracted"
            if o["status"] == "retracted": o["rec"] = r.get("vehicle") or o["rec"]
    else:
        _v84_hist(o); o["rec"] = r.get("vehicle") or {}; o["status"] = st
    t_seen, held = seen_time(r, t0, time.time())
    if t_seen is not None:
        o["t_seen"] = min(o.get("t_seen", t_seen), t_seen); o["held"] = bool(held)
    if o.get("held") and o.get("t_seen"): o["ta"] = o["t_seen"]
    else: o["ta"] = t0
    o["t0"] = t0
    o["open"] = st in ("arriving", "provisional")
    oo = LANE_OPEN.setdefault(CAMS[ip]["lane"], set())
    if o["open"]: oo.add((ip, eid))
    else: oo.discard((ip, eid))
    return o
def restore_state():
    """Rebuild recent passes (last KEEP_S) and their camera records from events.jsonl + the camera files, so a fuse
    restart does not start a new pass for a late result of a pass written before the restart (0GW100, CE37455)."""
    now = time.time(); last = {}; order = []
    try:
        with open(OUT, encoding="utf-8", errors="replace") as f:
            for l in f:
                try: r = json.loads(l)
                except Exception: continue
                p = r.get("pass")
                if r.get("source") == "backfill": _bf_add(r); continue
                if p: last[p] = r
    except Exception as e:
        print(time.strftime("%H:%M:%S"), "restore: cannot read events.jsonl", type(e).__name__, flush=True); return
    keep = {}
    for p, r in last.items():
        try: n = int(p.rsplit("-P", 1)[1]); pid_n[0] = max(pid_n[0], n)
        except Exception: pass
        if r.get("status") == "merged" or not r.get("members"): continue
        if not any(CAMS.get(m[0], {}).get("active", True) for m in r["members"]): continue   # Laredo switch: never restore old Brampton passes
        try: w = dt.datetime.fromisoformat(r["written"]).timestamp()
        except Exception: continue
        if now - w > KEEP_S: continue
        keep[p] = r
    members = set(tuple(m) for r in keep.values() for m in r["members"])
    for ip in CAMS:
        try:
            with open(src_path(ip), encoding="utf-8", errors="replace") as f:
                for l in f:
                    try: r = json.loads(l)
                    except Exception: continue
                    if (ip, r.get("event")) in members: _apply_cam_line(ip, r)
        except Exception: pass
    n_ok = 0
    for p, r in sorted(keep.items(), key=lambda kv: kv[1].get("start", "")):
        ms = [tuple(m) for m in r["members"] if tuple(m) in camrec]
        if not ms: continue
        t0 = min(camrec[m].get("t0", now) for m in ms)
        ta = [camrec[m].get("ta", camrec[m].get("t0", t0)) for m in ms]
        seen = [camrec[m].get("t_seen") or camrec[m].get("ta", t0) for m in ms]
        try: w = dt.datetime.fromisoformat(r["written"]).timestamp()
        except Exception: w = now
        ps = {"id": p, "lane": r.get("lane"), "t0": t0, "members": list(ms), "closed": r.get("status") == "final", "last": w,
              "arr": {}, "written": None, "ta0": min(ta), "seen": min(seen), "seen_last": max(ta), "_rec": r, "restored": True}
        passes.append(ps); PID2PASS[p] = ps
        for m in ms: ev2pass[m] = ps
        n_ok += 1
    print(time.strftime("%H:%M:%S"), "restored %d recent passes (%d camera records) from events.jsonl" % (n_ok, len(camrec)), flush=True)


# ---- backfill (OCR job, source=backfill): append-only field corrections; fuse never overwrites them ----
BACKFILL = {}           # pass id -> {field: field dict}
_BF_OFF = [None]
def _bf_add(r):
    p = r.get("pass")
    if not p: return
    F = r.get("fields") if isinstance(r.get("fields"), dict) else {}
    if not F and r.get("field"): F = {r["field"]: {"value": r.get("value"), "conf": r.get("conf", 0.9), "src": ["backfill"]}}
    for f, v in F.items():
        if isinstance(v, dict) and v.get("value"): BACKFILL.setdefault(p, {})[f] = dict(v, backfill=True)
        elif isinstance(v, str) and v: BACKFILL.setdefault(p, {})[f] = {"value": v, "conf": 0.9, "src": ["backfill"], "backfill": True}
def bf_poll():
    try: sz = os.path.getsize(OUT)
    except Exception: return
    if _BF_OFF[0] is None or sz < _BF_OFF[0]: _BF_OFF[0] = sz; return
    if sz == _BF_OFF[0]: return
    with open(OUT, "rb") as f:
        f.seek(_BF_OFF[0]); data = f.read(); cut = data.rfind(b"\n") + 1; _BF_OFF[0] += cut
    for line in data[:cut].splitlines():
        if b"backfill" not in line: continue
        try: r = json.loads(line)
        except Exception: continue
        if r.get("source") == "backfill": _bf_add(r)
def _bf_fields(ps):
    ids = [ps["id"]] + [a for a, b in ALIAS.items() if b == ps["id"]]
    out = {}
    for m in ps["members"]: out.update(BFCAM.get(tuple(m)) or {})
    for i in ids: out.update(BACKFILL.get(i) or {})
    return out


# ---- v6: camera-level backfill records (camocr-backfill writes source=backfill, status=final, corrects=<event> into the camera file) ----
BFCAM = {}              # (ip, eid) -> {pass field: field dict}; always wins over the camera votes
def _bfcam_add(ip, r):
    b = r.get("backfill") or {}; f = b.get("field"); val = b.get("value")
    if not f or not val: return False
    BFCAM.setdefault((ip, r.get("event")), {})[f] = {"value": str(val), "conf": round(float(b.get("conf") or 0.9), 2), "src": [ip], "votes": 1, "alt": None,
                                                   "backfill": True, "check": "backfill", "sources": [{"camera": ip, "eid": r.get("event"), "kind": "backfill", "value": str(val), "frame": b.get("evidence_frame"), "box": b.get("evidence_box")}]}
    return True
def _bf_ok(fields, f, v):
    if f == "unit_number":
        u = norm(v.get("value"))
        for q in (norm((fields.get("plate") or {}).get("value")), norm((fields.get("trailer_plate") or {}).get("value"))):
            if q and len(u) >= 5 and len(q) >= 5 and (u == q or look_same(u, q)): return False
    return True
def _bf_old(ip, eid):
    """backfill for a camera track whose pass already left memory: append one corrected final record for that pass (no new pass)"""
    F = BFCAM.get((ip, eid)) or {}
    if not F: return None
    last = {}
    try:
        with open(OUT, encoding="utf-8", errors="replace") as fh:
            for l in fh:
                if eid not in l: continue
                try: r = json.loads(l)
                except Exception: continue
                if r.get("pass") and r.get("source") != "backfill": last[r["pass"]] = r
    except Exception: return None
    hit = None
    for p, r in last.items():
        if r.get("status") == "merged": continue
        if any(tuple(m) == (ip, eid) for m in r.get("members") or []): hit = r
    if not hit:
        print(time.strftime("%H:%M:%S"), "backfill: no stored pass holds", ip, eid, flush=True); return None
    # the stored record may be stale if a later record of the same pass exists without this event: re-read that pass's last record
    pid = hit["pass"]
    try:
        with open(OUT, encoding="utf-8", errors="replace") as fh:
            for l in fh:
                if pid not in l: continue
                try: r = json.loads(l)
                except Exception: continue
                if r.get("pass") == pid and r.get("source") != "backfill": hit = r
    except Exception: pass
    if hit.get("status") == "merged": return None
    rec = json.loads(json.dumps(hit)); fields = rec.get("fields") or {}; got = []
    for f, v in F.items():
        if not _bf_ok(fields, f, v): continue
        if norm((fields.get(f) or {}).get("value")) == norm(v["value"]) and (fields.get(f) or {}).get("backfill"): continue
        fields[f] = v; got.append(f)
    if not got: return None
    rec.update({"fields": fields, "status": "final", "written": dt.datetime.now().isoformat(timespec="seconds"), "correction": "backfill"})
    with open(OUT, "a", encoding="utf-8") as fh: fh.write(json.dumps(rec, default=str) + "\n")
    open(XM, "a").write(json.dumps({"t": time.time(), "a": ip, "b": pid, "field": "v6_backfill_old", "fields": got}) + "\n")
    print(time.strftime("%H:%M:%S"), "backfill applied to stored pass", pid, got, flush=True)
    return pid


def _revive(pid):
    """Bring a remembered finished pass back into memory under its own id."""
    rp = RECENT.pop(pid, None)
    if not rp: return None
    ms = [m for m in rp["members"] if m in camrec or True]
    r = rp["rec"]
    t0 = rp["t0"]
    ps = {"id": pid, "lane": rp["lane"], "t0": t0, "members": [], "closed": False, "last": time.time(), "arr": {}, "written": None,
          "ta0": t0, "seen": t0, "seen_last": t0, "_rec": r}
    for m in ms:
        ps["members"].append(m); ev2pass[m] = ps
        o = camrec.get(m)
        if o:
            ta = o.get("ta", o.get("t0", t0))
            ps["ta0"] = min(ps["ta0"], ta); ps["seen"] = min(ps["seen"], o.get("t_seen") or ta); ps["seen_last"] = max(ps["seen_last"], ta)
    passes.append(ps); PID2PASS[pid] = ps
    return ps

_OFFS_T = [0.0]
def poll():
    changed = set()
    bf_poll()
    try:
        if time.time() - _OFFS_T[0] > 5:
            _OFFS_T[0] = time.time(); _tmp = os.path.join(MC, "fuse_offs.json.tmp"); json.dump({"t": time.time(), "offs": offs}, open(_tmp, "w")); os.replace(_tmp, os.path.join(MC, "fuse_offs.json"))
    except Exception: pass
    for ip in CAMS:
        if not CAMS[ip].get("active", True): continue   # Laredo switch Dec 17: Brampton cams kept in cams.json only for regress replay
        p = src_path(ip)
        if not os.path.exists(p): continue
        sz = os.path.getsize(p)
        if sz < offs[ip]: offs[ip] = 0
        if sz == offs[ip]: continue
        with open(p, "rb") as f:
            f.seek(offs[ip]); data = f.read(); cut = data.rfind(b"\n") + 1; offs[ip] += cut
        for line in data[:cut].splitlines():
            try: r = json.loads(line)
            except Exception: continue
            if not CAMS[ip].get("worker") and not str(r.get("engine", "")).startswith("v16"): continue
            eid = r.get("event"); st = r.get("status") or "final"
            if not eid: continue
            if r.get("source") == "backfill":
                st = "final"
                if _bfcam_add(ip, r) and (ip, eid) not in ev2pass and not any((ip, eid) in _rp["members"] for _rp in RECENT.values()):
                    try: _bf_old(ip, eid)
                    except Exception as e: print(time.strftime("%H:%M:%S"), "backfill old failed", type(e).__name__, e, flush=True)
                    continue
            try: t0 = dt.datetime.fromisoformat(r["start"]).timestamp()
            except Exception: t0 = time.time()
            o = camrec.setdefault((ip, eid), {"rec": {}, "status": st, "t0": t0})
            if o["status"] == "final" and st == "provisional": continue
            if st == "retracted":
                _m = re.search(r"same vehicle as (\S+)", str(r.get("reason") or ""))
                if _m: o["dup_of"] = _m.group(1)
            if st == "retracted" and o.get("rec"):
                _rv = r.get("vehicle") or {}
                _dup = "same vehicle as" in str(r.get("reason") or "")
                if _dup and any(_rv.get(k) for k in ("plate", "unit_number", "trailer_number", "trailer_plate", "dot_number", "company")):
                    # v7h: the withdrawn duplicate's own final read (e.g. .10 T002 unit MN714) was dropped when its earlier 'arriving' record was empty
                    _m = dict(o.get("rec") or {})
                    for _k, _v in _rv.items():
                        if _v not in (None, "", []) and _m.get(_k) in (None, "", []): _m[_k] = _v
                        elif _v not in (None, "", []) and _k in ("plate", "unit_number", "trailer_number", "trailer_plate", "dot_number", "company", "vehicle_type"): _m[_k] = _v
                    o["rec"] = _m; o["status"] = "retracted_dup"
                else:
                    o["status"] = "retracted_dup" if any((o["rec"] or {}).get(k) for k in ("plate", "unit_number", "trailer_number", "dot_number")) else "retracted"
                    if o["status"] == "retracted": o["rec"] = r.get("vehicle") or o["rec"]
            else:
                _v84_hist(o); o["rec"] = r.get("vehicle") or {}; o["status"] = st
            t_seen, held = seen_time(r, t0, time.time())
            if t_seen is not None:
                o["t_seen"] = min(o.get("t_seen", t_seen), t_seen); o["held"] = bool(held)
            if o.get("held") and o.get("t_seen"): o["ta"] = o["t_seen"]
            else: o["ta"] = t0
            o["t0"] = t0
            o["open"] = st in ("arriving", "provisional")
            oo = LANE_OPEN.setdefault(CAMS[ip]["lane"], set())
            if o["open"]: oo.add((ip, eid))
            else: oo.discard((ip, eid))
            if st != "retracted":
                for f_ in cam_fields(ip, o["rec"]): o.setdefault("arr", {}).setdefault(f_, time.time())
            if _v8_exiting(ip, o):
                ps = _v8_assign_exit(ip, eid, t0, changed); ps["last"] = time.time(); changed.add(id(ps)); continue
            ps = assign(ip, eid, t0); ps["last"] = time.time(); changed.add(id(ps))
    merge_same_plate()
    fold_withdrawn()
    merge_waiting()
    merge_near_split()
    reassign_back()
    side_fix_v5()
    split_mixed()
    try: hide_arriving_only_v7i()
    except Exception as e: print(time.strftime('%H:%M:%S'), 'v7i hide failed', type(e).__name__, e, flush=True)
    try: hide_solo_v9()
    except Exception as e: print(time.strftime('%H:%M:%S'), 'v9 hide failed', type(e).__name__, e, flush=True)
    merge_split_v5()
    try: merge_v7i()
    except Exception as e: print(time.strftime("%H:%M:%S"), "v7i merge failed", type(e).__name__, e, flush=True)
    for ps in passes:
        if id(ps) in changed or id(ps) in changed_re: write(ps, "final" if ps["closed"] else "provisional")   # a changed closed pass stays final
    now = time.time()
    for ps in passes:
        if not ps["closed"] and now - ps["last"] > CFG.get("close_after_s", 45):
            ps["closed"] = True; write(ps, "final")
    _keep = []
    for ps in passes:
        if ps["closed"] and now - ps["last"] > KEEP_S and not any((camrec.get(tuple(m)) or {}).get("open") for m in ps["members"]):
            _remember(ps)
            for m in ps["members"]: ev2pass.pop(tuple(m), None)
            PID2PASS.pop(ps["id"], None)
        else: _keep.append(ps)
    passes[:] = _keep
    for _pid, _rp in list(RECENT.items()):
        try: _w = dt.datetime.fromisoformat(_rp["rec"]["written"]).timestamp()
        except Exception: _w = now
        if now - max(_w, _rp.get("t0", 0)) > 3 * KEEP_S and now - _w > 3600: RECENT.pop(_pid, None)
    _live_m = set(tuple(m) for ps in passes for m in ps["members"]) | set(m for rp in RECENT.values() for m in rp["members"])
    for _k in list(camrec):
        if _k not in _live_m and not camrec[_k].get("open"):
            try: _age = now - float(camrec[_k].get("t0", now))
            except Exception: _age = 0
            if _age > 3 * KEEP_S: camrec.pop(_k, None)
# ---- v7e: static background text on the lpv cameras (a truck parked behind .118 read as unit "0100" on many different passes) ----
_V7E_LPV = ("192.0.2.118", "192.0.2.131")
_V7E_SEEN = {}   # (field, value) -> {pass id: (t, plate)}
def _v7e_note(f, val, pid, t, plate):
    d = _V7E_SEEN.setdefault((f, val), {}); d[pid] = (t, plate)
    for k in [k for k, x in d.items() if t - x[0] > 7200]: d.pop(k, None)
def _v7e_is_static(f, val):
    d = _V7E_SEEN.get((f, val)) or {}
    if len(d) < 3: return False
    pl = [x[1] for x in d.values()]
    return len(set(p for p in pl if p)) + sum(1 for p in pl if not p) >= 2
def _v7e_static(ps, fields):
    pl = norm((fields.get("plate") or {}).get("value"))
    for f in ("unit_number", "trailer_number"):
        v = fields.get(f)
        if not v or v.get("backfill"): continue
        s = set(v.get("src") or [])
        if not s or not s <= set(_V7E_LPV): continue
        n = norm(v.get("value")).replace("O", "0")
        if len(n) < 3: continue
        _v7e_note(f, n, ps["id"], ps.get("t0") or time.time(), pl)
        if _v7e_is_static(f, n):
            if ps.get("_v7e_static") != n: print(time.strftime("%H:%M:%S"), "v7e static value dropped", f, n, "on", ps["id"], flush=True)
            fields.pop(f, None); ps["_v7e_static"] = n
def _v7e_seed():
    cut = time.time() - 7200; n_ = 0
    try:
        with open(OUT, encoding="utf-8", errors="replace") as fh:
            fh.seek(max(0, os.path.getsize(OUT) - 30000000))
            for l in fh:
                if '"unit_number"' not in l and '"trailer_number"' not in l: continue
                try: r = json.loads(l)
                except Exception: continue
                if r.get("status") == "merged" or not r.get("pass"): continue
                try: t = dt.datetime.fromisoformat(r["start"]).timestamp()
                except Exception: continue
                if t < cut: continue
                F = r.get("fields") or {}
                pl = norm((F.get("plate") or {}).get("value"))
                for f in ("unit_number", "trailer_number"):
                    v = F.get(f) or {}
                    s = set(v.get("src") or [])
                    if v.get("value") and s and s <= set(_V7E_LPV) and not v.get("backfill"):
                        k = norm(v["value"]).replace("O", "0")
                        if len(k) >= 3: _v7e_note(f, k, r["pass"], t, pl); n_ += 1
    except Exception as e: print("v7e seed failed", e, flush=True)
    print(time.strftime("%H:%M:%S"), "v7e seed:", n_, "lpv reads;", "static now:", [k for k in _V7E_SEEN if _v7e_is_static(*k)], flush=True)
_v7e_seed()

# ---- v7g: truck-field correctness (bobtail trailer reads, plate re-reads, barrier-arm text, static trailer numbers, bus->truck) ----
_V7G_FRONT = {ip for ip in CAMS if CAMS[ip]["role"] == "front"}
_V7G_BACK = {ip for ip in CAMS if CAMS[ip]["role"] in ("rear", "side", "overview")}
_V7G_STATIC_TN = {("192.0.2.8", "11117")}          # .8 stacked-nose 'trailer number' read from the empty lane before the truck (3 passes, box outside the vehicle)
_V7G_BARRIER = {"NICE"}                               # 'Nice' logo printed on the gate barrier arm (.10 entry)
_V7G_CO = {}                                          # company -> {pass: (t, spot)}
def _v7g_digits(s): return re.sub(r"\D", "", str(s or ""))
def _v7g_near(a, b):
    a, b = norm(a), norm(b)
    if not a or not b: return False
    if lev(a, b) <= 2: return True
    da, db = _v7g_digits(a), _v7g_digits(b)
    return len(da) >= 4 and len(db) >= 4 and (da == db or da in db or db in da)
def _v7g_near_plate(tn, pl):
    """trailer number vs plate: exact digit-string match, or edit distance <= 1 between the digit strings"""
    dt_, dp = _v7g_digits(tn), _v7g_digits(pl)
    if len(dt_) >= 4 and len(dp) >= 4 and (dt_ == dp or lev(dt_, dp) <= 1): return True
    return _f4_lookalike(tn, pl)          # 4-field cleanup: full OCR look-alike compare (428854 / 42885A vs 42BB5A)
def _v7h_prefix(ub, ps):
    """MN#### -> MW#### : MN is not a fleet prefix here (1 read, the 6:35 entry truck MW7149 read as MN714);
    applied when the pass company is Midway or always for MN+3..5 digits (no known MN fleet at this gate)"""
    out = []
    for t in ub:
        s = str(t[0]).strip().upper()
        if re.fullmatch(r"MN\d{3,5}", s):
            s = "MW" + s[2:]
        out.append((s,) + tuple(t[1:]))
    return out
def _v7g_srcbox(ip, eid, f):
    try: return (json.load(open(os.path.join(MC, "cams", ip, "sources", eid + ".json"))).get("fields", {}).get(f) or {}).get("box")
    except Exception: return None
def _v7g_overlap(b, v):
    if not b or not v or len(b) != 4 or len(v) != 4: return None
    ix = max(0, min(b[2], v[2]) - max(b[0], v[0])); iy = max(0, min(b[3], v[3]) - max(b[1], v[1]))
    return ix * iy / max(1e-9, (b[2] - b[0]) * (b[3] - b[1]))
def _v7g_log(ps, what):
    k = "_v7g_" + what
    if not ps.get(k): print(time.strftime("%H:%M:%S"), "v7g", what, "on", ps["id"], flush=True); ps[k] = True
def _v7g_clean(ps, fields):
    vt = norm((fields.get("vehicle_type") or {}).get("value")).lower()
    truckish = vt in ("truck", "bus", "tractorwithtrailer") or any(fields.get(f) for f in ("unit_number", "trailer_number", "dot_number"))
    if not truckish: return
    # vehicle type: 'bus' / 'tractor with trailer' on a truck pass -> truck
    if vt == "bus":
        fields["vehicle_type"] = dict(fields["vehicle_type"], value="truck", note="v7g: bus on a truck pass")
    pl = (fields.get("plate") or {}).get("value"); un = (fields.get("unit_number") or {}).get("value")
    # unit that is the plate re-read (A79026 -> 9026)
    _pls4 = [q for q in ([pl] + [norm((fields.get(f_) or {}).get("value")) for f_ in ("plate_2",)] + _v7f_strong_plates(ps)) if q]
    if un and ((pl and _v7g_near(un, pl) and len(_v7g_digits(un)) >= 4 and not re.search(r"[A-Z]", norm(un).replace("O", "")))
               or _f4_lookalike_any(un, _pls4)):
        fields.pop("unit_number", None); _v7g_log(ps, "unit=plate re-read dropped")
        un = None
    tn = fields.get("trailer_number")
    if tn:
        v = tn.get("value"); srcs = set(tn.get("src") or [])
        drop = None
        if pl and _v7g_near_plate(v, pl): drop = "trailer number near-match of plate"
        elif any((ip, norm(v)) in _V7G_STATIC_TN for ip in srcs): drop = "static trailer number"
        elif srcs and srcs <= _V7G_FRONT and (tn.get("reads") or {}).get("back") in (None, "") and not (srcs & _V7G_BACK):
            # front-camera trailer number: needs a back-camera read; a 'nose' read only counts if its box is on the vehicle
            ok_nose = False
            for s in tn.get("sources") or []:
                if s.get("camera") in _V7G_FRONT:
                    b = s.get("box") or _v7g_srcbox(s.get("camera"), s.get("eid"), "trailer_number")
                    vb = _v7g_srcbox(s.get("camera"), s.get("eid"), "vehicle_type")
                    o = _v7g_overlap(b, vb)
                    if o is not None and o >= 0.8 and (b[2] - b[0]) > 0.01: ok_nose = True
            if not ok_nose and (tn.get("conf") or 0) >= 0.8 and re.fullmatch(r"\d{4,7}[A-Z]{0,2}|[A-Z]\d{4,6}", norm(v)): ok_nose = True   # v8: one sure nose read counts
            if not ok_nose and re.fullmatch(r"\d{5,6}[A-Z]{1,3}", norm(v)) and any(norm(v) == norm(((camrec.get(tuple(m_)) or {}).get("rec") or {}).get("unit_number")) for m_ in ps["members"]): ok_nose = True   # v8: trailer-style nose number (36924MH)
            if not ok_nose: drop = "front-camera trailer number without back/nose support"
        if drop:
            fields.pop("trailer_number", None); _v7g_log(ps, drop)
    # barrier-arm / fixed-scene company text
    co = fields.get("company")
    if co and norm(co.get("value")) in _V7G_BARRIER:
        fields.pop("company", None); _v7g_log(ps, "barrier-arm company dropped")
    co = fields.get("company")
    if co and co.get("value") and not co.get("backfill"):
        spot = None
        for s in co.get("sources") or []:
            b = s.get("box")
            if b and len(b) == 4: spot = (s.get("camera"), round((b[0] + b[2]) / 2, 2), round((b[1] + b[3]) / 2, 2)); break
        key = norm(co["value"]); d = _V7G_CO.setdefault(key, {})
        t = ps.get("t0") or time.time()
        if spot: d[ps["id"]] = (t, spot)
        for k in [k for k, x in d.items() if t - x[0] > 7200]: d.pop(k, None)
        if spot:
            same = [k for k, x in d.items() if x[1][0] == spot[0] and abs(x[1][1] - spot[1]) <= 0.03 and abs(x[1][2] - spot[2]) <= 0.03]
            if len(same) >= 3 and len(set(same)) >= 3:
                # only background if those passes are different vehicles
                fields.pop("company", None); _v7g_log(ps, "company at a fixed spot on 3+ passes dropped")
    # bobtail: no trailer number / trailer plate
    if (fields.get("bobtail") or {}).get("value") == "yes":
        for f in ("trailer_number", "trailer_plate"):
            if f in fields: fields.pop(f, None); _v7g_log(ps, "bobtail " + f + " cleared")
    # a truck pass whose only trailer evidence was dropped and which has no trailer: recompute bobtail if trailer fields gone and back camera saw it
    if not fields.get("trailer_number") and not fields.get("trailer_plate") and (fields.get("bobtail") or {}).get("value") == "no":
        fields["bobtail"] = dict(fields["bobtail"], value="likely", note="v7g: trailer evidence dropped")


# ---- v7i: cab-rear unit read as trailer number; split waiting-truck passes merged live ----
def _v7i_mwfam(s):
    return bool(re.match(r"^M[WNEI]", norm(s)))
def _v7i_near_unit(tn, un):
    a, b = norm(tn), norm(un)
    if len(a) < 4 or len(b) < 4: return False
    if a[0].isalpha() and a[0] == b[0] and lev(a, b) <= 2: return True
    if _v7i_mwfam(a) and _v7i_mwfam(b):
        da, db = re.sub(r"\D", "", a), re.sub(r"\D", "", b)
        return len(da) >= 3 and len(db) >= 3 and lev(da, db) <= 1
    return False
def _v7i_cabrear(ps, fields):
    tn = fields.get("trailer_number")
    if not tn or not tn.get("value"): return
    v = str(tn["value"]); srcs = set(tn.get("src") or [])
    back_ips = set(ip for ip in CAMS if CAMS[ip]["role"] in ("rear", "overview"))
    if not srcs or not (srcs <= back_ips): return
    un = (fields.get("unit_number") or {}).get("value")
    tp = (fields.get("trailer_plate") or {}).get("value")
    why = None
    if un and _v7i_near_unit(v, un): why = "near-matches unit " + str(un)
    elif not tp and _v7i_mwfam(v):
        why = "MW-family unit on the tractor back, no trailer plate"
    if not why: return
    fields.pop("trailer_number", None)
    if not un:
        s = norm(v); m = re.fullmatch(r"M[NEI]{1,2}(\d{3,5})", s)
        fields["unit_number"] = {"value": ("MW" + m.group(1)) if m else v, "conf": tn.get("conf", 0.6), "src": sorted(srcs), "votes": 1,
                                 "check": "single", "note": "v7i: cab-rear unit read as trailer number " + v}
    _v7g_log(ps, "v7i cab-rear unit " + v + " moved out of trailer number (" + why + ")")
    if not fields.get("trailer_plate") and (fields.get("bobtail") or {}).get("value") in ("no", None):
        fields["bobtail"] = dict(fields.get("bobtail") or {}, value="likely", note="v7i: trailer number was the cab-rear unit")

V7I_WIN = 90.0
_V7I_BADCO = {"ABC", "ABCTRANSPORT", "ABCTRANSPORTATION", "NICE"}
def _v7i_info(ps):
    try:
        fields, _, _ = fuse(ps)
        try: _v7e_static(ps, fields)
        except Exception: pass
        try: _v7g_clean(ps, fields)
        except Exception: pass
        try: _v7i_cabrear(ps, fields)
        except Exception: pass
    except Exception:
        fields = {}
    g = lambda f: (fields.get(f) or {}).get("value")
    plates = set(p for p in [norm(g("plate"))] if len(p) >= 5)
    for m in ps["members"]:
        if CAMS[m[0]]["role"] in ("front", "lpv"):
            o = camrec.get(tuple(m)) or {}
            if o.get("status") == "retracted": continue
            if _pconf(o.get("rec")) >= 0.6:
                p = norm((o.get("rec") or {}).get("plate"))
                if len(p) >= 5: plates.add(p)
    units = set()
    for u in (g("unit_number"), g("trailer_number")):
        if u and len(norm(u)) >= 4: units.add(norm(u))
    for m in ps["members"]:
        v = (camrec.get(tuple(m)) or {}).get("rec") or {}
        for k in ("unit_number", "unit_number_rear_read", "trailer_number"):
            if v.get(k) and len(norm(v[k])) >= 4 and (k == "unit_number" or CAMS[m[0]]["role"] in BACK or _v7i_mwfam(v[k])): units.add(norm(v[k]))
    co = norm(g("company"))
    if co in _V7I_BADCO or len(co) < 4: co = ""
    types = set(); truck = False
    for m in ps["members"]:
        v = (camrec.get(tuple(m)) or {}).get("rec") or {}
        t = norm(v.get("vehicle_type")).lower(); types.add(t)
        if norm(v.get("_yolo_class")).lower() in ("truck", "bus") or t in ("truck", "bus", "tractorwithtrailer") or v.get("unit_number") or v.get("dot_number"): truck = True
    fv_ = norm(g("vehicle_type")).lower()   # v7i: the fused type decides small/truck (arriving records say truck for cars)
    small = fv_ in SMALL_TYPES
    if fv_: truck = fv_ in ("truck", "bus", "tractorwithtrailer")
    t_first = min([(camrec.get(tuple(m)) or {}).get("t0", ps["t0"]) for m in ps["members"]] or [ps["t0"]])
    t_last = max([(camrec.get(tuple(m)) or {}).get("t0", ps["t0"]) for m in ps["members"]] or [ps["t0"]])
    return {"plates": plates, "units": units, "co": co, "truck": truck and not small, "small": small, "t0": t_first, "t1": t_last}
def _v7i_units_match(ua, ub):
    return any(_v7i_near_unit(x, y) or x == y for x in ua for y in ub)
def _v7i_plates_match(pa, pb):
    return any(lev(x, y) <= 1 for x in pa for y in pb)
def merge_v7i():
    """Same lane, within 90 s, truck passes, matching plate or unit (MW-family fuzzy), or same company while neither side has a
    conflicting plate/unit: one vehicle split by a camera re-track / waiting at the gate -> merge into the earlier pass."""
    live = [ps for ps in passes if ps["members"] and not ps.get("merged_into") and not ps.get("hidden_withdrawn")]
    info = {}
    for i, a in enumerate(live):
        if not a["members"] or a.get("merged_into"): continue
        for b in live[i + 1:]:
            if not b["members"] or b.get("merged_into") or a["lane"] != b["lane"]: continue
            gap = max(a["t0"], b["t0"]) - min(a["t0"], b["t0"])
            if gap > V7I_WIN: continue
            ia = info.get(id(a)) or _v7i_info(a); info[id(a)] = ia
            ib = info.get(id(b)) or _v7i_info(b); info[id(b)] = ib
            if ia["small"] and ib["small"]: continue
            if not (ia["truck"] or ib["truck"]): continue
            plate_conf = bool(ia["plates"] and ib["plates"] and not _v7i_plates_match(ia["plates"], ib["plates"]))
            unit_conf = bool(ia["units"] and ib["units"] and not _v7i_units_match(ia["units"], ib["units"]))
            why = None
            if _v7i_plates_match(ia["plates"], ib["plates"]): why = "plate"
            elif _v7i_units_match(ia["units"], ib["units"]) and not plate_conf: why = "unit"
            elif ia["co"] and ia["co"] == ib["co"] and not plate_conf and not unit_conf: why = "company"
            if not why:
                if plate_conf or unit_conf: continue
                fa, fb = (ia, ib) if ia["t0"] <= ib["t0"] else (ib, ia)
                later_ps = b if ia["t0"] <= ib["t0"] else a
                noid = not fb["plates"] and not fb["units"]
                if all((camrec.get(tuple(m)) or {}).get("status") == "arriving" for m in later_ps["members"]): noid = False   # arriving-only fragments are hidden, not merged
                if noid and fb["truck"] and fa["truck"] and not fa["small"] and not fb["small"] and fb["t0"] <= fa["t1"] + 20 and len(later_ps["members"]) <= 2:
                    why = "fragment"   # both passes truck by fused type, later one has no plate/unit
                else: continue
            keep, drop = (a, b) if a["t0"] <= b["t0"] else (b, a)
            _merge_into(keep, drop, "merge_v7i_" + why)
            print(time.strftime("%H:%M:%S"), "v7i merge", drop["id"], "->", keep["id"], why, flush=True)
            info.pop(id(keep), None)
            if drop is a: break


def hide_arriving_only_v7i():
    global changed_re
    """v7i: a pass whose tracks never got past 'arriving' (the worker merged them into another track as the same vehicle,
    or dropped them) and that has no plate/unit/trailer/DOT is a fragment, not a vehicle: hide it."""
    for ps in passes:
        if ps.get("merged_into") or not ps["members"] or ps.get("hidden_withdrawn") or not ps.get("closed"): continue
        sts = [(camrec.get(tuple(m)) or {}).get("status") for m in ps["members"]]
        if not all(s == "arriving" for s in sts):
            continue   # v7i: never strip members from mixed passes
            # mixed pass: drop abandoned arriving-only members that carry no read (they belong to another track)
            dead = [tuple(m) for m in ps["members"] if (camrec.get(tuple(m)) or {}).get("status") == "arriving"
                    and not any(((camrec.get(tuple(m)) or {}).get("rec") or {}).get(k) for k in ("plate", "unit_number", "trailer_number", "dot_number"))]
            if dead and len(dead) < len(ps["members"]) and any((camrec.get(tuple(m)) or {}).get("status") in ("final", "provisional", "retracted_dup") for m in ps["members"]):
                for m in dead: ps["members"].remove(m)
                changed_re.add(id(ps))
                print(time.strftime("%H:%M:%S"), "v7i arriving-only members dropped from", ps["id"], dead, flush=True)
            continue
        if any(((camrec.get(tuple(m)) or {}).get("rec") or {}).get(k) for m in ps["members"] for k in ("plate", "unit_number", "trailer_number", "dot_number")): continue
        ps["hidden_withdrawn"] = True
        print(time.strftime("%H:%M:%S"), "v7i arriving-only fragment hidden", ps["id"], flush=True)
        try:
            with open(OUT, "a") as f_:
                f_.write(json.dumps({"pass": ps["id"], "lane": ps["lane"], "start": dt.datetime.fromtimestamp(ps["t0"]).isoformat(timespec="seconds"), "status": "merged", "engine": "multicam-v1-server", "fields": {}, "cams": [], "members": [], "per_cam": {}, "photos": {}, "written": dt.datetime.now().isoformat(timespec="seconds"), "note": "v7i: arriving-only fragment"}) + "\n")
        except Exception: pass

# ---- v8 (Dec 17): final invariants, truncated-unit extension, .4 direction rule ----
_V8_PLATES = {}          # plate -> last time seen as a pass plate (a known truck plate is never a trailer number)
def _v8_seed():
    try:
        with open(OUT, encoding="utf-8", errors="replace") as fh:
            for l in fh:
                if '"plate"' not in l: continue
                try: r = json.loads(l)
                except Exception: continue
                x = ((r.get("fields") or {}).get("plate") or {})
                if x.get("value") and (x.get("conf") or 0) >= 0.5: _V8_PLATES[norm(x["value"])] = 1
    except Exception: pass
_v8_seed()
def _v8_reads(ps):
    out = []
    for m in ps["members"]:
        rec = (camrec.get(tuple(m)) or {}).get("rec") or {}
        for k in ("unit_number", "trailer_number"):
            if rec.get(k): out.append((norm(rec[k]), m[0], k))
        for k, vs in ((camrec.get(tuple(m)) or {}).get("hist") or {}).items():
            for v_ in vs: out.append((v_, m[0], k + "(earlier read)"))
    return out
def _v8_extend_unit(ps, fields):
    u = fields.get("unit_number")
    if not u: return
    uk = norm(u["value"])
    if not re.fullmatch(r"MW\d{3}", uk): return          # Midway units are MW + 4 digits; a 3-digit read lost one digit
    reads = [r for r in _v8_reads(ps) if r[0] and r[0] != uk]
    cands = {}
    for i in range(2, len(uk) + 1):
        for d in "0123456789":
            s_ = uk[:i] + d + uk[i:]
            for r, ip, k in reads:
                if r == s_ or (len(r) == len(s_) - 1 and any(s_[:j] + s_[j + 1:] == r for j in range(2, len(s_)))):
                    cands.setdefault(s_, set()).add(ip + ":" + k + "=" + r)
    if len(cands) == 1:
        s_, sup = list(cands.items())[0]
        fields["unit_number"] = dict(u, value=s_, note="v8: truncated unit %s extended to %s with frame support %s" % (uk, s_, sorted(sup)))
def _v82_near(a, b):
    """same length, at most one character different (OCR variant of a cut-off piece)"""
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b)) <= 1
def _v84_hist(o):
    """v8.4: remember earlier id reads of a track before a later record replaces them (MW7136 then MW713)"""
    rec = o.get("rec") or {}
    for k in ("unit_number", "trailer_number", "plate"):
        v_ = norm(rec.get(k))
        if v_: o.setdefault("hist", {}).setdefault(k, set()).add(v_)
_V84_PREV = {}; _V84_PLATE_T = {}
def _v84_sup(d):
    d = d or {}
    return max(len(d.get("src") or []), len(d.get("sources") or []), int(d.get("votes") or 0))
def _v84_eid_t(cam, eid):
    o = camrec.get((cam, eid)) or {}
    if o.get("t0"): return float(o["t0"])
    try: return dt.datetime.strptime(str(eid)[:15], "%Y%m%d-%H%M%S").timestamp()
    except Exception: return None
def _v84_rules(ps, fields):
    """v8.4 (audit_0830): no downgrades on rewrite; trailer plate sanity; repeated-digit trailer numbers; passenger vehicles are not trucks"""
    pid = ps["id"]
    if pid not in _V84_PREV:
        _V84_PREV[pid] = {k: v_ for k, v_ in (((RECENT.get(pid) or {}).get("rec") or {}).get("fields") or {}).items() if k in ("plate", "unit_number", "trailer_number") and isinstance(v_, dict)}
    prev = _V84_PREV[pid]
    # (1) a later rewrite never shortens / downgrades a value that had more frame support (MW7136 -> MW713, 0HF103 -> GHF103)
    for f in ("plate", "unit_number", "trailer_number"):
        cur = fields.get(f); old = prev.get(f)
        if cur and old and not cur.get("backfill"):
            a, b = norm(cur.get("value")), norm(old.get("value"))
            if a and b and a != b:
                shorter = len(a) < len(b) and (b.startswith(a) or b.endswith(a) or a in b)
                swapped = len(a) == len(b) and lev(a, b) <= 1
                if (shorter and _v84_sup(old) >= _v84_sup(cur)) or (swapped and _v84_sup(old) > _v84_sup(cur)):
                    fields[f] = old; _v7g_log(ps, "v8.4 kept %s %s over weaker rewrite %s" % (f, b, a))
        if fields.get(f): prev[f] = fields[f]
    _pl = norm((fields.get("plate") or {}).get("value")); _un = norm((fields.get("unit_number") or {}).get("value"))
    if _pl and _un and not re.fullmatch(r"M[WN]\d{3,4}", _un) and not (fields.get("unit_number") or {}).get("backfill"):
        _o0 = lambda x: x.replace("O", "0").replace("I", "1")
        _pd, _ud = _v7g_digits(_pl), _v7g_digits(_un)
        _re = (len(_un) >= 5 and lev(_o0(_un), _o0(_pl)) <= 2 and _pd[-3:] == _ud[-3:]) or \
              (len(_ud) >= 4 and len(_ud) <= len(_pd) and lev(_ud, _pd[-len(_ud):]) <= 1 and len(re.sub(r"\d", "", _un)) <= 1)
        if _re:
            fields.pop("unit_number", None); _v7g_log(ps, "v8.4 unit %s dropped: re-read of plate %s" % (_un, _pl))
            alt = [r_ for r_, ip_, k_ in _v8_reads(ps) if k_.startswith("unit_number") and r_ and r_ != _un and not lev(_o0(r_), _o0(_pl)) <= 2 and len(r_) >= 5 and not (_v7g_digits(r_) and lev(_v7g_digits(r_), _pd[-len(_v7g_digits(r_)):]) <= 1)]
            if alt:
                best = collections.Counter(alt).most_common(1)[0][0]
                fields["unit_number"] = {"value": best, "conf": 0.6, "src": [], "votes": alt.count(best), "check": "single", "note": "v8.4: other unit read on the pass (plate re-read dropped)"}
    pl = norm((fields.get("plate") or {}).get("value"))
    if pl and (fields.get("plate") or {}).get("conf", 0) >= 0.5: _V84_PLATE_T[pl] = (ps["t0"], pid)
    # (2)+(3) trailer plate: another pass's truck plate within +-2 min, or read on a track that started after this pass's window
    tp = fields.get("trailer_plate")
    if tp:
        tv = norm(tp.get("value")); why = None
        for opl, (ot, opid) in list(_V84_PLATE_T.items()):
            if opid != pid and abs(ot - ps["t0"]) <= 120 and lev(opl, tv) <= 1: why = "it is the plate of pass %s" % opid; break
        if not why:
            for opid, rp in list(RECENT.items()):
                if opid == pid: continue
                opl = norm((((rp.get("rec") or {}).get("fields") or {}).get("plate") or {}).get("value"))
                if opl and abs(float(rp.get("t0") or 0) - ps["t0"]) <= 120 and lev(opl, tv) <= 1: why = "it is the plate of pass %s" % opid; break
        if not why:
            cab = [(camrec.get(tuple(m)) or {}).get("t0") for m in ps["members"] if CAMS.get(m[0], {}).get("role") in ("front", "lpv")]
            cab = [x for x in cab if x]
            if cab:
                end = max(cab) + 90
                for sx in tp.get("sources") or []:
                    t_ = _v84_eid_t(sx.get("camera"), sx.get("eid"))
                    if t_ and t_ > end: why = "its track started %.0fs after the pass window" % (t_ - max(cab)); break
        if why:
            fields.pop("trailer_plate", None); _v7g_log(ps, "v8.4 trailer plate %s dropped: %s" % (tv, why))
            if not fields.get("trailer_number"): fields["bobtail"] = dict(fields.get("bobtail") or {}, value="likely", note="v8.4: trailer plate rejected")
    # (4) single low-confidence repeated-digit trailer number (55555 / 55550: grille slats)
    tn = fields.get("trailer_number")
    if tn:
        v = norm(tn.get("value"))
        if re.fullmatch(r"(\d)\1{3,}\d?", v) and int(tn.get("votes") or 1) <= 1 and float(tn.get("conf") or 0) < 0.8:
            fields.pop("trailer_number", None); _v7g_log(ps, "v8.4 repeated-digit trailer number %s dropped" % v)
            if not fields.get("trailer_plate"): fields["bobtail"] = dict(fields.get("bobtail") or {}, value="likely", note="v8.4: phantom trailer number")
    # (6) passenger vehicles: a plate-like trailer number never makes a truck (P204 OKWR624 / DKWR624, P419, P451)
    vt = str((fields.get("vehicle_type") or {}).get("value") or "").lower()
    small = [str(((camrec.get(tuple(m)) or {}).get("rec") or {}).get("vehicle_type") or "").lower() for m in ps["members"]]
    small = [x for x in small if x in ("car", "suv", "van", "pickup", "minivan")]
    passenger_plate = bool(re.fullmatch(r"[A-Z]{4}\d{3}", pl or ""))
    tn = fields.get("trailer_number")
    if tn and (small or passenger_plate):
        v = norm(tn.get("value"))
        if (pl and lev(v, pl) <= 2) or re.fullmatch(r"[A-Z]{3,4}\d{3,4}", v):
            fields.pop("trailer_number", None); _v7g_log(ps, "v8.4 plate-like trailer number %s dropped on passenger vehicle" % v)
    if passenger_plate and not any(fields.get(f) for f in ("unit_number", "dot_number", "company", "trailer_plate", "trailer_number")) and (not vt or "truck" in vt or "tractor" in vt or vt == "bus"):
        nv = collections.Counter(small).most_common(1)[0][0] if small else "car/suv"
        fields["vehicle_type"] = dict(fields.get("vehicle_type") or {"conf": 0.5, "src": []}, value=nv, note="v8.4: Ontario passenger plate, no truck evidence")
        fields.pop("bobtail", None); _v7g_log(ps, "v8.4 passenger vehicle %s typed %s" % (pl, nv))
_V86_UNIT_T = {}; _V86_TN_T = {}
def _v86_rules(ps, fields):
    """v8.6 (audit_1030): cross-lane / cross-pass trailer evidence, passenger-shaped values, type fits fields"""
    pid = ps["id"]; ex = "-EX-" in pid
    vt = str((fields.get("vehicle_type") or {}).get("value") or "").lower()
    pl = norm((fields.get("plate") or {}).get("value"))
    def _drop(f, why):
        if f in fields: fields.pop(f, None); _v7g_log(ps, "v8.6 %s dropped: %s" % (f, why))
    # (B) exit pass: trailer/company evidence only from the entry overview .4 belongs to an entering vehicle (P047, P014)
    if ex:
        for f in ("trailer_number", "trailer_plate", "company"):
            srcs = set((fields.get(f) or {}).get("src") or [])
            if srcs and srcs <= {"192.0.2.4"}:
                _exo = False      # .4 does see some exiting trucks (P066 T062): keep when a source track is exiting
                for sx in (fields.get(f) or {}).get("sources") or []:
                    _o = camrec.get((str(sx.get("camera") or "192.0.2.4"), str(sx.get("eid") or "")))
                    try:
                        if _o and _v8_exiting("192.0.2.4", _o): _exo = True
                    except Exception: _exo = True
                if not _exo: _drop(f, "exit pass, only the entry overview .4 read it (entering track)")
    # (C) a trailer number that is another pass's unit (front-camera cab read) within +-150 s (P028 2175M22 = P033 unit)
    tv = norm((fields.get("trailer_number") or {}).get("value"))
    _u = norm((fields.get("unit_number") or {}).get("value"))
    if _u and (fields.get("unit_number") or {}).get("conf", 0) >= 0.5: _V86_UNIT_T[_u] = (ps["t0"], pid)
    if tv:
        _ot = _V86_TN_T.get(tv); _ts = set((fields.get("trailer_number") or {}).get("src") or [])
        if _ot and _ot[1] != pid and abs(_ot[0] - ps["t0"]) <= 120 and _ts and _ts <= {"192.0.2.4"}:
            _drop("trailer_number", "same trailer number as pass %s %.0fs apart, only .4 read it here" % (_ot[1], ps["t0"] - _ot[0])); tv = None
        elif not _ot or _ot[1] == pid or not (_ts <= {"192.0.2.4"}): _V86_TN_T[tv] = (ps["t0"], pid)
    if tv:
        _o = _V86_UNIT_T.get(tv)
        if _o and _o[1] != pid and abs(_o[0] - ps["t0"]) <= 150: _drop("trailer_number", "it is the unit of pass %s" % _o[1]); tv = None
    if tv:
        for opid, rp in list(RECENT.items()):
            if opid == pid: continue
            ou = norm((((rp.get("rec") or {}).get("fields") or {}).get("unit_number") or {}).get("value"))
            if ou and ou == tv and abs(float(rp.get("t0") or 0) - ps["t0"]) <= 150: _drop("trailer_number", "it is the unit of pass %s" % opid); break
    # (E) a passenger-plate-shaped unit is a plate re-read, never a unit (P012 GYWY882); (G) same for a trailer plate (P060/P180 GVNL406)
    un = norm((fields.get("unit_number") or {}).get("value"))
    if un and re.fullmatch(r"[A-Z]{4}\d{3}", un) and not (fields.get("unit_number") or {}).get("backfill"): _drop("unit_number", "passenger-plate shape")
    tp = norm((fields.get("trailer_plate") or {}).get("value"))
    if tp and re.fullmatch(r"[A-Z]{4}\d{3}", tp): _drop("trailer_plate", "passenger-plate shape")
    # (D) cars / SUVs / pickups: trailer + company reads only from the rear/overview cams belong to another vehicle (P055); no unit on a car/SUV (P153)
    _pp = bool(re.fullmatch(r"[A-Z]{4}\d{3}", pl or ""))
    if _pp and re.search(r"\b(car|suv|pickup|minivan)\b", vt):
        for f in ("trailer_number", "trailer_plate"):
            srcs = set((fields.get(f) or {}).get("src") or [])
            if srcs and srcs <= {"192.0.2.4", "192.0.2.66"}: _drop(f, "small vehicle, read only on rear/overview cams")
        _un2 = norm((fields.get("unit_number") or {}).get("value"))
        if _un2 and re.search(r"\b(car|suv|minivan)\b", vt) and not (fields.get("unit_number") or {}).get("backfill") and not re.fullmatch(r"[A-Z]{1,2}\d{4}|MW\d{3,4}|\d{3,4}[A-Z]\d{2}|T\d{3}", _un2): _drop("unit_number", "car/SUV with passenger plate has no unit number")
    # (H) type fits fields: 'tractor (no trailer)' with a trailer plate/number and bobtail=no is a tractor with trailer (P001)
    if "no trailer" in vt and (fields.get("bobtail") or {}).get("value") == "no" and (fields.get("trailer_plate") or fields.get("trailer_number")):
        fields["vehicle_type"] = dict(fields.get("vehicle_type") or {"conf": 0.6, "src": []}, value="tractor with trailer", note="v8.6: trailer fields + bobtail no"); _v7g_log(ps, "v8.6 type -> tractor with trailer")
_V87_PLACARD = {"1202", "1203", "1993", "1075", "1267", "1863", "3082", "1170", "1005", "2794", "1830", "1789", "1219", "1090", "1977", "1072", "1066"}
_V87_FLEET = r"M[WN]\d{3,4}|[A-Z]{1,2}\d{4}|\d{3,4}[A-Z]\d{2}|[A-Z]\d{3}[A-Z]\d{2}"
def _v87_rules(ps, fields):
    """v8.7 (audit_1230): hazmat placards, unit re-read as trailer number, fleet-unit-style trailer numbers, cars never carry trailer fields"""
    def _drop(f, why):
        if f in fields: fields.pop(f, None); _v7g_log(ps, "v8.7 %s dropped: %s" % (f, why))
    tv = norm((fields.get("trailer_number") or {}).get("value")); un = norm((fields.get("unit_number") or {}).get("value"))
    pl = norm((fields.get("plate") or {}).get("value")); vt = str((fields.get("vehicle_type") or {}).get("value") or "").lower()
    # (1) UN hazmat placard number (1202 diesel, 1203 gasoline ...) is never a trailer number (P075)
    if tv and tv in _V87_PLACARD: _drop("trailer_number", "hazmat placard UN number"); tv = ""
    # (2) fleet-style unit (MW7214) re-read as the trailer number with <=2 wrong chars (P121 MV724)
    if tv and un and re.fullmatch(r"M[WN]\d{3,4}", un) and tv[:1] == "M" and tv != un and len(tv) >= 4 and lev(tv, un) <= 2: _drop("trailer_number", "re-read of unit %s" % un); tv = ""
    # (3) Charger fleet unit style (1994P27, 622C22, 2175M22) as trailer number is the unit (P129)
    if tv and re.fullmatch(r"\d{3,4}[A-Z]\d{2}", tv):
        if not un or lev(un, tv) <= 3 or (un.isdigit() and un[:3] == tv[:3]):
            if un != tv: fields["unit_number"] = dict(fields.get("trailer_number"), note="v8.7: fleet unit read as trailer number"); _v7g_log(ps, "v8.7 unit %s -> %s (from trailer number)" % (un, tv))
            _drop("trailer_number", "fleet unit style, moved to unit")
    # (4) car / SUV / minivan with an Ontario passenger plate carries no trailer fields (P037 41111 = fence)
    if re.fullmatch(r"[A-Z]{4}\d{3}", pl or "") and re.search(r"\b(car|suv|minivan)\b", vt):
        for f in ("trailer_number", "trailer_plate"): _drop(f, "passenger car")
def _v8_final(ps, fields):
    pl = norm((fields.get("plate") or {}).get("value")); vt = str((fields.get("vehicle_type") or {}).get("value") or "").lower()
    if pl and (fields.get("plate") or {}).get("conf", 0) >= 0.5: _V8_PLATES[pl] = 1
    _v8_extend_unit(ps, fields)
    tn = fields.get("trailer_number")
    if tn:
        tv = norm(tn.get("value")); un = norm((fields.get("unit_number") or {}).get("value")); tp = norm((fields.get("trailer_plate") or {}).get("value"))
        why = None
        if tp and tv == tp: why = "trailer number equals trailer plate"
        elif re.fullmatch(r"M[WN]\d{4}", tv):
            why = "MW unit number is never a trailer number"
            if not un: fields["unit_number"] = {"value": "MW" + tv[2:], "conf": tn.get("conf", 0.6), "src": tn.get("src"), "votes": 1, "check": "single", "note": "v8: unit read as trailer number"}
        elif re.fullmatch(r"[A-Z]{2}\d{5}", tv) and tv in _V8_PLATES: why = "a known truck plate is not a trailer number"
        else:
            srcs = set(tn.get("src") or [])
            back_only = srcs and all(CAMS.get(ip, {}).get("role") == "overview" for ip in srcs)
            if back_only and not tp:
                part_yes = part_no = False      # positive evidence: the read exists only as a partial-OCR trailer number
                for m in ps["members"]:
                    if m[0] in srcs:
                        rec = (camrec.get(tuple(m)) or {}).get("rec") or {}
                        if norm(rec.get("trailer_number")) == tv:
                            if all("partial" in str(x) for x in (rec.get("trailer_number_src") or ["?"])): part_yes = True
                            else: part_no = True
                        elif norm(rec.get("unit_number")) == tv: part_no = True
                part = part_yes and not part_no
                with_tr = any("with trailer" in str(((camrec.get(tuple(m)) or {}).get("rec") or {}).get("vehicle_type") or "") for m in ps["members"])
                if part and not with_tr: why = "only a partial-OCR read on the overview, no trailer plate, no camera sees a trailer"
        if why:
            fields.pop("trailer_number", None); _v7g_log(ps, "v8 trailer number %s dropped: %s" % (tv, why))
            if not fields.get("trailer_plate") and (fields.get("bobtail") or {}).get("value") in ("no", None) and ("truck" in vt or "tractor" in vt):
                fields["bobtail"] = dict(fields.get("bobtail") or {}, value="likely", note="v8: " + why)
    # v8.2: a unit that is the trailer number, or a cut-off piece of it read with <=1 wrong char (P469 724MH ~ 3[6924MH], P963), is not a unit
    _tv = norm((fields.get("trailer_number") or {}).get("value")); _un = norm((fields.get("unit_number") or {}).get("value"))
    if _tv and _un and len(_un) >= 4 and (_un == _tv or (not re.fullmatch(r"M[WN]\d{4}", _un) and len(_un) < len(_tv) and _v82_near(_un, _tv[-len(_un):]))):
        if _un == _tv and re.fullmatch(r"[A-Z]{0,2}\d{4}", _un):     # unit-style (MW7137 / V7137) read into both fields: it is the unit
            fields.pop("trailer_number", None); _v7g_log(ps, "v8.2 trailer number %s dropped: same as unit-style unit" % _tv)
        else:
            fields.pop("unit_number", None); _v7g_log(ps, "v8.2 unit %s dropped: part of trailer number %s" % (_un, _tv))
    # type: a truck pass (company / DOT / unit) is never 'unknown'
    if (not vt or vt in ("unknown", "none")) and any(fields.get(f) for f in ("company", "dot_number", "unit_number")):
        fields["vehicle_type"] = dict(fields.get("vehicle_type") or {"conf": 0.5, "src": []}, value="truck", note="v8: company/DOT/unit on the pass")
        vt = "truck"
    try: _v84_rules(ps, fields)
    except Exception as e: print(time.strftime("%H:%M:%S"), "v8.4 failed", type(e).__name__, e, flush=True)
    try: _v86_rules(ps, fields)
    except Exception as e: print(time.strftime("%H:%M:%S"), "v8.6 failed", type(e).__name__, e, flush=True)
    try: _v87_rules(ps, fields)
    except Exception as e: print(time.strftime("%H:%M:%S"), "v8.7 failed", type(e).__name__, e, flush=True)
    vt = str((fields.get("vehicle_type") or {}).get("value") or "").lower()
    # hard bobtail invariant (last step): bobtail / dump / straight truck -> no trailer number, no trailer plate
    if (fields.get("bobtail") or {}).get("value") == "yes" or re.search(r"bobtail|dump|straight|box truck", vt):
        for f in ("trailer_number", "trailer_plate"):
            if f in fields: fields.pop(f, None); _v7g_log(ps, "v8 bobtail invariant cleared " + f)
        if "with trailer" in vt:      # v8.4 (5): a bobtail is never 'tractor with trailer'
            fields["vehicle_type"] = dict(fields.get("vehicle_type") or {"conf": 0.6, "src": []}, value="tractor (bobtail)", note="v8.4: bobtail"); _v7g_log(ps, "v8.4 bobtail type")
def _v8_exiting(ip, o):
    """.4 overview (entry lane) track moving right-to-left = a truck LEAVING; it never joins an entry pass."""
    return bool(o) and CAMS.get(ip, {}).get("role") == "overview" and CAMS[ip].get("lane") == "entry" and norm((o.get("rec") or {}).get("direction")) == "RIGHTTOLEFT"
def _v8_assign_exit(ip, eid, t0, changed):
    cur = ev2pass.get((ip, eid))
    if cur is not None and cur["lane"] == "exit": return cur
    if cur is not None:
        if (ip, eid) in cur["members"]: cur["members"].remove((ip, eid))
        ev2pass.pop((ip, eid), None); changed.add(id(cur))
        print(time.strftime("%H:%M:%S"), "v8 exiting .4 track", eid, "taken out of entry pass", cur["id"], flush=True)
    ex = [p for p in passes if not p.get("merged_into") and p["lane"] == "exit" and -60 <= t0 - p.get("seen_last", p["t0"]) <= 150
          and not any(m[0] == ip for m in p["members"])]
    if ex: best = min(ex, key=lambda p: abs(t0 - p.get("seen_last", p["t0"])))
    else:
        pid_n[0] += 1
        best = {"id": dt.datetime.fromtimestamp(t0).strftime("%Y%m%d-%H%M%S") + "-EX-P%03d" % (pid_n[0] % 1000), "lane": "exit", "t0": t0, "members": [],
                "closed": False, "last": time.time(), "arr": {}, "written": None, "ta0": t0, "seen": t0, "seen_last": t0}
        passes.append(best)
        print(time.strftime("%H:%M:%S"), "v8 exit-cam-missed pass", best["id"], "from .4", eid, flush=True)
    best["members"].append((ip, eid)); best["t0"] = min(best["t0"], t0); best["seen_last"] = max(best.get("seen_last", t0), t0)
    ev2pass[(ip, eid)] = best
    return best


# ---- v9 (Dec 17, Laredo 01): dual US+MX cab plates, plate re-read as trailer number, cab-door permit text, dealer decal ----
_V9_MXP = (re.compile(r"\d{2}[A-Z]{2}\d[A-Z]"), re.compile(r"\d[A-Z]\d{2}[A-Z]{2}"))   # 90-LA-8L, 8W-57-PE (Mexico federal)
_V9_FIX = {"B": "8", "S": "5", "O": "0", "I": "1", "Z": "2", "G": "6", "D": "0", "Q": "0", "T": "7"}
_V9_REG = ("KYU", "CVOR", "CAAT", "SCAC", "USDOT", "DOT", "TXDOT", "MC", "ICC", "NM", "CA", "KY", "IFTA")
_V9_DEALER = re.compile(r"BIGBLUE|TRUCKCENT|FREIGHTLINER|PETERBILT|KENWORTH|INTERNATIONAL|VOLVO|MACK")
def _v9_site(ps): return any(CAMS.get(m[0], {}).get("site") in ("laredo01", "qro", "nld") for m in ps["members"])   # + QRO, NLD Dec 18
def _v9_mxfix(k):
    if len(k) == 6 and re.fullmatch(r"\d{2}[A-Z]{2}[A-Z0-9][A-Z]", k) and k[4] in _V9_FIX: return k[:4] + _V9_FIX[k[4]] + k[5]
    if len(k) == 6 and re.fullmatch(r"[A-Z0-9][A-Z]\d{2}[A-Z]{2}", k) and k[0] in _V9_FIX: return _V9_FIX[k[0]] + k[1:]     # BW57PE -> 8W57PE
    return k
def _v9_kind(k):
    if any(p.fullmatch(k) for p in _V9_MXP): return "MX"
    return "US" if re.fullmatch(r"[A-Z0-9]{5,8}", k) and re.search(r"\d", k) else None
def _v9_sim(a, b): return a == b or lev(a, b) <= 2 or (min(len(a), len(b)) >= 5 and (a in b or b in a))
def _v9_cab_votes(ps):
    """per cab camera (front / lpv) plate votes, MX digit slot fixed"""
    out = []
    for m in ps["members"]:
        if CAMS.get(m[0], {}).get("role") not in ("front", "lpv"): continue
        o = camrec.get(tuple(m)) or {}
        if o.get("status") == "retracted": continue
        c = collections.Counter()
        for k, n_ in ((o.get("rec") or {}).get("plate_votes") or {}).items():
            k = _v9_mxfix(norm(k))
            if k and isinstance(n_, (int, float)): c[k] += n_
        if c: out.append((m[0], c))
    return out
def _v9_texts(ps):
    t = set()
    for m in ps["members"]:
        for x in (((camrec.get(tuple(m)) or {}).get("rec") or {}).get("_vision_texts") or []): t.add(norm(x))
    return t
def _v9_laredo(ps, fields):
    if not _v9_site(ps): return
    vt = str((fields.get("vehicle_type") or {}).get("value") or "").lower()
    pl = fields.get("plate"); pv = norm((pl or {}).get("value"))
    if pv and _v9_mxfix(pv) != pv:
        fields["plate"] = dict(pl, value=_v9_mxfix(pv), note="v9: Mexico plate digit slot"); _v7g_log(ps, "v9 plate %s -> %s (MX format)" % (pv, _v9_mxfix(pv))); pv = _v9_mxfix(pv)
    per = _v9_cab_votes(ps)
    clusters = []        # [rep, score, members, strong_somewhere, cams]
    for ip, c in per:
        top = max(c.values())
        for k, n_ in c.most_common(6):
            if not _v9_kind(k) or n_ < 5: continue
            strong = n_ >= 40 and n_ >= 0.5 * top
            cl = next((x for x in clusters if any(_v9_sim(k, q) for q in x[2])), None)
            if cl is None: clusters.append([k, n_, {k}, strong, {ip}, n_])
            else:
                cl[1] += n_; cl[2].add(k); cl[3] = cl[3] or strong; cl[4].add(ip)
                if n_ > cl[5] and len(k) >= len(cl[0]): cl[0] = k; cl[5] = n_
    allp = set(q for x in clusters for q in x[2])
    if pv:
        prim = next((x for x in clusters if any(_v9_sim(pv, q) for q in x[2])), None)
        if prim is not None and len(pv) < 6:      # cut-off plate (9BJ6P) -> the full read the cab cameras voted for (79BJ6P)
            full = [(n_, q) for ip, c in per for q, n_ in c.items() if pv in q and 1 <= len(q) - len(pv) <= 2 and n_ >= 100 and _v9_kind(q)]
            if full:
                q = max(full)[1]; fields["plate"] = dict(fields["plate"], value=q, note="v9: full plate read"); _v7g_log(ps, "v9 plate %s -> %s (full read)" % (pv, q)); pv = q
        if prim is not None and prim[1] >= 100:
            others = sorted([x for x in clusters if x is not prim and x[3]], key=lambda x: -x[1])
            tp = norm((fields.get("trailer_plate") or {}).get("value"))
            others = [x for x in others if not (tp and any(_v9_sim(tp, q) for q in x[2]))]
            others = [x for x in others if _v9_kind(x[0]) and _v9_kind(x[0]) != _v9_kind(pv)]      # one US + one Mexico plate
            if others:
                s = others[0]; k2 = s[0]
                fields["plate_2"] = {"value": k2, "conf": round(min(0.95, 0.5 + s[1] / max(1.0, prim[1]) * 0.4), 2), "src": sorted(s[4]), "votes": int(s[1]),
                                     "region": _v9_kind(k2), "check": "second plate on the cab", "sources": [], "note": "v9: two distinct plates (US + Mexico) on one truck"}
                fields["plate"] = dict(fields["plate"], region=_v9_kind(pv))
                _v7g_log(ps, "v9 second cab plate %s (%s, %d votes) beside %s" % (k2, _v9_kind(k2), s[1], pv))
    # a cab plate (either one) is never the trailer number / unit
    for f in ("trailer_number", "unit_number"):
        v_ = norm((fields.get(f) or {}).get("value"))
        if not v_: continue
        why = None
        pls = allp | set(x for x in (pv, norm((fields.get("plate_2") or {}).get("value"))) if x)
        if any(lev(v_, q) <= 1 or (len(v_) >= 5 and len(q) >= 5 and (v_ in q or q in v_)) for q in pls): why = "it is a cab plate"
        elif re.fullmatch(r"MX\d{5,8}", v_): why = "Mexico SCT permit (MX ######) on the cab door"
        elif any(t != v_ and t.endswith(v_) and t[:-len(v_)] in _V9_REG for t in _v9_texts(ps)): why = "regulatory number on the cab door (%s)" % next(t for t in _v9_texts(ps) if t != v_ and t.endswith(v_) and t[:-len(v_)] in _V9_REG)
        if why: fields.pop(f, None); _v7g_log(ps, "v9 %s %s dropped: %s" % (f, v_, why))
    # .140 (exit corner) faces trucks driving toward it: it never sees a trailer's back, so its "trailer plate" is a cab plate
    tpf = fields.get("trailer_plate"); tpv = norm((tpf or {}).get("value"))
    if tpv and set(tpf.get("src") or []) and set(tpf.get("src") or []) <= _V9_SOLO_HIDE:
        fields.pop("trailer_plate", None); k2 = _v9_mxfix(tpv); pv_ = norm((fields.get("plate") or {}).get("value"))
        if not pv_ and _v9_kind(k2):
            fields["plate"] = dict(tpf, value=k2, region=_v9_kind(k2), note="v9: corner-camera plate is the cab plate"); _v7g_log(ps, "v9 trailer plate %s from corner camera -> truck plate" % tpv)
        else: _v7g_log(ps, "v9 trailer plate %s from corner camera dropped (cab plate)" % tpv)
    # v9d: a unit / trailer number whose evidence box sits on the cab plate box of the same camera is the plate re-read (P006 ZS3898 = 86-BC-5Z)
    def _iou(a, b):
        try:
            ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0])); iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1])); i = ix * iy
            u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - i
            return i / u if u > 0 else 0.0
        except Exception: return 0.0
    pboxes = [(s.get("camera"), s.get("box")) for k_ in ("plate", "plate_2") for s in ((fields.get(k_) or {}).get("sources") or []) if isinstance(s, dict) and s.get("box")]
    for f in ("unit_number", "trailer_number"):
        fs_ = [s for s in ((fields.get(f) or {}).get("sources") or []) if isinstance(s, dict) and s.get("box")]
        def _on(b, sb):
            cx = (sb[0] + sb[2]) / 2; cy = (sb[1] + sb[3]) / 2; w = b[2] - b[0]; h = b[3] - b[1]
            return b[0] - 0.5 * w <= cx <= b[2] + 0.5 * w and b[1] - 0.5 * h <= cy <= b[3] + 0.5 * h
        _dropped9d = False
        if fs_ and pboxes and all(any(c == s.get("camera") and (_iou(b, s["box"]) >= 0.3 or _on(b, s["box"])) for c, b in pboxes) for s in fs_):
            _dropped9d = True
        v_ = norm((fields.get(f) or {}).get("value"))
        if not _dropped9d and not fs_ and v_ and v_ in _F4_V9D.get(ps["id"], set()):
            _dropped9d = True          # 4-field cleanup: sticky - the final record lost its evidence boxes, keep the earlier drop
        if not _dropped9d and not fs_ and v_ and pboxes:
            # sources empty on the final record: look the evidence box up in sources/<eid>.json of the cameras that read it
            bx_ = []
            for (ip_, eid_) in ps["members"]:
                for fk_ in ("trailer_number", "unit_number"):
                    try: fd_ = json.load(open(os.path.join(MC, "cams", ip_, "sources", eid_ + ".json"))).get("fields", {}).get(fk_) or {}
                    except Exception: continue
                    if fd_.get("box") and fd_.get("value") and _f4_lookalike(fd_.get("value"), v_): bx_.append((ip_, fd_["box"]))
            if bx_ and all(any(c == bc and (_iou(b, sb) >= 0.3 or _on(b, sb)) for c, b in pboxes) for bc, sb in bx_): _dropped9d = True
        if _dropped9d:
            fields.pop(f, None); _F4_V9D.setdefault(ps["id"], set()).add(v_); _v7g_log(ps, "v9d %s %s dropped: read on the cab plate box" % (f, v_))
    co = norm((fields.get("company") or {}).get("value"))
    if co and _V9_DEALER.search(co): fields.pop("company", None); _v7g_log(ps, "v9 company %s dropped: dealer decal / background vehicle, not the carrier" % co)
    if vt in ("car", "suv", "van", "pickup"):
        if fields.get("unit_number") or fields.get("dot_number"):
            fields["vehicle_type"] = dict(fields.get("vehicle_type") or {"conf": 0.6, "src": []}, value="truck", note="v9: unit / DOT on the pass"); _v7g_log(ps, "v9 car -> truck (unit/DOT)")
        else:
            for f in ("trailer_number", "trailer_plate"):
                if f in fields: fields.pop(f, None); _v7g_log(ps, "v9 %s dropped on a car" % f)
_V9_SOLO_HIDE = set(ip for ip, c in CAMS.items() if c.get("site") == "laredo01" and c.get("lane") == "exit" and c.get("role") == "rear")
def hide_solo_v9():
    """v9: a Laredo exit pass seen only by the .140 corner camera (parked yard trailers, people, trucks far off) with no ID is not a vehicle."""
    for ps in passes:
        if ps.get("merged_into") or not ps["members"] or ps.get("hidden_withdrawn") or not ps.get("closed"): continue
        if not all(m[0] in _V9_SOLO_HIDE for m in ps["members"]): continue
        if any(((camrec.get(tuple(m)) or {}).get("rec") or {}).get(k) for m in ps["members"] for k in ("plate", "unit_number", "trailer_number", "dot_number")): continue
        ps["hidden_withdrawn"] = True
        print(time.strftime("%H:%M:%S"), "v9 corner-camera-only exit fragment hidden", ps["id"], flush=True)
        try:
            with open(OUT, "a") as f_:
                f_.write(json.dumps({"pass": ps["id"], "lane": ps["lane"], "start": dt.datetime.fromtimestamp(ps["t0"]).isoformat(timespec="seconds"), "status": "merged", "engine": "multicam-v1-server", "fields": {}, "cams": [], "members": [], "per_cam": {}, "photos": {}, "written": dt.datetime.now().isoformat(timespec="seconds"), "note": "v9: corner-camera-only exit fragment"}) + "\n")
        except Exception: pass



# ---- 4-field cleanup (Dec 18 2026): look-alike plate re-reads, phone fragments, stacked phantoms, rear-door authority ----
_F4_V9D = {}
_F4_CANON = str.maketrans({"B": "8", "A": "4", "S": "5", "Z": "2", "G": "6", "O": "0", "D": "0", "Q": "0", "I": "1", "L": "1"})
def _f4_canon(s): return norm(s).translate(_F4_CANON)
def _f4_lookalike(a, b):
    a, b = _f4_canon(a), _f4_canon(b)
    if len(a) < 5 or len(b) < 5: return False
    # canonical edit distance <= 1 only: 2 edits also hits real units that merely resemble a plate (040Z11 vs GAAZ1L, CD54854 vs CD94654)
    if lev(a, b) <= 1: return True
    return (a in b or b in a) and abs(len(a) - len(b)) <= 1
def _f4_lookalike_any(v, pls): return any(_f4_lookalike(v, p) for p in pls or [] if p)
def _f4_members(ps):
    for m in ps["members"]:
        o = camrec.get(tuple(m))
        if o and o.get("status") != "retracted": yield m[0], m[1], o
def _f4_plates(ps, fields):
    """Cab plates of this pass: the fused truck plate(s) plus front/LPV camera plate reads that agree with them (<= 2 edits).
    Plate votes also contain unit / DOT text read as plates (A638P26), so unrelated votes are not used."""
    base = set()
    for f_ in ("plate", "plate_2"):
        q = norm((fields.get(f_) or {}).get("value"))
        if q and len(q) >= 5: base.add(q)
    pls = set(base)
    if base:
        for ip, eid, o in _f4_members(ps):
            if CAMS.get(ip, {}).get("role") not in ("front", "lpv"): continue
            rec = o.get("rec") or {}
            cands = [rec.get("plate")] + list((rec.get("plate_votes") or {}).keys())
            for q in cands:
                q = norm(q)
                if len(q) >= 5 and any(lev(q, b) <= 2 for b in base): pls.add(q)
    return sorted(pls)
def _f4_value_srcs(ps, val):
    """trailer_number_src strings of the member records that carried this trailer value (current record or earlier history)"""
    out = []
    v = norm(val)
    for ip, eid, o in _f4_members(ps):
        rec = o.get("rec") or {}
        if norm(rec.get("trailer_number")) == v: out.append((ip, " ".join(str(x) for x in rec.get("trailer_number_src") or []), rec))
        elif v in ((o.get("hist") or {}).get("trailer_number") or set()): out.append((ip, "partial-ocr (earlier provisional)", rec))
    return out
def _f4_nose_weak(ps, val, pls):
    if _f4_lookalike_any(val, pls): return True
    srcs = _f4_value_srcs(ps, val)
    front = [s for ip, s, rec in srcs if CAMS.get(ip, {}).get("role") in ("front", "lpv", "side")]
    return bool(front) and all("partial" in s for s in front)
def _f4_rear_clean(ps, val, pls):
    v = norm(val)
    if len(v) < 5 or not re.search(r"\d", v): return False
    if _f4_lookalike_any(v, pls): return False
    if _f4_phone_fragment(ps, v): return False
    if _f4_stacked_phantom(ps, v): return False
    return True
def _f4_texts(ps):
    t = []
    for ip, eid, o in _f4_members(ps):
        t += [str(x) for x in ((o.get("rec") or {}).get("_vision_texts") or [])]
    return t
def _f4_phone_fragment(ps, val):
    v = norm(val)
    if not v.isdigit() or len(v) < 3: return False
    for t in _f4_texts(ps):
        for m in re.finditer(r"\d[\d\s\-.()]{7,}\d", t.upper()):
            r = re.sub(r"\D", "", m.group(0))
            if len(r) < 9 or v == r or v not in r: continue
            if r.endswith(v) or len(v) <= 5: return True
    return False
def _f4_stacked_phantom(ps, val):
    v = norm(val)
    if not v.isdigit() or len(v) < 6: return False
    top = max(v.count(ch) for ch in set(v))
    if not (top >= len(v) - 1 or len(set(v)) <= 2): return False
    srcs = _f4_value_srcs(ps, v)
    if not srcs or not all("stacked" in s for ip, s, rec in srcs): return False
    return not any(rec.get("_rear_box_votes") for ip, s, rec in srcs)
def _f4_rear_candidates(ps, pls, exclude):
    out = []
    for ip, eid, o in _f4_members(ps):
        if CAMS.get(ip, {}).get("role") not in ("rear", "overview"): continue
        recs = [o.get("rec") or {}]
        vals = set()
        for rec in recs:
            if rec.get("trailer_number"): vals.add(norm(rec.get("trailer_number")))
        for k in ("unit_number_rear_read",):
            pass
        for v in vals:
            if not v or v in exclude: continue
            if not (5 <= len(v) <= 9): continue
            if not _f4_rear_clean(ps, v, pls): continue
            if v in [norm(x) for x in CFG.get("bogus_ids", [])]: continue
            out.append((v, ip))
    return out
def _f4_clean(ps, fields, tn_dropped=frozenset()):
    pid = ps["id"]
    pls = _f4_plates(ps, fields)
    bob = (fields.get("bobtail") or {}).get("value") == "yes"
    dropped_bad = set()
    for f in ("trailer_number", "unit_number"):
        fd = fields.get(f)
        if not fd or not fd.get("value") or fd.get("backfill"): continue
        v = norm(fd.get("value")); why = None
        if _f4_lookalike_any(v, pls): why = "OCR look-alike of a cab plate"
        elif f == "trailer_number" and _f4_phone_fragment(ps, v): why = "phone-number fragment"
        elif f == "trailer_number" and _f4_stacked_phantom(ps, v): why = "stacked-OCR repeat-digit phantom"
        elif f == "trailer_number" and v in _F4_V9D.get(pid, set()): why = "read on the cab plate box (earlier drop kept)"
        elif f == "unit_number" and v in _F4_V9D.get(pid, set()): why = "read on the cab plate box (earlier drop kept)"
        if why:
            fields.pop(f, None); dropped_bad.add(v)
            _v7g_log(ps, "4field %s %s dropped: %s" % (f, v, why))
    # v8.4 may keep an earlier bad value: remember bad values per pass so they cannot come back
    bad = ps.setdefault("_f4_bad", set()); bad |= dropped_bad
    for f in ("trailer_number", "unit_number"):
        v = norm((fields.get(f) or {}).get("value"))
        if v and v in bad and not (fields.get(f) or {}).get("backfill"):
            fields.pop(f, None); _v7g_log(ps, "4field %s %s dropped: earlier rejected value" % (f, v))
    # rear-door authority: trailer number empty -> a clean rear-camera trailer read of this pass fills it (not on a bobtail)
    # only when this pass had a trailer number that was rejected (e.g. a plate re-read), never to fill a trailer number
    # that fusion left empty on purpose
    if False and tn_dropped:   # rear restore disabled: it re-filled trailer numbers fusion dropped on purpose (P010 trailer plate 5222568)
        un = norm((fields.get("unit_number") or {}).get("value"))
        units_seen = set()
        for ip_, eid_, o_ in _f4_members(ps):
            if CAMS.get(ip_, {}).get("role") in ("front", "lpv", "side"):
                q_ = norm((o_.get("rec") or {}).get("unit_number"))
                if q_: units_seen.add(q_)
        cands = [(v, ip) for v, ip in _f4_rear_candidates(ps, pls, bad) if v != un and v not in units_seen
                 and not re.fullmatch(r"[A-Z]{2,4}\d{2,5}[A-Z]?\d{0,3}", v) and not re.fullmatch(r"\d{3,4}[A-Z]\d{2,3}", v)
                 and len(set(v)) > 1]
        if cands:
            v, ip = cands[0]
            fields["trailer_number"] = {"value": v, "conf": 0.85, "src": [ip], "votes": 1, "check": "single",
                                        "note": "4field: clean rear-door trailer read restored"}
            _v7g_log(ps, "4field trailer_number %s restored from rear camera %s" % (v, ip))

restore_state()
print(time.strftime("%H:%M:%S"), "multicam fuse started; cams", list(CAMS), flush=True)
hb = 0
while True:
    try: poll()
    except Exception as e:
        import traceback; print(time.strftime("%H:%M:%S"), "poll error", type(e).__name__, traceback.format_exc()[-400:], flush=True)
    if time.time() - hb > 60: hb = time.time(); print(time.strftime("%H:%M:%S"), "alive passes_open=%d total=%d" % (sum(1 for p in passes if not p["closed"]), pid_n[0]), flush=True)
    time.sleep(0.5)


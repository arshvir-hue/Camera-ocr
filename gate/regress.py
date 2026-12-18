r"""Gate OCR regression set (v8). Usage: python regress.py <fuse.py path> [label]
Replays fuse() + write() for fixed passes from the live camera records (read-only; writes only to gate/reg_tmp)."""
import sys, os, json, re, time, types
FUSE = sys.argv[1]; LABEL = sys.argv[2] if len(sys.argv) > 2 else os.path.basename(FUSE)
TMP = os.environ.get("CAMOCR_REGRESS_TMP") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "reg_tmp"); os.makedirs(TMP, exist_ok=True)
src = open(FUSE, encoding="utf-8").read()
cut = src.index("\nrestore_state()\nprint(")
ns = {"__name__": "fuse_reg", "__file__": FUSE}
_stdout = sys.stdout; sys.stdout = open(os.path.join(TMP, "fuse_print.log"), "w")
exec(compile(src[:cut], FUSE, "exec"), ns)
sys.stdout = _stdout
ns["OUT"] = os.path.join(TMP, "events_reg.jsonl"); ns["XM"] = os.path.join(TMP, "xm_reg.jsonl"); ns["PAIR_PATH"] = os.path.join(TMP, "pairs_reg.json")
norm = ns["norm"]; MC = ns["MC"]
CASES = [
 ("A1230 P121 tp 5153406 kept", "good", "20261217-093125-EX-P121", lambda f: v(f, "trailer_plate") == "5153406"),
 ("A1230 P075 tn not placard 1202", "bad", "20261217-091912-EN-P075", lambda f: v(f, "trailer_number") != "1202"),
 ("A1230 P075 plate CF89263 kept", "good", "20261217-091912-EN-P075", lambda f: v(f, "plate") == "CF89263"),
 ("A1230 P037 car: no tn 41111", "bad", "20261217-091009-EX-P037", lambda f: v(f, "trailer_number") != "41111"),
 ("A1230 P129 tn not 1994P27 (it is the unit)", "bad", "20261217-093337-EN-P129", lambda f: v(f, "trailer_number") != "1994P27"),
 ("A1230 P129 unit 1994P27", "good", "20261217-093337-EN-P129", lambda f: v(f, "unit_number") == "1994P27"),
 ("A1230 P048 unit 622C22 kept", "good", "20261217-091040-EX-P048", lambda f: v(f, "unit_number") == "622C22"),
 ("A1230 P048 tn 1140VTL kept", "good", "20261217-091040-EX-P048", lambda f: v(f, "trailer_number") == "1140VTL"),
 ("A1230 P048 tp X4347B kept", "good", "20261217-091040-EX-P048", lambda f: v(f, "trailer_plate") == "X4347B"),
 ("A1230 P053 unit P164P27 kept", "good", "20261217-091306-EX-P053", lambda f: v(f, "unit_number") == "P164P27"),
 ("A1230 P053 tn 1271CE kept", "good", "20261217-091306-EX-P053", lambda f: v(f, "trailer_number") == "1271CE"),
 ("A1230 P016 unit MW7121 kept", "good", "20261217-090139-EX-P016", lambda f: v(f, "unit_number") == "MW7121"),
 ("A1230 P015 tn 15105WLA kept", "good", "20261217-090119-EX-P015", lambda f: v(f, "trailer_number") == "15105WLA"),
 ("A1230 P015 tp 5258546 kept", "good", "20261217-090119-EX-P015", lambda f: v(f, "trailer_plate") == "5258546"),
 ("A1030 P161 tn 33814MH kept", "good", "20261217-084320-EN-P161", lambda f: v(f, "trailer_number") == "33814MH"),
 ("A1030 P169 tow truck: tn not 33814MH (P161's trailer)", "bad", "20261217-084420-EN-P169", lambda f: v(f, "trailer_number") != "33814MH"),
 ("A1030 P169 plate BK22433 kept", "good", "20261217-084420-EN-P169", lambda f: v(f, "plate") == "BK22433"),

 ("A1030 P033 unit 2175M22 kept", "good", "20261217-071919-EN-P033", lambda f: v(f, "unit_number") == "2175M22"),
 ("A1030 P033 plate PB53659 kept", "good", "20261217-071919-EN-P033", lambda f: v(f, "plate") == "PB53659"),
 ("A1030 P028 tn not 2175M22 (P033's unit)", "bad", "20261217-071903-EN-P028", lambda f: v(f, "trailer_number") != "2175M22"),
 ("A1030 P029 tn 11968WLA (nose)", "good", "20261217-071119-EN-P029", lambda f: v(f, "trailer_number") == "11968WLA"),
 ("A1030 P029 tp 5143378 kept", "good", "20261217-071119-EN-P029", lambda f: v(f, "trailer_plate") == "5143378"),
 ("A1030 P029 unit not 11968WLA", "bad", "20261217-071119-EN-P029", lambda f: v(f, "unit_number") != "11968WLA"),
 ("A1030 P029 tn not cut-off 68WLA", "bad", "20261217-071119-EN-P029", lambda f: v(f, "trailer_number") != "68WLA"),
 ("A1030 P022 tn 14970MSM (nose)", "good", "20261217-071548-EN-P022", lambda f: v(f, "trailer_number") == "14970MSM"),
 ("A1030 P022 unit not 14970MSM", "bad", "20261217-071548-EN-P022", lambda f: v(f, "unit_number") != "14970MSM"),
 ("A1030 P044 tn 14360MSM (nose)", "good", "20261217-081441-EN-P044", lambda f: v(f, "trailer_number") == "14360MSM"),
 ("A1030 P044 unit not 14360MSM", "bad", "20261217-081441-EN-P044", lambda f: v(f, "unit_number") != "14360MSM"),
 ("A1030 P001 unit V7286 kept", "good", "20261217-072705-EX-P001", lambda f: v(f, "unit_number") == "V7286"),
 ("A1030 P001 tp 5143378 kept", "good", "20261217-072705-EX-P001", lambda f: v(f, "trailer_plate") == "5143378"),
 ("A1030 P001 type fits trailer fields", "bad", "20261217-072705-EX-P001", lambda f: "no trailer" not in v(f, "vehicle_type").lower()),
 ("A1030 P005 tn 14970MSM kept", "good", "20261217-072814-EX-P005", lambda f: v(f, "trailer_number") == "14970MSM"),
 ("A1030 P005 plate 0AJ230 kept", "good", "20261217-072814-EX-P005", lambda f: v(f, "plate") == "0AJ230"),
 ("A1030 P012 unit not GYWY882 (plate re-read)", "bad", "20261217-070638-EX-P012", lambda f: v(f, "unit_number") != "GYWY882"),
 ("A1030 P055 pickup has no tn 22990HV", "bad", "20261217-075044-EN-P055", lambda f: v(f, "trailer_number") != "22990HV"),
 ("A1030 P055 plate GVVV862 kept", "good", "20261217-075044-EN-P055", lambda f: v(f, "plate") == "GVVV862"),
 ("A1030 P153 car has no unit", "bad", "20261217-084024-EN-P153", lambda f: not v(f, "unit_number")),
 ("A1030 P131 tn 15197WLA kept", "good", "20261217-083436-EN-P131", lambda f: v(f, "trailer_number") == "15197WLA"),
 ("A1030 P131 tp 5258630 kept", "good", "20261217-083436-EN-P131", lambda f: v(f, "trailer_plate") == "5258630"),
 ("A1030 P060 tp not GVNL406", "bad", "20261217-081647-EX-P060", lambda f: v(f, "trailer_plate") != "GVNL406"),
 ("A1030 P060 plate CE62568 kept", "good", "20261217-081647-EX-P060", lambda f: v(f, "plate") == "CE62568"),
 ("A1030 P180 tp not GVNL406", "bad", "20261217-084548-EX-P180", lambda f: v(f, "trailer_plate") != "GVNL406"),
 ("A0830 P081 trailer plate not CB27114 (later pickup)", "bad", "20261217-050553-EN-P081", lambda f: v(f, "trailer_plate") != "CB27114"),
 ("A0830 P081 unit MW7193 kept", "good", "20261217-050553-EN-P081", lambda f: v(f, "unit_number") == "MW7193"),
 ("A0830 P356 unit not shortened to MW713", "bad", "20261217-063639-EX-P356", lambda f: v(f, "unit_number") != "MW713"),
 ("A0830 P372 plate not GHF103", "bad", "20261217-063828-EX-P372", lambda f: v(f, "plate") != "GHF103"),
 ("A0830 P372 no phantom trailer 55555", "bad", "20261217-063828-EX-P372", lambda f: v(f, "trailer_number") != "55555"),
 ("A0830 P372 unit 2180P27 kept", "good", "20261217-063828-EX-P372", lambda f: v(f, "unit_number") == "2180P27"),
 ("A0830 P204 SUV has no trailer number", "bad", "20261217-061345-EN-P204", lambda f: not v(f, "trailer_number")),
 ("A0830 P204 SUV not typed truck", "bad", "20261217-061345-EN-P204", lambda f: "truck" not in str(v(f, "vehicle_type")).lower()),
 ("A0830 P419 passenger not typed truck", "bad", "20261217-064503-EN-P419", lambda f: "truck" not in str(v(f, "vehicle_type")).lower()),
 ("A0830 P451 passenger not typed truck", "bad", "20261217-065039-EX-P451", lambda f: "truck" not in str(v(f, "vehicle_type")).lower()),
 ("A0830 P210 unit not plate re-read OPGM220", "bad", "20261217-054550-EN-P210", lambda f: v(f, "unit_number") != "OPGM220"),
 ("A0830 P282 trailer no. not plate re-read P853810", "bad", "20261217-062507-EN-P282", lambda f: v(f, "trailer_number") != "P853810"),
 ("A0830 P282 unit 855P27 kept", "good", "20261217-062507-EN-P282", lambda f: v(f, "unit_number") == "855P27"),
 ("A0830 P093 unit 622C22 kept", "good", "20261217-050853-EX-P093", lambda f: v(f, "unit_number") == "622C22"),
 ("A0830 P093 trailer 15197WLA kept", "good", "20261217-050853-EX-P093", lambda f: v(f, "trailer_number") == "15197WLA"),
 ("A0830 P356 still tractor with trailer", "good", "20261217-063639-EX-P356", lambda f: "trailer" in str(v(f, "vehicle_type")).lower()),
 ("P469 unit is not 724MH (cut-off of trailer 36924MH)", "bad", "20261216-164440-EN-P469", lambda f: v(f, "unit_number") != "724MH"),
 ("P963 unit != trailer number", "bad", "20261216-195813-EX-P963", lambda f: not v(f, "unit_number") or v(f, "unit_number") != v(f, "trailer_number")),
 ("P519 unit 1968P27 kept", "good", "20261216-170030-EX-P519", lambda f: v(f, "unit_number") == "1968P27"),
 ("P085 unit MW7117 kept", "good", "20261216-133325-EN-P085", lambda f: v(f, "unit_number") == "MW7117"),
 ("P954 unit-less, X43478 trailer kept", "good", "20261216-195539-EN-P954", lambda f: v(f, "trailer_number") == "X43478"),
 # (id, kind, pass, check)  kind: good / bad
 ("1003TP trailer no.",    "good", "20261216-133325-EN-P085", lambda f: v(f, "trailer_number") == "1003TP"),
 ("5075850 trailer plate", "good", "20261216-133325-EN-P085", lambda f: v(f, "trailer_plate") == "5075850"),
 ("36924MH trailer no.",   "good", "20261216-164440-EN-P469", lambda f: v(f, "trailer_number") == "36924MH"),
 ("2052TP trailer no.",    "good", "20261216-170030-EX-P519", lambda f: v(f, "trailer_number") == "2052TP"),
 ("33805MH trailer no.",   "good", "20261216-205741-EX-P038", lambda f: v(f, "trailer_number") == "33805MH"),
 ("X43478 trailer no.",    "good", "20261216-195539-EN-P954", lambda f: v(f, "trailer_number") == "X43478"),
 ("G1223 trailer no.",     "good", "20261216-143516-EX-P069", lambda f: v(f, "trailer_number") == "G1223"),
 ("P015 unit MW7140",      "good", "20261217-043317-EX-P015", lambda f: v(f, "unit_number") == "MW7140"),
 ("P015 trailer 449271H",  "good", "20261217-043317-EX-P015", lambda f: v(f, "trailer_number") == "449271H"),
 ("P015 trailer plate R2067T", "good", "20261217-043317-EX-P015", lambda f: v(f, "trailer_plate") == "R2067T"),
 ("P040 unit MW7193",      "good", "20261217-044538-EN-P040", lambda f: v(f, "unit_number") == "MW7193"),
 ("P066 plate BT79196",    "good", "20261217-050142-EN-P066", lambda f: v(f, "plate") == "BT79196"),
 ("P000 MW7169 not as trailer no.", "bad", "20261217-033340-EX-P000", lambda f: v(f, "trailer_number") != "MW7169"),
 ("P000 A79026 plate not echoed as unit/trailer", "bad", "20261217-033340-EX-P000", lambda f: not any(echo(v(f, k), "A79026") for k in ("unit_number", "trailer_number"))),
 ("P298 A79026 plate not echoed", "bad", "20261216-155343-EN-P298", lambda f: not any(echo(v(f, k), "A79026") for k in ("unit_number", "trailer_number"))),
 ("P021 PB12622 not a trailer no.", "bad", "20261217-043443-EX-P021", lambda f: v(f, "trailer_number") != "PB12622"),
 ("P023 PB12622 not a trailer no.", "bad", "20261216-144552-EN-P023", lambda f: v(f, "trailer_number") != "PB12622"),
 ("P010 trailer no. != trailer plate", "bad", "20261217-042914-EX-P010", lambda f: not v(f, "trailer_number") or v(f, "trailer_number") != v(f, "trailer_plate")),
 ("P056 0GW238 bobtail: no trailer fields", "bad", "20261216-231447-EN-P056", lambda f: not v(f, "trailer_number") and not v(f, "trailer_plate")),
 ("P081 MW7193 (unit) not a trailer no.", "bad", "20261217-050553-EN-P081", lambda f: v(f, "trailer_number") != "MW7193"),
]
CASES += [   # Laredo 01 (Dec 17 4:30 PM ET audit, photo-checked)
 ("L P023 US plate 3515643 kept", "good", "20261217-124803-EN-P023", lambda f: v(f, "plate") == "3515643"),
 ("L P023 MX plate 90LA8L as plate_2", "good", "20261217-124803-EN-P023", lambda f: v(f, "plate_2") == "90LA8L"),
 ("L P070 US plate 3377019 kept", "good", "20261217-125939-EN-P070", lambda f: v(f, "plate") == "3377019"),
 ("L P070 MX plate 45LA4K as plate_2", "good", "20261217-125939-EN-P070", lambda f: v(f, "plate_2") == "45LA4K"),
 ("L P070 company not Big Blue (background service truck)", "bad", "20261217-125939-EN-P070", lambda f: "BIGBLUE" not in v(f, "company")),
 ("L P070 unit BT124 kept", "good", "20261217-125939-EN-P070", lambda f: v(f, "unit_number") == "BT124"),
 ("L P089 plate 4024751 kept", "good", "20261217-130233-EN-P089", lambda f: v(f, "plate") == "4024751"),
 ("L P089 MX plate 8W57PE as plate_2", "good", "20261217-130233-EN-P089", lambda f: v(f, "plate_2") == "8W57PE"),
 ("L P089 tn 1847TP kept", "good", "20261217-130233-EN-P089", lambda f: v(f, "trailer_number") == "1847TP"),
 ("L P089 tp 255192 kept (all digits)", "good", "20261217-130233-EN-P089", lambda f: v(f, "trailer_plate") == "255192"),
 ("L P121 tn not the US plate 3593492", "bad", "20261217-130940-EN-P121", lambda f: v(f, "trailer_number") != "3593492"),
 ("L P121 both plates 52LA8L + 3593492", "good", "20261217-130940-EN-P121", lambda f: {v(f, "plate"), v(f, "plate_2")} == {"52LA8L", "3593492"}),
 ("L P000 all-digit plate 3746886 kept", "good", "20261217-124522-EN-P000", lambda f: v(f, "plate") == "3746886"),
 ("L P000 no false plate_2", "bad", "20261217-124522-EN-P000", lambda f: not v(f, "plate_2")),
 ("L P000 tp 261870C kept", "good", "20261217-124522-EN-P000", lambda f: v(f, "trailer_plate") == "261870C"),
 ("L P052 tn not MX1591430 (SCT permit)", "bad", "20261217-125539-EN-P052", lambda f: v(f, "trailer_number") != "MX1591430"),
 ("L P052 MX plate 26BC5Z kept", "good", "20261217-125539-EN-P052", lambda f: v(f, "plate") == "26BC5Z"),
 ("L P063 tn not 710842 (KYU number)", "bad", "20261217-125852-EX-P063", lambda f: v(f, "trailer_number") != "710842"),
 ("L P063 unit M11007 kept", "good", "20261217-125852-EX-P063", lambda f: v(f, "unit_number") == "M11007"),
 ("L P063 company not Big Blue", "bad", "20261217-125852-EX-P063", lambda f: "BIGBLUE" not in v(f, "company")),
 ("L P034 plate 3422114 kept", "good", "20261217-125028-EN-P034", lambda f: v(f, "plate") == "3422114"),
 ("L P034 no false plate_2", "bad", "20261217-125028-EN-P034", lambda f: not v(f, "plate_2")),
 ("L P034 unit A693P27 kept", "good", "20261217-125028-EN-P034", lambda f: v(f, "unit_number") == "A693P27"),
 ("L P034 tn 12946VL kept", "good", "20261217-125028-EN-P034", lambda f: v(f, "trailer_number") == "12946VL"),
 ("L P095 unit A511C24 kept", "good", "20261217-130513-EN-P095", lambda f: v(f, "unit_number") == "A511C24"),
 ("L P095 type is truck, not car", "bad", "20261217-130513-EN-P095", lambda f: v(f, "vehicle_type") == "TRUCK"),
 ("L P046 tn 11906WLA kept", "good", "20261217-125323-EN-P046", lambda f: v(f, "trailer_number") == "11906WLA"),
 ("L P046 MX plate 8W42PE as plate_2", "good", "20261217-125323-EN-P046", lambda f: v(f, "plate_2") == "8W42PE"),
 ("L P155 plate 79BJ6P kept", "good", "20261217-131438-EN-P155", lambda f: v(f, "plate") == "79BJ6P"),
 ("L P055 no false plate_2 (3983475 vs 8883475)", "bad", "20261217-125557-EX-P055", lambda f: not v(f, "plate_2")),
 ("L P057x exit tp not BW42PE (cab plate seen by .140)", "bad", "20261217-135222-EX-P057", lambda f: v(f, "trailer_plate") != "BW42PE"),
 ("L P060x exit plate_2 not 86BC5Z (next truck in queue, seen by .140)", "bad", "20261217-135538-EX-P060", lambda f: v(f, "plate_2") != "86BC5Z"),
 ("L P060x exit plate 3024868 kept", "good", "20261217-135538-EX-P060", lambda f: v(f, "plate") == "3024868"),
 ("L P006x exit unit/trailer not ZS3898 (MX plate re-read)", "bad", "20261217-135912-EX-P006", lambda f: "ZS3898" not in (v(f, "unit_number"), v(f, "trailer_number"))),
 ("L P006x exit plate 86BC5Z kept", "good", "20261217-135912-EX-P006", lambda f: v(f, "plate") == "86BC5Z"),
 ("L P069x unit M11011 kept", "good", "20261217-135755-EN-P069", lambda f: v(f, "unit_number") == "M11011"),
 ("L P069x tp 269795B kept", "good", "20261217-135755-EN-P069", lambda f: v(f, "trailer_plate") == "269795B"),
]

CASES += [   # COB-31 (Dec 18 2026): NLD rear-camera trailer numbers, photo-checked
 ("NLD exit P000 rear tn 86989MSA kept", "good", "20261217-222608-EX-P000", lambda f: v(f, "trailer_number") == "86989MSA"),
 ("NLD exit P004 rear tn 10524WLA kept", "good", "20261217-223038-EX-P004", lambda f: v(f, "trailer_number") == "10524WLA"),
 ("NLD entry P264 rear tn 14291WLA kept (63BA1N, Dec 18)", "good", "20261218-055702-EN-P264", lambda f: v(f, "trailer_number") == "14291WLA"),
 ("NLD exit P007 tn 10915MSM (rear-door read beats partial nose 09155)", "good", "20261217-230924-EX-P007", lambda f: v(f, "trailer_number") == "10915MSM"),
 ("NLD exit P007 tn not partial nose 09155", "bad", "20261217-230924-EX-P007", lambda f: v(f, "trailer_number") != "09155"),
]
CASES += [   # 4-field cleanup (Dec 18 2026): plate look-alike re-reads, phone fragments, stacked phantoms, rear-door authority
 ("NLD entry P204 (42BB5A) tn 553498 from rear door, not plate re-read 428854", "good", "20261218-085658-EN-P204", lambda f: v(f, "trailer_number") == "553498"),
 ("NLD entry P204 tn not 428854 / 42885A (plate 42BB5A re-read)", "bad", "20261218-085658-EN-P204", lambda f: v(f, "trailer_number") not in ("428854", "42885A")),
 ("NLD entry P204 unit not 42885A (plate re-read)", "bad", "20261218-085658-EN-P204", lambda f: v(f, "unit_number") != "42885A"),
 ("NLD entry P204 unit TH208P24 kept", "good", "20261218-085658-EN-P204", lambda f: v(f, "unit_number") == "TH208P24"),
 ("NLD entry P204 plate 42BB5A kept", "good", "20261218-085658-EN-P204", lambda f: v(f, "plate") == "42BB5A"),
 ("NLD entry P204 trailer plate 4UK9266 kept", "good", "20261218-085658-EN-P204", lambda f: v(f, "trailer_plate") == "4UK9266"),
 ("NLD entry P209 fragment tn not 42885A", "bad", "20261218-085720-EN-P209", lambda f: v(f, "trailer_number") != "42885A"),
 ("NLD exit P001 tn not stacked phantom 111101", "bad", "20261218-064248-EX-P001", lambda f: v(f, "trailer_number") != "111101"),
 ("NLD exit P001 trailer plate 7WP378A kept", "good", "20261218-064248-EX-P001", lambda f: v(f, "trailer_plate") == "7WP378A"),
 ("NLD entry P004 tn not phone fragment 2495 / 192495", "bad", "20261218-064802-EN-P004", lambda f: v(f, "trailer_number") not in ("2495", "192495")),
 ("NLD entry P081 tn not phone fragment 90549", "bad", "20261218-074148-EN-P081", lambda f: v(f, "trailer_number") != "90549"),
 ("NLD exit P002 rear tn 905491 kept (mudflap, phone prefix kept)", "good", "20261218-064315-EX-P002", lambda f: v(f, "trailer_number") == "905491"),
 ("NLD exit P002 unit ZM249X25 kept", "good", "20261218-064315-EX-P002", lambda f: v(f, "unit_number") == "ZM249X25"),
 ("NLD exit P006 rear tn 11951WLA kept", "good", "20261218-065305-EX-P006", lambda f: v(f, "trailer_number") == "11951WLA"),
 ("NLD exit P035 rear tn 11180US kept", "good", "20261218-071305-EX-P035", lambda f: v(f, "trailer_number") == "11180US"),
 ("NLD entry P037 bobtail: no trailer number", "bad", "20261218-071524-EN-P037", lambda f: not v(f, "trailer_number")),
]
def v(f, k): return norm((f.get(k) or {}).get("value"))
def echo(x, pl): return bool(x) and (x == pl or (len(x) >= 4 and x in pl) or ns["lev"](x, pl) <= 1)
last = {}; first = {}
for l in open(os.path.join(MC, "events.jsonl"), encoding="utf-8", errors="replace"):
    if '"pass"' not in l: continue
    try: r = json.loads(l)
    except Exception: continue
    p = r.get("pass")
    if not p or r.get("source") == "backfill": continue
    first.setdefault(p, r)
    if r.get("members"): last[p] = r
need = set()
for c in CASES:
    for m in last[c[2]]["members"]: need.add(tuple(m))
_PH_PATH = os.environ.get("CAMOCR_PHANTOM_SCAN") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "phantom_scan.json")
_PH_SCAN = json.load(open(_PH_PATH)) if os.path.exists(_PH_PATH) else []   # optional site scan; phantom record cases are skipped when absent
_RC_IDS = set(o["p"] for o in _PH_SCAN if o["idf"] and o["cams"] in (["118"], ["66"], ["118", "66"]))
_RC_IDS |= set(["20261216-124141-EX-P001", "20261216-133031-EX-P079", "20261216-150200-EX-P063", "20261217-055725-EX-P042", "20261217-060539-EX-P105"])
for p_ in _RC_IDS:
    for m in (last.get(p_) or {}).get("members") or []: need.add(tuple(m))
need.add(("192.0.2.4", "20261217-050247-T062")); need.add(("192.0.2.4", "20261217-050553-T070"))
for ip in ns["CAMS"]:
    eids = set(e for i, e in need if i == ip)
    if not eids: continue
    with open(ns["src_path"](ip), encoding="utf-8", errors="replace") as fh:
        for l in fh:
            if '"event"' not in l or not any(e in l for e in eids): continue
            try: r = json.loads(l)
            except Exception: continue
            if r.get("event") in eids: ns["_apply_cam_line"](ip, r)
camrec = ns["camrec"]; res = []
# COB-31: the stored rear record 203.0.113.117/20261217-230924-T008 has no trailer number (live miss); replay it with the
# rear-door read that the new idreg trailer-box OCR produces (staging replay: 10915MSM, 4 frames) to test fusion.
_o = camrec.get(("203.0.113.117", "20261217-230924-T008"))
if _o is not None:
    _o["rec"] = dict(_o["rec"]); _o["rec"]["trailer_number"] = "10915MSM"; _o["rec"]["trailer_number_conf"] = 0.85
    _o["rec"]["trailer_number_src"] = ["rear-door idreg-box ocr x4"]
for name, kind, p, chk in CASES:
    r = last[p]; ms = [tuple(m) for m in r["members"] if tuple(m) in camrec]
    t0 = min(camrec[m]["t0"] for m in ms)
    ps = {"id": p, "lane": r.get("lane"), "t0": t0, "members": list(ms), "closed": True, "last": time.time(), "arr": {}, "written": None,
          "ta0": t0, "seen": t0, "seen_last": t0}
    sys.stdout = open(os.path.join(TMP, "fuse_print.log"), "a")
    try: ns["write"](ps, "final"); f = (ps.get("_rec") or {}).get("fields") or {}; err = None
    except Exception as e: f = {}; err = repr(e)
    sys.stdout = _stdout
    ok = False if err else bool(chk(f))
    res.append((name, kind, ok, {k: v(f, k) for k in ("unit_number", "trailer_number", "trailer_plate", "plate", "plate_2", "vehicle_type", "company") if f.get(k)}, err))
# direction rule
ex = ns.get("_v8_exiting")
o62 = camrec.get(("192.0.2.4", "20261217-050247-T062")); o70 = camrec.get(("192.0.2.4", "20261217-050553-T070"))
if ex: res.append(("P066: exiting .4 T062 (right-to-left) never joins an entry pass", "bad", bool(ex("192.0.2.4", o62)) and not ex("192.0.2.4", o70), {"T062": (o62["rec"] or {}).get("direction"), "T070": (o70["rec"] or {}).get("direction")}, None))
else: res.append(("P066: exiting .4 T062 (right-to-left) never joins an entry pass", "bad", False, {"T062 direction": (o62["rec"] or {}).get("direction"), "rule": "absent"}, None))
REC_CASES = []   # v8.5: (name, kind, pass, check(record))
_scan = _PH_SCAN
_W = [o for o in _scan if o["p"].startswith("20261217") and ("055400" <= o["p"][9:15] <= "055800" or "060400" <= o["p"][9:15] <= "061200")]
for o in _scan:
    if o["idf"] and o["cams"] in (["118"], ["66"], ["118", "66"]):
        REC_CASES.append(("PHANTOM good real exit %s %s" % (o["p"][4:], "+".join(o["cams"])), "good", o["p"], lambda rec: not rec.get("phantom")))
for o in _W:
    if o["idf"]: REC_CASES.append(("PHANTOM good window real exit %s" % o["p"][9:], "good", o["p"], lambda rec: not rec.get("phantom")))
for p in ("20261216-124141-EX-P001", "20261216-133031-EX-P079", "20261216-150200-EX-P063", "20261217-055725-EX-P042", "20261217-060539-EX-P105"):
    REC_CASES.append(("PHANTOM bad photo-checked background %s is tagged" % p[4:], "bad", p, lambda rec: bool(rec.get("phantom"))))
for name, kind, p, chk in REC_CASES:
    r = last.get(p)
    if not r: res.append((name, kind, False, {}, "pass not found")); continue
    ms = [tuple(m) for m in r.get("members") or [] if tuple(m) in camrec]
    t0 = min([(camrec.get(m) or {}).get("t0", 0) for m in ms] or [0])
    ps = {"id": p, "lane": r.get("lane"), "t0": t0, "members": list(ms), "closed": True, "last": time.time(), "arr": {}, "written": None, "ta0": t0, "seen": t0, "seen_last": t0}
    sys.stdout = open(os.path.join(TMP, "fuse_print.log"), "a")
    try: ns["write"](ps, "final"); rec_ = ps.get("_rec") or {}; err = None
    except Exception as e: rec_ = {}; err = repr(e)
    sys.stdout = _stdout
    ok = False if err else bool(chk(rec_))
    RECRES = globals().setdefault("RECRES", []); RECRES.append((name, kind, ok, {"phantom": rec_.get("phantom", False), "cams": rec_.get("cams"), "reason": rec_.get("phantom_reason")}, err))
# 4-field cleanup: OCR look-alike helper checks (canonical B/8 A/4 S/5 Z/2 G/6 O/0 I/1)
_lk = ns.get("_f4_lookalike")
for _a, _b in [("428854", "42BB5A"), ("42885A", "42BB5A"), ("32885A", "32BB5A"), ("99889F", "99BB4F"), ("98883H", "98BB3H"), ("84803A", "84BD3A")]:
    res.append(("look-alike plate re-read %s vs %s detected" % (_a, _b), "bad", bool(_lk and _lk(_a, _b)), {}, None if _lk else "helper missing"))
for _a, _b in [("553498", "42BB5A"), ("553498", "4UK9266"), ("11951WLA", "43BA9M"), ("905491", "7260SS"), ("11180US", "5078310"), ("TH208P24", "42BB5A"), ("040Z11", "GAAZ1L")]:
    res.append(("real value %s not treated as plate %s" % (_a, _b), "good", bool(_lk) and not _lk(_a, _b), {}, None if _lk else "helper missing"))
print("REGRESSION", LABEL, "%d/%d pass" % (sum(1 for x in res if x[2]), len(res)))
for name, kind, ok, got, err in res: print(("PASS" if ok else "FAIL"), kind.ljust(4), name, "|", got, err or "")
_rr = globals().get("RECRES", [])
if _rr:
    print("PHANTOM record cases:", "%d/%d pass" % (sum(1 for x in _rr if x[2]), len(_rr)), "| good", sum(1 for x in _rr if x[1]=="good" and x[2]), "/", sum(1 for x in _rr if x[1]=="good"), "| bad", sum(1 for x in _rr if x[1]=="bad" and x[2]), "/", sum(1 for x in _rr if x[1]=="bad"))
    for name, kind, ok, got, err in _rr:
        if not ok or kind == "bad": print(("PASS" if ok else "FAIL"), kind.ljust(4), name, "|", got, err or "")
json.dump([dict(name=a, kind=b, ok=c, got=d, err=e) for a, b, c, d, e in res], open(os.path.join(TMP, "result_%s.json" % re.sub(r"\W", "_", LABEL)), "w"), indent=1)



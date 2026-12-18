import json, os
H = os.environ.get("CAMOCR_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))); MC = os.path.join(H, "multicam"); C = os.path.join(MC, "conf"); os.makedirs(C, exist_ok=True)
cams = json.load(open(os.path.join(MC, "cams.json")))["cams"]
eng = json.load(open(os.path.join(H, "config.json"))); site = json.load(open(os.path.join(H, "config_site_gate1.json")))
for c in cams:
    n = c["ip"].replace(".", "_"); os.makedirs(os.path.join(MC, "cams", c["ip"]), exist_ok=True)
    s = {k: v for k, v in site.items() if not k.startswith("_") and k not in ("static_text", "static_text_boxes", "region_priors", "trailer_edge_x")}
    if c.get("use_site") == "gate1": s = {k: v for k, v in site.items() if not k.startswith("_")}; s["camera_host"] = c["ip"]
    else: s.update({"camera_host": c["ip"], "motion_polygon": c.get("motion_polygon") or [[0, 0], [1, 0], [1, 1], [0, 1]], "plate_polygon": [[0, 0], [1, 0], [1, 1], [0, 1]], "vlm_box": [0, 0, 1, 1],
              "trailer_box": c.get("trailer_box") or [0, 0, 1, 1], "static_text_boxes": c.get("static_text_boxes", []), "static_text": [], "region_priors": [], "trailer_edge_x": None})
    json.dump(s, open(os.path.join(C, "site_%s.json" % n), "w"), indent=1)
    e = dict(eng); e.update({"site": "mc_" + n, "site_config": os.path.join(C, "site_%s.json" % n), "dataset_enabled": False, "_no_remember": True,
                              "fmcsa_lookup": False, "debug_save_frames": False, "vlm_enabled": False})
    if not c.get("gpu"): e.update({"onnx_providers": ["CPUExecutionProvider"], "vehicle_device": "cpu", "rapid_cuda": False})
    json.dump(e, open(os.path.join(C, "engine_%s.json" % n), "w"), indent=1)
    print("conf", n, "gpu" if c.get("gpu") else "cpu")

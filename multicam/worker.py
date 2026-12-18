r"""multicam worker for one camera (nssm service camocr-cam-<n>, LocalSystem). Read-only probe -> cams/<ip>/status.json, then runs
multicam/stream_mc.py (= code/stream.py with a vendor RTSP template). Axis: VAPIX digest login. Dahua (e.g. face camera .3): magicBox digest login,
RTSP /cam/realmonitor. Login: Credential Manager cam-<ip>-user/pass if present, else the gate camera's entry. Never logged."""
import json, os, sys, time, socket, ssl, runpy, urllib.request, urllib.error, datetime as dt
ip = sys.argv[1]; H = os.environ.get("CAMOCR_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))); MC = os.path.join(H, "multicam")
c = next(x for x in json.load(open(os.path.join(MC, "cams.json")))["cams"] if x["ip"] == ip)
O = os.path.join(MC, "cams", ip); os.makedirs(O, exist_ok=True); n = ip.replace(".", "_")
def st(**k):
    k["ip"] = ip; k["t"] = dt.datetime.now().isoformat(timespec="seconds"); json.dump(k, open(os.path.join(O, "status.json"), "w"))
    print(time.strftime("%H:%M:%S"), "status", json.dumps(k), flush=True)
import keyring
def kc(h, k):
    # reads the credential store of the account this process runs as (LocalSystem for the nssm services); retried by the caller
    try: return keyring.get_password("cam-%s-%s" % (h, k), "camocr")
    except Exception as e:
        print(time.strftime("%H:%M:%S"), "credential lookup error", type(e).__name__, flush=True); return None
def _login():
    u, p, src = kc(ip, "user"), kc(ip, "pass"), "own"
    if not (u and p): u, p, src = kc(os.environ.get("CAMOCR_FALLBACK_CRED_CAM", "192.0.2.8"), "user"), kc(os.environ.get("CAMOCR_FALLBACK_CRED_CAM", "192.0.2.8"), "pass"), "fallback"
    return u, p, src
# retry instead of exiting: at boot the Credential Manager / network can lag, and nssm does not restart a worker that exits with code 1
_tries = 0
while True:
    u, p, src = _login()
    if u and p: break
    _tries += 1
    st(state="down", reason="no camera login in Credential Manager for this service account (retrying every 30 s)", tries=_tries)
    time.sleep(30)
def tcp(port):
    try: socket.create_connection((ip, port), timeout=3).close(); return True
    except Exception: return False
while True:
    ports = {pt: tcp(pt) for pt in (80, 443, 554)}
    if not ports[554] and not ports[80]:
        _net_tries = globals().get("_net_tries", 0) + 1; globals()["_net_tries"] = _net_tries
        st(state="down", reason="not reachable from server (no answer on 80/443/554) - retrying every 30 s", ports=ports, tries=_net_tries); time.sleep(30)
        continue
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    def opener(base):
        pm = urllib.request.HTTPPasswordMgrWithDefaultRealm(); pm.add_password(None, base + "/", u, p)
        return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), urllib.request.HTTPDigestAuthHandler(pm))
    model = None; login = None; vendor = None
    for base in ("http://%s" % ip, "https://%s" % ip):
        try:
            rq = urllib.request.Request(base + "/axis-cgi/basicdeviceinfo.cgi", data=b'{"apiVersion":"1.0","method":"getAllUnrestrictedProperties"}', headers={"Content-Type": "application/json"})
            pl = json.load(urllib.request.urlopen(rq, timeout=6, context=ctx)).get("data", {}).get("propertyList", {}); model = pl.get("ProdFullName") or model
        except Exception: pass
        try: opener(base).open(base + "/axis-cgi/param.cgi?action=list&group=Brand", timeout=6).read(); login, vendor = "ok (%s login)" % src, "axis"; break
        except urllib.error.HTTPError as e: login = "Axis HTTP %d" % e.code
        except Exception as e: login = login or type(e).__name__
    if vendor is None:                                   # Dahua? one login attempt only (Dahua locks an account after repeated failures)
        for base in ("https://%s" % ip, "http://%s" % ip):
            try:
                t = opener(base).open(base + "/cgi-bin/magicBox.cgi?action=getDeviceType", timeout=8).read().decode(errors="replace")
                model = "Dahua " + t.strip().replace("type=", ""); login, vendor = "ok (%s login)" % src, "dahua"; break
            except urllib.error.HTTPError as e:
                if e.code == 401: st(state="down", reason="Dahua device: the gate camera login is rejected (HTTP 401) - needs its own login", ports=ports); time.sleep(3600); sys.exit(1)
                login = "Dahua HTTP %d" % e.code
            except Exception as e: login = login or type(e).__name__
    if vendor is None:
        st(state="down", reason="login failed / unknown device: %s (retrying in 5 min)" % login, model=model, ports=ports); time.sleep(300); continue
    break
st(state="up", vendor=vendor, model=model, login=login, ports=ports, hi=c["hi"], gpu=bool(c.get("gpu")))
os.environ["CAM_USER"], os.environ["CAM_PASS"] = u, p
if vendor == "dahua": os.environ["CAMOCR_RTSP_TEMPLATE"] = "rtsp://{u}:{p}@{host}:554/cam/realmonitor?channel=1&subtype={sub}"
cfg = os.path.join(MC, "conf", "engine_%s.json" % n)
sys.argv = [os.path.join(MC, "stream_mc.py"), "--host", ip, "--out", O, "--config", cfg, "--low-res", "640x360", "--low-fps", str(c["lf"]),
            "--hi-res", c["hi"], "--hi-fps", str(c["hf"]), "--slow-workers", "1", "--hwaccel", "cuda" if c.get("gpu") else "none"]
sys.path.insert(0, os.path.join(H, "code"))
# v8.1 resource limits (Dec 17): CPU thread caps per camera + GPU anti-creep.
# CPU: OpenMP/MKL/OpenCV/ONNX Runtime intra-op threads capped (the .4 CPU worker used ~13 of 32 cores).
# GPU: ONNX Runtime CUDA arenas grow only as requested, shrink unused arena memory every 20 runs, 1.5 GB per-session backstop;
#      torch capped with set_per_process_memory_fraction (frees its cache before it can exceed the cap).
_SH = ip.split(".")[-1]
_THR = int(os.environ.get("CAMOCR_CPU_THREADS") or {"4": 2, "5": 4, "66": 4}.get(_SH, 4))
for _v in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"): os.environ.setdefault(_v, str(_THR))
try:
    import cv2 as _cv2; _cv2.setNumThreads(_THR)
except Exception: pass
if os.environ.get("CAMOCR_GPU_LEAN", "1") == "1":
    os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "garbage_collection_threshold:0.6,max_split_size_mb:128")
    try:
        import onnxruntime as _ort
        _LEAN = {"arena_extend_strategy": "kSameAsRequested", "cudnn_conv_algo_search": "HEURISTIC", "cudnn_conv_use_max_workspace": "0",
                 "gpu_mem_limit": str(int(os.environ.get("CAMOCR_ORT_SESSION_MB", "1536")) * 1024 * 1024)}
        _orig_init = _ort.InferenceSession.__init__
        def _lean_init(self, *a, **k):
            a = list(a)
            so = a[1] if len(a) >= 2 else k.get("sess_options")
            if so is None:
                so = _ort.SessionOptions()
                if len(a) >= 2: a[1] = so
                else: k["sess_options"] = so
            try:
                if not so.intra_op_num_threads or so.intra_op_num_threads > _THR: so.intra_op_num_threads = _THR
                if not so.inter_op_num_threads: so.inter_op_num_threads = 1
            except Exception: pass
            prov = k.get("providers")
            if prov is None and len(a) >= 3: prov = a[2]
            if prov:
                opts = list(k.get("provider_options") or [])
                if opts and len(opts) == len(prov):
                    opts = [dict(o) for o in opts]
                    for i_, pv in enumerate(prov):
                        if (pv[0] if isinstance(pv, tuple) else pv) == "CUDAExecutionProvider":
                            for kk, vv in _LEAN.items(): opts[i_].setdefault(kk, vv)
                    k["provider_options"] = opts
                else:
                    new = []
                    for pv in prov:
                        if pv == "CUDAExecutionProvider": new.append(("CUDAExecutionProvider", dict(_LEAN)))
                        elif isinstance(pv, tuple) and pv[0] == "CUDAExecutionProvider": new.append((pv[0], {**_LEAN, **dict(pv[1])}))
                        else: new.append(pv)
                    k.pop("provider_options", None)
                    if len(a) >= 3: a[2] = new
                    else: k["providers"] = new
            return _orig_init(self, *a, **k)
        _ort.InferenceSession.__init__ = _lean_init
        _orig_run = _ort.InferenceSession.run
        def _lean_run(self, output_names, input_feed, run_options=None):
            n_ = getattr(self, "_v8n", 0) + 1; self._v8n = n_
            if run_options is None and n_ % 20 == 0:
                if getattr(self, "_v8cuda", None) is None: self._v8cuda = "CUDAExecutionProvider" in self.get_providers()
                if self._v8cuda:
                    run_options = _ort.RunOptions(); run_options.add_run_config_entry("memory.enable_memory_arena_shrinkage", "gpu:0")
            return _orig_run(self, output_names, input_feed, run_options)
        _ort.InferenceSession.run = _lean_run
        print("v8.1 limits: %d CPU threads; ORT arena kSameAsRequested + shrink/20 runs + 1.5 GB/session" % _THR, flush=True)
    except Exception as _e:
        print("v8.1 ORT limits not applied: %s" % _e, flush=True)
    _FRAC = float(os.environ.get("CAMOCR_TORCH_FRAC") or {"10": 0.14, "8": 0.14, "131": 0.14, "118": 0.14}.get(_SH, 0))
    if _FRAC > 0:
        try:
            import torch as _t
            _t.set_num_threads(_THR)
            if _t.cuda.is_available():
                _t.cuda.set_per_process_memory_fraction(_FRAC, 0); print("v8.1 torch GPU cap %.2f of the card" % _FRAC, flush=True)
                import threading as _th
                def _memlog():
                    while True:
                        time.sleep(300)
                        try: print(time.strftime("%H:%M:%S") + " v8.1 torch GPU reserved %.0f MB allocated %.0f MB" % (_t.cuda.memory_reserved() / 1048576, _t.cuda.memory_allocated() / 1048576), flush=True)
                        except Exception: pass
                _th.Thread(target=_memlog, daemon=True).start()
        except Exception as _e: print("v8.1 torch cap not applied: %s" % _e, flush=True)
runpy.run_path(sys.argv[0], run_name="__main__")

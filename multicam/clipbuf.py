import os, time, threading
import cv2
KEEP = 150.0
WIDTH = 1280
def start_buffer(svc, hi):
    ring = os.path.join(svc.out, "ring"); os.makedirs(ring, exist_ok=True)
    def loop():
        last_seq = 0; last_save = 0.0; last_clean = 0.0
        while not getattr(svc, "stop", False):
            try:
                seq, t, f = hi.get(last_seq, 1.0)
                if f is None or seq == last_seq: continue
                last_seq = seq
                if t - last_save < 0.15: continue
                last_save = t
                h, w = f.shape[:2]
                img = cv2.resize(f, (WIDTH, int(h * WIDTH / w)), interpolation=cv2.INTER_AREA) if w > WIDTH else f
                ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
                if not ok: continue
                fp = os.path.join(ring, "%013d.jpg" % int(t * 1000))
                with open(fp + ".tmp", "wb") as fh: fh.write(j.tobytes())
                os.replace(fp + ".tmp", fp)
                if time.time() - last_clean > 5:
                    last_clean = time.time(); cut = (time.time() - KEEP) * 1000
                    for fn in os.listdir(ring):
                        try:
                            if int(fn[:13]) < cut: os.remove(os.path.join(ring, fn))
                        except Exception: pass
            except Exception:
                time.sleep(0.5)
    threading.Thread(target=loop, daemon=True, name="clipbuf").start()
    try: svc.log("clip ring buffer started")
    except Exception: pass


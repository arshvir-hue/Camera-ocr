"""Offline self-test for the server install: GPU providers, models load, timings on a bundled sample frame. No camera needed."""
import os, sys, time, json, glob
H = os.environ.get("CAMOCR_HOME") or os.path.expanduser("~/camocr"); sys.path.insert(0, os.path.join(H, "code"))
import numpy as np, cv2, onnxruntime as ort, recog
print("onnxruntime providers:", ort.get_available_providers())
try:
    import torch; print("torch cuda:", torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else "")
except Exception as e: print("torch:", e)
cfg = recog.load_config()
img = cv2.imread(sorted(glob.glob(os.path.join(H, "code", "sample*.jpg")))[0])
pe = recog.PlateEngine(cfg); pe.read(img); t = time.perf_counter()
for _ in range(10): r = pe.read(img)
print("plates det+ocr per 4K frame: %.0f ms ->" % ((time.perf_counter() - t) * 100), [p["text"] for p in r])
V = recog.VehicleDetector(cfg); V.detect(img); t = time.perf_counter()
for _ in range(10): V.detect(img)
print("vehicle detector: %.0f ms" % ((time.perf_counter() - t) * 100))
T = recog.make_text_ocr(cfg); h, w = img.shape[:2]; crop = img[int(.1*h):int(.9*h), int(.2*w):int(.8*w)]; T.items(crop); t = time.perf_counter()
for _ in range(5): its = T.items(crop)
print("text OCR (%s) per vehicle crop: %.0f ms, %d items" % (type(T).__name__, (time.perf_counter() - t) * 200, len(its)))
print("SELFTEST OK")

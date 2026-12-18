# Model files

Model weights are **not** committed to git (they are large binaries). Put them in this folder (`<repo>/models/`) before starting the workers.

## Required for the live pipeline

| File | Size (bytes) | Used by | Purpose |
|---|---:|---|---|
| `idreg_live.onnx` | 37,996,294 | `code/recog.py` (`idreg_model`) | Plate / ID detector (YOLO11s, 3 classes: plate, unit/ID text, trailer-number box). Also used for the rear-camera trailer-door number read. If it is missing, the code falls back to the open-image-models detector below. |
| `yolo11s.pt` | 19,313,732 | `code/recog.py` (`vehicle_model`) | Vehicle detector (Ultralytics YOLO11s, COCO) used for motion/presence and vehicle type. Ultralytics downloads it automatically if it is missing and the machine has internet. |

## Downloaded automatically on first run (need internet once)

| Model | Cache location | Size (bytes) |
|---|---|---:|
| fast-plate-ocr `cct-s-v2-global-model` | `~/.cache/fast-plate-ocr/cct-s-v2-global-model/cct_s_v2_global.onnx` | 5,262,230 |
| fast-plate-ocr `cct-xs-v2-global-model` | `~/.cache/fast-plate-ocr/cct-xs-v2-global-model/cct_xs_v2_global.onnx` | 3,344,292 |
| open-image-models `yolo-v9-s-608-license-plate-end2end` (fallback plate detector) | `~/.cache/open-image-models/...` | 28,612,350 |
| RapidOCR PP-OCRv4 det/cls/rec (bundled in the `rapidocr_onnxruntime` wheel) | site-packages | - |

## Optional

| File | Size (bytes) | Used by |
|---|---:|---|
| `multicam/backfill_models/ch_PP-OCRv4_rec_server_infer.onnx` | 90,530,732 | `multicam/backfill.py` second text recogniser (skipped with a message if missing) |

## Other trained weights on the reference server (not needed to run)

These are training outputs / candidates kept for comparison. Sizes in bytes.

| Path | Size |
|---|---:|
| models/gh200_candidates/idreg_clean_v2/weights/best.onnx (same size as idreg_live.onnx) | 37,996,294 |
| models/gh200_candidates/brampton_stage2_s/weights/best.onnx | 37,996,305 |
| models/gh200_candidates/brampton_stage2_x/best.onnx | 223,147,413 |
| models/gh200_candidates/idreg_x/best.onnx | 223,147,384 |
| models/gh200_candidates/multisite_set6_x/weights/best.onnx | 223,147,401 |
| models/gh200_candidates/vtype_gh200/best.onnx | 113,560,531 |
| models/gh200_candidates/plates_best_selected/model.onnx | 4,847,592 |
| models/gh200_candidates/plates_gh200/model.onnx | 4,850,090 |
| training/export_clean/plate_ocr_v2/model.onnx | 4,847,442 |
| older v1/v2 idreg / vtype exports | 21,864,519 - 37,996,282 |

## Sharing

`idreg_live.onnx` + `yolo11s.pt` are about 57 MB together, which is over GitHub's normal file guidance but under the 100 MB hard limit. The recommended way is to attach them to a **GitHub Release** of this repository (or send them as a separate zip) and have the colleague copy them into `models/`.

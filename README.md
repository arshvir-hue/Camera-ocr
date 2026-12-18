# Camera OCR - truck gate recognition

Multi-camera OCR for a truck gate. One worker per camera reads the RTSP stream, detects vehicles, and reads text. A fusion process combines the camera reads of the same truck pass into one record with four main fields:

| Field | Meaning | Main camera roles |
|---|---|---|
| \`plate\` | truck (cab) licence plate | \`lpv\` (front plate camera), \`front\` |
| \`unit_number\` | truck / tractor unit number | \`front\`, \`side\`, \`lpv\` |
| \`trailer_plate\` | trailer licence plate | \`rear\` |
| \`trailer_number\` | trailer number (side or rear door) | \`rear\`, \`side\`, \`overview\` |

Extra fields: \`dot_number\`, \`company\`, \`vehicle_type\`, \`bobtail\`, plus per-field confidence and the camera that produced each value.

The folder layout is the one the code expects. Keep it as is:

\`\`\`
camera-ocr/
  code/            recog.py (OCR engine), stream.py, dataset.py, stacked.py, plate_formats.json, selftest.py
  multicam/        worker.py, stream_mc.py, fuse.py, live.py, clipper.py, clipbuf.py, backfill.py, mcwatch.py, mkconf.py
  ui/              Gate Recognition web dashboard (app.py + static/)
  dashboard/       older single-camera Flask viewer (optional)
  gate/            regress.py regression harness
  tools/           lane_calib.py (propose a motion polygon from tracks)
  models/          model weights go here (not in git) - see models/README.md
  config.json      engine tuning (sanitized copy of config.example.json)
  config_site_gate1.json   site geometry template (sanitized)
  carriers.json    optional carrier-name mapping
  cams.example.json        example camera list (copy to multicam/cams.json)
\`\`\`

## How it fits together

1. \`multicam/mkconf.py\` writes one engine config and one site config per camera into \`multicam/conf/\` from \`multicam/cams.json\`, \`config.json\` and \`config_site_gate1.json\`.
2. \`multicam/worker.py <camera-ip>\` is started once per camera. It checks the camera login, sets \`CAM_USER\` / \`CAM_PASS\`, and runs \`multicam/stream_mc.py\` for that camera. Output goes to \`multicam/cams/<ip>/\` (\`events.jsonl\`, pictures, \`status.json\`, \`stream_stats.json\`).
3. \`multicam/fuse.py\` polls every camera's records, groups reads of the same truck into passes, votes the four fields, and appends pass records to \`multicam/events.jsonl\`.
4. \`multicam/clipper.py\` cuts short video clips per pass into \`multicam/clips/\` (needs ffmpeg).
5. \`multicam/live.py 8088\` serves the live pass page. \`ui/app.py\` serves the full dashboard on port 8090.
6. \`multicam/backfill.py\` re-reads saved pictures for fields that were missed. \`multicam/mcwatch.py\` is a Windows watchdog that restarts stuck camera services.
7. \`gate/regress.py\` replays stored passes through a candidate \`fuse.py\` and checks known-good and known-bad cases.

## Prerequisites

- Windows 10/11 or Windows Server (the service scripts and watchdog use Windows tools). The Python code itself also runs on Linux, except \`mcwatch.py\`, \`backfill_launch.py\` and \`ui/install.ps1\`.
- Python 3.12 (reference: 3.12.10).
- NVIDIA GPU with a recent driver. Reference machine: RTX A4000. CPU-only works but is slow; set \`"gpu": false\` per camera.
- ffmpeg on PATH (RTSP decode and clips). For GPU decode the ffmpeg build must support NVDEC/CUDA (\`--hwaccel cuda\`).
- NSSM if you want Windows services (optional).

## Install

\`\`\`powershell
git clone <this repo> C:\camera-ocr
cd C:\camera-ocr
py -3.12 -m venv venv
.\venv\Scripts\python.exe -m pip install --upgrade pip
.\venv\Scripts\python.exe -m pip install torch==2.6.0 torchvision==0.21.0 --index-url https://download.pytorch.org/whl/cu124
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -c "import torch, onnxruntime as ort; print(torch.cuda.is_available(), ort.get_available_providers())"
\`\`\`

\`onnxruntime-gpu\` needs CUDA 12.x and cuDNN 9 libraries on the DLL search path. The CUDA torch wheels ship most CUDA DLLs; if \`CUDAExecutionProvider\` is missing, install the CUDA 12 / cuDNN 9 runtime.

Put the model files in \`models/\` (see \`models/README.md\`):

- \`models/idreg_live.onnx\`
- \`models/yolo11s.pt\`

Check the engine loads:

\`\`\`powershell
$env:CAMOCR_HOME = "C:\camera-ocr"
.\venv\Scripts\python.exe code\selftest.py
\`\`\`

## Configure cameras

\`\`\`powershell
copy cams.example.json multicam\cams.json
\`\`\`

\`cams.example.json\` has the same structure as the production camera list, with documentation addresses (\`192.0.2.x\`). Edit each entry:

| Key | Meaning |
|---|---|
| \`ip\` | camera IP address (also the folder name under \`multicam/cams/\`) |
| \`lane\` | \`entry\` or \`exit\` |
| \`role\` | \`lpv\` front plate camera, \`front\` truck front / unit camera, \`side\` trailer side, \`rear\` trailer back, \`overview\` wide view |
| \`worker\` | \`true\` = this camera has its own worker |
| \`gpu\` | \`true\` = CUDA models and NVDEC decode |
| \`hi\`, \`hf\` | high-resolution stream size and fps used for OCR |
| \`lf\` | low-resolution stream fps used for motion |
| \`label\` | display name |
| \`site\` | free site label. The values \`laredo01\`, \`qro\`, \`nld\` turn on the cross-border rule set in \`fuse.py\`; any other value uses the default rules |
| \`motion_polygon\` | polygon (fractions of the frame) where motion counts; default full frame |
| \`trailer_box\` | area where trailer text is expected; default full frame |
| \`static_text_boxes\` | fixed scene text to ignore (signs, timestamps) |
| \`active\` | \`false\` = kept in the file but skipped by fusion, watchdog and dashboards |
| \`rtsp_url\` | documentation only. The worker builds the RTSP URL itself |

Camera logins are never stored in the JSON. Either set environment variables for the worker:

\`\`\`powershell
$env:CAM_USER = "USER"
$env:CAM_PASS = "PASS"
\`\`\`

or store them in the Windows Credential Manager of the account that runs the worker (keyring):

\`\`\`powershell
.\venv\Scripts\python.exe -m keyring set cam-192.0.2.10-user camocr
.\venv\Scripts\python.exe -m keyring set cam-192.0.2.10-pass camocr
\`\`\`

If a camera has no stored login, the worker falls back to the login stored for the camera named by \`CAMOCR_FALLBACK_CRED_CAM\` (default \`192.0.2.8\`).

RTSP paths: Axis cameras use \`/axis-media/media.amp\`. Dahua cameras are detected by the worker and use \`/cam/realmonitor?channel=1&subtype=...\`. For other vendors set \`CAMOCR_RTSP_TEMPLATE\`, for example \`rtsp://{u}:{p}@{host}:554/your/path\`.

Then generate per-camera configs:

\`\`\`powershell
.\venv\Scripts\python.exe multicam\mkconf.py
\`\`\`

## Run

Open one terminal per process, from the repo root, with \`CAMOCR_HOME\` set to the repo root (the default is the repo root, so this is only needed if you move folders).

\`\`\`powershell
$env:CAMOCR_HOME = "C:\camera-ocr"
# one worker per active camera
.\venv\Scripts\python.exe multicam\worker.py 192.0.2.10
.\venv\Scripts\python.exe multicam\worker.py 192.0.2.11
# ... repeat for each camera ip in multicam\cams.json

# fusion
.\venv\Scripts\python.exe multicam\fuse.py

# clips (optional, needs ffmpeg)
.\venv\Scripts\python.exe multicam\clipper.py

# live page: http://localhost:8088
.\venv\Scripts\python.exe multicam\live.py 8088

# dashboard: http://localhost:8090
copy ui\.env.example ui\.env
.\venv\Scripts\python.exe ui\app.py
\`\`\`

Results: \`multicam\events.jsonl\` (one line per pass update, newest record per pass wins). Pictures are under \`multicam\cams\<ip>\`.

### Dashboard (camocr-ui)

- Settings live in \`ui\.env\` (see \`ui\.env.example\`): port, allowed client networks, optional login, yard name.
- \`ui\install.ps1\` installs it as the NSSM service \`camocr-ui\` (run as Administrator, NSSM on PATH). It uses the repo-relative paths.
- Details of the data files and API are in \`ui\SCHEMA.md\`.

### Windows services (optional)

On the reference server every process runs as an NSSM service: \`camocr-cam-<last octet>\` for each \`worker.py <ip>\`, \`camocr-fuse\`, \`camocr-dash\` (\`live.py 8088\`), \`camocr-backfill\`, \`camocr-mcwatch\`, \`camocr-ui\`. Create them the same way as \`ui\install.ps1\` does, with the repo's venv Python and the script path.

### Regression harness

\`gate/regress.py\` replays stored passes through a given \`fuse.py\` and prints PASS/FAIL per case:

\`\`\`powershell
.\venv\Scripts\python.exe gate\regress.py multicam\fuse.py candidate
\`\`\`

It needs recorded data from the reference site: \`multicam\events.jsonl\` and the per-camera \`multicam\cams\<ip>\events.jsonl\` files. That data is not included. The cases in the file refer to passes recorded on the reference site, and the camera addresses in it are the documentation addresses that replaced the original ones. Without that data the replay cases report "pass not found"; the built-in look-alike checks still run. Results go to \`gate\reg_tmp\`. An optional \`gate\phantom_scan.json\` adds phantom-pass cases.

Before deploying a rule change, run the regression on both known-good reads and known-bad reads, and check each field against its evidence picture, not only the fill rate.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| \`CAMOCR_HOME\` | repo root | data/code root |
| \`CAMOCR_CODE\` | \`code\` | folder with \`recog.py\` added to \`sys.path\` |
| \`CAMOCR_CONFIG\` | \`<home>/config.json\` | engine config |
| \`CAMOCR_SITE\` | config \`site\` | per-site config name |
| \`CAM_USER\`, \`CAM_PASS\` | credential store | camera login |
| \`CAMOCR_FALLBACK_CRED_CAM\` | \`192.0.2.8\` | camera whose stored login is used as fallback |
| \`CAMOCR_RTSP_TEMPLATE\` | Axis URL | RTSP URL template with \`{u}\`, \`{p}\`, \`{host}\`, \`{sub}\` |
| \`CAMOCR_CPU_THREADS\` | per camera | CPU thread cap per worker |
| \`CAMOCR_GPU_LEAN\`, \`CAMOCR_ORT_SESSION_MB\`, \`CAMOCR_TORCH_FRAC\` | on, 1536, per camera | GPU memory limits |
| \`FMCSA_WEBKEY\` | unset | optional US DOT carrier lookup |
| \`CAMOCR_MULTICAM\` | \`<repo>/multicam\` | data folder for the dashboard |
| \`CAMOCR_REGRESS_TMP\` | \`gate/reg_tmp\` | regression output folder |

## Notes for a new site

- Several fusion, backfill and display rules are tied to the reference cameras (documentation addresses \`192.0.2.x\`, \`198.51.100.x\`, \`203.0.113.x\` stand in for the original cameras). With new camera addresses those camera-specific rules simply do not trigger; the general rules still apply. Review \`STATIC_PLATE_ZONES\`, \`_V7E_LPV\`, \`_V7G_STATIC_TN\` in \`fuse.py\` and \`OWN\` in \`backfill.py\` when tuning a new site.
- The dashboards show names from \`multicam/cams.json\`, and treat cameras with \`active\` not false as the live set.
- Calibrate \`motion_polygon\` per camera. \`tools/lane_calib.py\` proposes one from recorded tracks.
- Nothing in this repository contains camera footage, databases, logs or credentials.

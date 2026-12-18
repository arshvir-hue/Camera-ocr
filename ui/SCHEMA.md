# Gate Recognition - data schema (as found on the A4000 server, 16 Dec 2026)

The UI is read-only toward everything below. Root: `<repo>\multicam` (env `CAMOCR_MULTICAM`).
Server clock is Pacific. Every naive timestamp below is Pacific; the UI converts to Eastern (America/Toronto).
Epoch values (`t`, `start`, `end`) are UTC seconds.

## 1. Vehicle passes - `events.jsonl`
One JSON object per line, written by fuse.py. The same `pass` is re-written as it improves; **the last line for a pass wins**.

| key | type | meaning |
|---|---|---|
| pass | str | pass id, e.g. `20261216-143756-EX-P081` (EN = entry, EX = exit) |
| lane | "entry" / "exit" | lane. Entry = Inbound, Exit = Outbound |
| start | ISO naive (Pacific) | pass start time |
| status | "provisional" / "final" / "merged" | merged rows (`merged_into`) are hidden |
| fields | object | final answer per field (below) |
| cams | [ip] | cameras that saw the pass |
| members | [[ip, eid]] | per-camera track/event ids |
| per_cam | {ip: {eid: {field: value, _status}}} | what each camera read (used for "Other text read") |
| photos | {ip: "ip/eid_annotated.jpg"} | one overview picture per camera (in cams/ip/events) |
| latency_from_first_seen_s / latency_from_seen_s / cam_latency_s | {field: s} | read latency (System page) |
| written, first_seen, last_seen, track_start, held_track, engine | misc | not shown |

`fields.<name>` for name in plate, trailer_plate, unit_number, trailer_number, dot_number, company, vehicle_type, bobtail:

| key | meaning |
|---|---|
| value | text read (vehicle_type: car / truck / bus; bobtail: yes / no) |
| conf | 0-1 confidence |
| src | [ip] cameras that agreed |
| votes, alt, check, other, reads, note | voting details; `alt`/`other` feed "Other text read" |
| sources | [{camera, eid, url "ip/file.jpg", t epoch, box [x1,y1,x2,y2] 0-1, kind, value}] source picture for that field (cams/ip/sources) |
| sources_other | same shape, other candidate readings |

## 2. Per-camera folders - `cams/<ip>/`
| path | used for |
|---|---|
| events/<eid>.jpg, <eid>_annotated.jpg | pass overview pictures (viewer "Pictures", list thumbnail) |
| sources/<eid>.json | {eid, camera, fields: {field: {file, t, idx, box, kind, value}}} - fallback source lookup |
| sources/<eid>_<field>.jpg | exact frame a field was read from (viewer, with box) |
| ring/<epoch_ms>.jpg | rolling buffer of recent frames (~230). Newest = Live picture. No new camera connection is opened. |
| ring_boxes.jsonl | {t epoch, boxes: [{box, label, plate?}]} per analysed frame, ~1.5-2 h kept. Used for moving boxes on video and Live. |
| status.json | {state "up", vendor, model, hi "2560x1440", gpu, ip, t} |
| stream_stats.json | {hi_fps, low_fps, <stage>: {median_ms, p90_ms, n}} - System page. Online = state up, file updated <120 s, hi_fps >= 2 |
| queue/ | files waiting to be processed (System "Queue") |
| tracks.jsonl, detections.csv, events.jsonl, frames/ | not used by the UI |

Cameras: Entry - .10 truck front, .131 plate camera, .4 trailer back. Exit - .8 truck front, .118 plate camera, .66 trailer back, .5 trailer side.

## 3. Clips - `clips/<pass>/` (clipper.py v2)
`clip.json`: {pass, lane, start, v: 2, fields: [{camera, field, eid, t, value, conf, box, file "<ip>__<field>.mp4", start, end (epoch), frames, fps, boxed_frames, from, bytes, encoder}]}
(v1 used `clips: [{camera, start, end}]` with `<ip>.mp4`). Clips are H.264 MP4, 5 s before to 10 s after the read, with the read box and an ET time printed in. Kept 7 days by clipper.

**Per-frame detections for video:** clipper does not write a JSON per clip. The UI builds one from `cams/<ip>/ring_boxes.jsonl` for the clip window
(video time = (t - start) x frames / fps / (end - start)) plus the read box at `t` (+-0.9 s), and saves it to `<repo>\ui\data\detections\<pass>__<clip>.json`
while ring_boxes still covers the clip (background job every 2 min). Older clips without a saved file show only the printed-in boxes.

## 4. Other files
- `xcam_matches.jsonl`: {t, a, b, field, lane_a, lane_b, dt_s} camera-to-camera matches (not shown).
- Models: *.pt / *.onnx under <repo> (listed on System).

## 5. How a table row is built (same rules as live.py, copied read-only)
1. Last line per pass; drop `merged` passes and passes with no plate, trailer plate, unit, trailer unit or DOT.
2. Field cleaning: conf < 0.3 dropped; plate 5-8 chars with a letter and a digit; trailer plate 5-8 chars with a digit (all-digit allowed); units 3-10 chars with a digit; DOT/MC 5-8 digits; company >= 3 letters.
3. Merge passes in the same lane within 25 s whose plates match (edit distance <= 1) - first non-empty field wins.
4. Unit must look like a fleet unit and not be part of a plate; trailer unit cleared if equal to truck unit.
5. Row id = newest pass id in the merge. `/api/captures/{id}` also accepts any merged pass id.

## 6. UI row schema (`/api/captures` items)
| key | from |
|---|---|
| id | pass id |
| time | ISO with Eastern offset |
| yard | "Main yard" (.env UI_YARD) |
| lane / lane_id / direction | Entry/Exit, entry/exit, Inbound/Outbound |
| type | Car / Van / Pickup / Bus from vehicle_type; Bobtail if bobtail=yes; "Truck + trailer" if a trailer unit or trailer plate; else Truck |
| truck_plate, trailer_plate, truck_unit, trailer_unit, company, usdot_mc | cleaned fields |
| confidence | {value: lowest conf of shown fields, level: high >= 0.85, medium >= 0.6, else low} |
| needs_review | level low/unknown, or no truck plate on anything except a truck + trailer |
| thumbnail | /media/event/<photo>?w=160 (resized server-side, cached in <repo>\ui\cache\thumbs) |
| cameras, final | count of cameras, status == final |

#!/usr/bin/env python3
"""Optional plate cross-check from the Axis License Plate Verifier (LPV) ACAP. NOT used while its licence is expired (192.0.2.8).

Endpoint (VAPIX event WebSocket, AXIS OS 10.x+ - free, no extra licence beyond LPV itself):
  wss://<camera>/vapix/ws-data-stream?sources=events      (HTTP digest auth on the upgrade request)
  send: {"apiVersion": "1.0", "method": "events:configure",
         "params": {"eventFilterList": [{"topicFilter": "tnsaxis:CameraApplicationPlatform/LicensePlateVerifier"}]}}
  Confirm the exact LPV topic first with the event-instance list (SOAP, free):
  POST http://<camera>/vapix/services  body <GetEventInstances xmlns="http://www.axis.com/vapix/ws/event1"/>
Alternative: LPV's own "event push" (HTTP POST to a URL you configure in the LPV web UI) -> feed push().
Each LPV event gives plate text + time; we pair it with our track by timestamp (+-3 s, same lane) and store
lpv_plate / lpv_agree on the record; the dashboard shows agree / disagree.
"""
import threading, time
class LPVCrossCheck:
    def __init__(self, host, user, password, enabled=False, window_s=3.0):
        self.host, self.user, self.pw, self.enabled, self.window = host, user, password, enabled, window_s
        self.recent = []                       # [(t, plate)]
    def start(self):
        if self.enabled: threading.Thread(target=self._run, daemon=True).start()
        return self
    def _run(self):
        # TODO when LPV is licensed: websocket-client (free) -> wss URL above with digest auth, send events:configure,
        # parse the plate field of each notification (name per the topic list), then self.push(time.time(), plate).
        pass
    def push(self, t, plate):
        self.recent.append((t, plate)); self.recent = [x for x in self.recent if time.time() - x[0] < 600]
    def check(self, t, plate):
        near = [p for (tt, p) in self.recent if abs(tt - t) <= self.window]
        if not near: return {"lpv_plate": None, "lpv_agree": None}
        best = min(near, key=lambda p: sum(a != b for a, b in zip(p, plate or "")) + abs(len(p) - len(plate or "")))
        return {"lpv_plate": best, "lpv_agree": bool(plate) and best.replace(" ", "").upper() == (plate or "").replace(" ", "").upper()}

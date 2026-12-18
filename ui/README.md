# Gate Recognition dashboard

Read-only web app: list of vehicle passes at the gates, pictures, video clips with boxes, live gates, and system health.
It only reads the recognition data in \`<repo>\multicam\` and never changes cameras, NVRs or the recognition services.

- URL: **http://localhost:8090** (set \`UI_PORT\` / \`UI_BIND\` in \`.env\`)
- Code: \`ui\app.py\` (Python 3.12 standard library + OpenCV), \`static\` (HTML/CSS/JS, fonts and icons bundled - no internet needed)

## Install as a Windows service
1. Copy \`.env.example\` to \`.env\` if you want to change settings (install.ps1 does this once and creates a random session secret).
2. Run as Administrator: \`powershell -ExecutionPolicy Bypass -File ui\install.ps1\`
   - installs/updates the NSSM service **camocr-ui** (autostart, below-normal priority, log \`service.log\`)
   - adds the firewall rule **camocr-ui-8090**: TCP 8090 inbound from the local subnet only.

   The app itself refuses any client outside \`UI_ALLOWED_NETS\` (default 127.0.0.0/8, 10.0.0.0/8, 192.168.0.0/16) with 403.
   Add your own network range to \`UI_ALLOWED_NETS\` if needed.

## Start / stop / restart (Administrator PowerShell)
\`\`\`
nssm status camocr-ui
nssm restart camocr-ui
nssm stop camocr-ui
nssm start camocr-ui
\`\`\`
Run by hand for testing (another port): \`venv\Scripts\python.exe ui\app.py\` with \`UI_PORT=8092\` set in the environment.

## Login
Off by default. To require it, set \`UI_LOGIN_REQUIRED=true\`, \`UI_USERNAME\`, \`UI_PASSWORD\` in \`.env\` and restart.
\`UI_TRUSTED_NETS\` (default loopback) skip the login. Passwords are never logged.

## Data it reads (never writes there)
| what | where | written by |
|---|---|---|
| vehicle passes | multicam\events.jsonl | fuse.py |
| pictures | multicam\cams\<camera ip>\events and \sources | camera workers |
| video clips | multicam\clips\<pass>\*.mp4 + clip.json | clipper.py (keeps 7 days) |
| live pictures | multicam\cams\<ip>\ring (newest frame) | camera workers |
| resized pictures, video posters | ui\cache (this app, auto-cleaned after 3 days) | app.py |
| saved video boxes | ui\data\detections | app.py |
| app log | ui\ui.log, service.log | app.py / nssm |

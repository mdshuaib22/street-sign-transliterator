# SignLens — Street Sign Translator

Real-time street sign OCR and translation. Python FastAPI backend + light-themed frontend.

## Run on Linux/Mac

```bash
# Step 1: Install Tesseract
sudo apt install tesseract-ocr -y        # Ubuntu/Linux
# brew install tesseract                 # Mac

# Step 2: Run the app
bash run.sh

# Step 3: Open browser
# http://localhost:8000
```

## Run on Windows

```bash
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
```
Then open http://localhost:8000

## Languages
Kannada · Telugu · Tamil · Marathi · Malayalam · Hindi · English · French · Spanish · Arabic

## Stack
- Python 3.10+ · FastAPI · Tesseract OCR · OpenCV · deep-translator

## Configuration

- `MAX_UPLOAD_BYTES` — upload limit in bytes (default 10485760). Over-limit requests get 413.
- `TRANSLATION_TIMEOUT` — seconds allowed for the translation upstream (default 15). Timeouts return 504, failures 503.
- `ALLOWED_ORIGINS` — comma-separated list of origins allowed to call the API from a browser. Empty by default: the app is same-origin, and no wildcard-with-credentials CORS is opened.
- `ACCESS_TOKEN` — when set, uploads require this passcode. The web app prompts for it and sends it as an `X-Auth-Token` header. Leave it unset only for trusted local use.
- `RATE_LIMIT_PER_MINUTE` — uploads allowed per client IP per 60 seconds (default 60). Exceeding it returns 429 `rate_limited` with `Retry-After`. `/api/health` is not counted. The counter is in memory, so it is per process: run one worker, or front the app with a proxy that limits.
- `OCR_MAX_CONCURRENCY` — uploads allowed to run OCR at once (default 2). Auto-detection spawns one Tesseract process per candidate language, so this caps the total subprocess fan-out. If no slot is free within `OCR_WAIT_SECONDS`, the upload returns 503 `ocr_busy`.
- `OCR_WAIT_SECONDS` — how long an upload waits for an OCR slot (default 5).
- `TRANSLATOR_MAX_CONCURRENCY` — in-flight translation calls (default 4, matching the worker pool). A call that can't get a slot within 5 seconds returns 504.

## Run on iPhone (PWA)

The app is a progressive web app: once it is served over HTTPS it can be added to the home
screen and run full-screen, with the camera and the app shell available from the home screen.
OCR and translation still run on the server, so the server has to be reachable.

### Put it on a public HTTPS URL

iOS only allows service workers and camera access over HTTPS (or localhost). Options:

- Railway, which matches this repo: push the branch to GitHub, create a new Railway project from
  the repo, and let the Dockerfile build. It reads `$PORT`, installs the Tesseract language
  packs, and health-checks `/api/health`. Add `ACCESS_TOKEN` under the service's variables if
  the app is not on a trusted network. Railway gives you an HTTPS URL such as
  `https://<service>.uprailway.app`.
- Any other Docker host (Fly.io, Render, a VPS) works the same way: build the Dockerfile, expose
  `$PORT`, and serve the app and API from the same origin so no CORS is involved.
- Quick test from this machine: keep the server running and put a tunnel in front of
  http://localhost:8000 (Cloudflare Tunnel or ngrok). The URL works only while the tunnel and
  the machine are running.

Do not open a plain `http://192.168.x.x:8000` address on the phone: service workers and the
camera will not work there.

### Install it

1. Open the HTTPS URL in Safari, not Chrome.
2. Share → Add to Home Screen → Add. The icon comes from `/icons/icon-180.png`.
3. Open it from the home screen. If a passcode is set, enter it once; it is kept on the device.

### Use it

- "Open camera" uses the rear camera and captures a frame; "Upload image" picks a photo from
  the library. Both work in standalone mode.
- Results need the server. The cached shell loads offline, but OCR and translation fail until
  the server is reachable.
- After deploying a new version the service worker updates on the next visit; if the old screen
  persists, close and reopen the app, or clear website data for the site.

### Notes

- The passcode is a shared secret kept in the device's local storage. Clearing website data
  removes it; there are no per-user accounts.
- The home-screen icon is tied to the URL. If the deployment URL changes, reinstall.
- iOS may reclaim cache under storage pressure. The app shell is small; the preprocessed image
  is returned by the server and is not cached.

## OCR languages

The app auto-detects the source script when you upload a sign. It tries English, Hindi, Marathi, Bengali, Gujarati, Punjabi, Oriya, Tamil, Telugu, Kannada, Malayalam, Assamese, and Arabic in parallel, then keeps the result whose script and confidence best fit the language. The Docker image includes all of those Tesseract language packs; for a local Windows install, add the same packs in the Tesseract installer (or copy the `.traineddata` files into `C:\Program Files\Tesseract-OCR\tessdata`) — English is required. The API also accepts `source_language` (default `auto`) to force a language, and returns `source_language` in the response. Closely related languages share a script (Hindi and Marathi are both Devanagari), so the detector may report either for the same text. On bilingual English + local-language signs it OCRs both scripts together and reports the source as a pair (for example `eng+mar`, shown in the UI as English + Marathi).

## Tests and CI

```bash
pip install -r requirements.txt
python -m pytest -q
```

GitHub Actions runs a syntax check and the test suite on every push and pull request to `main`.

## Access control

There is no login screen and no authentication by default: anyone who can reach the server can use the OCR and translation endpoints, which spend upstream translation calls. Run it on localhost, set `ACCESS_TOKEN` to require a passcode, or put it behind a VPN or an authenticating reverse proxy before exposing it publicly. The passcode is a shared secret, not per-user authentication.

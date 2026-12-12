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

## Run on iPhone (PWA)

The app is installable from the browser. Serve it over HTTPS (the included Docker image works on most hosts, or use a tunnel for a local server), then in iPhone Safari open the URL, choose Share, and select Add to Home Screen. Set `ACCESS_TOKEN` on the server before launching if the app is not on a trusted network. The installed shell works offline, but OCR and translation need the server running.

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

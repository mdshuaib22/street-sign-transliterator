import os
import secrets
import threading
import time
import uuid
from collections import deque

from fastapi import Depends, FastAPI, File, Form, Header, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from ocr import (
    CANDIDATE_LANGUAGES,
    OcrBusyError,
    extract_text_with_source,
    ocr_slot,
)
from translator import TranslationError, TranslationTimeoutError, translate_text
from vision import encode_png_base64, load_image, preprocess_for_ocr

# Project root, so index.html is found regardless of the working directory
# uvicorn / Docker run from.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))
TRANSLATION_TIMEOUT = float(os.getenv("TRANSLATION_TIMEOUT", "15"))
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
SUPPORTED_LANGUAGES = {"en", "kn", "te", "ta", "mr", "ml", "hi", "fr", "es", "ar"}
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "60"))
RATE_LIMIT_WINDOW_SECONDS = 60
OCR_WAIT_SECONDS = float(os.getenv("OCR_WAIT_SECONDS", "5"))

app = FastAPI(title="SignLens Translation API")

# Same-origin by default: the frontend is served from / by this app. Cross-origin
# access is opt-in through ALLOWED_ORIGINS, never a wildcard with credentials.
if ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )


class ApiError(Exception):
    """A failure with a stable machine code, mapped to the shared error envelope."""

    def __init__(self, status, code, message, field_errors=None, retryable=False,
                 retry_after=None, extra=None):
        self.status = status
        self.code = code
        self.message = message
        self.field_errors = field_errors or []
        self.retryable = retryable
        self.retry_after = retry_after
        self.extra = extra or {}
        super().__init__(message)


def require_token(x_auth_token: str | None = Header(default=None, alias="X-Auth-Token")) -> None:
    """Reject uploads when ACCESS_TOKEN is configured and the token is missing/wrong."""
    if not ACCESS_TOKEN:
        return
    if x_auth_token is None or not secrets.compare_digest(x_auth_token, ACCESS_TOKEN):
        raise ApiError(401, "unauthorized", "Invalid or missing passcode.")


def _request_id(request):
    return getattr(request.state, "request_id", None)


def _success(data, request):
    payload = dict(data)
    payload.setdefault("version", 1)
    payload.setdefault("status", "ok")
    payload.setdefault("request_id", _request_id(request))
    return payload


def _error(request, status, code, message, field_errors=None, retryable=False,
           retry_after=None, extra=None):
    body = {
        # `detail` is kept for the deployed frontend, which reads it on errors.
        "detail": message,
        "version": 1,
        "request_id": _request_id(request),
        "error": {
            "code": code,
            "message": message,
            "field_errors": field_errors or [],
            "retryable": retryable,
        },
    }
    if extra:
        body.update(extra)
    headers = {}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(status_code=status, content=body, headers=headers)


def _client_ip(request: Request) -> str:
    client = getattr(request, "client", None)
    return client.host if client else "unknown"


_RATE_LOG: dict[str, deque] = {}
_RATE_LOCK = threading.Lock()


def _take_rate_slot(request: Request) -> int | None:
    """Consume one rate-limit slot, or return seconds until the caller may retry."""
    if RATE_LIMIT_PER_MINUTE <= 0:
        return None
    now = time.monotonic()
    ip = _client_ip(request)
    with _RATE_LOCK:
        if len(_RATE_LOG) > 10000:
            _RATE_LOG.clear()
        hits = _RATE_LOG.setdefault(ip, deque())
        while hits and now - hits[0] >= RATE_LIMIT_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= RATE_LIMIT_PER_MINUTE:
            return max(1, int(RATE_LIMIT_WINDOW_SECONDS - (now - hits[0])) + 1)
        hits.append(now)
        return None


@app.middleware("http")
async def request_context(request: Request, call_next):
    request.state.request_id = str(uuid.uuid4())
    request_id = request.state.request_id

    # Reject an obviously oversized body before the parser buffers it. The
    # allowance covers multipart boundaries and headers; the exact file size is
    # still checked in the handler.
    if request.method == "POST" and request.url.path == "/api/upload-image":
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > MAX_UPLOAD_BYTES + 65536:
            response = _error(
                request,
                413,
                "payload_too_large",
                "The uploaded image is too large.",
                extra={"limit_bytes": MAX_UPLOAD_BYTES},
            )
            response.headers["X-Request-ID"] = request_id
            return response

    try:
        response = await call_next(request)
    except Exception:
        # Log the traceback server-side; never return exception text to a caller.
        import logging
        logging.exception("Unhandled error for %s %s", request.method, request.url.path)
        response = _error(request, 500, "internal_error", "An internal error occurred.")
    response.headers["X-Request-ID"] = _request_id(request) or ""
    return response


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return _error(request, exc.status, exc.code, exc.message,
                  field_errors=exc.field_errors, retryable=exc.retryable,
                  retry_after=exc.retry_after, extra=exc.extra)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    fields = [
        {"field": ".".join(str(part) for part in error["loc"][1:]), "message": error["msg"]}
        for error in exc.errors()
    ]
    return _error(request, 422, "validation_error", "Invalid request.", field_errors=fields)


@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, exc: HTTPException):
    return _error(request, exc.status_code, "http_error", str(exc.detail))


@app.get("/api/health")
def health_check(
    request: Request,
    x_auth_token: str | None = Header(default=None, alias="X-Auth-Token"),
):
    """Endpoint the frontend polls to confirm the backend is online.

    When a passcode is configured, a supplied token is validated here so the
    client can unlock without triggering an OCR job. With no token the response
    only reports that a passcode is required.
    """
    if ACCESS_TOKEN and x_auth_token is not None and not secrets.compare_digest(
        x_auth_token, ACCESS_TOKEN
    ):
        raise ApiError(401, "unauthorized", "Invalid or missing passcode.")
    return _success({"status": "ok", "auth_required": bool(ACCESS_TOKEN)}, request)


@app.post("/api/upload-image", dependencies=[Depends(require_token)])
async def process_image(request: Request, file: UploadFile = File(...),
                        language: str = Form("en"),
                        source_language: str = Form("auto")):
    """Handle image upload, preprocessing, OCR, and translation."""
    retry_after = _take_rate_slot(request)
    if retry_after is not None:
        raise ApiError(
            429,
            "rate_limited",
            "Too many uploads. Try again shortly.",
            retryable=True,
            retry_after=retry_after,
        )

    target = language.strip().lower()
    if target not in SUPPORTED_LANGUAGES:
        raise ApiError(
            422,
            "unsupported_language",
            "Unsupported target language.",
            field_errors=[{"field": "language", "message": "Choose a supported language code."}],
            extra={"supported_languages": sorted(SUPPORTED_LANGUAGES)},
        )
    source = source_language.strip().lower()
    if source != "auto" and source not in CANDIDATE_LANGUAGES:
        raise ApiError(
            422,
            "unsupported_source_language",
            "Unsupported source language.",
            field_errors=[{"field": "source_language", "message": "Choose a supported source language code."}],
            extra={"supported_source_languages": sorted(CANDIDATE_LANGUAGES)},
        )

    contents = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(contents) > MAX_UPLOAD_BYTES:
        raise ApiError(
            413,
            "payload_too_large",
            "The uploaded image is too large.",
            field_errors=[{"field": "file", "message": "Use a smaller image."}],
            extra={"limit_bytes": MAX_UPLOAD_BYTES},
        )
    if not contents:
        raise ApiError(
            422,
            "invalid_image",
            "The uploaded file is empty.",
            field_errors=[{"field": "file", "message": "Choose an image with content."}],
        )

    try:
        img = load_image(contents)
    except ValueError as exc:
        raise ApiError(
            422,
            "invalid_image",
            str(exc),
            field_errors=[{"field": "file", "message": str(exc)}],
        )

    thresh = preprocess_for_ocr(img)

    try:
        with ocr_slot(timeout=OCR_WAIT_SECONDS):
            detected_text, avg_confidence, used_source = extract_text_with_source(
                thresh, source
            )
    except OcrBusyError:
        raise ApiError(
            503,
            "ocr_busy",
            "The OCR service is busy. Try again shortly.",
            retryable=True,
            retry_after=3,
        )
    except Exception:
        raise ApiError(
            503,
            "ocr_unavailable",
            "The OCR service is unavailable.",
            retryable=True,
            retry_after=5,
        )

    no_text = detected_text == "No text detected."
    if no_text:
        translated_text = detected_text
    else:
        try:
            translated_text = translate_text(detected_text, target, timeout=TRANSLATION_TIMEOUT)
        except TranslationTimeoutError:
            raise ApiError(
                504,
                "upstream_timeout",
                "The translation service timed out.",
                retryable=True,
                retry_after=5,
            )
        except TranslationError:
            raise ApiError(
                503,
                "translation_unavailable",
                "The translation service is unavailable.",
                retryable=True,
                retry_after=10,
            )

    return _success({
        "confidence": round(avg_confidence, 1),
        "detected_text": detected_text,
        "source_language": used_source,
        "translated_text": translated_text,
        "preprocessed_image": encode_png_base64(thresh),
        "status": "no_text" if no_text else "ok",
    }, request)


@app.get("/")
def serve_frontend():
    """Serve the self-contained frontend at / so http://localhost:8000 opens
    the app and /api/* calls share the same origin (no file:// or CORS issues)."""
    return FileResponse(str(os.path.join(BASE_DIR, "index.html")))


@app.get("/sw.js")
def service_worker():
    """Service worker must be served from the app root with a JS MIME type."""
    return FileResponse(
        os.path.join(BASE_DIR, "sw.js"),
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/manifest.webmanifest")
def web_manifest():
    return FileResponse(
        os.path.join(BASE_DIR, "manifest.webmanifest"),
        media_type="application/manifest+json",
    )


app.mount("/icons", StaticFiles(directory=os.path.join(BASE_DIR, "icons")), name="icons")

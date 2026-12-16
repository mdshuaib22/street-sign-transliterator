import contextlib
import io

import pytest
from PIL import Image
from fastapi.testclient import TestClient

import main
from ocr import OcrBusyError


client = TestClient(main.app)


@pytest.fixture(autouse=True)
def _reset_rate_limit_state():
    main._RATE_LOG.clear()
    yield
    main._RATE_LOG.clear()


def png_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (40, 40), (255, 255, 255)).save(buffer, format="PNG")
    return buffer.getvalue()


def upload(language="en", content=None, source_language="auto", headers=None):
    return client.post(
        "/api/upload-image",
        files={"file": ("sign.png", png_bytes() if content is None else content, "image/png")},
        data={"language": language, "source_language": source_language},
        headers=headers or {},
    )


def raising(exc):
    def fail(*args, **kwargs):
        raise exc
    return fail


def test_health_envelope():
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"] == 1
    assert body["request_id"]
    assert response.headers["X-Request-ID"] == body["request_id"]


def test_root_serves_frontend():
    response = client.get("/")
    assert response.status_code == 200
    assert "Street Sign Translator" in response.text


def test_upload_success(monkeypatch):
    monkeypatch.setattr(
        main, "extract_text_with_source",
        lambda img, source="auto": ("STOP", 92.5, "eng"),
    )
    monkeypatch.setattr(main, "translate_text", lambda text, lang, timeout=None: "STOP")
    response = upload("en")
    assert response.status_code == 200
    body = response.json()
    assert body["confidence"] == 92.5
    assert body["detected_text"] == "STOP"
    assert body["source_language"] == "eng"
    assert body["translated_text"] == "STOP"
    assert body["status"] == "ok"
    assert body["preprocessed_image"]


def test_translation_receives_bounded_timeout(monkeypatch):
    seen = {}

    def fake(text, lang, timeout=None):
        seen["timeout"] = timeout
        return "RARR"

    monkeypatch.setattr(
        main, "extract_text_with_source",
        lambda img, source="auto": ("STOP", 80.0, "eng"),
    )
    monkeypatch.setattr(main, "translate_text", fake)
    response = upload("fr")
    assert response.status_code == 200
    assert seen["timeout"] == main.TRANSLATION_TIMEOUT


def test_translation_to_english_is_not_skipped(monkeypatch):
    seen = []

    def fake(text, lang, timeout=None):
        seen.append(lang)
        return "HELLO"

    monkeypatch.setattr(
        main, "extract_text_with_source",
        lambda img, source="auto": ("नमस्ते", 80.0, "hin"),
    )
    monkeypatch.setattr(main, "translate_text", fake)
    response = upload("en")
    assert response.status_code == 200
    body = response.json()
    assert body["translated_text"] == "HELLO"
    assert body["source_language"] == "hin"
    assert seen == ["en"]


def test_no_text_is_explicit_status(monkeypatch):
    monkeypatch.setattr(
        main, "extract_text_with_source",
        lambda img, source="auto": ("No text detected.", 0.0, "eng"),
    )
    monkeypatch.setattr(main, "translate_text",
                        raising(AssertionError("should not call translation")))
    response = upload("fr")
    assert response.status_code == 200
    assert response.json()["status"] == "no_text"
    assert response.json()["translated_text"] == "No text detected."


def test_invalid_image_is_client_error():
    response = upload(content=b"not an image")
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "invalid_image"
    assert body["error"]["field_errors"][0]["field"] == "file"
    assert body["detail"]


def test_empty_upload_is_client_error():
    response = upload(content=b"")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_image"


def test_unsupported_language():
    response = upload("xx")
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "unsupported_language"
    assert "fr" in body["supported_languages"]


def test_unsupported_source_language():
    response = upload("en", source_language="xx")
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "unsupported_source_language"
    assert "hin" in body["supported_source_languages"]


def test_missing_file_validation_error():
    response = client.post("/api/upload-image", data={"language": "en"})
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["field_errors"][0]["field"] == "file"


def test_translation_upstream_failure_is_503(monkeypatch):
    monkeypatch.setattr(
        main, "extract_text_with_source",
        lambda img, source="auto": ("STOP", 80.0, "eng"),
    )
    monkeypatch.setattr(main, "translate_text", raising(main.TranslationError()))
    response = upload("fr")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "translation_unavailable"
    assert body["error"]["retryable"] is True
    assert response.headers["Retry-After"] == "10"


def test_translation_timeout_is_504(monkeypatch):
    monkeypatch.setattr(
        main, "extract_text_with_source",
        lambda img, source="auto": ("STOP", 80.0, "eng"),
    )
    monkeypatch.setattr(main, "translate_text", raising(main.TranslationTimeoutError()))
    response = upload("fr")
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "upstream_timeout"
    assert response.headers["Retry-After"] == "5"


def test_ocr_failure_is_503(monkeypatch):
    monkeypatch.setattr(
        main, "extract_text_with_source",
        raising(RuntimeError("tesseract exploded")),
    )
    response = upload("en")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "ocr_unavailable"
    assert body["error"]["retryable"] is True
    assert "tesseract exploded" not in response.text


def test_payload_over_bound_is_413(monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 32)
    response = upload(content=b"x" * 64)
    assert response.status_code == 413
    body = response.json()
    assert body["error"]["code"] == "payload_too_large"
    assert body["limit_bytes"] == 32


def test_no_wildcard_cors_by_default():
    response = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers


def test_upload_requires_passcode_when_configured(monkeypatch):
    monkeypatch.setattr(main, "ACCESS_TOKEN", "s3cret")
    monkeypatch.setattr(
        main, "extract_text_with_source", lambda img, source="auto": ("STOP", 90.0, "eng")
    )
    monkeypatch.setattr(main, "translate_text", lambda text, lang, timeout=None: "STOP")

    denied = upload("en")
    assert denied.status_code == 401
    assert denied.json()["error"]["code"] == "unauthorized"

    wrong = upload("en", headers={"X-Auth-Token": "wrong"})
    assert wrong.status_code == 401

    accepted = upload("en", headers={"X-Auth-Token": "s3cret"})
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "ok"


def test_health_reports_passcode_required(monkeypatch):
    monkeypatch.setattr(main, "ACCESS_TOKEN", "s3cret")

    anonymous = client.get("/api/health")
    assert anonymous.status_code == 200
    assert anonymous.json()["auth_required"] is True

    wrong = client.get("/api/health", headers={"X-Auth-Token": "wrong"})
    assert wrong.status_code == 401

    right = client.get("/api/health", headers={"X-Auth-Token": "s3cret"})
    assert right.status_code == 200
    # The flag describes the server (a passcode is configured), not the caller.
    assert right.json()["auth_required"] is True


def test_unknown_route_returns_error_envelope():
    response = client.get("/api/does-not-exist")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "http_error"
    assert body["detail"]
    assert body["request_id"] == response.headers["X-Request-ID"]


def test_oversized_content_length_is_rejected_before_processing(monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 1024)

    def must_not_run(*args, **kwargs):
        raise AssertionError("OCR ran for an oversized body")

    monkeypatch.setattr(main, "extract_text_with_source", must_not_run)

    response = client.post(
        "/api/upload-image",
        content=b"x" * (1024 + 65536 + 10),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 413
    body = response.json()
    assert body["error"]["code"] == "payload_too_large"
    assert body["limit_bytes"] == 1024
    assert response.headers["X-Request-ID"] == body["request_id"]


def test_rate_limit_returns_429(monkeypatch):
    monkeypatch.setattr(main, "RATE_LIMIT_PER_MINUTE", 2)
    monkeypatch.setattr(
        main, "extract_text_with_source", lambda img, source="auto": ("STOP", 90.0, "eng")
    )
    monkeypatch.setattr(main, "translate_text", lambda text, lang, timeout=None: "STOP")

    assert upload("en").status_code == 200
    assert upload("en").status_code == 200

    limited = upload("en")
    assert limited.status_code == 429
    body = limited.json()
    assert body["error"]["code"] == "rate_limited"
    assert body["error"]["retryable"] is True
    assert limited.headers["Retry-After"].isdigit()

    # The health probe is polled by the UI and is not counted.
    assert client.get("/api/health").status_code == 200


def test_ocr_busy_returns_503(monkeypatch):
    @contextlib.contextmanager
    def busy_slot(*args, **kwargs):
        raise OcrBusyError()
        yield

    monkeypatch.setattr(main, "ocr_slot", busy_slot)
    monkeypatch.setattr(
        main, "extract_text_with_source", lambda img, source="auto": ("STOP", 90.0, "eng")
    )
    monkeypatch.setattr(main, "translate_text", lambda text, lang, timeout=None: "STOP")

    response = upload("en")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ocr_busy"
    assert response.headers["Retry-After"] == "3"


def test_ocr_semaphore_returns_503_when_saturated(monkeypatch):
    import threading

    import ocr as ocr_module

    monkeypatch.setattr(main, "OCR_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(ocr_module, "_OCR_SEMAPHORE", threading.BoundedSemaphore(1))

    release = threading.Event()
    started = threading.Event()

    def blocking_ocr(img, source="auto"):
        started.set()
        release.wait(timeout=5)
        return ("STOP", 90.0, "eng")

    monkeypatch.setattr(main, "extract_text_with_source", blocking_ocr)
    monkeypatch.setattr(main, "translate_text", lambda text, lang, timeout=None: "STOP")

    results = {}
    second_client = TestClient(main.app)

    def first_upload():
        results["first"] = TestClient(main.app).post(
            "/api/upload-image",
            files={"file": ("sign.png", png_bytes(), "image/png")},
            data={"language": "en", "source_language": "auto"},
        )

    thread = threading.Thread(target=first_upload)
    thread.start()
    assert started.wait(timeout=5)

    saturated = second_client.post(
        "/api/upload-image",
        files={"file": ("sign.png", png_bytes(), "image/png")},
        data={"language": "en", "source_language": "auto"},
    )
    assert saturated.status_code == 503
    assert saturated.json()["error"]["code"] == "ocr_busy"

    release.set()
    thread.join(timeout=5)
    assert results["first"].status_code == 200


def test_manifest_is_valid_and_links_icons():
    response = client.get("/manifest.webmanifest")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/manifest+json")

    manifest = response.json()
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == "/"
    assert manifest["scope"] == "/"
    srcs = {icon["src"] for icon in manifest["icons"]}
    assert {"/icons/icon-192.png", "/icons/icon-512.png", "/icons/icon-512-maskable.png"} <= srcs

    for src in srcs:
        asset = client.get(src)
        assert asset.status_code == 200
        assert asset.headers["content-type"].startswith("image/png")


def test_service_worker_is_served_as_javascript_with_no_cache():
    response = client.get("/sw.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.headers["cache-control"] == "no-cache"
    assert "signlens-v3" in response.text


def test_frontend_declares_pwa_metadata():
    body = client.get("/").text
    assert 'rel="manifest" href="/manifest.webmanifest"' in body
    assert "apple-touch-icon" in body
    assert "/sw.js" in body
    assert 'name="apple-mobile-web-app-capable" content="yes"' in body

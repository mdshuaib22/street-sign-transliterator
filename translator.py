import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError

import requests

try:
    # curl_cffi impersonates Chrome's TLS fingerprint, which Google's free
    # endpoint requires; plain requests is rate-limited from some networks.
    from curl_cffi import requests as _http
except ImportError:  # pragma: no cover
    import requests as _http

# Second transport, also bounded, used only if the first fails. Kept distinct
# so a TLS/transport problem on one can be worked around without an
# unbounded call.
_HTTP_CLIENTS = (_http, requests) if _http is not requests else (_http,)

_GTX_URL = "https://translate.googleapis.com/translate_a/single"

_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="translator")

# One slot per in-flight call. The slot is released when the work finishes, not
# when the client gives up, so a hung call cannot be replaced by a new one and
# the pool cannot be silently overrun.
_TRANSLATOR_SLOTS = threading.BoundedSemaphore(
    max(1, int(os.getenv("TRANSLATOR_MAX_CONCURRENCY", "4")))
)


class TranslationError(Exception):
    """The translation upstream could not produce a result."""


class TranslationTimeoutError(TranslationError):
    """The translation upstream exceeded the caller's budget."""


def _translate_gt(text: str, language: str, timeout: float, client=_http) -> str:
    """Translate with Google's free web endpoint (source auto-detected)."""
    response = client.get(
        _GTX_URL,
        params={
            "client": "gtx",
            "sl": "auto",
            "tl": language,
            "dt": "t",
            "q": text,
        },
        timeout=timeout,
        headers={"User-Agent": "signlens/1.0"},
    )
    response.raise_for_status()
    payload = response.json()
    segments = payload[0] if payload else None
    if not segments:
        raise TranslationError("Translation service returned an empty result.")
    return "".join(segment[0] for segment in segments if segment and segment[0])


def translate_text(detected_text: str, language: str, timeout: float | None = None) -> str:
    """Translate detected text to the requested language code.

    `timeout` is seconds; the call runs in a bounded worker so the event loop
    stays free, and a timeout becomes a typed error instead of a fake success.
    """
    if detected_text == "No text detected.":
        return detected_text

    budget = timeout or 15.0

    def call():
        started = time.monotonic()
        last_error = None
        for client in _HTTP_CLIENTS:
            remaining = budget - (time.monotonic() - started)
            if remaining <= 0.5:
                break
            try:
                return _translate_gt(detected_text, language, remaining, client)
            except Exception as exc:
                last_error = exc
        raise TranslationError("Translation service unavailable.") from last_error

    if not _TRANSLATOR_SLOTS.acquire(timeout=min(5.0, budget)):
        raise TranslationTimeoutError("The translator is busy. Try again shortly.")

    try:
        future = _executor.submit(call)
    except Exception:
        _TRANSLATOR_SLOTS.release()
        raise

    try:
        return future.result(timeout=budget)
    except FutureTimeoutError as exc:
        raise TranslationTimeoutError(
            f"Translation timed out after {budget}s."
        ) from exc
    except TranslationError:
        raise
    except Exception as exc:
        raise TranslationError("Translation service unavailable.") from exc
    finally:
        # Release only once the worker is actually finished, so a call the
        # client timed out but the worker is still running keeps its slot.
        future.add_done_callback(lambda _: _TRANSLATOR_SLOTS.release())


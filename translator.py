from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError

from deep_translator import GoogleTranslator

try:
    # curl_cffi impersonates Chrome's TLS fingerprint, which Google's free
    # endpoint requires; plain requests is rate-limited from some networks.
    from curl_cffi import requests as _http
except ImportError:  # pragma: no cover
    import requests as _http

_GTX_URL = "https://translate.googleapis.com/translate_a/single"

_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="translator")


class TranslationError(Exception):
    """The translation upstream could not produce a result."""


class TranslationTimeoutError(TranslationError):
    """The translation upstream exceeded the caller's budget."""


def _translate_gt(text: str, language: str, timeout: float) -> str:
    """Translate with Google's free web endpoint (source auto-detected)."""
    response = _http.get(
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
        try:
            return _translate_gt(detected_text, language, budget)
        except Exception:
            # Fall back to the library client if the direct endpoint fails.
            translator = GoogleTranslator(source="auto", target=language)
            return translator.translate(detected_text)

    try:
        return _executor.submit(call).result(timeout=budget)
    except FutureTimeoutError as exc:
        raise TranslationTimeoutError(
            f"Translation timed out after {budget}s."
        ) from exc
    except TranslationError:
        raise
    except Exception as exc:
        raise TranslationError("Translation service unavailable.") from exc


import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from functools import lru_cache

import pytesseract

# Tesseract isn't on PATH by default in this Windows install; pin the known binary.
_tesseract_bin = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
if os.path.exists(_tesseract_bin):
    pytesseract.pytesseract.tesseract_cmd = _tesseract_bin

# Tesseract language codes -> Unicode blocks used to judge whether OCR output
# actually matches the language it was run with.
_SCRIPT_RANGES = {
    "eng": [(0x0041, 0x005A), (0x0061, 0x007A), (0x00C0, 0x024F),
            (0x00AA, 0x00AA), (0x00B5, 0x00B5), (0x00B9, 0x00BA),
            (0x00BC, 0x00BE), (0x00BF, 0x00BF)],
    "hin": [(0x0900, 0x097F)],
    "mar": [(0x0900, 0x097F)],
    "ben": [(0x0980, 0x09FF)],
    "asm": [(0x0980, 0x09FF)],
    "guj": [(0x0A80, 0x0AFF)],
    "pan": [(0x0A00, 0x0A7F)],
    "ori": [(0x0B00, 0x0B7F)],
    "tam": [(0x0B80, 0x0BFF)],
    "tel": [(0x0C00, 0x0C7F)],
    "kan": [(0x0C80, 0x0CFF)],
    "mal": [(0x0D00, 0x0D7F)],
    "ara": [(0x0600, 0x06FF), (0x0750, 0x077F)],
}

# Every candidate runs in parallel when source="auto"; the best script/confidence
# match wins. Add languages here and install their traineddata files.
CANDIDATE_LANGUAGES = (
    "eng hin mar ben guj pan ori tam tel kan mal asm ara".split()
)

# Auto-detection spawns one Tesseract process per candidate language (plus a
# combined pass for bilingual signs), so concurrency here caps the total number
# of subprocesses the process can fan out to.
_OCR_SEMAPHORE = threading.BoundedSemaphore(
    max(1, int(os.getenv("OCR_MAX_CONCURRENCY", "2")))
)


class OcrBusyError(Exception):
    """No OCR slot was acquired within the wait budget."""


@contextmanager
def ocr_slot(timeout: float = 5.0):
    """Hold one OCR slot for the duration of the block."""
    if not _OCR_SEMAPHORE.acquire(timeout=timeout):
        raise OcrBusyError()
    try:
        yield
    finally:
        _OCR_SEMAPHORE.release()


@lru_cache(maxsize=1)
def _installed_languages() -> frozenset[str]:
    try:
        return frozenset(pytesseract.get_languages(config=""))
    except Exception:
        return frozenset()


def _run_ocr(thresh, language: str) -> tuple[str, float]:
    ocr_data = pytesseract.image_to_data(
        thresh, lang=language, output_type=pytesseract.Output.DICT
    )

    texts = []
    confidences = []

    for i in range(len(ocr_data["text"])):
        text = (ocr_data["text"][i] or "").strip()
        try:
            conf = int(ocr_data["conf"][i])
        except (TypeError, ValueError):
            conf = -1

        # Tesseract returns -1 for empty spaces, so we filter those out
        if text and conf > -1:
            texts.append(text)
            confidences.append(conf)

    detected_text = " ".join(texts)
    avg_confidence = sum(confidences) / len(confidences) if confidences else 0.0

    if not detected_text:
        detected_text = "No text detected."

    return detected_text, avg_confidence


def _script_ratio(text: str, language: str) -> float:
    """Share of letters in `text` that belong to `language`'s script."""
    ranges = _SCRIPT_RANGES.get(language)
    if ranges is None:
        return 1.0
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    matched = sum(
        1 for ch in letters if any(low <= ord(ch) <= high for low, high in ranges)
    )
    return matched / len(letters)


def _score(detected: str, confidence: float, language: str) -> float:
    if not detected or detected == "No text detected." or confidence <= 0:
        return -1.0
    # Confidence first, but a language whose script doesn't match the glyphs
    # should not win just because Tesseract was confident about gibberish.
    return confidence * (0.55 + 0.45 * _script_ratio(detected, language))


_SCRIPT_FAMILIES = {
    "eng": "latin",
    "hin": "devanagari",
    "mar": "devanagari",
    "ben": "bengali",
    "asm": "bengali",
    "guj": "gujarati",
    "pan": "gurmukhi",
    "ori": "oriya",
    "tam": "tamil",
    "tel": "telugu",
    "kan": "kannada",
    "mal": "malayalam",
    "ara": "arabic",
}

_FAMILY_LANGUAGES = {}
for _language, _family in _SCRIPT_FAMILIES.items():
    _FAMILY_LANGUAGES.setdefault(_family, []).append(_language)
del _language, _family


_COMMON_ENGLISH_WORDS = {
    "station", "bus", "car", "auto", "taxi", "hotel", "restaurant", "cafe",
    "bar", "main", "road", "street", "park", "market", "bank", "hospital",
    "police", "fire", "open", "closed", "enter", "exit", "parking", "delivery",
    "door", "welcome", "hello", "name", "phone", "water", "tea", "food",
    "menu", "ticket", "passport", "airport", "train", "metro", "information",
    "entrance", "lift", "stairs", "toilet", "wash", "room", "rent",
    "apartment", "office", "school", "college", "university", "clinic",
    "dentist", "pharmacy", "atm", "store", "shop", "gift", "tour", "map",
    "direction", "left", "right", "straight", "near", "far", "stop", "no",
    "yes", "man", "woman", "children", "sold", "for", "lease", "service",
    "emergency", "ambulance", "fuel", "petrol", "diesel", "toll", "bridge",
    "tunnel", "junction", "roundabout", "speed", "limit", "danger", "caution",
    "roadwork", "walking", "bicycle", "entry", "guest", "resident", "visiting",
    "payment", "cash", "card", "receipt", "staff", "management",
}


def _eng_text_plausible(text: str) -> bool:
    words = {
        word.strip(".,:;!?()[]\"'").lower()
        for word in text.split()
        if len(word.strip(".,:;!?()[]\"'")) >= 3
    }
    return bool(words & _COMMON_ENGLISH_WORDS)


def _script_family(language: str) -> str:
    return _SCRIPT_FAMILIES.get(language, "other")


def _family_ratio(text: str, family: str) -> float:
    """Share of letters in `text` belonging to any language in `family`."""
    ranges = []
    for lang in _FAMILY_LANGUAGES.get(family, []):
        ranges.extend(_SCRIPT_RANGES.get(lang, []))
    if not ranges:
        return 1.0
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    matched = sum(
        1 for ch in letters if any(low <= ord(ch) <= high for low, high in ranges)
    )
    return matched / len(letters)


def extract_text_and_confidence(
    thresh, language: str = "eng"
) -> tuple[str, float]:
    """Run Tesseract with one language and return text + average confidence."""
    return _run_ocr(thresh, language)


def extract_text_with_source(
    thresh, source: str = "auto"
) -> tuple[str, float, str]:
    """Return (text, confidence, language) for an image.

    With source="auto" every installed candidate language is tried in parallel
    and the result whose script and confidence best fit that language wins.
    An explicit `source` skips detection and runs only that language.
    """
    installed = _installed_languages()

    if source and source != "auto":
        if source not in installed:
            raise RuntimeError(f"OCR language not installed: {source}")
        text, confidence = _run_ocr(thresh, source)
        return text, confidence, source

    languages = [lang for lang in CANDIDATE_LANGUAGES if lang in installed]
    if not languages and "eng" in installed:
        languages = ["eng"]
    if not languages:
        raise RuntimeError("No OCR languages installed.")

    if len(languages) == 1:
        text, confidence = _run_ocr(thresh, languages[0])
        return text, confidence, languages[0]

    results: dict[str, tuple[str, float]] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(languages))) as pool:
        futures = {pool.submit(_run_ocr, thresh, lang): lang for lang in languages}
        for future in as_completed(futures):
            language = futures[future]
            try:
                results[language] = future.result()
            except Exception:
                # A missing/corrupt traineddata file must not sink the whole
                # upload; fall back to whichever languages did run.
                pass

    if not results:
        text, confidence = _run_ocr(thresh, languages[0])
        return text, confidence, languages[0]

    best_language = max(
        results,
        key=lambda lang: _score(results[lang][0], results[lang][1], lang),
    )
    best_text, best_confidence = results[best_language]

    # Bilingual signs: when a different script is also clearly present, OCR the
    # two languages together so both parts of the sign are returned.
    best_family = _script_family(best_language)
    non_latin = None
    if best_language == "eng":
        other_language = None
        for language, (text, confidence) in results.items():
            if _script_family(language) == "latin":
                continue
            if confidence >= 50 and _script_ratio(text, language) >= 0.8:
                if other_language is None or _score(
                    text, confidence, language
                ) > _score(
                    results[other_language][0],
                    results[other_language][1],
                    other_language,
                ):
                    other_language = language
        non_latin = other_language
    else:
        eng_text, eng_confidence = results.get("eng", ("", 0.0))
        if (
            eng_confidence >= 40
            and _script_ratio(eng_text, "eng") >= 0.8
            and _eng_text_plausible(eng_text)
        ):
            non_latin = best_language

    if non_latin:
        combined = f"eng+{non_latin}"
        try:
            combined_text, combined_confidence = _run_ocr(thresh, combined)
        except Exception:
            combined_text, combined_confidence = "", 0.0
        other_family = (
            "latin" if non_latin == best_language else _script_family(non_latin)
        )
        eng_confidence = results.get("eng", ("", 0.0))[1]
        if (
            combined_text
            and combined_text != "No text detected."
            and _family_ratio(combined_text, best_family) >= 0.15
            and _family_ratio(combined_text, other_family) >= 0.15
            and combined_confidence
            >= max(35.0, min(best_confidence, eng_confidence) - 25.0)
        ):
            return combined_text, combined_confidence, combined

    return best_text, best_confidence, best_language

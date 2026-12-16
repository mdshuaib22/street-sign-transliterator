# SignLens — Backend Service Contract v3

Status: prepared 2026-12-16 from source inspection, with the hardening in this file implemented
and verified (see observed_integration_evidence/v1). No server was left running, no migration was
applied, and no deployment was performed. A contract is not a running service.

Supersedes v2 (2026-12-16) and the 2026-11-25 draft. v2 described an earlier build: no passcode,
no request ids, no 413/503/504 mapping, a wildcard CORS origin, no `/sw.js` or
`/manifest.webmanifest`, and — falsely — that 404/405 returned the error envelope. Today's work
closed those and added rate limiting, OCR concurrency bounds, translator slot accounting, and
tests for the passcode paths and unknown routes.

Stack: Python 3.11 (Docker `python:3.11-slim`), FastAPI 0.111.0, uvicorn 0.29.0,
python-multipart 0.0.9, Pillow 10.3.0, numpy 1.26.4, opencv-python-headless 4.9.0.80,
pytesseract 0.3.10, curl-cffi 0.17.1, requests 2.31.0, pytest 8.2.2. Datastore: none.
`deep-translator` is no longer imported by the application and has been removed from
requirements.txt. An untracked scratch file at the repo root (`import base64.py`) still imports it;
delete that file or restore the pin if the experiment is still wanted.

Per-stack note: the skill's references are stack-neutral (`service-contract.md`,
`schema-migration.md`, `consumer-impact.md`, `contract-tests.md`). There is no FastAPI-specific
reference in this skill set, so the executor reads `main.py` as the nearest sibling handler plus
FastAPI's own routing, dependency-injection, and validation docs.

## backend_service_contract/v1

| Route | Operation | Safe / idempotent | Caller class | Request | Response (observed) | Bounds |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /` | Serve `index.html` via `FileResponse` | Safe | public browser | none | `text/html` | none |
| `GET /api/health` | Liveness + passcode probe; not counted against the rate limit | Safe | public browser, machine probe | optional `X-Auth-Token` header | `version`, `status: "ok"`, `request_id`, `auth_required` | none |
| `POST /api/upload-image` | Reject oversized `Content-Length` → rate-limit check → decode → preprocess → OCR (bounded concurrency) → translate (bounded pool) → return preview | No persisted effect; not idempotent in cost (each call spends OCR and possibly a translation request) | public browser; passcode-protected when `ACCESS_TOKEN` is set | `multipart/form-data`: `file` (required), `language` (default `en`), `source_language` (default `auto`) | Flat success: `version`, `status` (`ok` / `no_text`), `request_id`, `confidence`, `detected_text`, `source_language`, `translated_text`, `preprocessed_image` | `MAX_UPLOAD_BYTES` default 10 MiB, `TRANSLATION_TIMEOUT` default 15 s, 60 uploads/min/IP, 2 concurrent OCR slots, 4 in-flight translations |
| `GET /sw.js` | Serve service worker | Safe | public browser (PWA) | none | `text/javascript`, `Cache-Control: no-cache` | none |
| `GET /manifest.webmanifest` | Serve web manifest | Safe | public browser (PWA) | none | `application/manifest+json` | none |
| `GET /icons/*` | Static assets | Safe | public browser (PWA) | path | file bytes | none |

Config: `MAX_UPLOAD_BYTES` (default 10485760), `TRANSLATION_TIMEOUT` (default 15),
`RATE_LIMIT_PER_MINUTE` (default 60, `0` disables), `OCR_MAX_CONCURRENCY` (default 2),
`OCR_WAIT_SECONDS` (default 5), `TRANSLATOR_MAX_CONCURRENCY` (default 4),
`ALLOWED_ORIGINS` (empty → no CORS middleware), `ACCESS_TOKEN` (empty → no auth).

Concurrency and integrity: no datastore, no rows, no uniqueness constraint, no stored idempotency
key, no lost-update guard. The endpoint is stateless; every call is independent. The real guard
is cost, and it now exists in three places: a per-IP rate limit, a semaphore bounding OCR
subprocess fan-out, and a semaphore plus fixed worker pool bounding translation calls.

Load characteristics, now bounded rather than open:
- OCR: auto-detection runs up to 13 Tesseract invocations in parallel per upload (plus a combined
  `eng+<lang>` pass for bilingual signs). `OCR_MAX_CONCURRENCY` caps concurrent uploads, so the
  process can fan out to at most ~14 x that many subprocesses.
- Translation: a module pool of 4 workers with a matching semaphore. A call that cannot acquire
  a slot within 5 seconds raises `TranslationTimeoutError` → 504 instead of queueing. The slot
  is released when the worker finishes, not when the client gives up, so a timed-out call cannot
  be silently replaced and the pool cannot be overrun.

## auth_boundary_map/v1

| Path | Caller class | Authentication | Authorization | Failure mode when missing |
| --- | --- | --- | --- | --- |
| `GET /`, `/sw.js`, `/manifest.webmanifest`, `/icons/*` | public browser | none | none | any internet caller can reach the shell and static assets |
| `GET /api/health` | public browser, machine probe | none required; token optional and checked when supplied | none | 200 with `auth_required: true` when a passcode is configured and no token is sent; only the flag is disclosed. Exempt from rate limiting |
| `POST /api/upload-image` | public browser | none when `ACCESS_TOKEN` is unset; shared passcode via `X-Auth-Token` when set | none beyond "holds the passcode" | 401 `unauthorized` when the token is missing or wrong; `compare_digest` is used |

Where trust changes: exactly two places, `require_token` (a FastAPI dependency on the upload
route) and the inline token check in `health_check`. There is no identity, no per-user scope,
no session, and no role. `ACCESS_TOKEN` is a shared secret, not authentication of a person.

`auth_required` means "a passcode is configured on the server", not "this caller is
authenticated". The frontend uses it to decide whether to show the lock screen; a valid token
still returns `true`, and the frontend relies on the token it already holds. Changing the field
to a per-request answer would break `initAuth`, which clears a stored token when the flag is
false — so it stays as is.

Observed risks:
- The frontend stores the passcode in `localStorage` (`signlens_token`) and resends it on every
  request. Any XSS on the origin reads it. There is no CSRF token, but the custom header means
  simple form posts cannot forge the request; a CORS wildcard with credentials would change that,
  and CORS is off unless `ALLOWED_ORIGINS` is set.
- With `ACCESS_TOKEN` unset the API is fully public and spends upstream translation calls. The
  README says this is intentional for local use, not a security property.
- The rate limiter keys on the socket peer address, not `X-Forwarded-For`, so a reverse proxy
  will see every caller as the proxy unless the app is configured to trust it. Behind a proxy the
  limit becomes a limit per proxy IP.

## error_path_table/v1

"Current" is observed source behaviour, the passing suite, and the live smoke run. "Required" is
what the contract requires the code to keep doing.

| Failure mode | Current behaviour | Status / code | Body | Retryable | Log / redaction |
| --- | --- | --- | --- | --- | --- |
| Missing `file` part | `RequestValidationError` handler | 422 `validation_error` | `detail`, `error{field_errors:[{field:"file"}]}` | no | field name only |
| Unsupported `language` | explicit check | 422 `unsupported_language` | `field_errors` + `supported_languages` | no | requested code |
| Unsupported `source_language` | explicit check | 422 `unsupported_source_language` | + `supported_source_languages` | no | requested code |
| Empty upload (`b""`) | explicit check | 422 `invalid_image` | `field_errors` on `file` | no | size only |
| Undecodable image | `load_image` raises `ValueError` | 422 `invalid_image` | `detail` = vendor message, `field_errors` on `file` | no | decode result, never bytes |
| Body over `MAX_UPLOAD_BYTES` by more than 64 KiB | middleware rejects on `Content-Length` before parsing | 413 `payload_too_large` | `limit_bytes`, `X-Request-ID` | no | size, never bytes |
| Body over the exact file-size bound | handler reads `MAX+1` and rejects | 413 `payload_too_large` | `limit_bytes` | no | size, never bytes |
| Rate limit exceeded | per-IP counter in the handler | 429 `rate_limited` | `detail`, `error{retryable:true}`, `Retry-After` | yes, after `Retry-After` | IP and limit, never credentials |
| No OCR slot within `OCR_WAIT_SECONDS` | `ocr_slot` raises `OcrBusyError` | 503 `ocr_busy` | generic message, `Retry-After: 3` | yes | slot state and wait |
| OCR raises (missing binary, bad traineddata) | any exception around `extract_text_with_source` | 503 `ocr_unavailable` | generic message, `Retry-After: 5` | yes | exception text server-side |
| Translation cannot get a pool slot | `_TRANSLATOR_SLOTS.acquire` times out | 504 `upstream_timeout` | generic message, `Retry-After: 5` | yes | pool size and wait |
| Translation upstream timeout | per-attempt HTTP budget shared across transports | 504 `upstream_timeout` | generic message, `Retry-After: 5` | yes | duration and budget |
| Translation failure after both transports | `TranslationError` | 503 `translation_unavailable` | generic message, `Retry-After: 10` | yes | upstream identity, duration |
| No text found | OCR returns sentinel; translation skipped | 200, `status: "no_text"`, `translated_text` echoes the sentinel | success shape | n/a | confidence and word count |
| Unhandled exception | middleware catches, logs traceback, returns envelope | 500 `internal_error` | generic message, `request_id` | no | stack server-side, redacted inputs |
| Unknown route or method | `HTTPException` handler registered on Starlette's class | 404/405 `http_error` | `detail` + `error` envelope | no | path only |

Gaps, stated plainly:
- The 413 pre-check trusts `Content-Length`; a chunked body or a lying header is not caught there,
  and Starlette still buffers the body before the handler sees it. A proxy body-limit is the only
  real ceiling for those cases.
- The rate limiter and the OCR/translator semaphores are per process. Running multiple uvicorn
  workers or replicas multiplies the effective limits; the Dockerfile runs a single worker.
- No 429 path exists for `/api/health` by design, and there is no global request-rate limit on
  the static routes.
- The translator fallback uses a second HTTP client with the remaining budget; if both fail the
  result is 503. There is no retry beyond that second attempt.

## response_shape_contract/v1

Observed shapes, which the frontend is built against:

Success (flat, not nested under `data`):
`{"version": 1, "status": "ok" | "no_text", "request_id": "...", ...endpoint fields}`

Error:
`{"detail": "human readable", "version": 1, "request_id": "...",
  "error": {"code": "stable_code", "message": "...", "field_errors": [{"field": "...", "message": "..."}],
            "retryable": false}}`
plus `Retry-After` on 429, 503, and 504.

Rules the surface keeps, and should keep:
- Clients branch on `error.code`, never on `message`; the frontend falls back to
  `payload.detail || payload.message || "Server error " + status`, so `detail` must stay.
- `version` and `request_id` are present on every response, including 404/405 and the early 413,
  and are echoed in `X-Request-ID`.
- `field_errors` is always an array (possibly empty), never absent.
- No pagination exists; no cursor contract is needed today. If scan history is added, use one
  cursor style keyed on `(created_at, id)` with a server-side maximum page size.

Compatibility: this revision added codes and headers but removed no field and changed no status
that the frontend reads, so it is not a breaking change and no window or sunset applies. If a
future change removes `detail`, flattens to a `data` envelope, or changes a status, name each
consumer first — `index.html` is the only in-repo one — then keep both shapes for a window and
set a sunset date. External callers are not enumerable.

## schema_migration_plan/v1

Not applicable. No datastore, ORM, tables, migration tooling, or persisted state; all state is
in the request and the client. No expand/backfill/switch/contract order and no rollback point.

If scan history, rate-limit counters that must survive restarts, or stored idempotency keys are
added, this becomes applicable: load `omh-relational-db` and the schema-migration reference, and
order every change expand → backfill → switch → contract with a named rollback point per step
before any DDL.

## consumer_impact_and_sunset/v1

Enumerated sources searched:

| Source | Result |
| --- | --- |
| This repository (all tracked files) | `index.html` is the only caller: `/api/health` at lines 1590 and 2166, `/api/upload-image` at 1875, error text from `payload.detail` at 1887, fields `confidence`, `detected_text`, `translated_text`, `source_language`, `preprocessed_image` at 1905-1906. Token in `localStorage` under `signlens_token`. |
| Generated client packages | none found |
| Spec history / commits | no OpenAPI file; `pom.xml` is empty; documented in this repo and `README.md` |
| Access logs, partner registries, user agents | not available in this workspace |

External consumers: **`consumers_not_enumerable`**. Docker binds `0.0.0.0` and the API is public
unless the operator sets `ACCESS_TOKEN`, so callers outside this repository cannot be discovered
from code. That is not a claim of zero breakage.

Per-consumer grading of this revision:
- `index.html` (in-repo, currently the only one): unaffected. It does not handle 429 or 503
  specially, but both carry `detail`, which its existing fallback displays, and neither removes a
  field it reads. The early 413 returns the same envelope shape as the handler 413.
- External callers (not enumerable): new codes are additive; no existing status or field changed.
  The one behavioural change is that unknown routes now return the envelope instead of
  `{"detail":"Not Found"}` — any caller parsing that exact bare body would notice, which is
  unlikely and is a correctness fix.

Evolution policy: not needed for this revision. If a break is ever proposed, use the v2 draft's
policy as the starting shape — 90-day window, dual-read in the frontend, `Deprecation` and
`Sunset` headers during the window, 410 after sunset — with dates set at the time.

## backend_implementation_handoff/v1

Implemented in this revision, not merely proposed:
- early `Content-Length` 413 in the request middleware (+64 KiB tolerance for multipart overhead),
- per-IP rate limit (`_take_rate_slot`, 60/min default, `/api/health` exempt, 10k-entry cap),
- `ocr_slot` semaphore (`OCR_MAX_CONCURRENCY`, 5 s wait → 503 `ocr_busy`),
- translator pool semaphore released on worker completion, with a 5 s acquire timeout → 504,
- two bounded HTTP transports for translation sharing one budget, removing the unbounded
  `deep-translator` call from the request path,
- `HTTPException` handler bound to Starlette's class so 404/405 return the envelope,
- 10 new tests (the seven backend cases plus manifest, service worker, and PWA meta tag checks).

Executor: done in this workspace; no further executor required for this change. If work resumes:
read `main.py` first, then `translator.py` and `ocr.py` as the domain seams. Keep their function
signatures; the suite's fake translator is the second implementation that earns the interface.

Still open, with owners:
1. Whether to ship with `ACCESS_TOKEN` set (recommended for anything reachable beyond localhost)
   and where the passcode is stored — the current browser storage is readable by any XSS.
2. Proxy-level body limit and rate limiting if the app is scaled past one worker, since the
   in-process counters do not compose.
3. Whether to trust `X-Forwarded-For` behind a proxy, which changes the rate-limit key.
4. Whether to delete the untracked scratch file `import base64.py`, which still imports the
   removed `deep-translator` dependency.

## observed_integration_evidence/v1

Observed 2026-12-16 in this workspace (Windows), not claimed as a deployment:

```
$ python3 -m compileall -q main.py ocr.py translator.py vision.py tests
compile OK

$ python3 -m pytest -q
26 passed, 1 warning in 3.59s
```

Repeated with the same result, so the concurrent OCR test is not flaky.

The suite covers the earlier 16 cases plus: passcode required/wrong/accepted on upload, passcode
health semantics (200 with flag, 401 wrong token, 200 right token), 404 envelope with
`X-Request-ID`, early 413 with OCR asserted not to run, 429 with `Retry-After` and health
exempt, 503 `ocr_busy` from a patched slot, and a real two-request saturation test against the
semaphore that expects one 200 and one 503. The three PWA tests check the manifest's
`display`/`start_url`/`scope` and that every icon returns `image/png`, that `/sw.js` is
`text/javascript` with `Cache-Control: no-cache` and the v3 cache name, and that the HTML
declares the manifest link, apple-touch-icon, SW target, and `apple-mobile-web-app-capable`.
The warning is the Starlette `httpx` TestClient deprecation, not an
application failure. The 404 test caught a real bug: the handler was bound to FastAPI's
`HTTPException` subclass, so unmatched routes returned Starlette's bare `{"detail":"Not Found"}`.
It is now bound to Starlette's class and returns the envelope.

Live smoke against a real uvicorn server on 127.0.0.1:8123 (single worker,
`RATE_LIMIT_PER_MINUTE=3`, `OCR_MAX_CONCURRENCY=2`), with a generated 900x300 PNG containing
"STOP 42" and a real Tesseract + Google translation call:

```
live upload 1: 200  detected 'STOP 42'  translated 'STOP 42'  source eng  confidence 96.0
live upload 2: 200  detected 'STOP 42'  translated 'STOP 42'  source eng  confidence 96.0
live upload 3: 200  detected 'STOP 42'  translated 'STOP 42'  source eng  confidence 96.0
live upload 4: 429  rate_limited, retryable true, envelope with request_id
oversized (11 MiB, octet-stream): 413 payload_too_large, envelope with request_id
health: 200 (not counted)
```

Not observed, and not claimed: Docker build/run, multiple workers or replicas, load or soak test,
real-world sign photographs (the smoke image is synthetic; OCR quality on it is not a quality
measure), the OCR-busy path under real concurrent load, the translation second-transport fallback
(not forced), passcode combined with real OCR (tests mock OCR), and any deployment.

Runtime harness: `omh runtime record` was not available, so no harness record is claimed; the
commands and output above are the raw evidence.

## Decisions taken (owner's earlier options, now resolved)

1. Trust model: public by default with optional shared passcode, unchanged. Recommended for any
   deployment beyond localhost.
2. Limits: 60 uploads/min/IP, 10 MiB, 15 s translation, 2 OCR slots, 4 translators. These are
   starting points, not capacity claims; they need a load test before being called targets.
3. OCR concurrency: 2, because each auto-detect upload can spawn ~14 Tesseract processes.
4. `/api/health` keeps 200 + `auth_required` rather than 401, because the frontend's `initAuth`
   treats a false flag as "no passcode configured" and would clear a valid token. The field's
   meaning is documented instead.
5. Response shape stays flat with `detail`, because the frontend depends on both and no versioning
   payoff justifies the change yet.
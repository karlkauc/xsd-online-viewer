"""Schema upload / retrieval endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from collections.abc import Callable
from typing import Annotated, Literal

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field, ValidationError

from app.cache import schema_cache
from app.client_gone import client_gone
from app.config import settings
from app.parser.model import SchemaModel
from app.parser.sample import find_element
from app.parser.security import SecurityError, fetch_schema_url
from app.parser.urls import html_response_message, looks_like_html
from app.parser.validation import (
    SchemaCheckResponse,
    ValidationErrorItem,
    ValidationResponse,
    ValidationSetupError,
    check_schema,
    utf8_bytes,
    validate_xml,
)
from app.parser.xsd_parser import parse_files_map, parse_with_url_fallback, pick_main_xsd
from app.rate_limit import WRITE_LIMIT, limiter
from app.usage.context import emit, record_issue
from app.usage.events import schema_display_name, truncate
from app.usage.sample_issue import build_issue, decode_report

logger = logging.getLogger(__name__)

router = APIRouter(tags=["schema"])


class UrlPayload(BaseModel):
    url: str = Field(..., description="Absolute http(s) URL of the XSD")


class TextPayload(BaseModel):
    filename: str = Field(default="schema.xsd")
    content: str = Field(..., description="Raw XSD content")


class SchemaResponse(BaseModel):
    schema_id: str
    model: SchemaModel


class SampleContext(BaseModel):
    """How a generated sample was produced, echoed back by the browser.

    Diagnostics only: these values are recorded in ``sample_issue`` and never
    influence validation, so they are simply capped rather than trusted.
    """

    element_id: str = Field(default="", max_length=512)
    element_qname: str | None = Field(default=None, max_length=512)
    include_optional: bool = False
    repeat: int = Field(default=1, ge=1, le=5)
    max_depth: int = Field(default=40, ge=1, le=100)
    generation_ms: int | None = Field(default=None, ge=0, le=3_600_000)
    # base64url ``SampleReport.as_dict()`` from the X-Sample-Report header.
    report: str | None = Field(default=None, max_length=12_000)


class ValidateTextPayload(BaseModel):
    content: str = Field(..., description="Raw XML content to validate")
    filename: str = Field(default="document.xml")
    # Stored as ``source`` of the usage event: ``sample`` marks the automatic check of a
    # generated sample document (SampleXmlDialog), so it is not mistaken for pasted text.
    origin: Literal["text", "sample"] = Field(default="text")
    # Only read when ``origin == "sample"``; see _record_sample_issue.
    sample: SampleContext | None = None


class ValidateUrlPayload(BaseModel):
    url: str = Field(..., description="Absolute http(s) URL of the XML document")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def reject(event_type: str, source: str, status_code: int, detail: str, **fields) -> HTTPException:
    """Record a rejected request (size limit, SSRF guard, expired cache) and build the HTTPException."""
    emit(event_type, source=source, status="rejected", status_code=status_code, error_detail=detail, **fields)
    return HTTPException(status_code=status_code, detail=detail)


def _parse_error_detail(exc: Exception) -> str:
    """What the user is told about a failed load.

    A pydantic ``ValidationError`` is a ``ValueError`` too, but its text ("1
    validation error for SchemaModel … [type=literal_error, …]") describes our
    model, not their schema. It means the parser read a value the model has no
    room for, so name the value and log the rest.
    """
    if not isinstance(exc, ValidationError):
        return str(exc)
    logger.error("schema model rejected a parsed value", exc_info=exc)
    first = exc.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    return (
        f"the schema uses a value the viewer cannot represent: {first['input']!r} "
        f"for {where} ({first['msg']})"
    )


# A large schema holds a few hundred MB while it is parsed and serialised
# (NeTEx v2.0: ~340 MB); two at once next to a full cache exceeded the 1 GiB
# instance (13.11.: a load cut off by the request timeout kept fetching while
# the visitor's retry parsed the same schema). A single CPU gains nothing from
# parallel parses, so they queue; nobody waits longer than PARSE_WAIT_SECONDS.
_PARSE_SLOT = threading.Lock()
PARSE_WAIT_SECONDS = 30.0


CLIENT_GONE_STATUS = 499  # nginx's "client closed request"; nobody receives it


def _aborted(source: str, name: str | None, input_bytes: int) -> HTTPException:
    """The visitor left before the parse began: record it and skip the parse.

    Without this a crawler that opens a FundsXML deep link and moves on after a
    second left a parse running with no request in flight, on the CPU Cloud Run
    throttles to almost nothing then: 6–9 minutes holding the parse slot and a
    ``duration_ms`` of 348 s / 533 s for schemas that load in one (17.11.2026).
    """
    emit(
        "schema_load",
        source=source,
        schema_name=name,
        input_bytes=input_bytes,
        status="aborted",
        status_code=CLIENT_GONE_STATUS,
        error_detail="the client disconnected before the parse began",
    )
    return HTTPException(status_code=CLIENT_GONE_STATUS, detail="client disconnected")


def ingest_schema(
    *,
    source: str,
    schema_name: str | None,
    input_bytes: int,
    parse: Callable[[], SchemaModel],
    still_wanted: Callable[[], bool] | None = None,
) -> SchemaResponse:
    """Run a parser callable, cache the result and emit one ``schema_load`` usage event.

    Blocking (it waits for the parse slot): async routes call it through
    ``ingest_request``, which runs it in a thread. ``still_wanted`` is asked once
    the slot is ours; ``False`` (the client left while we waited) skips the parse.
    """
    name = schema_display_name(source, schema_name)
    if not _PARSE_SLOT.acquire(timeout=PARSE_WAIT_SECONDS):
        raise reject(
            "schema_load",
            source,
            503,
            "the server is busy loading another large schema; please try again in a minute",
            schema_name=name,
        )
    try:
        if still_wanted is not None and not still_wanted():
            raise _aborted(source, name, input_bytes)
        return _ingest(source=source, name=name, input_bytes=input_bytes, parse=parse)
    finally:
        _PARSE_SLOT.release()


async def ingest_request(
    request: Request,
    *,
    source: str,
    schema_name: str | None,
    input_bytes: int,
    parse: Callable[[], SchemaModel],
) -> SchemaResponse:
    """``ingest_schema`` for a request: skipped when the client is already gone.

    Checked before the parse is queued and again once it holds the slot. A parse
    that has begun runs to the end — a thread cannot be stopped — but the time
    lost in practice is the download before it, which this catches.
    """
    if client_gone(request):
        raise _aborted(source, schema_display_name(source, schema_name), input_bytes)
    return await asyncio.to_thread(
        ingest_schema,
        source=source,
        schema_name=schema_name,
        input_bytes=input_bytes,
        parse=parse,
        still_wanted=lambda: not client_gone(request),
    )


def _ingest(*, source: str, name: str, input_bytes: int, parse: Callable[[], SchemaModel]) -> SchemaResponse:
    started = time.perf_counter()
    try:
        model = parse()
    except (SecurityError, ValueError) as exc:
        detail = _parse_error_detail(exc)
        emit(
            "schema_load",
            source=source,
            schema_name=name,
            input_bytes=input_bytes,
            duration_ms=_ms(started),
            status="parse_error",
            status_code=400,
            error_detail=detail,
        )
        raise HTTPException(status_code=400, detail=detail) from exc
    response = finalize_schema_response(model)
    emit(
        "schema_load",
        source=source,
        schema_name=name,
        target_namespace=truncate(model.target_namespace),
        input_bytes=input_bytes,
        file_count=len(model.files),
        element_count=len(model.elements),
        type_count=len(model.simple_types) + len(model.complex_types),
        diagnostic_count=len(model.diagnostics),
        duration_ms=_ms(started),
        status="ok",
        status_code=200,
    )
    return response


async def _read_upload(
    upload: UploadFile,
    *,
    event_type: str = "schema_load",
    source: str = "upload",
    schema_name: str | None = None,
) -> bytes:
    """Read an upload, enforcing the size cap.

    ``schema_name`` is what a rejection records; for a schema upload it
    defaults to the uploaded file's name, for any other upload (an XML
    document to validate) the caller passes the schema's name.
    """
    if schema_name is None and event_type == "schema_load":
        schema_name = schema_display_name(source, upload.filename)
    max_bytes = settings.max_upload_bytes
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise reject(
                event_type,
                source,
                413,
                f"upload exceeds {settings.max_upload_mb} MB limit",
                schema_name=schema_name,
            )
        chunks.append(chunk)
    return b"".join(chunks)


# Memory a cached model takes per byte of its JSON: measured 5.0 for NeTEx v2.0
# (137 MB of objects, 27.6 MB of JSON). The cache's CACHE_MAX_MB budget is only
# as good as this estimate; at 2 it let the cache grow to ~2.5x its budget.
MODEL_BYTES_PER_JSON_BYTE = 5


def finalize_schema_response(model: SchemaModel) -> SchemaResponse:
    payload = model.model_dump_json().encode("utf-8")
    schema_id = hashlib.sha256(payload).hexdigest()[:32]
    model.schema_id = schema_id
    schema_cache.put(schema_id, model, size=len(payload) * MODEL_BYTES_PER_JSON_BYTE)
    logger.info(
        "schema parsed",
        extra={
            "ctx_schema_id": schema_id,
            "ctx_files": len(model.files),
            "ctx_elements": len(model.elements),
            "ctx_types": len(model.simple_types) + len(model.complex_types),
            "ctx_diagnostics": len(model.diagnostics),
        },
    )
    return SchemaResponse(schema_id=schema_id, model=model)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.post("/schema/upload", response_model=SchemaResponse)
@limiter.limit(WRITE_LIMIT)
async def upload_schema(
    request: Request,
    file: list[UploadFile],
    main_filename: Annotated[str | None, Form()] = None,
) -> SchemaResponse:
    """Accept a single .xsd file, a .zip archive, or several loose files.

    Several ``file`` parts are treated like the entries of one ZIP: they
    resolve each other's ``xs:include`` / ``xs:import`` by file name, and
    ``main_filename`` (or the usual shallowest/shortest heuristic) picks
    the root schema.
    """
    if len(file) > 1:
        files: dict[str, bytes] = {}
        total = 0
        for part in file:
            content = await _read_upload(part)
            total += len(content)
            if total > settings.max_upload_bytes:
                raise reject(
                    "schema_load",
                    "upload",
                    413,
                    f"uploads together exceed {settings.max_upload_mb} MB limit",
                    schema_name=schema_display_name("upload", main_filename),
                )
            files[part.filename or f"file{len(files) + 1}.xsd"] = content
        main = main_filename or pick_main_xsd(files) or next(iter(files))
        return await ingest_request(
            request,
            source="upload",
            schema_name=main,
            input_bytes=total,
            parse=lambda: parse_files_map(files, main),
        )

    single = file[0]
    content = await _read_upload(single)
    name = single.filename or "schema.xsd"
    if name.lower().endswith(".zip") or (single.content_type or "").endswith("zip"):
        return await ingest_request(
            request,
            source="upload",
            schema_name=main_filename or name,
            input_bytes=len(content),
            parse=lambda: parse_with_url_fallback(
                zip_bytes=content, main_filename=main_filename, main_bytes=None, base_url=None
            ),
        )
    return await ingest_request(
        request,
        source="upload",
        schema_name=name,
        input_bytes=len(content),
        parse=lambda: parse_with_url_fallback(
            zip_bytes=None, main_filename=name, main_bytes=content, base_url=None
        ),
    )


@router.post("/schema/url", response_model=SchemaResponse)
@limiter.limit(WRITE_LIMIT)
async def load_schema_from_url(request: Request, payload: UrlPayload) -> SchemaResponse:
    # Fetch and parse off the event loop: both wait on the network (the parser
    # resolves imports by URL). ``emit`` reads a ContextVar, which to_thread
    # copies, so usage events still attach to this request.
    try:
        fetched = await asyncio.to_thread(fetch_schema_url, payload.url)
    except SecurityError as exc:
        raise reject(
            "schema_load", "url", 400, str(exc), schema_name=schema_display_name("url", payload.url)
        ) from exc
    if looks_like_html(fetched.content, fetched.content_type):
        raise reject(
            "schema_load",
            "url",
            400,
            html_response_message(fetched.url),
            schema_name=schema_display_name("url", fetched.url),
        )

    return await ingest_request(
        request,
        source="url",
        schema_name=fetched.url,
        input_bytes=len(fetched.content),
        parse=lambda: parse_with_url_fallback(
            zip_bytes=None, main_filename=fetched.url, main_bytes=fetched.content, base_url=fetched.url
        ),
    )


@router.post("/schema/text", response_model=SchemaResponse)
@limiter.limit(WRITE_LIMIT)
async def load_schema_from_text(request: Request, payload: TextPayload) -> SchemaResponse:
    data = utf8_bytes(payload.content)
    if len(data) > settings.max_upload_bytes:
        raise reject(
            "schema_load",
            "text",
            413,
            f"content exceeds {settings.max_upload_mb} MB limit",
            schema_name=schema_display_name("text", payload.filename),
        )
    return await ingest_request(
        request,
        source="text",
        schema_name=payload.filename,
        input_bytes=len(data),
        parse=lambda: parse_with_url_fallback(
            zip_bytes=None, main_filename=payload.filename, main_bytes=data, base_url=None
        ),
    )


@router.get("/schema/{schema_id}", response_model=SchemaResponse)
async def get_cached_schema(schema_id: str) -> SchemaResponse:
    model = schema_cache.get(schema_id)
    if model is None:
        raise HTTPException(status_code=404, detail="schema not found or expired")
    return SchemaResponse(schema_id=schema_id, model=model)


# ---------------------------------------------------------------------------
# A second reading of the schema itself
# ---------------------------------------------------------------------------

# The check starts a process and takes a second or more, and the answer for a
# schema id never changes. Results that say the check did not run are not kept.
_CHECK_RESULTS: dict[str, SchemaCheckResponse] = {}
_CHECK_RESULTS_MAX = 256


@router.get("/schema/{schema_id}/check", response_model=SchemaCheckResponse)
@limiter.limit(WRITE_LIMIT)
async def check_cached_schema(
    request: Request, schema_id: str, large: bool = False
) -> SchemaCheckResponse:
    """What is wrong with the schema itself, by the rules of XSD (see ``check_schema``).

    A large schema is not checked unasked (``too_large`` in the answer);
    ``?large=true`` asks for it and waits.
    """
    model = schema_cache.get(schema_id)
    if model is None:
        raise HTTPException(status_code=404, detail="schema not found or expired")
    known = _CHECK_RESULTS.get(schema_id)
    if known is not None:
        return known
    result = await asyncio.to_thread(check_schema, model, on_demand=large)
    if result.status != "not_checked":
        if len(_CHECK_RESULTS) >= _CHECK_RESULTS_MAX:
            _CHECK_RESULTS.pop(next(iter(_CHECK_RESULTS)))
        _CHECK_RESULTS[schema_id] = result
    return result


# ---------------------------------------------------------------------------
# XML validation against a cached schema
# ---------------------------------------------------------------------------


def _sample_issue_kind(result: ValidationResponse, model: SchemaModel, sample: SampleContext) -> str | None:
    """Classify a checked sample, or ``None`` when there is nothing to record."""
    if result.is_valid:
        # A valid sample still tells us something when the generator had to
        # fudge its way there — the next schema may not get away with it.
        # An empty report is a dict, so test its contents, not its presence.
        report = decode_report(sample.report)
        return "degraded" if report and (report["counts"] or report["entries"]) else None
    if any(error.kind == "not-well-formed" for error in result.errors):
        # We emitted something that is not even XML: always our bug.
        return "not_well_formed"
    declaration = find_element(model, sample.element_id) if sample.element_id else None
    if declaration is not None and declaration.abstract:
        return "abstract_root"
    return "invalid"


def _record_sample_issue(
    kind: str,
    model: SchemaModel,
    sample: SampleContext,
    xml_bytes: bytes,
    errors: list[ValidationErrorItem],
) -> None:
    """Persist why a generated sample did not come out right (never raises)."""
    declaration = find_element(model, sample.element_id) if sample.element_id else None
    record_issue(
        build_issue(
            kind=kind,
            model=model,
            element_id=sample.element_id or None,
            element_qname=(
                (declaration.qname or declaration.name) if declaration else sample.element_qname
            ),
            include_optional=sample.include_optional,
            repeat=sample.repeat,
            max_depth=sample.max_depth,
            generation_ms=sample.generation_ms,
            sample_xml=xml_bytes.decode("utf-8", errors="replace"),
            errors=errors or None,
            report=decode_report(sample.report),
        )
    )


# ``?xsd_version=`` on the validate endpoints: the validator to use instead of
# the one the schema's syntax suggests (see ``validate_xml``).
XsdVersionChoice = Literal["1.0", "1.1"] | None


def main_schema_name(model: SchemaModel) -> str | None:
    """``schema_name`` of a ``validate`` event: the main schema file's name,
    shown the way ``schema_load`` shows it (basename, or a URL without query
    and credentials)."""
    main = next((f for f in model.files if f.relationship == "main"), None)
    if main is None:
        return None
    return schema_display_name("url" if "://" in main.filename else "upload", main.filename)


def _cached_schema_name(schema_id: str) -> str | None:
    """``main_schema_name`` for a rejection before validation (None if the schema expired)."""
    model = schema_cache.get(schema_id)
    return main_schema_name(model) if model is not None else None


def _validate_xml_against_schema(
    schema_id: str,
    xml_bytes: bytes,
    source: str,
    sample: SampleContext | None = None,
    xsd_version: XsdVersionChoice = None,
) -> ValidationResponse:
    started = time.perf_counter()
    model = schema_cache.get(schema_id)
    if model is None:
        raise reject("validate", source, 404, "schema not found or expired", input_bytes=len(xml_bytes))
    schema_name = main_schema_name(model)
    try:
        result = validate_xml(model, xml_bytes, version=xsd_version)
    except ValidationSetupError as exc:
        if sample is not None:
            # Not a sample defect: the schema itself does not compile — XSD 1.1,
            # which libxml2 cannot do, or a part the sample never reached is
            # missing. Kept apart so it does not drown out the real findings,
            # and the compiler's message is the reason.
            setup = [ValidationErrorItem(kind="schema-setup", message=str(exc))]
            _record_sample_issue("setup_error", model, sample, xml_bytes, setup)
        raise reject(
            "validate", source, 422, str(exc), schema_name=schema_name, input_bytes=len(xml_bytes)
        ) from exc
    except SecurityError as exc:
        raise reject(
            "validate", source, 400, str(exc), schema_name=schema_name, input_bytes=len(xml_bytes)
        ) from exc
    if sample is not None:
        kind = _sample_issue_kind(result, model, sample)
        if kind is not None:
            _record_sample_issue(kind, model, sample, xml_bytes, result.errors)
    emit(
        "validate",
        source=source,
        schema_name=schema_name,
        target_namespace=truncate(model.target_namespace),
        input_bytes=len(xml_bytes),
        error_count=len(result.errors),
        duration_ms=_ms(started),
        status="ok" if result.is_valid else "invalid",
        status_code=200,
    )
    return result


@router.post("/schema/{schema_id}/validate/upload", response_model=ValidationResponse)
@limiter.limit(WRITE_LIMIT)
async def validate_xml_upload(
    request: Request, schema_id: str, file: UploadFile, xsd_version: XsdVersionChoice = None
) -> ValidationResponse:
    content = await _read_upload(
        file, event_type="validate", source="upload", schema_name=_cached_schema_name(schema_id)
    )
    # Off the event loop: an XSD 1.1 schema's first validation compiles it (FundsXML: ~7 s).
    return await asyncio.to_thread(
        _validate_xml_against_schema, schema_id, content, "upload", xsd_version=xsd_version
    )


@router.post("/schema/{schema_id}/validate/text", response_model=ValidationResponse)
@limiter.limit(WRITE_LIMIT)
async def validate_xml_text(
    request: Request,
    schema_id: str,
    payload: ValidateTextPayload,
    xsd_version: XsdVersionChoice = None,
) -> ValidationResponse:
    data = utf8_bytes(payload.content)
    if len(data) > settings.max_upload_bytes:
        raise reject(
            "validate",
            payload.origin,
            413,
            f"content exceeds {settings.max_upload_mb} MB limit",
            schema_name=_cached_schema_name(schema_id),
        )
    sample = payload.sample if payload.origin == "sample" else None
    return await asyncio.to_thread(
        _validate_xml_against_schema, schema_id, data, payload.origin, sample=sample, xsd_version=xsd_version
    )


@router.post("/schema/{schema_id}/validate/url", response_model=ValidationResponse)
@limiter.limit(WRITE_LIMIT)
async def validate_xml_url(
    request: Request,
    schema_id: str,
    payload: ValidateUrlPayload,
    xsd_version: XsdVersionChoice = None,
) -> ValidationResponse:
    try:
        fetched = await asyncio.to_thread(fetch_schema_url, payload.url)
    except SecurityError as exc:
        # schema_name is the schema's, never the URL of the document.
        raise reject("validate", "url", 400, str(exc), schema_name=_cached_schema_name(schema_id)) from exc
    return await asyncio.to_thread(
        _validate_xml_against_schema, schema_id, fetched.content, "url", xsd_version=xsd_version
    )

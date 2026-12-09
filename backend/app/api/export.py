"""Export endpoints: HTML documentation and formatted XML.

PNG/SVG exports of the diagram are produced by the frontend (React Flow has
native ``toSvg`` / canvas rendering and keeps layout state client-side); the
backend therefore only offers an HTML-documentation export and a
pretty-printed source download.
"""

from __future__ import annotations

import html
import json
import logging
import posixpath
import time
import traceback
import zipfile
from io import BytesIO
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from lxml import etree

from app.cache import schema_cache
from app.parser.model import (
    Annotation,
    ComplexType,
    ElementDecl,
    Facet,
    SchemaModel,
    SimpleType,
)
from app.parser.sample import SampleOptions, find_element, generate_sample_with_report
from app.parser.validation import utf8_bytes
from app.usage.context import emit, record_issue
from app.usage.sample_issue import build_issue, encode_report

logger = logging.getLogger(__name__)

router = APIRouter(tags=["export"])

SCHEMA_EXPIRED = "schema not found or expired"


def _content_disposition(kind: str, filename: str) -> str:
    """A Content-Disposition value that survives any file name (RFC 6266).

    Header values are latin-1, but element and file names come from the
    schema and may be Cyrillic, Chinese, … — sending them raw made Starlette
    fail with UnicodeEncodeError (HTTP 500). ``filename`` carries an ASCII
    stand-in for old clients, ``filename*`` the real name percent-encoded.
    """
    fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename)
    if fallback == filename:
        return f'{kind}; filename="{filename}"'
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


def _expired(source: str) -> HTTPException:
    """Record and build the 404 for a schema id this instance no longer holds."""
    emit("export", source=source, status="rejected", status_code=404, error_detail=SCHEMA_EXPIRED)
    return HTTPException(status_code=404, detail=SCHEMA_EXPIRED)


# Missing references named in X-Sample-Missing; the count covers the rest.
MAX_MISSING_NAMES = 10


@router.get("/schema/{schema_id}/export/html", response_class=Response)
async def export_html(schema_id: str) -> Response:
    model = schema_cache.get(schema_id)
    if model is None:
        raise _expired("html")
    document = _render_html(model)
    emit("export", source="html", status="ok", status_code=200, file_count=len(model.files))
    return Response(
        content=document,
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="schema-{schema_id}.html"'},
    )


@router.get("/schema/{schema_id}/sample", response_class=Response)
async def export_sample_xml(
    schema_id: str,
    element: str = Query(..., description="id of the element to use as document root"),
    optional: bool = Query(False, description="also emit optional elements and attributes"),
    repeat: int = Query(1, ge=1, le=5, description="occurrences for repeatable particles"),
    depth: int = Query(40, ge=1, le=100, description="maximum nesting depth"),
) -> Response:
    """A skeleton XML instance document for one element of the schema."""
    model = schema_cache.get(schema_id)
    if model is None:
        raise _expired("sample")
    main_file = next((f.filename for f in model.files if f.relationship == "main"), None)
    declaration = find_element(model, element)
    if declaration is None:
        emit(
            "export",
            source="sample",
            status="rejected",
            status_code=404,
            schema_name=main_file,
            target_namespace=model.target_namespace,
            error_detail=f"element not found: {element[:200]}",
        )
        raise HTTPException(status_code=404, detail="element not found in schema")
    options = SampleOptions(include_optional=optional, repeat=repeat, max_depth=depth)
    started = time.perf_counter()
    try:
        document, report = generate_sample_with_report(model, declaration, options)
    except Exception as exc:  # noqa: BLE001 - recorded, then re-raised as a 500
        # The generator is supposed to degrade, not crash. Anything that gets
        # here is a bug, and it is the one case the browser cannot report for
        # us because there is no document to validate.
        record_issue(
            build_issue(
                kind="generator_error",
                model=model,
                element_id=declaration.id,
                element_qname=declaration.qname or declaration.name,
                include_optional=optional,
                repeat=repeat,
                max_depth=depth,
                traceback="".join(traceback.format_exception(exc)),
            )
        )
        emit(
            "export",
            source="sample",
            status="error",
            status_code=500,
            schema_name=main_file,
            target_namespace=model.target_namespace,
            error_detail=f"{type(exc).__name__}: {exc}",
        )
        raise
    duration_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "sample xml generated",
        extra={
            "ctx_schema_id": schema_id,
            "ctx_element": declaration.id,
            "ctx_optional": optional,
            "ctx_repeat": repeat,
            "ctx_depth": depth,
            "ctx_size_bytes": len(document),
            "ctx_duration_ms": duration_ms,
            "ctx_degradations": report.counts,
        },
    )
    emit(
        "export",
        source="sample",
        status="ok",
        status_code=200,
        schema_name=main_file,
        target_namespace=model.target_namespace,
        file_count=len(model.files),
        input_bytes=len(document),
        duration_ms=duration_ms,
    )
    name = (declaration.name or "sample").replace("/", "_")
    # The report rides along so the browser can hand it back with the
    # validation request it makes next; that is where a bad sample is
    # recorded, and the report is what explains it (app/usage/sample_issue.py).
    headers = {
        "Content-Disposition": _content_disposition("inline", f"{name}-sample.xml"),
        "X-Sample-Report": encode_report(report.as_dict()),
        "Access-Control-Expose-Headers": "Content-Disposition, X-Sample-Report, X-Sample-Missing",
    }
    missing = report.missing_references
    if missing:
        # A schema that references declarations it never loaded cannot
        # compile, so the browser skips its check and names these instead.
        # Percent-encoded: a header is latin-1, a QName need not be.
        headers["X-Sample-Missing"] = quote(
            json.dumps(
                {"count": len(missing), "names": missing[:MAX_MISSING_NAMES]},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
    return Response(content=document, media_type="application/xml; charset=utf-8", headers=headers)


@router.get("/schema/{schema_id}/export/bundle", response_class=Response)
async def export_bundle(schema_id: str) -> Response:
    """The loaded schema as one file: the .xsd itself, or a ZIP of all files.

    Used to hand the schema over to the XML viewer alongside a document, and
    handy as a plain download of a URL- or release-sourced schema. The main
    file's name travels in ``X-Main-Filename`` so a ZIP consumer need not
    guess.
    """
    model = schema_cache.get(schema_id)
    if model is None:
        raise _expired("bundle")
    files = [f for f in model.files if f.content is not None]
    main = next((f for f in files if f.relationship == "main"), files[0] if files else None)
    if main is None:
        raise HTTPException(status_code=404, detail="schema has no source files")
    main_base = posixpath.basename(main.filename) or "schema.xsd"
    if len(files) == 1:
        body = utf8_bytes(main.content or "")
        media_type = "application/xml; charset=utf-8"
        filename = main_base
    else:
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for source in files:
                archive.writestr(source.filename, utf8_bytes(source.content or ""))
        body = buffer.getvalue()
        media_type = "application/zip"
        filename = f"{main_base.rsplit('.', 1)[0]}-bundle.zip"
    emit(
        "export",
        source="bundle",
        status="ok",
        status_code=200,
        schema_name=main.filename,
        target_namespace=model.target_namespace,
        file_count=len(files),
        input_bytes=len(body),
    )
    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Content-Disposition": _content_disposition("attachment", filename),
            # Percent-encoded like X-Sample-Missing: a header is latin-1, a file name need not be.
            "X-Main-Filename": quote(main.filename),
            "Access-Control-Expose-Headers": "Content-Disposition, X-Main-Filename",
        },
    )


@router.get("/schema/{schema_id}/file/{file_id}/formatted", response_class=Response)
async def export_formatted_file(schema_id: str, file_id: str) -> Response:
    model = schema_cache.get(schema_id)
    if model is None:
        raise _expired("formatted")
    for source in model.files:
        if source.id == file_id and source.content is not None:
            pretty = _pretty_xml(source.content)
            filename = source.filename.split("/")[-1] or "schema.xsd"
            emit("export", source="formatted", status="ok", status_code=200)
            return Response(
                content=pretty,
                media_type="application/xml; charset=utf-8",
                headers={
                    "Content-Disposition": _content_disposition("attachment", filename),
                },
            )
    raise HTTPException(status_code=404, detail="file not found in schema")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pretty_xml(xml_text: str) -> str:
    parser = etree.XMLParser(remove_blank_text=True, resolve_entities=False, no_network=True)
    tree = etree.parse(BytesIO(utf8_bytes(xml_text)), parser)
    return etree.tostring(
        tree, pretty_print=True, encoding="UTF-8", xml_declaration=True
    ).decode("utf-8")


def _render_html(model: SchemaModel) -> str:
    parts: list[str] = []
    parts.append(
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<title>XSD Schema Documentation</title>"
        "<style>"
        "body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;"
        "padding:0 1rem;line-height:1.5;color:#111}"
        "h1,h2,h3{color:#222}"
        "h2{border-bottom:1px solid #ddd;padding-bottom:.3rem;margin-top:2.5rem}"
        "code{background:#f4f4f4;padding:.1rem .3rem;border-radius:3px}"
        "table{border-collapse:collapse;margin:.5rem 0}"
        "th,td{border:1px solid #ddd;padding:.3rem .6rem;text-align:left}"
        "th{background:#f8f8f8}"
        ".doc{margin:.3rem 0;color:#444}"
        ".ann{background:#fff7e6;padding:.4rem .6rem;border-left:3px solid #f5a623;"
        "margin:.4rem 0;font-size:.9rem}"
        ".facets li{font-family:monospace;font-size:.9rem}"
        ".source{color:#888;font-size:.8rem}"
        "</style></head><body>"
    )
    parts.append("<h1>XSD Schema Documentation</h1>")
    if model.target_namespace:
        tns = html.escape(model.target_namespace)
        parts.append(f"<p><strong>Target namespace:</strong> <code>{tns}</code></p>")

    if model.files:
        parts.append("<h2>Files</h2><ul>")
        for source in model.files:
            filename = html.escape(source.filename)
            tns_suffix = (
                f" (targetNamespace={html.escape(source.target_namespace)})"
                if source.target_namespace
                else ""
            )
            parts.append(
                f"<li><code>{filename}</code> — {source.relationship}"
                f"{tns_suffix}</li>"
            )
        parts.append("</ul>")

    if model.elements:
        parts.append("<h2>Global Elements</h2>")
        for element in model.elements:
            parts.append(_render_element(element))

    if model.complex_types:
        parts.append("<h2>Complex Types</h2>")
        for complex_type in model.complex_types:
            parts.append(_render_complex_type(complex_type))

    if model.simple_types:
        parts.append("<h2>Simple Types</h2>")
        for simple_type in model.simple_types:
            parts.append(_render_simple_type(simple_type))

    if model.diagnostics:
        parts.append("<h2>Diagnostics</h2><ul>")
        for diagnostic in model.diagnostics:
            message = html.escape(diagnostic.message)
            parts.append(
                f"<li><strong>{diagnostic.severity}</strong>: {message}</li>"
            )
        parts.append("</ul>")

    parts.append("</body></html>")
    return "".join(parts)


def _render_annotation(annotation: Annotation | None) -> str:
    if annotation is None or annotation.is_empty:
        return ""
    parts: list[str] = []
    for doc in annotation.documentation:
        lang = f" ({doc.lang})" if doc.lang else ""
        parts.append(f"<div class='doc'>{html.escape(doc.text)}{lang}</div>")
    for comment in annotation.comments:
        parts.append(f"<div class='doc'><em>// {html.escape(comment.strip())}</em></div>")
    for app in annotation.appinfo:
        source = f" source={html.escape(app.source_uri)}" if app.source_uri else ""
        parts.append(f"<pre class='ann'>appinfo{source}\n{html.escape(app.raw_xml)}</pre>")
    return "".join(parts)


def _render_facets(facets: list[Facet]) -> str:
    if not facets:
        return ""
    items = "".join(
        f"<li>{html.escape(f.kind)} = <code>{html.escape(f.value)}</code>"
        f"{' (fixed)' if f.fixed else ''}</li>"
        for f in facets
    )
    return f"<ul class='facets'>{items}</ul>"


def _render_element(element: ElementDecl) -> str:
    name = element.name or element.ref or "(unnamed)"
    return (
        f"<h3 id='{html.escape(element.id)}'>"
        f"&lt;{html.escape(name)}&gt; "
        f"{'<small>(abstract)</small>' if element.abstract else ''}"
        "</h3>"
        + _render_annotation(element.annotation)
        + f"<p><strong>Type:</strong> <code>{html.escape(element.type_name or 'anonymous')}</code></p>"
    )


def _render_complex_type(complex_type: ComplexType) -> str:
    return (
        f"<h3 id='{html.escape(complex_type.id)}'>{html.escape(complex_type.name or '(anonymous)')}</h3>"
        + _render_annotation(complex_type.annotation)
        + (
            f"<p><strong>Derivation:</strong> {complex_type.derivation} of "
            f"<code>{html.escape(complex_type.base)}</code></p>"
            if complex_type.base
            else ""
        )
    )


def _render_simple_type(simple_type: SimpleType) -> str:
    return (
        f"<h3 id='{html.escape(simple_type.id)}'>{html.escape(simple_type.name or '(anonymous)')}</h3>"
        + _render_annotation(simple_type.annotation)
        + (
            f"<p><strong>Derivation:</strong> {simple_type.derivation}"
            + (f" of <code>{html.escape(simple_type.base)}</code>" if simple_type.base else "")
            + "</p>"
        )
        + _render_facets(simple_type.facets)
    )

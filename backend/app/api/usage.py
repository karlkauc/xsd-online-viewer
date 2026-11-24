"""Client-reported usage events that have no request of their own on the server.

Copying a share link happens in the browser only; the button pings this
endpoint so the stats can count shares. No body, no identifiers beyond what
every event already carries.

``/usage/feature`` does the same for other browser-only features (diagram
export, search palette, …): one event ``feature`` per click, ``source`` = the
feature name from a fixed list.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, Response

from app.rate_limit import WRITE_LIMIT, limiter
from app.usage.context import emit

router = APIRouter(tags=["usage"])

# What the copied link loads: a schema URL (/url?src=), a FundsXML release or an ISO 20022 message;
# "local" is a link to an uploaded or pasted schema, which only works for someone who has the file.
SHARE_SOURCES = frozenset({"url", "fundsxml", "iso20022", "local"})


@router.post("/usage/share", status_code=204, include_in_schema=False)
@limiter.limit(WRITE_LIMIT)
async def record_share(request: Request, source: str = Query("url", max_length=32)) -> Response:
    emit("share", source=source if source in SHARE_SOURCES else "other", status_code=204)
    return Response(status_code=204)


# Browser-only features worth counting. Keep in sync with FeatureName in frontend/src/api/client.ts.
# app_open: the SPA started in a browser (once per page load) — the funnel's denominator, which
# page_view (served shell, also link previews and crawlers that run no JS) cannot give.
# example_load / fundsxml_latest: the start page's one-click schemas, to tell them from picks.
# feedback_open: the feedback dialog opened (sent or not; a sent one is a row in `feedback`).
# handoff_*: a hand-off to the XML Viewer, which validates there and so leaves no `validate` row:
# the header's "Validate XML" (schema only), the sample dialog (sample + schema), or an XML
# document uploaded here by mistake (document only). Before, only a bundle export hinted at it.
FEATURE_NAMES = frozenset(
    {
        "diagram_png",
        "diagram_svg",
        "search_open",
        "app_open",
        "example_load",
        "fundsxml_latest",
        "feedback_open",
        "handoff_validate",
        "handoff_sample",
        "handoff_document",
    }
)


@router.post("/usage/feature", status_code=204, include_in_schema=False)
@limiter.limit(WRITE_LIMIT)
async def record_feature(request: Request, name: str = Query(..., max_length=32)) -> Response:
    if name not in FEATURE_NAMES:
        # Unknown names are not stored: the column must stay a small, known set.
        raise HTTPException(status_code=400, detail="Unknown feature")
    emit("feature", source=name, status_code=204)
    return Response(status_code=204)

"""Whether the client of a request has disconnected, readable from any thread.

``request.is_disconnected()`` cannot tell: the ``@app.middleware("http")``
layers hand the endpoint a ``receive`` that never reports a disconnect while
the request runs. ``BufferRequestBodyMiddleware`` (``app.main``), the outermost
layer that sees the server's own ``receive``, watches it once the body is
buffered and sets the event stored under ``SCOPE_KEY`` when the client leaves.
"""

from __future__ import annotations

import asyncio

from starlette.requests import Request

SCOPE_KEY = "xsdviewer.client_gone"


def client_gone(request: Request) -> bool:
    """True once the client has disconnected. Safe to call from a worker thread."""
    event: asyncio.Event | None = request.scope.get(SCOPE_KEY)
    return event is not None and event.is_set()

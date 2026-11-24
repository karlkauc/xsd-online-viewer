"""End-to-end: events reach the recorder through middleware + routers."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.rate_limit import limiter
from app.usage.context import UsageTracker
from app.usage.events import UsageEvent
from app.usage.recorder import UsageRecorder


class ListRecorder(UsageRecorder):
    def __init__(self) -> None:
        super().__init__("postgresql://fake")
        self.events: list[UsageEvent] = []
        self.drains = 0

    def record(self, event: UsageEvent) -> bool:
        self.events.append(event)
        return True

    async def drain(self, timeout: float = 2.0) -> bool:
        self.drains += 1
        return True


@pytest.fixture
def recorder() -> Iterator[ListRecorder]:
    rec = ListRecorder()
    app.state.usage = UsageTracker(rec, geoip=None, hash_secret="test")
    try:
        yield rec
    finally:
        del app.state.usage


@pytest.fixture
def client() -> TestClient:
    # Every test here loads a schema; keep the shared per-client write limit
    # from tripping in later test files.
    limiter.reset()
    return TestClient(app, headers={"user-agent": "Mozilla/5.0 (pytest-browser)", "referer": "https://ref.example/p?x=1"})


def test_upload_ok(client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes) -> None:
    files = {"file": ("dir/simple.xsd", simple_xsd_bytes, "application/xml")}
    r = client.post("/api/schema/upload", files=files)
    assert r.status_code == 200
    (ev,) = recorder.events
    assert ev.event_type == "schema_load" and ev.source == "upload" and ev.status == "ok"
    assert ev.schema_name == "simple.xsd"
    assert ev.input_bytes == len(simple_xsd_bytes)
    assert ev.element_count and ev.file_count == 1 and ev.duration_ms is not None
    assert ev.visitor_hash and ev.user_agent == "Mozilla/5.0 (pytest-browser)" and ev.device == "desktop"
    assert ev.referrer == "https://ref.example/p"
    assert recorder.drains == 1


def test_upload_parse_error(client: TestClient, recorder: ListRecorder, xxe_attack_bytes: bytes) -> None:
    r = client.post("/api/schema/upload", files={"file": ("xxe.xsd", xxe_attack_bytes, "application/xml")})
    assert r.status_code == 400
    (ev,) = recorder.events
    assert ev.status == "parse_error" and ev.status_code == 400 and ev.error_detail


def test_text_and_validate_and_export(
    client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes
) -> None:
    r = client.post("/api/schema/text", json={"filename": "s.xsd", "content": simple_xsd_bytes.decode()})
    schema_id = r.json()["schema_id"]
    client.post(f"/api/schema/{schema_id}/validate/text", json={"content": "<Nope/>"})
    client.get(f"/api/schema/{schema_id}/export/html")
    client.get("/api/schema/nope/export/html")
    kinds = [(e.event_type, e.source, e.status) for e in recorder.events]
    assert kinds == [
        ("schema_load", "text", "ok"),
        ("validate", "text", "invalid"),
        ("export", "html", "ok"),
        ("export", "html", "rejected"),
    ]
    assert recorder.events[1].error_count and recorder.events[1].error_count > 0
    assert recorder.events[1].schema_name == "s.xsd"
    assert recorder.events[3].error_detail == "schema not found or expired"


def test_reload_header_marks_the_load(
    client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes
) -> None:
    body = {"filename": "s.xsd", "content": simple_xsd_bytes.decode()}
    assert client.post("/api/schema/text", json=body).status_code == 200
    assert client.post("/api/schema/text", json=body, headers={"X-Schema-Reload": "1"}).status_code == 200
    loads = [e for e in recorder.events if e.event_type == "schema_load"]
    assert [e.is_reload for e in loads] == [False, True]


def test_sample_xml_is_recorded(
    client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes
) -> None:
    r = client.post("/api/schema/text", json={"filename": "s.xsd", "content": simple_xsd_bytes.decode()})
    schema_id = r.json()["schema_id"]
    ok = client.get(
        f"/api/schema/{schema_id}/sample",
        params={"element": "element:{http://example.com/simple}Person", "optional": "true"},
    )
    assert ok.status_code == 200
    client.get(f"/api/schema/{schema_id}/sample", params={"element": "element:Nope"})
    _, sample_ok, sample_missing = recorder.events
    assert (sample_ok.event_type, sample_ok.source, sample_ok.status) == ("export", "sample", "ok")
    assert sample_ok.schema_name == "s.xsd"
    assert sample_ok.target_namespace == "http://example.com/simple"
    assert sample_ok.input_bytes == len(ok.content)
    assert sample_ok.duration_ms is not None
    assert (sample_missing.status, sample_missing.status_code) == ("rejected", 404)
    assert sample_missing.error_detail == "element not found: element:Nope"


def test_sample_validation_is_recorded_with_source_sample(
    client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes
) -> None:
    """The sample dialog validates a generated root document; that check must be
    distinguishable from a pasted text (the dashboard pairs it with the export)."""
    r = client.post("/api/schema/text", json={"filename": "s.xsd", "content": simple_xsd_bytes.decode()})
    schema_id = r.json()["schema_id"]
    sample = client.get(
        f"/api/schema/{schema_id}/sample", params={"element": "element:{http://example.com/simple}Person"}
    )
    r = client.post(
        f"/api/schema/{schema_id}/validate/text",
        json={"content": sample.text, "filename": "Person-sample.xml", "origin": "sample"},
    )
    assert r.status_code == 200
    validated = recorder.events[-1]
    assert (validated.event_type, validated.source) == ("validate", "sample")
    assert validated.status in ("ok", "invalid") and validated.input_bytes == len(sample.content)
    r = client.post(f"/api/schema/{schema_id}/validate/text", json={"content": "<x/>", "origin": "nope"})
    assert r.status_code == 422 and recorder.events[-1] is validated


def test_outbound_click_is_recorded_as_page_view(client: TestClient, recorder: ListRecorder) -> None:
    r = client.get("/go/freexmltoolkit", params={"to": "releases"}, follow_redirects=False)
    assert r.status_code == 302
    (ev,) = recorder.events
    assert (ev.event_type, ev.path, ev.source, ev.status_code) == (
        "page_view", "/go/freexmltoolkit/releases", "freexmltoolkit", 302,
    )


def test_sponsor_click_is_recorded_as_page_view(client: TestClient, recorder: ListRecorder) -> None:
    r = client.get("/go/sponsor", follow_redirects=False)
    assert r.status_code == 302
    (ev,) = recorder.events
    assert (ev.event_type, ev.path, ev.source, ev.status_code) == ("page_view", "/go/sponsor", "sponsor", 302)


def test_url_rejected(client: TestClient, recorder: ListRecorder) -> None:
    r = client.post("/api/schema/url", json={"url": "http://127.0.0.1/x.xsd?secret=1"})
    assert r.status_code == 400
    (ev,) = recorder.events
    assert ev.status == "rejected" and ev.source == "url" and ev.schema_name == "http://127.0.0.1/x.xsd"


def test_health_emits_nothing(client: TestClient, recorder: ListRecorder) -> None:
    assert client.get("/api/health").status_code == 200
    assert recorder.events == [] and recorder.drains == 0


def test_no_tracker_installed_is_fine(simple_xsd_bytes: bytes) -> None:
    assert not hasattr(app.state, "usage")
    r = TestClient(app).post("/api/schema/text", json={"content": simple_xsd_bytes.decode()})
    assert r.status_code == 200


def test_lifespan_with_disabled_settings() -> None:
    with TestClient(app) as c:
        assert c.app.state.usage.enabled is False
        assert c.get("/api/health").status_code == 200


def _mock_fetch_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    """Route ``fetch_schema_url`` through an httpx MockTransport, skipping DNS."""
    import httpx

    from app.parser import security as sec_module

    monkeypatch.setattr(sec_module, "_verify_url", lambda url: (httpx.URL(url).host, ["203.0.113.10"]))
    transport = httpx.MockTransport(handler)
    real_client = httpx.Client
    monkeypatch.setattr(sec_module.httpx, "Client", lambda **kw: real_client(transport=transport, **kw))


def test_url_network_failure_is_recorded_as_rejected(
    client: TestClient, recorder: ListRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Name or service not known", request=request)

    _mock_fetch_transport(monkeypatch, handler)
    r = client.post("/api/schema/url", json={"url": "https://example.invalid/x.xsd"})
    assert r.status_code == 400
    assert "Name or service not known" in r.json()["detail"]
    (ev,) = recorder.events
    assert ev.status == "rejected" and ev.source == "url"
    assert ev.schema_name == "https://example.invalid/x.xsd"


def test_url_ok_is_recorded_from_worker_thread(
    client: TestClient, recorder: ListRecorder, monkeypatch: pytest.MonkeyPatch, simple_xsd_bytes: bytes
) -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=simple_xsd_bytes, headers={"content-type": "text/xml"})

    _mock_fetch_transport(monkeypatch, handler)
    r = client.post("/api/schema/url", json={"url": "example.org/simple.xsd"})
    assert r.status_code == 200
    (ev,) = recorder.events
    assert ev.status == "ok" and ev.source == "url"
    assert ev.schema_name == "https://example.org/simple.xsd"
    assert ev.element_count


def test_validate_url_reject_stores_the_schema_not_the_document_url(
    client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes
) -> None:
    files = {"file": ("simple.xsd", simple_xsd_bytes, "application/xml")}
    schema_id = client.post("/api/schema/upload", files=files).json()["schema_id"]
    recorder.events.clear()
    r = client.post(f"/api/schema/{schema_id}/validate/url", json={"url": "http://127.0.0.1/doc.xml?x=1"})
    assert r.status_code == 400
    (ev,) = recorder.events
    assert ev.event_type == "validate" and ev.status == "rejected" and ev.source == "url"
    assert ev.schema_name == "simple.xsd"


def test_validate_records_the_main_schema_name(
    client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes
) -> None:
    files = {"file": ("dir/main.xsd", simple_xsd_bytes, "application/xml")}
    schema_id = client.post("/api/schema/upload", files=files).json()["schema_id"]
    client.post(
        f"/api/schema/{schema_id}/validate/upload",
        files={"file": ("doc.xml", b"<Nope/>", "application/xml")},
    )
    ev = recorder.events[-1]
    assert (ev.event_type, ev.source, ev.status) == ("validate", "upload", "invalid")
    assert ev.schema_name == "main.xsd"


def test_validate_rejections_record_the_schema_name(
    client: TestClient,
    recorder: ListRecorder,
    simple_xsd_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api import schema as schema_api
    from app.config import settings
    from app.parser.validation import ValidationSetupError

    files = {"file": ("main.xsd", simple_xsd_bytes, "application/xml")}
    schema_id = client.post("/api/schema/upload", files=files).json()["schema_id"]

    def broken(*_args: object, **_kwargs: object) -> None:
        raise ValidationSetupError("schema does not compile")

    monkeypatch.setattr(schema_api, "validate_xml", broken)
    r = client.post(f"/api/schema/{schema_id}/validate/text", json={"content": "<Nope/>"})
    assert r.status_code == 422
    setup = recorder.events[-1]
    assert (setup.status, setup.status_code, setup.schema_name) == ("rejected", 422, "main.xsd")

    monkeypatch.setattr(settings, "max_upload_mb", 0)
    client.post(f"/api/schema/{schema_id}/validate/text", json={"content": "<Nope/>"})
    client.post(
        f"/api/schema/{schema_id}/validate/upload",
        files={"file": ("doc.xml", b"<Nope/>", "application/xml")},
    )
    too_big_text, too_big_upload = recorder.events[-2:]
    assert (too_big_text.status_code, too_big_text.schema_name) == (413, "main.xsd")
    assert (too_big_upload.status_code, too_big_upload.schema_name) == (413, "main.xsd")


# --- Feature pings (F1) -------------------------------------------------------


def test_feature_ping_records_whitelisted_names(client: TestClient, recorder: ListRecorder) -> None:
    from app.api.usage import FEATURE_NAMES

    limiter.reset()
    for name in sorted(FEATURE_NAMES):
        r = client.post("/api/usage/feature", params={"name": name})
        assert r.status_code == 204, (name, r.text)
        ev = recorder.events[-1]
        assert (ev.event_type, ev.source, ev.status_code) == ("feature", name, 204)
    # Mirrored in FeatureName (frontend/src/api/client.ts), which the components ping.
    pinged = {"app_open", "feedback_open", "handoff_validate", "handoff_sample", "handoff_document"}
    assert pinged <= FEATURE_NAMES


def test_feature_ping_rejects_unknown_names_without_an_event(
    client: TestClient, recorder: ListRecorder
) -> None:
    limiter.reset()
    before = len(recorder.events)
    assert client.post("/api/usage/feature", params={"name": "anything"}).status_code == 400
    assert client.post("/api/usage/feature", params={"name": "x" * 33}).status_code == 422
    assert client.post("/api/usage/feature").status_code == 422
    assert len(recorder.events) == before


def test_feature_names_match_frontend_and_ddl() -> None:
    import re
    from pathlib import Path

    from app.api.usage import FEATURE_NAMES

    root = Path(__file__).resolve().parents[2]
    client_ts = (root / "frontend" / "src" / "api" / "client.ts").read_text()
    union = re.search(r"export type FeatureName =([^;]+);", client_ts)
    assert union is not None
    assert set(re.findall(r'"([a-z_]+)"', union.group(1))) == FEATURE_NAMES
    ddl = (root / "backend" / "sql" / "usage_stats.sql").read_text()
    checks = re.findall(r"CHECK \(event_type IN \(([^)]*)\)\)", ddl)
    assert len(checks) == 2 and all("'feature'" in c for c in checks)


def _disconnects(monkeypatch: pytest.MonkeyPatch, answers: list[bool]) -> list[bool]:
    """``client_gone`` answers ``answers`` in turn (the last one repeats)."""
    from app.api import schema as schema_api

    asked: list[bool] = []

    def fake(request: object) -> bool:
        asked.append(answers[min(len(asked), len(answers) - 1)])
        return asked[-1]

    monkeypatch.setattr(schema_api, "client_gone", fake)
    return asked


def test_client_gone_before_the_parse_skips_it(
    client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import schema as schema_api

    _disconnects(monkeypatch, [True])
    parsed: list[str] = []
    monkeypatch.setattr(schema_api, "parse_with_url_fallback", lambda **kw: parsed.append("x"))
    r = client.post("/api/schema/upload", files={"file": ("gone.xsd", simple_xsd_bytes, "application/xml")})
    assert r.status_code == 499
    assert parsed == []
    (ev,) = recorder.events
    assert (ev.event_type, ev.source, ev.status, ev.status_code) == ("schema_load", "upload", "aborted", 499)
    assert ev.schema_name == "gone.xsd" and ev.input_bytes == len(simple_xsd_bytes)
    assert ev.duration_ms is None


def test_client_gone_while_waiting_for_the_slot_skips_the_parse(
    client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _disconnects(monkeypatch, [False, True])
    r = client.post("/api/schema/text", json={"filename": "late.xsd", "content": simple_xsd_bytes.decode()})
    assert r.status_code == 499
    assert asked == [False, True]
    (ev,) = recorder.events
    assert ev.status == "aborted" and ev.source == "text"


def test_a_connected_client_is_parsed_as_before(
    client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _disconnects(monkeypatch, [False])
    r = client.post("/api/schema/text", json={"filename": "s.xsd", "content": simple_xsd_bytes.decode()})
    assert r.status_code == 200
    assert asked == [False, False]
    assert [e.status for e in recorder.events] == ["ok"]


def test_a_real_post_is_not_reported_as_disconnected(
    client: TestClient, recorder: ListRecorder, simple_xsd_bytes: bytes
) -> None:
    """The body buffer's watcher must not mistake a client that waits for one that left."""
    r = client.post("/api/schema/text", json={"filename": "s.xsd", "content": simple_xsd_bytes.decode()})
    assert r.status_code == 200
    assert [e.status for e in recorder.events] == ["ok"]

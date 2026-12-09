"""Runtime configuration loaded from environment variables."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass


@dataclass
class Settings:
    port: int
    max_upload_mb: int
    allowed_schema_hosts: tuple[re.Pattern[str], ...]
    schema_cache_ttl_min: int
    schema_cache_max_entries: int
    cache_max_mb: int
    log_level: str
    static_dir: str
    fetch_timeout_seconds: float
    fetch_connect_timeout_seconds: float
    fetch_deadline_seconds: float
    fetch_max_response_mb: int
    fetch_max_redirects: int
    import_fetch_budget_seconds: float
    cors_allow_origins: tuple[str, ...]
    usage_db_url: str
    usage_db_password: str
    usage_hash_secret: str
    maxmind_license_key: str
    geoip_db_path: str
    usage_drain_seconds: float
    xsd11_timeout_seconds: float
    xsd11_memory_mb: int
    schema_check_large_timeout_seconds: float
    trusted_proxy_hops: int
    indexnow_key: str
    github_token: str

    @property
    def usage_enabled(self) -> bool:
        return bool(self.usage_db_url.strip())

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def fetch_max_response_bytes(self) -> int:
        return self.fetch_max_response_mb * 1024 * 1024


def _parse_host_patterns(raw: str) -> tuple[re.Pattern[str], ...]:
    """ALLOWED_SCHEMA_HOSTS accepts one or more regexes, comma-separated."""
    if not raw.strip():
        return ()
    patterns = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            patterns.append(re.compile(part))
        except re.error as exc:
            raise ValueError(f"Invalid regex in ALLOWED_SCHEMA_HOSTS: {part!r}: {exc}") from exc
    return tuple(patterns)


def _parse_origins(raw: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in raw.split(",") if p.strip())


def load_settings() -> Settings:
    return Settings(
        port=int(os.getenv("PORT", "8080")),
        max_upload_mb=int(os.getenv("MAX_UPLOAD_MB", "50")),
        allowed_schema_hosts=_parse_host_patterns(os.getenv("ALLOWED_SCHEMA_HOSTS", "")),
        schema_cache_ttl_min=int(os.getenv("SCHEMA_CACHE_TTL_MIN", "60")),
        schema_cache_max_entries=int(os.getenv("SCHEMA_CACHE_MAX_ENTRIES", "32")),
        # Approximate memory budget; entry counts alone let a few huge documents fill RAM.
        cache_max_mb=int(os.getenv("CACHE_MAX_MB", "256")),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        static_dir=os.getenv("STATIC_DIR", "/app/static"),
        fetch_timeout_seconds=float(os.getenv("FETCH_TIMEOUT_SECONDS", "10")),
        # Opening the connection only: a host that takes no connections (crd.gov.pl, 11/2026)
        # fails after this instead of FETCH_TIMEOUT_SECONDS; slow but reachable servers keep the latter.
        fetch_connect_timeout_seconds=float(os.getenv("FETCH_CONNECT_TIMEOUT_SECONDS", "4")),
        # Whole fetch incl. redirects; FETCH_TIMEOUT_SECONDS only bounds each read.
        fetch_deadline_seconds=float(os.getenv("FETCH_DEADLINE_SECONDS", "60")),
        fetch_max_response_mb=int(os.getenv("FETCH_MAX_RESPONSE_MB", "32")),
        fetch_max_redirects=int(os.getenv("FETCH_MAX_REDIRECTS", "3")),
        # All imports of one URL-loaded schema together; below the request timeout (Cloud Run: 60 s).
        import_fetch_budget_seconds=float(os.getenv("IMPORT_FETCH_BUDGET_SECONDS", "40")),
        cors_allow_origins=_parse_origins(os.getenv("CORS_ALLOW_ORIGINS", "")),
        usage_db_url=os.getenv("USAGE_DB_URL", ""),
        usage_db_password=os.getenv("USAGE_DB_PASSWORD", ""),
        usage_hash_secret=os.getenv("USAGE_HASH_SECRET", ""),
        maxmind_license_key=os.getenv("MAXMIND_LICENSE_KEY", ""),
        geoip_db_path=os.getenv("GEOIP_DB_PATH", "/tmp/geoip/GeoLite2-Country.mmdb"),
        usage_drain_seconds=float(os.getenv("USAGE_DRAIN_SECONDS", "2")),
        xsd11_timeout_seconds=float(os.getenv("XSD11_TIMEOUT_SECONDS", "20")),
        # Address space of the XSD 1.1 worker. Must leave room for the main process within
        # the container (Cloud Run: 1 GiB): at 1024 the worker alone could fill it and the
        # whole instance was OOM-killed (S3, 11/2026). FundsXML4 (12 MB) peaks at ~260 MB RSS.
        xsd11_memory_mb=int(os.getenv("XSD11_MEMORY_MB", "512")),
        # Must stay below the request timeout of whatever serves the app (Cloud Run: 60 s).
        schema_check_large_timeout_seconds=float(
            os.getenv("SCHEMA_CHECK_LARGE_TIMEOUT_SECONDS", "50")
        ),
        # Proxies in front of the app that append to X-Forwarded-For (Cloud Run: 1;
        # 0 = use the TCP peer, e.g. when uvicorn is reachable directly).
        trusted_proxy_hops=int(os.getenv("TRUSTED_PROXY_HOPS", "1")),
        # Served as /<key>.txt for IndexNow (Bing, Yandex, …); empty = no key file.
        indexnow_key=re.sub(r"[^A-Za-z0-9-]", "", os.getenv("INDEXNOW_KEY", "")),
        # Optional: GitHub API calls for the FundsXML release list. Unauthenticated the limit is
        # 60 requests/h per IP, shared with every other Cloud Run tenant on the egress IP (S2).
        github_token=os.getenv("GITHUB_TOKEN", "").strip(),
    )


settings = load_settings()

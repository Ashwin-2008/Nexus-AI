"""Connector framework: a consistent interface for external data sources.

Each connector returns ConnectorItems (title + text/bytes + metadata). The
sync service persists items as Documents through the standard ingestion
pipeline (storage → extraction → chunking → embeddings → indexing), so
connector content lands in the same knowledge base and search/RAG paths as
uploaded files.

Implementations:
- website  — same-host HTML crawl (httpx + stdlib HTMLParser)
- github   — GitHub REST API (repo markdown/code files)
- rest     — paginated JSON API pulling text records
- postgres — SQL query over external PostgreSQL (psycopg)
- mysql    — SQL query over external MySQL (pymysql)
- gdrive   — Google Drive files via OAuth2 refresh token (googleapis REST)
- email    — IMAP mailbox fetch (stdlib imaplib)

All network operations are bounded (timeouts, page/item limits) and errors
propagate as ConnectorError — no silent empty results.
"""
from __future__ import annotations

import hashlib
import logging
import re
from abc import ABC, abstractmethod
from itertools import islice
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

import httpx

logger = logging.getLogger(__name__)

CONNECTOR_TYPES = ("postgres", "mysql", "rest", "website", "github", "gdrive", "email")


class ConnectorError(RuntimeError):
    pass


@dataclass
class ConnectorItem:
    """One fetched unit of external content."""

    external_id: str  # stable identity within the source (dedupe key)
    title: str
    text: str | None = None
    data: bytes | None = None
    mime: str = "text/plain"
    uri: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def content_hash(self) -> str:
        """Stable hash used for change detection between syncs."""
        payload = self.data if self.data is not None else (self.text or "").encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


@dataclass
class ConnectorContext:
    config: dict[str, Any]
    credentials: dict[str, Any]
    since_iso: str | None = None  # last successful sync timestamp for incremental fetch
    # Connector-specific durable progress (ETag map, blob SHAs, SQL cursor,
    # IMAP UIDVALIDITY/UID). Empty on the first sync or after a reset.
    checkpoint: dict[str, Any] = field(default_factory=dict)


class BaseConnector(ABC):
    """Interface every connector implements."""

    type_name: str = ""

    @abstractmethod
    def validate(self, ctx: ConnectorContext) -> None:
        """Raise ConnectorError if config/credentials are invalid."""

    @abstractmethod
    def fetch(self, ctx: ConnectorContext, max_items: int = 200) -> Iterable[ConnectorItem]:
        """Yield items. Raise ConnectorError on failure (never return silently empty on error)."""

    def test_connection(self, ctx: ConnectorContext) -> dict[str, Any]:
        """Fetch one real item so "connected" means the source actually works.

        Validating fields alone produced false positives: unreachable websites,
        revoked tokens and bad database passwords all looked connected. Connectors
        with a cheaper probe (email login/folder select) override this.
        """
        self.validate(ctx)
        try:
            sample = next(iter(islice(self.fetch(ctx, max_items=1), 1)), None)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize connector failures
            raise ConnectorError(f"{self.type_name}: connection test failed: {exc}") from exc
        if sample is None:
            raise ConnectorError(f"{self.type_name}: connection test returned no items")
        return {"ok": True, "sample": sample.title[:120]}

    def next_checkpoint(self, ctx: ConnectorContext, items: list["ConnectorItem"]) -> dict[str, Any] | None:
        """Return the checkpoint to persist after a fully successful sync.

        Returning None means the connector has no durable progress to keep.
        """
        return None


_ERROR_CLASSES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("getaddrinfo", "name or service not known", "dns", "servname"), "DNS_RESOLUTION_FAILED"),
    (("certificate", "ssl", "tls", "handshake"), "TLS_HANDSHAKE_FAILED"),
    (("timed out", "timeout"), "CONNECTION_TIMEOUT"),
    (("connection refused", "refused"), "CONNECTION_REFUSED"),
    (("network is unreachable", "no route to host", "unreachable"), "NETWORK_UNREACHABLE"),
    (("429", "rate limit", "too many requests"), "RATE_LIMITED"),
    (("401", "unauthorized", "invalid_grant", "login failed", "invalid credentials"), "AUTHENTICATION_FAILED"),
    (("403", "forbidden", "permission", "insufficient"), "PERMISSION_DENIED"),
    (("404", "not found"), "RESOURCE_NOT_FOUND"),
    (("500", "502", "503", "504", "unavailable"), "PROVIDER_UNAVAILABLE"),
    (("missing required", "must be", "select only", "read-only", "invalid"), "INVALID_CONFIGURATION"),
    (("pagination", "page token", "nextlink"), "PAGINATION_FAILED"),
)


def classify_connector_error(exc: BaseException) -> str:
    """Map an exception to the shared error taxonomy used by sync jobs.

    Classification is best-effort and never hides the original message; it
    only adds a stable code so the UI and alerts can group failures.
    """
    message = f"{type(exc).__name__}: {exc}".lower()
    for needles, code in _ERROR_CLASSES:
        if any(needle in message for needle in needles):
            return code
    if isinstance(exc, ConnectorError):
        return "FETCH_FAILED"
    return "UNKNOWN_ERROR"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _require(ctx: ConnectorContext, key: str, where: str = "config") -> Any:
    value = ctx.config.get(key) if where == "config" else ctx.credentials.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ConnectorError(f"Missing required {where} field: {key}")
    return value


class _TextExtractor(HTMLParser):
    """Minimal HTML→text extraction (stdlib, no extra dependency)."""

    SKIP = {"script", "style", "noscript", "template", "svg", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag in self.SKIP:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip_depth and data.strip():
            self._chunks.append(data.strip())

    def text(self) -> str:
        return "\n".join(self._chunks)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html)
    except Exception as e:  # noqa: BLE001
        raise ConnectorError(f"HTML parse failed: {e}") from e
    return parser.text()


def strip_html_tags(value: str) -> str:
    return re.sub(r"<[^>]+>", " ", value or "")


# ---------------------------------------------------------------------------
# website crawler
# ---------------------------------------------------------------------------


class WebsiteConnector(BaseConnector):
    """Crawl one host starting from a base URL (bounded BFS)."""

    type_name = "website"

    def validate(self, ctx: ConnectorContext) -> None:
        base_url = _require(ctx, "base_url")
        parsed = urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ConnectorError("website.base_url must be an absolute http(s) URL")
        max_pages = int(ctx.config.get("max_pages", 10))
        if not 1 <= max_pages <= 100:
            raise ConnectorError("website.max_pages must be between 1 and 100")

    def fetch(self, ctx: ConnectorContext, max_items: int = 200) -> Iterable[ConnectorItem]:
        base_url = str(ctx.config["base_url"]).rstrip("/")
        max_pages = min(int(ctx.config.get("max_pages", 10)), max_items)
        timeout = float(ctx.config.get("timeout_seconds", 15))
        origin = urlparse(base_url)
        host = origin.netloc
        checkpoint = ctx.checkpoint if isinstance(ctx.checkpoint, dict) else {}
        previous = checkpoint.get("pages")
        previous = (
            {str(url): meta for url, meta in previous.items() if isinstance(meta, dict)}
            if isinstance(previous, dict)
            else {}
        )

        visited: set[str] = set()
        queue = [base_url]
        items: list[ConnectorItem] = []
        pages: dict[str, dict[str, Any]] = {}
        missing: set[str] = set()
        with httpx.Client(follow_redirects=True, timeout=timeout) as client:
            while queue and len(visited) < max_pages:
                url = queue.pop(0)
                normalized = url.split("#")[0]
                if normalized in visited:
                    continue
                visited.add(normalized)
                old = previous.get(normalized) or {}
                headers: dict[str, str] = {}
                if isinstance(old.get("etag"), str) and old["etag"]:
                    headers["If-None-Match"] = old["etag"]
                if isinstance(old.get("last_modified"), str) and old["last_modified"]:
                    headers["If-Modified-Since"] = old["last_modified"]
                try:
                    resp = client.get(normalized, headers=headers)
                except httpx.HTTPError as e:
                    raise ConnectorError(f"website fetch failed for {normalized}: {e}") from e
                if resp.status_code == 304:
                    # Unchanged since the checkpoint: no download, no re-ingest.
                    pages[normalized] = old
                    continue
                if resp.status_code in (404, 410):
                    if normalized in previous:
                        missing.add(normalized)
                    continue
                if resp.status_code >= 400:
                    raise ConnectorError(f"website fetch HTTP {resp.status_code} for {normalized}")
                content_type = resp.headers.get("content-type", "")
                if "html" not in content_type and "text" not in content_type:
                    continue
                text = html_to_text(resp.text)
                if not text.strip():
                    continue
                title_match = re.search(r"<title[^>]*>(.*?)</title>", resp.text, re.IGNORECASE | re.DOTALL)
                title = strip_html_tags(title_match.group(1)).strip() if title_match else normalized
                etag = resp.headers.get("etag")
                last_modified = resp.headers.get("last-modified")
                pages[normalized] = {"etag": etag, "last_modified": last_modified}
                items.append(
                    ConnectorItem(
                        external_id=normalized,
                        title=title[:255] or normalized,
                        text=text,
                        mime="text/plain",
                        uri=normalized,
                        metadata={
                            "source": "website",
                            "url": normalized,
                            "etag": etag,
                            "last_modified": last_modified,
                        },
                    )
                )
                for href in re.findall(r'href=["\']([^"\'#]+)["\']', resp.text):
                    absolute = urljoin(normalized, href)
                    if urlparse(absolute).netloc == host and absolute.startswith(("http://", "https://")):
                        queue.append(absolute.split("#")[0])

        if not items and not pages and not previous:
            raise ConnectorError(f"website crawl produced no text content from {base_url}")
        # Explicitly removed pages are reported from the checkpoint. A page that
        # simply was not visited (max_pages truncation) is never deleted.
        for url in sorted(missing):
            items.append(
                ConnectorItem(
                    external_id=url,
                    title=url,
                    text="",
                    mime="text/plain",
                    metadata={"__deleted__": True, "source": "website", "url": url},
                )
            )
        merged = {**previous, **pages}
        for url in missing:
            merged.pop(url, None)
        if len(merged) > 5000:
            merged = dict(list(merged.items())[-5000:])
        self._next_checkpoint = {"pages": merged}
        return items

    def next_checkpoint(self, ctx: ConnectorContext, items: list[ConnectorItem]) -> dict[str, Any] | None:
        return getattr(self, "_next_checkpoint", None)


# ---------------------------------------------------------------------------
# GitHub repository connector
# ---------------------------------------------------------------------------


class GitHubConnector(BaseConnector):
    """Fetch markdown/text files from a GitHub repository via the REST API."""

    type_name = "github"
    DEFAULT_API = "https://api.github.com"

    def validate(self, ctx: ConnectorContext) -> None:
        repo = _require(ctx, "repo")
        if not re.match(r"^[\w.-]+/[\w.-]+$", str(repo)):
            raise ConnectorError("github.repo must look like 'owner/name'")
        branch = ctx.config.get("branch") or "main"
        if not isinstance(branch, str) or len(branch) > 200:
            raise ConnectorError("github.branch invalid")

    def _headers(self, ctx: ConnectorContext) -> dict[str, str]:
        headers = {"Accept": "application/vnd.github+json"}
        token = ctx.credentials.get("token") or ctx.config.get("token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def fetch(self, ctx: ConnectorContext, max_items: int = 200) -> Iterable[ConnectorItem]:
        repo = str(ctx.config["repo"])
        branch = str(ctx.config.get("branch") or "main")
        api_base = str(ctx.config.get("api_base_url", self.DEFAULT_API)).rstrip("/")
        max_items = min(max_items, int(ctx.config.get("max_files", 50)) or 50)
        wanted_exts = {".md", ".txt", ".rst", ".json", ".csv"}
        timeout = float(ctx.config.get("timeout_seconds", 20))
        with httpx.Client(timeout=timeout, headers=self._headers(ctx)) as client:
            tree_url = f"{api_base}/repos/{repo}/git/trees/{branch}?recursive=1"
            try:
                resp = client.get(tree_url)
            except httpx.HTTPError as e:
                raise ConnectorError(f"github request failed: {e}") from e
            if resp.status_code == 404:
                raise ConnectorError(f"github repo/branch not found: {repo}@{branch}")
            if resp.status_code in (401, 403):
                raise ConnectorError(f"github auth failed (HTTP {resp.status_code}): provide a valid token for private repos")
            if resp.status_code >= 400:
                raise ConnectorError(f"github API HTTP {resp.status_code}")
            payload = resp.json()
            tree = payload.get("tree", [])
            tree_sha = payload.get("sha")
            tree_truncated = bool(payload.get("truncated"))
            checkpoint = ctx.checkpoint if isinstance(ctx.checkpoint, dict) else {}
            previous = checkpoint.get("files") if isinstance(checkpoint.get("files"), dict) else {}
            previous = {str(path): str(sha) for path, sha in previous.items() if sha}
            full_sync = bool(ctx.config.get("full_sync"))

            # A repo tree SHA identifies the whole repository state: if it is
            # unchanged since the checkpoint, nothing needs downloading.
            if not full_sync and previous and tree_sha and checkpoint.get("tree_sha") == tree_sha:
                self._next_checkpoint = checkpoint
                return []

            candidates: list[tuple[str, str]] = []
            for entry in tree:
                if entry.get("type") != "blob":
                    continue
                path = entry.get("path", "")
                ext = "." + path.rsplit(".", 1)[-1].lower() if "." in path else ""
                if ext not in wanted_exts:
                    continue
                if entry.get("size", 0) > 512 * 1024:
                    continue
                candidates.append((path, str(entry.get("sha") or "")))

            files: dict[str, str] = {}
            changed: list[tuple[str, str]] = []
            for path, sha in candidates:
                if not full_sync and previous.get(path) and previous[path] == sha:
                    files[path] = sha  # unchanged: keep its blob SHA in the checkpoint
                    continue
                changed.append((path, sha))

            items: list[ConnectorItem] = []
            truncated_by_limit = len(changed) > max_items
            for path, sha in changed[:max_items]:
                try:
                    raw = client.get(f"{api_base}/repos/{repo}/contents/{path}?ref={branch}")
                except httpx.HTTPError as e:
                    raise ConnectorError(f"github content fetch failed for {path}: {e}") from e
                if raw.status_code >= 400:
                    raise ConnectorError(f"github content fetch HTTP {raw.status_code} for {path}")
                content_json = raw.json()
                if content_json.get("encoding") != "base64":
                    raise ConnectorError(f"github unexpected encoding for {path}: {content_json.get('encoding')}")
                import base64 as _b64

                data = _b64.b64decode(content_json["content"])
                files[path] = sha
                items.append(
                    ConnectorItem(
                        external_id=f"{repo}@{branch}:{path}",
                        title=path,
                        data=data,
                        mime="text/plain",
                        uri=f"https://github.com/{repo}/blob/{branch}/{path}",
                        metadata={"source": "github", "repo": repo, "branch": branch, "path": path},
                    )
                )

            # Deletions are only trustworthy when the recursive tree listing was
            # complete and every changed file was fetched in this run.
            if previous and not tree_truncated and not truncated_by_limit:
                removed = sorted(set(previous) - set(files))
                for path in removed:
                    items.append(
                        ConnectorItem(
                            external_id=f"{repo}@{branch}:{path}",
                            title=path,
                            text="",
                            mime="text/plain",
                            metadata={
                                "__deleted__": True,
                                "source": "github",
                                "repo": repo,
                                "branch": branch,
                                "path": path,
                            },
                        )
                    )
            if not items and not previous:
                raise ConnectorError(f"github: no supported files found in {repo}@{branch}")
            self._next_checkpoint = {"tree_sha": tree_sha, "files": files}
            return items

    def next_checkpoint(self, ctx: ConnectorContext, items: list[ConnectorItem]) -> dict[str, Any] | None:
        return getattr(self, "_next_checkpoint", None)


# ---------------------------------------------------------------------------
# REST connector
# ---------------------------------------------------------------------------


class RestConnector(BaseConnector):
    """Pull text records from a JSON API endpoint (supports limit/offset pagination)."""

    type_name = "rest"

    def validate(self, ctx: ConnectorContext) -> None:
        url = _require(ctx, "url")
        parsed = urlparse(str(url))
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ConnectorError("rest.url must be an absolute http(s) URL")
        item_path = ctx.config.get("item_path")
        if item_path is not None and not isinstance(item_path, str):
            raise ConnectorError("rest.item_path must be a dot-separated string when provided")

    def _extract_items(self, payload: Any, item_path: str | None) -> list[dict[str, Any]]:
        data = payload
        if item_path:
            for part in item_path.split("."):
                if isinstance(data, dict):
                    data = data.get(part)
                else:
                    raise ConnectorError(f"rest.item_path '{item_path}' does not match response shape")
        if not isinstance(data, list):
            raise ConnectorError("rest response items must be a JSON array (check item_path)")
        return [entry for entry in data if isinstance(entry, dict)]

    def fetch(self, ctx: ConnectorContext, max_items: int = 200) -> Iterable[ConnectorItem]:
        url = str(ctx.config["url"])
        limit = min(int(ctx.config.get("page_size", 50)), max_items)
        max_pages = min(int(ctx.config.get("max_pages", 4)), 20)
        title_field = ctx.config.get("title_field", "title")
        text_fields = ctx.config.get("text_fields") or ["content", "text", "body", "description"]
        if isinstance(text_fields, str):
            text_fields = [text_fields]
        timeout = float(ctx.config.get("timeout_seconds", 15))
        headers = {"Accept": "application/json"}
        token = ctx.credentials.get("token") or ctx.config.get("token")
        if token:
            headers["Authorization"] = f"Bearer {token}"

        # Opt-in watermark: config {"incremental_param": "updated_since"} adds
        # the previous successful sync time to every page request.
        since_param = ctx.config.get("incremental_param")
        since_value = str(ctx.since_iso) if (since_param and ctx.since_iso) else None

        items: list[ConnectorItem] = []
        with httpx.Client(timeout=timeout, headers=headers) as client:
            for page in range(max_pages):
                request_params: dict[str, Any] = {"limit": limit, "offset": page * limit}
                if since_value:
                    request_params[str(since_param)] = since_value
                page_url = url
                try:
                    resp = client.get(url, params=request_params)
                except httpx.HTTPError as e:
                    raise ConnectorError(f"rest fetch failed for {page_url}: {e}") from e
                if resp.status_code in (401, 403):
                    raise ConnectorError(f"rest endpoint auth failed (HTTP {resp.status_code})")
                if resp.status_code >= 400:
                    raise ConnectorError(f"rest endpoint HTTP {resp.status_code} for {page_url}")
                try:
                    records = self._extract_items(resp.json(), ctx.config.get("item_path"))
                except ValueError as e:
                    raise ConnectorError(f"rest response is not valid JSON: {e}") from e
                if not records:
                    break
                for record in records:
                    text = "\n".join(str(record.get(field_name)) for field_name in text_fields if record.get(field_name))
                    if not text.strip():
                        continue
                    external_id = str(record.get("id") or record.get("uuid") or hashlib.sha256(text.encode()).hexdigest()[:32])
                    items.append(
                        ConnectorItem(
                            external_id=external_id,
                            title=str(record.get(title_field) or external_id)[:255],
                            text=text,
                            mime="text/plain",
                            uri=page_url,
                            metadata={"source": "rest", "endpoint": page_url},
                        )
                    )
                    if len(items) >= max_items:
                        return items
                if len(records) < limit:
                    break
        if not items:
            if ctx.since_iso:
                # A watermark with no new records is a successful incremental sync.
                return []
            raise ConnectorError(f"rest endpoint yielded no text records: {url}")
        return items


# ---------------------------------------------------------------------------
# SQL connectors
# ---------------------------------------------------------------------------


_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def _cursor_text(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        try:
            return str(value.isoformat())
        except Exception:  # noqa: BLE001
            return str(value)
    return str(value)


def _fetch_sql_rows(ctx: ConnectorContext, driver: str) -> tuple[list[tuple[str, str, str]], str | None, bool]:
    """Execute a read-only query and return (rows, next_cursor, authoritative).

    When incremental_column is configured, the configured SELECT is wrapped so
    only rows newer than the checkpoint cursor are returned. The column name is
    validated as an identifier; the cursor itself is always bound, never
    interpolated. authoritative is True only for a complete full fetch, which
    is the only case where missing rows may be treated as deletions.
    """
    import sqlalchemy as sa
    from sqlalchemy import text as sql_text

    connection_url = _require(ctx, "connection_url" if driver == "postgres" else "connection_url")
    query = _require(ctx, "query")
    id_field = ctx.config.get("id_field", "id")
    title_field = ctx.config.get("title_field", "title")
    content_field = ctx.config.get("content_field", "content")
    max_rows = min(int(ctx.config.get("max_rows", 100)), 1000)
    incremental_column = ctx.config.get("incremental_column")
    if incremental_column is not None and not _IDENTIFIER.match(str(incremental_column)):
        raise ConnectorError(f"{driver}.incremental_column must be a simple column identifier")

    lowered = str(query).lstrip().lower()
    if not lowered.startswith("select"):
        raise ConnectorError(f"{driver} query must be a SELECT statement")
    if ";" in str(query).rstrip().rstrip(";"):
        raise ConnectorError(f"{driver} query must be a single statement")

    if driver == "postgres":
        if not str(connection_url).startswith(("postgresql://", "postgresql+psycopg://", "postgres://")):
            raise ConnectorError("postgres connection_url must start with postgresql:// or postgres://")
    else:
        if not str(connection_url).startswith(("mysql://", "mysql+pymysql://")):
            raise ConnectorError("mysql connection_url must start with mysql:// or mysql+pymysql://")

    url = str(connection_url)
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    if url.startswith("mysql://"):
        url = url.replace("mysql://", "mysql+pymysql://", 1)

    # Allow the password to live in encrypted credentials instead of the
    # connector config. Config is visible to organization members; credentials
    # are encrypted at rest and never returned by the API.
    cred_username = ctx.credentials.get("username")
    cred_password = ctx.credentials.get("password")
    if cred_password:
        try:
            parsed = sa.engine.make_url(url)
            parsed = parsed.set(
                username=str(cred_username) if cred_username else parsed.username,
                password=str(cred_password),
            )
            url = parsed.render_as_string(hide_password=False)
        except Exception as exc:  # noqa: BLE001
            raise ConnectorError(f"{driver} connection_url is invalid: {exc}") from exc

    checkpoint = ctx.checkpoint if isinstance(ctx.checkpoint, dict) else {}
    cursor = _cursor_text(checkpoint.get("cursor"))
    if incremental_column and not cursor:
        # First incremental run falls back to the last successful sync time.
        cursor = ctx.since_iso or None

    query_body = str(query).strip().rstrip(";")
    wrapped = f"SELECT * FROM ({query_body}) AS _nexus_src"
    params: dict[str, Any] = {}
    if incremental_column:
        if cursor:
            wrapped += f' WHERE _nexus_src."{incremental_column}" > :nexus_since'
            params["nexus_since"] = cursor
        wrapped += f' ORDER BY _nexus_src."{incremental_column}" ASC'
    wrapped += f" LIMIT {max_rows}"

    engine = None
    try:
        engine = sa.create_engine(url, connect_args={"connect_timeout": 10} if driver == "postgres" else {})
        with engine.connect() as conn:
            result = conn.execute(sql_text(wrapped), params)
            columns = list(result.keys())
            rows = result.fetchmany(max_rows)
    except Exception as e:  # noqa: BLE001
        raise ConnectorError(f"{driver} query failed: {e}") from e
    finally:
        if engine is not None:
            engine.dispose()

    def col_index(name: str) -> int | None:
        lname = name.lower()
        for i, c in enumerate(columns):
            if c.lower() == lname:
                return i
        return None

    id_i, title_i, content_i = col_index(id_field), col_index(title_field), col_index(content_field)
    if content_i is None:
        raise ConnectorError(f"{driver} result must contain '{content_field}' column (got: {columns})")

    out: list[tuple[str, str, str]] = []
    for row in rows:
        row_id = str(row[id_i]) if id_i is not None else hashlib.sha256(str(row[content_i]).encode()).hexdigest()[:32]
        title = str(row[title_i]) if title_i is not None else row_id
        out.append((row_id, title, str(row[content_i])))

    next_cursor = cursor
    if incremental_column:
        cursor_i = col_index(str(incremental_column))
        if cursor_i is not None:
            values = [text for text in (_cursor_text(row[cursor_i]) for row in rows) if text]
            if values:
                next_cursor = max(values)
    if not out:
        if incremental_column and cursor:
            # No new rows since the watermark is a successful incremental sync.
            return [], next_cursor, False
        raise ConnectorError(f"{driver} query returned no rows")
    authoritative = not incremental_column and len(out) < max_rows
    return out, next_cursor, authoritative


class PostgresConnector(BaseConnector):
    """Sync rows from an external PostgreSQL database."""

    type_name = "postgres"

    def validate(self, ctx: ConnectorContext) -> None:
        url = str(_require(ctx, "connection_url"))
        if not url.startswith(("postgresql://", "postgres://", "postgresql+psycopg://")):
            raise ConnectorError("postgres connection_url must start with postgresql:// or postgres://")
        _require(ctx, "query")

    def test_connection(self, ctx: ConnectorContext) -> dict[str, Any]:
        self.validate(ctx)
        probe = ConnectorContext({**ctx.config, "max_rows": 1}, ctx.credentials, ctx.since_iso, ctx.checkpoint)
        rows, _cursor, _authoritative = _fetch_sql_rows(probe, "postgres")
        return {"ok": True, "sample": rows[0][1][:120]}

    def fetch(self, ctx: ConnectorContext, max_items: int = 200) -> Iterable[ConnectorItem]:
        rows, cursor, authoritative = _fetch_sql_rows(ctx, "postgres")
        self._next_checkpoint = (
            {"cursor": cursor, "authoritative": authoritative} if cursor else None
        )
        return [
            ConnectorItem(
                external_id=f"pg:{row_id}",
                title=title[:255],
                text=content,
                mime="text/plain",
                metadata={"source": "postgres", "external_id": row_id},
            )
            for row_id, title, content in rows
        ]

    def next_checkpoint(self, ctx: ConnectorContext, items: list[ConnectorItem]) -> dict[str, Any] | None:
        return getattr(self, "_next_checkpoint", None)


class MySQLConnector(BaseConnector):
    """Sync rows from an external MySQL database (pymysql driver)."""

    type_name = "mysql"

    def validate(self, ctx: ConnectorContext) -> None:
        url = str(_require(ctx, "connection_url"))
        if not url.startswith(("mysql://", "mysql+pymysql://")):
            raise ConnectorError("mysql connection_url must start with mysql:// or mysql+pymysql://")
        _require(ctx, "query")

    def test_connection(self, ctx: ConnectorContext) -> dict[str, Any]:
        self.validate(ctx)
        probe = ConnectorContext({**ctx.config, "max_rows": 1}, ctx.credentials, ctx.since_iso, ctx.checkpoint)
        rows, _cursor, _authoritative = _fetch_sql_rows(probe, "mysql")
        return {"ok": True, "sample": rows[0][1][:120]}

    def fetch(self, ctx: ConnectorContext, max_items: int = 200) -> Iterable[ConnectorItem]:
        try:
            import pymysql  # noqa: F401
        except ImportError as e:
            raise ConnectorError(
                "mysql connector requires pymysql (add backend/requirements-mysql.txt dependencies)"
            ) from e
        rows, cursor, authoritative = _fetch_sql_rows(ctx, "mysql")
        self._next_checkpoint = (
            {"cursor": cursor, "authoritative": authoritative} if cursor else None
        )
        return [
            ConnectorItem(
                external_id=f"mysql:{row_id}",
                title=title[:255],
                text=content,
                mime="text/plain",
                metadata={"source": "mysql", "external_id": row_id},
            )
            for row_id, title, content in rows
        ]

    def next_checkpoint(self, ctx: ConnectorContext, items: list[ConnectorItem]) -> dict[str, Any] | None:
        return getattr(self, "_next_checkpoint", None)


# ---------------------------------------------------------------------------
# Google Drive connector (OAuth2 refresh token, no google SDK)
# ---------------------------------------------------------------------------


class GDriveConnector(BaseConnector):
    """List and download files from Google Drive using an OAuth2 refresh token."""

    type_name = "gdrive"
    TOKEN_URL = "https://oauth2.googleapis.com/token"
    LIST_URL = "https://www.googleapis.com/drive/v3/files"
    EXPORT_URL = "https://www.googleapis.com/drive/v3/files/{file_id}/export"
    DOWNLOAD_URL = "https://www.googleapis.com/drive/v3/files/{file_id}"

    TEXT_MIMES = ("text/plain", "text/markdown", "application/json", "text/csv")
    EXPORT_MIMES = {
        "application/vnd.google-apps.document": "text/markdown",
        "application/vnd.google-apps.spreadsheet": "text/csv",
    }

    def validate(self, ctx: ConnectorContext) -> None:
        for field in ("client_id", "client_secret", "refresh_token"):
            _require(ctx, field, where="credentials")
        folder_id = ctx.config.get("folder_id")
        if folder_id is not None and not isinstance(folder_id, str):
            raise ConnectorError("gdrive.folder_id must be a string")

    def _access_token(self, ctx: ConnectorContext, timeout: float) -> str:
        try:
            resp = httpx.post(
                self.TOKEN_URL,
                data={
                    "client_id": ctx.credentials["client_id"],
                    "client_secret": ctx.credentials["client_secret"],
                    "refresh_token": ctx.credentials["refresh_token"],
                    "grant_type": "refresh_token",
                },
                timeout=timeout,
            )
        except httpx.HTTPError as e:
            raise ConnectorError(f"gdrive token request failed: {e}") from e
        if resp.status_code != 200:
            raise ConnectorError(f"gdrive token refresh failed (HTTP {resp.status_code}): check client_id/secret/refresh_token")
        token = resp.json().get("access_token")
        if not token:
            raise ConnectorError("gdrive token refresh returned no access_token")
        return str(token)

    def fetch(self, ctx: ConnectorContext, max_items: int = 200) -> Iterable[ConnectorItem]:
        max_items = min(max_items, int(ctx.config.get("max_files", 25)) or 25)
        timeout = float(ctx.config.get("timeout_seconds", 20))
        access_token = self._access_token(ctx, timeout)
        headers = {"Authorization": f"Bearer {access_token}"}
        params: dict[str, Any] = {
            "pageSize": min(100, max_items),
            "fields": "nextPageToken, files(id, name, mimeType, modifiedTime)",
        }
        conditions = ["trashed = false"]
        folder = ctx.config.get("folder_id")
        if folder:
            conditions.append(f"'{folder}' in parents")
        if ctx.since_iso:
            # Google requires an RFC3339 timestamp inside the q expression.
            watermark = "".join(ch for ch in str(ctx.since_iso) if ch.isalnum() or ch in ":.+-")
            conditions.append(f"modifiedTime > '{watermark}'")
        params["q"] = " and ".join(conditions)

        files: list[dict[str, Any]] = []
        while True:
            try:
                resp = httpx.get(self.LIST_URL, headers=headers, params=params, timeout=timeout)
            except httpx.HTTPError as e:
                raise ConnectorError(f"gdrive list request failed: {e}") from e
            if resp.status_code in (401, 403):
                raise ConnectorError(f"gdrive authorization failed (HTTP {resp.status_code})")
            if resp.status_code >= 400:
                raise ConnectorError(f"gdrive list HTTP {resp.status_code}")
            payload = resp.json()
            files.extend(payload.get("files", []))
            token = payload.get("nextPageToken")
            if not token or len(files) >= max_items:
                break
            params["pageToken"] = token
        if not files:
            if ctx.since_iso:
                return []
            raise ConnectorError("gdrive: no files found in scope")
        items: list[ConnectorItem] = []
        for f in files[:max_items]:
            file_id = f["id"]
            name = f.get("name") or file_id
            mime = f.get("mimeType", "application/octet-stream")
            if mime in self.EXPORT_MIMES:
                url = self.EXPORT_URL.format(file_id=file_id)
                params_export = {"mimeType": self.EXPORT_MIMES[mime]}
            elif any(mime.startswith(t) for t in self.TEXT_MIMES) or mime == "application/octet-stream":
                url = self.DOWNLOAD_URL.format(file_id=file_id)
                params_export = None
            else:
                continue
            try:
                dl = httpx.get(url, headers=headers, params=params_export, timeout=timeout)
            except httpx.HTTPError as e:
                raise ConnectorError(f"gdrive download failed for {name}: {e}") from e
            if dl.status_code >= 400:
                raise ConnectorError(f"gdrive download HTTP {dl.status_code} for {name}")
            items.append(
                ConnectorItem(
                    external_id=f"gdrive:{file_id}",
                    title=name,
                    data=dl.content,
                    mime=self.EXPORT_MIMES.get(mime, "text/plain"),
                    uri=f"https://drive.google.com/file/d/{file_id}/view",
                    metadata={"source": "gdrive", "file_id": file_id, "modified": f.get("modifiedTime")},
                )
            )
        if not items:
            raise ConnectorError("gdrive: no downloadable text files found")
        return items


# ---------------------------------------------------------------------------
# Email connector (IMAP)
# ---------------------------------------------------------------------------


class EmailConnector(BaseConnector):
    """Fetch recent messages from an IMAP mailbox (stdlib imaplib, no new deps)."""

    type_name = "email"

    def validate(self, ctx: ConnectorContext) -> None:
        _require(ctx, "host")
        _require(ctx, "username", where="credentials")
        _require(ctx, "password", where="credentials")
        port = int(ctx.config.get("port", 993))
        if not 1 <= port <= 65535:
            raise ConnectorError("email.port invalid")
        folder = ctx.config.get("folder", "INBOX")
        if not isinstance(folder, str) or not folder:
            raise ConnectorError("email.folder invalid")

    @staticmethod
    def _normalise_password(host: str, password: str) -> str:
        """Accept Gmail App Passwords pasted with their display spaces."""
        password = str(password)
        if "gmail" in host.lower() or "googlemail" in host.lower():
            compact = "".join(password.split())
            if compact != password and len(compact) == 16 and compact.isalnum():
                return compact
        return password

    @staticmethod
    def _login_error(host: str, error: Exception) -> ConnectorError:
        text = str(error)
        lower = text.lower()
        if any(
            marker in lower
            for marker in (
                "authenticationfailed",
                "invalid credentials",
                "authentication failed",
                "application-specific password",
                "app password",
                "web login required",
            )
        ):
            if "gmail" in host.lower() or "googlemail" in host.lower():
                return ConnectorError(
                    "email: Gmail rejected the login. Gmail IMAP does not accept your "
                    "normal account password: enable 2-Step Verification, create a "
                    "16-character App Password at https://myaccount.google.com/apppasswords, "
                    "and use that here. For a Google Workspace account (for example "
                    "@sece.ac.in), the administrator may have disabled App Passwords or "
                    "IMAP; use OAuth2 or ask the administrator. "
                    f"Server said: {text}"
                )
            return ConnectorError(
                "email: IMAP authentication failed. If your provider uses two-step "
                "verification, use an app-specific password instead of your normal "
                f"account password. Server said: {text}"
            )
        return ConnectorError(f"email: cannot connect/login to {host}: {text}")

    def _connect(self, ctx: ConnectorContext):
        import imaplib

        host = str(ctx.config["host"])
        port = int(ctx.config.get("port", 993))
        use_ssl = bool(ctx.config.get("use_ssl", True))
        timeout = float(ctx.config.get("timeout_seconds", 20) or 20)
        username = str(ctx.credentials["username"]).strip()
        password = self._normalise_password(host, str(ctx.credentials["password"]))
        try:
            imap = (
                imaplib.IMAP4_SSL(host, port, timeout=timeout)
                if use_ssl
                else imaplib.IMAP4(host, port, timeout=timeout)
            )
            login_result = imap.login(username, password)
        except Exception as e:  # noqa: BLE001
            raise self._login_error(host, e) from e
        if login_result[0] != "OK":
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass
            raise ConnectorError(f"email: IMAP login failed: {login_result}")
        return imap

    def test_connection(self, ctx: ConnectorContext) -> dict[str, Any]:
        """Actually authenticate and select the folder — not just validate fields."""
        self.validate(ctx)
        folder = str(ctx.config.get("folder", "INBOX"))
        imap = self._connect(ctx)
        try:
            status, _ = imap.select(folder)
            if status != "OK":
                raise ConnectorError(f"email: cannot select folder {folder}")
            return {"ok": True, "folder": folder}
        finally:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _parse_uidvalidity(value: Any) -> int | None:
        try:
            if isinstance(value, (bytes, bytearray)):
                text = bytes(value).decode("ascii", errors="ignore")
            else:
                text = str(value)
            match = re.search(r"UIDVALIDITY\s+(\d+)", text, re.IGNORECASE)
            if match:
                return int(match.group(1))
            # imaplib returns b'77' for a bare response in many servers.
            cleaned = text.strip().strip("[]").strip("'\"").split()[0]
            return int(cleaned)
        except Exception:  # noqa: BLE001 - server without UIDVALIDITY
            return None

    def _uidvalidity(self, imap: Any) -> int | None:
        try:
            status, data = imap.response("UIDVALIDITY")
            if status == "OK" and data:
                return self._parse_uidvalidity(data[0])
        except Exception:  # noqa: BLE001
            return None
        return None

    def fetch(self, ctx: ConnectorContext, max_items: int = 200) -> Iterable[ConnectorItem]:
        import email as email_lib

        folder = str(ctx.config.get("folder", "INBOX"))
        max_items = min(max_items, int(ctx.config.get("max_messages", 20)) or 20)
        checkpoint = ctx.checkpoint if isinstance(ctx.checkpoint, dict) else {}
        imap = self._connect(ctx)
        try:
            status, _ = imap.select(folder)
            if status != "OK":
                raise ConnectorError(f"email: cannot select folder {folder}")
            uidvalidity = self._uidvalidity(imap)
            previous_uidvalidity = checkpoint.get("uidvalidity")
            previous_uid = int(checkpoint.get("last_uid") or 0)
            same_mailbox = (
                bool(uidvalidity)
                and int(previous_uidvalidity or 0) == int(uidvalidity)
                and checkpoint.get("folder", folder) == folder
            )
            if not same_mailbox or bool(ctx.config.get("full_sync")):
                # First sync, mailbox reset (UIDVALIDITY changed) or explicit
                # full fallback: fetch the newest messages and reset the cursor.
                previous_uid = 0

            if previous_uid:
                status, data = imap.uid("SEARCH", None, f"UID {previous_uid + 1}:*")
            else:
                status, data = imap.uid("SEARCH", None, "ALL")
            if status != "OK":
                raise ConnectorError("email: IMAP search failed")
            raw_ids = data[0].split() if data and data[0] else []
            uids: list[int] = []
            for raw in raw_ids:
                try:
                    uid_value = int(raw)
                except (TypeError, ValueError):
                    continue
                if uid_value > previous_uid:
                    uids.append(uid_value)
            ids = sorted(uids)[-max_items:]

            items: list[ConnectorItem] = []
            max_uid = previous_uid
            for uid in reversed(ids):  # newest first
                status, msg_data = imap.uid("FETCH", str(uid), "(RFC822)")
                if status != "OK" or not msg_data:
                    continue
                raw_message = None
                actual_uid = uid
                for part in msg_data:
                    if isinstance(part, tuple) and len(part) >= 2:
                        header, payload = part[0], part[1]
                        if isinstance(payload, (bytes, bytearray)):
                            raw_message = bytes(payload)
                        match = re.search(
                            rb"UID\s+(\d+)",
                            header if isinstance(header, (bytes, bytearray)) else str(header).encode(),
                        )
                        if match:
                            actual_uid = int(match.group(1))
                if raw_message is None:
                    continue
                max_uid = max(max_uid, actual_uid)
                message = email_lib.message_from_bytes(raw_message)
                body_parts: list[str] = []
                if message.is_multipart():
                    for part in message.walk():
                        ctype = part.get_content_type()
                        if ctype in ("text/plain", "text/html") and not part.get_filename():
                            payload = part.get_payload(decode=True)
                            if payload:
                                text = payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
                                if ctype == "text/html":
                                    text = html_to_text(text)
                                body_parts.append(text)
                else:
                    payload = message.get_payload(decode=True)
                    if payload:
                        text = payload.decode(message.get_content_charset() or "utf-8", errors="ignore")
                        if message.get_content_type() == "text/html":
                            text = html_to_text(text)
                        body_parts.append(text)
                body = "\n".join(body_parts).strip()
                if not body:
                    continue
                message_id = message.get("Message-ID") or hashlib.sha256(body.encode()).hexdigest()[:32]
                items.append(
                    ConnectorItem(
                        external_id=f"mail:{message_id}",
                        title=str(message.get("Subject") or "(no subject)")[:255],
                        text=f"From: {message.get('From')}\nDate: {message.get('Date')}\n\n{body}",
                        mime="text/plain",
                        metadata={
                            "source": "email",
                            "folder": folder,
                            "message_id": message_id,
                            "uid": actual_uid,
                            "uidvalidity": uidvalidity,
                        },
                    )
                )
        finally:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass
        self._next_checkpoint = (
            {"uidvalidity": uidvalidity, "last_uid": max_uid, "folder": folder}
            if uidvalidity and max_uid
            else None
        )
        # An empty mailbox (or a mailbox with no text bodies) is a successful
        # sync with zero items, not a failure.
        return items

    def next_checkpoint(self, ctx: ConnectorContext, items: list[ConnectorItem]) -> dict[str, Any] | None:
        return getattr(self, "_next_checkpoint", None)


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------

_CONNECTORS: dict[str, type[BaseConnector]] = {
    c.type_name: c
    for c in (WebsiteConnector, GitHubConnector, RestConnector, PostgresConnector, MySQLConnector, GDriveConnector, EmailConnector)
}


def get_connector(type_name: str) -> BaseConnector:
    cls = _CONNECTORS.get(type_name)
    if cls is None:
        raise ConnectorError(f"Unknown connector type '{type_name}' (valid: {', '.join(sorted(_CONNECTORS))})")
    return cls()


def parse_config(raw: str | None) -> dict[str, Any]:
    import json

    if not raw:
        return {}
    try:
        config = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ConnectorError(f"Stored connector config is corrupt: {e}") from e
    return config if isinstance(config, dict) else {}

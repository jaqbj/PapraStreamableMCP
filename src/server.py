"""
Papra MCP Server — Streamable HTTP transport for document search & retrieval.

Runs next to Papra on a shared internal network and talks to Papra's
org-scoped REST API with a Bearer API key. Clients authenticate to this
server with a separate bearer token (MCP_AUTH_TOKEN).
"""

import asyncio
import base64
import binascii
import hmac
import logging
import os
import re
import sys
from typing import Annotated, Any, Literal, Optional, Union

import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

__version__ = "1.2.0"

# ---------------------------------------------------------------------------
# Configuration (all via environment variables)
# ---------------------------------------------------------------------------
PAPRA_URL = os.getenv("PAPRA_URL", "http://papra:1221/api").rstrip("/")
PAPRA_API_TOKEN = os.getenv("PAPRA_API_TOKEN", "")
PAPRA_ORG_ID = os.getenv("PAPRA_ORG_ID", "")  # empty = auto-discover (single org only)
MCP_AUTH_TOKEN = os.getenv("MCP_AUTH_TOKEN", "")
MCP_HOST = os.getenv("MCP_HOST", "0.0.0.0")
MCP_PORT = int(os.getenv("MCP_PORT", "8001"))
MAX_RESULT_CHARS = int(os.getenv("MAX_RESULT_CHARS", "4000"))
MAX_FILE_BYTES = int(os.getenv("MAX_FILE_BYTES", str(10 * 1024 * 1024)))
READ_ONLY = os.getenv("PAPRA_MCP_READ_ONLY", "false").lower() in ("1", "true", "yes")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("papra-mcp")

mcp = FastMCP(
    "papra-documents",
    host=MCP_HOST,
    port=MCP_PORT,
    # No per-session server state: lower memory, safe behind a load balancer.
    stateless_http=True,
    json_response=True,
)

# ---------------------------------------------------------------------------
# HTTP client (lazy-init, connection-pooled, lives for the whole process)
# ---------------------------------------------------------------------------
_http: Optional[httpx.AsyncClient] = None
_resolved_org_id: Optional[str] = None
_org_lock = asyncio.Lock()

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def get_client() -> httpx.AsyncClient:
    global _http
    if _http is None or _http.is_closed:
        _http = httpx.AsyncClient(
            base_url=PAPRA_URL,
            headers={"Authorization": f"Bearer {PAPRA_API_TOKEN}"},
            timeout=httpx.Timeout(30.0, connect=5.0),
        )
    return _http


def _id(value: str, kind: str) -> str:
    """Validate an ID before it is interpolated into a URL path."""
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ToolError(f"Invalid {kind} ID: {value!r}")
    return value


def _papra_error(r: httpx.Response) -> str:
    try:
        body = r.json()
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict) and err.get("message"):
            return f"{err.get('code', '')} {err['message']}".strip()
    except ValueError:
        pass
    return r.text[:200] or r.reason_phrase


async def _api(method: str, path: str, *, expect_json: bool = True, **kwargs: Any) -> Any:
    """Call the Papra API. Raises ToolError (isError=true for the client) on any failure."""
    try:
        r = await get_client().request(method, path, **kwargs)
    except httpx.HTTPError as e:
        raise ToolError(f"Papra unreachable: {type(e).__name__}") from e

    if r.status_code >= 400:
        raise ToolError(f"Papra returned HTTP {r.status_code}: {_papra_error(r)}")
    if not expect_json or r.status_code == 204:
        return r
    try:
        data = r.json()
    except ValueError:
        raise ToolError("Papra returned a non-JSON response")
    if not isinstance(data, dict):
        raise ToolError("Unexpected Papra response shape")
    return data


async def resolve_org_id() -> str:
    """Organization ID from env, or auto-discovered when the key sees exactly one org."""
    global _resolved_org_id
    if PAPRA_ORG_ID:
        return PAPRA_ORG_ID
    if _resolved_org_id:
        return _resolved_org_id

    async with _org_lock:
        if _resolved_org_id:
            return _resolved_org_id
        orgs = (await _api("GET", "/organizations")).get("organizations") or []
        if not orgs:
            raise ToolError("No organizations visible to this API key (needs organizations:read)")
        if len(orgs) > 1:
            listing = ", ".join(f"{o.get('name', '?')} ({o.get('id')})" for o in orgs)
            raise ToolError(f"API key sees {len(orgs)} organizations; set PAPRA_ORG_ID. Found: {listing}")
        _resolved_org_id = _id(str(orgs[0].get("id", "")), "organization")
        log.info("Auto-discovered org: %s (%s)", orgs[0].get("name", "?"), _resolved_org_id)
        return _resolved_org_id


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------
def _truncate(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n... [truncated at {limit} chars]"


def _join_limited(header: str, entries: list[str], limit: int = MAX_RESULT_CHARS) -> str:
    """Join whole entries until the limit is reached, never cutting one in half."""
    out = header
    for i, entry in enumerate(entries):
        piece = ("\n\n" if i else "") + entry
        if len(out) + len(piece) > limit:
            out += f"\n\n... [{len(entries) - i} more not shown; narrow the query or use paging]"
            break
        out += piece
    return out


def _doc_size(doc: dict) -> Any:
    return doc.get("originalSize", doc.get("size", "?"))


def _format_doc_brief(doc: dict) -> str:
    tags = ", ".join(t.get("name", "?") for t in doc.get("tags") or []) or "-"
    created = str(doc.get("createdAt") or "?")[:10]
    line = (
        f"[ID:{doc.get('id', '?')}] \"{doc.get('name', 'Untitled')}\"\n"
        f"  Created: {created} | Tags: {tags}\n"
        f"  Type: {doc.get('mimeType', '?')} | Size: {_doc_size(doc)} bytes"
    )
    if doc.get("documentDate"):
        line += f" | Document date: {str(doc['documentDate'])[:10]}"
    return line


PageIndex = Annotated[int, Field(ge=0, description="Zero-based page index.")]
PageSize = Annotated[int, Field(ge=1, le=100, description="Results per page (1-100).")]
SortField = Literal["createdAt", "updatedAt", "name", "documentDate"]
SortOrder = Literal["asc", "desc"]

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


def write_tool(*, destructive: bool = False, idempotent: bool = False):
    """Register a write tool unless PAPRA_MCP_READ_ONLY is set."""
    annotations = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=destructive,
        idempotentHint=idempotent,
        openWorldHint=False,
    )

    def decorator(fn):
        if READ_ONLY:
            return fn
        return mcp.tool(annotations=annotations)(fn)

    return decorator


async def _list_documents(params: dict) -> tuple[int, list[dict]]:
    org_id = await resolve_org_id()
    data = await _api("GET", f"/organizations/{org_id}/documents", params=params)
    return data.get("documentsCount", 0), data.get("documents") or []


# ---------------------------------------------------------------------------
# MCP tools — READ (documents:read, tags:read; organizations:read for auto-discovery)
# ---------------------------------------------------------------------------
@mcp.tool(annotations=READ)
async def search_documents(
    query: Annotated[str, Field(min_length=1, max_length=500)],
    page_index: PageIndex = 0,
    page_size: PageSize = 25,
) -> str:
    """Search documents using Papra's search syntax.

    Supports filters like: tag:invoice, name:receipt, date:>2024-01-01

    Args:
        query: Search query (supports advanced search filters).
        page_index: Zero-based page index (default 0).
        page_size: Results per page (default 25, max 100).
    """
    total, docs = await _list_documents({
        "searchQuery": query,
        "pageIndex": page_index,
        "pageSize": page_size,
        "sortField": "createdAt",
        "sortOrder": "desc",
    })
    if not docs:
        return f"No documents found for: {query}"
    header = f"Found {total} doc(s), page {page_index + 1} ({len(docs)} on this page):\n\n"
    return _join_limited(header, [_format_doc_brief(d) for d in docs])


@mcp.tool(annotations=READ)
async def list_recent_documents(
    page_index: PageIndex = 0,
    page_size: PageSize = 25,
    sort_field: SortField = "createdAt",
    sort_order: SortOrder = "desc",
) -> str:
    """Browse documents without a search query (sorted listing).

    Args:
        page_index: Zero-based page index.
        page_size: Results per page (1-100).
        sort_field: One of createdAt, updatedAt, name, documentDate.
        sort_order: asc or desc.
    """
    total, docs = await _list_documents({
        "pageIndex": page_index,
        "pageSize": page_size,
        "sortField": sort_field,
        "sortOrder": sort_order,
    })
    if not docs:
        return "No documents on this page." if page_index else "No documents in this organization."
    header = f"Total: {total} | Page {page_index + 1}:\n\n"
    return _join_limited(header, [_format_doc_brief(d) for d in docs])


async def _get_document(document_id: str) -> dict:
    org_id = await resolve_org_id()
    data = await _api("GET", f"/organizations/{org_id}/documents/{_id(document_id, 'document')}")
    doc = data.get("document")
    if not isinstance(doc, dict):
        raise ToolError("Unexpected Papra response: missing 'document'")
    return doc


@mcp.tool(annotations=READ)
async def get_document(document_id: str) -> str:
    """Get metadata and a short content preview for one document.

    Use get_document_content to read the full extracted text.

    Args:
        document_id: The Papra document ID.
    """
    d = await _get_document(document_id)
    lines = [
        f"Document ID: {d.get('id', document_id)}",
        f"Name: {d.get('name', 'N/A')}",
        f"Original name: {d.get('originalName', 'N/A')}",
        f"Type: {d.get('mimeType', 'N/A')}",
        f"Size: {_doc_size(d)} bytes",
        f"Created: {d.get('createdAt', 'N/A')}",
        f"Updated: {d.get('updatedAt', 'N/A')}",
    ]
    if d.get("documentDate"):
        lines.append(f"Document date: {d['documentDate']}")
    if d.get("notes"):
        lines.append(f"Notes: {d['notes']}")
    tags = d.get("tags") or []
    if tags:
        lines.append("Tags: " + ", ".join(f"{t.get('name', '?')} [{t.get('id', '?')}]" for t in tags))
    content = d.get("content") or ""
    if content:
        lines.append(f"Content length: {len(content)} chars")
        lines.append(f"\nContent preview:\n{_truncate(content, 1000)}")
    return "\n".join(lines)


@mcp.tool(annotations=READ)
async def get_document_content(
    document_id: str,
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=20000)] = 4000,
) -> str:
    """Read a document's extracted (OCR) text, in chunks.

    Args:
        document_id: The Papra document ID.
        offset: Character offset to start from (default 0).
        limit: Maximum characters to return (default 4000, max 20000).
    """
    content = (await _get_document(document_id)).get("content") or ""
    if not content:
        return "This document has no extracted text."
    chunk = content[offset:offset + limit]
    end = offset + len(chunk)
    footer = (
        f"\n\n[chars {offset}-{end} of {len(content)}; call again with offset={end} for more]"
        if end < len(content)
        else f"\n\n[chars {offset}-{end} of {len(content)}; end of content]"
    )
    return chunk + footer


@mcp.tool(annotations=READ)
async def download_document(document_id: str) -> dict:
    """Download a document's original file, base64-encoded.

    Files larger than the server's MAX_FILE_BYTES limit are refused. Prefer
    get_document_content when only the text is needed.

    Args:
        document_id: The Papra document ID.
    """
    org_id = await resolve_org_id()
    path = f"/organizations/{org_id}/documents/{_id(document_id, 'document')}/file"
    try:
        async with get_client().stream("GET", path) as r:
            if r.status_code >= 400:
                await r.aread()
                raise ToolError(f"Papra returned HTTP {r.status_code}: {_papra_error(r)}")
            declared = r.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_FILE_BYTES:
                raise ToolError(f"File is {declared} bytes; limit is {MAX_FILE_BYTES}")
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) > MAX_FILE_BYTES:
                    raise ToolError(f"File exceeds the {MAX_FILE_BYTES}-byte limit")
            content_type = r.headers.get("content-type", "application/octet-stream")
    except httpx.HTTPError as e:
        raise ToolError(f"Papra unreachable: {type(e).__name__}") from e

    return {
        "document_id": document_id,
        "content_type": content_type,
        "size_bytes": len(buf),
        "base64_content": base64.b64encode(bytes(buf)).decode("ascii"),
    }


@mcp.tool(annotations=READ)
async def list_tags() -> str:
    """List all tags in the organization with IDs and colors."""
    org_id = await resolve_org_id()
    tags = (await _api("GET", f"/organizations/{org_id}/tags")).get("tags") or []
    if not tags:
        return "No tags defined."
    lines = [f"[{t.get('id', '?')}] {t.get('name', '?')} (color: {t.get('color', '-')})" for t in tags]
    return _join_limited(f"Tags ({len(tags)}):\n\n", lines)


@mcp.tool(annotations=READ)
async def list_organizations() -> str:
    """List all organizations accessible with the configured API key."""
    orgs = (await _api("GET", "/organizations")).get("organizations") or []
    lines = [f"[{o.get('id', '?')}] {o.get('name', '?')}" for o in orgs]
    return _truncate(f"Organizations ({len(orgs)}):\n" + "\n".join(lines))


@mcp.tool(annotations=READ)
async def get_statistics() -> str:
    """Document counts and storage sizes for the organization (active and in trash)."""
    org_id = await resolve_org_id()
    s = (await _api("GET", f"/organizations/{org_id}/documents/statistics")).get("organizationStats") or {}
    return (
        f"Documents: {s.get('documentsCount', '?')} ({s.get('documentsSize', '?')} bytes)\n"
        f"In trash: {s.get('deletedDocumentsCount', '?')} ({s.get('deletedDocumentsSize', '?')} bytes)\n"
        f"Total: {s.get('totalDocumentsCount', '?')} ({s.get('totalDocumentsSize', '?')} bytes)"
    )


@mcp.tool(annotations=READ)
async def get_document_activity(
    document_id: str,
    page_index: PageIndex = 0,
    page_size: PageSize = 50,
) -> str:
    """History of a document: created, updated, tagged, untagged, etc., newest first.

    Args:
        document_id: The Papra document ID.
        page_index: Zero-based page index.
        page_size: Entries per page (1-100).
    """
    org_id = await resolve_org_id()
    data = await _api(
        "GET",
        f"/organizations/{org_id}/documents/{_id(document_id, 'document')}/activity",
        params={"pageIndex": page_index, "pageSize": page_size},
    )
    activities = data.get("activities") or []
    if not activities:
        return "No activity recorded." if not page_index else "No activity on this page."
    lines = []
    for a in activities:
        line = f"{str(a.get('createdAt') or '?')[:19]} {a.get('event', '?')}"
        user = a.get("user") or {}
        if user.get("name") or user.get("id"):
            line += f" by {user.get('name') or user.get('id')}"
        tag = a.get("tag") or {}
        if tag.get("name"):
            line += f" | tag: {tag['name']}"
        if a.get("eventData"):
            line += f" | {a['eventData']}"
        lines.append(line)
    return _join_limited(f"Activity for {document_id}, page {page_index + 1}:\n\n", lines)


@mcp.tool(annotations=READ)
async def list_custom_properties() -> str:
    """List the organization's custom property definitions.

    Shows each property's ID, key, type and (for select types) option IDs,
    which set_document_custom_property needs. Properties are defined in the
    Papra UI. Search can filter on them by key, e.g. a select property
    'status': status:todo, or has:status / -has:status
    """
    org_id = await resolve_org_id()
    defs = (await _api("GET", f"/organizations/{org_id}/custom-properties")).get("propertyDefinitions") or []
    if not defs:
        return "No custom properties defined."
    entries = []
    for d in defs:
        entry = f"[{d.get('id', '?')}] {d.get('name', '?')} (key: {d.get('key', '?')}, type: {d.get('type', '?')})"
        if d.get("description"):
            entry += f"\n  {d['description']}"
        options = d.get("options") or []
        if options:
            entry += "\n  Options: " + ", ".join(f"{o.get('name', '?')} [{o.get('id', '?')}]" for o in options)
        entries.append(entry)
    return _join_limited(f"Custom properties ({len(defs)}):\n\n", entries)


def _format_property_value(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or value.get("optionId") or value.get("id") or value)
    if isinstance(value, list):
        return ", ".join(_format_property_value(v) for v in value) or "-"
    return "-" if value is None else str(value)


@mcp.tool(annotations=READ)
async def get_document_custom_properties(document_id: str) -> str:
    """Custom property values set on one document.

    Args:
        document_id: The Papra document ID.
    """
    org_id = await resolve_org_id()
    props = (await _api(
        "GET",
        f"/organizations/{org_id}/documents/{_id(document_id, 'document')}/custom-properties",
    )).get("customProperties") or []
    if not props:
        return "No custom property values on this document."
    lines = [
        f"{p.get('name', '?')} [{p.get('propertyDefinitionId', '?')}] ({p.get('type', '?')}): "
        f"{_format_property_value(p.get('value'))}"
        for p in props
    ]
    return _truncate(f"Custom properties of {document_id}:\n" + "\n".join(lines))


# ---------------------------------------------------------------------------
# MCP tools — WRITE (disabled when PAPRA_MCP_READ_ONLY=true)
# ---------------------------------------------------------------------------
@write_tool()
async def upload_document(
    file_base64: str,
    filename: Annotated[str, Field(min_length=1, max_length=255)],
    ocr_languages: Optional[str] = None,
) -> str:
    """Upload a new document to Papra.

    Args:
        file_base64: Base64-encoded file content (size limited by the server).
        filename: Desired filename (e.g. 'invoice.pdf').
        ocr_languages: Comma-separated OCR languages (e.g. 'eng,pol').
    """
    if len(file_base64) > (MAX_FILE_BYTES * 4) // 3 + 4:
        raise ToolError(f"File exceeds the {MAX_FILE_BYTES}-byte limit")
    try:
        raw = base64.b64decode(file_base64, validate=True)
    except (binascii.Error, ValueError):
        raise ToolError("file_base64 is not valid base64")
    if not raw:
        raise ToolError("File is empty")

    safe_name = os.path.basename(filename.replace("\\", "/")).replace("\r", "").replace("\n", "").strip()
    safe_name = safe_name or "upload.bin"

    org_id = await resolve_org_id()
    data = {"ocrLanguages": ocr_languages} if ocr_languages else {}
    result = await _api(
        "POST",
        f"/organizations/{org_id}/documents",
        files={"file": (safe_name, raw)},
        data=data,
    )
    doc = result.get("document") or {}
    return f"Uploaded. ID: {doc.get('id', '?')} | Name: {doc.get('name', safe_name)}"


async def _patch_document(document_id: str, body: dict) -> dict:
    org_id = await resolve_org_id()
    result = await _api(
        "PATCH",
        f"/organizations/{org_id}/documents/{_id(document_id, 'document')}",
        json=body,
    )
    return result.get("document") or {}


@write_tool(idempotent=True)
async def update_document(
    document_id: str,
    name: Optional[Annotated[str, Field(min_length=1, max_length=255)]] = None,
    notes: Optional[Annotated[str, Field(max_length=2048)]] = None,
    document_date: Optional[str] = None,
) -> str:
    """Update a document's metadata: name, notes and/or document date.

    Never touches the document's file or extracted text (see
    replace_document_content for that). 'notes' replaces existing notes:
    read them with get_document first if you want to append.

    Args:
        document_id: The document ID to update.
        name: New name (optional).
        notes: Free-text notes, e.g. a short summary (optional; max 2048 chars;
            empty string clears them; requires Papra 26.5.0+).
        document_date: Date the document refers to, e.g. an invoice or letter
            date, as YYYY-MM-DD (optional; empty string clears it).
    """
    body: dict[str, Any] = {}
    if name is not None:
        body["name"] = name
    if notes is not None:
        body["notes"] = notes
    if document_date is not None:
        if document_date == "":
            body["documentDate"] = None
        elif _DATE_RE.fullmatch(document_date):
            body["documentDate"] = document_date
        else:
            raise ToolError("document_date must be YYYY-MM-DD (or empty to clear)")
    if not body:
        raise ToolError("Nothing to update. Provide 'name', 'notes' and/or 'document_date'.")
    doc = await _patch_document(document_id, body)
    return f"Updated {', '.join(body)}. ID: {doc.get('id', document_id)} | Name: {doc.get('name', '?')}"


@write_tool(destructive=True, idempotent=True)
async def replace_document_content(
    document_id: str,
    content: Annotated[str, Field(min_length=1)],
) -> str:
    """REPLACE a document's entire extracted (OCR) text, which search runs on.

    Destructive: the current text is overwritten and cannot be restored except
    by reprocess_document (re-running OCR). Only use this to fix bad OCR output
    with a full corrected text. To add a summary, use update_document's
    'notes' instead.

    Args:
        document_id: The document ID.
        content: The complete new text (not a fragment or a diff).
    """
    doc = await _patch_document(document_id, {"content": content})
    return f"Content replaced ({len(content)} chars). ID: {doc.get('id', document_id)}"


@write_tool(destructive=True)
async def reprocess_document(document_id: str) -> str:
    """Re-run text extraction (OCR) on a document's original file.

    Use it when the extracted text is empty or garbled. The new text replaces
    the current text, including manual edits, once the background job finishes.
    Papra rate-limits this and the instance may have it disabled.

    Args:
        document_id: The document ID.
    """
    org_id = await resolve_org_id()
    await _api(
        "POST",
        f"/organizations/{org_id}/documents/{_id(document_id, 'document')}/reprocess",
        expect_json=False,
    )
    return f"Reprocessing scheduled for document {document_id}; check get_document_content later."


@write_tool()
async def create_tag(
    name: Annotated[str, Field(min_length=1, max_length=64)],
    color: str = "#6B7280",
    description: Optional[str] = None,
) -> str:
    """Create a new tag.

    Args:
        name: Tag name.
        color: Hex color like #6B7280 (default gray).
        description: Optional description.
    """
    if not _COLOR_RE.fullmatch(color):
        raise ToolError("color must be a hex value like #6B7280")
    org_id = await resolve_org_id()
    # Papra validates tag creation as a JSON body (multipart -> HTTP 415).
    body = {"name": name, "color": color.upper()}
    if description:
        body["description"] = description
    tag = (await _api("POST", f"/organizations/{org_id}/tags", json=body)).get("tag") or {}
    return f"Tag created. ID: {tag.get('id', '?')} | Name: {tag.get('name', name)}"


@write_tool(idempotent=True)
async def update_tag(
    tag_id: str,
    name: Optional[Annotated[str, Field(min_length=1, max_length=64)]] = None,
    color: Optional[str] = None,
    description: Optional[Annotated[str, Field(max_length=256)]] = None,
) -> str:
    """Rename a tag, or change its color or description.

    Args:
        tag_id: The tag ID (see list_tags).
        name: New name (optional).
        color: New hex color like #6B7280 (optional).
        description: New description (optional; empty string clears it).
    """
    body: dict[str, Any] = {}
    if name is not None:
        body["name"] = name
    if color is not None:
        if not _COLOR_RE.fullmatch(color):
            raise ToolError("color must be a hex value like #6B7280")
        body["color"] = color.upper()
    if description is not None:
        body["description"] = description
    if not body:
        raise ToolError("Nothing to update. Provide 'name', 'color' and/or 'description'.")
    org_id = await resolve_org_id()
    result = await _api("PUT", f"/organizations/{org_id}/tags/{_id(tag_id, 'tag')}", json=body)
    tag = result.get("tag") or {}
    return f"Tag updated. ID: {tag.get('id', tag_id)} | Name: {tag.get('name', '?')} | Color: {tag.get('color', '?')}"


@write_tool(destructive=True, idempotent=True)
async def delete_tag(tag_id: str) -> str:
    """Delete a tag from the organization. It is removed from every document.

    Args:
        tag_id: The tag ID (see list_tags).
    """
    org_id = await resolve_org_id()
    await _api("DELETE", f"/organizations/{org_id}/tags/{_id(tag_id, 'tag')}", expect_json=False)
    return f"Tag {tag_id} deleted."


@write_tool(destructive=True, idempotent=True)
async def batch_tag_documents(
    add_tag_ids: Optional[Annotated[list[str], Field(max_length=50)]] = None,
    remove_tag_ids: Optional[Annotated[list[str], Field(max_length=50)]] = None,
    document_ids: Optional[Annotated[list[str], Field(min_length=1, max_length=1000)]] = None,
    query: Optional[Annotated[str, Field(min_length=1, max_length=500)]] = None,
) -> str:
    """Add and/or remove tags on many documents in one call.

    Target documents either by explicit IDs or by a search query (same syntax
    as search_documents; run search_documents first to see how many match).
    Give exactly one of document_ids or query.

    Args:
        add_tag_ids: Tag IDs to add (up to 50).
        remove_tag_ids: Tag IDs to remove (up to 50; must not overlap add_tag_ids).
        document_ids: Up to 1000 document IDs.
        query: Search query selecting every matching document.
    """
    if (document_ids is None) == (query is None):
        raise ToolError("Give exactly one of 'document_ids' or 'query'.")
    if not add_tag_ids and not remove_tag_ids:
        raise ToolError("Give at least one tag ID in 'add_tag_ids' or 'remove_tag_ids'.")
    add = [_id(t, "tag") for t in add_tag_ids or []]
    remove = [_id(t, "tag") for t in remove_tag_ids or []]
    if set(add) & set(remove):
        raise ToolError("'add_tag_ids' and 'remove_tag_ids' must not overlap.")
    target = (
        {"documentIds": [_id(d, "document") for d in document_ids]}
        if document_ids is not None
        else {"query": query}
    )
    org_id = await resolve_org_id()
    await _api(
        "POST",
        f"/organizations/{org_id}/documents/batch/tags",
        json={"filter": target, "addTagIds": add, "removeTagIds": remove},
        expect_json=False,
    )
    scope = f"{len(document_ids)} document(s)" if document_ids is not None else f"documents matching {query!r}"
    return f"Batch tagging applied to {scope}: +{len(add)} tag(s), -{len(remove)} tag(s)."


@write_tool(idempotent=True)
async def set_document_custom_property(
    document_id: str,
    property_id: str,
    value: Union[bool, int, float, str, list[str]],
) -> str:
    """Set a custom property value on a document (overwrites the current value).

    Call list_custom_properties first for property IDs, types and option IDs.
    The value's form depends on the property type:
      text: string | number: number | date: "YYYY-MM-DD" | boolean: true/false
      select: one option ID | multi_select: list of option IDs
      user_relation: list of user IDs | document_relation: list of document IDs

    Args:
        document_id: The document ID.
        property_id: The custom property definition ID (cpd_...).
        value: The new value, shaped as above.
    """
    org_id = await resolve_org_id()
    await _api(
        "PUT",
        f"/organizations/{org_id}/documents/{_id(document_id, 'document')}"
        f"/custom-properties/{_id(property_id, 'custom property')}",
        json={"value": value},
        expect_json=False,
    )
    return f"Custom property {property_id} set on document {document_id}."


@write_tool(destructive=True, idempotent=True)
async def clear_document_custom_property(document_id: str, property_id: str) -> str:
    """Remove a custom property value from a document.

    Args:
        document_id: The document ID.
        property_id: The custom property definition ID (cpd_...).
    """
    org_id = await resolve_org_id()
    await _api(
        "DELETE",
        f"/organizations/{org_id}/documents/{_id(document_id, 'document')}"
        f"/custom-properties/{_id(property_id, 'custom property')}",
        expect_json=False,
    )
    return f"Custom property {property_id} cleared on document {document_id}."


@write_tool(idempotent=True)
async def add_tag_to_document(document_id: str, tag_id: str) -> str:
    """Associate a tag with a document.

    Args:
        document_id: The document ID.
        tag_id: The tag ID to associate (see list_tags).
    """
    org_id = await resolve_org_id()
    await _api(
        "POST",
        f"/organizations/{org_id}/documents/{_id(document_id, 'document')}/tags",
        json={"tagId": _id(tag_id, "tag")},
        expect_json=False,
    )
    return f"Tag {tag_id} added to document {document_id}."


@write_tool(destructive=True, idempotent=True)
async def remove_tag_from_document(document_id: str, tag_id: str) -> str:
    """Remove a tag from a document.

    Args:
        document_id: The document ID.
        tag_id: The tag ID to remove.
    """
    org_id = await resolve_org_id()
    await _api(
        "DELETE",
        f"/organizations/{org_id}/documents/{_id(document_id, 'document')}/tags/{_id(tag_id, 'tag')}",
        expect_json=False,
    )
    return f"Tag {tag_id} removed from document {document_id}."


@write_tool(destructive=True, idempotent=True)
async def delete_document(document_id: str) -> str:
    """Move a document to the trash.

    Args:
        document_id: The document ID.
    """
    org_id = await resolve_org_id()
    await _api(
        "DELETE",
        f"/organizations/{org_id}/documents/{_id(document_id, 'document')}",
        expect_json=False,
    )
    return f"Document {document_id} moved to trash."


# ---------------------------------------------------------------------------
# Health check (liveness only; unauthenticated, reveals nothing sensitive)
# ---------------------------------------------------------------------------
@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "papra-mcp", "version": __version__})


# ---------------------------------------------------------------------------
# Inbound bearer authentication (everything except /health)
# ---------------------------------------------------------------------------
class BearerAuthMiddleware:
    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/health":
            supplied = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(supplied, self.expected):
                response = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def main() -> None:
    missing = [n for n, v in (("PAPRA_API_TOKEN", PAPRA_API_TOKEN), ("MCP_AUTH_TOKEN", MCP_AUTH_TOKEN)) if not v]
    if missing:
        sys.exit(f"Missing required environment variable(s): {', '.join(missing)}")
    if PAPRA_ORG_ID and not _ID_RE.fullmatch(PAPRA_ORG_ID):
        sys.exit("PAPRA_ORG_ID has an invalid format")
    if len(MCP_AUTH_TOKEN) < 24:
        log.warning("MCP_AUTH_TOKEN is short; use at least 32 random characters (openssl rand -hex 32)")

    log.info("Papra MCP Server v%s", __version__)
    log.info("Listen: %s:%s  (MCP endpoint: /mcp)", MCP_HOST, MCP_PORT)
    log.info("Papra API: %s", PAPRA_URL)
    log.info("Org ID: %s", PAPRA_ORG_ID or "(auto-discover)")
    log.info("Mode: %s", "read-only" if READ_ONLY else "read-write")

    app = BearerAuthMiddleware(mcp.streamable_http_app(), MCP_AUTH_TOKEN)
    uvicorn.run(app, host=MCP_HOST, port=MCP_PORT, log_level="info", proxy_headers=True)


if __name__ == "__main__":
    main()

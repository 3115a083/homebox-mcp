"""Accept ChatGPT file parameters without exposing arbitrary URL or path access."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import os
import re
import warnings
from urllib.parse import urlsplit

import httpx
from fastmcp.exceptions import ToolError
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from ferret_mcp_transport import FerretMCP

MAX_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 40_000_000
# Intentionally exact: do not allow arbitrary Azure blob hosts or URL redirects.
FILE_HOSTS = frozenset({"files.oaiusercontent.com"})
DNS_NAME = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def configured_file_hosts() -> frozenset[str]:
    """Only trusted, exact public download hostnames set by the NAS operator."""
    extra = {h.strip().lower() for h in
             os.environ.get("FERRET_CHATGPT_FILE_HOSTS", "").split(",") if h.strip()}
    for host in extra:
        if (not DNS_NAME.fullmatch(host) or
                host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))):
            raise ValueError("FERRET_CHATGPT_FILE_HOSTS requires exact public DNS hostnames")
    return FILE_HOSTS | extra

FORMATS = {"JPEG": ("jpg", "image/jpeg"), "PNG": ("png", "image/png"),
           "WEBP": ("webp", "image/webp")}
SAFE_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}\Z")


class ChatGPTFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    download_url: str = Field(max_length=8192, repr=False)
    file_id: str = Field(min_length=1, max_length=256)
    # Optional fields are strings when supplied, as required by fileParams.
    mime_type: str = Field(default="", max_length=128)
    file_name: str = Field(default="", max_length=255)


def validate_url(url: str, allowed_hosts: frozenset[str] = FILE_HOSTS) -> None:
    # Never echo the full URL, credentials, query, path, or malformed input.
    def reject(reason: str) -> None:
        raise ToolError("Unsupported ChatGPT file download URL: " + reason)

    if any(ord(c) < 33 or ord(c) == 127 for c in url) or "\\" in url:
        reject("invalid URL characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        reject("malformed URL")
    if parts.scheme != "https":
        reject("HTTPS required")
    if parts.username is not None or parts.password is not None:
        reject("embedded credentials refused")
    if port not in (None, 443):
        reject("nonstandard HTTPS port refused")
    if parts.fragment or not parts.path:
        reject("fragment or missing path")
    host = parts.hostname or ""
    if not DNS_NAME.fullmatch(host):
        reject("invalid DNS hostname")
    if host not in allowed_hosts:
        reject("hostname not allowed (" + host + ")")
    # Ensure httpx will use the same validated origin.
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL:
        reject("malformed HTTP URL")
    if target.scheme != "https" or target.host != host or target.port not in (None, 443):
        reject("URL parser mismatch")


async def download_image(file: ChatGPTFile, *, transport=None,
                         allowed_hosts: frozenset[str] = FILE_HOSTS) -> bytes:
    validate_url(file.download_url, allowed_hosts)
    try:
        async with asyncio.timeout(60):
            async with httpx.AsyncClient(
                transport=transport, follow_redirects=False, trust_env=False,
                timeout=httpx.Timeout(20.0, connect=10.0),
                headers={"Accept-Encoding": "identity"},
            ) as client:
                async with client.stream("GET", file.download_url) as response:
                    if response.status_code != 200:
                        raise ToolError(f"ChatGPT file download failed (HTTP {response.status_code}); select the file again.")
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise ToolError("Unexpected encoded file response.")
                    length = response.headers.get("content-length")
                    if length is not None and (not length.isdecimal() or int(length) > MAX_BYTES):
                        raise ToolError("Photo exceeds the 16 MiB upload limit.")
                    raw = bytearray()
                    async for chunk in response.aiter_raw():
                        if len(raw) + len(chunk) > MAX_BYTES:
                            raise ToolError("Photo exceeds the 16 MiB upload limit.")
                        raw.extend(chunk)
                    return bytes(raw)
    except (httpx.HTTPError, TimeoutError):
        # Signed download URLs are credentials. Never include them in errors.
        raise ToolError("ChatGPT file download failed or timed out.") from None


def inspect_image(raw: bytes, mime_type: str = "") -> str:
    if not raw or len(raw) > MAX_BYTES:
        raise ToolError("Photo is empty or exceeds 16 MiB.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as image:
                if image.format not in FORMATS or image.width * image.height > MAX_PIXELS:
                    raise ValueError()
                ext, mime = FORMATS[image.format]
                if mime_type and mime_type.lower() not in (mime, "application/octet-stream"):
                    raise ValueError()
                if getattr(image, "n_frames", 1) != 1:
                    raise ValueError()
                image.verify()
            # Verify also decodes the original: detect truncated JPEG/WebP.
            with Image.open(io.BytesIO(raw)) as image:
                image.load()
        return ext
    except Exception:
        raise ToolError("Use a valid single-frame JPEG, PNG or WebP (max 40 megapixels).") from None


def attach_original(url: str, token: str, item_id: str, raw: bytes, ext: str) -> dict:
    filename = "chatgpt-" + hashlib.sha256(raw).hexdigest() + "." + ext

    def find_photo(backend):
        item = backend.call("get_item", {"id": item_id})
        if item.get("id") != item_id:
            raise ValueError("Unexpected item")
        matches = [a for a in item.get("attachments", [])
                   if a.get("filename") == filename and a.get("kind") == "photo"
                   and a.get("id")]
        if len(matches) > 1:
            raise ToolError("Multiple matching Ferret attachments; check the item.")
        return matches[0] if matches else None

    def result(match, already_attached):
        return {"itemId": item_id, "attachmentId": match["id"],
                "filename": filename, "bytes": len(raw),
                "alreadyAttached": already_attached}

    attempted_write = False
    try:
        with FerretMCP(url, token) as backend:
            existing = find_photo(backend)
            if existing:
                return result(existing, True)
            attempted_write = True
            uploaded = backend.call("add_photo", {
                "itemId": item_id, "kind": "photo", "filename": filename,
                "data": base64.b64encode(raw).decode("ascii"),
            })
            match = find_photo(backend)
            if not match or match["id"] != uploaded.get("attachment"):
                raise ValueError("Upload not confirmed")
            return result(match, False)
    except Exception:
        if attempted_write:
            # The write may have committed even if the HTTP response was lost.
            # Reconcile by content hash in a fresh session; never replay a write
            # automatically after an ambiguous failure.
            try:
                with FerretMCP(url, token) as backend:
                    match = find_photo(backend)
                    if match:
                        return result(match, True)
            except Exception:
                pass
            raise ToolError("Ferret upload outcome unknown; check the item before retrying.") from None
        raise ToolError("Ferret photo pre-check failed; no upload was started.") from None

def register_chatgpt_photo_tool(server, url: str, token: str) -> str:
    """Register only when the existing Ferret add_photo permission is enabled."""
    lock = asyncio.Lock()
    allowed_hosts = configured_file_hosts()

    @server.tool(
        name="ferret_add_photo_file",
        description=(
            "Attach a user-uploaded ChatGPT image file to an existing Ferret item. "
            "Use the exact item ID from search_inventory. Pass the original file as "
            "a file parameter, never type base64 or a filesystem path. "
            "JPEG, PNG or WebP, max 16 MiB. Preserves original bytes and checks "
            "attachment metadata on the target item. Existing photos are retained."
        ),
        meta={"openai/fileParams": ["file"]},
        annotations={"readOnlyHint": False, "destructiveHint": False,
                     "idempotentHint": True, "openWorldHint": True},
    )
    async def add_photo_file(itemId: str, file: ChatGPTFile) -> dict:
        if not SAFE_ID.fullmatch(itemId):
            raise ToolError("Use the exact Ferret item ID.")
        async with lock:
            raw = await download_image(file, allowed_hosts=allowed_hosts)
            ext = await asyncio.to_thread(inspect_image, raw, file.mime_type)
            return await asyncio.to_thread(attach_original, url, token, itemId, raw, ext)

    return "ferret_add_photo_file"

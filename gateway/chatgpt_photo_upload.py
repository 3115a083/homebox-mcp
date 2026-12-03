"""Accept ChatGPT file parameters without exposing arbitrary URL or path access."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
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


def validate_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.hostname not in FILE_HOSTS
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 443) or not parts.path
                or parts.fragment or any(ord(c) < 33 or ord(c) == 127 for c in url)
                or "\\" in url):
            raise ValueError()
    except ValueError:
        raise ToolError("Unsupported ChatGPT file download URL; select the file again.") from None


async def download_image(file: ChatGPTFile, *, transport=None) -> bytes:
    validate_url(file.download_url)
    try:
        async with asyncio.timeout(60):
            async with httpx.AsyncClient(
                transport=transport, follow_redirects=False, trust_env=False,
                timeout=httpx.Timeout(20.0, connect=10.0),
                headers={"Accept-Encoding": "identity"},
            ) as client:
                async with client.stream("GET", file.download_url) as response:
                    if response.status_code != 200:
                        raise ToolError("ChatGPT file download failed; select the file again.")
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
    try:
        with FerretMCP(url, token) as backend:
            # Check target first. Deterministic filenames make retries safe.
            item = backend.call("get_item", {"id": item_id})
            if item.get("id") != item_id:
                raise ValueError("Unexpected item")
            existing = next((a for a in item.get("attachments", [])
                             if a.get("filename") == filename and a.get("kind") == "photo"
                             and a.get("id")), None)
            if existing:
                return {"itemId": item_id, "attachmentId": existing["id"],
                        "filename": filename, "bytes": len(raw), "alreadyAttached": True}
            uploaded = backend.call("add_photo", {
                "itemId": item_id, "kind": "photo", "filename": filename,
                "data": base64.b64encode(raw).decode("ascii"),
            })
            attachment_id = uploaded.get("attachment")
            item = backend.call("get_item", {"id": item_id})
            if item.get("id") != item_id:
                raise ValueError("Unexpected item")
            match = next((a for a in item.get("attachments", [])
                          if a.get("id") == attachment_id and a.get("kind") == "photo"
                          and a.get("filename") == filename), None)
            if not attachment_id or not match:
                raise ToolError("Ferret did not confirm the attachment; check the item before retrying.")
            return {"itemId": item_id, "attachmentId": attachment_id,
                    "filename": filename, "bytes": len(raw), "alreadyAttached": False}
    except ToolError:
        raise
    except Exception:
        raise ToolError("Ferret photo upload or verification failed; check the item before retrying.") from None


def register_chatgpt_photo_tool(server, url: str, token: str) -> str:
    """Register only when the existing Ferret add_photo permission is enabled."""
    lock = asyncio.Lock()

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
            raw = await download_image(file)
            ext = await asyncio.to_thread(inspect_image, raw, file.mime_type)
            return await asyncio.to_thread(attach_original, url, token, itemId, raw, ext)

    return "ferret_add_photo_file"

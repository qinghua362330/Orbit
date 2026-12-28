"""Inline attachments, opaque Claude files and provider-side PDF references.

This module validates inline bytes but never opens paths, fetches URLs or resolves
file IDs. Only the provider can authorize a file against the CLI's account. The
local MCP bridge always requires actual inline bytes for an image result.
"""

import base64
import binascii
import codecs
import io
import json
import re
import struct

MAX_IMAGE_BASE64 = 10_000_000
MAX_TOTAL_BYTES = 24 * 1024 * 1024
MAX_WIRE_BYTES = 32 * 1024 * 1024
MAX_ATTACHMENTS = 100
MAX_PNG_PIXELS = 100_000_000
_CHUNK = 64 * 1024
_IMAGES = ("image/jpeg", "image/png", "image/gif", "image/webp")
_PDF = "application/pdf"
_TEXT = "text/plain"
_MIMES = (*_IMAGES, _PDF, _TEXT)
_SUFFIXES = {
    "pdf": _PDF,
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "txt": _TEXT,
    "md": _TEXT,
    "csv": _TEXT,
    "tsv": _TEXT,
}
_INLINE = "Supply inline data, a Claude file_id or a public HTTPS PDF reference"
_TOOL_INLINE = "Tool results support only text and inline images"
_PDF_REFERENCE = (
    "Expected a public HTTPS .pdf URL without credentials, query or fragment"
)


def _check(ok, message="Invalid attachment"):
    if not ok:
        raise ValueError(message)


def _mime(value):
    _check(isinstance(value, str) and len(value) <= 64, "Missing media type")
    value = value.lower()
    value = "image/jpeg" if value == "image/jpg" else value
    _check(value in _MIMES, "Unsupported attachment media type")
    return value


def _uri(value):
    _check(isinstance(value, str) and value[:5].lower() == "data:", _INLINE)
    comma = value.find(",", 5, 128)
    _check(comma > 5, "Invalid base64 data URI")
    header = value[5:comma].lower().split(";")
    mime = _mime(header[0])
    _check(
        header[1:] == ["base64"]
        or (mime == _TEXT and header[1:] == ["charset=utf-8", "base64"]),
        "Expected a base64 data URI",
    )
    if mime in _IMAGES:
        # Reject before making a second copy of a potentially 32 MiB data URI.
        _check(len(value) - comma - 1 <= MAX_IMAGE_BASE64, "Base64 image too large")
    return mime, value[comma + 1 :]


def _bytes(data):
    return len(data) // 4 * 3 - data.endswith("=") - data.endswith("==")


def _chunks(data):
    """Bound memory even for a batch of large PDFs. Reject noncanonical padding."""
    _check(isinstance(data, str) and data and len(data) % 4 == 0, "Invalid base64")
    _check(_bytes(data) <= MAX_TOTAL_BYTES, "Attachment too large")
    try:
        for offset in range(0, len(data), _CHUNK):
            part = data[offset : offset + _CHUNK]
            if offset + _CHUNK < len(data):
                _check("=" not in part, "Invalid base64 padding")
            elif "=" in part:
                _check("=" not in part[:-4], "Invalid base64 padding")
                last = base64.b64decode(part[-4:], validate=True)
                _check(
                    base64.b64encode(last).decode() == part[-4:],
                    "Invalid base64 padding",
                )
            yield base64.b64decode(part, validate=True)
    except (binascii.Error, UnicodeError):
        raise ValueError("Invalid base64") from None


def _png_header(header):
    width, height, depth, color, compression, filtering, interlace = struct.unpack(
        ">IIBBBBB", header
    )
    # Guard even narrow, tall screenshots against extreme row allocation.
    _check(
        0 < width <= 1_000_000
        and 0 < height <= 1_000_000
        and width * height <= MAX_PNG_PIXELS,
        "Invalid or excessive PNG dimensions",
    )
    depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
    _check(
        depth in depths.get(color, ())
        and compression == filtering == 0
        and interlace in (0, 1),
        "Invalid PNG header",
    )
    return color, depth


def _validate_png(data):
    """Check PNG framing, critical chunk order and CRC without inflating IDAT."""
    # Base64 read boundaries need not line up with PNG blocks. Never buffer a
    # whole chunk based on its untrusted length, even for ancillary metadata.
    source = _chunks(data)
    pending = memoryview(b"")

    def take(n):
        nonlocal pending
        while n:
            if not pending:
                pending = memoryview(next(source, b""))
                _check(pending, "Truncated PNG")
            piece = pending[:n]
            pending = pending[len(piece) :]
            n -= len(piece)
            yield piece

    def fixed(n):
        return b"".join(take(n))

    _check(fixed(8) == b"\x89PNG\r\n\x1a\n", "Invalid PNG signature")
    remaining = _bytes(data) - 8
    color = depth = None
    palette = False
    idat_size = None
    previous = None
    while remaining >= 12:
        size, kind = struct.unpack(">I4s", fixed(8))
        remaining -= size + 12
        _check(remaining >= 0 and kind.isalpha(), "Invalid PNG chunk length or type")
        crc = binascii.crc32(kind)
        if kind == b"IHDR":
            _check(previous is None and size == 13, "Invalid PNG header order or size")
            header = fixed(13)
            color, depth = _png_header(header)
            crc = binascii.crc32(header, crc)
        else:
            _check(color is not None, "PNG must start with IHDR")
            if kind == b"PLTE":
                _check(
                    not palette
                    and idat_size is None
                    and color in (2, 3, 6)
                    and 0 < size <= 768
                    and size % 3 == 0
                    and (color != 3 or size // 3 <= 1 << depth),
                    "Invalid PNG palette",
                )
                palette = True
            elif kind == b"IDAT":
                _check(
                    (idat_size is None or previous == b"IDAT")
                    and (color != 3 or palette),
                    "Invalid PNG data order",
                )
                # Zero-length IDAT blocks are permitted inside a nonempty run.
                idat_size = (idat_size or 0) + size
            elif kind == b"IEND":
                _check(size == remaining == 0 and idat_size, "Invalid PNG end")
            else:
                _check(kind[:1].islower(), "Unknown critical PNG chunk")
            for piece in take(size):
                crc = binascii.crc32(piece, crc)
        _check(int.from_bytes(fixed(4)) == crc, "PNG chunk CRC mismatch")
        if kind == b"IEND":
            return
        previous = kind
    raise ValueError("Missing PNG end")


def _matches(mime, head, tail, size):
    if mime == _PDF:
        return bool(
            re.match(rb"%PDF-(?:1\.[0-7]|2\.0)[\r\n ]", head)
            and tail.rstrip().endswith(b"%%EOF")
        )
    if mime == "image/jpeg":
        return (
            size >= 12
            and head.startswith(b"\xff\xd8\xff")
            and tail.endswith(b"\xff\xd9")
        )
    if mime == "image/gif":
        return (
            size >= 20
            and head.startswith((b"GIF87a", b"GIF89a"))
            and int.from_bytes(head[6:8], "little") > 0
            and int.from_bytes(head[8:10], "little") > 0
            and tail.endswith(b";")
        )
    return (
        mime == "image/webp"
        and size >= 22
        and head.startswith(b"RIFF")
        and int.from_bytes(head[4:8], "little") == size - 8
        and head[8:12] == b"WEBP"
        and head[12:16] in (b"VP8 ", b"VP8L", b"VP8X")
        and 0 < int.from_bytes(head[16:20], "little") <= size - 20
    )


def _text_size(value):
    _check(isinstance(value, str) and "\0" not in value, "Invalid attachment text")
    try:
        return sum(
            len(value[i : i + _CHUNK].encode()) for i in range(0, len(value), _CHUNK)
        )
    except UnicodeError:
        raise ValueError("Invalid UTF-8 text") from None


def _decode_text(data):
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        with io.StringIO() as text:
            for part in _chunks(data):
                text.write(decoder.decode(part))
            text.write(decoder.decode(b"", final=True))
            return text.getvalue()
    except UnicodeError:
        raise ValueError("Expected a UTF-8 text document") from None


def _file_source(value):
    """Only pass through an opaque provider identifier, never a locator."""
    _check(
        isinstance(value, str)
        and re.fullmatch(r"file_[A-Za-z0-9][A-Za-z0-9_-]{0,122}", value),
        "Expected a Claude file_id starting with file_",
    )
    return {"type": "file", "file_id": value}


def _pdf_url(value):
    """Forward a canonical reference only. The provider resolves and reads it.

    This is a syntax guard, not DNS validation or a local fetch allowlist.
    Do not use this as authorization to download anything on a slot.
    """
    _check(isinstance(value, str) and len(value) <= 2048, _PDF_REFERENCE)
    match = re.fullmatch(
        r"https://([a-z0-9.-]{3,253})(?::443)?/([a-z0-9_~+./-]+\.pdf)",
        value,
        re.IGNORECASE | re.ASCII,
    )
    _check(match, _PDF_REFERENCE)
    host, path = match.groups()
    labels = host.lower().split(".")
    _check(
        len(labels) > 1
        and re.fullmatch(r"[a-z]{2,63}", labels[-1])
        and labels[-1] not in {
            "localhost", "local", "localdomain", "internal", "intranet", "arpa",
            "corp", "home", "lan", "private", "onion",
        }
        and all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in labels[:-1]
        )
        and all(segment not in ("", ".", "..") for segment in path.split("/")),
        _PDF_REFERENCE,
    )
    return {"type": "url", "url": value}


def _source(kind, source):
    _check(isinstance(source, dict), "Invalid attachment source")
    form = source.get("type")
    if form == "file":
        _check(set(source) == {"type", "file_id"}, "Expected only type and file_id")
        return _file_source(source["file_id"])
    if form == "content" and kind == "document":
        _check(set(source) == {"type", "content"})
        content = source["content"]
        if isinstance(content, str):
            _check(content and _text_size(content) <= MAX_TOTAL_BYTES)
        else:
            _check(isinstance(content, list) and content, "Expected document content")
            elements = []
            for part in content:
                _check(isinstance(part, dict))
                if part.get("type") == "image":
                    elements.append(normalize_block(part))
                else:
                    _check(part.get("type") == "text" and set(part) == {"type", "text"})
                    _check(part["text"] and _text_size(part["text"]) <= MAX_TOTAL_BYTES)
                    elements.append(dict(part))
            content = elements
        return {"type": form, "content": content}
    if form == "url":
        _check(set(source) == {"type", "url"}, _INLINE)
        url = source["url"]
        if kind == "document" and isinstance(url, str) and url[:5].lower() != "data:":
            return _pdf_url(url)
        mime, data = _uri(url)
        form = "base64"
    else:
        _check(form in ("base64", "text"), _INLINE)
        _check(set(source) <= {"type", "media_type", "data"}, _INLINE)
        data = source.get("data")
        _check(isinstance(data, str) and data, "Missing attachment data")
        if form == "base64" and data[:5].lower() == "data:":
            mime, data = _uri(data)
            if "media_type" in source:
                _check(
                    _mime(source["media_type"]) == mime,
                    "Conflicting attachment media types",
                )
        else:
            mime = _mime(source.get("media_type"))
    _check((kind == "image") == (mime in _IMAGES), "Mismatched attachment type")
    if mime == _TEXT:
        if form == "base64":
            data = _decode_text(data)
        _check(data and _text_size(data) <= MAX_TOTAL_BYTES, "Invalid text document")
        return {"type": "text", "media_type": mime, "data": data}
    _check(form == "base64", "Binary attachments require base64")
    if mime in _IMAGES:
        _check(len(data) <= MAX_IMAGE_BASE64, "Base64 image too large")
    if mime == "image/png":
        _validate_png(data)
        return {"type": "base64", "media_type": mime, "data": data}
    head = tail = b""
    for part in _chunks(data):
        if len(head) < 32:
            head += part[: 32 - len(head)]
        tail = (tail + part[-1024:])[-1024:]
    _check(
        _matches(mime, head, tail, _bytes(data)), "Invalid attachment file signature"
    )
    return {"type": "base64", "media_type": mime, "data": data}


def normalize_block(b):
    """Return a checked Messages image or document, without mutating the input."""
    _check(isinstance(b, dict))
    kind = b.get("type")
    _check(kind in ("image", "document"), "Expected an image or document")
    fields = {"type", "source", "cache_control"}
    if kind == "document":
        fields.update(("title", "context", "citations"))
    else:
        fields.add("transformations")
    _check(set(b) <= fields, "Unknown attachment fields")
    result = {"type": kind, "source": _source(kind, b.get("source"))}
    for key in ("title", "context"):
        if b.get(key) is not None:
            _check(_text_size(b[key]) <= MAX_TOTAL_BYTES, "Document metadata too large")
            result[key] = b[key]
    cache = b.get("cache_control")
    if cache is not None:
        _check(
            isinstance(cache, dict)
            and set(cache) <= {"type", "ttl"}
            and cache.get("type") == "ephemeral"
            and cache.get("ttl", "5m") in ("5m", "1h"),
            "Invalid cache_control",
        )
        result["cache_control"] = dict(cache)
    refs = b.get("citations")
    if refs is not None:
        _check(
            isinstance(refs, dict)
            and set(refs) <= {"enabled"}
            and isinstance(refs.get("enabled", False), bool),
            "Invalid citations",
        )
        result["citations"] = dict(refs)
    transforms = b.get("transformations")
    if transforms is not None:
        _check(
            isinstance(transforms, dict)
            and set(transforms) <= {"oversized_image"}
            and transforms.get("oversized_image", "downsize") in ("downsize", "error"),
            "Invalid image transformations",
        )
        result["transformations"] = dict(transforms)
    return result


def openai_block(b):
    """Adapt an OpenAI input. The caller then runs normalize_block."""
    _check(isinstance(b, dict))
    source = dict(b)
    cache = source.pop("cache_control", None)
    result = _openai_media(source)
    if cache is not None:
        result["cache_control"] = cache
    return result


def _openai_media(b):
    # Detail is an OpenAI rendering preference. Forward the original bytes
    # rather than downsampling locally. Claude controls image preprocessing.
    kind = b.get("type")
    _check(
        kind in ("image_url", "input_image", "file", "input_file"),
        "Unsupported media block",
    )
    if kind in ("image_url", "input_image"):
        _check(set(b) <= {"type", "image_url", "detail", "file_id"}, _INLINE)
        file_id = b.get("file_id")
        image = b.get("image_url")
        detail = b.get("detail")
        if isinstance(image, dict):
            _check(set(image) <= {"url", "detail", "file_id"}, _INLINE)
            if image.get("file_id") is not None:
                _check(file_id is None, "Supply only one image file_id")
                file_id = image["file_id"]
            _check(
                detail is None or image.get("detail", detail) == detail,
                "Conflicting image detail",
            )
            detail = image.get("detail", detail)
            image = image.get("url")
        _check(
            detail in (None, "low", "high", "auto", "original"), "Invalid image detail"
        )
        if file_id is not None:
            _check(image is None, "Supply either image_url or file_id")
            return {"type": "image", "source": _file_source(file_id)}
        mime, data = _uri(image)
        _check(mime in _IMAGES, "Expected image data")
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": mime, "data": data},
        }

    if kind == "file":
        _check(set(b) == {"type", "file"}, _INLINE)
        file = b["file"]
    else:
        _check(
            b.pop("detail", None) in (None, "auto", "low", "high"),
            "Invalid file detail",
        )
        file = b
    _check(
        isinstance(file, dict)
        and set(file) <= {"type", "filename", "file_data", "file_id", "file_url"},
        _INLINE,
    )
    data, name = file.get("file_data"), file.get("filename")
    inferred = None
    if name is not None:
        _check(
            isinstance(name, str)
            and name not in ("", ".", "..")
            and len(name) <= 1024
            and not re.search(r"[/\\:\x00-\x1f\x7f]", name),
            "Expected a filename without any path",
        )
        inferred = _SUFFIXES.get(name.rpartition(".")[2].lower())
    if file.get("file_url") is not None:
        _check(
            kind == "input_file" and data is None and file.get("file_id") is None,
            "Supply a single input_file source",
        )
        _check(not name or inferred == _PDF, "Expected a PDF filename")
        result = {"type": "document", "source": _pdf_url(file["file_url"])}
        if name:
            result["title"] = name
        return result
    if file.get("file_id") is not None:
        _check(data is None, "Supply either file_data or file_id")
        _check(kind != "file" or "type" not in file, "Unexpected nested file type")
        result = {"type": "document", "source": _file_source(file["file_id"])}
        if name:
            result["title"] = name
        return result
    _check(isinstance(data, str) and data, _INLINE)
    if data[:5].lower() == "data:":
        mime, data = _uri(data)
        _check(not inferred or inferred == mime, "Filename and MIME type disagree")
    else:
        # A bare file_data has no MIME declaration. Prefer a recognized suffix;
        # unnamed files must have a known signature (never guess plain text).
        _check(":" not in data and "\\" not in data and "." not in data, _INLINE)
        mime = inferred
        if not mime:
            try:
                prefix = base64.b64decode(data[:24], validate=True)
            except (binascii.Error, UnicodeError):
                raise ValueError("Invalid base64 file_data") from None
            for marker, value in (
                (b"%PDF-", _PDF),
                (b"\x89PNG", "image/png"),
                (b"\xff\xd8", "image/jpeg"),
                (b"GIF8", "image/gif"),
                (b"RIFF", "image/webp"),
            ):
                if prefix.startswith(marker):
                    mime = value
                    break
            _check(mime, "Supply a supported filename or a typed data URI")
    result = {
        "type": "image" if mime in _IMAGES else "document",
        "source": {"type": "base64", "media_type": mime, "data": data},
    }
    if name and result["type"] == "document":
        result["title"] = name
    return result


def _parts(blocks):
    for block in blocks:
        if block["type"] == "tool_result":
            if isinstance(block["content"], list):
                for part in block["content"]:
                    # Also reject references in historical results before
                    # importing a transcript into a new native process.
                    if part["type"] in ("image", "document"):
                        _check(
                            part["type"] == "image"
                            and part["source"]["type"] == "base64",
                            _TOOL_INLINE,
                        )
                    yield part
        else:
            yield block


def _attachment_size(source):
    # References count against both submission limits. Only the upstream
    # account knows the file's actual size or whether it is readable.
    if source["type"] == "file":
        return len(source["file_id"])
    if source["type"] == "url":
        return len(source["url"])
    return _bytes(source["data"])


def _json_size(value):
    """Compact UTF-8 JSON length. Never materialize an entire escaped document."""
    if isinstance(value, str):
        # Count the surrounding quotes once, even when the string is empty.
        return 2 + sum(
            len(json.dumps(value[i : i + _CHUNK], ensure_ascii=False).encode()) - 2
            for i in range(0, len(value), _CHUNK)
        )
    if isinstance(value, dict):
        return (
            2
            + max(0, len(value) - 1)
            + sum(_json_size(k) + 1 + _json_size(v) for k, v in value.items())
        )
    if isinstance(value, list):
        return 2 + max(0, len(value) - 1) + sum(_json_size(v) for v in value)
    return len(json.dumps(value, allow_nan=False))


def validate_batch(messages):
    """Count canonical attachments across history, including tool-result images."""
    count = total = 0
    for message in messages:
        text_document = False
        for block in _parts(message["content"]):
            if block["type"] not in ("image", "document"):
                continue
            count += 1
            total += _text_size(block.get("title", "")) + _text_size(
                block.get("context", "")
            )
            source = block["source"]
            if source["type"] in ("base64", "file", "url"):
                total += _attachment_size(source)
            elif source["type"] == "text":
                text_document = True
                total += _text_size(source["data"])
            elif isinstance(source["content"], str):
                total += _text_size(source["content"])
            else:
                for part in source["content"]:
                    if part["type"] == "image":
                        count += 1
                        total += _attachment_size(part["source"])
                    else:
                        total += _text_size(part["text"])
            _check(count <= MAX_ATTACHMENTS, "Too many attachments")
            _check(total <= MAX_TOTAL_BYTES, "Combined attachment size too large")
        if text_document:
            # A base64 TSV can grow after decoding and re-escaping tabs. Count
            # the whole normalized turn, including other files and the newline
            # used by Slot.feed, before reserving a CLI process.
            event = {"type": "user", "message": message}
            _check(
                _json_size(event) + 1 <= MAX_WIRE_BYTES,
                "Normalized attachment request exceeds 32 MiB",
            )


def mcp_content(blocks, *, normalized=False):
    """Only schema.Request passes normalized=True after image and batch checks."""
    if isinstance(blocks, str):
        return [{"type": "text", "text": blocks}]
    _check(isinstance(blocks, list) and blocks, "Expected tool content")
    result = []
    for block in blocks:
        _check(isinstance(block, dict))
        if block.get("type") == "text":
            _check(set(block) == {"type", "text"} and isinstance(block["text"], str))
            result.append(dict(block))
        else:
            _check(
                block.get("type") == "image" and set(block) == {"type", "source"},
                _TOOL_INLINE,
            )
            source = block["source"] if normalized else normalize_block(block)["source"]
            _check(source.get("type") == "base64", _TOOL_INLINE)
            result.append(
                {
                    "type": "image",
                    "mimeType": source["media_type"],
                    "data": source["data"],
                }
            )
    return result

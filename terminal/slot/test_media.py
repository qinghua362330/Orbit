"""Offline attachment checks with an optional loopback-only Claude CLI test."""

import base64
import copy
import json
import unittest
from unittest.mock import patch

import media
from media import mcp_content, normalize_block, openai_block, validate_batch


def encoded(value):
    return base64.b64encode(value).decode("ascii")


def block(mime, data):
    return {
        "type": "image" if mime.startswith("image/") else "document",
        "source": {"type": "base64", "media_type": mime, "data": data},
    }


def batch(*parts):
    return [{"role": "user", "content": list(parts)}]


def convert(part):
    return normalize_block(openai_block(part))


PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8A"
    "AQUBAScY42YAAAAASUVORK5CYII="
)
PNG_URL = "data:image/png;base64," + PNG
IMAGE = block("image/png", PNG)
GIF = "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="
WEBP = "UklGRiIAAABXRUJQVlA4IBYAAAAwAQCdASoBAAEADsD+JaQAA3AAAAAA"
# Small envelope fixtures. The gateway checks signatures, not pixels or pages.
JPEG = encoded(
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
)
PDF = encoded(b"%PDF-1.7\n1 0 obj\n<</Type /Catalog>>\nendobj\nstartxref\n9\n%%EOF\n")
PDF_URL = "data:application/pdf;base64," + PDF
DOCUMENT = block("application/pdf", PDF)
TEXT = {"type": "text", "text": "你好"}


class NativeBlocks(unittest.TestCase):
    def test_supported_binary_envelopes_and_data_uri_spellings(self):
        for mime, data in (
            ("image/png", PNG),
            ("image/jpeg", JPEG),
            ("image/gif", GIF),
            ("image/webp", WEBP),
            ("application/pdf", PDF),
        ):
            target = block(mime, data)
            uri = f"data:{mime};base64,{data}"
            with self.subTest(mime=mime):
                self.assertEqual(normalize_block(target), target)
                self.assertEqual(normalize_block(block(mime, uri)), target)
                self.assertEqual(
                    normalize_block(
                        {
                            "type": target["type"],
                            "source": {"type": "base64", "data": uri},
                        }
                    ),
                    target,
                )
                self.assertEqual(
                    normalize_block(
                        {"type": target["type"], "source": {"type": "url", "url": uri}}
                    ),
                    target,
                )
                self.assertEqual(
                    convert({"type": "input_file", "file_data": data}), target
                )
                validate_batch(batch(target))

    def test_document_metadata_order_and_unchanged_inputs(self):
        item = {
            "type": "document",
            "title": "文档",
            "context": "文档背景",
            "citations": {"enabled": True},
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
            "source": {
                "type": "content",
                "content": [TEXT, IMAGE, {"type": "text", "text": "after"}],
            },
        }
        before = copy.deepcopy(item)
        actual = normalize_block(item)
        self.assertEqual(before, actual)
        self.assertEqual(before, item)
        validate_batch(batch(actual))
        item["source"] = {"type": "content", "content": "first paragraph"}
        self.assertEqual(normalize_block(item), item)
        item["source"]["content"] = [DOCUMENT]
        with self.assertRaises(ValueError):
            normalize_block(item)

    def test_text_source_and_utf8_across_base64_chunk_boundaries(self):
        text = "ab" + "😀一\r\n" * 3
        expected = {
            "type": "document",
            "source": {"type": "text", "media_type": "text/plain", "data": text},
        }
        self.assertEqual(normalize_block(expected), expected)
        data = encoded(text.encode())
        with patch.object(media, "_CHUNK", 4):
            self.assertEqual(normalize_block(block("text/plain", data)), expected)
            self.assertEqual(
                convert(
                    {
                        "type": "input_file",
                        "file_data": "data:text/plain;charset=UTF-8;base64," + data,
                    }
                ),
                expected,
            )
            self.assertEqual(normalize_block(DOCUMENT), DOCUMENT)
        for payload in (b"\xff", b"\x00", b"invalid\xf0"):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                normalize_block(block("text/plain", encoded(payload)))

    def test_strict_padding_and_chunks(self):
        for data in (
            "",
            "a",
            "AB==",
            "AAB=",
            "AAAAA===",
            "====",
            "AA==YQ==",
            "AAAA\nAAA",
            "AA犬A",
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                normalize_block(block("text/plain", data))
        with (
            patch.object(media, "_CHUNK", 4),
            self.assertRaisesRegex(ValueError, "padding"),
        ):
            normalize_block(block("text/plain", "YQ==YQ=="))

    def test_false_mime_envelopes_and_truncations(self):
        for payload in (
            block("image/png", GIF),
            block("image/png", encoded(b"\x89PNG\r\n\x1a\n")),
            block("image/jpeg", encoded(base64.b64decode(JPEG)[:-2])),
            block("image/gif", encoded(base64.b64decode(GIF)[:-1])),
            block("image/webp", encoded(base64.b64decode(WEBP)[:-1])),
            block("image/jpeg", PNG_URL),
            block("image/svg+xml", encoded(b"<svg/>")),
            block("application/pdf", PNG),
            block("application/pdf", encoded(b"%PDF-1.7\ntruncated")),
            block("application/pdf", encoded(b"something %%EOF")),
            {**DOCUMENT, "type": "image"},
            {**IMAGE, "type": "document"},
            {**IMAGE, "source": {**IMAGE["source"], "type": "text"}},
        ):
            with self.subTest(kind=payload["type"]), self.assertRaises(ValueError):
                normalize_block(payload)

    def test_nested_validation_is_closed(self):
        for payload in (
            None,
            [],
            {"type": []},
            {"type": "image", "source": []},
            {"type": "document", "source": {"type": "content", "content": []}},
            {**IMAGE, "transformations": {"oversized_image": True}},
            {**IMAGE, "cache_control": {"type": "ephemeral", "ttl": "30d"}},
            {**DOCUMENT, "context": {"type": "text", "value": "not allowed"}},
            {**DOCUMENT, "title": "\ud800"},
            {**DOCUMENT, "citations": {"enabled": 1}},
            {**DOCUMENT, "signature": "unexpected"},
            {**IMAGE, "source": {**IMAGE["source"], "data": None}},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                normalize_block(payload)


class OpenAIBlocks(unittest.TestCase):
    def test_chat_and_responses_images(self):
        for payload in (
            {"type": "image_url", "image_url": {"url": PNG_URL, "detail": "high"}},
            {"type": "input_image", "image_url": PNG_URL, "detail": "original"},
            {"type": "input_image", "image_url": PNG_URL, "file_id": None},
        ):
            with self.subTest(kind=payload["type"]):
                self.assertEqual(convert(payload), IMAGE)

    def test_chat_and_responses_documents(self):
        for data in (PDF, PDF_URL):
            fields = {"filename": "数据.PDF", "file_data": data}
            for payload in (
                {"type": "file", "file": fields},
                {"type": "input_file", **fields},
            ):
                with self.subTest(kind=payload["type"]):
                    self.assertEqual(
                        convert(payload), {**DOCUMENT, "title": "数据.PDF"}
                    )
        text = "文件内容"
        incoming = {"filename": "用法.txt", "file_data": encoded(text.encode())}
        self.assertEqual(
            convert({"type": "file", "file": incoming})["source"]["data"], text
        )

    def test_detail_and_explicit_cache_control(self):
        cache = {"type": "ephemeral", "ttl": "5m"}
        for payload, expected in (
            ({"type": "input_file", "file_data": PDF_URL, "detail": "low"}, DOCUMENT),
            ({"type": "file", "file": {"file_data": PDF}}, DOCUMENT),
            ({"type": "input_image", "image_url": PNG_URL}, IMAGE),
        ):
            part = {**payload, "cache_control": cache}
            before = copy.deepcopy(part)
            self.assertEqual(convert(part), {**expected, "cache_control": cache})
            self.assertEqual(part, before)
        with self.assertRaises(ValueError):
            convert({"type": "input_file", "file_data": PDF_URL, "detail": "nonsense"})

    def test_reject_network_paths_and_conflicting_sources_without_leaking_data(self):
        for reference in (
            "https://example.invalid/private",
            "file:///private",
            "file-private",
            "/private/abc.txt",
            "sediment://private",
        ):
            for payload in (
                {"type": "image_url", "image_url": {"url": reference}},
                {"type": "input_image", "image_url": PNG_URL, "file_id": reference},
                {"type": "input_file", "file_url": reference, "file_data": PDF_URL},
                {
                    "type": "file",
                    "file": {"filename": "file.pdf", "file_data": reference},
                },
                {"type": "file", "file": {"file_id": reference}},
                {"type": "document", "source": {"type": "url", "url": reference}},
                {**IMAGE, "source": {**IMAGE["source"], "url": reference}},
            ):
                with self.subTest(kind=payload["type"], reference=reference):
                    with self.assertRaises(ValueError) as error:
                        if payload["type"] in ("image", "document"):
                            normalize_block(payload)
                        else:
                            convert(payload)
                    self.assertNotIn("private", str(error.exception))

    def test_filename_and_source_validation(self):
        for name in (
            "../file.pdf",
            "/tmp/data.pdf",
            "X:\\file.pdf",
            "..",
            "\0",
            "",
            "photo.png",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                convert({"type": "input_file", "filename": name, "file_data": PDF_URL})
        for payload in (
            {"type": "file", "file": None},
            {"type": "input_file", "file_data": "data:application/pdf,abc"},
            {"type": "input_file", "file_data": encoded(b"untyped text")},
            {"type": "input_image", "image_url": "data:image/png;base64,"},
            {"type": "input_image", "image_url": PDF_URL},
            {"type": "input_image", "image_url": PNG_URL, "detail": "unknown"},
        ):
            with self.subTest(kind=payload["type"]), self.assertRaises(ValueError):
                convert(payload)


class ProviderPdfUrls(unittest.TestCase):
    url = "https://docs.example.invalid:443/guide/part-1.PDF"

    @staticmethod
    def native(url):
        return {"type": "document", "source": {"type": "url", "url": url}}

    def test_reference_is_preserved_counted_and_never_resolved_locally(self):
        item = {**self.native(self.url), "title": "sample.pdf"}
        file = {"type": "input_file", "file_url": self.url, "filename": item["title"]}
        before = copy.deepcopy(file)
        with patch("socket.getaddrinfo", side_effect=AssertionError):
            self.assertEqual(normalize_block(item), item)
            self.assertEqual(convert(file), item)
            self.assertEqual(file, before)
            size = len(self.url) + len(item["title"])
            with patch.object(media, "MAX_TOTAL_BYTES", size):
                validate_batch(batch(item))
                with self.assertRaisesRegex(ValueError, "Combined attachment"):
                    validate_batch(batch(item, item))
            with patch.object(media, "MAX_ATTACHMENTS", 1):
                with self.assertRaisesRegex(ValueError, "Too many"):
                    validate_batch(batch(item, item))

    def test_invalid_urls_never_expose_the_address_or_query(self):
        for url in (
            "", 123, None, {}, [], "/var/example.pdf", "file:///var/example.pdf",
            "http://docs.example.invalid/test.pdf", "https://internal/doc.pdf",
            "https://127.0.0.1/test.pdf", "https://2130706433/test.pdf",
            "https://[::1]/test.pdf", "https://localhost.localdomain/test.pdf",
            "https://node.internal/test.pdf", "https://a..invalid/test.pdf",
            "https://user:secret@example.invalid/doc.pdf",
            "https://docs.example.invalid:444/test.pdf",
            "https://docs.example.invalid\\@127.0.0.1/test.pdf",
            "https://docs.example.invalid/\r\nsecret.pdf",
            "https://docs.example.invalid/../secret.pdf",
            "https://docs.example.invalid/%2e%2e/secret.pdf",
            "https://docs.example.invalid/doc.pdf?token=secret",
            "https://docs.example.invalid/doc.pdf#secret",
            "https://docs.example.invalid/doc.png",
            "https://docs.example.invalid/" + ("a" * 2048) + ".pdf",
        ):
            for fn, item in (
                (normalize_block, self.native(url)),
                (convert, {"type": "input_file", "file_url": url}),
            ):
                with self.subTest(fn=fn.__name__, url=url):
                    with self.assertRaises(ValueError) as err:
                        fn(item)
                    self.assertNotIn("secret", str(err.exception))
                    self.assertNotIn("example.invalid", str(err.exception))

    def test_no_ambiguous_source_or_implicit_image_or_tool_downloads(self):
        file = {"type": "input_file", "file_url": self.url}
        for item in (
            {**file, "filename": "other.png"},
            {**file, "file_id": "file_123"},
            {**file, "file_data": PDF_URL},
            {**file, "file_data": ""},
            {"type": "file", "file": {"file_url": self.url}},
            {"type": "input_image", "image_url": self.url},
        ):
            with self.assertRaises(ValueError):
                convert(item)
        document = self.native(self.url)
        with self.assertRaises(ValueError):
            normalize_block({**document, "type": "image"})
        with self.assertRaises(ValueError):
            normalize_block({**document, "source": {**document["source"], "data": PDF}})
        with self.assertRaises(ValueError):
            validate_batch(batch({"type": "tool_result", "content": [document]}))
        for normalized in (False, True):
            with self.assertRaises(ValueError):
                mcp_content([document], normalized=normalized)


class ProviderFileTests(unittest.TestCase):
    """Exercise the real request adapters. The provider owns ID resolution."""

    image_id = "file_011SyntheticImage7"
    document_id = "file_011SyntheticDocument8"

    @classmethod
    def cases(cls):
        from openai_compat import Adapter
        from runtime import Slot
        from schema import Request

        image = {"type": "image", "source": {"type": "file", "file_id": cls.image_id}}
        document = {
            "type": "document",
            "source": {"type": "file", "file_id": cls.document_id},
        }
        chat = {
            "messages": batch(
                TEXT,
                {"type": "image_url", "image_url": {"file_id": cls.image_id}},
                {"type": "file", "file": {"file_id": cls.document_id}},
            )
        }
        responses = {
            "input": [
                {"type": "input_text", "text": TEXT["text"]},
                {"type": "input_image", "file_id": cls.image_id},
                {"type": "input_file", "file_id": cls.document_id},
            ]
        }
        for path, body in (
            ("/v1/messages", {"messages": batch(TEXT, image, document)}),
            ("/v1/chat/completions", chat),
            ("/v1/responses", responses),
        ):
            if path != "/v1/messages":
                body = Adapter(path, body).body
            request = Request(
                {"model": "sonnet", "max_tokens": 512, **body},
                native_cache=True,
                per_turn_system=True,
            )
            yield path, Slot.user_event(request.prompt)

    def test_three_entry_points_emit_unchanged_ids_without_io(self):
        expected = [
            TEXT,
            {"type": "image", "source": {"type": "file", "file_id": self.image_id}},
            {
                "type": "document",
                "source": {"type": "file", "file_id": self.document_id},
            },
        ]
        with patch("socket.socket.connect", side_effect=AssertionError):
            for path, event in self.cases():
                with self.subTest(path=path):
                    self.assertEqual(event["message"], batch(*expected)[0])

    def test_file_metadata_and_limits_include_nested_references(self):
        cache = {"type": "ephemeral", "ttl": "5m"}
        part = {
            "type": "input_file",
            "file_id": self.document_id,
            "filename": "notes.pdf",
            "cache_control": cache,
        }
        before = copy.deepcopy(part)
        doc = convert(part)
        self.assertEqual(part, before)
        self.assertEqual(doc["title"], "notes.pdf")
        self.assertEqual(doc["cache_control"], cache)
        self.assertEqual(doc["source"], {"type": "file", "file_id": self.document_id})
        nested = normalize_block(
            {
                "type": "document",
                "source": {
                    "type": "content",
                    "content": [
                        convert({"type": "input_image", "file_id": self.image_id})
                    ],
                },
            }
        )
        messages = batch(doc, nested)
        size = len(self.image_id) + len(self.document_id) + len("notes.pdf")
        with patch.object(media, "MAX_TOTAL_BYTES", size):
            validate_batch(messages)
        with (
            patch.object(media, "MAX_TOTAL_BYTES", size - 1),
            self.assertRaisesRegex(ValueError, "Combined"),
        ):
            validate_batch(messages)
        with (
            patch.object(media, "MAX_ATTACHMENTS", 2),
            self.assertRaisesRegex(ValueError, "Too many"),
        ):
            validate_batch(messages)

    def test_reject_mixed_locators_credentials_paths_and_invalid_ids(self):
        for value in (
            None,
            1,
            False,
            [],
            {},
            "",
            "file_",
            "file-\u00e9",
            "file_私密",
            "file_" + "a" * 124,
            "file_private\n",
            "file_../../private",
            "file:///private",
            "https://example.invalid/private",
            "file_private:80",
            "file_private%2fkey",
            "/private",
            "Bearer private",
            "private-token",
        ):
            with self.subTest(kind=type(value).__name__):
                with self.assertRaises(ValueError) as err:
                    normalize_block(
                        {"type": "image", "source": {"type": "file", "file_id": value}}
                    )
                self.assertNotIn("private", str(err.exception))
        source = {"type": "file", "file_id": self.image_id}
        for extra in (
            {"url": PNG_URL},
            {"data": PNG},
            {"path": "/private"},
            {"headers": {}},
            {"token": "private"},
        ):
            with self.assertRaisesRegex(ValueError, "only type and file_id"):
                normalize_block({"type": "image", "source": {**source, **extra}})
        for value in (
            {"type": "input_image", "image_url": PNG_URL, "file_id": self.image_id},
            {
                "type": "image_url",
                "image_url": {"file_id": self.image_id},
                "file_id": self.image_id,
            },
            {
                "type": "image_url",
                "image_url": {"file_id": self.image_id, "url": PNG_URL},
            },
            {"type": "input_file", "file_data": PDF_URL, "file_id": self.document_id},
            {
                "type": "input_file",
                "file_id": self.document_id,
                "filename": "../private.pdf",
            },
            {
                "type": "input_file",
                "file_id": self.document_id,
                "file_url": "https://example.invalid/private",
            },
            {
                "type": "file",
                "file": {
                    "file_id": self.document_id,
                    "headers": {"authorization": "private"},
                },
            },
        ):
            with self.assertRaises(ValueError) as err:
                convert(value)
            self.assertNotIn("private", str(err.exception))

    def test_provider_files_never_enter_mcp_results_or_tool_history(self):
        image = convert({"type": "input_image", "file_id": self.image_id})
        for normalized in (False, True):
            with self.assertRaisesRegex(ValueError, "inline images"):
                mcp_content([image], normalized=normalized)
        with self.assertRaisesRegex(ValueError, "inline images"):
            validate_batch(batch({"type": "tool_result", "content": [TEXT, image]}))

    def test_sandboxed_cli_sends_references_to_mock_only(self):
        """Set ORBIT_TEST_FILE_CLI to opt into the local binary check."""
        from test_cli_sandbox import SandboxedCli

        cli = SandboxedCli(self)
        for path, event in self.cases():
            with self.subTest(path=path):
                body = cli.send(event)
                observed = [
                    (part["type"], part["source"]["file_id"])
                    for message in body["messages"]
                    if message["role"] == "user"
                    and isinstance(message["content"], list)
                    for part in message["content"]
                    if part.get("type") in ("image", "document")
                ]
                self.assertEqual(
                    observed,
                    [("image", self.image_id), ("document", self.document_id)],
                )


class ToolAndBatchTests(unittest.TestCase):
    def test_tool_image_is_checked_once_and_keeps_its_original_bytes(self):
        raw = {**IMAGE, "source": {"type": "url", "url": PNG_URL}}
        expected = [TEXT, {"type": "image", "mimeType": "image/png", "data": PNG}]
        self.assertEqual(mcp_content([TEXT, raw]), expected)
        with patch.object(media, "_validate_png", wraps=media._validate_png) as check:
            parts = [TEXT, normalize_block(raw)]
            validate_batch(batch({"type": "tool_result", "content": parts}))
            self.assertEqual(mcp_content(parts, normalized=True), expected)
            check.assert_called_once_with(PNG)
        with self.assertRaises(ValueError):
            mcp_content([block("image/png", GIF)])
        with self.assertRaises(ValueError):
            mcp_content(
                [{**IMAGE, "cache_control": {"type": "ephemeral"}}], normalized=True
            )

    def test_image_data_uri_checked_before_copying_payload(self):
        item = {"type": "input_image", "image_url": PNG_URL}
        with patch.object(media, "MAX_IMAGE_BASE64", len(PNG)):
            self.assertEqual(openai_block(item), IMAGE)
        with (
            patch.object(media, "MAX_IMAGE_BASE64", len(PNG) - 1),
            self.assertRaisesRegex(ValueError, "image too large"),
        ):
            openai_block(item)

    def test_normalized_text_documents_fit_the_actual_cli_record(self):
        # Sparse TSV rows cost more in JSON than their original base64. Include
        # another attachment, a nested document, escaped metadata and UTF-8.
        data = ("x\t\t\n" * 1000 + '标题😀\r\n"\\').encode()
        text = convert(
            {
                "type": "input_file",
                "filename": "表格.tsv",
                "file_data": "data:text/plain;base64," + encoded(data),
            }
        )
        nested = normalize_block(
            {
                "type": "document",
                "source": {"type": "content", "content": [IMAGE, TEXT]},
                "context": 'line\n"two"',
                "citations": {"enabled": True},
            }
        )
        messages = batch(text, TEXT, nested, DOCUMENT, text)
        event = {"type": "user", "message": messages[0]}
        wire = (
            json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()
            + b"\n"
        )
        self.assertGreater(len(wire), len(encoded(data)) * 2)
        with patch.object(media, "_CHUNK", 7):
            with patch.object(media, "MAX_WIRE_BYTES", len(wire)):
                validate_batch(messages)
            with (
                patch.object(media, "MAX_WIRE_BYTES", len(wire) - 1),
                self.assertRaisesRegex(ValueError, "Normalized attachment request"),
            ):
                validate_batch(messages)

    def test_binary_only_batches_do_not_reserialize(self):
        with patch.object(media, "_json_size", side_effect=AssertionError):
            validate_batch(batch(IMAGE, DOCUMENT))

    def test_preserve_interleaved_mcp_text_and_image(self):
        self.assertEqual(mcp_content(""), [{"type": "text", "text": ""}])
        self.assertEqual(
            mcp_content([TEXT, IMAGE, TEXT]),
            [TEXT, {"type": "image", "mimeType": "image/png", "data": PNG}, TEXT],
        )
        for payload in (
            DOCUMENT,
            {**IMAGE, "transformations": {}},
            {"type": "audio"},
            None,
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                mcp_content([payload])

    def test_batch_counts_user_document_and_tool_images_without_traversing_arguments(
        self,
    ):
        document = normalize_block(
            {
                "type": "document",
                "source": {"type": "content", "content": [TEXT, IMAGE]},
            }
        )
        messages = [
            *batch(document),
            {"role": "assistant", "content": [{"type": "tool_use", "input": IMAGE}]},
            *batch({"type": "tool_result", "content": [TEXT, IMAGE]}),
        ]
        size = 2 * len(base64.b64decode(PNG)) + len(TEXT["text"].encode())
        with (
            patch.object(media, "MAX_ATTACHMENTS", 3),
            patch.object(media, "MAX_TOTAL_BYTES", size),
        ):
            validate_batch(messages)
        with (
            patch.object(media, "MAX_ATTACHMENTS", 2),
            self.assertRaisesRegex(ValueError, "Too many"),
        ):
            validate_batch(messages)
        with (
            patch.object(media, "MAX_TOTAL_BYTES", size - 1),
            self.assertRaisesRegex(ValueError, "Combined"),
        ):
            validate_batch(messages)

    def test_enforce_image_encoded_and_document_decoded_byte_limits(self):
        with patch.object(media, "MAX_IMAGE_BASE64", len(PNG)):
            self.assertEqual(normalize_block(IMAGE), IMAGE)
        with (
            patch.object(media, "MAX_IMAGE_BASE64", len(PNG) - 1),
            self.assertRaisesRegex(ValueError, "too large"),
        ):
            normalize_block(IMAGE)
        with (
            patch.object(media, "MAX_TOTAL_BYTES", len(base64.b64decode(PDF)) - 1),
            self.assertRaisesRegex(ValueError, "too large"),
        ):
            normalize_block(DOCUMENT)
        with patch.object(media, "MAX_TOTAL_BYTES", 3):
            with self.assertRaises(ValueError):
                normalize_block(
                    {
                        "type": "document",
                        "source": {
                            "type": "text",
                            "media_type": "text/plain",
                            "data": "你好",
                        },
                    }
                )
            with self.assertRaisesRegex(ValueError, "Combined"):
                validate_batch(batch({**DOCUMENT, "context": "中"}))


class PngIntegrityTests(unittest.TestCase):
    data = base64.b64decode(PNG)
    signature = data[:8]
    header = data[8:33]
    pixels = data[33:-12]
    end = data[-12:]

    @staticmethod
    def chunk(name, body=b""):
        from binascii import crc32

        return len(body).to_bytes(4) + name + body + crc32(name + body).to_bytes(4)

    @staticmethod
    def verify(raw):
        return normalize_block(block("image/png", encoded(raw)))

    def test_crc_checked_on_every_chunk_including_metadata(self):
        chunks = [
            self.header,
            self.chunk(b"tEXt", b"Title\0Sample"),
            self.pixels,
            self.end,
        ]
        for index, original in enumerate(chunks):
            corrupt = chunks.copy()
            corrupt[index] = original[:-1] + bytes([original[-1] ^ 1])
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, "CRC"):
                self.verify(self.signature + b"".join(corrupt))
        # A corrupted IDAT payload with intact framing previously passed as a PNG.
        corrupt = self.pixels[:8] + bytes([self.pixels[8] ^ 1]) + self.pixels[9:]
        with self.assertRaisesRegex(ValueError, "CRC"):
            self.verify(self.signature + self.header + corrupt + self.end)

    def test_consecutive_data_chunks_and_ancillary_chunks_across_buffer_boundaries(
        self,
    ):
        compressed = self.pixels[8:-4]
        data = (
            self.chunk(b"IDAT", compressed[:3])
            + self.chunk(b"IDAT")
            + self.chunk(b"IDAT", compressed[3:])
        )
        for read_size, repeat in ((4, 8), (64 * 1024, 140_000)):
            meta = self.chunk(b"tEXt", b"Description\0" + b"x" * repeat)
            raw = self.signature + self.header + meta + data + meta + self.end
            with (
                self.subTest(read_size=read_size),
                patch.object(media, "_CHUNK", read_size),
            ):
                self.assertEqual(self.verify(raw)["source"]["data"], encoded(raw))

    def test_bad_chunk_lengths_order_and_missing_data(self):
        meta = self.chunk(b"tEXt", b"Key\0Value")
        h, p, e = self.header, self.pixels, self.end
        for index, chunks in enumerate(
            (
                meta + h + p + e,
                p + e,
                h + h + p + e,
                self.chunk(b"IHDR", b"") + p + e,
                h + b"\xff\xff\xff\xffIDAT" + p + e,
                h + self.chunk(b"ABCD") + p + e,
                h + self.chunk(b"ab1d") + p + e,
                h + p + meta + p + e,
                h + e,
                h + self.chunk(b"IDAT") + e,
                h + p + self.chunk(b"IEND", b"extra"),
                h + p + e + e,
                h + p + e + b"trailing",
                h + p + e[:-1],
                h + p,
            )
        ):
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.verify(self.signature + chunks)

    def test_header_limits_and_palette_rules(self):
        def header(width=1, height=1, depth=8, color=4, other=b"\0\0\0"):
            return self.chunk(
                b"IHDR",
                width.to_bytes(4) + height.to_bytes(4) + bytes([depth, color]) + other,
            )

        # Header-only checks do not inflate pixels. Long screenshots, 16-bit
        # truecolor and interlaced images must not be rejected for their format.
        self.assertEqual(media._png_header(header(1500, 60000)[8:-4]), (4, 8))
        self.assertEqual(
            media._png_header(header(7680, 4320, 16, 6, b"\0\0\1")[8:-4]), (6, 16)
        )
        for item in (
            header(0),
            header(height=0),
            header(0x7FFFFFFF),
            header(30_000, 30_000),
            header(depth=4, color=6),
            header(color=5),
            header(other=b"\0\0\2"),
            header(other=b"\1\0\0"),
            header(other=b"\0\1\0"),
        ):
            with self.subTest(header=item), self.assertRaises(ValueError):
                self.verify(self.signature + item + self.pixels + self.end)
        indexed = header(depth=1, color=3)
        palette = self.chunk(b"PLTE", bytes(6))
        for prefix in (
            indexed,
            indexed + self.chunk(b"PLTE"),
            indexed + self.chunk(b"PLTE", bytes(8)),
            indexed + self.chunk(b"PLTE", bytes(9)),
            indexed + palette + palette,
            self.header + palette,
            header(color=2) + self.pixels + palette,
        ):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                self.verify(self.signature + prefix + self.pixels + self.end)


if __name__ == "__main__":
    unittest.main()

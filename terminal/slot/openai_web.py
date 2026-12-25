"""Translate provider-hosted web tools and citations, with no local network I/O."""

import json
import re
import uuid
from urllib.parse import urlsplit

_WEB_ALIAS = {
    "web_search",
    "web_search_preview",
    "web_search_preview_2025_03_11",
    "web_search_2025_08_26",
    "google_search",
}
_COMMON = {
    "allowed_callers",
    "allowed_domains",
    "blocked_domains",
    "cache_control",
    "max_uses",
    "defer_loading",
}
_SEARCH = {
    "user_location",
    "filters",
    "search_context_size",
    "external_web_access",
    "search_content_types",
}
_FETCH = {"citations", "max_content_tokens"}
_RESULTS = {"web_search_tool_result", "web_fetch_tool_result"}


def web_name(kind):
    if not isinstance(kind, str):
        return None
    if kind in _WEB_ALIAS:
        return "web_search"
    match = re.fullmatch(r"(web_search|web_fetch)_[0-9]{8}", kind)
    return match[1] if match else None


def _location(loc):
    keys = {"city", "country", "region", "timezone"}
    if not isinstance(loc, dict) or loc.get("type", "approximate") != "approximate":
        raise ValueError("Web search requires an approximate user_location")
    if "approximate" in loc:
        if set(loc) - {"type", "approximate"} or not isinstance(
            loc["approximate"], dict
        ):
            raise ValueError("Invalid approximate user_location")
        loc = loc["approximate"]
    if set(loc) - keys - {"type"} or any(
        not isinstance(loc[k], str) for k in keys & loc.keys() if loc[k] is not None
    ):
        raise ValueError("Unsupported user_location field")
    return {
        "type": "approximate",
        **{k: loc[k] for k in keys if loc.get(k) is not None},
    }


def web_tool(item):
    """Only forward explicitly supported options. Never widen a requested filter."""
    kind = item.get("type")
    name = web_name(kind)
    if not name:
        raise ValueError(
            "Only function, web search and versioned web fetch tools are supported"
        )
    if item.get("name", name) != name:
        raise ValueError("Web tool name does not match type")
    fields = _COMMON | (_SEARCH if name == "web_search" else _FETCH)
    if set(item) - fields - {"name", "type"}:
        raise ValueError("Unsupported web tool option")
    result = {k: v for k, v in item.items() if k in _COMMON | _FETCH and v is not None}
    result.update(name=name, type="web_search_20250305" if kind in _WEB_ALIAS else kind)
    if name == "web_search":
        if (
            item.get("external_web_access") is not None
            and item["external_web_access"] is not True
        ):
            raise ValueError("Cannot guarantee external_web_access=false")
        if item.get("search_context_size") not in (None, "medium"):
            raise ValueError("Unsupported search_context_size")
        if item.get("search_content_types") not in (None, ["text"]):
            raise ValueError("Only text search_content_types are supported")
        if item.get("user_location") is not None:
            result["user_location"] = _location(item["user_location"])
        filters = item.get("filters")
        if filters is not None:
            if not isinstance(filters, dict) or set(filters) - {
                "allowed_domains",
                "blocked_domains",
            }:
                raise ValueError("Unsupported web search filters")
            for key, value in filters.items():
                if key in result and result[key] != value:
                    raise ValueError("Conflicting web search filters")
                if value is not None:
                    result[key] = value
    if "allowed_domains" in result and "blocked_domains" in result:
        raise ValueError("Use only one web domain filter")
    for key in ("allowed_domains", "blocked_domains"):
        if key in result and (
            not isinstance(result[key], list)
            or not result[key]
            or not all(isinstance(v, str) and v.strip() for v in result[key])
        ):
            raise ValueError("Expected a nonempty web domain list")
    return result


def _safe_url(value):
    # A citation can become a clickable link in a client. Do not copy arbitrary
    # schemes, credentials or control characters into the public URL field.
    if (
        not isinstance(value, str)
        or len(value) > 8192
        or re.search(r"[\s\x00-\x1f\x7f\\]", value)
    ):
        return False
    try:
        url = urlsplit(value)
        # urlsplit defers validation of the port until the property is read.
        _ = url.port
        return bool(
            url.scheme in ("https", "http") and url.hostname and url.username is None
        )
    except ValueError:
        return False


def annotations(citations, start, end, *, chat=False):
    """Messages citations apply to the whole text block, not the source quote."""
    result = []
    seen = set()
    for c in citations or []:
        if not isinstance(c, dict) or not _safe_url(c.get("url")) or c["url"] in seen:
            continue
        seen.add(c["url"])
        title = c.get("title")
        ref = {
            "start_index": start,
            "end_index": end,
            "url": c["url"],
            "title": title if isinstance(title, str) and title else c["url"],
        }
        result.append(
            {"type": "url_citation", "url_citation": ref}
            if chat
            else {"type": "url_citation", **ref}
        )
    return result


def _action(block):
    args = block.get("input")
    if not isinstance(args, dict):
        return None
    if block.get("name") == "web_search" and isinstance(args.get("query"), str):
        return {"type": "search", "query": args["query"]}
    if block.get("name") == "web_fetch" and _safe_url(args.get("url")):
        return {"type": "open_page", "url": args["url"]}
    return None


class WebCalls:
    """Match hosted actions and results by provider ID, including out-of-order replies.

    No raw encrypted result objects or provider call IDs cross the OpenAI API.
    Streamed and non-streamed outputs share the same item builder.
    """

    def __init__(self, output, include):
        self.output = output
        self.include = include or []
        self.pending = {}
        self.partial = {}

    def _add(self, block, emit):
        key = block.get("id")
        action = _action(block)
        if not action or not isinstance(key, str) or key in self.pending:
            return []
        j = self.pending[key] = len(self.output)
        item = {
            "id": "ws_" + uuid.uuid4().hex,
            "type": "web_search_call",
            "action": action,
            "status": "in_progress",
        }
        self.output.append(item)
        if not emit:
            return []
        pos = {"item_id": item["id"], "output_index": j}
        events = [
            emit(
                "response.output_item.added",
                output_index=j,
                item={**item, "action": action.copy()},
            ),
            emit("response.web_search_call.in_progress", **pos),
        ]
        if action["type"] == "search":
            events.append(emit("response.web_search_call.searching", **pos))
        return events

    def _complete(self, key, block, emit):
        j = self.pending.pop(key)
        item = self.output[j]
        action = item["action"]
        data = block.get("content")
        if not block:
            item["status"] = "incomplete"
        elif (
            action["type"] == "search"
            and block["type"] == "web_search_tool_result"
            and isinstance(data, list)
        ):
            item["status"] = "completed"
            hits = [
                r
                for r in data
                if isinstance(r, dict)
                and r.get("type") == "web_search_result"
                and _safe_url(r.get("url"))
            ]
            if "web_search_call.action.sources" in self.include:
                action["sources"] = [{"type": "url", "url": r["url"]} for r in hits]
            if "web_search_call.results" in self.include:
                item["results"] = [
                    {
                        "type": "text_result",
                        "url": r["url"],
                        "title": r["title"]
                        if isinstance(r.get("title"), str)
                        else None,
                    }
                    for r in hits
                ]
        elif (
            action["type"] == "open_page"
            and block["type"] == "web_fetch_tool_result"
            and isinstance(data, dict)
            and data.get("type") == "web_fetch_result"
        ):
            item["status"] = "completed"
        else:
            item["status"] = "failed"
        if not emit:
            return []
        events = []
        if item["status"] == "completed":
            events.append(
                emit(
                    "response.web_search_call.completed",
                    item_id=item["id"],
                    output_index=j,
                )
            )
        events.append(emit("response.output_item.done", output_index=j, item=item))
        return events

    def record(self, block, emit=None):
        if block["type"] == "server_tool_use":
            return self._add(block, emit)
        if block["type"] in _RESULTS:
            key = block.get("tool_use_id")
            if isinstance(key, str) and key in self.pending:
                return self._complete(key, block, emit)
        return []

    def finish(self, emit=None):
        return [e for k in list(self.pending) for e in self._complete(k, {}, emit)]

    def events(self, event, emit):
        i = event.get("index")
        kind = event["type"]
        if kind == "content_block_start":
            block = event["content_block"]
            if block["type"] in _RESULTS:
                return self.record(block, emit)
            if block["type"] == "server_tool_use":
                self.partial[i] = (block, [])
        elif i in self.partial:
            if (
                kind == "content_block_delta"
                and event["delta"]["type"] == "input_json_delta"
            ):
                self.partial[i][1].append(event["delta"]["partial_json"])
            if kind == "content_block_stop":
                block, parts = self.partial.pop(i)
                if parts:
                    try:
                        block = {**block, "input": json.loads("".join(parts))}
                    except (ValueError, RecursionError):
                        return []
                return self.record(block, emit)
        return []

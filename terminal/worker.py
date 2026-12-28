"""Private local VM worker for kin-gateway. No public API or separate web UI."""

import contextlib
import http.client
import io
import json
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from fleet import ID, MANAGEMENT_LIMIT, PROXY_ID, Fleet, Invalid, dispatch_record, unique_fields

LIMIT = 4 * 1024 * 1024
INFERENCE_LIMIT = 32 * 1024 * 1024
INFERENCE_PATHS = frozenset({"/v1/messages", "/v1/chat/completions", "/v1/responses"})
LOGIN_PATHS = frozenset({"/v1/login", "/v1/login/code", "/v1/login/cancel"})
SNAPSHOTS = frozenset({"/v1/quota", "/v1/subscription", "/v1/capacity"})
ADMIN_PATHS = LOGIN_PATHS | SNAPSHOTS | {"/v1/telemetry", "/v1/dispatch"}
SNAPSHOT_LIMIT = 4096
PRIVACY_FLAGS = {
    "disable_nonessential_traffic",
    "disable_telemetry",
    "disable_error_reporting",
    "disable_feedback_survey",
    "disable_feedback_command",
}
LOGIN_CODE_BODY = 32 * 1024  # Includes JSON escaping for 4096 ASCII characters.
LOGIN_ATTEMPT = re.compile(r"[0-9a-f]{32}")
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
LABEL = re.compile(r"[A-Za-z0-9._:@+-]{1,128}")
ROUTES = {
    "GET": re.compile(
        r"/v1/(?:runtime|models|slots|sessions|usage|overview|login|telemetry|dispatch|quota|subscription|capacity)"
    ),
    "POST": re.compile(
        r"/v1/(?:messages|chat/completions|responses|sessions|slots|login|login/code|login/cancel|telemetry|dispatch|quota)"
    ),
    "DELETE": re.compile(r"/v1/(?:sessions|slots)/[a-f0-9-]{36}"),
}


def read_snapshot(response):
    """Read only a small, complete, successful control response."""
    if response.status != 200:
        # A legacy guest may not implement this endpoint. Keep an explicit
        # 404, never forward guest diagnostics, redirects or response headers.
        code = response.status if 400 <= response.status < 600 else 502
        raise Invalid(code, "未能完成槽内控制操作。")
    if response.length is not None and response.length > SNAPSHOT_LIMIT:
        raise Invalid(502, "槽内控制响应无效。")
    raw = response.read(SNAPSHOT_LIMIT + 1)
    if len(raw) > SNAPSHOT_LIMIT or response.length not in (0, None):
        raise Invalid(502, "槽内控制响应无效。")
    return raw


def subscription_reply(raw):
    """Limit account metadata before it leaves the private controller."""
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError, Invalid):
        raise Invalid(502, "槽内套餐响应无效。") from None
    return checked_plan(data)


def checked_plan(data):
    if not isinstance(data, dict) or data.keys() - {
        "status",
        "subscription_type",
        "rate_limit_tier",
        "seat_tier",
    }:
        raise Invalid(502, "槽内套餐响应无效。")
    status = data.get("status")
    plan = data.get("subscription_type")
    rate = data.get("rate_limit_tier")
    seat = data.get("seat_tier")
    if status == "ok" and plan == "max":
        valid = seat is None and rate in (
            None,
            "default_claude_max_5x",
            "default_claude_max_20x",
        )
    elif status == "ok" and plan == "team":
        valid = rate is None and seat in (None, "standard", "premium")
    elif status == "ok":
        valid = plan in ("free", "pro", "enterprise") and rate is None and seat is None
    else:
        valid = (
            status in ("unknown", "signed_out", "busy", "unavailable", "unsupported")
            and plan is None
            and rate is None
            and seat is None
        )
    if not valid:
        raise Invalid(502, "槽内套餐响应无效。")
    return data


def capacity_reply(raw):
    """Only allow a bounded class, measured windows and integer resource cap."""
    error = Invalid(502, "槽内并发状态响应无效。")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError, Invalid):
        raise error from None
    if not isinstance(value, dict) or value.keys() != {"plan", "quota", "max_turns"}:
        raise error
    plan = checked_plan(value["plan"])
    turns = value["max_turns"]
    if type(turns) is not int or not 1 <= turns <= 12:
        raise error
    if turns > 4 and not (
        plan.get("subscription_type") == "pro"
        or plan.get("rate_limit_tier")
        or plan.get("seat_tier")
    ):
        raise error
    sample = value["quota"]
    windows = {"five_hour", "seven_day", "seven_day_sonnet", "seven_day_opus"}
    if not isinstance(sample, dict) or sample.keys() != windows | {
        "status",
        "stale",
        "checked_at_ms",
    }:
        raise error
    measured = False
    for name in windows:
        entry = sample[name]
        if entry is None:
            continue
        if not isinstance(entry, dict) or entry.keys() != {
            "used_percentage",
            "resets_at",
        }:
            raise error
        used, reset = entry["used_percentage"], entry["resets_at"]
        if type(used) not in (int, float) or not 0 <= used <= 100:
            raise error
        if reset is not None and (
            type(reset) is not int or not 0 < reset < 10_000_000_000
        ):
            raise error
        measured = True
    checked, stale = sample["checked_at_ms"], sample["stale"]
    if type(stale) is not bool or measured != (checked is not None):
        raise error
    if checked is not None and (type(checked) is not int or not 0 < checked < 2**53):
        raise error
    status = sample["status"]
    if not (
        (status == "ok" and measured)
        or (status in ("empty", "signed_out", "unsupported") and not measured)
        or (
            status in ("busy", "unavailable", "timeout", "limited")
            and (not measured or stale)
        )
    ):
        raise error
    return value


def check_control_body(path, raw):
    """Only pass the guest one unambiguous action, never a slot selector."""

    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise Invalid(400, "控制请求格式无效。")
    if path == "/v1/quota":
        # The private leader must supply both generation checks. A legacy
        # controller rejects the extra fields rather than doing a manual read.
        if (
            data.keys() == {"refresh", "if_since", "if_proxy_id"}
            and data["refresh"] is True
            and type(data["if_since"]) is int
            and 0 < data["if_since"] < 2**53
            and (
                data["if_proxy_id"] is None
                or isinstance(data["if_proxy_id"], str)
                and PROXY_ID.fullmatch(data["if_proxy_id"])
            )
        ):
            return data["if_since"], data["if_proxy_id"]
        if data.keys() != {"refresh"} or data["refresh"] is not True:
            raise Invalid(400, "请刷新面板后手动查询额度。")
        return
    if path == "/v1/dispatch":
        if (
            data.keys() != {"enabled", "revision"}
            or type(data["enabled"]) is not bool
            or type(data["revision"]) is not int
            or not 0 < data["revision"] < 2**53
        ):
            raise Invalid(400, "调度设置格式无效。")
        return
    if path == "/v1/telemetry":
        if (
            data.keys() != PRIVACY_FLAGS | {"revision"}
            or type(data["revision"]) is not int
            or not 0 <= data["revision"] < 2**53
            or any(type(data[k]) is not bool for k in PRIVACY_FLAGS)
        ):
            raise Invalid(400, "遥测设置格式无效。")
        return
    if "attempt" in data and not (
        isinstance(data["attempt"], str) and LOGIN_ATTEMPT.fullmatch(data["attempt"])
    ):
        raise Invalid(400, "登录标识无效。")
    if path == "/v1/login/cancel":
        valid = set(data) == {"attempt"}
    elif path == "/v1/login/code":
        code = data.get("code")
        valid = (
            set(data) in ({"code"}, {"code", "attempt"})
            and isinstance(code, str)
            and len(code) <= 4096
            and code.isascii()
            and code.isprintable()
            and bool(code.strip())
        )
    else:
        email = data.get("email")
        manual = set(data) == {"email"}
        valid = (
            (manual or (set(data) == {"email", "browser"} and data["browser"] is True))
            and isinstance(email, str)
            and len(email) <= 320
            and (
                (manual and not email)
                or (
                    email.isprintable()
                    and re.fullmatch(
                        r"""[^\s@<>"']+@[^\s@.<>"']+(?:\.[^\s@.<>"']+)+""", email
                    )
                )
            )
        )
    if not valid:
        raise Invalid(400, "登录请求格式无效。")


def session_header(headers, inference):
    """Keep guest UUIDs distinct from external conversation labels."""
    selected = None
    for field in ("X-Session-ID", "X-Conversation-ID", "X-Claude-Code-Session-ID"):
        values = headers.get_all(field, [])
        if not values:
            continue
        if (
            len(values) != 1
            or (not inference and field != "X-Session-ID")
            or (selected is not None and selected != values[0])
        ):
            raise Invalid(400, "无效或冲突的会话标识。")
        selected = values[0]
    if selected is None:
        return {}
    if "X-Session-ID" in headers and SESSION_ID.fullmatch(selected):
        return {"X-Session-ID": selected}
    if inference and LABEL.fullmatch(selected):
        return {"X-Conversation-ID": selected}
    raise Invalid(400, "无效的会话标识。")


class Server(ThreadingHTTPServer):
    request_queue_size = 64

    def __init__(self, fleet: Fleet, port=0):
        super().__init__(("127.0.0.1", port), Handler)
        self.fleet = fleet
        self.token = secrets.token_urlsafe(32)
        self.permit = f"127.0.0.1:{self.server_port}"
        self.tickets = {}
        self.ticket_lock = threading.Lock()

    def ticket(self, machine):
        with self.ticket_lock:
            now = time.monotonic()
            self.tickets = {k: v for k, v in self.tickets.items() if v[1] > now}
            if len(self.tickets) >= 64:
                raise Invalid(429, "终端连接申请过多。")
            ticket = secrets.token_urlsafe(32)
            self.tickets[ticket] = (machine, now + 30, machine.since)
            return ticket

    def take_ticket(self, identity, token):
        with self.ticket_lock:
            entry = self.tickets.pop(token, None)
            if entry:
                m, deadline, epoch = entry
                if (
                    m.spec["id"] == identity
                    and deadline > time.monotonic()
                    and m.since == epoch
                    and m.state == "ready"
                ):
                    return m
        raise Invalid(403, "终端连接凭据已失效。")

    def handle_error(self, request, client_address):
        # Never include secrets or the client's prompt in a traceback.
        print("本机请求未能处理。", file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    server_version = "Slot/1"
    rbufsize = 0
    disable_nagle_algorithm = True
    sent = False

    def log_message(self, *_):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def parse_request(self):
        # The request line is read unbuffered. Buffer ordinary API headers
        # and bodies, but never read ahead into Rust's first WebSocket frame.
        fields = self.raw_requestline.split(None, 2)
        if len(fields) > 1 and fields[1].startswith(b"/control/slots"):
            self.rfile = io.BufferedReader(self.rfile)
        return super().parse_request()

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self' ws://{self.server.permit}; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        super().end_headers()
        self.sent = True

    def reply(self, data, code=200, mime="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self, limit=LIMIT):
        if (
            "Transfer-Encoding" in self.headers
            or len(self.headers.get_all("Content-Length", [])) > 1
        ):
            raise Invalid(400, "请使用单个 Content-Length。")
        length = self.headers.get("Content-Length", "0")
        if not re.fullmatch(r"[0-9]{1,12}", length):
            raise Invalid(400, "无效的 Content-Length。")
        size = int(length)
        if size > limit:
            raise Invalid(413, "请求长度异常。")
        # Control requests use BufferedReader. Its read(size) either fills
        # the request or reaches EOF, without a second full copy for media.
        data = self.rfile.read(size)
        if len(data) != size:
            raise Invalid(400, "请求未发完。")
        return data

    def admin(self):
        value = self.headers.get("X-Slot-Admin", "")
        if (
            len(self.headers.get_all("X-Slot-Admin", [])) != 1
            or not value.isascii()
            or not secrets.compare_digest(value, self.server.token)
        ):
            raise Invalid(401, "运行时认证失败。")

    def run(self):
        try:
            if self.headers.get_all("Host", []) != [self.server.permit]:
                raise Invalid(403, "请使用 127.0.0.1 访问本机地址。")
            if self.headers.get_all("Origin", []) not in (
                [],
                ["http://" + self.server.permit],
            ):
                raise Invalid(403, "仅接受同源访问。")
            path, _, query = self.path.partition("?")
            if len(query) > 2048:
                raise Invalid(400, "查询参数过长。")
            if self.command == "GET":
                match = re.fullmatch(r"/terminal/(slot[0-9]*)", path)
                if match:
                    if self.headers.get("Origin") != "http://" + self.server.permit:
                        raise Invalid(403, "终端仅允许本机控制台使用。")
                    params = parse_qs(query, strict_parsing=True, max_num_fields=3)
                    m = self.server.take_ticket(match[1], params.get("ticket", [""])[0])
                    from tui import serve_terminal

                    with m.connection():
                        return serve_terminal(
                            self,
                            m.spec["id"],
                            int(params["cols"][0]),
                            int(params["rows"][0]),
                        )
            self.admin()
            if path.startswith("/control/slots"):
                return self.control(path, query)
            raise Invalid(404, "找不到该操作。")
        except Invalid as e:
            code, message = e.code, str(e)
        except TimeoutError:
            code, message = 504, "请求超时。"
        except (ValueError, TypeError, KeyError, RecursionError):
            code, message = 400, "请求格式无效。"
        except (OSError, http.client.HTTPException):
            code, message = 502, "无法连接虚拟机，请检查槽位状态。"
        except Exception:  # noqa: BLE001 - conceal internal details at the HTTP boundary
            code, message = 500, "控制台内部错误。"
        if not self.sent:
            with contextlib.suppress(OSError):
                self.reply(
                    {
                        "type": "error",
                        "error": {
                            "type": "authentication_error"
                            if code == 401
                            else "api_error",
                            "message": message,
                            "code": str(code),
                        },
                    },
                    code,
                )

    do_GET = do_POST = do_DELETE = run

    def _retired(self, match, selector):
        registry = self.server.fleet
        if (
            "?" in self.path
            or selector
            or "X-Api-Key" in self.headers
            or "Authorization" in self.headers
        ):
            raise Invalid(400, "回收操作不能附带其他请求参数。")
        if match is None and self.command == "GET":
            self.body(0)
            if self.path == "/control/slots/placements":
                return self.reply(registry.placements())
            return self.reply({"data": registry.trash()})
        if match is None or self.command != "POST":
            raise Invalid(404, "找不到这项操作。")
        identity, action = match[1], match[2]
        if identity == "slot1" or not ID.fullmatch(identity):
            raise Invalid(400, "槽位编号无效。")
        data = json.loads(
            self.body(512).decode("utf-8"), object_pairs_hook=unique_fields
        )
        if not isinstance(data, dict) or data.get("confirm") is not True:
            raise Invalid(400, "操作前需要明确确认。")
        if action == "/delete" and set(data) == {"confirm"}:
            # A legacy controller request cannot issue a recovery proof.
            return self.reply(registry.retire(registry.select(identity)))
        expires = data.pop("expires_ms", None)
        if type(expires) is not int:
            raise Invalid(400, "需要有效的操作截止时间。")
        remaining = expires - time.time_ns() // 1_000_000
        if not 0 < remaining <= 25_000:
            raise Invalid(409, "操作已超时或时钟不一致，请刷新后重试。")
        deadline = time.monotonic() + remaining / 1000
        if action == "/restore":
            if set(data) != {"confirm", "revision", "binding"}:
                raise Invalid(400, "恢复参数无效。")
            return self.reply(
                registry.restore(
                    identity, revision=data["revision"], binding=data["binding"], deadline=deadline
                )
            )
        if set(data) != {"confirm", "binding"} or data["binding"] is None:
            raise Invalid(400, "回收参数无效。")
        return self.reply(
            registry.retire(registry.select(identity), binding=data["binding"], deadline=deadline)
        )

    def control(self, path, query):
        fleet = self.server.fleet
        match = re.fullmatch(r"/control/slots/(slot[0-9]*)(/.*)", path)
        selector = session_header(
            self.headers,
            self.command == "POST"
            and match is not None
            and match[2] in INFERENCE_PATHS,
        )
        if hasattr(fleet, "trash") and (
            path == "/control/slots/trash"
            or (path == "/control/slots/placements" and hasattr(fleet, "placements"))
            or (match is not None and match[2] in ("/delete", "/restore"))
        ):
            return self._retired(match, selector)
        if path == "/control/slots" and self.command == "GET":
            if query == "view=ready":
                # The gateway's periodic scan needs only a generation and
                # binding ID. Keep management sidecars off this hot path.
                fields = ("id", "state", "proxy_id", "since")
                rows = [
                    {key: row[key] for key in fields}
                    for row in fleet.public()
                    if row["state"] == "ready"
                ]
                return self.reply({"data": rows})
            return self.reply({"data": fleet.admin_slots()})
        if path == "/control/slots" and self.command == "POST":
            data = json.loads(self.body(4096))
            if not isinstance(data, dict):
                raise Invalid(400, "需要对象。")
            if hasattr(fleet, "reserve_slot"):
                m = fleet.reserve_slot(data)
            else:
                if (
                    data.get("runtime_type", "docker") != "docker"
                    or data.get("node_id", "local") != "local"
                    or "machine" in data
                ):
                    raise Invalid(400, "此控制器不支持指定的部署位置。")
                m = fleet.add(
                    data.get("name"),
                    data.get("mode"),
                    data.get("upstream_key"),
                    reserve=True,
                    first=data.get("first", 1),
                    proxy_id=data.get("proxy_id"),
                    proxy_url=data.get("proxy_url"),
                    proxy_expect=data.get("proxy_expect"),
                )
            return self.reply({**m.public(), "reservation_id": m.reservation_id}, 202)
        if not match:
            raise Invalid(404, "找不到这项操作。")
        action = match[2]
        # Private two-phase creation. A reservation is invisible to /v1 and
        # cannot start a VM until the gateway has issued its own native key.
        if action in ("/commit", "/abort") and self.command == "POST":
            data = json.loads(self.body(4096) or b"{}")
            if not isinstance(data, dict):
                raise Invalid(400, "需要对象。")
            m = fleet.finish(
                match[1],
                action == "/commit",
                data.get("reservation_id"),
                data.get("upstream_key"),
                retry=data.get("retry") is True,
            )
            return self.reply(m.public() if m else {}, 202)
        m = fleet.select(match[1])
        if action.startswith("/v1/"):
            return self.forward(m, action, query, selector)
        if action == "/snapshot" and self.command == "GET":
            return self.reply({"report": m.offline_usage()})
        if action == "/proxy" and self.command == "GET":
            # The gateway's lazy egress guard reads the binding here. This is
            # a control route: it never reaches the browser or the guest.
            return self.reply(
                {
                    "proxy_id": m.spec.get("proxy_id"),
                    "proxy_url": m.spec.get("proxy_url"),
                    "proxy_expect": m.spec.get("proxy_expect", ""),
                }
            )
        if self.command != "POST":
            raise Invalid(404, "找不到这项操作。")
        if action == "/management":
            if "?" in self.path or selector:
                raise Invalid(400, "管理备注不能携带查询参数或会话标识。")
            data = json.loads(
                self.body(MANAGEMENT_LIMIT).decode("utf-8"),
                object_pairs_hook=unique_fields,
            )
            return self.reply(fleet.set_management(m, data))
        data = json.loads(self.body(4096) or b"{}")
        if not isinstance(data, dict):
            raise Invalid(400, "需要对象。")
        if action == "/ticket":
            if m.state != "ready":
                raise Invalid(409, "槽位尚未就绪。")
            return self.reply({"ticket": self.server.ticket(m)})
        if action == "/start":
            m.start(data.get("upstream_key"))
        elif action == "/stop":
            if data.get("confirm") is not True:
                raise Invalid(400, "关机前需要确认。")
            m.stop()
        elif action == "/proxy":
            m = self.server.fleet.set_proxy(
                match[1],
                data.get("proxy_id"),
                data.get("proxy_url"),
                data.get("proxy_expect"),
            )
        else:
            raise Invalid(404, "找不到这项操作。")
        return self.reply(m.public(), 202)

    @contextlib.contextmanager
    def scheduled_connection(self, machine, expected):
        with machine.connection(http=True) as pool:
            # This lease pins the worker generation. Don't keep the
            # machine lock across the relay or wait for any other client.
            with machine.lock:
                if (
                    machine.active != 1
                    or machine.state != "ready"
                    or machine.spec["mode"] != "native"
                    or self.path != f"/control/slots/{machine.spec['id']}/v1/quota"
                    or expected != (machine.since, machine.spec.get("proxy_id"))
                ):
                    raise Invalid(409, "槽位正在使用或状态已变更。")
            yield pool

    def forward(self, m, path, query, selector):
        if not ROUTES[self.command].fullmatch(path):
            raise Invalid(404, "找不到接口。")
        if path in ("/v1/capacity", "/v1/dispatch") and m.spec.get("mode") != "native":
            raise Invalid(404, "找不到接口。")
        policy = []
        if self.command == "POST" and path in INFERENCE_PATHS:
            policy = self.headers.get_all("X-Orbit-Admission", [])
            if policy and (
                len(policy) != 1 or not re.fullmatch(r"[!-~]{1,3072}", policy[0])
            ):
                raise Invalid(400, "并发策略格式无效。")
        if path == "/v1/runtime":
            info = m.public()
            media = info["mode"] != "deepseek"
            native = info["mode"] == "native"
            info["capabilities"] = {
                "protocols": sorted(INFERENCE_PATHS),
                "input": ["text", "image", "pdf", "text_document"]
                if media
                else ["text"],
                # A native guest validates provider references without
                # resolving them itself. The public Rust listener decides
                # separately whether remote images can be materialized.
                "inline_only": not native,
                "claude_file_id": native,
                "https_pdf_reference": native,
                "legacy_chat_functions": True,
                "tool_result_media": ["inline_image"] if media else [],
                "max_request_bytes": INFERENCE_LIMIT,
                "max_attachment_bytes": 24 * 1024 * 1024 if media else 0,
                "max_image_base64_bytes": 10_000_000 if media else 0,
                "max_attachments": 100 if media else 0,
                "stream": True,
                "client_tools": True,
                "max_tools": 256,
                "max_generation_options_bytes": 96 * 1024,
                "max_options_with_tools_bytes": 2 * 1024 * 1024,
                "parallel_tools": True,
                "model_backend": "offline" if info["mode"] == "demo" else "provider",
                "token_counts": "local_estimate",
                "idle_timeout_seconds": 180,
                "turn_timeout_seconds": 900,
            }
            return self.reply(info)
        control = path in ADMIN_PATHS
        expected = None
        if control:
            if self.headers.get_all("Sec-Fetch-Site", []) not in (
                [],
                ["same-origin"],
                ["none"],
            ):
                raise Invalid(403, "仅接受同源访问。")
            if "?" in self.path or selector or "X-VM2API-Pool" in self.headers:
                raise Invalid(400, "控制请求不能携带查询参数或路由选择器。")
            if self.command == "POST":
                data = self.body(LOGIN_CODE_BODY if path == "/v1/login/code" else 4096)
                expected = check_control_body(path, data)
                if expected is not None:
                    # Fail closed on older guests. No host metadata leaves
                    # the controller, and no untrusted headers select this mode.
                    data = b'{"refresh":true,"scheduled":true}'
            else:
                self.body(0)
                data = None
        else:
            limit = INFERENCE_LIMIT if path in INFERENCE_PATHS else LIMIT
            data = self.body(limit) if self.command == "POST" else None
        headers = {
            "x-api-key": m.spec["key"],
            "Content-Type": "application/json",
            **selector,
        }
        if self.command == "POST" and path == "/v1/responses":
            # This is a private formatting preference. Do not copy arbitrary
            # client headers or change the validated request sent to the CLI.
            headers["X-Orbit-Responses"] = "vm2api"
        if policy:
            headers["X-Orbit-Admission"] = policy[0]
        target = path + ("?" + query if query else "")
        lease = (
            m.connection(http=True)
            if expected is None
            else self.scheduled_connection(m, expected)
        )
        if path == "/v1/dispatch":
            with lease as pool:
                generation = m.begin_dispatch(self.command == "POST")
                with pool.response(self.command, target, data, headers) as response:
                    record = dispatch_record(read_snapshot(response))
                if self.command == "POST":
                    requested = dispatch_record(data)
                    if (
                        requested["enabled"] != record["enabled"]
                        or requested["revision"] + 1 != record["revision"]
                    ):
                        raise Invalid(502, "接单状态未确认，请刷新后重试。")
                m.finish_dispatch(generation, record)
            return self.reply(record)
        if self.command == "GET" and path in SNAPSHOTS:
            # Release the read lease *before* replying. A leader may request
            # an idle-only refresh as soon as the last cached byte arrives.
            with lease as pool, pool.response("GET", target, data, headers) as response:
                raw = read_snapshot(response)
            if path == "/v1/capacity":
                return self.reply(capacity_reply(raw))
            return self.reply(
                subscription_reply(raw) if path == "/v1/subscription" else raw
            )
        with (
            lease as pool,
            pool.response(self.command, target, data, headers) as response,
        ):
            if control and not 200 <= response.status < 300:
                # Never reflect diagnostics from the signed-in environment.
                message = (
                    "未能完成槽内登录操作。"
                    if path in LOGIN_PATHS
                    else "未能完成槽内控制操作。"
                )
                raise Invalid(response.status, message)
            # A close-delimited SSE response cannot distinguish guest failure
            # from success at EOF. Decode the authenticated guest framing, then
            # frame each available block anew for the Rust HTTP/1.1 client.
            chunked = (
                path in INFERENCE_PATHS
                and self.request_version == "HTTP/1.1"
                and response.chunked
            )
            if chunked:
                self.protocol_version = "HTTP/1.1"
                self.close_connection = True
            self.send_response(response.status)
            if chunked:
                self.send_header("Connection", "close")
                self.send_header("Transfer-Encoding", "chunked")
            sessions = response.headers.get_all("X-Session-ID", [])
            if not control and len(sessions) == 1 and SESSION_ID.fullmatch(sessions[0]):
                self.send_header("X-Session-ID", sessions[0])
            if path in INFERENCE_PATHS:
                if policy and response.status == 200 and m.spec.get("mode") == "native":
                    limits = response.headers.get_all("X-Orbit-Turn-Limit", [])
                    if len(limits) == 1 and re.fullmatch(
                        r"(?:[1-9]|1[0-2])", limits[0]
                    ):
                        self.send_header("X-Orbit-Turn-Limit", limits[0])
                modes = response.headers.get_all("X-Orbit-History", [])
                if len(modes) == 1 and modes[0] in (
                    "new",
                    "warm",
                    "resumed",
                    "imported",
                    "tool",
                ):
                    self.send_header("X-Orbit-History", modes[0])
                if response.status in (409, 410):
                    self.send_header("X-Should-Retry", "false")
            for k in (
                "Content-Type",
                "Content-Length",
                "X-Request-ID",
                "X-Accel-Buffering",
            ):
                if k in response.headers and not (control and k == "X-Request-ID"):
                    self.send_header(k, response.headers[k])
            self.end_headers()
            # read1 returns the first available bytes, even for a single
            # partial text delta. Do not wait to fill a buffer or for EOF.
            while chunk := response.read1(65536):
                if chunked:
                    chunk = b"%x\r\n" % len(chunk) + chunk + b"\r\n"
                self.wfile.write(chunk)
                self.wfile.flush()
            # On a read error or premature EOF, close without a zero chunk.
            # An interrupted stream must reach the gateway as a read error.
            if chunked and response.isclosed() and response.chunk_left is None:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

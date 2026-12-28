"""Per-guest session index. Only the official CLI writes durable transcripts.

The gateway lock serializes all access to this connection. A guest-wide file
lock excludes a second gateway for the same mode. Never persist command lines,
credentials, prompts, tool arguments or replies in this index.
"""

import contextlib
import fcntl
import hashlib
import os
import re
import shutil
import sqlite3
import stat
import uuid
from pathlib import Path

from meter import private_connection
from runtime import Failure
from schema import DEEPSEEK_MODEL, INFERENCE_PATHS, MODEL_PATTERN, plain_conversation

_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    owner BLOB NOT NULL,
    version INTEGER NOT NULL,
    phase TEXT NOT NULL,
    created INTEGER NOT NULL,
    last_use INTEGER NOT NULL,
    name TEXT NOT NULL,
    model TEXT NOT NULL,
    tokens INTEGER NOT NULL,
    route TEXT NOT NULL,
    profile TEXT NOT NULL,
    affinity TEXT,
    prefix TEXT NOT NULL,
    response_id TEXT,
    turns INTEGER NOT NULL,
    can_chat INTEGER NOT NULL,
    resumes INTEGER NOT NULL,
    receipt TEXT,
    first_ms REAL,
    elapsed_ms REAL
);
CREATE INDEX IF NOT EXISTS recent_by_owner ON conversations(owner, last_use DESC, id DESC);
CREATE INDEX IF NOT EXISTS by_history ON conversations(owner, prefix, profile, route);
CREATE UNIQUE INDEX IF NOT EXISTS by_response ON conversations(owner, response_id)
WHERE response_id IS NOT NULL;
PRAGMA user_version = 1;
COMMIT;
"""
# This is the only durable record of lifecycle transitions. A previous result
# can be accepted exactly once, and only by the process waiting for that call.
_INSERT = """
INSERT INTO conversations
(id, owner, version, phase, created, last_use, name, model, tokens, route, profile, affinity,
prefix, visible_prefix, latest_signed_prefix, scope_digest, loaded_mask, response_id, turns, can_chat, resumes, receipt, first_ms, elapsed_ms)
VALUES (:id,:owner,:version+1,:phase,:created,:last_use,:name,:model,:tokens,
:route,:profile,:affinity,:prefix,:visible_prefix,:latest_signed_prefix,:scope_digest,:loaded_mask,:response_id,:turns,:can_chat,:resumes,:receipt,:first_ms,:elapsed_ms)
ON CONFLICT(id) DO NOTHING
"""
_UPDATE = """
UPDATE conversations SET
    version=version+1, phase=:phase, last_use=:last_use, profile=:profile,
    tokens=:tokens, prefix=:prefix, visible_prefix=:visible_prefix, scope_digest=:scope_digest,
    latest_signed_prefix=:latest_signed_prefix, loaded_mask=:loaded_mask,
    response_id=:response_id, turns=:turns, can_chat=:can_chat,
    resumes=:resumes, receipt=:receipt, first_ms=:first_ms, elapsed_ms=:elapsed_ms
WHERE id=:id AND owner=:owner AND version=:version AND phase=:before
    AND profile=:expected_profile AND route=:route AND model=:model
    AND (:expected_profile=:profile OR (
        phase='waiting_tool' AND :phase='delivering' AND route='/v1/messages'
        AND affinity IS :affinity AND scope_digest IS :scope_digest))
"""
_BROKEN = (
    "history_unavailable",
    "turn_interrupted",
    "tool_interrupted",
    "tool_timeout",
)
_PROCESSES = ("running", "waiting_tool", "delivering")
_SELECT = "SELECT * FROM conversations WHERE owner=? AND id=?"
_ERROR = "History storage unavailable. No inference has been retried."
# Only new private workspaces get this empty marker. Older workspaces can
# contain either TTL in a CLI transcript that Orbit must not read or edit.
_CLI_CACHE = ".orbit-cli-cache-v1"


def _tag(owner):
    return hashlib.sha256(b"slot-history-v1\0" + owner.encode()).digest()


def _session(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _directory(path, *, create=False):
    if create:
        path.mkdir(exist_ok=True, mode=0o700)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("Expected a private session directory (0700)")
    return path


def _blocked(phase):
    if phase in ("tool_interrupted", "tool_timeout"):
        return Failure(
            409,
            "Tool handoff interrupted or expired. Check the external result before taking further action. Do not replay it.",
        )
    if phase == "history_unavailable":
        return Failure(
            409, "Original CLI history unavailable. No new conversation was started."
        )
    if phase == "turn_interrupted":
        return Failure(
            409,
            "Previous turn interrupted. Check the last result before starting a new conversation.",
        )
    return Failure(409, "Session is busy or unavailable")


def _verified(row):
    """Validate persisted selectors before any of them reach a path or argv."""
    if not (
        _session(row["id"])
        and row["route"] in INFERENCE_PATHS
        and isinstance(row["model"], str)
        and (MODEL_PATTERN.fullmatch(row["model"]) or row["model"] == DEEPSEEK_MODEL)
        and re.fullmatch("[a-f0-9]{64}", row["profile"])
        and (
            row["loaded_mask"] is None
            or (isinstance(row["loaded_mask"], bytes) and len(row["loaded_mask"]) == 32)
        )
        and (row["affinity"] is None or re.fullmatch("[a-f0-9]{64}", row["affinity"]))
        and (row["prefix"] == "" or re.fullmatch("[a-f0-9]{64}", row["prefix"]))
        and (
            row["visible_prefix"] is None
            or re.fullmatch("[a-f0-9]{64}", row["visible_prefix"])
        )
        and (
            row["latest_signed_prefix"] is None
            or re.fullmatch("[a-f0-9]{64}", row["latest_signed_prefix"])
        )
        and (
            row["scope_digest"] is None
            or re.fullmatch("[a-f0-9]{64}", row["scope_digest"])
        )
        and (
            not row["response_id"]
            or re.fullmatch("resp_[a-f0-9]{32}", row["response_id"])
        )
        and (not row["receipt"] or re.fullmatch("req_[a-f0-9]{32}", row["receipt"]))
        and isinstance(row["name"], str)
        and len(row["name"]) <= 48
        and all(c.isprintable() for c in row["name"])
        and row["phase"] in (*_BROKEN, *_PROCESSES, "ready")
        and (row["phase"] != "ready" or (row["prefix"] and row["turns"] > 0))
        and row["can_chat"] in (0, 1)
        and all(
            type(row[k]) is int and row[k] >= 0
            for k in ("turns", "resumes", "last_use", "created", "tokens", "version")
        )
        and 0 < row["tokens"] <= 1_000_000
        and row["version"] > 0
    ):
        raise Failure(503, _ERROR)
    return row


def _plain(row):
    # Older releases set can_chat=0 for every OpenAI request. Re-evaluate
    # those rows by exact profile without importing or rewriting transcripts.
    return bool(
        row["can_chat"] or row["route"] != "/v1/messages"
    ) and plain_conversation(row["route"], row["model"], row["profile"])


def _cold_description(row):
    _verified(row)
    reason = None if row["phase"] == "ready" else row["phase"]
    can_chat = _plain(row)
    return {
        "id": row["id"],
        "name": row["name"] or "cc-" + row["id"][:8],
        "model": row["model"],
        "max_tokens": row["tokens"],
        "path": row["route"],
        "turns": row["turns"],
        "created_ms": row["created"],
        "last_use_ms": row["last_use"],
        "first_ms": row["first_ms"],
        "elapsed_ms": row["elapsed_ms"],
        "state": "interrupted" if reason else "archived",
        "reason": reason,
        "pid": None,
        "standby": False,
        "warm": False,
        "saved": not reason,
        "can_chat": can_chat,
        "can_resume_probe": can_chat and not reason,
        "resume_count": row["resumes"],
        "expires_in": None,
        "last_request_id": row["receipt"],
    }


def _storage(fn):
    def checked(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Failure as exc:
            if exc.code == 503:
                self.errors += 1
            raise
        except (OSError, sqlite3.Error, TypeError, OverflowError, ValueError):
            self.errors += 1
            raise Failure(503, _ERROR) from None

    return checked


class Archive:
    def __init__(self, root, mode):
        if mode not in ("live", "deepseek", "demo"):
            raise ValueError("Invalid history mode")
        root = Path(root).absolute()
        root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root = _directory(root, create=True)
        folder = self.folder = _directory(self.root / mode, create=True)
        self.workspaces = _directory(folder / "workspaces", create=True)
        self.mode = mode
        self.errors = 0
        self.conn = None
        self.fd = os.open(
            folder / "service.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        try:
            lock = os.fstat(self.fd)
            if (
                not stat.S_ISREG(lock.st_mode)
                or lock.st_uid != os.getuid()
                or lock.st_nlink != 1
                or stat.S_IMODE(lock.st_mode) != 0o600
            ):
                raise ValueError("Invalid history lease")
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            db = self.conn = private_connection(folder / "index.sqlite3", timeout=2)
            db.create_function("fold", 1, str.casefold, deterministic=True)
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("Unsupported session history format")
            if version == 0:
                db.executescript(_SCHEMA)
            columns = {r[1] for r in db.execute("PRAGMA table_info(conversations)")}
            if "affinity" not in columns:
                # Nullable, additive v1 extension. Old clients still have
                # unlabelled records and can continue using their UUIDs.
                db.execute("ALTER TABLE conversations ADD COLUMN affinity TEXT")
            if "visible_prefix" not in columns:
                db.execute("ALTER TABLE conversations ADD COLUMN visible_prefix TEXT")
            if "latest_signed_prefix" not in columns:
                db.execute(
                    "ALTER TABLE conversations ADD COLUMN latest_signed_prefix TEXT"
                )
            if "scope_digest" not in columns:
                db.execute("ALTER TABLE conversations ADD COLUMN scope_digest TEXT")
            if "loaded_mask" not in columns:
                # Up to 256 declared tools. No tool names or results at rest.
                db.execute("ALTER TABLE conversations ADD COLUMN loaded_mask BLOB")
            # Additive v1 extensions. If an older gateway advances a transcript,
            # its old public digest must no longer select that conversation.
            db.executescript("""
                CREATE INDEX IF NOT EXISTS by_visible_history ON
                    conversations(visible_prefix,owner,profile,route)
                    WHERE visible_prefix IS NOT NULL;
                CREATE TRIGGER IF NOT EXISTS clear_old_visibility AFTER UPDATE OF prefix ON conversations
                    WHEN NEW.prefix != OLD.prefix AND NEW.visible_prefix = OLD.visible_prefix
                    BEGIN UPDATE conversations SET visible_prefix=NULL WHERE id=NEW.id; END;
                CREATE INDEX IF NOT EXISTS by_latest_signed_history ON
                    conversations(latest_signed_prefix,owner,profile,route)
                    WHERE latest_signed_prefix IS NOT NULL;
                CREATE TRIGGER IF NOT EXISTS clear_old_latest_signed AFTER UPDATE OF prefix ON conversations
                    WHEN NEW.prefix != OLD.prefix AND NEW.latest_signed_prefix = OLD.latest_signed_prefix
                    BEGIN UPDATE conversations SET latest_signed_prefix=NULL WHERE id=NEW.id; END;
                CREATE TABLE IF NOT EXISTS history_inputs (
                    owner BLOB NOT NULL, fingerprint TEXT NOT NULL, session TEXT NOT NULL,
                    PRIMARY KEY(owner,fingerprint,session)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS inputs_by_session ON history_inputs(session);
                CREATE TRIGGER IF NOT EXISTS remove_history_inputs AFTER DELETE ON conversations
                    BEGIN DELETE FROM history_inputs WHERE session=OLD.id; END;
                CREATE TABLE IF NOT EXISTS history_echoes (
                    binding TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    exact TEXT NOT NULL, visible TEXT, latest TEXT,
                    settled INTEGER NOT NULL, session TEXT NOT NULL,
                    PRIMARY KEY(binding, fingerprint, session)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS echoes_by_session ON history_echoes(session);
                CREATE TRIGGER IF NOT EXISTS remove_echoes AFTER DELETE ON conversations
                    BEGIN DELETE FROM history_echoes WHERE session=OLD.id; END;
                CREATE TRIGGER IF NOT EXISTS advance_echoes AFTER UPDATE OF prefix ON conversations
                    WHEN NEW.prefix != OLD.prefix
                    BEGIN DELETE FROM history_echoes WHERE session=OLD.id; END;
            """)
            # After a crash we can prove only fully committed, idle turns.
            # A previous tool may have run externally even if it has no reply.
            db.execute("""UPDATE conversations SET version=version+1,
                phase=CASE phase WHEN 'running' THEN 'turn_interrupted' ELSE 'tool_interrupted' END
                WHERE phase IN ('running','waiting_tool','delivering')""")
        except BaseException:
            self.close()
            raise

    def close(self):
        try:
            if self.conn is not None:
                self.conn.close()
                self.conn = None
        finally:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None

    def _db(self):
        if self.conn is None:
            raise Failure(503, "History is closed")
        return self.conn

    def _workspace(self, owner, sid, *, create=False):
        if not _session(sid):
            raise Failure(409, "Unknown session")
        # The path is derived locally; no path is ever taken from a request or database.
        for directory in (self.root, self.folder, self.workspaces):
            _directory(directory)
        parent = _directory(self.workspaces / _tag(owner).hex()[:24], create=create)
        path = parent / sid
        if create:
            path.mkdir(mode=0o700)
        return _directory(path)

    @_storage
    def new_workspace(self, owner, sid):
        path = self._workspace(owner, sid, create=True)
        if self.mode == "live":
            (path / _CLI_CACHE).touch(mode=0o600, exist_ok=False)
        return path

    def verify_workspace(self, owner, sid):
        try:
            workspace = self._workspace(owner, sid)
            if self.mode != "live":
                config = workspace / "config"
                if os.path.lexists(config):
                    _directory(config)
            return workspace
        except (OSError, ValueError):
            raise _blocked("history_unavailable") from None

    @_storage
    def seek(self, owner, req, prefix):
        """Never select an arbitrary transcript when two histories match."""
        # A single OR across these indexes can scan every conversation for
        # this owner under the gateway lock. Seek each exact key and de-dupe
        # IDs before checking ambiguity, including any client presentation.
        binding = getattr(req, "echo_binding", None)
        keys = (
            ("response_id",)
            if req.previous_id
            else ("prefix", "visible_prefix", "latest_signed_prefix")
        )
        scope = """c.owner=:owner AND c.profile=:profile AND c.route=:route
                   AND (:affinity IS NULL OR c.affinity=:affinity)"""
        lookups = [
            f"SELECT c.id FROM conversations c WHERE c.{key}=:value AND {scope}"
            for key in keys
        ]
        if binding and not req.previous_id:
            lookups.append(f"""SELECT c.id FROM history_echoes e
                CROSS JOIN conversations c ON c.id=e.session
                WHERE e.binding=:binding AND e.fingerprint=:value AND {scope}""")
        rows = (
            self._db()
            .execute(
                " UNION ".join(lookups) + " LIMIT 2",
                {
                    "owner": _tag(owner),
                    "value": req.previous_id or prefix,
                    "binding": binding,
                    "profile": req.profile,
                    "route": req.path,
                    "affinity": req.affinity,
                },
            )
            .fetchall()
        )
        if len(rows) > 1:
            raise Failure(
                409, "Multiple sessions match this history. Supply X-Session-ID."
            )
        return rows[0][0] if rows else None

    @_storage
    def echo_view(self, sid, binding, prefix):
        """Return the matched chain plus its post-tool presentation, if any."""
        rows = self._db().execute(
            """SELECT fingerprint,exact,visible,latest,settled FROM history_echoes
            WHERE session=? AND binding=?""",
            (sid, binding),
        )
        matched = settled = None
        for key, exact, visible, latest, final in rows:
            if key == prefix:
                matched = (exact, visible, latest)
            if final:
                settled = (exact, visible, latest)
        return matched, settled if matched and matched != settled else None

    @_storage
    def echo_inputs(self, sid):
        return {
            row[0]
            for row in self._db().execute(
                "SELECT COALESCE(visible,exact) FROM history_echoes WHERE session=?",
                (sid,),
            )
        }

    @_storage
    def timed_out_tool(self, owner, req, prefix):
        """Find a never-delivered handoff without opening its workspace."""
        sid = self.seek(owner, req, prefix)
        if not sid and req.tool_echo and req.tool_echo[0][0] != prefix:
            sid = self.seek(owner, req, req.tool_echo[0][0])
        if not sid:
            return None
        row = _verified(self._db().execute(_SELECT, (_tag(owner), sid)).fetchone())
        if (
            row["phase"] == "tool_timeout"
            and row["scope_digest"] == req.scope_digest
            and row["affinity"] == req.affinity
            and row["tokens"] == req.tokens
        ):
            return sid
        return None

    @_storage
    def check_input(self, owner, fingerprint, affinity):
        """A retry can change configuration or omit its external session label."""
        if (
            self._db()
            .execute(
                """SELECT 1 FROM history_inputs h JOIN conversations c ON c.id=h.session
                WHERE h.owner=? AND h.fingerprint=? AND c.owner=h.owner
                AND (? IS NULL OR c.affinity IS NULL OR c.affinity=?) LIMIT 1""",
                (_tag(owner), fingerprint, affinity, affinity),
            )
            .fetchone()
        ):
            raise Failure(
                409,
                "This turn was already submitted. Check its reply before continuing.",
            )

    @_storage
    def check_import(self, owner, req, prefix, visible):
        """Do not turn an interrupted or pending input into a new conversation."""
        # As in seek(), probe each history index separately under the gateway
        # lock. Keep one shared scope check and the former by_history scan
        # order for the error reported when several blocked histories match.
        row = (
            self._db()
            .execute(
                """SELECT phase FROM (
                    SELECT rowid AS seq,* FROM conversations WHERE prefix IN (:prefix,:visible)
                    UNION ALL SELECT rowid,* FROM conversations WHERE visible_prefix=:visible
                    UNION ALL SELECT rowid,* FROM conversations WHERE latest_signed_prefix=:prefix
                    UNION ALL SELECT c.rowid,c.* FROM history_echoes e
                        CROSS JOIN conversations c ON c.id=e.session
                        WHERE e.fingerprint=:prefix AND e.binding=:binding
                )
                WHERE owner=:owner AND route=:route AND phase!='ready'
                    AND scope_digest IS :scope
                    AND (:affinity IS NULL OR affinity IS NULL OR affinity=:affinity)
                ORDER BY prefix,profile,seq LIMIT 1""",
                {
                    "owner": _tag(owner),
                    "route": req.path,
                    "prefix": prefix,
                    "visible": visible,
                    "binding": req.echo_binding,
                    "scope": req.scope_digest,
                    "affinity": req.affinity,
                },
            )
            .fetchone()
        )
        if row:
            raise _blocked(row[0])

    @_storage
    def lookup(self, owner, sid):
        row = self._db().execute(_SELECT, (_tag(owner), sid)).fetchone()
        if row is None:
            raise Failure(409, "Session expired, busy or unknown")
        _verified(row)
        if row["phase"] != "ready":
            raise _blocked(row["phase"])
        return row

    @_storage
    def restore(self, slot, row):
        if row["owner"] != _tag(slot.owner) or row["phase"] != "ready":
            raise Failure(409, "Session changed. Reload before continuing.")
        try:
            slot.root = self.verify_workspace(slot.owner, row["id"])
        except Failure:
            self._db().execute(
                """UPDATE conversations SET phase='history_unavailable',
                version=version+1 WHERE owner=? AND id=? AND phase='ready' AND version=?""",
                (_tag(slot.owner), row["id"], row["version"]),
            )
            raise
        slot.id = row["id"]
        if self.mode == "live":
            try:
                marker = (slot.root / _CLI_CACHE).lstat()
            except FileNotFoundError:
                slot.legacy_cache = True
            else:
                slot.legacy_cache = not (
                    stat.S_ISREG(marker.st_mode)
                    and marker.st_uid == os.getuid()
                    and marker.st_size == 0
                    and marker.st_nlink == 1
                )
        slot.version = row["version"]
        slot.phase = "ready"
        slot.name = row["name"]
        slot.prefix = row["prefix"]
        slot.visible_prefix = row["visible_prefix"]
        slot.latest_signed_prefix = row["latest_signed_prefix"]
        slot.scope_digest = row["scope_digest"]
        slot.loaded_mask = row["loaded_mask"]
        slot.profile = row["profile"]
        slot.affinity = row["affinity"]
        slot.path = row["route"]
        slot.turns = row["turns"]
        slot.tokens = row["tokens"]
        slot.model = row["model"]
        slot.can_chat = _plain(row)
        slot.created = row["created"]
        slot.last_use = row["last_use"]
        slot.response_id = row["response_id"]
        slot.resume_count = row["resumes"]
        slot.last_request_id = row["receipt"]

    @_storage
    def write(
        self,
        slot,
        phase,
        *,
        timeout_source=None,
        alternates=(),
        echoes=(),
        search_from=None,
        batch=None,
    ):
        # Only the transition writing a new user turn may insert a row.
        expected = {
            "running": ("ready", "new"),
            "delivering": ("waiting_tool",),
            "ready": ("running", "delivering"),
            "waiting_tool": ("running", "delivering"),
        }
        if slot.phase not in expected[phase] or (slot.version == 0) != (
            slot.phase == "new"
        ):
            raise Failure(409, "Invalid session transition")
        fields = {
            "id": slot.id,
            "owner": _tag(slot.owner),
            "before": slot.phase,
            "phase": phase,
            "version": slot.version,
            "created": slot.created,
            "last_use": slot.last_use,
            "name": slot.name,
            "model": slot.model,
            "tokens": slot.tokens,
            "route": slot.path,
            "profile": slot.profile,
            "expected_profile": search_from
            if search_from is not None
            else slot.profile,
            "affinity": slot.affinity,
            "prefix": slot.prefix,
            "visible_prefix": slot.visible_prefix,
            "latest_signed_prefix": slot.latest_signed_prefix,
            "scope_digest": slot.scope_digest,
            "loaded_mask": slot.loaded_mask,
            "response_id": slot.response_id,
            "turns": slot.turns,
            "can_chat": int(slot.can_chat),
            "resumes": slot.resume_count,
            "receipt": slot.last_request_id,
            "first_ms": slot.first_ms,
            "elapsed_ms": slot.elapsed_ms,
        }
        # A stale worker must never insert a row after an explicit release.
        statement = _UPDATE if slot.version else _INSERT
        db = self._db()
        # An ordinary tool delivery has no input_digest. A synchronized
        # client ID replacement does: commit it before publishing to MCP.
        reserve = phase in ("running", "delivering") and slot.input_digest is not None
        if batch and phase != "waiting_tool":
            raise Failure(409, "Invalid tool handoff transition")
        unique_batch = False
        atomic = reserve or echoes or batch
        if atomic:
            db.execute("BEGIN IMMEDIATE")
        try:
            if reserve and phase == "delivering":
                self.check_input(slot.owner, slot.input_digest, slot.affinity)
            if db.execute(statement, fields).rowcount != 1:
                raise Failure(409, "Session changed. Reload before continuing.")
            if reserve:
                # A timeout can seed one new conversation. Its reservation
                # belongs to the source and outlives a released child.
                saved = db.execute(
                    "INSERT OR IGNORE INTO history_inputs VALUES (?,?,?)",
                    (fields["owner"], slot.input_digest, timeout_source or slot.id),
                )
                if timeout_source and saved.rowcount != 1:
                    raise Failure(409, "This handoff has already been imported")
                for alternate in alternates:
                    db.execute(
                        "INSERT OR IGNORE INTO history_inputs VALUES (?,?,?)",
                        (fields["owner"], alternate, slot.id),
                    )
            if batch:
                # Reuse the owner-scoped, session-lifetime input index. Only a
                # digest is retained. This deliberately includes retired claims
                # and sessions whose callers have never submitted a result.
                unique_batch = (
                    db.execute(
                        "SELECT 1 FROM history_inputs WHERE owner=? AND fingerprint=? LIMIT 1",
                        (fields["owner"], batch),
                    ).fetchone()
                    is None
                )
                db.execute(
                    "INSERT OR IGNORE INTO history_inputs VALUES (?,?,?)",
                    (fields["owner"], batch, slot.id),
                )
            if echoes:
                db.executemany(
                    "INSERT INTO history_echoes VALUES (?,?,?,?,?,?,?)",
                    ((*echo, slot.id) for echo in echoes),
                )
            if atomic:
                db.execute("COMMIT")
        except BaseException:
            if atomic and db.in_transaction:
                db.execute("ROLLBACK")
            raise
        slot.phase = phase
        slot.version += 1
        return unique_batch

    @_storage
    def interrupt(self, slot, reason=None):
        if slot.phase not in _PROCESSES or self.conn is None:
            return
        if reason is None:
            reason = (
                "tool_interrupted"
                if slot.phase != "running" or slot.pending
                else "turn_interrupted"
            )
        if reason not in _BROKEN:
            raise ValueError("Invalid interruption")
        self.conn.execute(
            """UPDATE conversations SET phase=?,version=version+1
            WHERE owner=? AND id=? AND phase=? AND version=?""",
            (reason, _tag(slot.owner), slot.id, slot.phase, slot.version),
        )
        slot.phase = reason
        slot.version += 1

    @_storage
    def forget(self, owner, sid):
        if not _session(sid):
            raise Failure(404, "Unknown session")
        removed = (
            self._db()
            .execute(
                "DELETE FROM conversations WHERE owner=? AND id=?", (_tag(owner), sid)
            )
            .rowcount
        )
        return bool(removed)

    def remove_workspace(self, owner, sid):
        # Only a never-used blank or an explicit session DELETE gets here.
        # Never follow a redirected workspace, or touch the CLI's native profile.
        with contextlib.suppress(OSError, ValueError):
            shutil.rmtree(self._workspace(owner, sid))

    @_storage
    def cold_page(self, owner, exclude, needle, offset, limit):
        where = "owner=?"
        args = [_tag(owner)]
        if exclude:
            where += " AND id NOT IN (" + ",".join("?" for _ in exclude) + ")"
            args.extend(exclude)
        if needle:
            where += " AND (instr(id,?) OR instr(fold(CASE WHEN name='' THEN 'cc-'||substr(id,1,8) ELSE name END),?))"
            args.extend([needle, needle])
        n = (
            self._db()
            .execute("SELECT count(*) FROM conversations WHERE " + where, args)
            .fetchone()[0]
        )
        if not limit or offset >= n:
            return [], n
        rows = self._db().execute(
            "SELECT * FROM conversations WHERE "
            + where
            + " ORDER BY last_use DESC,id DESC LIMIT ? OFFSET ?",
            [*args, limit, offset],
        )
        return [_cold_description(r) for r in rows], n

    @_storage
    def counts(self, owner):
        row = (
            self._db()
            .execute(
                """SELECT count(*) AS total,
            COALESCE(sum(phase NOT IN ('ready','running','delivering','waiting_tool')),0) AS interrupted,
            COALESCE(sum(phase='ready'),0) AS saved,
            COALESCE(sum(resumes),0) AS resumed
            FROM conversations WHERE owner=?""",
                (_tag(owner),),
            )
            .fetchone()
        )
        return dict(row)

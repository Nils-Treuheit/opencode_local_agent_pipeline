"""Durable, conservative workflow state backed by SQLite."""
from __future__ import annotations

import json
import fcntl
import math
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping


class StateError(ValueError):
    """Invalid or unusable workflow state."""


class StateConflict(StateError):
    """A requested state change conflicts with recorded workflow state."""


_SCHEMA_VERSION = 2
_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_HASH = re.compile(r"^[0-9a-f]{64}$")
_ROLES = {"implementation", "test-author", "adjudication"}
_ROUTES = {"fast", "deep", "default", "luna"}
_FAMILY = {"fast": "qwen", "deep": "qwen", "default": "default", "luna": "luna"}
_STAGES = ("tests", "implementation", "evaluation", "adjudication", "slice_review", "accepted", "promoted")
_FORWARD = {"tests": "implementation", "implementation": "evaluation", "evaluation": "adjudication", "adjudication": "slice_review", "slice_review": "accepted", "accepted": "promoted"}
_TELEMETRY_DURATION = {
    "duration_seconds", "elapsed_seconds", "startup_seconds", "release_seconds",
    "first_edit_seconds", "wall_seconds", "load_seconds",
}
_TELEMETRY_TOKENS = {
    "input_tokens", "output_tokens", "cached_tokens", "prompt_tokens",
    "completion_tokens", "total_tokens",
}
_TELEMETRY_FIELDS = _TELEMETRY_DURATION | _TELEMETRY_TOKENS | {"route_reason", "outputs"}
_OUTCOMES = {
    "success", "failure", "timeout", "nonproductive", "out_of_scope",
    "access_failure", "availability_failure", "cancelled",
}
_RECOVERY_STARTED = {
    "access_failure", "availability_failure", "failure", "timeout",
    "nonproductive", "out_of_scope",
}
_RECOVERY_UNSTARTED = {"access_failure", "availability_failure", "cancelled"}
_EXEMPT_ATTEMPTS = {"access_failure", "availability_failure"}


def _id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise StateError(f"{label} must be one safe alphanumeric/underscore/hyphen component")
    return value


def _hash(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise StateError(f"{label} must be a 64-character lowercase SHA-256 hash")
    return value


def _finite(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StateError(f"{label} must be finite numeric")
    result = float(value)
    if not math.isfinite(result):
        raise StateError(f"{label} must be finite numeric")
    return result


def _json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise StateError("value must be JSON serializable without non-finite numbers") from exc


class RunLedger:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._read_only = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize()
        except StateError:
            raise
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise StateError(f"cannot open workflow database: {exc}") from exc

    @classmethod
    def open_readonly(cls, path: Path) -> "RunLedger":
        """Read a stable DB/WAL snapshot without touching source or sidecars."""
        source = Path(path)
        if not source.is_file() or source.stat().st_size == 0:
            raise StateError("workflow database is missing or empty")
        temp = tempfile.TemporaryDirectory(prefix="workflow-ledger-read-")
        target = Path(temp.name) / source.name
        source_wal = source.with_name(source.name + "-wal")
        target_wal = target.with_name(target.name + "-wal")

        def signature(candidate: Path) -> tuple[int, int, int, int] | None:
            try:
                st = candidate.stat()
                return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            except FileNotFoundError:
                return None

        stable = False
        for _ in range(3):
            target_wal.unlink(missing_ok=True)
            before = (signature(source), signature(source_wal))
            shutil.copyfile(source, target)
            wal_before_copy = signature(source_wal)
            if wal_before_copy is not None:
                shutil.copyfile(source_wal, target_wal)
            after = (signature(source), signature(source_wal))
            if before == after and after[1] == wal_before_copy:
                stable = True
                break
        if not stable:
            temp.cleanup()
            raise StateError("workflow database changed while taking read-only snapshot")
        try:
            ledger = cls(target)
        except Exception:
            temp.cleanup()
            raise
        ledger._snapshot_temp = temp
        return ledger

    def close(self) -> None:
        temp = getattr(self, "_snapshot_temp", None)
        if temp is not None:
            temp.cleanup()
            self._snapshot_temp = None

    def _connect(self) -> sqlite3.Connection:
        if self._read_only:
            uri = self.path.resolve(strict=True).as_uri() + "?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=30000")
            return con
        con = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def _initialize(self) -> None:
        # Only a missing path may be turned into a fresh ledger. An existing
        # zero-byte file is uninitialized input and must fail closed before
        # sqlite3 can turn it into a database.
        try:
            exists = self.path.exists()
            is_new = not exists
            if exists and self.path.stat().st_size == 0:
                raise StateError("workflow database is empty")
        except OSError as exc:
            raise StateError(f"cannot open workflow database: {exc}") from exc
        con = None
        try:
            con = self._connect()
            version = con.execute("PRAGMA user_version").fetchone()[0]
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if is_new and version == 0 and not tables:
                con.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE runs(run_id TEXT PRIMARY KEY);
                    CREATE TABLE slices(
                        run_id TEXT NOT NULL, slice_id TEXT NOT NULL, contract_hash TEXT NOT NULL,
                        parent_slice TEXT, acceptance_hash TEXT, stage TEXT NOT NULL DEFAULT 'tests',
                        next_gate TEXT NOT NULL DEFAULT 'test_author', failed_loops INTEGER NOT NULL DEFAULT 0,
                        evidence TEXT, PRIMARY KEY(run_id,slice_id),
                        FOREIGN KEY(run_id) REFERENCES runs(run_id));
                    CREATE TABLE reservations(
                        id TEXT PRIMARY KEY, run_id TEXT NOT NULL, slice_id TEXT NOT NULL,
                        role TEXT NOT NULL, route TEXT NOT NULL, owner TEXT NOT NULL,
                        started INTEGER NOT NULL DEFAULT 0, started_at REAL, session TEXT, finished REAL,
                        outcome TEXT, exit_code INTEGER, telemetry TEXT, recovery_evidence TEXT,
                        needs_gpu INTEGER NOT NULL, expires REAL NOT NULL,
                        FOREIGN KEY(run_id,slice_id) REFERENCES slices(run_id,slice_id));
                    CREATE INDEX reservations_slice ON reservations(run_id,slice_id,role);
                    CREATE TABLE outages(provider TEXT PRIMARY KEY, until REAL NOT NULL, reason TEXT NOT NULL);
                    CREATE TABLE evaluations(
                        run_id TEXT NOT NULL, slice_id TEXT NOT NULL, evaluation_id TEXT NOT NULL,
                        passed INTEGER NOT NULL, next_gate TEXT NOT NULL,
                        PRIMARY KEY(run_id,slice_id,evaluation_id),
                        FOREIGN KEY(run_id,slice_id) REFERENCES slices(run_id,slice_id));
                    PRAGMA user_version=2;
                    COMMIT;
                """)
            elif version not in (1, _SCHEMA_VERSION):
                raise StateError(f"unsupported workflow database schema version: {version}")
            else:
                required = {"runs", "slices", "reservations", "outages", "evaluations"}
                if not required.issubset(tables):
                    raise StateError("workflow database schema is incomplete")
                # A read detects malformed pages without altering their contents.
                check = con.execute("PRAGMA quick_check").fetchone()
                if check is None or str(check[0]).lower() != "ok":
                    raise StateError("invalid or corrupt workflow database")
                columns = {r[1] for r in con.execute("PRAGMA table_info(reservations)")}
                if "session" not in columns:
                    con.execute("ALTER TABLE reservations ADD COLUMN session TEXT")
                if "recovery_evidence" not in columns:
                    con.execute("ALTER TABLE reservations ADD COLUMN recovery_evidence TEXT")
                if version == 1:
                    # Earlier candidate builds stored structured recovery evidence
                    # inside telemetry. Move it to its own public field on upgrade.
                    legacy = con.execute(
                        "SELECT id,telemetry FROM reservations "
                        "WHERE telemetry IS NOT NULL AND recovery_evidence IS NULL"
                    ).fetchall()
                    for row in legacy:
                        try:
                            detail = json.loads(row["telemetry"])
                        except (TypeError, ValueError):
                            continue
                        if not isinstance(detail, dict) or "_recovery_evidence" not in detail:
                            continue
                        evidence = _json(detail.pop("_recovery_evidence"))
                        telemetry = _json(detail) if detail else None
                        con.execute(
                            "UPDATE reservations SET recovery_evidence=?,telemetry=? WHERE id=?",
                            (evidence, telemetry, row["id"]),
                        )
                    con.execute("PRAGMA user_version=2")
            con.execute("PRAGMA journal_mode=WAL")
        except StateError:
            raise
        except sqlite3.Error as exc:
            raise StateError(f"invalid or corrupt workflow database: {exc}") from exc
        finally:
            if con is not None:
                con.close()

    def _transaction(self):
        con = self._connect()
        con.execute("BEGIN IMMEDIATE")
        return con

    @contextmanager
    def lifecycle_lock(self):
        """Serialize launch reservation with archive/delete operations."""
        path = self.path.with_name(self.path.name + ".lifecycle.lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    def _slice(con: sqlite3.Connection, run_id: str, slice_id: str) -> sqlite3.Row:
        row = con.execute("SELECT * FROM slices WHERE run_id=? AND slice_id=?", (run_id, slice_id)).fetchone()
        if row is None:
            raise StateError("slice is not registered")
        return row

    def register_slice(self, run_id: str, slice_id: str, contract_hash: str, *, parent_slice: str | None = None, acceptance_hash: str | None = None) -> None:
        with self.lifecycle_lock():
            self._register_slice_unlocked(
                run_id, slice_id, contract_hash,
                parent_slice=parent_slice, acceptance_hash=acceptance_hash,
            )

    def _register_slice_unlocked(self, run_id: str, slice_id: str, contract_hash: str, *, parent_slice: str | None = None, acceptance_hash: str | None = None) -> None:
        run_id = _id(run_id, "run_id"); slice_id = _id(slice_id, "slice_id"); contract_hash = _hash(contract_hash, "contract_hash")
        if parent_slice is not None: parent_slice = _id(parent_slice, "parent_slice")
        if acceptance_hash is not None: acceptance_hash = _hash(acceptance_hash, "acceptance_hash")
        con = self._transaction()
        try:
            existing = con.execute("SELECT * FROM slices WHERE run_id=? AND slice_id=?", (run_id, slice_id)).fetchone()
            if existing:
                if (existing["contract_hash"], existing["parent_slice"], existing["acceptance_hash"]) == (contract_hash, parent_slice, acceptance_hash):
                    con.commit(); return
                raise StateConflict("slice is already registered with different contract metadata")
            if parent_slice is not None:
                parent = con.execute("SELECT * FROM slices WHERE run_id=? AND slice_id=?", (run_id, parent_slice)).fetchone()
                if parent is None or parent["stage"] not in ("accepted", "promoted") or not acceptance_hash:
                    raise StateConflict("child slice requires an existing accepted parent and acceptance hash")
                if parent_slice == slice_id or parent["contract_hash"] == contract_hash:
                    raise StateConflict("child slice must have a distinct slice and contract hash")
                if parent["acceptance_hash"] != acceptance_hash:
                    raise StateConflict("child acceptance hash does not match the accepted parent")
            elif acceptance_hash is not None:
                raise StateError("acceptance_hash requires parent_slice")
            con.execute("INSERT OR IGNORE INTO runs(run_id) VALUES(?)", (run_id,))
            con.execute("INSERT INTO slices(run_id,slice_id,contract_hash,parent_slice,acceptance_hash) VALUES(?,?,?,?,?)", (run_id,slice_id,contract_hash,parent_slice,acceptance_hash))
            con.commit()
        except Exception:
            con.rollback(); raise
        finally: con.close()

    def snapshot(self, run_id: str, slice_id: str) -> dict:
        run_id = _id(run_id, "run_id"); slice_id = _id(slice_id, "slice_id")
        con = self._connect()
        try:
            s = self._slice(con, run_id, slice_id)
            reservations = con.execute("SELECT * FROM reservations WHERE run_id=? AND slice_id=? ORDER BY rowid", (run_id,slice_id)).fetchall()
            attempts: dict[str, dict[str, int]] = {}
            rs = []
            for r in reservations:
                family = _FAMILY[r["route"]]
                counts_as_attempt = bool(r["started"]) and (
                    r["finished"] is None or r["outcome"] not in _EXEMPT_ATTEMPTS
                )
                if counts_as_attempt:
                    attempts.setdefault(r["role"], {}).setdefault(family, 0)
                    attempts[r["role"]][family] += 1
                columns = r.keys()
                item={
                    "id":r["id"], "role":r["role"], "route":r["route"], "owner":r["owner"],
                    "started":bool(r["started"]), "started_at":r["started_at"], "session":r["session"] if "session" in columns else None,
                    "finished":r["finished"], "outcome":r["outcome"],
                    "exit_code":r["exit_code"], "telemetry":json.loads(r["telemetry"]) if r["telemetry"] is not None else None,
                    "recovery_evidence":r["recovery_evidence"] if "recovery_evidence" in columns else None,
                    "needs_gpu":bool(r["needs_gpu"]), "expires":r["expires"],
                }
                rs.append(item)
            outages = {r["provider"]:{"until":r["until"],"reason":r["reason"]} for r in con.execute("SELECT * FROM outages")}
            evaluations = [{"evaluation_id":r["evaluation_id"],"passed":bool(r["passed"]),"next_gate":r["next_gate"]} for r in con.execute("SELECT * FROM evaluations WHERE run_id=? AND slice_id=? ORDER BY rowid", (run_id,slice_id))]
            return {"run_id":run_id,"slice_id":slice_id,"contract_hash":s["contract_hash"],"parent_slice":s["parent_slice"],"acceptance_hash":s["acceptance_hash"],"stage":s["stage"],"next_gate":s["next_gate"],"attempts":attempts,"failed_loops":s["failed_loops"],"reservations":rs,"outages":outages,"evidence":json.loads(s["evidence"]) if s["evidence"] else None,"evaluations":evaluations}
        except sqlite3.Error as exc: raise StateError(f"cannot read workflow state: {exc}") from exc
        finally: con.close()

    def run_snapshot(self, run_id: str) -> dict:
        run_id = _id(run_id, "run_id")
        con = self._connect()
        try:
            if con.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone() is None: raise StateError("run is not registered")
            ids = [r[0] for r in con.execute("SELECT slice_id FROM slices WHERE run_id=? ORDER BY rowid", (run_id,))]
            return {"run_id":run_id,"slices":[self.snapshot(run_id, sid) for sid in ids]}
        finally: con.close()

    def reserve(self, run_id: str, slice_id: str, role: str, route: str, owner: str, *, now: float, lease_seconds: float, needs_gpu: bool=False) -> str:
        with self.lifecycle_lock():
            return self._reserve_unlocked(run_id, slice_id, role, route, owner,
                                          now=now, lease_seconds=lease_seconds,
                                          needs_gpu=needs_gpu)

    def _reserve_unlocked(self, run_id: str, slice_id: str, role: str, route: str, owner: str, *, now: float, lease_seconds: float, needs_gpu: bool=False) -> str:
        run_id=_id(run_id,"run_id"); slice_id=_id(slice_id,"slice_id"); owner=_id(owner,"owner")
        now=_finite(now,"now"); lease_seconds=_finite(lease_seconds,"lease_seconds")
        if lease_seconds <= 0: raise StateError("lease_seconds must be positive")
        expiry=_finite(now+lease_seconds,"reservation expiry")
        if role not in _ROLES: raise StateError("invalid role")
        if route not in _ROUTES: raise StateError("invalid route")
        if not isinstance(needs_gpu,bool): raise StateError("needs_gpu must be boolean")
        if role=="test-author" and route=="fast": raise StateConflict("test-author cannot use fast route")
        if route in ("default", "luna"): raise StateConflict("project workflow roles cannot reserve cloud routes")
        if role=="adjudication" and route in ("fast","deep") and not needs_gpu: raise StateConflict("local adjudication routes require GPU ownership")
        con=self._transaction()
        try:
            s=self._slice(con,run_id,slice_id)
            if s["failed_loops"]>=3: raise StateConflict("failed evaluation limit reached; replan required")
            required={"tests":"test-author","implementation":"implementation","adjudication":"adjudication"}.get(s["stage"])
            if role != required: raise StateConflict("role does not match current stage gate")
            active=con.execute("SELECT * FROM reservations WHERE run_id=? AND slice_id=? AND role=? AND finished IS NULL",(run_id,slice_id,role)).fetchone()
            if active: raise StateConflict("role already has a pending or active reservation")
            if needs_gpu and con.execute("SELECT 1 FROM reservations WHERE needs_gpu=1 AND finished IS NULL LIMIT 1").fetchone(): raise StateConflict("GPU is owned by another reservation")
            outage=con.execute("SELECT until FROM outages WHERE provider=?",(_FAMILY[route],)).fetchone()
            if outage and now < outage[0]: raise StateConflict("route provider is in outage")
            used={r["family"]:r["n"] for r in con.execute(
                "SELECT CASE WHEN route IN ('fast','deep') THEN 'qwen' ELSE route END family, COUNT(*) n "
                "FROM reservations WHERE run_id=? AND slice_id=? AND role=? AND started=1 "
                "AND ((finished IS NULL) OR outcome NOT IN ('access_failure','availability_failure')) GROUP BY family",
                (run_id,slice_id,role),
            )}
            qwen_out=con.execute("SELECT until FROM outages WHERE provider='qwen'").fetchone()
            default_out=con.execute("SELECT until FROM outages WHERE provider='default'").fetchone()
            # A confirmed per-slice access/availability failure is an eligible
            # fallback signal, matching launch_policy. Keep it scoped to the
            # same run, slice, and role; do not turn it into a global outage.
            qwen_failed=con.execute(
                "SELECT 1 FROM reservations WHERE run_id=? AND slice_id=? AND role=? "
                "AND route IN ('fast','deep') AND finished IS NOT NULL "
                "AND outcome IN ('access_failure','availability_failure') LIMIT 1",
                (run_id,slice_id,role),
            ).fetchone()
            default_failed=con.execute(
                "SELECT 1 FROM reservations WHERE run_id=? AND slice_id=? AND role=? "
                "AND route='default' AND finished IS NOT NULL "
                "AND outcome IN ('access_failure','availability_failure') LIMIT 1",
                (run_id,slice_id,role),
            ).fetchone()
            qwen_unavailable=bool((qwen_out and now<qwen_out[0]) or qwen_failed)
            default_unavailable=bool((default_out and now<default_out[0]) or default_failed)
            if route in ("default","luna") and role!="adjudication" and used.get("qwen",0)<3 and not qwen_unavailable: raise StateConflict("default route requires exhausted or unavailable Qwen route")
            if route=="luna" and used.get("default",0)<2 and not default_unavailable: raise StateConflict("Luna route requires exhausted or unavailable default route")
            if role=="adjudication" and route=="luna" and used.get("default",0)<2 and not default_unavailable: raise StateConflict("Luna adjudication requires exhausted or unavailable default route")
            limits={"qwen":3,"default":2,"luna":2}; family=_FAMILY[route]
            if used.get(family,0)>=limits[family]: raise StateConflict("route-family attempt limit reached")
            rid=uuid.uuid4().hex
            con.execute("INSERT INTO reservations(id,run_id,slice_id,role,route,owner,needs_gpu,expires) VALUES(?,?,?,?,?,?,?,?)",(rid,run_id,slice_id,role,route,owner,int(needs_gpu),expiry))
            con.commit(); return rid
        except Exception: con.rollback(); raise
        finally: con.close()

    def mark_started(self, reservation: str, *, session: str | None, now: float) -> None:
        reservation = _id(reservation, "reservation")
        if session is not None and (not isinstance(session, str) or not session):
            raise StateError("session must be a nonempty string or null")
        now = _finite(now, "now")
        con = self._transaction()
        try:
            r = con.execute("SELECT * FROM reservations WHERE id=?", (reservation,)).fetchone()
            if r is None:
                raise StateError("reservation not found")
            if r["started"]:
                if r["session"] == session and r["started_at"] == now:
                    con.commit()
                    return
                raise StateConflict("reservation already started differently")
            if r["finished"] is not None:
                raise StateConflict("reservation already finished")
            con.execute(
                "UPDATE reservations SET started=1,session=?,started_at=? WHERE id=?",
                (session, now, reservation),
            )
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    @staticmethod
    def _validate_telemetry(telemetry: Mapping[str, Any] | None) -> str | None:
        if telemetry is None:
            return None
        if not isinstance(telemetry, Mapping):
            raise StateError("telemetry must be a mapping")
        if set(telemetry) - _TELEMETRY_FIELDS:
            raise StateError("unknown telemetry field")
        clean = {}
        for key, value in telemetry.items():
            if key == "route_reason":
                if value is not None and not isinstance(value, str):
                    raise StateError("route_reason must be a string or null")
                clean[key] = value
            elif key == "outputs":
                if not isinstance(value, list) or not value:
                    raise StateError("outputs must be a nonempty array")
                records = []
                seen = set()
                for record in value:
                    if not isinstance(record, Mapping) or set(record) != {"path", "size_bytes", "sha256"}:
                        raise StateError("invalid output evidence")
                    path, size, digest = record["path"], record["size_bytes"], record["sha256"]
                    parsed_path = Path(path) if isinstance(path, str) else None
                    if (not isinstance(path, str) or parsed_path is None
                            or not parsed_path.is_absolute() or ".." in parsed_path.parts
                            or str(parsed_path) != path or path in seen):
                        raise StateError("output evidence path must be unique and canonical")
                    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                        raise StateError("output size must be a nonnegative integer")
                    records.append({"path": path, "size_bytes": size,
                                    "sha256": _hash(digest, "output sha256")})
                    seen.add(path)
                clean[key] = records
            elif value is None:
                clean[key] = None
            elif key in _TELEMETRY_TOKENS:
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise StateError(f"{key} must be a nonnegative integer or null")
                clean[key] = value
            else:
                number = _finite(value, key)
                if number < 0:
                    raise StateError(f"{key} must be nonnegative")
                clean[key] = number
        return _json(clean)

    def finish(self, reservation: str, outcome: str, *, now: float,
               exit_code: int | None = None,
               telemetry: Mapping[str, Any] | None = None) -> None:
        reservation = _id(reservation, "reservation")
        now = _finite(now, "now")
        if not isinstance(outcome, str) or outcome not in _OUTCOMES:
            raise StateError("invalid outcome")
        if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
            raise StateError("exit_code must be an integer or null")
        tj = self._validate_telemetry(telemetry)
        con = self._transaction()
        try:
            r = con.execute("SELECT * FROM reservations WHERE id=?", (reservation,)).fetchone()
            if r is None:
                raise StateError("reservation not found")
            if r["finished"] is not None:
                if r["recovery_evidence"] is None and (r["outcome"], r["exit_code"], r["telemetry"]) == (outcome, exit_code, tj):
                    con.commit()
                    return
                raise StateConflict("reservation already finished differently")
            if not r["started"] and outcome not in ("access_failure", "availability_failure", "cancelled"):
                raise StateConflict("unstarted reservation may only finish as access, availability, or cancellation")
            con.execute(
                "UPDATE reservations SET finished=?,outcome=?,exit_code=?,telemetry=? WHERE id=?",
                (now, outcome, exit_code, tj, reservation),
            )
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def evaluation(self, run_id: str, slice_id: str, evaluation_id: str, *, passed: bool, next_gate: str) -> None:
        with self.lifecycle_lock():
            self._evaluation_unlocked(run_id, slice_id, evaluation_id,
                                       passed=passed, next_gate=next_gate)

    def _evaluation_unlocked(self, run_id: str, slice_id: str, evaluation_id: str, *, passed: bool, next_gate: str) -> None:
        run_id=_id(run_id,"run_id"); slice_id=_id(slice_id,"slice_id"); evaluation_id=_id(evaluation_id,"evaluation_id")
        if not isinstance(passed,bool): raise StateError("passed must be boolean")
        if not isinstance(next_gate,str) or not next_gate.strip(): raise StateError("next_gate must be nonempty")
        con=self._transaction()
        try:
            slice_row = self._slice(con,run_id,slice_id)
            if slice_row["stage"] == "promoted":
                raise StateConflict("promoted slices cannot receive new evaluations")
            old=con.execute("SELECT * FROM evaluations WHERE run_id=? AND slice_id=? AND evaluation_id=?",(run_id,slice_id,evaluation_id)).fetchone()
            if old:
                if (bool(old["passed"]),old["next_gate"])==(passed,next_gate): con.commit(); return
                raise StateConflict("evaluation ID already has different result")
            con.execute("INSERT INTO evaluations VALUES(?,?,?,?,?)",(run_id,slice_id,evaluation_id,int(passed),next_gate))
            if not passed: con.execute("UPDATE slices SET failed_loops=MIN(failed_loops+1,3) WHERE run_id=? AND slice_id=?",(run_id,slice_id))
            con.commit()
        except Exception: con.rollback(); raise
        finally: con.close()

    def set_outage(self, provider: str, *, until: float, reason: str) -> None:
        if provider not in {"qwen","default","luna"}: raise StateError("invalid provider family")
        until=_finite(until,"until")
        if not isinstance(reason,str) or not reason.strip(): raise StateError("reason must be nonempty")
        con=self._transaction()
        try:
            con.execute("INSERT INTO outages(provider,until,reason) VALUES(?,?,?) ON CONFLICT(provider) DO UPDATE SET until=excluded.until,reason=excluded.reason",(provider,until,reason))
            con.commit()
        except Exception: con.rollback(); raise
        finally: con.close()

    def transition(self, run_id: str, slice_id: str, expected_stage: str, next_stage: str, *, evidence: Mapping[str, Any]) -> None:
        run_id=_id(run_id,"run_id"); slice_id=_id(slice_id,"slice_id")
        if expected_stage not in _STAGES or next_stage not in _STAGES: raise StateError("invalid stage")
        if not isinstance(evidence,Mapping) or not evidence: raise StateError("transition evidence must be nonempty")
        ev=dict(evidence); encoded=_json(ev)
        if _FORWARD.get(expected_stage)!=next_stage:
            correction=(expected_stage=="adjudication" and next_stage in ("implementation","tests"))
            if not correction: raise StateConflict("transition is not in the allowed stage graph")
            classification=ev.get("classification")
            expected="production_defect" if next_stage=="implementation" else None
            if (next_stage=="implementation" and classification!=expected) or (next_stage=="tests" and classification not in ("test_fixture_defect","missing_core_coverage")):
                raise StateConflict("correction transition requires matching evidence classification")
        if next_stage in ("accepted","promoted"):
            _hash(ev.get("acceptance_hash"),"evidence.acceptance_hash")
        if next_stage=="promoted":
            # Promotion evidence carries the production-output mapping as an
            # evidence value; its field name is not tied to the lifecycle stage.
            output_mappings = []
            for value in ev.values():
                if isinstance(value, Mapping) and value not in output_mappings:
                    output_mappings.append(value)
            if len(output_mappings) != 1 or not output_mappings[0] or ev.get("unresolved_outputs") is not False:
                raise StateConflict("promotion requires output hashes and unresolved_outputs=false")
            outputs=output_mappings[0]
            for path,digest in outputs.items():
                if not isinstance(path,str) or not Path(path).is_absolute(): raise StateError("promoted output paths must be absolute")
                _hash(digest,"promoted output hash")
        con=self._transaction()
        try:
            s=self._slice(con,run_id,slice_id)
            if s["stage"]!=expected_stage: raise StateConflict("stage changed since expected_stage")
            acceptance_hash=ev.get("acceptance_hash") if next_stage in ("accepted","promoted") else s["acceptance_hash"]
            con.execute("UPDATE slices SET stage=?,next_gate=?,evidence=?,acceptance_hash=? WHERE run_id=? AND slice_id=?",(next_stage,"complete" if next_stage in ("accepted","promoted") else next_stage,encoded,acceptance_hash,run_id,slice_id))
            con.commit()
        except Exception: con.rollback(); raise
        finally: con.close()

    def recover(self, reservation: str, *, outcome: str, evidence: str, now: float) -> None:
        reservation = _id(reservation, "reservation")
        now = _finite(now, "now")
        if not isinstance(outcome, str) or outcome not in _OUTCOMES:
            raise StateError("invalid outcome")
        if not isinstance(evidence, str) or not evidence.strip():
            raise StateError("recovery evidence must be a nonempty string")
        con = self._transaction()
        try:
            r = con.execute("SELECT * FROM reservations WHERE id=?", (reservation,)).fetchone()
            if r is None:
                raise StateError("reservation not found")
            if r["finished"] is not None:
                if r["recovery_evidence"] is not None and (r["outcome"], r["recovery_evidence"]) == (outcome, evidence):
                    con.commit()
                    return
                raise StateConflict("completed reservation cannot be recovered")
            allowed = _RECOVERY_STARTED if r["started"] else _RECOVERY_UNSTARTED
            if outcome not in allowed:
                raise StateConflict("outcome is not allowed for this reservation state")
            con.execute(
                "UPDATE reservations SET finished=?,outcome=?,recovery_evidence=? WHERE id=?",
                (now, outcome, evidence, reservation),
            )
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

"""Database access for one EBS instance.

Two separate accounts, two separate pools:

* **read** -- a read-only account (e.g. XX_MCP_RO with SELECT grants on APPS
  objects). Every read runs inside ``SET TRANSACTION READ ONLY`` and is rolled
  back afterwards.
* **action** -- an account that can execute the EBS public APIs (normally
  APPS). Only used by :meth:`EbsDatabase.run_action`, which first sets the
  applications context with ``FND_GLOBAL.APPS_INITIALIZE`` as a named EBS user
  and responsibility, exactly as a form or concurrent program would.
"""

from __future__ import annotations

import datetime as _dt
import decimal
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import oracledb

from .config import InstanceConfig, LimitsConfig
from .sql_guard import like_to_regex

logger = logging.getLogger(__name__)

oracledb.defaults.fetch_lobs = False  # CLOB -> str, BLOB -> bytes

_thick_initialised = False
_thick_lock = threading.Lock()


def _ensure_mode(inst: InstanceConfig) -> None:
    global _thick_initialised
    if not inst.thick_mode_lib_dir:
        return
    with _thick_lock:
        if not _thick_initialised:
            oracledb.init_oracle_client(lib_dir=inst.thick_mode_lib_dir)
            _thick_initialised = True


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool
    elapsed_ms: int
    redacted_columns: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_dicts(self) -> list[dict[str, Any]]:
        return [dict(zip(self.columns, r)) for r in self.rows]


class EbsError(Exception):
    """A database error with the ORA- code split out."""

    def __init__(self, message: str, ora_code: Optional[str] = None) -> None:
        super().__init__(message)
        self.ora_code = ora_code


def _wrap(exc: oracledb.Error) -> EbsError:
    err = exc.args[0] if exc.args else None
    code = getattr(err, "full_code", None)
    msg = getattr(err, "message", None) or str(exc)
    return EbsError(msg.strip(), code)


def _cell(value: Any, max_chars: int) -> Any:
    if value is None or isinstance(value, (int, str, bool)):
        if isinstance(value, str) and len(value) > max_chars:
            return value[:max_chars] + f"... [{len(value)} chars, truncated]"
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (_dt.datetime, _dt.date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return f"<binary {len(value)} bytes>"
    if isinstance(value, _dt.timedelta):
        return str(value)
    return str(value)


class EbsDatabase:
    def __init__(self, inst: InstanceConfig, limits: LimitsConfig, redact_patterns: list[str]):
        self.inst = inst
        self.limits = limits
        self._redact = [like_to_regex(p) for p in redact_patterns if p]
        self._read_pool: Optional[oracledb.ConnectionPool] = None
        self._action_pool: Optional[oracledb.ConnectionPool] = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------ pools

    def _session_init(self, conn: oracledb.Connection, requested_tag: Optional[str]) -> None:
        cur = conn.cursor()
        if self.inst.current_schema:
            cur.execute(f'ALTER SESSION SET CURRENT_SCHEMA = "{self.inst.current_schema.upper()}"')
        cur.execute("ALTER SESSION SET NLS_LANGUAGE = 'AMERICAN'")
        cur.execute("ALTER SESSION SET NLS_DATE_FORMAT = 'YYYY-MM-DD HH24:MI:SS'")

    def read_pool(self) -> oracledb.ConnectionPool:
        with self._lock:
            if self._read_pool is None:
                _ensure_mode(self.inst)
                self._read_pool = oracledb.create_pool(
                    user=self.inst.read_user,
                    password=self.inst.read_password(),
                    dsn=self.inst.dsn,
                    min=0,
                    max=4,
                    increment=1,
                    session_callback=self._session_init,
                )
            return self._read_pool

    def action_pool(self) -> oracledb.ConnectionPool:
        a = self.inst.actions
        if not a.db_user:
            raise EbsError(f"Instance {self.inst.name}: actions.db_user is not configured.")
        with self._lock:
            if self._action_pool is None:
                _ensure_mode(self.inst)
                self._action_pool = oracledb.create_pool(
                    user=a.db_user,
                    password=self.inst.action_password(),
                    dsn=self.inst.dsn,
                    min=0,
                    max=2,
                    increment=1,
                    session_callback=self._session_init,
                )
            return self._action_pool

    def close(self) -> None:
        for pool in (self._read_pool, self._action_pool):
            if pool is not None:
                try:
                    pool.close(force=True)
                except Exception:  # pragma: no cover
                    pass
        self._read_pool = self._action_pool = None

    # ------------------------------------------------------------ reads

    def _is_redacted(self, column: str) -> bool:
        return any(rx.fullmatch(column) for rx in self._redact)

    def query(
        self,
        sql: str,
        binds: Optional[dict[str, Any]] = None,
        *,
        max_rows: Optional[int] = None,
        org_id: Optional[int] = None,
    ) -> QueryResult:
        """Run one SELECT read-only and return at most ``max_rows`` rows."""
        limit = max(1, min(max_rows or self.limits.max_rows, self.limits.hard_max_rows))
        started = time.monotonic()
        warnings: list[str] = []
        try:
            with self.read_pool().acquire() as conn:
                conn.call_timeout = self.limits.query_timeout_seconds * 1000
                cur = conn.cursor()
                try:
                    cur.execute("SET TRANSACTION READ ONLY")
                    effective_org = org_id if org_id is not None else self.inst.default_org_id
                    if effective_org is not None:
                        try:
                            cur.callproc("mo_global.set_policy_context", ["S", int(effective_org)])
                        except oracledb.Error as exc:
                            warnings.append(
                                "Could not set the MOAC org context "
                                f"({_wrap(exc)}); org-striped views such as PO_HEADERS "
                                "may return no rows. Query the _ALL table with an "
                                "explicit ORG_ID filter instead."
                            )
                    cur.arraysize = min(limit + 1, 1000)
                    cur.execute(sql, binds or {})
                    if cur.description is None:
                        raise EbsError("The statement returned no result set.")
                    columns = [d[0] for d in cur.description]
                    fetched = cur.fetchmany(limit + 1)
                finally:
                    conn.rollback()
        except oracledb.Error as exc:
            raise _wrap(exc) from exc

        truncated = len(fetched) > limit
        fetched = fetched[:limit]
        redacted = [c for c in columns if self._is_redacted(c)]
        red_idx = {i for i, c in enumerate(columns) if c in redacted}
        rows = [
            ["***" if i in red_idx and v is not None else _cell(v, self.limits.max_cell_chars)
             for i, v in enumerate(r)]
            for r in fetched
        ]
        return QueryResult(
            columns=columns,
            rows=rows,
            truncated=truncated,
            elapsed_ms=int((time.monotonic() - started) * 1000),
            redacted_columns=redacted,
            warnings=warnings,
        )

    # ------------------------------------------------------------ actions

    def run_action(
        self,
        plsql: str,
        in_binds: dict[str, Any],
        out_binds: dict[str, str],
        *,
        apps_user: str,
        responsibility_key: str,
        org_id: Optional[int],
        mo_product: Optional[str],
        commit: bool,
        success_check: Optional[Callable[[dict[str, Any]], Optional[str]]] = None,
    ) -> dict[str, Any]:
        """Execute one PL/SQL block under an EBS apps context.

        ``out_binds`` maps bind name -> "str" | "int" | "float" | "date".
        Commits only when ``commit`` is true AND ``success_check`` (given the
        OUT values) returns ``None``; otherwise rolls back. Returns the OUT
        values, any FND messages raised by the API and the failure reason.
        """
        failure: Optional[str] = None
        started = time.monotonic()
        try:
            with self.action_pool().acquire() as conn:
                conn.call_timeout = max(self.limits.query_timeout_seconds, 120) * 1000
                cur = conn.cursor()
                try:
                    ctx = self._apps_initialize(cur, apps_user, responsibility_key)
                    effective_org = org_id if org_id is not None else self.inst.default_org_id
                    product = mo_product or ctx["application_short_name"]
                    # Only MO-enabled products (FND_MO_PRODUCT_INIT: PO, SQLAP, AR...)
                    # can be initialised; SYSADMIN/FND cannot.
                    cur.execute(
                        "SELECT COUNT(*) FROM fnd_mo_product_init WHERE application_short_name = :p",
                        p=product,
                    )
                    if cur.fetchone()[0]:
                        try:
                            cur.callproc("mo_global.init", [product])
                        except oracledb.Error as exc:
                            logger.debug("MO init skipped: %s", exc)
                    if effective_org is not None:
                        try:
                            cur.callproc("mo_global.set_policy_context", ["S", int(effective_org)])
                        except oracledb.Error as exc:
                            logger.debug("MO org context skipped: %s", exc)
                    cur.callproc("fnd_message.clear")
                    cur.callproc("fnd_msg_pub.initialize")

                    type_map = {"str": str, "int": int, "float": float, "date": _dt.datetime}
                    variables = {}
                    for name, typ in out_binds.items():
                        py_type = type_map.get(typ, str)
                        variables[name] = (
                            cur.var(py_type, 4000) if py_type is str else cur.var(py_type)
                        )
                    binds = {**in_binds, **variables}
                    cur.execute(plsql, binds)
                    outputs = {k: _cell(v.getvalue(), 4000) for k, v in variables.items()}
                    messages = self._fnd_messages(cur)
                    if success_check is not None:
                        failure = success_check(outputs)
                    if commit and failure is None:
                        conn.commit()
                    else:
                        conn.rollback()
                except BaseException:
                    conn.rollback()
                    raise
        except oracledb.Error as exc:
            raise _wrap(exc) from exc
        return {
            "success": failure is None,
            "failure_reason": failure,
            "outputs": outputs,
            "fnd_messages": messages,
            "committed": commit and failure is None,
            "apps_context": ctx,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    def _apps_initialize(self, cur: oracledb.Cursor, apps_user: str, resp_key: str) -> dict[str, Any]:
        cur.execute(
            """SELECT u.user_id
                 FROM fnd_user u
                WHERE u.user_name = UPPER(:u)
                  AND TRUNC(SYSDATE) BETWEEN TRUNC(u.start_date)
                                         AND NVL(TRUNC(u.end_date), TRUNC(SYSDATE))""",
            u=apps_user,
        )
        row = cur.fetchone()
        if not row:
            raise EbsError(f"EBS user '{apps_user}' does not exist or is end-dated.")
        user_id = row[0]
        cur.execute(
            """SELECT r.responsibility_id, r.application_id, a.application_short_name,
                      rt.responsibility_name
                 FROM fnd_responsibility r
                 JOIN fnd_responsibility_tl rt
                   ON rt.responsibility_id = r.responsibility_id
                  AND rt.application_id = r.application_id
                  AND rt.language = USERENV('LANG')
                 JOIN fnd_application a ON a.application_id = r.application_id
                 JOIN fnd_user_resp_groups g
                   ON g.responsibility_id = r.responsibility_id
                  AND g.responsibility_application_id = r.application_id
                  AND g.user_id = :p_user_id
                  AND TRUNC(SYSDATE) BETWEEN TRUNC(g.start_date)
                                         AND NVL(TRUNC(g.end_date), TRUNC(SYSDATE))
                WHERE r.responsibility_key = UPPER(:k)""",
            p_user_id=user_id,
            k=resp_key,
        )
        row = cur.fetchone()
        if not row:
            raise EbsError(
                f"Responsibility '{resp_key}' does not exist or is not assigned (active) "
                f"to EBS user '{apps_user}'. Use ebs_my_access to see valid keys."
            )
        resp_id, appl_id, appl_short, resp_name = row
        cur.callproc("fnd_global.apps_initialize", [user_id, resp_id, appl_id])
        return {
            "user_name": apps_user.upper(),
            "user_id": user_id,
            "responsibility_key": resp_key.upper(),
            "responsibility_name": resp_name,
            "responsibility_id": resp_id,
            "application_id": appl_id,
            "application_short_name": appl_short,
        }

    @staticmethod
    def _fnd_messages(cur: oracledb.Cursor) -> list[str]:
        msgs = cur.var(str, 32000)
        try:
            cur.execute(
                """DECLARE
                     l VARCHAR2(32000);
                     m VARCHAR2(4000);
                   BEGIN
                     FOR i IN 1 .. fnd_msg_pub.count_msg LOOP
                       l := SUBSTR(l || fnd_msg_pub.get(p_msg_index => i, p_encoded => 'F')
                                   || CHR(10), 1, 30000);
                     END LOOP;
                     m := fnd_message.get;
                     IF m IS NOT NULL THEN l := SUBSTR(l || m, 1, 30000); END IF;
                     :msgs := l;
                   END;""",
                msgs=msgs,
            )
        except oracledb.Error as exc:  # pragma: no cover - diagnostic only
            return [f"(could not read FND messages: {_wrap(exc)})"]
        text = msgs.getvalue() or ""
        return [line for line in text.splitlines() if line.strip()]

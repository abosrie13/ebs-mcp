"""Write-side actions: registry, PL/SQL builders and the prepare/commit tokens.

Nothing changes in EBS without two calls:

1. ``ebs_prepare_action`` validates the request, builds the PL/SQL block with
   every value passed as a bind variable (never spliced into the text), and
   returns a preview plus a single-use token. With ``dry_run`` it also runs
   the block under the apps context and ROLLS BACK, so Oracle's own API
   validation is visible before anything is kept.
2. ``ebs_commit_action(token, confirmed=True)`` runs the same block and
   commits -- only if the API reported success.

Kinds of action:

* built-in: ``submit_concurrent_request``, ``cancel_concurrent_request``,
  ``respond_notification``;
* registered: PL/SQL API templates from ``registry/*.yaml`` (shipped
  examples) and from ``actions.registry_paths`` in config.yaml;
* ``raw_plsql``: a free-form block, only when ``actions.allow_raw_plsql``.

The real security boundary is the DB account and the EBS user's
responsibilities -- this module adds confirmation, a record of intent and
scope, not privilege.
"""

from __future__ import annotations

import datetime as _dt
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

from .sql_guard import mask_string_literals, strip_sql_comments

__all__ = [
    "ActionDef",
    "ActionError",
    "ActionRegistry",
    "BuiltAction",
    "PreparedAction",
    "TokenStore",
    "build_cancel_request",
    "build_raw_plsql",
    "build_registered",
    "build_respond_notification",
    "build_submit_request",
]

REGISTRY_DIR = Path(__file__).parent / "registry"
MAX_CONC_ARGS = 100
_BIND_RE = re.compile(r"(?<![:\w]):([A-Za-z][A-Za-z0-9_]*)")
_TYPES = ("str", "int", "float", "date")
#: Oracle reserved words cannot be bind names (ORA-01745), e.g. :uid, :user, :date.
_RESERVED_BINDS = frozenset("""
ACCESS ADD ALL ALTER AND ANY AS ASC AUDIT BETWEEN BY CHAR CHECK CLUSTER COLUMN COMMENT
COMPRESS CONNECT CREATE CURRENT DATE DECIMAL DEFAULT DELETE DESC DISTINCT DROP ELSE
EXCLUSIVE EXISTS FILE FLOAT FOR FROM GRANT GROUP HAVING IDENTIFIED IMMEDIATE IN INCREMENT
INDEX INITIAL INSERT INTEGER INTERSECT INTO IS LEVEL LIKE LOCK LONG MAXEXTENTS MINUS
MLSLABEL MODE MODIFY NOAUDIT NOCOMPRESS NOT NOWAIT NULL NUMBER OF OFFLINE ON ONLINE OPTION
OR ORDER PCTFREE PRIOR PRIVILEGES PUBLIC RAW RENAME RESOURCE REVOKE ROW ROWID ROWNUM ROWS
SELECT SESSION SET SHARE SIZE SMALLINT START SUCCESSFUL SYNONYM SYSDATE TABLE THEN TO
TRIGGER UID UNION UNIQUE UPDATE USER VALIDATE VALUES VARCHAR VARCHAR2 VIEW WHENEVER WHERE WITH
""".split())


def _reserved_binds(names: set[str]) -> list[str]:
    return sorted(n for n in names if n.upper() in _RESERVED_BINDS)


class ActionError(ValueError):
    """The action request is invalid; the message says how to fix it."""


# ----------------------------------------------------------------- models


@dataclass
class ParamSpec:
    name: str
    type: str = "str"
    required: bool = False
    description: str = ""
    default: Any = None
    allowed: Optional[list[Any]] = None


@dataclass
class ActionDef:
    name: str
    description: str
    plsql: str
    params: dict[str, ParamSpec]
    outputs: dict[str, str]
    rollback_safe: bool = False
    mo_product: Optional[str] = None
    success_output: Optional[str] = None
    success_values: list[Any] = field(default_factory=list)
    failure_values: list[Any] = field(default_factory=list)
    source: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "params": {
                p.name: {
                    "type": p.type,
                    "required": p.required,
                    "description": p.description,
                    **({"default": p.default} if p.default is not None else {}),
                    **({"allowed": p.allowed} if p.allowed else {}),
                }
                for p in self.params.values()
            },
            "outputs": self.outputs,
            "dry_run_supported": self.rollback_safe,
            "source": self.source,
        }


@dataclass
class BuiltAction:
    """Everything needed to execute one action, minus the apps context."""

    action: str
    plsql: str
    in_binds: dict[str, Any]
    outputs: dict[str, str]
    summary: dict[str, Any]
    rollback_safe: bool
    mo_product: Optional[str] = None
    success_check: Optional[Callable[[dict[str, Any]], Optional[str]]] = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class PreparedAction:
    token: str
    instance: str
    built: BuiltAction
    apps_user: str
    responsibility: str
    org_id: Optional[int]
    created: float
    expires: float
    used: bool = False


# ----------------------------------------------------------------- registry


def _parse_def(name: str, body: dict[str, Any], source: str) -> ActionDef:
    if not body.get("plsql"):
        raise ActionError(f"{source}: action '{name}' has no plsql.")
    params: dict[str, ParamSpec] = {}
    for pname, spec in (body.get("params") or {}).items():
        spec = spec or {}
        ptype = spec.get("type", "str")
        if ptype not in _TYPES:
            raise ActionError(f"{source}: {name}.{pname} has unknown type '{ptype}'.")
        params[pname] = ParamSpec(
            name=pname,
            type=ptype,
            required=bool(spec.get("required", False)),
            description=spec.get("description", ""),
            default=spec.get("default"),
            allowed=spec.get("allowed"),
        )
    outputs = {k: (v or "str") for k, v in (body.get("outputs") or {}).items()}
    for k, v in outputs.items():
        if v not in _TYPES:
            raise ActionError(f"{source}: {name} output '{k}' has unknown type '{v}'.")
    success = body.get("success") or {}
    defn = ActionDef(
        name=name,
        description=(body.get("description") or "").strip(),
        plsql=body["plsql"],
        params=params,
        outputs=outputs,
        rollback_safe=bool(body.get("rollback_safe", False)),
        mo_product=body.get("mo_product"),
        success_output=success.get("output"),
        success_values=list(success.get("in") or []),
        failure_values=list(success.get("not_in") or []),
        source=source,
    )
    if defn.success_output and not (defn.success_values or defn.failure_values):
        raise ActionError(f"{source}: action '{name}' success needs 'in' or 'not_in' values.")
    _check_binds(defn)
    return defn


def _check_binds(defn: ActionDef) -> None:
    masked = mask_string_literals(strip_sql_comments(defn.plsql))
    used = {m.group(1).lower() for m in _BIND_RE.finditer(masked)}
    declared = {p.lower() for p in defn.params} | {o.lower() for o in defn.outputs}
    reserved = _reserved_binds(used | declared)
    if reserved:
        raise ActionError(
            f"{defn.source}: action '{defn.name}' uses Oracle reserved word(s) {reserved} "
            "as bind names; rename them (e.g. p_user_id)."
        )
    missing = used - declared
    if missing:
        raise ActionError(
            f"{defn.source}: action '{defn.name}' uses bind(s) {sorted(missing)} that are "
            "not declared under params or outputs."
        )
    unused = declared - used
    if unused:
        raise ActionError(
            f"{defn.source}: action '{defn.name}' declares {sorted(unused)} but the "
            "PL/SQL never uses them."
        )
    if defn.success_output and defn.success_output not in defn.outputs:
        raise ActionError(
            f"{defn.source}: action '{defn.name}' success.output "
            f"'{defn.success_output}' is not an output."
        )


class ActionRegistry:
    def __init__(self, extra_paths: Optional[list[str]] = None) -> None:
        self.actions: dict[str, ActionDef] = {}
        self.errors: list[str] = []
        files = sorted(REGISTRY_DIR.glob("*.yaml"))
        files += [Path(p).expanduser() for p in (extra_paths or [])]
        for path in files:
            self._load(path)

    def _load(self, path: Path) -> None:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception as exc:
            self.errors.append(f"{path}: {exc}")
            return
        for name, body in (data.get("actions") or {}).items():
            try:
                self.actions[name] = _parse_def(name, body or {}, str(path))
            except ActionError as exc:
                self.errors.append(str(exc))

    def get(self, name: str) -> Optional[ActionDef]:
        return self.actions.get(name)


# ----------------------------------------------------------------- coercion


def _coerce(spec: ParamSpec, value: Any) -> Any:
    if value is None or value == "":
        return None
    try:
        if spec.type == "int":
            out: Any = int(value)
        elif spec.type == "float":
            out = float(value)
        elif spec.type == "date":
            if isinstance(value, _dt.datetime):
                out = value
            else:
                out = _dt.datetime.fromisoformat(str(value).strip())
        else:
            out = str(value)
    except (TypeError, ValueError) as exc:
        raise ActionError(
            f"Parameter '{spec.name}' must be {spec.type} "
            f"({'ISO date like 2026-11-27' if spec.type == 'date' else spec.type}); got {value!r}."
        ) from exc
    if spec.allowed and out not in spec.allowed:
        raise ActionError(f"Parameter '{spec.name}' must be one of {spec.allowed}; got {out!r}.")
    return out


def _success_from(
    output: Optional[str], values: list[Any], not_values: Optional[list[Any]] = None
) -> Optional[Callable]:
    if not output:
        return None
    not_values = not_values or []

    def check(outs: dict[str, Any]) -> Optional[str]:
        got = outs.get(output)
        if values and got not in values:
            return f"{output} = {got!r} (expected one of {values}); the transaction was rolled back."
        if got in not_values:
            return f"{output} = {got!r} (must not be one of {not_values}); the transaction was rolled back."
        return None

    return check


# ----------------------------------------------------------------- builders


def build_registered(defn: ActionDef, params: dict[str, Any]) -> BuiltAction:
    unknown = set(params) - set(defn.params)
    if unknown:
        raise ActionError(
            f"Unknown parameter(s) {sorted(unknown)} for '{defn.name}'. "
            f"Valid: {sorted(defn.params)}."
        )
    binds: dict[str, Any] = {}
    for name, spec in defn.params.items():
        raw = params.get(name, spec.default)
        value = _coerce(spec, raw)
        if value is None and spec.required:
            raise ActionError(f"Parameter '{name}' is required for '{defn.name}'.")
        binds[name] = value
    return BuiltAction(
        action=defn.name,
        plsql=defn.plsql,
        in_binds=binds,
        outputs=dict(defn.outputs),
        summary={"action": defn.name, "description": defn.description, "params": binds},
        rollback_safe=defn.rollback_safe,
        mo_product=defn.mo_product,
        success_check=_success_from(defn.success_output, defn.success_values, defn.failure_values),
    )


def build_submit_request(
    application: str,
    program: str,
    arguments: Optional[list[Any]] = None,
    description: Optional[str] = None,
    start_time: Optional[str] = None,
    org_id: Optional[int] = None,
) -> BuiltAction:
    """``org_id`` sets the request's operating unit (FND_REQUEST.SET_ORG_ID);
    single-OU programs such as Requisition Import silently skip other orgs' rows
    when it is missing."""
    if not application or not program:
        raise ActionError("submit_concurrent_request needs 'application' and 'program' short names.")
    args = list(arguments or [])
    if len(args) > MAX_CONC_ARGS:
        raise ActionError(f"At most {MAX_CONC_ARGS} arguments are allowed.")
    binds: dict[str, Any] = {
        "app": application.upper(),
        "prog": program.upper(),
        "descr": description,
        "start_time": start_time,
    }
    arg_lines = []
    for i, value in enumerate(args, start=1):
        binds[f"a{i}"] = None if value is None else str(value)
        arg_lines.append(f",\n                 argument{i} => :a{i}")
    set_org = ""
    if org_id is not None:
        binds["req_org_id"] = int(org_id)
        set_org = "  fnd_request.set_org_id(:req_org_id);\n"
    plsql = (
        "BEGIN\n"
        + set_org
        + "  :request_id := fnd_request.submit_request(\n"
        "                 application => :app,\n"
        "                 program => :prog,\n"
        "                 description => :descr,\n"
        "                 start_time => :start_time,\n"
        "                 sub_request => FALSE"
        + "".join(arg_lines)
        + ");\n"
        "END;"
    )

    def ok(outs: dict[str, Any]) -> Optional[str]:
        rid = outs.get("request_id")
        if rid and int(rid) > 0:
            return None
        return "FND_REQUEST.SUBMIT_REQUEST returned 0 (see fnd_messages); nothing was submitted."

    return BuiltAction(
        action="submit_concurrent_request",
        plsql=plsql,
        in_binds=binds,
        outputs={"request_id": "int"},
        summary={
            "action": "submit_concurrent_request",
            "application": binds["app"],
            "program": binds["prog"],
            "arguments": {f"argument{i}": binds[f"a{i}"] for i in range(1, len(args) + 1)},
            "description": description,
            "start_time": start_time,
            "operating_unit_id": binds.get("req_org_id"),
        },
        rollback_safe=True,
        success_check=ok,
    )


def build_cancel_request(request_id: Any) -> BuiltAction:
    try:
        rid = int(request_id)
    except (TypeError, ValueError) as exc:
        raise ActionError("cancel_concurrent_request needs a numeric 'request_id'.") from exc
    plsql = (
        "DECLARE\n"
        "  l_ok  BOOLEAN;\n"
        "  l_msg VARCHAR2(2000);\n"
        "BEGIN\n"
        "  l_ok := fnd_concurrent.cancel_request(:rid, l_msg);\n"
        "  :ok := CASE WHEN l_ok THEN 'Y' ELSE 'N' END;\n"
        "  :message := l_msg;\n"
        "END;"
    )
    return BuiltAction(
        action="cancel_concurrent_request",
        plsql=plsql,
        in_binds={"rid": rid},
        outputs={"ok": "str", "message": "str"},
        summary={"action": "cancel_concurrent_request", "request_id": rid},
        rollback_safe=False,
        success_check=_success_from("ok", ["Y"]),
    )


def build_respond_notification(
    notification_id: Any,
    result: Optional[str],
    comment: Optional[str],
    responder: str,
    allowed_results: Optional[list[str]] = None,
) -> BuiltAction:
    try:
        nid = int(notification_id)
    except (TypeError, ValueError) as exc:
        raise ActionError("respond_notification needs a numeric 'notification_id'.") from exc
    if allowed_results and result not in allowed_results:
        raise ActionError(
            f"'{result}' is not a valid response for notification {nid}. "
            f"Valid RESULT codes: {allowed_results}."
        )
    set_result = (
        "  wf_notification.setattrtext(:nid, 'RESULT', :result);\n" if result else ""
    )
    plsql = (
        "BEGIN\n"
        + set_result
        + "  wf_notification.respond(nid => :nid, respond_comment => :cmt, responder => :responder);\n"
        "END;"
    )
    binds: dict[str, Any] = {"nid": nid, "cmt": comment, "responder": responder.upper()}
    if result:
        binds["result"] = result
    return BuiltAction(
        action="respond_notification",
        plsql=plsql,
        in_binds=binds,
        outputs={},
        summary={
            "action": "respond_notification",
            "notification_id": nid,
            "result": result,
            "comment": comment,
            "responder": responder.upper(),
        },
        rollback_safe=False,
    )


_RAW_FORBIDDEN = re.compile(
    r"\b(COMMIT|ROLLBACK|SAVEPOINT|EXECUTE\s+IMMEDIATE|DBMS_SQL|DBMS_SCHEDULER|DBMS_JOB|"
    r"UTL_\w+|DROP|TRUNCATE|ALTER|GRANT|REVOKE|CREATE)\b",
    re.IGNORECASE,
)


def build_raw_plsql(
    block: str,
    binds: Optional[dict[str, Any]] = None,
    outputs: Optional[dict[str, str]] = None,
) -> BuiltAction:
    masked = mask_string_literals(strip_sql_comments(block or "")).strip()
    if not re.match(r"(BEGIN|DECLARE)\b", masked, re.IGNORECASE) or not re.search(
        r"\bEND\s*;?\s*$", masked, re.IGNORECASE
    ):
        raise ActionError("raw_plsql must be one anonymous block: BEGIN ... END; or DECLARE ... END;")
    hit = _RAW_FORBIDDEN.search(masked)
    if hit:
        raise ActionError(
            f"raw_plsql may not contain '{hit.group(0)}'. Transaction control belongs to "
            "this server (commit only after confirmation) and DDL/dynamic SQL is not allowed."
        )
    outputs = {k: (v or "str") for k, v in (outputs or {}).items()}
    for k, v in outputs.items():
        if v not in _TYPES:
            raise ActionError(f"Output '{k}' has unknown type '{v}'. Use one of {_TYPES}.")
    used = {m.group(1).lower() for m in _BIND_RE.finditer(masked)}
    given = {k.lower() for k in (binds or {})} | {k.lower() for k in outputs}
    reserved = _reserved_binds(used | given)
    if reserved:
        raise ActionError(f"Bind names {reserved} are Oracle reserved words; rename them.")
    if used != given:
        raise ActionError(
            f"Binds in the block {sorted(used)} must match binds+outputs given {sorted(given)}."
        )
    return BuiltAction(
        action="raw_plsql",
        plsql=block,
        in_binds=dict(binds or {}),
        outputs=outputs,
        summary={"action": "raw_plsql", "binds": dict(binds or {}), "outputs": outputs},
        rollback_safe=True,
        warnings=[
            "Free-form PL/SQL: the dry run rolls back, but autonomous transactions or "
            "APIs that commit internally cannot be undone. Review the block line by line."
        ],
    )


# ----------------------------------------------------------------- tokens


class TokenStore:
    def __init__(self) -> None:
        self._items: dict[str, PreparedAction] = {}
        self._lock = threading.Lock()

    def put(
        self,
        *,
        instance: str,
        built: BuiltAction,
        apps_user: str,
        responsibility: str,
        org_id: Optional[int],
        ttl_minutes: int,
    ) -> PreparedAction:
        now = time.time()
        item = PreparedAction(
            token=secrets.token_urlsafe(16),
            instance=instance,
            built=built,
            apps_user=apps_user,
            responsibility=responsibility,
            org_id=org_id,
            created=now,
            expires=now + ttl_minutes * 60,
        )
        with self._lock:
            self._purge(now)
            self._items[item.token] = item
        return item

    def take(self, token: str) -> PreparedAction:
        """Return and consume a token. Single use, even if execution fails."""
        with self._lock:
            now = time.time()
            item = self._items.get(token)
            if item is None:
                raise ActionError("Unknown token. Prepare the action again with ebs_prepare_action.")
            if item.used:
                raise ActionError("This token was already used. Prepare the action again.")
            if now > item.expires:
                del self._items[token]
                raise ActionError("This token expired. Prepare the action again.")
            item.used = True
            return item

    def _purge(self, now: float) -> None:
        for k in [k for k, v in self._items.items() if v.used or now > v.expires]:
            del self._items[k]

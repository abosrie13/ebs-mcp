"""ebs-query-mcp: MCP server for Oracle E-Business Suite R12.

Read side: guarded, read-only SQL plus data-dictionary / FND metadata tools.
Write side: EBS public PL/SQL APIs under FND_GLOBAL.APPS_INITIALIZE, always
prepare -> (optional dry run) -> human confirmation -> commit.
"""

from __future__ import annotations

import functools
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

import yaml
from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from . import __version__
from .actions import (
    ActionError,
    ActionRegistry,
    BuiltAction,
    TokenStore,
    build_cancel_request,
    build_raw_plsql,
    build_registered,
    build_respond_notification,
    build_submit_request,
)
from .audit import AuditLogger
from .config import DEFAULT_HOME, AppConfig, InstanceConfig, load_config
from .db import EbsDatabase, EbsError, QueryResult
from .models import SqlGuardError
from .sql_guard import enforce

logger = logging.getLogger(__name__)

READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)
PREPARE = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)

SERVER_INSTRUCTIONS = """\
Query and act on Oracle E-Business Suite (R12.1/R12.2) through a direct database
connection.

Reading: ebs_run_query runs ONE guarded SELECT/WITH as a read-only account inside a
read-only transaction. Explore before composing SQL: ebs_list_tables,
ebs_describe_table (columns, FND descriptions, keys, registered foreign keys),
ebs_search_columns, ebs_describe_flexfields (ATTRIBUTEn -> business prompt).
Read ebs_get_hints before trusting a join: _ALL tables need an ORG_ID filter
(org-striped views return nothing without MO context), _TL tables need
LANGUAGE = USERENV('LANG'), _F tables need an effective-date predicate, and
MTL_SYSTEM_ITEMS_B needs ORGANIZATION_ID. Use :binds for values.

Acting: nothing changes EBS without two calls. ebs_prepare_action builds the
PL/SQL (all values as binds), checks the EBS user holds the responsibility, and
returns a preview and a token; dry_run=true executes and rolls back where the
action supports it. Show the preview to the person, and only after their
explicit yes call ebs_commit_action(token, confirmed=true). Never confirm on the
person's behalf. Every response names the instance and whether it is production.
"""

mcp = MCPServer(name="ebs-query-mcp", version=__version__, instructions=SERVER_INSTRUCTIONS)


# ------------------------------------------------------------------ state


class _State:
    def __init__(self) -> None:
        self._cfg: Optional[AppConfig] = None
        self.active: Optional[str] = None
        self.dbs: dict[str, EbsDatabase] = {}
        self.tokens = TokenStore()
        self._registry: Optional[ActionRegistry] = None
        self._audit: Optional[AuditLogger] = None

    @property
    def cfg(self) -> AppConfig:
        if self._cfg is None:
            self._cfg = load_config()
        return self._cfg

    def inst(self) -> InstanceConfig:
        return self.cfg.instance(self.active)

    def db(self) -> EbsDatabase:
        inst = self.inst()
        if inst.name not in self.dbs:
            self.dbs[inst.name] = EbsDatabase(
                inst, self.cfg.limits, self.cfg.security.redact_columns
            )
        return self.dbs[inst.name]

    @property
    def registry(self) -> ActionRegistry:
        if self._registry is None:
            paths: list[str] = []
            for inst in self.cfg.instances.values():
                paths.extend(inst.actions.registry_paths)
            self._registry = ActionRegistry(sorted(set(paths)))
        return self._registry

    @property
    def audit(self) -> AuditLogger:
        if self._audit is None:
            a = self.cfg.audit
            self._audit = AuditLogger(
                Path(os.path.expanduser(a.path)), enabled=a.enabled, log_row_data=a.log_row_data
            )
        return self._audit


STATE = _State()


def _where() -> dict[str, Any]:
    inst = STATE.inst()
    return {"instance": inst.name, "environment": inst.environment}


def _audit(**kwargs: Any) -> None:
    try:
        STATE.audit.log(**kwargs)
    except Exception as exc:  # config not loadable -> nothing to audit to
        logger.warning("audit skipped: %s", exc)


def _tool(fn):
    """Uniform error envelope + audit for every tool."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        started = time.monotonic()
        name = fn.__name__
        try:
            out = fn(*args, **kwargs)
            status = "ok" if out.get("ok", True) else "error"
            _audit(
                tool=name,
                datasource=out.get("instance"),
                sql=out.pop("_audit_sql", None),
                status=status,
                row_count=out.get("row_count"),
                elapsed_ms=int((time.monotonic() - started) * 1000),
                extra=out.pop("_audit_extra", None),
            )
            return out
        except SqlGuardError as exc:
            payload = {"ok": False, "error": str(exc), "error_kind": "sql_guard",
                       "offending_token": exc.result.offending_token}
        except ActionError as exc:
            payload = {"ok": False, "error": str(exc), "error_kind": "invalid_action"}
        except EbsError as exc:
            payload = {"ok": False, "error": str(exc), "error_kind": "database",
                       "ora_code": exc.ora_code}
        except (ValueError, KeyError) as exc:
            payload = {"ok": False, "error": str(exc).strip("'\""), "error_kind": "config"}
        try:
            payload.update(_where())
        except Exception:
            pass
        _audit(
            tool=name,
            datasource=payload.get("instance"),
            status="error",
            ora_code=payload.get("ora_code"),
            elapsed_ms=int((time.monotonic() - started) * 1000),
            extra={"error": payload["error"][:500]},
        )
        return payload

    return wrapper


def _rows(res: QueryResult) -> list[dict[str, Any]]:
    return res.as_dicts()


def _q(sql: str, binds: Optional[dict[str, Any]] = None, max_rows: int = 500) -> QueryResult:
    """Internal metadata query (trusted SQL, still read-only)."""
    return STATE.db().query(sql, binds, max_rows=max_rows)


def _q_optional(sql: str, binds: dict[str, Any], warnings: list[str], what: str,
                max_rows: int = 500) -> list[dict[str, Any]]:
    try:
        return _rows(_q(sql, binds, max_rows))
    except EbsError as exc:
        warnings.append(f"{what} unavailable ({exc.ora_code or exc}); check grants for the read user.")
        return []


def _like(pattern: str) -> str:
    p = (pattern or "").strip().upper()
    if not p:
        return "%"
    return p if ("%" in p or "_" in p) else f"%{p}%"


# ------------------------------------------------------------------ instances


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_list_instances() -> dict[str, Any]:
    """List the configured EBS instances and which one is active."""
    cfg = STATE.cfg
    active = STATE.inst().name
    return {
        "ok": True,
        "active": active,
        "config_source": cfg.source,
        "instances": [
            {
                "name": i.name,
                "environment": i.environment,
                "description": i.description,
                "dsn": i.dsn,
                "actions_enabled": i.actions.enabled,
                "active": i.name == active,
            }
            for i in cfg.instances.values()
        ],
        **_where(),
    }


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_use_instance(instance: str) -> dict[str, Any]:
    """Switch the session to another configured EBS instance (e.g. UAT, PROD)."""
    inst = STATE.cfg.instance(instance)
    STATE.active = inst.name
    return {"ok": True, "message": f"Now using {inst.name} ({inst.environment}).", **_where()}


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_health_check(check_actions: bool = False) -> dict[str, Any]:
    """Connect and report EBS release, database, session user and action setup.

    check_actions=true also opens the action connection and validates the
    configured apps user and default responsibility (nothing is changed).
    """
    warnings: list[str] = []
    info = _q(
        """SELECT SYS_CONTEXT('USERENV','DB_NAME') AS db_name,
                  SYS_CONTEXT('USERENV','SESSION_USER') AS session_user,
                  SYS_CONTEXT('USERENV','CURRENT_SCHEMA') AS current_schema,
                  USERENV('LANG') AS lang
             FROM dual"""
    ).as_dicts()[0]
    release = _q_optional(
        "SELECT release_name FROM fnd_product_groups", {}, warnings, "EBS release"
    )
    version = _q_optional(
        "SELECT banner FROM v$version WHERE banner LIKE 'Oracle%'", {}, warnings, "DB version"
    )
    inst = STATE.inst()
    out: dict[str, Any] = {
        "ok": True,
        **info,
        "ebs_release": release[0]["RELEASE_NAME"] if release else None,
        "database": version[0]["BANNER"] if version else None,
        "default_org_id": inst.default_org_id,
        "actions": {
            "enabled": inst.actions.enabled,
            "apps_user": inst.actions.apps_user,
            "default_responsibility": inst.actions.default_responsibility,
            "allow_raw_plsql": inst.actions.allow_raw_plsql,
        },
        "warnings": warnings,
        **_where(),
    }
    if check_actions and inst.actions.enabled:
        built = build_raw_plsql("BEGIN :x := fnd_global.user_name; END;", {}, {"x": "str"})
        res = STATE.db().run_action(
            built.plsql, built.in_binds, built.outputs,
            apps_user=inst.actions.apps_user or "",
            responsibility_key=inst.actions.default_responsibility or "",
            org_id=None, mo_product=None, commit=False,
        )
        out["actions"]["check"] = {"apps_context": res["apps_context"],
                                   "fnd_global.user_name": res["outputs"].get("x")}
    return out


# ------------------------------------------------------------------ reading


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_run_query(
    sql: str,
    binds: Optional[dict[str, Any]] = None,
    max_rows: Optional[int] = None,
    org_id: Optional[int] = None,
) -> dict[str, Any]:
    """Run ONE read-only SELECT (or WITH ... SELECT) against EBS.

    Pass values as :binds ({"po_num": "1234"}), not inline literals.
    org_id sets the MOAC context so org-striped views (PO_HEADERS, AP_INVOICES)
    return rows; querying the _ALL table with an ORG_ID filter is preferred.
    Results are capped at max_rows (default from config); sensitive columns are
    masked.
    """
    cfg = STATE.cfg
    guard = enforce(
        sql,
        denied_table_patterns=cfg.security.denied_table_patterns,
        max_sql_chars=cfg.limits.max_sql_chars,
    )
    res = STATE.db().query(sql.rstrip().rstrip(";"), binds, max_rows=max_rows, org_id=org_id)
    return {
        "ok": True,
        "columns": res.columns,
        "rows": res.as_dicts(),
        "row_count": len(res.rows),
        "truncated": res.truncated,
        "elapsed_ms": res.elapsed_ms,
        "redacted_columns": res.redacted_columns,
        "warnings": guard.warnings + res.warnings
        + (["More rows exist; narrow the WHERE clause or raise max_rows."] if res.truncated else []),
        "_audit_sql": sql,
        **_where(),
    }


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_list_tables(
    pattern: str,
    owner: Optional[str] = None,
    include_views: bool = True,
    limit: int = 100,
) -> dict[str, Any]:
    """Find tables / views / APPS synonyms by name (LIKE pattern, % allowed).

    'PO_HEADERS' matches anything containing it. Adds the FND table
    description when the table is registered in FND_TABLES.
    """
    types = ["TABLE", "SYNONYM"] + (["VIEW"] if include_views else [])
    binds: dict[str, Any] = {"p": _like(pattern), "n": max(1, min(limit, 500))}
    owner_clause = ""
    if owner:
        owner_clause = "AND o.owner = UPPER(:o)"
        binds["o"] = owner
    type_list = ",".join(f"'{t}'" for t in types)
    base = f"""SELECT * FROM (
                 SELECT o.owner, o.object_name, o.object_type{{desc_col}}
                   FROM all_objects o {{desc_join}}
                  WHERE o.object_name LIKE :p ESCAPE '\\'
                    AND o.object_type IN ({type_list}) {owner_clause}
                  ORDER BY o.object_name, DECODE(o.owner,'APPS',0,1), o.owner)
               WHERE ROWNUM <= :n"""
    warnings: list[str] = []
    try:
        rows = _rows(_q(base.format(
            desc_col=", t.description",
            desc_join="LEFT JOIN fnd_tables t ON t.table_name = o.object_name",
        ), binds))
    except EbsError as exc:
        warnings.append(f"FND_TABLES descriptions unavailable ({exc.ora_code}).")
        rows = _rows(_q(base.format(desc_col="", desc_join=""), binds))
    return {"ok": True, "objects": rows, "row_count": len(rows), "warnings": warnings, **_where()}


def _resolve_object(name: str) -> tuple[str, str, str]:
    """Return (owner, object_name, object_type) for a table/view, following synonyms."""
    raw = name.strip().upper().replace('"', "")
    owner, _, obj = raw.rpartition(".")
    binds: dict[str, Any] = {"t": obj}
    if owner:
        binds["o"] = owner
        rows = _rows(_q(
            """SELECT owner, object_name, object_type FROM all_objects
                WHERE object_name = :t AND owner = :o
                  AND object_type IN ('TABLE','VIEW','SYNONYM')""", binds))
    else:
        rows = _rows(_q(
            """SELECT owner, object_name, object_type FROM all_objects
                WHERE object_name = :t AND object_type IN ('TABLE','VIEW','SYNONYM')
                ORDER BY DECODE(owner,'APPS',0,'PUBLIC',2,1)""", binds))
    if not rows:
        raise EbsError(f"No table, view or synonym named {raw} is visible to the read user.")
    r = rows[0]
    if r["OBJECT_TYPE"] == "SYNONYM":
        syn = _rows(_q(
            """SELECT table_owner, table_name FROM all_synonyms
                WHERE owner = :o AND synonym_name = :t""",
            {"o": r["OWNER"], "t": r["OBJECT_NAME"]}))
        if syn:
            target = _rows(_q(
                """SELECT owner, object_name, object_type FROM all_objects
                    WHERE owner = :o AND object_name = :t
                      AND object_type IN ('TABLE','VIEW')""",
                {"o": syn[0]["TABLE_OWNER"], "t": syn[0]["TABLE_NAME"]}))
            if target:
                t = target[0]
                return t["OWNER"], t["OBJECT_NAME"], t["OBJECT_TYPE"]
    return r["OWNER"], r["OBJECT_NAME"], r["OBJECT_TYPE"]


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_describe_table(name: str, include_view_sql: bool = True) -> dict[str, Any]:
    """Columns, data types, FND column descriptions, keys and registered
    foreign keys of an EBS table or view (synonyms are followed).

    Foreign keys come from FND_FOREIGN_KEYS -- the joins Oracle registered for
    the table -- so use them to build joins instead of guessing.
    """
    owner, col_obj, otype = _resolve_object(name)
    warnings: list[str] = []
    # EBS 12.2 online patching: APPS.PO_HEADERS_ALL is a synonym for the
    # editioning view PO.PO_HEADERS_ALL# over the real table PO.PO_HEADERS_ALL.
    # Columns come from the view (no hidden SYS_NC columns); keys, indexes and
    # FND metadata belong to the table name without '#'.
    obj = col_obj
    if col_obj.endswith("#") and otype == "VIEW":
        obj = col_obj[:-1]
        otype = "TABLE (12.2 editioning view)"
    key_obj = obj
    cols = _rows(_q(
        """SELECT c.column_id, c.column_name, c.data_type,
                  CASE WHEN c.data_type IN ('VARCHAR2','CHAR','NVARCHAR2') THEN c.char_length
                       WHEN c.data_type = 'NUMBER' THEN c.data_precision END AS length,
                  c.nullable
             FROM all_tab_columns c
            WHERE c.owner = :o AND c.table_name = :t
            ORDER BY c.column_id""", {"o": owner, "t": col_obj}, max_rows=1000))
    descs = _q_optional(
        """SELECT fc.column_name, fc.description
             FROM fnd_tables ft
             JOIN fnd_columns fc ON fc.application_id = ft.application_id AND fc.table_id = ft.table_id
            WHERE ft.table_name = :t AND fc.description IS NOT NULL""",
        {"t": obj}, warnings, "FND column descriptions", max_rows=1000)
    dmap = {d["COLUMN_NAME"]: d["DESCRIPTION"] for d in descs}
    for c in cols:
        if c["COLUMN_NAME"] in dmap:
            c["DESCRIPTION"] = dmap[c["COLUMN_NAME"]]
    table_desc = _q_optional(
        "SELECT description FROM fnd_tables WHERE table_name = :t", {"t": obj}, warnings,
        "FND table description", max_rows=1)
    keys = _q_optional(
        """SELECT con.constraint_name, con.constraint_type,
                  LISTAGG(cc.column_name, ', ') WITHIN GROUP (ORDER BY cc.position) AS columns
             FROM all_constraints con
             JOIN all_cons_columns cc ON cc.owner = con.owner AND cc.constraint_name = con.constraint_name
            WHERE con.owner = :o AND con.table_name = :t AND con.constraint_type IN ('P','U')
            GROUP BY con.constraint_name, con.constraint_type""",
        {"o": owner, "t": key_obj}, warnings, "DB constraints")
    if not keys:
        keys = _q_optional(
            """SELECT ui.index_name AS constraint_name, 'UNIQUE INDEX' AS constraint_type,
                      LISTAGG(ic.column_name, ', ') WITHIN GROUP (ORDER BY ic.column_position) AS columns
                 FROM all_indexes ui
                 JOIN all_ind_columns ic ON ic.index_owner = ui.owner AND ic.index_name = ui.index_name
                WHERE ui.table_owner = :o AND ui.table_name = :t AND ui.uniqueness = 'UNIQUE'
                GROUP BY ui.index_name""",
            {"o": owner, "t": key_obj}, warnings, "unique indexes")
    fks = _q_optional(
        """SELECT fk.foreign_key_name, pt.table_name AS references_table,
                  LISTAGG(c.column_name, ', ') WITHIN GROUP (ORDER BY fkc.foreign_key_sequence) AS columns
             FROM fnd_tables t
             JOIN fnd_foreign_keys fk ON fk.application_id = t.application_id AND fk.table_id = t.table_id
             JOIN fnd_tables pt ON pt.application_id = fk.primary_key_application_id
                               AND pt.table_id = fk.primary_key_table_id
             JOIN fnd_foreign_key_columns fkc ON fkc.application_id = fk.application_id
                                             AND fkc.table_id = fk.table_id
                                             AND fkc.foreign_key_id = fk.foreign_key_id
             JOIN fnd_columns c ON c.application_id = fkc.application_id
                               AND c.table_id = fkc.table_id AND c.column_id = fkc.column_id
            WHERE t.table_name = :t
            GROUP BY fk.foreign_key_name, pt.table_name
            ORDER BY pt.table_name""",
        {"t": obj}, warnings, "FND foreign keys", max_rows=300)
    out: dict[str, Any] = {
        "ok": True,
        "owner": owner,
        "name": obj,
        "type": otype,
        "description": table_desc[0]["DESCRIPTION"] if table_desc else None,
        "columns": cols,
        "keys": keys,
        "foreign_keys": fks,
        "warnings": warnings,
        **_where(),
    }
    if otype == "VIEW" and include_view_sql:
        text = _q_optional(
            "SELECT text FROM all_views WHERE owner = :o AND view_name = :t",
            {"o": owner, "t": obj}, warnings, "view text", max_rows=1)
        out["view_sql"] = text[0]["TEXT"] if text else None
    if obj.endswith("_ALL"):
        out["hint"] = "Org-striped table: filter ORG_ID (see ebs_get_hints('moac'))."
    elif obj.endswith("_TL"):
        out["hint"] = "Translation table: add LANGUAGE = USERENV('LANG')."
    elif obj.endswith("_F"):
        out["hint"] = "Date-tracked: add an effective_start_date/effective_end_date predicate."
    return out


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_search_columns(
    term: str,
    table_pattern: Optional[str] = None,
    search_descriptions: bool = True,
    limit: int = 100,
) -> dict[str, Any]:
    """Find where something is stored: column names matching `term`, plus FND
    column descriptions containing it (e.g. term='need by date').
    """
    n = max(1, min(limit, 500))
    tp = _like(table_pattern) if table_pattern else "%"
    by_name = _rows(_q(
        """SELECT * FROM (
             SELECT c.owner, c.table_name, c.column_name, c.data_type
               FROM all_tab_columns c
              WHERE c.column_name LIKE :p ESCAPE '\\' AND c.table_name LIKE :tp ESCAPE '\\'
                AND c.owner NOT IN ('SYS','SYSTEM')
              ORDER BY c.table_name, c.column_name)
           WHERE ROWNUM <= :n""",
        {"p": _like(term.replace(" ", "_")), "tp": tp, "n": n}))
    warnings: list[str] = []
    by_desc: list[dict[str, Any]] = []
    if search_descriptions:
        by_desc = _q_optional(
            """SELECT * FROM (
                 SELECT ft.table_name, fc.column_name, fc.description
                   FROM fnd_columns fc
                   JOIN fnd_tables ft ON ft.application_id = fc.application_id AND ft.table_id = fc.table_id
                  WHERE UPPER(fc.description) LIKE :d AND ft.table_name LIKE :tp ESCAPE '\\'
                  ORDER BY ft.table_name, fc.column_name)
               WHERE ROWNUM <= :n""",
            {"d": f"%{term.upper()}%", "tp": tp, "n": n}, warnings, "FND description search")
    return {"ok": True, "by_column_name": by_name, "by_description": by_desc,
            "warnings": warnings, **_where()}


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_describe_flexfields(
    table_name: Optional[str] = None,
    flexfield_name: Optional[str] = None,
    context: Optional[str] = None,
) -> dict[str, Any]:
    """Map descriptive flexfield columns (ATTRIBUTE1..n) to their business
    prompts, contexts and value sets -- for a table (e.g. PO_HEADERS_ALL) or a
    DFF name. Context 'Global Data Elements' applies to every row.
    """
    if not table_name and not flexfield_name:
        raise ValueError("Give table_name or flexfield_name.")
    rows = _rows(_q(
        """SELECT df.application_table_name AS table_name,
                  df.descriptive_flexfield_name AS flexfield_name,
                  df.title,
                  df.context_column_name,
                  u.descriptive_flex_context_code AS context,
                  u.application_column_name AS column_name,
                  u.end_user_column_name AS segment_name,
                  u.form_left_prompt AS prompt,
                  u.column_seq_num AS seq,
                  u.required_flag,
                  vs.flex_value_set_name AS value_set
             FROM fnd_descriptive_flexs_vl df
             JOIN fnd_descr_flex_col_usage_vl u
               ON u.application_id = df.application_id
              AND u.descriptive_flexfield_name = df.descriptive_flexfield_name
             LEFT JOIN fnd_flex_value_sets vs ON vs.flex_value_set_id = u.flex_value_set_id
            WHERE u.enabled_flag = 'Y'
              AND df.descriptive_flexfield_name NOT LIKE '$SRS$%'
              AND (:t IS NULL OR df.application_table_name = UPPER(:t))
              AND (:f IS NULL OR df.descriptive_flexfield_name = :f)
              AND (:c IS NULL OR u.descriptive_flex_context_code = :c)
            ORDER BY df.descriptive_flexfield_name, u.descriptive_flex_context_code, u.column_seq_num""",
        {"t": table_name, "f": flexfield_name, "c": context}, max_rows=2000))
    return {"ok": True, "segments": rows, "row_count": len(rows), **_where()}


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_get_hints(topic: Optional[str] = None) -> dict[str, Any]:
    """EBS know-how: join traps, table maps, and implementation/setup guides
    (setup order, where each setup is stored, required profiles, common errors).
    Join topics: moac, translation, date_effective, lookups, flexfields, items,
    purchasing, payables, receivables_om, gl, concurrent, workflow, users.
    Setup topics start with setup_ (setup_foundation, setup_inventory_org,
    setup_items, setup_purchasing, ...). No topic = index of all topics.
    Read the setup_ topic before doing or checking a setup.
    """
    data = load_knowledge()
    if not topic:
        return {"ok": True, "topics": {k: v.get("summary") for k, v in data.items()}}
    key = topic.strip().lower()
    if key not in data:
        near = sorted(k for k in data if key in k or k in key)
        return {"ok": False, "error": f"Unknown topic '{topic}'.",
                "did_you_mean": near or None, "topics": sorted(data)}
    return {"ok": True, "topic": key, **data[key]}


def _knowledge_dirs() -> list[Path]:
    """Shared knowledge shipped with the package, then the person's private folder
    ($EBS_MCP_KNOWLEDGE or ~/.ebs-query/knowledge), which is never part of the repo."""
    dirs = [Path(__file__).parent / "knowledge"]
    private = os.environ.get("EBS_MCP_KNOWLEDGE")
    dirs.append(Path(private).expanduser() if private else DEFAULT_HOME / "knowledge")
    return dirs


def load_knowledge() -> dict[str, dict[str, Any]]:
    """Merge every *.yaml topic file. A topic found in several files keeps the
    first summary and concatenates rules (private notes extend shared topics)."""
    merged: dict[str, dict[str, Any]] = {}
    for folder in _knowledge_dirs():
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.yaml")):
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for name, body in data.items():
                body = dict(body or {})
                key = str(name).lower()
                if key not in merged:
                    merged[key] = body
                    continue
                cur = merged[key]
                for field, value in body.items():
                    if isinstance(value, list):
                        cur[field] = list(cur.get(field) or []) + value
                    else:
                        cur.setdefault(field, value)
    return merged


# ------------------------------------------------------------------ business lookups


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_my_access(user_name: Optional[str] = None) -> dict[str, Any]:
    """Active responsibilities (keys and names) of an EBS user -- by default the
    configured actions.apps_user. Use a key from here as `responsibility`.
    """
    user = user_name or STATE.inst().actions.apps_user
    if not user:
        raise ValueError("Give user_name (no actions.apps_user configured).")
    rows = _rows(_q(
        """SELECT r.responsibility_key, r.responsibility_name, a.application_short_name,
                  g.start_date, g.end_date
             FROM fnd_user u
             JOIN fnd_user_resp_groups g ON g.user_id = u.user_id
             JOIN fnd_responsibility_vl r ON r.responsibility_id = g.responsibility_id
                                         AND r.application_id = g.responsibility_application_id
             JOIN fnd_application a ON a.application_id = r.application_id
            WHERE u.user_name = UPPER(:u)
              AND TRUNC(SYSDATE) BETWEEN TRUNC(g.start_date) AND NVL(TRUNC(g.end_date), TRUNC(SYSDATE))
              AND TRUNC(SYSDATE) BETWEEN TRUNC(r.start_date) AND NVL(TRUNC(r.end_date), TRUNC(SYSDATE))
            ORDER BY r.responsibility_name""", {"u": user}))
    return {"ok": True, "user_name": user.upper(), "responsibilities": rows, **_where()}


def _program_params(application_id: int, program: str) -> list[dict[str, Any]]:
    rows = _rows(_q(
        """SELECT u.column_seq_num AS seq, u.end_user_column_name AS name,
                  u.form_left_prompt AS prompt, u.required_flag, u.display_flag,
                  u.default_type, u.default_value, vs.flex_value_set_name AS value_set
             FROM fnd_descr_flex_col_usage_vl u
             LEFT JOIN fnd_flex_value_sets vs ON vs.flex_value_set_id = u.flex_value_set_id
            WHERE u.application_id = :a
              AND u.descriptive_flexfield_name = '$SRS$.' || :p
              AND u.enabled_flag = 'Y'
            ORDER BY u.column_seq_num""", {"a": application_id, "p": program}))
    for i, r in enumerate(rows, start=1):
        r["ARGUMENT"] = f"argument{i}"
    return rows


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_find_concurrent_program(term: str, include_parameters: bool = True, limit: int = 15) -> dict[str, Any]:
    """Find concurrent programs by user name or short name and show their
    parameters in argument order -- exactly what submit_concurrent_request needs.
    """
    progs = _rows(_q(
        """SELECT * FROM (
             SELECT p.application_id, a.application_short_name AS application,
                    p.concurrent_program_name AS program, p.user_concurrent_program_name AS name,
                    p.enabled_flag, p.description, p.execution_method_code
               FROM fnd_concurrent_programs_vl p
               JOIN fnd_application a ON a.application_id = p.application_id
              WHERE UPPER(p.user_concurrent_program_name) LIKE :t
                 OR p.concurrent_program_name LIKE :t
              ORDER BY p.enabled_flag DESC, p.user_concurrent_program_name)
           WHERE ROWNUM <= :n""", {"t": _like(term), "n": max(1, min(limit, 100))}))
    if include_parameters:
        for p in progs[:5]:
            p["PARAMETERS"] = _program_params(p["APPLICATION_ID"], p["PROGRAM"])
    return {"ok": True, "programs": progs, **_where()}


_REQUEST_SQL = """
SELECT r.request_id, r.parent_request_id, a.application_short_name AS application,
       p.concurrent_program_name AS program, p.user_concurrent_program_name AS program_name,
       r.phase_code, r.status_code, lp.meaning AS phase, ls.meaning AS status,
       u.user_name AS requested_by, r.request_date, r.actual_start_date,
       r.actual_completion_date, r.completion_text, r.argument_text,
       r.logfile_name, r.outfile_name
  FROM fnd_concurrent_requests r
  JOIN fnd_concurrent_programs_vl p ON p.concurrent_program_id = r.concurrent_program_id
                                   AND p.application_id = r.program_application_id
  JOIN fnd_application a ON a.application_id = p.application_id
  LEFT JOIN fnd_user u ON u.user_id = r.requested_by
  LEFT JOIN fnd_lookups lp ON lp.lookup_type = 'CP_PHASE_CODE' AND lp.lookup_code = r.phase_code
  LEFT JOIN fnd_lookups ls ON ls.lookup_type = 'CP_STATUS_CODE' AND ls.lookup_code = r.status_code
"""


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_request_status(request_id: int) -> dict[str, Any]:
    """Phase/status, timings, completion text, arguments, log/output file
    names and child requests of a concurrent request.
    """
    rows = _rows(_q(_REQUEST_SQL + " WHERE r.request_id = :rid", {"rid": int(request_id)}, 1))
    if not rows:
        return {"ok": False, "error": f"Request {request_id} not found.", **_where()}
    children = _rows(_q(_REQUEST_SQL + " WHERE r.parent_request_id = :rid ORDER BY r.request_id",
                        {"rid": int(request_id)}, 100))
    return {"ok": True, "request": rows[0], "children": children, **_where()}


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_list_requests(
    user_name: Optional[str] = None,
    program: Optional[str] = None,
    status_code: Optional[str] = None,
    days: int = 1,
    limit: int = 50,
) -> dict[str, Any]:
    """Recent concurrent requests, newest first. Filter by requester, program
    (user or short name, LIKE) and status_code (E=Error, G=Warning, C=Normal...).
    """
    rows = _rows(_q(
        "SELECT * FROM (" + _REQUEST_SQL + """
          WHERE r.request_date >= SYSDATE - :d
            AND (:u IS NULL OR u.user_name = UPPER(:u))
            AND (:p IS NULL OR UPPER(p.user_concurrent_program_name) LIKE :p
                 OR p.concurrent_program_name LIKE :p)
            AND (:s IS NULL OR r.status_code = UPPER(:s))
          ORDER BY r.request_id DESC) WHERE ROWNUM <= :n""",
        {"d": max(0.01, float(days)), "u": user_name,
         "p": _like(program) if program else None, "s": status_code,
         "n": max(1, min(limit, 500))}))
    return {"ok": True, "requests": rows, "row_count": len(rows), **_where()}


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_list_notifications(
    user_name: Optional[str] = None, status: str = "OPEN", limit: int = 25
) -> dict[str, Any]:
    """Workflow notifications in a user's worklist (roles included) -- by
    default the configured apps user. status: OPEN, CLOSED, CANCELED.
    """
    user = user_name or STATE.inst().actions.apps_user
    if not user:
        raise ValueError("Give user_name (no actions.apps_user configured).")
    rows = _rows(_q(
        """SELECT * FROM (
             SELECT n.notification_id, n.status, n.recipient_role, n.message_type,
                    n.message_name, n.subject, n.from_user, n.begin_date, n.due_date
               FROM wf_notifications n
              WHERE n.status = UPPER(:st)
                AND n.recipient_role IN (SELECT ur.role_name FROM wf_user_roles ur
                                          WHERE ur.user_name = UPPER(:u))
              ORDER BY n.begin_date DESC)
           WHERE ROWNUM <= :n""", {"st": status, "u": user, "n": max(1, min(limit, 200))}))
    return {"ok": True, "user_name": user.upper(), "notifications": rows,
            "row_count": len(rows), **_where()}


def _notification(nid: int) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    head = _rows(_q(
        """SELECT notification_id, status, recipient_role, original_recipient, message_type,
                  message_name, subject, from_user, begin_date, due_date, end_date, responder,
                  context
             FROM wf_notifications WHERE notification_id = :n""", {"n": nid}, 1))
    if not head:
        raise EbsError(f"Notification {nid} not found.")
    attrs = _rows(_q(
        """SELECT na.name, ma.display_name, ma.type, ma.subtype, ma.format,
                  na.text_value, na.number_value, na.date_value
             FROM wf_notification_attributes na
             JOIN wf_notifications n ON n.notification_id = na.notification_id
             LEFT JOIN wf_message_attributes_vl ma
               ON ma.message_type = n.message_type AND ma.message_name = n.message_name
              AND ma.name = na.name
            WHERE na.notification_id = :n
            ORDER BY ma.sequence""", {"n": nid}, 300))
    results: list[dict[str, Any]] = []
    res_attr = next((a for a in attrs if a["NAME"] == "RESULT" and a.get("FORMAT")), None)
    if res_attr:
        results = _rows(_q(
            """SELECT lookup_code, meaning FROM wf_lookups
                WHERE lookup_type = :lt ORDER BY lookup_code""", {"lt": res_attr["FORMAT"]}, 50))
    return head[0], attrs, results


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_notification_detail(notification_id: int) -> dict[str, Any]:
    """A workflow notification: header, message attributes (SEND = info shown
    to the approver, RESPOND = what the response sets) and the allowed RESULT
    codes for respond_notification.
    """
    head, attrs, results = _notification(int(notification_id))
    return {"ok": True, "notification": head, "attributes": attrs,
            "allowed_results": results, **_where()}


# ------------------------------------------------------------------ actions


BUILTIN_ACTIONS = {
    "submit_concurrent_request": {
        "description": "Submit a concurrent program (FND_REQUEST.SUBMIT_REQUEST).",
        "params": {
            "application": "program's application short name (from ebs_find_concurrent_program)",
            "program": "concurrent program short name",
            "arguments": "list of argument values in parameter order (internal values)",
            "description": "optional request description",
            "start_time": "optional 'DD-MON-YYYY HH24:MI:SS' to schedule",
            "org_id": "operating unit for the request (defaults to the action org_id / default_org_id)",
        },
        "dry_run_supported": True,
    },
    "cancel_concurrent_request": {
        "description": "Cancel a pending/running request (FND_CONCURRENT.CANCEL_REQUEST).",
        "params": {"request_id": "request id"},
        "dry_run_supported": False,
    },
    "respond_notification": {
        "description": "Approve/reject/respond to a workflow notification (WF_NOTIFICATION.RESPOND).",
        "params": {
            "notification_id": "notification id",
            "result": "RESULT lookup code, e.g. APPROVED / REJECTED (see ebs_notification_detail)",
            "comment": "optional note",
        },
        "dry_run_supported": False,
    },
}


@mcp.tool(annotations=READ_ONLY)
@_tool
def ebs_list_actions() -> dict[str, Any]:
    """Actions ebs_prepare_action accepts on this instance, with parameters."""
    inst = STATE.inst()
    reg = STATE.registry
    return {
        "ok": True,
        "actions_enabled": inst.actions.enabled,
        "builtin": BUILTIN_ACTIONS,
        "registered": [d.public() for d in reg.actions.values()],
        "raw_plsql_allowed": inst.actions.allow_raw_plsql,
        "registry_errors": reg.errors,
        **_where(),
    }


def _build(action: str, params: dict[str, Any], apps_user: str, allow_any_recipient: bool,
           org_id: Optional[int] = None) -> BuiltAction:
    inst = STATE.inst()
    if action == "submit_concurrent_request":
        built = build_submit_request(
            params.get("application", ""), params.get("program", ""),
            params.get("arguments"), params.get("description"), params.get("start_time"),
            org_id=params.get("org_id", org_id),
        )
        prog = _rows(_q(
            """SELECT p.application_id, p.enabled_flag, p.user_concurrent_program_name AS name
                 FROM fnd_concurrent_programs_vl p
                 JOIN fnd_application a ON a.application_id = p.application_id
                WHERE a.application_short_name = :a AND p.concurrent_program_name = :p""",
            {"a": built.in_binds["app"], "p": built.in_binds["prog"]}, 1))
        if not prog:
            raise ActionError(
                f"Program {built.in_binds['app']}/{built.in_binds['prog']} not found. "
                "Use ebs_find_concurrent_program for the exact short names."
            )
        if prog[0]["ENABLED_FLAG"] != "Y":
            raise ActionError(f"Program {prog[0]['NAME']} is disabled.")
        pdefs = _program_params(prog[0]["APPLICATION_ID"], built.in_binds["prog"])
        args = list(params.get("arguments") or [])
        if len(args) > len(pdefs):
            raise ActionError(f"{len(args)} arguments given but the program has {len(pdefs)} parameters.")
        mapping = []
        for i, pd in enumerate(pdefs):
            val = args[i] if i < len(args) else None
            if (val is None or val == "") and pd["REQUIRED_FLAG"] == "Y" and not pd["DEFAULT_VALUE"]:
                raise ActionError(
                    f"argument{i + 1} ({pd['PROMPT']}) is required and has no default."
                )
            if (val is None or val == "") and pd["DEFAULT_VALUE"]:
                built.warnings.append(
                    f"argument{i + 1} ({pd['PROMPT']}) is empty: the form default "
                    f"({pd['DEFAULT_TYPE']}: {pd['DEFAULT_VALUE']}) is NOT applied by "
                    "FND_REQUEST -- pass the value explicitly if it is needed."
                )
            mapping.append({"argument": f"argument{i + 1}", "prompt": pd["PROMPT"],
                            "value": val, "value_set": pd["VALUE_SET"]})
        built.summary["program_name"] = prog[0]["NAME"]
        built.summary["arguments"] = mapping
        return built
    if action == "cancel_concurrent_request":
        built = build_cancel_request(params.get("request_id"))
        req = _rows(_q("SELECT phase_code FROM fnd_concurrent_requests WHERE request_id = :r",
                       {"r": built.in_binds["rid"]}, 1))
        if not req:
            raise ActionError(f"Request {built.in_binds['rid']} not found.")
        if req[0]["PHASE_CODE"] == "C":
            raise ActionError(f"Request {built.in_binds['rid']} is already completed.")
        return built
    if action == "respond_notification":
        nid = int(params.get("notification_id"))
        head, _attrs, results = _notification(nid)
        if head["STATUS"] != "OPEN":
            raise ActionError(f"Notification {nid} is {head['STATUS']}, not OPEN.")
        roles = {r["ROLE_NAME"] for r in _rows(_q(
            "SELECT role_name FROM wf_user_roles WHERE user_name = UPPER(:u)", {"u": apps_user}, 2000))}
        if head["RECIPIENT_ROLE"] not in roles and not allow_any_recipient:
            raise ActionError(
                f"Notification {nid} belongs to {head['RECIPIENT_ROLE']}, not to "
                f"{apps_user.upper()}. Only your own worklist can be answered."
            )
        built = build_respond_notification(
            nid, params.get("result"), params.get("comment"), apps_user,
            [r["LOOKUP_CODE"] for r in results] or None,
        )
        built.summary["subject"] = head["SUBJECT"]
        return built
    if action == "raw_plsql":
        if not inst.actions.allow_raw_plsql:
            raise ActionError("raw_plsql is disabled on this instance (actions.allow_raw_plsql).")
        return build_raw_plsql(params.get("block", ""), params.get("binds"), params.get("outputs"))
    defn = STATE.registry.get(action)
    if defn is None:
        raise ActionError(f"Unknown action '{action}'. See ebs_list_actions.")
    return build_registered(defn, params)


@mcp.tool(annotations=PREPARE)
@_tool
def ebs_prepare_action(
    action: str,
    params: Optional[dict[str, Any]] = None,
    responsibility: Optional[str] = None,
    org_id: Optional[int] = None,
    apps_user: Optional[str] = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Step 1 of 2 for any change in EBS. Validates the request and returns a
    preview, the exact PL/SQL (values as binds) and a single-use token.

    action: a built-in (submit_concurrent_request, cancel_concurrent_request,
    respond_notification), a registered API from ebs_list_actions, or
    raw_plsql (params: block, binds, outputs) when enabled.
    responsibility: FND responsibility_key to run under (see ebs_my_access);
    defaults to the configured one. dry_run=true executes and ROLLS BACK when
    the action supports it, so the API's own validation shows up now.

    Nothing is changed by this call. Show the preview to the person and call
    ebs_commit_action only after their explicit yes.
    """
    inst = STATE.inst()
    a = inst.actions
    if not a.enabled:
        raise ActionError(
            f"Actions are disabled on {inst.name}. Set actions.enabled: true (with db_user, "
            "apps_user) in config.yaml to allow changes."
        )
    if inst.environment.lower().startswith("prod") and not a.allow_on_production:
        raise ActionError(
            f"{inst.name} is marked production: actions are blocked. Use a test/UAT "
            "instance, or set actions.allow_on_production: true deliberately in config.yaml."
        )
    if apps_user and a.apps_user and apps_user.upper() != a.apps_user.upper() and not a.allow_user_override:
        raise ActionError(
            f"This server acts only as {a.apps_user.upper()} (actions.allow_user_override is off)."
        )
    user = apps_user or a.apps_user
    resp = responsibility or a.default_responsibility
    if not user or not resp:
        raise ActionError("No EBS user/responsibility: set actions.apps_user and "
                          "actions.default_responsibility, or pass them.")
    effective_org = org_id if org_id is not None else inst.default_org_id
    built = _build(action, dict(params or {}), user, a.allow_user_override, effective_org)

    dry: Optional[dict[str, Any]] = None
    if dry_run:
        if built.rollback_safe:
            dry = STATE.db().run_action(
                built.plsql, built.in_binds, built.outputs,
                apps_user=user, responsibility_key=resp, org_id=effective_org,
                mo_product=built.mo_product, commit=False, success_check=built.success_check,
            )
            dry["note"] = "Executed and rolled back -- nothing was saved."
        else:
            built.warnings.append(f"{built.action} cannot be dry-run safely; preview only.")

    item = STATE.tokens.put(
        instance=inst.name, built=built, apps_user=user, responsibility=resp,
        org_id=effective_org, ttl_minutes=a.token_ttl_minutes,
    )
    return {
        "ok": True,
        "token": item.token,
        "expires_in_minutes": a.token_ttl_minutes,
        "preview": built.summary,
        "runs_as": {"apps_user": user.upper(), "responsibility": resp.upper(), "org_id": effective_org},
        "plsql": built.plsql,
        "dry_run": dry,
        "warnings": built.warnings,
        "next_step": (
            "Show this preview to the person"
            + (" -- this is a PRODUCTION instance" if inst.environment.lower().startswith("prod") else "")
            + ". Only after their explicit yes, call ebs_commit_action(token, confirmed=true)."
        ),
        "_audit_extra": {"action": built.action, "phase": "prepare", "summary": built.summary,
                         "dry_run": bool(dry)},
        **_where(),
    }


@mcp.tool(annotations=WRITE)
@_tool
def ebs_commit_action(token: str, confirmed: bool = False) -> dict[str, Any]:
    """Step 2 of 2: execute a prepared action and COMMIT (only if the API
    reports success; otherwise it is rolled back). Requires confirmed=true,
    which you may set only after the person explicitly said yes to the preview.
    Tokens are single-use and expire.
    """
    if not confirmed:
        return {"ok": False, "error": "confirmed must be true -- ask the person first.", **_where()}
    item = STATE.tokens.take(token)
    if item.instance != STATE.inst().name:
        raise ActionError(
            f"Token was prepared on {item.instance} but the session is on {STATE.inst().name}."
        )
    b = item.built
    res = STATE.db().run_action(
        b.plsql, b.in_binds, b.outputs,
        apps_user=item.apps_user, responsibility_key=item.responsibility, org_id=item.org_id,
        mo_product=b.mo_product, commit=True, success_check=b.success_check,
    )
    out: dict[str, Any] = {"ok": res["success"], "action": b.action, **res}
    if b.action == "submit_concurrent_request" and res["success"]:
        out["next_step"] = f"Track it with ebs_request_status({res['outputs'].get('request_id')})."
    if not res["success"]:
        out["error"] = res["failure_reason"]
    out["_audit_extra"] = {"action": b.action, "phase": "commit", "summary": b.summary,
                           "committed": res["committed"], "outputs": res["outputs"],
                           "fnd_messages": res["fnd_messages"]}
    out.update(_where())
    return out


# ------------------------------------------------------------------ entry point


def main() -> None:
    """Run the server over stdio."""
    logging.basicConfig(
        level=os.environ.get("EBS_LOG_LEVEL", "WARNING").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

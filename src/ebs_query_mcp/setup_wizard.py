"""Interactive first-time setup: `ebs-query-mcp-setup`.

Asks for one EBS instance, writes ~/.ebs-query/config.yaml and .env (passwords
are typed by the person, hidden, and only stored in .env), tests the database
connection, checks the EBS user and responsibility, and prints the command that
registers the server with Claude. Run it again to add or update an instance.

Non-interactive (for scripted installs / tests): --answers answers.json, where
the JSON holds the same keys as the questions (passwords may come from env vars
named in the file instead).
"""

from __future__ import annotations

import argparse
import getpass
import glob
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import yaml

from .config import DEFAULT_HOME


# ------------------------------------------------------------------ prompting

class Asker:
    def __init__(self, answers: Optional[dict[str, Any]] = None):
        self.answers = answers

    def ask(self, key: str, question: str, default: Optional[str] = None,
            required: bool = True, pattern: Optional[str] = None, hint: str = "") -> str:
        if self.answers is not None:
            value = self.answers.get(key, default)
            value = "" if value is None else str(value)
            if required and not value:
                raise SystemExit(f"answers file: '{key}' is required")
            return value
        if hint:
            print(f"  ({hint})")
        while True:
            shown = f" [{default}]" if default else ""
            value = input(f"{question}{shown}: ").strip() or (default or "")
            if not value and not required:
                return ""
            if not value:
                print("  This one is required.")
                continue
            if pattern and not re.fullmatch(pattern, value):
                print("  That doesn't look right, please try again.")
                continue
            return value

    def yes(self, key: str, question: str, default: bool = True) -> bool:
        if self.answers is not None:
            v = self.answers.get(key, default)
            return v if isinstance(v, bool) else str(v).lower() in ("y", "yes", "true", "1")
        d = "Y/n" if default else "y/N"
        value = input(f"{question} [{d}]: ").strip().lower()
        return default if not value else value in ("y", "yes")

    def secret(self, key: str, question: str) -> str:
        if self.answers is not None:
            env = self.answers.get(f"{key}_env")
            value = os.environ.get(env, "") if env else str(self.answers.get(key, ""))
            if not value:
                raise SystemExit(f"answers file: '{key}' (or '{key}_env') is required")
            return value
        while True:
            value = getpass.getpass(f"{question} (typing is hidden): ")
            if value:
                return value
            print("  Required.")


# ------------------------------------------------------------------ helpers

def _find_instant_client() -> Optional[str]:
    patterns = [r"C:\oracle\instantclient*", r"C:\instantclient*",
                str(Path.home() / "instantclient*"), "/opt/oracle/instantclient*"]
    for pat in patterns:
        for path in sorted(glob.glob(pat), reverse=True):
            if Path(path, "oci.dll").exists() or list(Path(path).glob("libclntsh*")):
                return path
    return None


def _env_name(instance: str, what: str) -> str:
    return f"EBS_{re.sub(r'[^A-Z0-9]', '_', instance.upper())}_{what}_PASSWORD"


def _write_env(path: Path, values: dict[str, str]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else [
        "# EBS MCP passwords. Never share or commit this file."]
    keys = set(values)
    lines = [ln for ln in lines if ln.split("=", 1)[0].strip() not in keys]
    lines += [f"{k}={v}" for k, v in values.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _connect(dsn: str, user: str, password: str, thick_dir: Optional[str]):
    import oracledb
    if thick_dir and oracledb.is_thin_mode():
        oracledb.init_oracle_client(lib_dir=thick_dir)
    return oracledb.connect(user=user, password=password, dsn=dsn)


def _probe(dsn: str, user: str, password: str, thick_dir: Optional[str],
           apps_user: Optional[str], resp_key: Optional[str]) -> dict[str, Any]:
    """Connect as the read user and report what we can verify."""
    out: dict[str, Any] = {"ok": False}
    try:
        conn = _connect(dsn, user, password, thick_dir)
    except Exception as exc:  # noqa: BLE001 -- report every driver error plainly
        msg = str(exc)
        out["error"] = msg.splitlines()[0]
        if "DPY-3015" in msg:
            out["fix"] = ("This database uses an old password type that needs Oracle Instant "
                          "Client (free download from oracle.com, Basic package). Unzip it, e.g. to "
                          "C:\\oracle\\instantclient_19, then run this setup again.")
        elif "DPY-6005" in msg or "ORA-12170" in msg or "timed out" in msg.lower():
            out["fix"] = "Cannot reach the database: is the VPN on, and are host/port right?"
        elif "ORA-01017" in msg:
            out["fix"] = "Wrong user name or password."
        elif "ORA-12514" in msg:
            out["fix"] = "Host and port answer, but the service name is wrong."
        return out
    with conn:
        cur = conn.cursor()
        cur.execute("ALTER SESSION SET CURRENT_SCHEMA = APPS")
        cur.execute("SELECT release_name FROM fnd_product_groups")
        out["ebs_release"] = cur.fetchone()[0]
        out["ok"] = True
        if apps_user:
            cur.execute("SELECT user_id, employee_id FROM fnd_user WHERE user_name = UPPER(:u) "
                        "AND NVL(end_date, SYSDATE + 1) > SYSDATE", u=apps_user)
            row = cur.fetchone()
            out["apps_user_ok"] = bool(row)
            out["apps_user_has_employee"] = bool(row and row[1])
            if row and resp_key:
                cur.execute(
                    "SELECT COUNT(*) FROM fnd_user_resp_groups g JOIN fnd_responsibility r "
                    "ON r.responsibility_id = g.responsibility_id AND r.application_id = g.responsibility_application_id "
                    "WHERE g.user_id = :id AND r.responsibility_key = UPPER(:k) "
                    "AND NVL(g.end_date, SYSDATE + 1) > SYSDATE", id=row[0], k=resp_key)
                out["responsibility_ok"] = cur.fetchone()[0] > 0
    return out


def _register_command(home: Path) -> str:
    exe = Path(sys.executable).with_name("ebs-query-mcp.exe" if os.name == "nt" else "ebs-query-mcp")
    env = "" if home == DEFAULT_HOME else f'--env EBS_MCP_CONFIG="{home / "config.yaml"}" '
    return f'claude mcp add --scope user {env}EBS -- "{exe}"'


# ------------------------------------------------------------------ main flow

def run(home: Path, asker: Asker, test_connection: bool = True) -> dict[str, Any]:
    print("\nEBS MCP setup -- one EBS instance at a time. Press Enter to accept [defaults].\n")
    home.mkdir(parents=True, exist_ok=True)
    cfg_path, env_path = home / "config.yaml", home / ".env"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    data = data or {}

    name = asker.ask("instance", "Short name for this instance (e.g. UAT, DEV, PROD)", "UAT",
                     pattern=r"[A-Za-z][A-Za-z0-9_]{0,19}").upper()
    env = asker.ask("environment", "Is it 'test' or 'production'?", "test", pattern=r"test|production")
    print("\nDatabase address -- ask the DBA, or in EBS: System Administrator > Oracle Applications "
          "Manager > Dashboard / Hosts shows the DB host; port and service are in the DB tier details.")
    host = asker.ask("host", "Database host", pattern=r"[A-Za-z0-9.\-]+")
    port = asker.ask("port", "Database port", "1521", pattern=r"\d{2,5}")
    service = asker.ask("service", "Database service name (often the instance SID, e.g. VIS)")
    dsn = f"{host}:{port}/{service}"

    read_user = asker.ask("read_user", "Database user for reading (a read-only user is best, e.g. XX_MCP_RO)",
                          "XX_MCP_RO").upper()
    read_pw = asker.secret("read_password", f"Password for {read_user}")
    read_env = _env_name(name, "READ")

    thick = _find_instant_client()
    thick_dir = asker.ask("instant_client", "Oracle Instant Client folder (leave empty if not installed)",
                          thick or "", required=False,
                          hint="Only needed when the connection test says DPY-3015 (old password type)")

    org = asker.ask("default_org_id", "Default operating unit ORG_ID (optional, Enter to skip)", "",
                    required=False, pattern=r"\d*")

    actions_on = False
    action: dict[str, Any] = {"enabled": False}
    env_values = {read_env: read_pw}
    if asker.yes("enable_actions", "Allow changes (actions) on this instance? Every change still needs "
                 "a test run and your yes", env != "production"):
        actions_on = True
        db_user = asker.ask("action_db_user", "Database user that runs EBS APIs", "APPS").upper()
        if db_user == read_user:
            action_env = read_env
        else:
            action_env = _env_name(name, db_user)
            env_values[action_env] = asker.secret("action_password", f"Password for {db_user}")
        apps_user = asker.ask("apps_user", "Your EBS login name (actions run as this user)").upper()
        resp = asker.ask("responsibility", "Default responsibility key (e.g. SYSTEM_ADMINISTRATOR)",
                         "SYSTEM_ADMINISTRATOR").upper()
        action = {"enabled": True, "db_user": db_user, "db_password_env": action_env,
                  "apps_user": apps_user, "default_responsibility": resp,
                  "allow_user_override": False, "allow_raw_plsql": False}
        if env == "production":
            action["allow_on_production"] = asker.yes(
                "allow_on_production", "This is PRODUCTION. Really allow changes here?", False)

    inst: dict[str, Any] = {"description": f"EBS {name}", "environment": env, "dsn": dsn,
                            "read_user": read_user, "read_password_env": read_env,
                            "current_schema": "APPS"}
    if org:
        inst["default_org_id"] = int(org)
    if thick_dir:
        inst["thick_mode_lib_dir"] = thick_dir
    inst["actions"] = action

    result: dict[str, Any] = {"instance": name, "dsn": dsn}
    if test_connection:
        print("\nTesting the connection ...")
        probe = _probe(dsn, read_user, read_pw, thick_dir or None,
                       action.get("apps_user"), action.get("default_responsibility"))
        result["probe"] = probe
        if probe["ok"]:
            print(f"  Connected. EBS release {probe['ebs_release']}.")
            if actions_on:
                print(f"  EBS user {action['apps_user']}: {'found' if probe.get('apps_user_ok') else 'NOT FOUND / end-dated'}"
                      + ("" if probe.get("apps_user_has_employee") else " (no employee linked: preparer/buyer/approver actions need one)"))
                if probe.get("apps_user_ok"):
                    print(f"  Responsibility {action['default_responsibility']}: "
                          f"{'assigned' if probe.get('responsibility_ok') else 'NOT assigned to this user'}")
        else:
            print(f"  Connection failed: {probe.get('error')}")
            if probe.get("fix"):
                print(f"  What to do: {probe['fix']}")
            if not asker.yes("save_anyway", "Save the settings anyway?", True):
                return result

    if cfg_path.exists():
        backup = cfg_path.with_name(f"config.yaml.bak-{datetime.now():%Y%m%d%H%M%S}")
        shutil.copy2(cfg_path, backup)
        result["backup"] = str(backup)
    data.setdefault("instances", {})[name] = inst
    data.setdefault("default_instance", name)
    data.setdefault("limits", {"max_rows": 500, "hard_max_rows": 5000, "query_timeout_seconds": 60})
    data.setdefault("audit", {"enabled": True, "path": str(home / "audit.jsonl"), "log_row_data": False})
    cfg_path.write_text("# Written by ebs-query-mcp-setup. Passwords are in .env next to this file.\n"
                        + yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    _write_env(env_path, env_values)
    knowledge = home / "knowledge"
    knowledge.mkdir(exist_ok=True)
    readme = knowledge / "README.txt"
    if not readme.exists():
        readme.write_text(
            "Private EBS notes for this laptop only (never shared).\n"
            "Add *.yaml files shaped like the MCP's knowledge files, e.g.\n\n"
            "setup_purchasing:\n  rules:\n    - \"At client X approvals use AME, not position hierarchy.\"\n"
            "my_client_notes:\n  summary: Things specific to my client\n  rules:\n    - \"...\"\n",
            encoding="utf-8")

    result.update(config=str(cfg_path), env=str(env_path), register=_register_command(home))
    print(f"\nSaved {cfg_path}\nSaved {env_path} (passwords; keep it private)")
    print("\nLast step -- register with Claude (run once in a terminal):\n")
    print("  " + result["register"])
    print("\nThen open a NEW chat and ask: \"run ebs_health_check\".\n")
    return result


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="ebs-query-mcp-setup", description=__doc__.splitlines()[0])
    p.add_argument("--home", default=str(DEFAULT_HOME), help="settings folder (default ~/.ebs-query)")
    p.add_argument("--answers", help="JSON file with answers (non-interactive)")
    p.add_argument("--no-test", action="store_true", help="skip the connection test")
    args = p.parse_args(argv)
    answers = json.loads(Path(args.answers).read_text(encoding="utf-8")) if args.answers else None
    try:
        run(Path(args.home).expanduser(), Asker(answers), test_connection=not args.no_test)
    except KeyboardInterrupt:
        print("\nCancelled; nothing was saved.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Configuration: one or more EBS instances, limits, security and audit.

Lookup order for the config file:

1. ``$EBS_MCP_CONFIG``
2. ``~/.ebs-query/config.yaml``
3. ``./config.yaml``

If no file exists, a single instance named ``DEFAULT`` is built from the
environment (``EBS_DSN``, ``EBS_READ_USER``, ``EBS_READ_PASSWORD``, ...), which
is enough to get started.

Passwords are never written in config.yaml itself: each one is read from the
environment variable the file names (``read_password_env``). A ``.env`` file
next to config.yaml is loaded first, so the variables can live there.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, Field

__all__ = [
    "ActionsConfig",
    "AppConfig",
    "InstanceConfig",
    "load_config",
]

DEFAULT_HOME = Path.home() / ".ebs-query"

#: Columns whose values never leave this server, whatever the query asks for.
DEFAULT_REDACT_COLUMNS = [
    "%PASSWORD%",
    "ENCRYPTED_%",
    "BANK_ACCOUNT_NUM%",
    "IBAN%",
    "NATIONAL_IDENTIFIER",
    "CARD_NUMBER%",
    "CCNUMBER",
]

#: Tables that are blocked outright for ad-hoc SQL.
DEFAULT_DENIED_TABLES = [
    "FND_ORACLE_USERID",
    "FND_VAULT%",
    "SYS.%",
    "DBA_USERS",
    "USER$",
]


class ActionsConfig(BaseModel):
    """Write-side settings for one instance. Off unless switched on."""

    enabled: bool = False
    #: DB account that can execute the EBS public APIs (usually APPS).
    db_user: Optional[str] = None
    db_password_env: Optional[str] = None
    #: The EBS application user the actions run as (FND_USER.USER_NAME).
    apps_user: Optional[str] = None
    #: Default responsibility key (FND_RESPONSIBILITY.RESPONSIBILITY_KEY).
    default_responsibility: Optional[str] = None
    #: Let a tool call name a different apps user than ``apps_user``.
    allow_user_override: bool = False
    #: Allow free-form PL/SQL blocks (still prepare -> confirm -> commit).
    allow_raw_plsql: bool = False
    #: Extra YAML file(s) of registered PL/SQL API actions.
    registry_paths: list[str] = Field(default_factory=list)
    #: Actions on an instance whose environment is "production" are refused
    #: unless this is set on purpose.
    allow_on_production: bool = False
    #: Minutes a prepared action stays valid.
    token_ttl_minutes: int = 15


class InstanceConfig(BaseModel):
    name: str = "DEFAULT"
    description: Optional[str] = None
    #: "production" or "test" -- shown on every response.
    environment: str = "test"
    #: Easy Connect string: host:port/service_name
    dsn: str
    read_user: str
    read_password_env: str = "EBS_READ_PASSWORD"
    #: Unqualified names resolve against this schema (APPS for EBS).
    current_schema: Optional[str] = "APPS"
    default_org_id: Optional[int] = None
    #: Instant Client folder -> thick mode. Needed for 11gR2 databases
    #: (EBS 12.1.3 is often on 11.2.0.4) and for old 10G password verifiers.
    thick_mode_lib_dir: Optional[str] = None
    actions: ActionsConfig = Field(default_factory=ActionsConfig)

    def read_password(self) -> str:
        return _require_env(self.read_password_env, f"read password for {self.name}")

    def action_password(self) -> str:
        if not self.actions.db_password_env:
            raise ValueError(
                f"Instance {self.name}: actions.db_password_env is not set in config.yaml."
            )
        return _require_env(self.actions.db_password_env, f"action password for {self.name}")


class LimitsConfig(BaseModel):
    max_rows: int = 500
    hard_max_rows: int = 5000
    query_timeout_seconds: int = 60
    max_sql_chars: int = 50_000
    max_cell_chars: int = 4000


class SecurityConfig(BaseModel):
    denied_table_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_DENIED_TABLES))
    redact_columns: list[str] = Field(default_factory=lambda: list(DEFAULT_REDACT_COLUMNS))


class AuditConfig(BaseModel):
    enabled: bool = True
    path: str = str(DEFAULT_HOME / "audit.jsonl")
    log_row_data: bool = False


class AppConfig(BaseModel):
    default_instance: Optional[str] = None
    instances: dict[str, InstanceConfig]
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    audit: AuditConfig = Field(default_factory=AuditConfig)
    source: Optional[str] = None

    def instance(self, name: Optional[str]) -> InstanceConfig:
        key = name or self.default_instance or next(iter(self.instances))
        for k, inst in self.instances.items():
            if k.upper() == key.upper():
                return inst
        raise KeyError(
            f"Unknown EBS instance '{key}'. Known: {', '.join(self.instances)}."
        )


# ---------------------------------------------------------------- helpers


def _require_env(var: str, what: str) -> str:
    value = os.environ.get(var)
    if not value:
        raise ValueError(
            f"Environment variable {var} ({what}) is not set. Put it in the .env "
            "file next to config.yaml or in the MCP server's env block."
        )
    return value


def load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines; existing env vars win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _candidate_paths() -> list[Path]:
    paths: list[Path] = []
    env = os.environ.get("EBS_MCP_CONFIG")
    if env:
        paths.append(Path(env).expanduser())
    paths.append(DEFAULT_HOME / "config.yaml")
    paths.append(Path.cwd() / "config.yaml")
    return paths


def _from_env() -> AppConfig:
    dsn = os.environ.get("EBS_DSN")
    user = os.environ.get("EBS_READ_USER")
    if not dsn or not user:
        raise ValueError(
            "No EBS configuration found. Create ~/.ebs-query/config.yaml (see "
            "config.example.yaml) or set EBS_DSN, EBS_READ_USER and "
            "EBS_READ_PASSWORD."
        )
    actions = ActionsConfig(
        enabled=os.environ.get("EBS_ACTIONS_ENABLED", "").lower() in ("1", "true", "yes"),
        db_user=os.environ.get("EBS_ACTION_USER"),
        db_password_env="EBS_ACTION_PASSWORD" if os.environ.get("EBS_ACTION_USER") else None,
        apps_user=os.environ.get("EBS_APPS_USER"),
        default_responsibility=os.environ.get("EBS_RESPONSIBILITY"),
    )
    org = os.environ.get("EBS_ORG_ID")
    inst = InstanceConfig(
        name="DEFAULT",
        dsn=dsn,
        read_user=user,
        default_org_id=int(org) if org else None,
        thick_mode_lib_dir=os.environ.get("EBS_INSTANT_CLIENT"),
        environment=os.environ.get("EBS_ENVIRONMENT", "test"),
        actions=actions,
    )
    return AppConfig(default_instance="DEFAULT", instances={"DEFAULT": inst}, source="environment")


def parse_config(data: dict[str, Any], source: Optional[str] = None) -> AppConfig:
    raw_instances = data.get("instances") or {}
    if not raw_instances:
        raise ValueError(f"{source or 'config'}: 'instances' is empty.")
    instances = {}
    for name, body in raw_instances.items():
        body = dict(body or {})
        body.setdefault("name", name)
        instances[name] = InstanceConfig(**body)
    return AppConfig(
        default_instance=data.get("default_instance"),
        instances=instances,
        limits=LimitsConfig(**(data.get("limits") or {})),
        security=SecurityConfig(**(data.get("security") or {})),
        audit=AuditConfig(**(data.get("audit") or {})),
        source=source,
    )


def load_config() -> AppConfig:
    for path in _candidate_paths():
        if path.is_file():
            load_dotenv(path.parent / ".env")
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            return parse_config(data, source=str(path))
    load_dotenv(DEFAULT_HOME / ".env")
    load_dotenv(Path.cwd() / ".env")
    return _from_env()

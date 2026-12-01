"""Server wiring tests that need no database."""

import asyncio

import pytest

from ebs_query_mcp import server
from ebs_query_mcp.config import parse_config


@pytest.fixture(autouse=True)
def fake_config(tmp_path, monkeypatch):
    cfg = parse_config(
        {
            "default_instance": "UAT",
            "instances": {
                "UAT": {"dsn": "localhost:1521/EBS", "read_user": "XX_RO"},
                "PROD": {
                    "dsn": "prod:1521/EBS", "read_user": "XX_RO", "environment": "production",
                    "actions": {"enabled": True, "db_user": "APPS", "apps_user": "JDOE",
                                "default_responsibility": "PURCHASING_SUPER_USER",
                                "allow_on_production": True},
                },
            },
            "audit": {"path": str(tmp_path / "audit.jsonl")},
        },
        source="test",
    )
    monkeypatch.setattr(server.STATE, "_cfg", cfg)
    monkeypatch.setattr(server.STATE, "active", None)
    monkeypatch.setattr(server.STATE, "_audit", None)
    yield cfg


EXPECTED_TOOLS = {
    "ebs_list_instances", "ebs_use_instance", "ebs_health_check", "ebs_run_query",
    "ebs_list_tables", "ebs_describe_table", "ebs_search_columns", "ebs_describe_flexfields",
    "ebs_get_hints", "ebs_my_access", "ebs_find_concurrent_program", "ebs_request_status",
    "ebs_list_requests", "ebs_list_notifications", "ebs_notification_detail",
    "ebs_list_actions", "ebs_prepare_action", "ebs_commit_action",
}


def test_tools_registered_with_schemas():
    tools = asyncio.run(server.mcp.list_tools())
    names = {t.name for t in tools}
    assert EXPECTED_TOOLS <= names
    run_query = next(t for t in tools if t.name == "ebs_run_query")
    assert "sql" in run_query.input_schema["properties"]
    assert "sql" in run_query.input_schema.get("required", [])


def test_guard_rejects_before_touching_db():
    out = server.ebs_run_query("DELETE FROM po_headers_all")
    assert out["ok"] is False and out["error_kind"] == "sql_guard"
    assert out["instance"] == "UAT"


def test_actions_disabled_by_default():
    out = server.ebs_prepare_action("cancel_concurrent_request", {"request_id": 1})
    assert out["ok"] is False and "disabled" in out["error"]


def test_user_override_refused():
    server.ebs_use_instance("prod")
    out = server.ebs_prepare_action("fnd_user_set_end_date", {"user_name": "x"}, apps_user="SOMEONE")
    assert out["ok"] is False and "acts only as JDOE" in out["error"]


def test_production_blocks_actions_unless_allowed(fake_config):
    server.ebs_use_instance("prod")
    fake_config.instances["PROD"].actions.allow_on_production = False
    out = server.ebs_prepare_action("fnd_user_set_end_date", {"user_name": "x"})
    assert out["ok"] is False and "production" in out["error"]


def test_commit_requires_confirmation_and_valid_token():
    out = server.ebs_commit_action("nope", confirmed=False)
    assert out["ok"] is False and "confirmed" in out["error"]
    out = server.ebs_commit_action("nope", confirmed=True)
    assert out["ok"] is False and out["error_kind"] == "invalid_action"


def test_instances_and_hints():
    out = server.ebs_list_instances()
    assert out["active"] == "UAT" and len(out["instances"]) == 2
    assert server.ebs_use_instance("prod")["environment"] == "production"
    assert "moac" in server.ebs_get_hints()["topics"]
    assert server.ebs_get_hints("moac")["rules"]
    assert server.ebs_list_actions()["registry_errors"] == []


def test_setup_knowledge_and_private_merge(tmp_path, monkeypatch):
    monkeypatch.setenv("EBS_MCP_KNOWLEDGE", str(tmp_path))
    topics = server.ebs_get_hints()["topics"]
    assert {"setup_foundation", "setup_purchasing", "setup_inventory_org"} <= set(topics)
    for name in topics:  # every topic has a summary and every check is a single SELECT
        body = server.ebs_get_hints(name)
        assert body["summary"]
        for check in body.get("checks") or []:
            assert check["sql"].lstrip().upper().startswith(("SELECT", "WITH"))
    shared = len(server.ebs_get_hints("setup_purchasing")["rules"])
    (tmp_path / "mine.yaml").write_text(
        "setup_purchasing:\n  rules: ['private note']\nmy_client:\n  summary: local only\n",
        encoding="utf-8")
    merged = server.ebs_get_hints("setup_purchasing")
    assert len(merged["rules"]) == shared + 1 and merged["rules"][-1] == "private note"
    assert "my_client" in server.ebs_get_hints()["topics"]
    assert server.ebs_get_hints("purchasing_setup")["ok"] is False


def test_audit_written(fake_config, tmp_path):
    server.ebs_run_query("DROP TABLE x")
    text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert "ebs_run_query" in text

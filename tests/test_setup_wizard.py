"""Setup wizard writes a config the server can load, without touching a database."""

import json

import yaml

from ebs_query_mcp import setup_wizard
from ebs_query_mcp.config import parse_config


def _answers(tmp_path, **extra):
    data = {
        "instance": "uat", "environment": "test", "host": "db.example.com", "port": "1531",
        "service": "EBSUAT", "read_user": "xx_mcp_ro", "read_password": "r3ad",
        "instant_client": "", "default_org_id": "204", "enable_actions": True,
        "action_db_user": "apps", "action_password": "app5", "apps_user": "jdoe",
        "responsibility": "purchasing_super_user", **extra,
    }
    path = tmp_path / "answers.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_wizard_writes_loadable_config_and_env(tmp_path):
    home = tmp_path / "home"
    assert setup_wizard.main(["--home", str(home), "--answers", str(_answers(tmp_path)), "--no-test"]) == 0
    data = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    cfg = parse_config(data, "test")
    inst = cfg.instance("UAT")
    assert inst.dsn == "db.example.com:1531/EBSUAT" and inst.read_user == "XX_MCP_RO"
    assert inst.default_org_id == 204 and inst.actions.enabled and inst.actions.apps_user == "JDOE"
    assert inst.actions.allow_on_production is False
    env = (home / ".env").read_text(encoding="utf-8")
    assert "EBS_UAT_READ_PASSWORD=r3ad" in env and "EBS_UAT_APPS_PASSWORD=app5" in env
    assert "r3ad" not in (home / "config.yaml").read_text(encoding="utf-8")   # passwords only in .env
    assert (home / "knowledge" / "README.txt").exists()


def test_wizard_adds_second_instance_and_keeps_first(tmp_path):
    home = tmp_path / "home"
    setup_wizard.main(["--home", str(home), "--answers", str(_answers(tmp_path)), "--no-test"])
    second = _answers(tmp_path, instance="prod", environment="production", enable_actions=False)
    setup_wizard.main(["--home", str(home), "--answers", str(second), "--no-test"])
    cfg = parse_config(yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8")), "test")
    assert set(cfg.instances) == {"UAT", "PROD"} and cfg.default_instance == "UAT"
    assert cfg.instance("PROD").actions.enabled is False
    assert list(home.glob("config.yaml.bak-*"))            # previous file kept as a backup
    env = (home / ".env").read_text(encoding="utf-8")
    assert env.count("EBS_UAT_READ_PASSWORD=") == 1 and "EBS_PROD_READ_PASSWORD=r3ad" in env

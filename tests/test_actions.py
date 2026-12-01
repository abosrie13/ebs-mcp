import time

import pytest

from ebs_query_mcp.actions import (
    ActionError,
    ActionRegistry,
    TokenStore,
    _parse_def,
    build_cancel_request,
    build_raw_plsql,
    build_registered,
    build_respond_notification,
    build_submit_request,
)


def test_shipped_registry_loads_cleanly():
    reg = ActionRegistry()
    assert reg.errors == []
    assert {"po_cancel_document", "fnd_user_add_responsibility",
            "fnd_user_set_end_date", "fnd_profile_save"} <= set(reg.actions)


def test_registered_coercion_defaults_and_required():
    defn = ActionRegistry().get("po_cancel_document")
    built = build_registered(defn, {"po_header_id": "123", "cancel_reason": "dup", "org_id": 204})
    assert built.in_binds["po_header_id"] == 123
    assert built.in_binds["doc_subtype"] == "STANDARD"
    assert built.in_binds["po_line_id"] is None
    assert built.success_check({"return_status": "S"}) is None
    assert "rolled back" in built.success_check({"return_status": "E"})
    with pytest.raises(ActionError, match="required"):
        build_registered(defn, {"po_header_id": 1, "org_id": 204})
    with pytest.raises(ActionError, match="must be one of"):
        build_registered(defn, {"po_header_id": 1, "org_id": 204, "cancel_reason": "x",
                                "cancel_reqs_flag": "MAYBE"})
    with pytest.raises(ActionError, match="Unknown parameter"):
        build_registered(defn, {"po_header_id": 1, "bogus": 1})


def test_registry_rejects_undeclared_binds():
    with pytest.raises(ActionError, match="not declared"):
        _parse_def("x", {"plsql": "BEGIN foo(:a, :b); END;", "params": {"a": {}}}, "test")
    with pytest.raises(ActionError, match="never uses"):
        _parse_def("x", {"plsql": "BEGIN foo(:a); END;", "params": {"a": {}, "b": {}}}, "test")
    # a bind-like token inside a string literal is not a bind
    _parse_def("x", {"plsql": "BEGIN foo(:a, ':not_a_bind'); END;", "params": {"a": {}}}, "test")


def test_reserved_bind_names_refused():
    with pytest.raises(ActionError, match="reserved"):
        _parse_def("x", {"plsql": "BEGIN foo(:uid); END;", "params": {"uid": {}}}, "test")
    with pytest.raises(ActionError, match="reserved"):
        build_raw_plsql("BEGIN :user := 1; END;", {}, {"user": "str"})


def test_date_param_coercion():
    defn = ActionRegistry().get("fnd_user_set_end_date")
    built = build_registered(defn, {"user_name": "jdoe", "end_date": "2026-12-31"})
    assert built.in_binds["end_date"].year == 2026
    with pytest.raises(ActionError, match="date"):
        build_registered(defn, {"user_name": "jdoe", "end_date": "31/12/2026"})


def test_submit_request_uses_binds_only():
    built = build_submit_request("po", "poxpopdoi", ["1", None, "x'); drop table t; --"])
    assert "drop table" not in built.plsql.lower()
    assert built.in_binds["a3"] == "x'); drop table t; --"
    assert built.in_binds["app"] == "PO" and built.in_binds["prog"] == "POXPOPDOI"
    assert "argument3 => :a3" in built.plsql
    assert built.success_check({"request_id": 0}) is not None
    assert built.success_check({"request_id": 42}) is None


def test_cancel_and_respond_builders():
    assert build_cancel_request("77").in_binds == {"rid": 77}
    with pytest.raises(ActionError):
        build_cancel_request("abc")
    built = build_respond_notification(5, "APPROVED", "ok", "jdoe", ["APPROVED", "REJECTED"])
    assert built.in_binds["responder"] == "JDOE"
    with pytest.raises(ActionError, match="not a valid response"):
        build_respond_notification(5, "MAYBE", None, "jdoe", ["APPROVED", "REJECTED"])


@pytest.mark.parametrize("block", [
    "BEGIN update x set y = 1; COMMIT; END;",
    "BEGIN EXECUTE IMMEDIATE 'drop table x'; END;",
    "BEGIN utl_http.request('http://x'); END;",
    "SELECT 1 FROM dual",
])
def test_raw_plsql_rejections(block):
    with pytest.raises(ActionError):
        build_raw_plsql(block)


def test_raw_plsql_bind_match():
    ok = build_raw_plsql("BEGIN :x := fnd_global.user_name; END;", {}, {"x": "str"})
    assert ok.outputs == {"x": "str"}
    with pytest.raises(ActionError, match="must match"):
        build_raw_plsql("BEGIN :x := :y; END;", {}, {"x": "str"})


def test_tokens_single_use_and_expiry():
    store = TokenStore()
    built = build_cancel_request(1)
    item = store.put(instance="UAT", built=built, apps_user="u", responsibility="r",
                     org_id=None, ttl_minutes=15)
    assert store.take(item.token) is item
    with pytest.raises(ActionError, match="already used|Unknown"):
        store.take(item.token)
    old = store.put(instance="UAT", built=built, apps_user="u", responsibility="r",
                    org_id=None, ttl_minutes=15)
    old.expires = time.time() - 1
    with pytest.raises(ActionError, match="expired"):
        store.take(old.token)

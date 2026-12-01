import pytest

from ebs_query_mcp.config import DEFAULT_DENIED_TABLES
from ebs_query_mcp.sql_guard import check_sql


@pytest.mark.parametrize("sql", [
    "SELECT segment1 FROM po_headers_all WHERE org_id = :org",
    "WITH x AS (SELECT 1 a FROM dual) SELECT a FROM x",
    "SELECT 'please DELETE this' AS note FROM dual",
    "select * from ap_invoices_all;",
])
def test_allowed(sql):
    assert check_sql(sql).allowed


@pytest.mark.parametrize("sql", [
    "UPDATE po_headers_all SET segment1 = 'x'",
    "SELECT 1 FROM dual; DROP TABLE x",
    "BEGIN fnd_request.submit_request('PO','X'); END;",
    "SELECT dbms_pipe.receive_message('x') FROM dual",
    "SELECT utl_http.request('http://evil') FROM dual",
    "",
])
def test_rejected(sql):
    assert not check_sql(sql).allowed


def test_deny_list_defaults():
    r = check_sql("SELECT * FROM apps.fnd_oracle_userid", denied_table_patterns=DEFAULT_DENIED_TABLES)
    assert not r.allowed and r.matched_pattern == "FND_ORACLE_USERID"
    r = check_sql("SELECT * FROM sys.user$", denied_table_patterns=DEFAULT_DENIED_TABLES)
    assert not r.allowed

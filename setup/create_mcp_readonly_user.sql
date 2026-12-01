-- =====================================================================
-- Read-only database account for the EBS MCP (ebs-query-mcp)
-- Target: NON-PRODUCTION EBS R12.1 / R12.2 instance
--
-- What it creates:
--   XX_MCP_RO        login account (CREATE SESSION only)
--   XX_MCP_RO_ROLE   SELECT on APPS tables/views/synonyms of the main
--                    modules + EXECUTE on MO_GLOBAL (operating-unit context)
-- The account cannot insert/update/delete anything.
--
-- PART A runs as SYSTEM (or another DBA account).
-- PART B runs as APPS. On 12.2 it uses AD_ZD.GRANT_PRIVS so the grants
--        survive online patching cycles.
-- =====================================================================

-- ---------------------------------------------------------------------
-- PART A  (connect as SYSTEM)
-- ---------------------------------------------------------------------
CREATE USER xx_mcp_ro IDENTIFIED BY "&xx_mcp_ro_password";
GRANT CREATE SESSION TO xx_mcp_ro;
CREATE ROLE xx_mcp_ro_role;
GRANT xx_mcp_ro_role TO xx_mcp_ro;
ALTER USER xx_mcp_ro DEFAULT ROLE ALL;
GRANT SELECT ON sys.v_$version TO xx_mcp_ro;     -- optional: DB version in health check

-- ---------------------------------------------------------------------
-- PART B  (connect as APPS)
-- ---------------------------------------------------------------------
SET SERVEROUTPUT ON SIZE UNLIMITED
DECLARE
  l_122     BOOLEAN;
  l_release fnd_product_groups.release_name%TYPE;
  l_ok      PLS_INTEGER := 0;
  l_skip    PLS_INTEGER := 0;

  PROCEDURE grant_one(p_priv VARCHAR2, p_obj VARCHAR2) IS
  BEGIN
    IF l_122 THEN
      EXECUTE IMMEDIATE 'BEGIN ad_zd.grant_privs(:1, :2, :3); END;'
        USING p_priv, p_obj, 'XX_MCP_RO_ROLE';
    ELSE
      EXECUTE IMMEDIATE 'GRANT ' || p_priv || ' ON apps."' || p_obj || '" TO xx_mcp_ro_role';
    END IF;
    l_ok := l_ok + 1;
  EXCEPTION
    WHEN OTHERS THEN
      l_skip := l_skip + 1;
      IF l_skip <= 50 THEN
        dbms_output.put_line('skipped ' || p_obj || ': ' || SUBSTR(SQLERRM, 1, 120));
      END IF;
  END;
BEGIN
  SELECT release_name INTO l_release FROM fnd_product_groups WHERE ROWNUM = 1;
  l_122 := l_release LIKE '12.2%';
  dbms_output.put_line('EBS release ' || l_release);

  FOR r IN (
    SELECT object_name
      FROM user_objects
     WHERE object_type IN ('TABLE', 'VIEW', 'SYNONYM')
       AND status = 'VALID'
       AND REGEXP_LIKE(object_name,
             '^(FND|WF|PO|POR|PON|ICX|RCV|AP|IBY|CE|AR|RA|HZ|OE|WSH|QP|MTL|INV|CST|BOM|WIP|'
          || 'GL|XLA|FA|ZX|HR|PER|PAY|PA|OKC|ORG|JTF)_')
       AND object_name NOT IN ('FND_ORACLE_USERID')
       AND object_name NOT LIKE 'FND_VAULT%'
       AND object_name NOT LIKE '%$%'
  ) LOOP
    grant_one('SELECT', r.object_name);
  END LOOP;

  grant_one('EXECUTE', 'MO_GLOBAL');

  dbms_output.put_line('granted: ' || l_ok || ', skipped: ' || l_skip);
END;
/

-- ---------------------------------------------------------------------
-- Check (as XX_MCP_RO): should return the EBS release
-- ---------------------------------------------------------------------
-- ALTER SESSION SET CURRENT_SCHEMA = APPS;
-- SELECT release_name FROM fnd_product_groups;

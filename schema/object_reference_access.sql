-- The authenticated service writer owns the reference through its ordinary
-- tenant binding and its issuer's canonical template. No version is bound to
-- the login. Historical enrollments are operator evidence only.
DO $tapdb_retire_reference_enrollment$
DECLARE
    scope_schema NAME := current_schema();
    operator_role NAME;
    prior REGCLASS := pg_catalog.to_regclass(
        pg_catalog.format('%I.tapdb_object_reference_access', current_schema())
    );
    denied NAME;
BEGIN
    SELECT pg_catalog.pg_get_userbyid(nspowner) INTO STRICT operator_role
      FROM pg_catalog.pg_namespace WHERE nspname = scope_schema;
    IF session_user <> operator_role OR current_user <> session_user THEN
        RAISE EXCEPTION 'Object reference policy installation requires the exact schema operator';
    END IF;
    IF prior IS NULL THEN
        RETURN;
    END IF;
    -- The identity inventory preserves historical tables and approval rows.
    -- Freeze the old relation in place, including on a schema reapplication.
    EXECUTE pg_catalog.format('LOCK TABLE %s IN ACCESS EXCLUSIVE MODE', prior);
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class
        WHERE oid = prior AND relkind = 'r' AND relrowsecurity AND relforcerowsecurity
          AND pg_catalog.pg_get_userbyid(relowner) = operator_role
    ) THEN
        RAISE EXCEPTION 'Historical reference approvals require the schema owner and forced RLS';
    END IF;
    EXECUTE pg_catalog.format('DROP POLICY IF EXISTS tapdb_operator_access ON %s', prior);
    EXECUTE pg_catalog.format(
        'CREATE POLICY tapdb_operator_access ON %s FOR SELECT TO %I USING (true)',
        prior, operator_role
    );
    EXECUTE pg_catalog.format(
        'SELECT role_name FROM %s WHERE NOT enabled ORDER BY role_name LIMIT 1', prior
    ) INTO denied;
    IF denied IS NOT NULL THEN
        RAISE EXCEPTION 'Reference registration was explicitly revoked for %. Resolve the restriction before migrating.', denied;
    END IF;
END;
$tapdb_retire_reference_enrollment$;

CREATE OR REPLACE FUNCTION tapdb_can_register_object_reference(candidate JSONB)
RETURNS BOOLEAN LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT AS $$
    WITH claim AS (SELECT candidate -> 'json_addl' AS payload,
                          candidate #> '{json_addl,properties}' AS properties)
    SELECT candidate @> '{"tenant_id":null,"is_deleted":false,"category":"reference","type":"external_identifier","subtype":"tapdb_object","polymorphic_discriminator":"generic_instance"}'
       AND payload - 'properties' = '{"action_groups":{},"audit_log":[],"identity_claim":{"scope":"global","tenant_id":null,"create_children":false,"command_evidence":{"contract":"tapdb.external-references/v2"}}}'::jsonb
       AND properties ?& ARRAY['target_service_id','target_object_euid','target_object_kind','target_tenant_id']
       AND candidate ->> 'version' = '3.0'
       AND properties - ARRAY['target_service_id','target_object_euid','target_object_kind','target_tenant_id'] =
           '{"target_euid_spec_version":"2.0.0"}'::jsonb
       AND jsonb_typeof(properties -> 'target_service_id') = 'string'
       AND (
           properties -> 'target_tenant_id' = 'null'::jsonb
           OR (jsonb_typeof(properties -> 'target_tenant_id') = 'string'
               AND (properties ->> 'target_tenant_id') ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
       )
       AND (
           properties -> 'target_object_kind' = 'null'::jsonb
           OR (jsonb_typeof(properties -> 'target_object_kind') = 'string'
               AND length(properties ->> 'target_object_kind') BETWEEN 1 AND 128
               AND (properties ->> 'target_object_kind') !~ '^[[:space:]]|[[:space:]]$|[[:cntrl:]]')
       )
       AND jsonb_typeof(properties -> 'target_object_euid') = 'string'
       AND length(properties ->> 'target_object_euid') BETWEEN 1 AND 255
       AND (properties ->> 'target_service_id') ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'
       AND candidate ->> 'name' = 'External TapDB reference: ' || (properties ->> 'target_service_id')
       AND candidate ->> 'identity_key' = 'tapdb.external-reference/v1:' ||
           (properties ->> 'target_service_id') || ':' || (properties ->> 'target_object_euid')
       AND EXISTS (
           SELECT 1
             FROM tapdb_runtime_principal_scope scope
             JOIN generic_template definition
               ON definition.domain_code = scope.domain_code
              AND definition.issuer_app_code = scope.issuer_app_code
              AND definition.tenant_id IS NULL
              AND definition.polymorphic_discriminator = 'generic_template'
              AND (definition.category, definition.type, definition.subtype) =
                  ('reference', 'external_identifier', 'tapdb_object')
              AND definition.version = candidate ->> 'version'
              AND definition.bstatus = 'active' AND NOT definition.is_deleted
              AND to_jsonb(definition.uid) = candidate -> 'template_uid'
            WHERE scope.role_name = session_user
              AND scope.schema_name = current_schema()
              AND scope.tenant_id IS NOT NULL AND NOT scope.allow_global_rows
              AND scope.domain_code = candidate ->> 'domain_code'
              AND scope.issuer_app_code = candidate ->> 'issuer_app_code'
              AND pg_catalog.has_table_privilege(
                  session_user, pg_catalog.format('%I.generic_instance', current_schema()), 'INSERT'
              )
       )
    FROM claim;
$$;

DO $tapdb_pin_reference_search_path$
DECLARE
    function_name TEXT;
BEGIN
    FOREACH function_name IN ARRAY ARRAY['tapdb_can_register_object_reference'] LOOP
        EXECUTE format('ALTER FUNCTION %I.%I(jsonb) SET search_path TO %I, pg_catalog, pg_temp',
                       current_schema(), function_name, current_schema());
    END LOOP;
END;
$tapdb_pin_reference_search_path$;

-- RLS evaluates the predicate for every bound writer, even on ordinary inserts.
-- The audit trigger evaluates the same predicate under the original session login.
REVOKE EXECUTE ON FUNCTION tapdb_can_register_object_reference(jsonb) FROM PUBLIC;
DO $tapdb_reference_bound_roles$
DECLARE
    bound_role NAME;
BEGIN
    FOR bound_role IN
        SELECT scope.role_name FROM tapdb_runtime_principal_scope scope
        JOIN pg_catalog.pg_roles login_role ON login_role.rolname = scope.role_name
        WHERE scope.schema_name = current_schema()
        UNION
        -- Upgrades retain the dedicated owner of the native insert trigger.
        SELECT pg_catalog.pg_get_userbyid(p.proowner)
        FROM pg_catalog.pg_proc p
        WHERE p.oid = pg_catalog.format('%I.record_insert()', current_schema())::regprocedure
    LOOP
        EXECUTE pg_catalog.format(
            'GRANT EXECUTE ON FUNCTION %I.tapdb_can_register_object_reference(jsonb) TO %I',
            current_schema(), bound_role
        );
    END LOOP;
END;
$tapdb_reference_bound_roles$;

DROP POLICY IF EXISTS tapdb_object_reference_insert ON generic_instance;
CREATE POLICY tapdb_object_reference_insert ON generic_instance FOR INSERT
    WITH CHECK (tenant_id IS NULL AND tapdb_can_register_object_reference(to_jsonb(generic_instance.*)));

-- The audit trigger records the same row in this transaction. Runtime roles
-- retain read-only table privileges on audit_log.
DROP POLICY IF EXISTS tapdb_object_reference_audit_insert ON audit_log;
CREATE POLICY tapdb_object_reference_audit_insert ON audit_log FOR INSERT
    WITH CHECK (tenant_id IS NULL AND rel_table_name = 'generic_instance'
        AND operation_type = 'INSERT'
        AND tapdb_can_register_object_reference(json_addl -> 'after')
        AND domain_code = tapdb_current_domain_code()
        AND issuer_app_code = tapdb_current_owner_repo_name());

-- A tenant login may be enrolled for INSERT of the canonical object-reference
-- template. The schema operator owns enrollment. Ordinary global DML and the
-- immutable principal scope are independent of this grant.
CREATE TABLE IF NOT EXISTS tapdb_object_reference_access (
    role_name NAME PRIMARY KEY REFERENCES tapdb_runtime_principal_scope(role_name),
    template_uid BIGINT NOT NULL REFERENCES generic_template(uid),
    enabled BOOLEAN NOT NULL,
    approved_by NAME NOT NULL,
    approved_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    reason TEXT NOT NULL,
    plan_sha256 TEXT NOT NULL
);
ALTER TABLE tapdb_object_reference_access ENABLE ROW LEVEL SECURITY;
ALTER TABLE tapdb_object_reference_access FORCE ROW LEVEL SECURITY;
REVOKE ALL ON tapdb_object_reference_access FROM PUBLIC;

DO $tapdb_reference_operator_policy$
DECLARE
    scope_schema TEXT := current_schema();
    operator_role NAME;
BEGIN
    SELECT pg_catalog.pg_get_userbyid(nspowner) INTO STRICT operator_role
      FROM pg_catalog.pg_namespace WHERE nspname = scope_schema;
    IF session_user <> operator_role OR current_user <> session_user THEN
        RAISE EXCEPTION 'Object reference policy installation requires the exact schema operator';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class relation
        JOIN pg_catalog.pg_namespace namespace ON namespace.oid = relation.relnamespace
        WHERE namespace.nspname = scope_schema
          AND relation.relname = 'tapdb_object_reference_access'
          AND pg_catalog.pg_get_userbyid(relation.relowner) = operator_role
    ) THEN
        RAISE EXCEPTION 'Object reference access table must belong to the exact schema operator';
    END IF;
    EXECUTE pg_catalog.format(
        'DROP POLICY IF EXISTS tapdb_operator_access ON %I.tapdb_object_reference_access',
        scope_schema
    );
    EXECUTE pg_catalog.format(
        'CREATE POLICY tapdb_operator_access ON %I.tapdb_object_reference_access TO %I USING (true) WITH CHECK (true)',
        scope_schema, operator_role
    );
END;
$tapdb_reference_operator_policy$;

CREATE OR REPLACE FUNCTION tapdb_can_register_object_reference(candidate JSONB)
RETURNS BOOLEAN LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT AS $$
    WITH claim AS (SELECT candidate -> 'json_addl' AS payload,
                          candidate #> '{json_addl,properties}' AS properties)
    SELECT candidate @> '{"tenant_id":null,"is_deleted":false,"category":"reference","type":"external_identifier","subtype":"tapdb_object","polymorphic_discriminator":"generic_instance"}'
       AND payload - 'properties' = '{"action_groups":{},"audit_log":[],"identity_claim":{"scope":"global","tenant_id":null,"create_children":false,"command_evidence":{"contract":"tapdb.external-references/v2"}}}'::jsonb
       AND properties ?& ARRAY['target_service_id','target_object_euid','target_object_kind','target_tenant_id']
       AND (
           (candidate ->> 'version' = '2.0'
             AND properties - ARRAY['target_service_id','target_object_euid','target_object_kind','target_tenant_id'] = '{}'::jsonb)
           OR (candidate ->> 'version' = '3.0'
             AND properties - ARRAY['target_service_id','target_object_euid','target_object_kind','target_tenant_id'] =
                 '{"target_euid_spec_version":"2.0.0"}'::jsonb)
       )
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
           SELECT 1 FROM tapdb_object_reference_access access
           JOIN tapdb_runtime_principal_scope scope USING (role_name)
           JOIN generic_template enrolled ON enrolled.uid = access.template_uid
           WHERE access.role_name = session_user AND access.enabled
             AND enrolled.version = candidate ->> 'version' AND NOT enrolled.is_deleted
             AND scope.tenant_id IS NOT NULL
             AND scope.domain_code = candidate ->> 'domain_code'
             AND scope.issuer_app_code = candidate ->> 'issuer_app_code'
             AND to_jsonb(access.template_uid) = candidate -> 'template_uid'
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
-- EXECUTE alone cannot enroll a login for reference creation.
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

-- Forward installation only. Activation of a registered policy is a separate
-- operator action. Retain all allocator high-water marks and historical keys.
-- tapdb-allow-schema: tapdb_issuance_profile
-- tapdb-allow-schema: generic_template
-- tapdb-allow-schema: generic_instance
-- tapdb-allow-schema: generic_instance_lineage
-- tapdb-allow-schema: audit_log
-- tapdb-allow-schema: tapdb_history_baseline
-- tapdb-allow-schema: tapdb_object_reference_access
-- tapdb-allow-schema: tapdb_runtime_principal_scope
-- A NULL format on a retained row is the historical 1.x field contract.
-- No retained row is parsed or reissued when an operator changes the policy.
ALTER TABLE tapdb_issuance_profile ADD COLUMN IF NOT EXISTS spec_version TEXT;
ALTER TABLE tapdb_issuance_profile ADD COLUMN IF NOT EXISTS site TEXT;
ALTER TABLE tapdb_issuance_profile ADD COLUMN IF NOT EXISTS registry_revision TEXT;
ALTER TABLE tapdb_issuance_profile
    DROP CONSTRAINT IF EXISTS tapdb_issuance_profile_version_check,
    ADD CONSTRAINT tapdb_issuance_profile_version_check CHECK (
        (version = 1 AND spec_version IS NULL AND site IS NULL AND registry_revision IS NULL)
        OR (version = 2 AND mode = 'canonical' AND prefix IS NULL AND template_prefix IS NULL
            AND external_reference_prefix IS NULL
            AND spec_version IS NOT NULL AND spec_version = '2.0.0'
            AND site IS NOT NULL AND site COLLATE "C" ~ '^[ABCDEFGHJKLMNPQRSTVWXYZ]{1,4}$'
            AND registry_revision IS NOT NULL AND btrim(registry_revision) <> ''
            AND role_prefixes IS NOT NULL
            AND jsonb_typeof(role_prefixes->'instances') = 'object'
            AND jsonb_typeof(role_prefixes->'generic') = 'string'
            AND jsonb_typeof(role_prefixes->'template') = 'string'
            AND jsonb_typeof(role_prefixes->'lineage') = 'string'
            AND (role_prefixes->>'generic') COLLATE "C" ~ '^[ABCDEFGHJKLMNPQRSTVWXYZ]{1,4}$'
            AND (role_prefixes->>'template') COLLATE "C" ~ '^[ABCDEFGHJKLMNPQRSTVWXYZ]{1,4}$'
            AND (role_prefixes->>'lineage') COLLATE "C" ~ '^[ABCDEFGHJKLMNPQRSTVWXYZ]{1,4}$')
    );

ALTER TABLE generic_template ADD COLUMN IF NOT EXISTS euid_spec_version TEXT;
ALTER TABLE generic_template ADD COLUMN IF NOT EXISTS euid_site TEXT;
ALTER TABLE generic_template ADD COLUMN IF NOT EXISTS euid_registry_revision TEXT;
ALTER TABLE generic_instance ADD COLUMN IF NOT EXISTS euid_spec_version TEXT;
ALTER TABLE generic_instance ADD COLUMN IF NOT EXISTS euid_site TEXT;
ALTER TABLE generic_instance ADD COLUMN IF NOT EXISTS euid_registry_revision TEXT;
ALTER TABLE generic_instance_lineage ADD COLUMN IF NOT EXISTS euid_spec_version TEXT;
ALTER TABLE generic_instance_lineage ADD COLUMN IF NOT EXISTS euid_site TEXT;
ALTER TABLE generic_instance_lineage ADD COLUMN IF NOT EXISTS euid_registry_revision TEXT;
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS euid_spec_version TEXT;
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS euid_site TEXT;
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS euid_registry_revision TEXT;

-- tapdb-include: ../allocator_functions.sql
-- tapdb-include: ../object_reference_access.sql

-- Keep the existing dedicated insert writer capable of invoking the new
-- issuer routines. A runtime principal receives its own grants via bind.
DO $tapdb_grant_audit_allocators$
DECLARE
    writer NAME;
BEGIN
    SELECT pg_catalog.pg_get_userbyid(p.proowner) INTO STRICT writer
    FROM pg_catalog.pg_proc p
    WHERE p.oid = pg_catalog.format('%I.record_insert()', current_schema())::regprocedure;
    EXECUTE pg_catalog.format(
        'GRANT EXECUTE ON FUNCTION %1$I.tapdb_issuance_policy(), '
        '%1$I.tapdb_profile_prefix(text, jsonb), %1$I.tapdb_policy_identity_prefix(text, jsonb), '
        '%1$I.meridian_generate_base23(text, text, bigint) TO %2$I',
        current_schema(), writer
    );
END;
$tapdb_grant_audit_allocators$;

DROP TRIGGER IF EXISTS tapdb_immutable_issuance ON generic_template;
CREATE TRIGGER tapdb_immutable_issuance
    BEFORE UPDATE ON generic_template
    FOR EACH ROW EXECUTE FUNCTION tapdb_immutable_issuance();
DROP TRIGGER IF EXISTS tapdb_immutable_issuance ON generic_instance;
CREATE TRIGGER tapdb_immutable_issuance
    BEFORE UPDATE ON generic_instance
    FOR EACH ROW EXECUTE FUNCTION tapdb_immutable_issuance();
DROP TRIGGER IF EXISTS tapdb_immutable_issuance ON generic_instance_lineage;
CREATE TRIGGER tapdb_immutable_issuance
    BEFORE UPDATE ON generic_instance_lineage
    FOR EACH ROW EXECUTE FUNCTION tapdb_immutable_issuance();
DROP TRIGGER IF EXISTS tapdb_immutable_issuance ON audit_log;
CREATE TRIGGER tapdb_immutable_issuance
    BEFORE UPDATE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION tapdb_immutable_issuance();

CREATE UNIQUE INDEX IF NOT EXISTS idx_generic_instance_singleton_global
    ON generic_instance (domain_code, issuer_app_code, template_uid)
    WHERE is_singleton = TRUE AND tenant_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_generic_instance_singleton_tenant
    ON generic_instance (domain_code, issuer_app_code, template_uid, tenant_id)
    WHERE is_singleton = TRUE AND tenant_id IS NOT NULL;
DROP INDEX IF EXISTS idx_generic_instance_unique_singleton_key;

-- Find historical lineage candidates in the selected epoch. Rank all
-- visible revisions of each candidate before deciding endpoint membership.
CREATE INDEX IF NOT EXISTS idx_audit_lineage_parent_epoch
    ON audit_log ((json_addl->'after'->>'parent_instance_uid'), (json_addl->>'epoch'))
    INCLUDE (rel_table_uid_fk)
    WHERE rel_table_name = 'generic_instance_lineage'
      AND json_addl->>'format' IN ('tapdb.revision/v1', 'tapdb.adoption/v1');
CREATE INDEX IF NOT EXISTS idx_audit_lineage_child_epoch
    ON audit_log ((json_addl->'after'->>'child_instance_uid'), (json_addl->>'epoch'))
    INCLUDE (rel_table_uid_fk)
    WHERE rel_table_name = 'generic_instance_lineage'
      AND json_addl->>'format' IN ('tapdb.revision/v1', 'tapdb.adoption/v1');
CREATE INDEX IF NOT EXISTS idx_baseline_lineage_parent_epoch
    ON tapdb_history_baseline ((state->>'parent_instance_uid'), epoch)
    INCLUDE (rel_table_uid_fk)
    WHERE rel_table_name = 'generic_instance_lineage';
CREATE INDEX IF NOT EXISTS idx_baseline_lineage_child_epoch
    ON tapdb_history_baseline ((state->>'child_instance_uid'), epoch)
    INCLUDE (rel_table_uid_fk)
    WHERE rel_table_name = 'generic_instance_lineage';

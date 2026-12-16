-- TAPDB Schema v0.1.0
-- Templated Abstract Polymorphic Database
-- PostgreSQL 13+ required

--------------------------------------------------------------------------------
-- SEQUENCES
--------------------------------------------------------------------------------

-- Optional library sequences
CREATE SEQUENCE IF NOT EXISTS wx_instance_seq;   -- WX (workflow)
CREATE SEQUENCE IF NOT EXISTS wsx_instance_seq;  -- WSX (workflow_step)
CREATE SEQUENCE IF NOT EXISTS xx_instance_seq;   -- XX (action)
CREATE SEQUENCE IF NOT EXISTS ay_instance_seq;   -- AY (assay)
CREATE SEQUENCE IF NOT EXISTS msg_instance_seq;  -- MSG (system messages)

-- Exact packaged mappings, not prefix inference from relation names. Keep this
-- block identical to the optional-sequence prefix binding migration.
DO $tapdb_prefix_binding$
DECLARE
    target_schema name := pg_catalog.current_schema();
    target_schema_oid oid;
    target_owner oid;
    binding record;
    generator record;
    expected_comment text;
BEGIN
    SELECT n.oid, n.nspowner INTO target_schema_oid, target_owner
      FROM pg_catalog.pg_namespace n WHERE n.nspname = target_schema;
    IF target_schema_oid IS NULL THEN
        RAISE EXCEPTION 'TapDB sequence prefix binding requires an explicit existing schema';
    END IF;

    FOR binding IN
        SELECT * FROM (VALUES
            ('wx_instance_seq', 'WX'),
            ('wsx_instance_seq', 'WSX'),
            ('xx_instance_seq', 'XX'),
            ('ay_instance_seq', 'AY'),
            ('msg_instance_seq', 'MSG')
        ) AS bindings(sequence_name, prefix)
    LOOP
        SELECT c.oid, c.relkind, c.relowner, c.relpersistence,
               s.seqtypid, s.seqstart, s.seqincrement, s.seqmin, s.seqmax,
               s.seqcache, s.seqcycle,
               pg_catalog.obj_description(c.oid, 'pg_class') AS catalog_comment
          INTO generator
          FROM pg_catalog.pg_class c
          LEFT JOIN pg_catalog.pg_sequence s ON s.seqrelid = c.oid
         WHERE c.relnamespace = target_schema_oid
           AND c.relname = binding.sequence_name;
        IF NOT FOUND THEN
            -- Optional historical generators remain absent; never claim or
            -- create an allocator merely because this package knows its name.
            CONTINUE;
        END IF;
        IF generator.relkind <> 'S' THEN
            RAISE EXCEPTION 'Unsafe TapDB prefix binding %.%: expected a sequence, found relation kind %',
                target_schema, binding.sequence_name, generator.relkind;
        END IF;
        IF generator.relowner <> target_owner THEN
            RAISE EXCEPTION 'Unsafe TapDB prefix binding %.%: sequence owner must equal schema owner',
                target_schema, binding.sequence_name;
        END IF;
        IF generator.relpersistence <> 'p'
           OR generator.seqtypid IS DISTINCT FROM 'pg_catalog.int8'::pg_catalog.regtype
           OR generator.seqstart IS DISTINCT FROM 1::bigint
           OR generator.seqincrement IS DISTINCT FROM 1::bigint
           OR generator.seqmin IS DISTINCT FROM 1::bigint
           OR generator.seqmax IS DISTINCT FROM 9223372036854775807::bigint
           OR generator.seqcache IS DISTINCT FROM 1::bigint
           OR generator.seqcycle IS DISTINCT FROM false THEN
            RAISE EXCEPTION 'Unsafe TapDB prefix binding %.%: requires a permanent bigint sequence with START 1 INCREMENT 1 MINVALUE 1 MAXVALUE 9223372036854775807 CACHE 1 NO CYCLE',
                target_schema, binding.sequence_name;
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_depend d
             WHERE d.classid = 'pg_catalog.pg_class'::pg_catalog.regclass
               AND d.objid = generator.oid
               AND d.deptype IN ('a', 'i', 'e')
        ) THEN
            RAISE EXCEPTION 'Unsafe TapDB prefix binding %.%: optional generator must be standalone, not column-owned or extension-owned',
                target_schema, binding.sequence_name;
        END IF;

        expected_comment := 'tapdb-prefix-binding/v1:' || binding.prefix;
        IF generator.catalog_comment IS NOT NULL
           AND generator.catalog_comment <> expected_comment THEN
            RAISE EXCEPTION 'Conflicting TapDB prefix binding comment on %.%: refusing to overwrite existing catalog metadata',
                target_schema, binding.sequence_name;
        END IF;
        EXECUTE pg_catalog.format('COMMENT ON SEQUENCE %I.%I IS %L',
            target_schema, binding.sequence_name, expected_comment);
    END LOOP;
END;
$tapdb_prefix_binding$;

--------------------------------------------------------------------------------
-- SESSION CONTEXT HELPERS
--------------------------------------------------------------------------------

-- Validate domain code (1-4 uppercase Crockford Base32 chars, no I/L/O/U)
CREATE OR REPLACE FUNCTION tapdb_validate_domain_code(code TEXT)
RETURNS TEXT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    norm TEXT := upper(trim(code));
BEGIN
    IF norm !~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$' THEN
        RAISE EXCEPTION
            'Invalid domain code "%" (must be 1-4 Crockford Base32 chars)',
            code;
    END IF;
    RETURN norm;
END;
$$;

-- Validate owner repo name against Meridian registry issuer token rules.
CREATE OR REPLACE FUNCTION tapdb_validate_owner_repo_name(code TEXT)
RETURNS TEXT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    norm TEXT := lower(trim(code));
BEGIN
    IF norm !~ '^[a-z0-9]+([._-][a-z0-9]+)*$' THEN
        RAISE EXCEPTION
            'Invalid owner repo name "%" (must match Meridian issuer token rules)',
            code;
    END IF;
    RETURN norm;
END;
$$;

-- Resolve runtime domain code from Postgres session state.
-- Missing session state is rejected. Explicit empty string is also rejected.
CREATE OR REPLACE FUNCTION tapdb_current_domain_code()
RETURNS TEXT LANGUAGE plpgsql STABLE AS $$
DECLARE
    raw_code TEXT;
BEGIN
    raw_code := current_setting('session.current_domain_code', true);
    IF raw_code IS NULL THEN
        RAISE EXCEPTION
            'session.current_domain_code is required. '
            'Set it to a valid 1-4 char Crockford Base32 domain code.';
    END IF;

    raw_code := trim(raw_code);
    IF raw_code = '' THEN
        RAISE EXCEPTION
            'session.current_domain_code is set to empty string. '
            'A valid 1-4 char Crockford Base32 domain code is required.';
    END IF;

    RETURN tapdb_validate_domain_code(raw_code);
END;
$$;

-- Resolve runtime owner repo name from Postgres session state.
-- Missing session state is rejected.
CREATE OR REPLACE FUNCTION tapdb_current_owner_repo_name()
RETURNS TEXT LANGUAGE plpgsql STABLE AS $$
DECLARE
    raw_code TEXT;
BEGIN
    raw_code := current_setting('session.current_owner_repo_name', true);
    IF raw_code IS NULL THEN
        RAISE EXCEPTION
            'session.current_owner_repo_name is required. '
            'Set it to the repo-name that owns this TapDB runtime.';
    END IF;

    raw_code := trim(raw_code);
    IF raw_code = '' THEN
        RAISE EXCEPTION
            'session.current_owner_repo_name is set to empty string. '
            'A valid repo-name is required.';
    END IF;

    RETURN tapdb_validate_owner_repo_name(raw_code);
END;
$$;

--------------------------------------------------------------------------------
-- TABLES
--------------------------------------------------------------------------------

-- Allocation policy belongs to a logical domain/owner, never to a producer
-- service label. Runtime roles can read this binding but cannot change it.
CREATE TABLE IF NOT EXISTS tapdb_issuance_profile (
    domain_code TEXT NOT NULL,
    issuer_app_code TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version = 1),
    mode TEXT NOT NULL CHECK (mode IN ('canonical', 'single_prefix', 'template_split')),
    prefix TEXT,
    template_prefix TEXT,
    created_dt TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (domain_code, issuer_app_code),
    CHECK ((mode = 'canonical' AND prefix IS NULL
            AND (template_prefix IS NULL OR template_prefix ~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'))
        OR (mode = 'single_prefix' AND prefix IS NOT NULL AND prefix ~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'
            AND template_prefix IS NULL)
        OR (mode = 'template_split' AND prefix IS NOT NULL AND prefix ~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'
            AND template_prefix IS NOT NULL AND template_prefix ~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'
            AND template_prefix <> prefix))
);

-- Unified native profile constraints; retained identities and bindings are unchanged.
ALTER TABLE tapdb_issuance_profile ADD COLUMN IF NOT EXISTS template_prefix TEXT;
ALTER TABLE tapdb_issuance_profile
    DROP CONSTRAINT IF EXISTS tapdb_issuance_profile_mode_check,
    DROP CONSTRAINT IF EXISTS tapdb_issuance_profile_check,
    DROP CONSTRAINT IF EXISTS tapdb_issuance_profile_template_prefix_check,
    ADD CONSTRAINT tapdb_issuance_profile_mode_check
        CHECK (mode IN ('canonical', 'single_prefix', 'template_split')),
    ADD CONSTRAINT tapdb_issuance_profile_check CHECK (
        (mode = 'canonical' AND prefix IS NULL
            AND (template_prefix IS NULL OR template_prefix ~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'))
        OR (mode = 'single_prefix' AND prefix IS NOT NULL AND prefix ~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'
            AND template_prefix IS NULL)
        OR (mode = 'template_split' AND prefix IS NOT NULL AND prefix ~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'
            AND template_prefix IS NOT NULL AND template_prefix ~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'
            AND template_prefix <> prefix));

ALTER TABLE tapdb_issuance_profile ADD COLUMN IF NOT EXISTS external_reference_prefix TEXT
    CONSTRAINT tapdb_issuance_profile_reference_prefix_check CHECK (
        external_reference_prefix IS NULL OR
        (mode = 'canonical' AND external_reference_prefix ~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'));

ALTER TABLE tapdb_issuance_profile ADD COLUMN IF NOT EXISTS role_prefixes JSONB
    CONSTRAINT tapdb_issuance_role_prefixes_check CHECK (
        role_prefixes IS NULL OR (jsonb_typeof(role_prefixes) = 'object'
          AND role_prefixes ?& ARRAY['generic', 'template', 'lineage', 'instances']));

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

-- Prefix configuration for TapDB-managed identity tables.
-- Scoped by domain_code + owner repo name for shared-DB safety.
CREATE TABLE IF NOT EXISTS tapdb_identity_prefix_config (
    entity TEXT NOT NULL,
    domain_code TEXT NOT NULL,
    issuer_app_code TEXT NOT NULL,
    prefix TEXT NOT NULL,
    updated_dt TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (entity, domain_code, issuer_app_code)
);

-- generic_template: Blueprint definitions
CREATE TABLE IF NOT EXISTS generic_template (
    -- Primary identification
    uid BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    euid TEXT UNIQUE NOT NULL,  -- Meridian EUID set by trigger (set_generic_template_euid)
    euid_prefix TEXT NOT NULL,
    euid_seq BIGINT NOT NULL,
    name TEXT NOT NULL,
    -- Tenant scoping (nullable — some operations may not have a tenanted user)
    tenant_id UUID,

    -- Domain/app scoping (populated from session context on INSERT via trigger)
    domain_code TEXT NOT NULL DEFAULT '',
    issuer_app_code TEXT NOT NULL DEFAULT '',

    -- Type hierarchy (category/type/subtype/version)
    polymorphic_discriminator TEXT NOT NULL,
    category TEXT NOT NULL,
    type TEXT NOT NULL,
    subtype TEXT NOT NULL,
    version TEXT NOT NULL,

    CONSTRAINT unique_template_code UNIQUE (domain_code, issuer_app_code, category, type, subtype, version),

    -- Instance configuration
    instance_prefix TEXT NOT NULL,
    instance_polymorphic_identity TEXT,

    -- Flexible data storage
    json_addl JSONB NOT NULL DEFAULT '{}'::jsonb,
    validator_ref TEXT NOT NULL DEFAULT 'UNIVERSAL_PASS@1',
    json_addl_schema JSONB,

    -- Status and lifecycle
    bstatus TEXT NOT NULL,
    is_singleton BOOLEAN NOT NULL DEFAULT TRUE,
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,

    -- Timestamps
    created_dt TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    modified_dt TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT unique_generic_template_prefix_seq UNIQUE (domain_code, euid_prefix, euid_seq)
);

-- generic_instance: Concrete objects created from templates
CREATE TABLE IF NOT EXISTS generic_instance (
    -- Primary identification
    uid BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    euid TEXT UNIQUE NOT NULL,
    euid_prefix TEXT NOT NULL,
    euid_seq BIGINT NOT NULL,
    name TEXT NOT NULL,
    -- Tenant scoping (nullable — some operations may not have a tenanted user)
    tenant_id UUID,

    -- Domain/app scoping (populated from session context on INSERT via trigger)
    domain_code TEXT NOT NULL DEFAULT '',
    issuer_app_code TEXT NOT NULL DEFAULT '',

    -- Machine/protocol identity (UUIDv7 for external APIs, webhook idempotency, etc.)
    machine_uuid UUID UNIQUE,

    -- Exact natural identity. Existing rows are never inferred/backfilled.
    identity_key VARCHAR(512),

    -- Type hierarchy (copied from template: category/type/subtype/version)
    polymorphic_discriminator TEXT NOT NULL,
    category TEXT NOT NULL,
    type TEXT NOT NULL,
    subtype TEXT NOT NULL,
    version TEXT NOT NULL,

    -- Template reference
    template_uid BIGINT NOT NULL REFERENCES generic_template(uid),

    -- Flexible data storage
    json_addl JSONB NOT NULL DEFAULT '{}'::jsonb,

    -- Status and lifecycle
    bstatus TEXT NOT NULL,
    is_singleton BOOLEAN NOT NULL DEFAULT FALSE,
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,

    -- Timestamps
    created_dt TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    modified_dt TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT unique_generic_instance_prefix_seq UNIQUE (domain_code, euid_prefix, euid_seq),
    CONSTRAINT ck_generic_instance_identity_key_format CHECK (identity_key IS NULL OR (identity_key ~ '^[a-z][a-z0-9._/-]*:[^[:cntrl:]]+$' AND char_length(identity_key) <= 512))
);

-- generic_instance_lineage: Directed edges between instances
CREATE TABLE IF NOT EXISTS generic_instance_lineage (
    -- Primary identification
    uid BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    euid TEXT UNIQUE NOT NULL,  -- Meridian EUID set by trigger (set_generic_instance_lineage_euid)
    euid_prefix TEXT NOT NULL,
    euid_seq BIGINT NOT NULL,
    name TEXT NOT NULL,
    -- Tenant scoping (nullable — some operations may not have a tenanted user)
    tenant_id UUID,

    -- Domain/app scoping (populated from session context on INSERT via trigger)
    domain_code TEXT NOT NULL DEFAULT '',
    issuer_app_code TEXT NOT NULL DEFAULT '',

    -- Type hierarchy (category/type/subtype/version)
    polymorphic_discriminator TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'lineage',
    type TEXT NOT NULL DEFAULT 'lineage',
    subtype TEXT NOT NULL DEFAULT 'generic',
    version TEXT NOT NULL DEFAULT '1.0',

    -- Relationship definition
    parent_instance_uid BIGINT NOT NULL REFERENCES generic_instance(uid),
    child_instance_uid BIGINT NOT NULL REFERENCES generic_instance(uid),
    parent_type TEXT,
    child_type TEXT,
    relationship_type TEXT NOT NULL DEFAULT 'generic',

    -- Flexible data storage
    json_addl JSONB NOT NULL DEFAULT '{}'::jsonb,

    -- Status and lifecycle
    bstatus TEXT NOT NULL DEFAULT 'active',
    is_singleton BOOLEAN NOT NULL DEFAULT FALSE,
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,

    -- Timestamps
    created_dt TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    modified_dt TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT unique_generic_instance_lineage_prefix_seq UNIQUE (domain_code, euid_prefix, euid_seq)
);

-- audit_log: Change tracking
CREATE TABLE IF NOT EXISTS audit_log (
    uid BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    euid TEXT UNIQUE NOT NULL,
    euid_prefix TEXT NOT NULL,
    euid_seq BIGINT NOT NULL,
    -- Tenant scoping copied from source row (nullable for legacy rows)
    tenant_id UUID,
    -- Domain/app scoping copied from source row
    domain_code TEXT NOT NULL DEFAULT '',
    issuer_app_code TEXT NOT NULL DEFAULT '',
    rel_table_name TEXT NOT NULL,
    column_name TEXT,
    rel_table_uid_fk BIGINT NOT NULL,
    rel_table_euid_fk TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    changed_by TEXT,
    changed_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    operation_type TEXT CHECK (operation_type IN ('INSERT', 'UPDATE', 'DELETE')),
    json_addl JSONB,
    category TEXT,
    deleted_record_json JSONB,
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
    is_singleton BOOLEAN NOT NULL DEFAULT FALSE,

    CONSTRAINT unique_audit_log_prefix_seq UNIQUE (euid_prefix, euid_seq)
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

-- outbox_event: Execution/dispatch index for the transactional outbox.
-- The canonical message object lives in generic_instance; this table holds
-- only the operational delivery state (claim, retry, lease, status).
CREATE TABLE IF NOT EXISTS outbox_event (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    message_uid BIGINT NOT NULL REFERENCES generic_instance(uid),
    -- Scoping — denormalized from the message for direct filtering
    tenant_id UUID,
    domain_code TEXT NOT NULL DEFAULT tapdb_current_domain_code(),
    issuer_app_code TEXT NOT NULL DEFAULT tapdb_current_owner_repo_name(),
    destination TEXT NOT NULL,
    dedupe_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN (
            'pending', 'delivering', 'received', 'processed',
            'failed', 'dead_letter', 'rejected', 'canceled'
        )),
    attempt_count INT NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_error TEXT,
    created_dt TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,

    -- Claim / lease management
    claimed_by TEXT,
    claim_token UUID,
    claimed_dt TIMESTAMP WITH TIME ZONE,
    lease_expires_dt TIMESTAMP WITH TIME ZONE,

    -- Last attempt details (materialized for quick admin queries)
    last_attempt_dt TIMESTAMP WITH TIME ZONE,
    last_http_status INT,
    last_response_headers JSONB,
    last_response_body_excerpt TEXT,

    -- Receipt tracking
    receipt_machine_uuid UUID,
    receipt_status TEXT,
    receipt_received_dt TIMESTAMP WITH TIME ZONE,
    receipt_processed_dt TIMESTAMP WITH TIME ZONE,

    -- Terminal state timestamps
    dead_letter_dt TIMESTAMP WITH TIME ZONE,
    rejected_dt TIMESTAMP WITH TIME ZONE,
    canceled_dt TIMESTAMP WITH TIME ZONE,

    CONSTRAINT unique_outbox_event_destination_dedupe_key UNIQUE (
        domain_code,
        issuer_app_code,
        destination,
        dedupe_key
    )
);

-- Immutable provenance for legacy outbox-to-message identity allocations.
CREATE TABLE IF NOT EXISTS tapdb_legacy_outbox_mapping (
    old_outbox_id BIGINT PRIMARY KEY,
    old_event_id UUID NOT NULL UNIQUE,
    message_uid BIGINT NOT NULL UNIQUE REFERENCES generic_instance(uid),
    message_euid TEXT NOT NULL UNIQUE,
    message_euid_seq BIGINT NOT NULL,
    source_sha256 TEXT NOT NULL,
    mapped_dt TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- outbox_event_attempt: Append-only delivery attempt history.
-- One row per delivery attempt; immutable operational history.
CREATE TABLE IF NOT EXISTS outbox_event_attempt (
    uid BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    outbox_event_id BIGINT NOT NULL REFERENCES outbox_event(id),
    tenant_id UUID,
    domain_code TEXT NOT NULL DEFAULT tapdb_current_domain_code(),
    issuer_app_code TEXT NOT NULL DEFAULT tapdb_current_owner_repo_name(),
    attempt_no INT NOT NULL,
    worker_id TEXT,
    claim_token UUID,
    attempt_started_dt TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    attempt_finished_dt TIMESTAMP WITH TIME ZONE,
    transport_status TEXT NOT NULL DEFAULT 'attempted'
        CHECK (transport_status IN (
            'attempted', 'transport_failed', 'receipt_valid',
            'receipt_invalid', 'processed', 'rejected'
        )),
    http_status INT,
    transport_error TEXT,
    response_headers JSONB,
    response_body_excerpt TEXT,
    receipt_machine_uuid UUID,
    receipt_status TEXT,
    receipt_received_dt TIMESTAMP WITH TIME ZONE,
    receipt_processed_dt TIMESTAMP WITH TIME ZONE,
    retry_scheduled_dt TIMESTAMP WITH TIME ZONE,
    json_addl JSONB
);

-- inbox_message: Receiver-side durable receipt substrate.
-- Idempotent: same message_machine_uuid → same row, same receipt.
CREATE TABLE IF NOT EXISTS inbox_message (
    uid BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    message_machine_uuid UUID UNIQUE NOT NULL,
    receipt_machine_uuid UUID UNIQUE NOT NULL,
    tenant_id UUID,
    domain_code TEXT NOT NULL DEFAULT tapdb_current_domain_code(),
    issuer_app_code TEXT NOT NULL DEFAULT tapdb_current_owner_repo_name(),
    source_domain_code TEXT NOT NULL DEFAULT '',
    source_issuer_app_code TEXT NOT NULL DEFAULT '',
    source_destination TEXT,
    status TEXT NOT NULL DEFAULT 'received'
        CHECK (status IN ('received', 'processing', 'processed', 'failed', 'rejected')),
    received_dt TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    processed_dt TIMESTAMP WITH TIME ZONE,
    payload JSONB NOT NULL DEFAULT '{}',
    error_code TEXT,
    error_message TEXT,
    json_addl JSONB
);

-- _tapdb_migrations: migration tracking for schema evolution (not used for fresh installs)
CREATE TABLE IF NOT EXISTS _tapdb_migrations (
    filename TEXT PRIMARY KEY,
    applied_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

--------------------------------------------------------------------------------
-- Native history identity is distinct from EUID issuance. Restore must rotate epoch.
CREATE TABLE IF NOT EXISTS tapdb_history_epoch (
    epoch UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    active BOOLEAN NOT NULL DEFAULT TRUE,
    origin TEXT NOT NULL CHECK (origin IN ('fresh', 'adoption', 'restore')),
    adoption_snapshot TEXT NOT NULL,
    database_principal NAME NOT NULL DEFAULT session_user
);
CREATE UNIQUE INDEX IF NOT EXISTS tapdb_one_active_epoch
    ON tapdb_history_epoch (active) WHERE active;
CREATE TABLE IF NOT EXISTS tapdb_history_baseline (
    epoch UUID NOT NULL REFERENCES tapdb_history_epoch(epoch),
    rel_table_name TEXT NOT NULL,
    rel_table_uid_fk BIGINT NOT NULL,
    rel_table_euid_fk TEXT NOT NULL,
    tenant_id UUID,
    domain_code TEXT NOT NULL,
    issuer_app_code TEXT NOT NULL,
    record_revision BIGINT NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    transaction_id TEXT NOT NULL DEFAULT pg_current_xact_id()::text,
    attribution JSONB NOT NULL,
    governing_template JSONB,
    state JSONB NOT NULL,
    PRIMARY KEY (epoch, rel_table_name, rel_table_uid_fk)
);
-- Fresh-only initialization; adoption handles preexisting rows explicitly.
INSERT INTO tapdb_history_epoch (origin, adoption_snapshot)
SELECT 'fresh', pg_current_snapshot()::text
WHERE NOT EXISTS (SELECT 1 FROM tapdb_history_epoch)
  AND NOT EXISTS (SELECT 1 FROM generic_template)
  AND NOT EXISTS (SELECT 1 FROM generic_instance)
  AND NOT EXISTS (SELECT 1 FROM generic_instance_lineage);
ALTER TABLE generic_template ADD COLUMN IF NOT EXISTS record_revision BIGINT NOT NULL DEFAULT 0;
ALTER TABLE generic_instance ADD COLUMN IF NOT EXISTS record_revision BIGINT NOT NULL DEFAULT 0;
ALTER TABLE generic_instance_lineage ADD COLUMN IF NOT EXISTS record_revision BIGINT NOT NULL DEFAULT 0;

-- HARDENING (idempotent-ish ALTERs for existing installs)
--------------------------------------------------------------------------------

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'unique_template_code'
          AND conrelid = 'generic_template'::regclass
    ) THEN
        ALTER TABLE generic_template ADD CONSTRAINT unique_template_code
            UNIQUE (
                domain_code, issuer_app_code, category, type, subtype, version
            );
    END IF;
END $$;

ALTER TABLE generic_instance ALTER COLUMN euid SET NOT NULL;

ALTER TABLE generic_template ALTER COLUMN json_addl SET DEFAULT '{}'::jsonb;
ALTER TABLE generic_instance ALTER COLUMN json_addl SET DEFAULT '{}'::jsonb;

ALTER TABLE generic_template ADD COLUMN IF NOT EXISTS tenant_id UUID;
ALTER TABLE generic_instance ADD COLUMN IF NOT EXISTS tenant_id UUID;
ALTER TABLE generic_instance ADD COLUMN IF NOT EXISTS machine_uuid UUID UNIQUE;
ALTER TABLE generic_instance ADD COLUMN IF NOT EXISTS identity_key VARCHAR(512);
ALTER TABLE generic_instance_lineage ADD COLUMN IF NOT EXISTS tenant_id UUID;
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS tenant_id UUID;

--------------------------------------------------------------------------------
-- INDEXES
--------------------------------------------------------------------------------

-- generic_template indexes
CREATE INDEX IF NOT EXISTS idx_generic_template_domain ON generic_template(domain_code, issuer_app_code);
CREATE INDEX IF NOT EXISTS idx_generic_template_domain_code_lookup
    ON generic_template(domain_code, category, type, subtype, version);
CREATE INDEX IF NOT EXISTS idx_generic_template_polymorphic_discriminator ON generic_template(polymorphic_discriminator);
CREATE INDEX IF NOT EXISTS idx_generic_template_type ON generic_template(type);
CREATE INDEX IF NOT EXISTS idx_generic_template_is_deleted ON generic_template(is_deleted);

-- generic_instance indexes
CREATE UNIQUE INDEX IF NOT EXISTS idx_generic_instance_singleton_global
    ON generic_instance (domain_code, issuer_app_code, template_uid)
    WHERE is_singleton = TRUE AND tenant_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_generic_instance_singleton_tenant
    ON generic_instance (domain_code, issuer_app_code, template_uid, tenant_id)
    WHERE is_singleton = TRUE AND tenant_id IS NOT NULL;
DROP INDEX IF EXISTS idx_generic_instance_unique_singleton_key;
CREATE INDEX IF NOT EXISTS idx_generic_instance_domain ON generic_instance(domain_code, issuer_app_code);
CREATE INDEX IF NOT EXISTS idx_generic_instance_domain_template
    ON generic_instance(domain_code, issuer_app_code, template_uid);
CREATE INDEX IF NOT EXISTS idx_generic_instance_domain_type
    ON generic_instance(domain_code, issuer_app_code, category, type, subtype, version);
CREATE INDEX IF NOT EXISTS idx_generic_instance_domain_tenant
    ON generic_instance(domain_code, tenant_id);
CREATE INDEX IF NOT EXISTS idx_generic_instance_polymorphic_discriminator ON generic_instance(polymorphic_discriminator);
CREATE INDEX IF NOT EXISTS idx_generic_instance_type ON generic_instance(type);
CREATE INDEX IF NOT EXISTS idx_generic_instance_euid ON generic_instance(euid);
CREATE INDEX IF NOT EXISTS idx_generic_instance_is_deleted ON generic_instance(is_deleted);
CREATE INDEX IF NOT EXISTS idx_generic_instance_template_uid ON generic_instance(template_uid);
CREATE INDEX IF NOT EXISTS idx_generic_instance_category ON generic_instance(category);
CREATE INDEX IF NOT EXISTS idx_generic_instance_subtype ON generic_instance(subtype);
CREATE INDEX IF NOT EXISTS idx_generic_instance_version ON generic_instance(version);
CREATE INDEX IF NOT EXISTS idx_generic_instance_mod_dt ON generic_instance(modified_dt);
CREATE INDEX IF NOT EXISTS idx_generic_instance_singleton ON generic_instance(is_singleton);
CREATE INDEX IF NOT EXISTS idx_generic_instance_json_addl_gin ON generic_instance USING GIN (json_addl);
CREATE INDEX IF NOT EXISTS idx_generic_instance_tenant_template_created_dt
    ON generic_instance (tenant_id, category, type, subtype, version, created_dt DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_generic_instance_system_user_login_identifier
    ON generic_instance (lower(COALESCE(json_addl->>'login_identifier', '')))
    WHERE is_deleted = FALSE
      AND polymorphic_discriminator = 'actor_instance'
      AND category = 'generic'
      AND type = 'actor'
      AND subtype = 'system_user';

-- generic_instance_lineage indexes
CREATE UNIQUE INDEX IF NOT EXISTS idx_lineage_unique_edge
    ON generic_instance_lineage (parent_instance_uid, child_instance_uid, relationship_type)
    WHERE is_deleted = FALSE;
CREATE INDEX IF NOT EXISTS idx_generic_instance_lineage_domain ON generic_instance_lineage(domain_code, issuer_app_code);
CREATE INDEX IF NOT EXISTS idx_generic_instance_lineage_parent ON generic_instance_lineage(parent_instance_uid);
CREATE INDEX IF NOT EXISTS idx_generic_instance_lineage_child ON generic_instance_lineage(child_instance_uid);
CREATE INDEX IF NOT EXISTS idx_generic_instance_lineage_domain_parent
    ON generic_instance_lineage(domain_code, issuer_app_code, parent_instance_uid);
CREATE INDEX IF NOT EXISTS idx_generic_instance_lineage_domain_child
    ON generic_instance_lineage(domain_code, issuer_app_code, child_instance_uid);
CREATE INDEX IF NOT EXISTS idx_generic_instance_lineage_is_deleted ON generic_instance_lineage(is_deleted);

-- audit_log indexes
CREATE INDEX IF NOT EXISTS idx_audit_log_domain ON audit_log(domain_code, issuer_app_code);
CREATE INDEX IF NOT EXISTS idx_audit_log_rel_table_name ON audit_log(rel_table_name);
CREATE INDEX IF NOT EXISTS idx_audit_log_rel_table_uid_fk ON audit_log(rel_table_uid_fk);
CREATE INDEX IF NOT EXISTS idx_audit_log_rel_table_euid_fk ON audit_log(rel_table_euid_fk);
CREATE INDEX IF NOT EXISTS idx_audit_log_is_deleted ON audit_log(is_deleted);
CREATE INDEX IF NOT EXISTS idx_audit_log_operation_type ON audit_log(operation_type);
CREATE INDEX IF NOT EXISTS idx_audit_log_changed_at ON audit_log(changed_at);
CREATE INDEX IF NOT EXISTS idx_audit_log_changed_by ON audit_log(changed_by);
CREATE INDEX IF NOT EXISTS idx_audit_log_json_addl_gin ON audit_log USING GIN (json_addl);
CREATE INDEX IF NOT EXISTS idx_audit_log_domain_entity
    ON audit_log(domain_code, issuer_app_code, rel_table_name, rel_table_uid_fk);
CREATE INDEX IF NOT EXISTS idx_audit_log_domain_timeline
    ON audit_log(domain_code, issuer_app_code, changed_at DESC);

-- RLS must remain in force for each historical candidate. Project
-- endpoint text so PostgreSQL can use a direct equality index without
-- pushing JSON extraction below security qualifiers. Group both columns
-- in one ALTER per table for a single rewrite of retained rows.

ALTER TABLE audit_log
    ADD COLUMN IF NOT EXISTS lineage_parent_uid TEXT GENERATED ALWAYS AS (
        CASE WHEN rel_table_name = 'generic_instance_lineage'
                   AND json_addl->>'format' IN ('tapdb.revision/v1', 'tapdb.adoption/v1')
             THEN json_addl->'after'->>'parent_instance_uid' END
    ) STORED,
    ADD COLUMN IF NOT EXISTS lineage_child_uid TEXT GENERATED ALWAYS AS (
        CASE WHEN rel_table_name = 'generic_instance_lineage'
                   AND json_addl->>'format' IN ('tapdb.revision/v1', 'tapdb.adoption/v1')
             THEN json_addl->'after'->>'child_instance_uid' END
    ) STORED;
ALTER TABLE tapdb_history_baseline
    ADD COLUMN IF NOT EXISTS lineage_parent_uid TEXT GENERATED ALWAYS AS (
        CASE WHEN rel_table_name = 'generic_instance_lineage'
             THEN state->>'parent_instance_uid' END
    ) STORED,
    ADD COLUMN IF NOT EXISTS lineage_child_uid TEXT GENERATED ALWAYS AS (
        CASE WHEN rel_table_name = 'generic_instance_lineage'
             THEN state->>'child_instance_uid' END
    ) STORED;

CREATE INDEX IF NOT EXISTS idx_audit_lineage_parent_uid
    ON audit_log (lineage_parent_uid)
    INCLUDE (rel_table_uid_fk)
    WHERE rel_table_name = 'generic_instance_lineage';
CREATE INDEX IF NOT EXISTS idx_audit_lineage_child_uid
    ON audit_log (lineage_child_uid)
    INCLUDE (rel_table_uid_fk)
    WHERE rel_table_name = 'generic_instance_lineage';
CREATE INDEX IF NOT EXISTS idx_baseline_lineage_parent_uid
    ON tapdb_history_baseline (lineage_parent_uid, epoch)
    INCLUDE (rel_table_uid_fk)
    WHERE rel_table_name = 'generic_instance_lineage';
CREATE INDEX IF NOT EXISTS idx_baseline_lineage_child_uid
    ON tapdb_history_baseline (lineage_child_uid, epoch)
    INCLUDE (rel_table_uid_fk)
    WHERE rel_table_name = 'generic_instance_lineage';

-- Applying the schema to retained data adds stored columns without their
-- selectivity statistics. Give endpoint probes the same estimates as the
-- forward migration before the first historical read.
ANALYZE audit_log (lineage_parent_uid, lineage_child_uid);
ANALYZE tapdb_history_baseline (lineage_parent_uid, lineage_child_uid);

-- generic_instance machine_uuid index
CREATE UNIQUE INDEX IF NOT EXISTS idx_generic_instance_machine_uuid
    ON generic_instance(machine_uuid) WHERE machine_uuid IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_generic_instance_domain_machine_uuid
    ON generic_instance(domain_code, issuer_app_code, machine_uuid)
    WHERE machine_uuid IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_generic_instance_natural_identity_global
    ON generic_instance (
        domain_code, issuer_app_code, template_uid, identity_key
    )
    WHERE identity_key IS NOT NULL AND tenant_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_generic_instance_natural_identity_tenant
    ON generic_instance (
        domain_code, issuer_app_code, tenant_id, template_uid, identity_key
    )
    WHERE identity_key IS NOT NULL AND tenant_id IS NOT NULL;

-- outbox_event indexes
CREATE INDEX IF NOT EXISTS idx_outbox_event_status_next_attempt_at
    ON outbox_event(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_outbox_event_message_uid
    ON outbox_event(message_uid);
CREATE INDEX IF NOT EXISTS idx_outbox_event_domain
    ON outbox_event(domain_code, issuer_app_code);
CREATE INDEX IF NOT EXISTS idx_outbox_event_status_next
    ON outbox_event(status, next_attempt_at)
    WHERE status IN ('pending', 'failed');
CREATE INDEX IF NOT EXISTS idx_outbox_event_lease
    ON outbox_event(status, lease_expires_dt)
    WHERE status = 'delivering';

-- outbox_event_attempt indexes
CREATE INDEX IF NOT EXISTS idx_outbox_attempt_event_id
    ON outbox_event_attempt(outbox_event_id, attempt_no);

-- outbox: scoped dispatch, destination, admin
CREATE INDEX IF NOT EXISTS idx_outbox_event_domain_status_next
    ON outbox_event(domain_code, issuer_app_code, status, next_attempt_at)
    WHERE status IN ('pending', 'failed');
CREATE INDEX IF NOT EXISTS idx_outbox_event_destination_status
    ON outbox_event(destination, status);
CREATE INDEX IF NOT EXISTS idx_outbox_event_domain_destination_status_created
    ON outbox_event(domain_code, issuer_app_code, destination, status, created_dt DESC);
CREATE INDEX IF NOT EXISTS idx_outbox_event_claim_token
    ON outbox_event(claim_token)
    WHERE claim_token IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_outbox_event_domain_status_created
    ON outbox_event(domain_code, status, created_dt);
CREATE INDEX IF NOT EXISTS idx_outbox_event_receipt_machine_uuid
    ON outbox_event(receipt_machine_uuid)
    WHERE receipt_machine_uuid IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_outbox_event_tenant_created_dt
    ON outbox_event(tenant_id, created_dt DESC);

-- outbox_event_attempt: time-ordered
CREATE INDEX IF NOT EXISTS idx_outbox_attempt_event_time
    ON outbox_event_attempt(outbox_event_id, attempt_started_dt DESC);

-- inbox_message indexes
CREATE INDEX IF NOT EXISTS idx_inbox_message_domain
    ON inbox_message(domain_code, issuer_app_code);
CREATE INDEX IF NOT EXISTS idx_inbox_message_status
    ON inbox_message(status)
    WHERE status IN ('received', 'processing');
CREATE INDEX IF NOT EXISTS idx_inbox_message_domain_status
    ON inbox_message(domain_code, issuer_app_code, status);
CREATE INDEX IF NOT EXISTS idx_inbox_message_machine_uuid
    ON inbox_message(message_machine_uuid);
CREATE INDEX IF NOT EXISTS idx_inbox_message_domain_machine_uuid
    ON inbox_message(domain_code, issuer_app_code, message_machine_uuid);

--------------------------------------------------------------------------------
-- FUNCTIONS
--------------------------------------------------------------------------------

-- Meridian EUID: Crockford Base32 encode (positive integer -> unpadded text)
CREATE OR REPLACE FUNCTION crockford_base32_encode(val BIGINT)
RETURNS TEXT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    alphabet TEXT := '0123456789ABCDEFGHJKMNPQRSTVWXYZ';
    result TEXT := '';
    remainder BIGINT;
BEGIN
    IF val <= 0 THEN
        RAISE EXCEPTION 'EUID body must be a positive integer, got %', val;
    END IF;
    WHILE val > 0 LOOP
        remainder := val % 32;
        result := substr(alphabet, (remainder + 1)::integer, 1) || result;
        val := val / 32;
    END LOOP;
    RETURN result;
END;
$$;

-- Meridian EUID: Crockford Base32 decode (unpadded text -> integer)
CREATE OR REPLACE FUNCTION crockford_base32_decode(val TEXT)
RETURNS BIGINT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    alphabet TEXT := '0123456789ABCDEFGHJKMNPQRSTVWXYZ';
    idx INT;
    out_val BIGINT := 0;
    ch CHAR;
BEGIN
    IF val IS NULL OR val = '' THEN
        RAISE EXCEPTION 'EUID body must be non-empty';
    END IF;

    FOR idx IN 1..length(val) LOOP
        ch := substr(val, idx, 1);
        IF position(ch IN alphabet) = 0 THEN
            RAISE EXCEPTION 'Invalid character "%" in EUID body', ch;
        END IF;
        out_val := out_val * 32 + (position(ch IN alphabet) - 1);
    END LOOP;

    IF out_val <= 0 THEN
        RAISE EXCEPTION 'Decoded EUID body must be a positive integer, got %', out_val;
    END IF;

    RETURN out_val;
END;
$$;

-- Validate Meridian prefix (1-4 Crockford Base32 chars, no I/L/O/U)
CREATE OR REPLACE FUNCTION tapdb_validate_meridian_prefix(prefix TEXT)
RETURNS TEXT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    norm TEXT := upper(trim(prefix));
BEGIN
    IF norm !~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$' THEN
        RAISE EXCEPTION
            'Invalid Meridian prefix "%" (must match ^[0-9A-HJ-KMNP-TV-Z]{1,4}$)',
            prefix;
    END IF;
    RETURN norm;
END;
$$;

-- Meridian 1.0.0: structural parsing selects v2 or v3 without rewriting IDs.
CREATE OR REPLACE FUNCTION meridian_euid_parts(euid TEXT)
RETURNS TEXT[] LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    parts TEXT[] := string_to_array(euid, '-');
BEGIN
    IF array_length(parts, 1) = 3 AND length(parts[3]) >= 2 THEN
        parts := ARRAY[parts[1], parts[2], left(parts[3], -1), right(parts[3], 1)];
    ELSIF array_length(parts, 1) = 4 THEN
        NULL;
    ELSE
        RAISE EXCEPTION 'Invalid Meridian EUID structure: %', euid;
    END IF;
    IF parts[1] !~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'
       OR parts[2] !~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$'
       OR parts[3] !~ '^[1-9A-HJ-KMNP-TV-Z][0-9A-HJ-KMNP-TV-Z]*$'
       OR parts[4] !~ '^[0-9A-HJ-KMNP-TV-Z]$' THEN
        RAISE EXCEPTION 'Invalid Meridian EUID components: %', euid;
    END IF;
    RETURN parts;
END;
$$;

CREATE OR REPLACE FUNCTION meridian_euid_domain_code(euid TEXT)
RETURNS TEXT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
BEGIN
    RETURN (meridian_euid_parts(euid))[1];
END;
$$;

CREATE OR REPLACE FUNCTION meridian_euid_prefix(euid TEXT)
RETURNS TEXT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
BEGIN
    RETURN (meridian_euid_parts(euid))[2];
END;
$$;

CREATE OR REPLACE FUNCTION meridian_euid_seq_from_euid(euid TEXT)
RETURNS BIGINT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
BEGIN
    RETURN crockford_base32_decode((meridian_euid_parts(euid))[3]);
END;
$$;

-- Original arithmetic is unchanged for v2's separator-free payload.
-- For v3, each separator is zero-valued and consumes a weight position.
CREATE OR REPLACE FUNCTION meridian_luhn_mod32_check(payload TEXT)
RETURNS CHAR LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    alphabet TEXT := '0123456789ABCDEFGHJKMNPQRSTVWXYZ';
    i INT; ch CHAR; v INT; factor INT; p INT;
    total INT := 0; payload_len INT; check_value INT;
BEGIN
    payload_len := length(payload);
    IF payload_len = 0 THEN
        RAISE EXCEPTION 'Meridian checksum payload must be nonempty';
    END IF;
    FOR i IN REVERSE payload_len..1 LOOP
        ch := substr(payload, i, 1);
        v := CASE WHEN ch = '-' THEN 0 ELSE position(ch IN alphabet) - 1 END;
        IF v < 0 THEN
            RAISE EXCEPTION 'Invalid character "%" in EUID payload', ch;
        END IF;
        factor := CASE WHEN (payload_len - i) % 2 = 0 THEN 2 ELSE 1 END;
        p := v * factor;
        total := total + (p / 32) + (p % 32);
    END LOOP;
    check_value := (32 - (total % 32)) % 32;
    RETURN substr(alphabet, check_value + 1, 1);
END;
$$;

-- Preserve supplied identifiers: compare their own format/checksum and allocation.
CREATE OR REPLACE FUNCTION meridian_euid_matches(euid TEXT, prefix TEXT, seq_val BIGINT, domain_code TEXT)
RETURNS BOOLEAN LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    parts TEXT[] := meridian_euid_parts(euid);
    payload TEXT;
BEGIN
    IF parts[1] <> domain_code OR parts[2] <> prefix
       OR crockford_base32_decode(parts[3]) <> seq_val THEN
        RETURN FALSE;
    END IF;
    IF length(euid) - length(replace(euid, '-', '')) = 2 THEN
        payload := parts[1] || parts[2] || parts[3];
    ELSE
        payload := parts[1] || '-' || parts[2] || '-' || parts[3] || '-';
    END IF;
    RETURN parts[4] = meridian_luhn_mod32_check(payload);
END;
$$;

-- New issuance always uses DOMAIN-PREFIX-BODY-CHECK.
CREATE OR REPLACE FUNCTION meridian_generate_euid(prefix TEXT, seq_val BIGINT, domain_code TEXT)
RETURNS TEXT LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    normalized_prefix TEXT;
    normalized_dc TEXT;
    payload TEXT;
BEGIN
    normalized_prefix := tapdb_validate_meridian_prefix(prefix);
    IF domain_code IS NULL OR trim(domain_code) = '' THEN
        RAISE EXCEPTION 'domain_code is required for Meridian EUID generation';
    END IF;
    normalized_dc := tapdb_validate_domain_code(domain_code);
    payload := normalized_dc || '-' || normalized_prefix || '-'
        || crockford_base32_encode(seq_val) || '-';
    RETURN payload || meridian_luhn_mod32_check(payload);
END;
$$;

CREATE OR REPLACE FUNCTION meridian_generate_euid(prefix TEXT, seq_val BIGINT)
RETURNS TEXT LANGUAGE plpgsql STABLE STRICT AS $$
BEGIN
    RETURN meridian_generate_euid(prefix, seq_val, tapdb_current_domain_code());
END;
$$;

-- tapdb-managed-allocator-functions:start
-- Meridian package 2.0.1 implements the explicitly selected 2.0.0 contract.
-- These routines never dispatch based on the spelling of an identifier.
CREATE OR REPLACE FUNCTION meridian_generate_base23(site TEXT, app TEXT, seq_val BIGINT)
RETURNS TEXT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    alphabet CONSTANT TEXT := 'ABCDEFGHJKLMNPQRSTVWXYZ';
    value BIGINT := seq_val;
    payload TEXT;
    encoded TEXT := '';
    residue INTEGER := 0;
    boundary INTEGER := 4 * (length(site) - 1) + length(app) - 1;
BEGIN
    IF site COLLATE "C" !~ '^[ABCDEFGHJKLMNPQRSTVWXYZ]{1,4}$'
       OR app COLLATE "C" !~ '^[ABCDEFGHJKLMNPQRSTVWXYZ]{1,4}$' THEN
        RAISE EXCEPTION 'Meridian 2.0.0 requires exact SITE and APP tokens';
    END IF;
    IF seq_val <= 0 THEN
        RAISE EXCEPTION 'Meridian 2.0.0 RANGE';
    END IF;
    WHILE value > 0 LOOP
        encoded := substr(alphabet, (value % 23)::integer + 1, 1) || encoded;
        value := value / 23;
    END LOOP;
    payload := site || app || encoded;
    FOR i IN 1..length(payload) LOOP
        residue := (5 * residue + strpos(alphabet, substr(payload, i, 1)) - 1) % 23;
    END LOOP;
    residue := (23 - ((5 * residue + boundary) % 23)) % 23;
    RETURN site || '-' || app || '-' || encoded || substr(alphabet, residue + 1, 1);
END;
$$;

CREATE OR REPLACE FUNCTION meridian_decode_base23(euid TEXT)
RETURNS BIGINT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    alphabet CONSTANT TEXT := 'ABCDEFGHJKLMNPQRSTVWXYZ';
    parts TEXT[];
    encoded TEXT;
    digit INTEGER;
    value BIGINT := 0;
BEGIN
    IF euid COLLATE "C" ~ '[^ABCDEFGHJKLMNPQRSTVWXYZ-]' THEN
        RAISE EXCEPTION 'Meridian 2.0.0 CHARACTER';
    END IF;
    IF octet_length(euid) NOT BETWEEN 6 AND 25 THEN
        RAISE EXCEPTION 'Meridian 2.0.0 STRUCTURE';
    END IF;
    parts := string_to_array(euid, '-');
    IF cardinality(parts) <> 3 OR length(parts[1]) NOT BETWEEN 1 AND 4
       OR length(parts[2]) NOT BETWEEN 1 AND 4 OR length(parts[3]) NOT BETWEEN 2 AND 15 THEN
        RAISE EXCEPTION 'Meridian 2.0.0 STRUCTURE';
    END IF;
    encoded := left(parts[3], -1);
    IF length(encoded) > 1 AND left(encoded, 1) = 'A' THEN
        RAISE EXCEPTION 'Meridian 2.0.0 NONCANONICAL';
    END IF;
    FOR i IN 1..length(encoded) LOOP
        digit := strpos(alphabet, substr(encoded, i, 1)) - 1;
        IF value > (9223372036854775807::bigint - digit) / 23 THEN
            RAISE EXCEPTION 'Meridian 2.0.0 RANGE';
        END IF;
        value := value * 23 + digit;
    END LOOP;
    IF value = 0 THEN
        RAISE EXCEPTION 'Meridian 2.0.0 RANGE';
    END IF;
    IF meridian_generate_base23(parts[1], parts[2], value) COLLATE "C" <> euid THEN
        RAISE EXCEPTION 'Meridian 2.0.0 CHECK';
    END IF;
    RETURN value;
END;
$$;

-- A row's format and allocator evidence survive later policy transitions.
CREATE OR REPLACE FUNCTION tapdb_immutable_issuance()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.euid, NEW.euid_prefix, NEW.euid_seq, NEW.euid_spec_version,
        NEW.euid_site, NEW.euid_registry_revision) IS DISTINCT FROM
       (OLD.euid, OLD.euid_prefix, OLD.euid_seq, OLD.euid_spec_version,
        OLD.euid_site, OLD.euid_registry_revision) THEN
        RAISE EXCEPTION 'TapDB issued identity is immutable';
    END IF;
    RETURN NEW;
END;
$$;

-- Resolve once per insert. A concurrent policy change cannot mix versions or
-- SITE/APP evidence inside one allocation. Never derive SITE from domain_code.
CREATE OR REPLACE FUNCTION tapdb_issuance_policy()
RETURNS JSONB LANGUAGE plpgsql STABLE AS $$
DECLARE
    policy JSONB;
BEGIN
    EXECUTE pg_catalog.format(
        'SELECT pg_catalog.to_jsonb(p) FROM %I.tapdb_issuance_profile p '
        'WHERE domain_code = $1 AND issuer_app_code = $2', pg_catalog.current_schema()
    ) INTO policy USING tapdb_current_domain_code(), tapdb_current_owner_repo_name();
    IF policy IS NULL THEN
        RAISE EXCEPTION 'Missing explicit native issuance profile for domain %, owner %',
            tapdb_current_domain_code(), tapdb_current_owner_repo_name();
    END IF;
    IF policy->>'version' = '2' THEN
        IF policy->>'spec_version' IS DISTINCT FROM '2.0.0'
           OR policy->>'mode' IS DISTINCT FROM 'canonical'
           OR (policy->>'site') COLLATE "C" !~ '^[ABCDEFGHJKLMNPQRSTVWXYZ]{1,4}$'
           OR policy->>'site' IS NULL
           OR NULLIF(btrim(policy->>'registry_revision'), '') IS NULL
           OR policy->>'role_prefixes' IS NULL THEN
            RAISE EXCEPTION 'Malformed Meridian 2.0.0 issuance policy';
        END IF;
    ELSIF policy->>'version' IS DISTINCT FROM '1' THEN
        RAISE EXCEPTION 'Unsupported native issuance profile version %', policy->>'version';
    END IF;
    RETURN policy;
END;
$$;

CREATE OR REPLACE FUNCTION tapdb_profile_prefix(declared_prefix TEXT, policy JSONB)
RETURNS TEXT LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    allocation_mode TEXT := policy->>'mode';
    fixed_prefix TEXT := policy->>'prefix';
    template_prefix TEXT := policy->>'template_prefix';
BEGIN
    IF policy->>'version' = '2' THEN
        IF declared_prefix COLLATE "C" !~ '^[ABCDEFGHJKLMNPQRSTVWXYZ]{1,4}$' THEN
            RAISE EXCEPTION 'Invalid Meridian 2.0.0 APP';
        END IF;
        RETURN declared_prefix;
    END IF;
    IF allocation_mode = 'canonical' AND fixed_prefix IS NULL THEN
        IF template_prefix IS NOT NULL THEN
            PERFORM tapdb_validate_meridian_prefix(template_prefix);
        END IF;
        RETURN tapdb_validate_meridian_prefix(declared_prefix);
    ELSIF allocation_mode = 'single_prefix' AND fixed_prefix IS NOT NULL AND template_prefix IS NULL THEN
        RETURN tapdb_validate_meridian_prefix(fixed_prefix);
    ELSIF allocation_mode = 'template_split' AND fixed_prefix IS NOT NULL
          AND template_prefix IS NOT NULL AND template_prefix <> fixed_prefix THEN
        PERFORM tapdb_validate_meridian_prefix(template_prefix);
        RETURN tapdb_validate_meridian_prefix(fixed_prefix);
    END IF;
    RAISE EXCEPTION 'Malformed explicit native issuance profile';
END;
$$;

CREATE OR REPLACE FUNCTION tapdb_resolve_issuance_prefix(declared_prefix TEXT)
RETURNS TEXT LANGUAGE plpgsql STABLE STRICT AS $$
DECLARE
    policy JSONB := tapdb_issuance_policy();
BEGIN
    IF policy->>'version' = '2' THEN
        RETURN tapdb_profile_prefix(policy#>>'{role_prefixes,generic}', policy);
    END IF;
    RETURN tapdb_profile_prefix(declared_prefix, policy);
END;
$$;

CREATE OR REPLACE FUNCTION tapdb_require_instance_prefix(declared_prefix TEXT)
RETURNS TEXT LANGUAGE plpgsql STABLE AS $$
DECLARE
    policy JSONB := tapdb_issuance_policy();
    normalized TEXT := CASE WHEN policy->>'version' = '2' THEN declared_prefix
                            ELSE tapdb_validate_meridian_prefix(declared_prefix) END;
    effective TEXT := tapdb_profile_prefix(normalized, policy);
BEGIN
    IF normalized IS DISTINCT FROM effective THEN
        RAISE EXCEPTION 'Declared prefix % conflicts with explicit issuance prefix %',
            normalized, effective;
    END IF;
    RETURN effective;
END;
$$;

-- The issuer chooses these routes at provisioning. An instance supplies only
-- its normal properties. Its native template determines which route can apply.
CREATE OR REPLACE FUNCTION tapdb_role_instance_prefix(template_category TEXT, template_type TEXT, template_subtype TEXT, object_properties JSONB, roles JSONB)
RETURNS TEXT LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    rules JSONB := roles->'instances';
    selected JSONB;
    token TEXT;
BEGIN
    selected := COALESCE(
        rules->(template_category || '/' || template_type || '/' || template_subtype),
        rules->(template_category || '/' || template_type), rules->template_category
    );
    IF selected IS NULL THEN
        token := roles->>'generic';
    ELSIF pg_catalog.jsonb_typeof(selected) = 'string' THEN
        token := selected #>> '{}';
    ELSE
        token := (selected->'values')->>(object_properties->>(selected->>'property'));
        IF token IS NULL THEN
            RAISE EXCEPTION 'Instance requires a defined allocation property % for %/%/%',
                selected->>'property', template_category, template_type, template_subtype;
        END IF;
    END IF;
    IF token IS NULL THEN
        RAISE EXCEPTION 'The configured role does not declare an allocation prefix';
    END IF;
    IF token COLLATE "C" !~ '^[ABCDEFGHJKLMNPQRSTVWXYZ]{1,4}$'
       AND token COLLATE "C" !~ '^[0-9A-HJ-KMNP-TV-Z]{1,4}$' THEN
        RAISE EXCEPTION 'Invalid role allocation prefix';
    END IF;
    RETURN token;
END;
$$;

-- Resolve a configured entity against the same policy used for issuance.
CREATE OR REPLACE FUNCTION tapdb_policy_identity_prefix(entity_name TEXT, policy JSONB)
RETURNS TEXT LANGUAGE plpgsql STABLE STRICT AS $$
DECLARE
    prefix TEXT;
    dc TEXT := tapdb_current_domain_code();
    owner_repo_name TEXT := tapdb_current_owner_repo_name();
    expected TEXT;
BEGIN
    EXECUTE pg_catalog.format(
        'SELECT p.prefix FROM %I.tapdb_identity_prefix_config p '
        'WHERE p.entity = $1 AND p.domain_code = $2 AND p.issuer_app_code = $3',
        pg_catalog.current_schema()
    ) INTO prefix USING entity_name, dc, owner_repo_name;
    IF prefix IS NULL THEN
        RAISE EXCEPTION
            'Missing EUID prefix configuration for entity "%" (domain=%, owner_repo=%) in tapdb_identity_prefix_config',
            entity_name, dc, owner_repo_name;
    END IF;

    expected := tapdb_profile_prefix(prefix, policy);
    IF policy->>'role_prefixes' IS NOT NULL THEN
        expected := policy->'role_prefixes'->>
            CASE entity_name WHEN 'generic_template' THEN 'template'
                             WHEN 'generic_instance_lineage' THEN 'lineage' ELSE 'generic' END;
    ELSIF entity_name = 'generic_template' AND policy->>'template_prefix' IS NOT NULL THEN
        expected := policy->>'template_prefix';
    END IF;
    IF policy->>'version' = '1' THEN
        prefix := tapdb_validate_meridian_prefix(prefix);
        expected := tapdb_validate_meridian_prefix(expected);
    END IF;
    IF prefix IS DISTINCT FROM expected THEN
        RAISE EXCEPTION 'Identity entity % prefix % conflicts with explicit issuance prefix %',
            entity_name, prefix, expected;
    END IF;
    IF prefix IN ('GX', 'TGX') AND policy->>'version' = '1' THEN
        RAISE EXCEPTION 'Identity entity "%" is configured with unresolved/reserved prefix "%"',
            entity_name, prefix;
    END IF;
    RETURN prefix;
END;
$$;

CREATE OR REPLACE FUNCTION tapdb_get_identity_prefix(entity_name TEXT)
RETURNS TEXT LANGUAGE plpgsql STABLE STRICT AS $$
BEGIN
    RETURN tapdb_policy_identity_prefix(entity_name, tapdb_issuance_policy());
END;
$$;

CREATE OR REPLACE FUNCTION set_generic_template_euid()
RETURNS TRIGGER AS $$
DECLARE
    policy JSONB := tapdb_issuance_policy();
    roles JSONB := NULLIF(policy->'role_prefixes', 'null'::jsonb);
    prefix TEXT;
    dc TEXT;
    seq_val BIGINT;
    seq_name TEXT;
    route JSONB;
BEGIN
    NEW.domain_code := policy->>'domain_code';
    NEW.issuer_app_code := policy->>'issuer_app_code';
    IF policy->>'version' = '2'
       AND (NEW.euid IS NOT NULL OR NEW.euid_prefix IS NOT NULL OR NEW.euid_seq IS NOT NULL
            OR NEW.euid_spec_version IS NOT NULL OR NEW.euid_site IS NOT NULL
            OR NEW.euid_registry_revision IS NOT NULL) THEN
        RAISE EXCEPTION 'Meridian 2.0.0 issuance requires a server-allocated identity';
    END IF;
    IF policy->>'version' = '2' THEN
        NEW.instance_prefix := tapdb_profile_prefix(NEW.instance_prefix, policy);
        route := COALESCE(
            roles->'instances'->(NEW.category || '/' || NEW.type || '/' || NEW.subtype),
            roles->'instances'->(NEW.category || '/' || NEW.type),
            roles->'instances'->NEW.category
        );
        IF NEW.instance_prefix IS DISTINCT FROM roles->>'generic'
           AND NEW.instance_prefix IS DISTINCT FROM (route #>> '{}')
           AND NOT EXISTS (
               SELECT 1 FROM pg_catalog.jsonb_each_text(route->'values') AS selection
               WHERE selection.value = NEW.instance_prefix
           ) THEN
            RAISE EXCEPTION 'Template prefix is not an assigned APP for this role';
        END IF;
    ELSE
        NEW.instance_prefix := tapdb_validate_meridian_prefix(NEW.instance_prefix);
        IF NEW.instance_prefix IS DISTINCT FROM tapdb_profile_prefix(NEW.instance_prefix, policy) THEN
            RAISE EXCEPTION 'Declared prefix % conflicts with explicit issuance prefix %',
                NEW.instance_prefix, policy->>'prefix';
        END IF;
    END IF;

    IF NEW.euid IS NULL OR NEW.euid = '' THEN
        prefix := tapdb_policy_identity_prefix('generic_template', policy);
        seq_name := pg_catalog.format(
            '%I.%I', TG_TABLE_SCHEMA, pg_catalog.lower(prefix) || '_instance_seq'
        );
        BEGIN
            seq_val := pg_catalog.nextval(seq_name::pg_catalog.regclass);
        EXCEPTION WHEN undefined_table OR undefined_object THEN
            RAISE EXCEPTION
                'Missing EUID sequence % for prefix %. Create and initialize it before inserting rows.',
                seq_name, prefix;
        END;
        IF policy->>'version' = '2' THEN
            NEW.euid := meridian_generate_base23(policy->>'site', prefix, seq_val);
        ELSE
            NEW.euid := meridian_generate_euid(prefix, seq_val, NEW.domain_code);
        END IF;
    ELSE
        -- Only historical field contracts support supplied identifiers.
        dc := meridian_euid_domain_code(NEW.euid);
        prefix := tapdb_validate_meridian_prefix(COALESCE(NEW.euid_prefix, meridian_euid_prefix(NEW.euid)));
        IF roles IS NOT NULL OR policy->>'template_prefix' IS NOT NULL THEN
            IF prefix IS DISTINCT FROM tapdb_policy_identity_prefix('generic_template', policy)
               OR (roles IS NOT NULL AND dc IS DISTINCT FROM NEW.domain_code) THEN
                RAISE EXCEPTION 'Provided template EUID prefix conflicts with explicit template issuance prefix';
            END IF;
        ELSIF prefix IS DISTINCT FROM tapdb_profile_prefix(prefix, policy) THEN
            RAISE EXCEPTION 'Declared prefix % conflicts with explicit issuance prefix %', prefix, policy->>'prefix';
        END IF;
        seq_val := COALESCE(NEW.euid_seq, meridian_euid_seq_from_euid(NEW.euid));
        IF meridian_euid_matches(NEW.euid, prefix, seq_val, dc) IS NOT TRUE THEN
            RAISE EXCEPTION 'Provided EUID does not match provided/generated prefix+seq: %', NEW.euid;
        END IF;
    END IF;
    NEW.euid_prefix := prefix;
    NEW.euid_seq := seq_val;
    NEW.euid_spec_version := policy->>'spec_version';
    NEW.euid_site := policy->>'site';
    NEW.euid_registry_revision := policy->>'registry_revision';
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION set_generic_instance_euid()
RETURNS TRIGGER AS $$
DECLARE
    policy JSONB := tapdb_issuance_policy();
    roles JSONB := NULLIF(policy->'role_prefixes', 'null'::jsonb);
    prefix TEXT;
    dc TEXT;
    seq_val BIGINT;
    seq_name TEXT;
    template_type RECORD;
BEGIN
    NEW.domain_code := policy->>'domain_code';
    NEW.issuer_app_code := policy->>'issuer_app_code';
    IF policy->>'version' = '2'
       AND (NEW.euid IS NOT NULL OR NEW.euid_prefix IS NOT NULL OR NEW.euid_seq IS NOT NULL
            OR NEW.euid_spec_version IS NOT NULL OR NEW.euid_site IS NOT NULL
            OR NEW.euid_registry_revision IS NOT NULL) THEN
        RAISE EXCEPTION 'Meridian 2.0.0 issuance requires a server-allocated identity';
    END IF;
    -- The selected UID stays exact. Rank before testing lifecycle state so
    -- retirement never reopens an older version. Policy also covers supplied
    -- historical IDs, before any instance sequence is advanced.
    EXECUTE pg_catalog.format($family$
        SELECT t.uid, t.category, t.type, t.subtype, t.instance_prefix,
               t.version, t.is_deleted, t.bstatus, latest.version AS highest
          FROM %1$I.generic_template t
          CROSS JOIN LATERAL (
              SELECT CASE WHEN count(*) = 1 AND count(ranked.components) = 1
                          THEN min(ranked.version) END AS version
                FROM (
                    SELECT f.version,
                           CASE WHEN f.version ~ '^[0-9]+([.][0-9]+)*$'
                                THEN string_to_array(f.version, '.')::numeric[] END AS components
                      FROM %1$I.generic_template f
                     WHERE f.domain_code = t.domain_code AND f.issuer_app_code = t.issuer_app_code
                       AND f.tenant_id IS NOT DISTINCT FROM t.tenant_id
                       AND (f.category, f.type, f.subtype) = (t.category, t.type, t.subtype)
                     ORDER BY components DESC NULLS FIRST FETCH FIRST 1 ROW WITH TIES
                ) ranked
          ) latest
         WHERE t.uid = $1 AND t.domain_code = $2 AND t.issuer_app_code = $3
    $family$, TG_TABLE_SCHEMA)
    INTO template_type USING NEW.template_uid, NEW.domain_code, NEW.issuer_app_code;
    IF template_type.uid IS NULL THEN
        RAISE EXCEPTION 'Template unavailable for generic_instance allocation in the current domain and issuer scope'
            USING HINT = 'Select a live, issuer-owned template in the current transaction.';
    END IF;
    IF template_type.highest IS NULL THEN
        RAISE EXCEPTION 'Template family has no unambiguous numeric maximum'
            USING ERRCODE = '23514', CONSTRAINT = 'tapdb_template_version';
    END IF;
    IF template_type.is_deleted OR template_type.bstatus IS DISTINCT FROM 'active' THEN
        RAISE EXCEPTION 'Template version % is retired or inactive', template_type.version
            USING ERRCODE = '23514', CONSTRAINT = 'tapdb_template_version';
    END IF;
    IF template_type.version <> template_type.highest THEN
        RAISE EXCEPTION 'Template version % is superseded. Highest version is %',
            template_type.version, template_type.highest
            USING ERRCODE = '23514', CONSTRAINT = 'tapdb_template_version';
    END IF;
    IF (NEW.category, NEW.type, NEW.subtype, NEW.version) IS DISTINCT FROM
       (template_type.category, template_type.type, template_type.subtype, template_type.version) THEN
        RAISE EXCEPTION 'Instance coordinates do not match the selected template'
            USING ERRCODE = '23514', CONSTRAINT = 'tapdb_template_version';
    END IF;
    IF roles IS NOT NULL OR NEW.euid IS NULL OR NEW.euid = '' THEN
        IF roles IS NOT NULL THEN
            prefix := tapdb_role_instance_prefix(template_type.category, template_type.type, template_type.subtype,
                                                NEW.json_addl->'properties', roles);
            prefix := tapdb_profile_prefix(prefix, policy);
        ELSE
            IF NULLIF(pg_catalog.btrim(template_type.instance_prefix), '') IS NULL THEN
                RAISE EXCEPTION
                    'Missing template instance_prefix for generic_instance template_uid % (domain=%, owner_repo=%)',
                    NEW.template_uid, NEW.domain_code, NEW.issuer_app_code;
            END IF;
            prefix := tapdb_validate_meridian_prefix(template_type.instance_prefix);
            IF prefix IS DISTINCT FROM tapdb_profile_prefix(prefix, policy) THEN
                RAISE EXCEPTION 'Declared prefix % conflicts with explicit issuance prefix %', prefix, policy->>'prefix';
            END IF;
            IF prefix = 'XRF' AND template_type.category = 'reference'
               AND template_type.type = 'external_identifier'
               AND (template_type.subtype, template_type.version) IN (('tapdb_object', '2.0'), ('tapdb_object', '3.0'), ('opaque', '1.0'))
               AND policy->>'mode' = 'canonical' AND policy->>'external_reference_prefix' IS NOT NULL THEN
                prefix := tapdb_validate_meridian_prefix(policy->>'external_reference_prefix');
            END IF;
        END IF;
    END IF;

    IF NEW.euid IS NULL OR NEW.euid = '' THEN
        seq_name := pg_catalog.format(
            '%I.%I', TG_TABLE_SCHEMA, pg_catalog.lower(prefix) || '_instance_seq'
        );
        BEGIN
            seq_val := pg_catalog.nextval(seq_name::pg_catalog.regclass);
        EXCEPTION WHEN undefined_table OR undefined_object THEN
            RAISE EXCEPTION
                'Missing EUID sequence % for instance_prefix %. Create and initialize it before inserting instances.',
                seq_name, prefix;
        END;
        IF policy->>'version' = '2' THEN
            NEW.euid := meridian_generate_base23(policy->>'site', prefix, seq_val);
        ELSE
            NEW.euid := meridian_generate_euid(prefix, seq_val, NEW.domain_code);
        END IF;
    ELSE
        -- Only historical field contracts support supplied identifiers.
        dc := meridian_euid_domain_code(NEW.euid);
        IF prefix IS NOT NULL AND prefix IS DISTINCT FROM COALESCE(NEW.euid_prefix, meridian_euid_prefix(NEW.euid)) THEN
            RAISE EXCEPTION 'Provided instance EUID conflicts with the configured template allocation';
        END IF;
        prefix := tapdb_validate_meridian_prefix(COALESCE(NEW.euid_prefix, meridian_euid_prefix(NEW.euid)));
        IF prefix IS DISTINCT FROM tapdb_profile_prefix(prefix, policy) THEN
            RAISE EXCEPTION 'Declared prefix % conflicts with explicit issuance prefix %', prefix, policy->>'prefix';
        END IF;
        seq_val := COALESCE(NEW.euid_seq, meridian_euid_seq_from_euid(NEW.euid));
        IF (roles IS NOT NULL AND dc IS DISTINCT FROM NEW.domain_code)
           OR meridian_euid_matches(NEW.euid, prefix, seq_val, dc) IS NOT TRUE THEN
            RAISE EXCEPTION 'Provided EUID does not match provided/generated prefix+seq: %', NEW.euid;
        END IF;
    END IF;
    NEW.euid_prefix := prefix;
    NEW.euid_seq := seq_val;
    NEW.euid_spec_version := policy->>'spec_version';
    NEW.euid_site := policy->>'site';
    NEW.euid_registry_revision := policy->>'registry_revision';
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION set_generic_instance_lineage_euid()
RETURNS TRIGGER AS $$
DECLARE
    policy JSONB := tapdb_issuance_policy();
    roles JSONB := NULLIF(policy->'role_prefixes', 'null'::jsonb);
    prefix TEXT;
    dc TEXT;
    seq_val BIGINT;
    seq_name TEXT;
BEGIN
    NEW.domain_code := policy->>'domain_code';
    NEW.issuer_app_code := policy->>'issuer_app_code';
    IF policy->>'version' = '2'
       AND (NEW.euid IS NOT NULL OR NEW.euid_prefix IS NOT NULL OR NEW.euid_seq IS NOT NULL
            OR NEW.euid_spec_version IS NOT NULL OR NEW.euid_site IS NOT NULL
            OR NEW.euid_registry_revision IS NOT NULL) THEN
        RAISE EXCEPTION 'Meridian 2.0.0 issuance requires a server-allocated identity';
    END IF;

    IF NEW.euid IS NULL OR NEW.euid = '' THEN
        prefix := tapdb_policy_identity_prefix('generic_instance_lineage', policy);
        seq_name := pg_catalog.format(
            '%I.%I', TG_TABLE_SCHEMA, pg_catalog.lower(prefix) || '_instance_seq'
        );
        BEGIN
            seq_val := pg_catalog.nextval(seq_name::pg_catalog.regclass);
        EXCEPTION WHEN undefined_table OR undefined_object THEN
            RAISE EXCEPTION
                'Missing EUID sequence % for prefix %. Create and initialize it before inserting rows.',
                seq_name, prefix;
        END;
        IF policy->>'version' = '2' THEN
            NEW.euid := meridian_generate_base23(policy->>'site', prefix, seq_val);
        ELSE
            NEW.euid := meridian_generate_euid(prefix, seq_val, NEW.domain_code);
        END IF;
    ELSE
        -- Only historical field contracts support supplied identifiers.
        dc := meridian_euid_domain_code(NEW.euid);
        prefix := tapdb_validate_meridian_prefix(COALESCE(NEW.euid_prefix, meridian_euid_prefix(NEW.euid)));
        IF roles IS NOT NULL THEN
            IF prefix IS DISTINCT FROM tapdb_policy_identity_prefix('generic_instance_lineage', policy)
               OR (roles IS NOT NULL AND dc IS DISTINCT FROM NEW.domain_code) THEN
                RAISE EXCEPTION 'Provided EUID conflicts with the configured generic_instance_lineage allocation';
            END IF;
        ELSIF prefix IS DISTINCT FROM tapdb_profile_prefix(prefix, policy) THEN
            RAISE EXCEPTION 'Declared prefix % conflicts with explicit issuance prefix %', prefix, policy->>'prefix';
        END IF;
        seq_val := COALESCE(NEW.euid_seq, meridian_euid_seq_from_euid(NEW.euid));
        IF meridian_euid_matches(NEW.euid, prefix, seq_val, dc) IS NOT TRUE THEN
            RAISE EXCEPTION 'Provided EUID does not match provided/generated prefix+seq: %', NEW.euid;
        END IF;
    END IF;
    NEW.euid_prefix := prefix;
    NEW.euid_seq := seq_val;
    NEW.euid_spec_version := policy->>'spec_version';
    NEW.euid_site := policy->>'site';
    NEW.euid_registry_revision := policy->>'registry_revision';
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION set_audit_log_euid()
RETURNS TRIGGER AS $$
DECLARE
    policy JSONB := tapdb_issuance_policy();
    roles JSONB := NULLIF(policy->'role_prefixes', 'null'::jsonb);
    prefix TEXT;
    dc TEXT;
    seq_val BIGINT;
    seq_name TEXT;
BEGIN
    NEW.domain_code := policy->>'domain_code';
    NEW.issuer_app_code := policy->>'issuer_app_code';
    IF policy->>'version' = '2'
       AND (NEW.euid IS NOT NULL OR NEW.euid_prefix IS NOT NULL OR NEW.euid_seq IS NOT NULL
            OR NEW.euid_spec_version IS NOT NULL OR NEW.euid_site IS NOT NULL
            OR NEW.euid_registry_revision IS NOT NULL) THEN
        RAISE EXCEPTION 'Meridian 2.0.0 issuance requires a server-allocated identity';
    END IF;

    IF NEW.euid IS NULL OR NEW.euid = '' THEN
        prefix := tapdb_policy_identity_prefix('audit_log', policy);
        seq_name := pg_catalog.format(
            '%I.%I', TG_TABLE_SCHEMA, pg_catalog.lower(prefix) || '_instance_seq'
        );
        BEGIN
            seq_val := pg_catalog.nextval(seq_name::pg_catalog.regclass);
        EXCEPTION WHEN undefined_table OR undefined_object THEN
            RAISE EXCEPTION
                'Missing EUID sequence % for prefix %. Create and initialize it before inserting rows.',
                seq_name, prefix;
        END;
        IF policy->>'version' = '2' THEN
            NEW.euid := meridian_generate_base23(policy->>'site', prefix, seq_val);
        ELSE
            NEW.euid := meridian_generate_euid(prefix, seq_val, NEW.domain_code);
        END IF;
    ELSE
        -- Only historical field contracts support supplied identifiers.
        dc := meridian_euid_domain_code(NEW.euid);
        prefix := tapdb_validate_meridian_prefix(COALESCE(NEW.euid_prefix, meridian_euid_prefix(NEW.euid)));
        IF roles IS NOT NULL THEN
            IF prefix IS DISTINCT FROM tapdb_policy_identity_prefix('audit_log', policy)
               OR (roles IS NOT NULL AND dc IS DISTINCT FROM NEW.domain_code) THEN
                RAISE EXCEPTION 'Provided EUID conflicts with the configured audit_log allocation';
            END IF;
        ELSIF prefix IS DISTINCT FROM tapdb_profile_prefix(prefix, policy) THEN
            RAISE EXCEPTION 'Declared prefix % conflicts with explicit issuance prefix %', prefix, policy->>'prefix';
        END IF;
        seq_val := COALESCE(NEW.euid_seq, meridian_euid_seq_from_euid(NEW.euid));
        IF meridian_euid_matches(NEW.euid, prefix, seq_val, dc) IS NOT TRUE THEN
            RAISE EXCEPTION 'Provided EUID does not match provided/generated prefix+seq: %', NEW.euid;
        END IF;
    END IF;
    NEW.euid_prefix := prefix;
    NEW.euid_seq := seq_val;
    NEW.euid_spec_version := policy->>'spec_version';
    NEW.euid_site := policy->>'site';
    NEW.euid_registry_revision := policy->>'registry_revision';
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Keep each helper bound to the operator-owned schema, including calls from
-- the restricted audit writer, and qualify relation names explicitly above.
DO $tapdb_pin_allocator_search_path$
DECLARE
    scope_schema TEXT := pg_catalog.current_schema();
    function_name TEXT;
BEGIN
    FOREACH function_name IN ARRAY ARRAY[
        'meridian_generate_base23',
        'meridian_decode_base23',
        'tapdb_immutable_issuance',
        'tapdb_issuance_policy',
        'tapdb_profile_prefix',
        'tapdb_policy_identity_prefix',
        'tapdb_resolve_issuance_prefix',
        'tapdb_role_instance_prefix',
        'tapdb_require_instance_prefix',
        'tapdb_get_identity_prefix',
        'set_generic_template_euid',
        'set_generic_instance_euid',
        'set_generic_instance_lineage_euid',
        'set_audit_log_euid'
    ] LOOP
        EXECUTE pg_catalog.format(
            'ALTER FUNCTION %I.%I(%s) SET search_path TO %I, pg_catalog, pg_temp',
            scope_schema,
            function_name,
            CASE WHEN function_name = 'tapdb_role_instance_prefix'
                 THEN 'pg_catalog.text, pg_catalog.text, pg_catalog.text, pg_catalog.jsonb, pg_catalog.jsonb'
                 WHEN function_name = 'meridian_generate_base23'
                 THEN 'pg_catalog.text, pg_catalog.text, pg_catalog.int8'
                 WHEN function_name IN ('tapdb_profile_prefix', 'tapdb_policy_identity_prefix')
                 THEN 'pg_catalog.text, pg_catalog.jsonb'
                 WHEN function_name IN ('tapdb_get_identity_prefix', 'tapdb_resolve_issuance_prefix',
                                        'tapdb_require_instance_prefix', 'meridian_decode_base23')
                 THEN 'pg_catalog.text' ELSE '' END,
            scope_schema
        );
    END LOOP;
END;
$tapdb_pin_allocator_search_path$;
-- tapdb-managed-allocator-functions:end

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

-- Soft delete function (prevents actual deletion, sets is_deleted flag)
CREATE OR REPLACE FUNCTION soft_delete_row()
RETURNS TRIGGER AS $$
DECLARE
    app_username TEXT;
BEGIN
    -- Get current user for audit
    BEGIN
        app_username := current_setting('session.current_username', true);
    EXCEPTION WHEN OTHERS THEN
        app_username := current_user;
    END;

    -- Soft delete only the row in the triggering table (dynamic SQL)
    EXECUTE format('UPDATE %I SET is_deleted = TRUE WHERE uid = $1', TG_TABLE_NAME)
    USING OLD.uid;

    -- Record deletion in audit log with full record snapshot
    INSERT INTO audit_log (
        rel_table_name, rel_table_uid_fk, rel_table_euid_fk,
        tenant_id, domain_code, issuer_app_code,
        changed_by, operation_type, old_value
    ) VALUES (
        TG_TABLE_NAME, OLD.uid, OLD.euid,
        OLD.tenant_id, OLD.domain_code, OLD.issuer_app_code,
        app_username, 'DELETE', row_to_json(OLD)::TEXT
    );

    RETURN NULL;  -- Prevent actual deletion
END;
$$ LANGUAGE plpgsql;

-- Record UPDATE operations in audit log
CREATE OR REPLACE FUNCTION record_update()
RETURNS TRIGGER AS $$
DECLARE
    r RECORD;
    column_name TEXT;
    old_value TEXT;
    new_value TEXT;
    app_username TEXT;
BEGIN
    BEGIN
        app_username := current_setting('session.current_username', true);
    EXCEPTION WHEN OTHERS THEN
        app_username := current_user;
    END;

    FOR r IN SELECT * FROM json_each_text(row_to_json(NEW)) LOOP
        column_name := r.key;
        new_value := r.value;
        EXECUTE format('SELECT ($1).%I', column_name) USING OLD INTO old_value;

        IF old_value IS DISTINCT FROM new_value THEN
            INSERT INTO audit_log (rel_table_name, column_name, old_value, new_value,
                                   changed_by, rel_table_uid_fk, rel_table_euid_fk,
                                   tenant_id, domain_code, issuer_app_code,
                                   operation_type)
            VALUES (TG_TABLE_NAME, column_name, old_value, new_value,
                    app_username, NEW.uid, NEW.euid,
                    NEW.tenant_id, NEW.domain_code, NEW.issuer_app_code,
                    TG_OP);
        END IF;
    END LOOP;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Record INSERT operations in audit log
CREATE OR REPLACE FUNCTION record_insert()
RETURNS TRIGGER AS $$
DECLARE
    app_username TEXT;
BEGIN
    BEGIN
        app_username := current_setting('session.current_username', true);
    EXCEPTION WHEN OTHERS THEN
        app_username := current_user;
    END;

    INSERT INTO audit_log (rel_table_name, rel_table_uid_fk, rel_table_euid_fk,
                           tenant_id, domain_code, issuer_app_code,
                           changed_by, operation_type)
    VALUES (TG_TABLE_NAME, NEW.uid, NEW.euid,
            NEW.tenant_id, NEW.domain_code, NEW.issuer_app_code,
            app_username, 'INSERT');

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Auto-update modified_dt timestamp
CREATE OR REPLACE FUNCTION update_modified_dt()
RETURNS TRIGGER AS $$
BEGIN
    NEW.modified_dt = CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

--------------------------------------------------------------------------------
-- TRIGGERS
--------------------------------------------------------------------------------

-- EUID trigger for generic_template (Meridian-conformant)
DROP TRIGGER IF EXISTS trigger_set_generic_template_euid ON generic_template;
CREATE TRIGGER trigger_set_generic_template_euid
    BEFORE INSERT ON generic_template
    FOR EACH ROW EXECUTE FUNCTION set_generic_template_euid();

-- EUID trigger for generic_instance (Meridian-conformant)
DROP TRIGGER IF EXISTS trigger_set_generic_instance_euid ON generic_instance;
CREATE TRIGGER trigger_set_generic_instance_euid
    BEFORE INSERT ON generic_instance
    FOR EACH ROW EXECUTE FUNCTION set_generic_instance_euid();

-- EUID trigger for generic_instance_lineage (Meridian-conformant)
DROP TRIGGER IF EXISTS trigger_set_generic_instance_lineage_euid ON generic_instance_lineage;
CREATE TRIGGER trigger_set_generic_instance_lineage_euid
    BEFORE INSERT ON generic_instance_lineage
    FOR EACH ROW EXECUTE FUNCTION set_generic_instance_lineage_euid();

-- EUID trigger for audit_log (config-driven)
DROP TRIGGER IF EXISTS trigger_set_audit_log_euid ON audit_log;
CREATE TRIGGER trigger_set_audit_log_euid
    BEFORE INSERT ON audit_log
    FOR EACH ROW EXECUTE FUNCTION set_audit_log_euid();

-- Soft delete triggers (BEFORE DELETE)
DROP TRIGGER IF EXISTS soft_delete_generic_template ON generic_template;
CREATE TRIGGER soft_delete_generic_template
    BEFORE DELETE ON generic_template
    FOR EACH ROW EXECUTE FUNCTION soft_delete_row();

DROP TRIGGER IF EXISTS soft_delete_generic_instance ON generic_instance;
CREATE TRIGGER soft_delete_generic_instance
    BEFORE DELETE ON generic_instance
    FOR EACH ROW EXECUTE FUNCTION soft_delete_row();

DROP TRIGGER IF EXISTS soft_delete_generic_instance_lineage ON generic_instance_lineage;
CREATE TRIGGER soft_delete_generic_instance_lineage
    BEFORE DELETE ON generic_instance_lineage
    FOR EACH ROW EXECUTE FUNCTION soft_delete_row();

-- Audit triggers (AFTER INSERT)
DROP TRIGGER IF EXISTS audit_insert_generic_template ON generic_template;
CREATE TRIGGER audit_insert_generic_template
    AFTER INSERT ON generic_template
    FOR EACH ROW EXECUTE FUNCTION record_insert();

DROP TRIGGER IF EXISTS audit_insert_generic_instance ON generic_instance;
CREATE TRIGGER audit_insert_generic_instance
    AFTER INSERT ON generic_instance
    FOR EACH ROW EXECUTE FUNCTION record_insert();

DROP TRIGGER IF EXISTS audit_insert_generic_instance_lineage ON generic_instance_lineage;
CREATE TRIGGER audit_insert_generic_instance_lineage
    AFTER INSERT ON generic_instance_lineage
    FOR EACH ROW EXECUTE FUNCTION record_insert();

-- Audit triggers (AFTER UPDATE)
DROP TRIGGER IF EXISTS audit_update_generic_template ON generic_template;
CREATE TRIGGER audit_update_generic_template
    AFTER UPDATE ON generic_template
    FOR EACH ROW EXECUTE FUNCTION record_update();

DROP TRIGGER IF EXISTS audit_update_generic_instance ON generic_instance;
CREATE TRIGGER audit_update_generic_instance
    AFTER UPDATE ON generic_instance
    FOR EACH ROW EXECUTE FUNCTION record_update();

DROP TRIGGER IF EXISTS audit_update_generic_instance_lineage ON generic_instance_lineage;
CREATE TRIGGER audit_update_generic_instance_lineage
    AFTER UPDATE ON generic_instance_lineage
    FOR EACH ROW EXECUTE FUNCTION record_update();

-- Modified timestamp triggers (BEFORE UPDATE)
DROP TRIGGER IF EXISTS update_modified_dt_generic_template ON generic_template;
CREATE TRIGGER update_modified_dt_generic_template
    BEFORE UPDATE ON generic_template
    FOR EACH ROW EXECUTE FUNCTION update_modified_dt();

DROP TRIGGER IF EXISTS update_modified_dt_generic_instance ON generic_instance;
CREATE TRIGGER update_modified_dt_generic_instance
    BEFORE UPDATE ON generic_instance
    FOR EACH ROW EXECUTE FUNCTION update_modified_dt();

DROP TRIGGER IF EXISTS update_modified_dt_generic_instance_lineage ON generic_instance_lineage;
CREATE TRIGGER update_modified_dt_generic_instance_lineage
    BEFORE UPDATE ON generic_instance_lineage
    FOR EACH ROW EXECUTE FUNCTION update_modified_dt();

--------------------------------------------------------------------------------
-- END OF SCHEMA
--------------------------------------------------------------------------------

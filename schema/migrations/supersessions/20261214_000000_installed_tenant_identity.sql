-- Replaces 20260902_010000 only for an installed, untracked native-history schema.
-- The later 20260904_061819 migration still installs its lineage policy.
-- tapdb-allow-schema: generic_template
-- tapdb-allow-schema: generic_instance

ALTER TABLE generic_instance
    ADD COLUMN IF NOT EXISTS identity_key VARCHAR(512);

ALTER TABLE generic_instance
    DROP CONSTRAINT IF EXISTS ck_generic_instance_identity_key_format;
ALTER TABLE generic_instance
    ADD CONSTRAINT ck_generic_instance_identity_key_format
    CHECK (
        identity_key IS NULL OR (
            identity_key ~ '^[a-z][a-z0-9._/-]*:[^[:cntrl:]]+$'
            AND char_length(identity_key) <= 512
        )
    ) NOT VALID;
ALTER TABLE generic_instance
    VALIDATE CONSTRAINT ck_generic_instance_identity_key_format;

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

ALTER TABLE generic_template DROP CONSTRAINT IF EXISTS unique_template_code;
ALTER TABLE generic_template ADD CONSTRAINT unique_template_code
    UNIQUE (
        domain_code, issuer_app_code, category, type, subtype, version
    );

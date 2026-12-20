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

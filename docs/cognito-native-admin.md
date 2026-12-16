# Native Cognito Admin authentication

The TapDB 19.0.2 GUI requires `daylily-auth-cognito[web,cli]>=4.1.0` and `cli-core-yo==3.0.3`.
Review the [upstream 4.0.0 migration guide](https://github.com/Daylily-Informatics/daylily-auth-cognito/blob/4.1.0/MIGRATING_TO_4_0_0.md)
when upgrading a standalone GUI. **Require a fresh sign-in.** Previous
TapDB session cookies and unfinished logins carry no authority in this version.

```mermaid
flowchart LR
  Operator[Operator with attribution] --> CLI[TapDB Cognito CLI]
  CLI --> Daycog[Daycog and private flat config]
  Daycog --> Pool[Selected pool and app client]
  CLI --> Actor[Local TapDB actor]
  Password[PasswordFlow] --> Pool
  Google[Google federation through Cognito] --> Pool
  Pool --> Pair[Verify ID and access token pair]
  Pair --> Email[Verified email]
  Email --> Actor
  Actor --> Cookie[Target-scoped signed session]
  Cookie --> Active{Live actor active?}
  Active -->|Yes| Grants[Current local role and grants]
  Active -->|No| Denied[Access denied]
```

## Configure one target

Set `target.cognito_auth_config_path` using
`tapdb db-config update --cognito-auth-config-path` with an absolute path.
TapDB passes that exact flat file to `daycog --config`. Keep the file private,
including any Google client credentials. The CLI does not infer a home
directory config or translate old context stores.

| Setting | Required value |
| --- | --- |
| `target.cognito_user_pool_id`, `target.cognito_region` | Selected pool and matching region |
| `target.cognito_client_name`, `target.cognito_app_client_id` | The exact name `tapdb` and registered app client ID |
| `target.aws_profile` | Explicit AWS profile for the native Cognito admin client used by password operations |
| `target.cognito_app_client_secret` | Actual client secret for a confidential app. Supply separately. Binding never imports or overwrites it. |
| `target.cognito_domain`, `target.cognito_callback_url` | For Google federation, use the bare Cognito hostname and a fixed registered HTTPS callback ending in `/auth/callback`. Password login needs neither field. |
| `admin.session.secret` | Dedicated service and environment signing key with at least 32 random bytes. Keep it private. |
| `admin.auth.mode` | Select `tapdb` for standalone authentication. Host-session integrations retain their own authentication contract. |

Configure the app client for `ALLOW_ADMIN_USER_PASSWORD_AUTH`, readable
`email` and `email_verified`, and any additional attributes the deployment
requires. A verified address is required for login. For hosted Google
federation, enable Google on the selected pool and client, use the code flow
with `openid email profile`, and map the verified email attributes.

## Prepare an existing pool

Run the following command groups against the selected TapDB config. Pass
actual operator-approved values for the named options.

1. Use `cognito add-app` with `--pool-name`, `--app-name tapdb`, `--profile`,
   `--region`, `--callback-url`, `--logout-url`, and `--read-attributes`.
   Supply the readable attributes as a comma-separated list. For a confidential
   client, supply `--secret-file` pointing to a new absolute file under a
   private directory. This operation creates one app client and rejects a
   duplicate. It leaves the pool's existing clients and domain in place.
2. Use `cognito config create` with `--pool-id`, `--client-name tapdb`,
   `--profile` and `--region` to import the selected pool and client through
   `daycog auth-config create`. Use `cognito config update` to refresh an
   existing selected file.
3. Use `cognito bind` with `--pool-id` and `--client-id`. Both must match
   the selected native auth config.
4. To enroll an operator, supply root `--attribution` and use
   `cognito add-user EMAIL` with the intended `--role`, optional `--name`,
   and `--password-file` for a new private file. Select `--email-verified`
   only for an independently verified address. With `--email-unverified`,
   complete verification through the pool before signing in. Daycog writes
   a generated temporary password, suppresses the invitation, and creates
   the identity. Deliver that credential privately. Native actor enrollment
   follows the Cognito operation. If enrollment fails, resolve the actor
   without recreating the remote user. A file alone does not establish
   successful enrollment.
5. Launch the native Admin over HTTPS with the runtime database target and
   its selected certificate and key. Keep operator database credentials out
   of the application.

The separate `cognito setup` and `setup-with-google` flows provision pools.
They have broader effects than the existing-pool procedure.

## Login and authorization

- Native password login uses `PasswordFlow`. Google federation uses the
  upstream browser login with a fixed callback, PKCE, state and nonce.
  Both flows supply `VerifiedLogin` evidence with matching issuer, client
  and subject across ID and access tokens. TapDB requires the ID token’s
  `email_verified` claim to be true. For password login, the address must
  also match the submitted account.
- The verified email resolves a local actor. First login can provision
  an ordinary user under verified issuer and subject attribution. Existing
  roles remain unchanged. Provider claims never grant an administrator
  role or authorize a tenant. Preserve the selected database's runtime
  principal, UUID tenant scope and issuance policy independently.
- Public signup follows the pool's self-registration and confirmation
  policy. Where confirmation is required, enter the provider code and
  sign in separately. The form cannot grant email verification. Supplying
  a display name requires permission to write the `name` attribute. Leave
  the field blank on an email-only app client.
- A temporary password can result in `NEW_PASSWORD_REQUIRED`. The browser
  receives an opaque handle. No authenticated session exists until the
  challenge completes and the paired tokens are verified. Unsupported
  challenges require a new login. A signed-in password change uses the
  supplied current password for fresh authentication. The access-only
  credential handler consumes its grant during that request. It requires
  no refresh token. Access and refresh tokens never enter the browser
  session. Independent local actor restrictions remain authoritative.
- The standard standalone server uses one worker. Each app keeps pending
  OAuth transactions and password challenges in memory for at most five
  minutes of validity. Completion consumes an attempt once. Expired entries
  are removed on subsequent access. A restart or a callback delivered to
  another worker requires a fresh sign-in. This store does not support
  distributed login attempts across replicas.
- The HTTPS-only `__Host-tapdb-native-v4` cookie is signed, readable and
  bounded to 24 hours. It carries a scoped local subject and timing data.
  Each request resolves the live local actor. Disabling the actor blocks
  access, and changes to its role apply on the next request. Logout clears
  the current browser. Copies can remain valid until expiry, and upstream
  revocation alone does not revoke a local signed cookie. To retire all
  sessions, rotate the signing key on every serving instance.

## Launch contract

The supported image entrypoint reads explicit `TAPDB_CONFIG_PATH`,
`TAPDB_ADMIN_HOST`, `TAPDB_ADMIN_PORT`, `TAPDB_ADMIN_TLS_MODE=https`,
`TAPDB_ADMIN_TLS_CERTFILE` and `TAPDB_ADMIN_TLS_KEYFILE`. Its configured port must
match `target.ui_port`. Bind the config to its recorded absolute path. Keep the
same runtime principal, tenant scope, issuance profile and attribution policy.
An existing selected AWS profile can be provided with its actual
`AWS_CONFIG_FILE` and `AWS_PROFILE`. The auth wrapper does not infer another
profile or repair credentials.

The source repair does not establish a successful live login. Native account
creation, actual GUI authentication and the requested GUI/API product operations
remain separate execution results.

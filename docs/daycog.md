# TapDB Cognito CLI

Install `daylily-tapdb[cli]` for Cognito administration without a web server.
The `gui` extra includes the same commands. See
[Native Cognito Admin authentication](cognito-native-admin.md) for browser
login and session configuration.

Use `tapdb --config "$TAPDB_CONFIG" cognito` with an explicit TapDB target.
`target.cognito_auth_config_path` selects a separate, absolute path to a flat
Daycog YAML file. TapDB runs Daycog 4.1.0 or later from the same Python installation
and passes that path as Daycog's root `--config`. If your application also
pins CLI Core directly, select `cli-core-yo==3.0.3` to match the CLI extra.

The TapDB Cognito commands produce text. CLI Core rejects global `--json`
and `--dry-run` before invoking Daycog. A native failure returns its nonzero
status without printing the child process's diagnostics or arguments. For
machine-readable inspection of the selected flat file, use the native
`daycog --config "$DAYCOG_CONFIG" --json auth-config print` command with
`DAYCOG_CONFIG` set to the same absolute path.

## Select an operation

| Task | Command and required inputs |
| --- | --- |
| Provision or reuse a pool and app | `setup --pool-name NAME --profile PROFILE --region REGION --callback-url URL` plus either `--domain-prefix PREFIX` or `--no-attach-domain`. TapDB selects client name `tapdb` and enables reuse by default. |
| Provision and configure Google | `setup-with-google` takes the setup inputs plus `--google-client-json PATH --attribute-map MAP`. Use `--google-scopes` for Google authorization scopes. |
| Create one app on an existing pool | `add-app --pool-name NAME --app-name tapdb --callback-url URL`. Before the selected file exists, supply both `--profile` and `--region`. |
| Import or refresh a pool and client | `config create` or `config update` requires `--profile`, `--region`, one of `--pool-name` or `--pool-id`, and one of `--client-name` or `--client-id`. |
| Bind the imported selection | `bind --pool-id ID --client-id ID` copies the selected file's identities and login URLs to the TapDB target. Both setup commands perform this binding on success. |
| Inspect the local selection | `config print` shows Daycog's public fields. `status` checks the local binding and URI settings. Neither contacts Cognito. |
| Manage an existing client | `edit-app`, `remove-app` and `add-google-idp` require `--pool-name` and exactly one of `--app-name` or `--client-id`. Google also requires the JSON and mapping inputs and uses `--scopes`. Removal retains the native confirmation prompt unless `--force` is supplied. |

For pool and client management, select the AWS profile and region with flags
or with `AWS_PROFILE` and `COGNITO_REGION` in the selected file. The bound
`add-user` and `fix-auth-flows` operations use the profile in that file.
For `add-app` and `edit-app`, use `--read-attributes` and
`--explicit-auth-flows` for comma-separated permissions and flows.
`--set-default` prints Daycog's reminder to update the file. Refresh the file
and run `bind` to select a different client.

## Credential inputs and outputs

- Supply the complete registered HTTPS callback and optional `--logout-url`.
  Loopback URLs must use `target.ui_port`. Setup no longer accepts `--port`
  or `--callback-path`.
- Use an absolute path to a private Google **web** client JSON file and
  comma-separated Cognito-to-Google claim pairs such as `email=email`.
  TapDB accepts credentials through the file only. Protect the selected
  Daycog YAML as well. Native Google setup stores the Google secret there.
- To create a confidential client, pass `--secret-file` to either setup
  command or `add-app`. This replaces `--generate-secret`. A reused client
  cannot issue a new secret. Configure `target.cognito_app_client_secret`
  separately for the runtime. Binding leaves that setting unchanged.
- Daycog creates both `--secret-file` and `--password-file` outputs exclusively
  with owner-only permissions. Use a new absolute path for each. A file can
  remain after a failed operation. Use the command status to determine success.

## Create a user and a TapDB actor

Supply the authenticated operator's v1 attribution envelope before the
`cognito` command. Select `--email-verified` or `--email-unverified`
explicitly. The following example creates an unverified ordinary user.

```sh
tapdb --config "$TAPDB_CONFIG" --attribution "$OPERATOR_JSON" \
  cognito add-user "$EMAIL" --role user --email-unverified \
  --password-file "$NEW_PASSWORD_FILE"
```

Daycog generates a temporary password and suppresses the email invitation.
The operator delivers the password privately. TapDB no longer accepts
`--password` or `--no-verify`. After Cognito succeeds, TapDB provisions the
actor under the operator's attribution. If this local step fails, reconcile
the actor for the existing account. Repeating user creation is unsafe.

See the [Daycog operator guide](https://github.com/Daylily-Informatics/daylily-auth-cognito/blob/4.1.0/docs/operators.md)
for the native command contracts. The [4.0.0 migration guide](https://github.com/Daylily-Informatics/daylily-auth-cognito/blob/4.1.0/MIGRATING_TO_4_0_0.md)
covers the separate login and session API changes.

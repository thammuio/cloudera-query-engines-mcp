# Kerberized cluster with a service keytab

Run the server as a Cloudera AI Workbench Application against Hive and Impala on a Kerberized
cluster. The server logs in with one service keytab and runs each query as the caller (doAs).

```
agent -- Authorization: Bearer <knox-jwt> --> MCP server
                                               1. verify the JWT against Knox's keys  -> user "alice"
                                               2. log in to the engine with the service keytab
                                               3. run the query with doAs=alice
                                              --> Hive / Impala (Ranger checks alice)
```

If Hive and Impala are reachable through the Knox gateway, use that instead
([README](../README.md#data-hub-or-base-through-the-knox-gateway)). It needs no keytab and no
cluster changes.

## Cluster settings

`<user>` is the short name of the keytab's principal (`hive` for `hive@REALM`).

Hive, in core-site (Cloudera Manager > HDFS > Configuration > Cluster-wide Advanced Configuration
Snippet for core-site.xml), then restart stale services:

```
hadoop.proxyuser.<user>.hosts=*
hadoop.proxyuser.<user>.groups=*
```

Impala (Cloudera Manager > Impala > Configuration > Proxy User Configuration), then restart Impala.
Keep the existing entries:

```
authorized_proxy_user_config=hue=*;knox=*;<user>=*
```

| Keytab user | Hive setting | Impala setting |
|---|---|---|
| `hive` | Already set by default | Required |
| Dedicated user, e.g. `mcp` | Required | Required |

- Restrict `*` to the server's host (Hive) or a user list (Impala) where possible.
- A dedicated user is preferable. `hive` is the engine's superuser.
- End users need only their normal Ranger policies. The keytab user needs no data policies.
- Knox must have token generation enabled.

## Keytab handling

- Use a separate Workbench project with no collaborators. Project members can read its files.
- Upload the keytab, `krb5.conf` and the CA certificate to `keytabs/` (Files > Upload), then in a
  Session: `chmod 700 keytabs && chmod 600 keytabs/*`.
- Do not commit them. `.gitignore` excludes `*.keytab`, `krb5.conf` and `*.pem`.
- Do not put keytab contents in environment variables.
- Rotation: upload the new file under the same name and restart the Application.

## Setup

1. Create the project from this repository and upload the files above.
2. In `requirements.txt`, uncomment `kerberos`. The runtime image needs a C compiler and the
   Kerberos headers.
3. Create an Application:
   - Script: `app/server.py`
   - Enable Unauthenticated Access: on
   - Environment variables (set only the engines you have):

     ```
     AUTH=kerberos
     IMPERSONATE=true
     KNOX_JWKS_URL=https://<knox-host>:8443/gateway/homepage/knoxtoken/api/v1/jwks.json

     KERBEROS_PRINCIPAL=hive@EXAMPLE.COM
     KERBEROS_KEYTAB=/home/cdsw/keytabs/hive.keytab
     KRB5_CONFIG=/home/cdsw/keytabs/krb5.conf
     CA_CERT=/home/cdsw/keytabs/cluster-ca.pem

     HIVE_HOST=<hiveserver2-host>
     HIVE_PORT=10001
     HIVE_HTTP_PATH=cliservice

     IMPALA_HOST=<impala-host>
     IMPALA_PORT=28000
     IMPALA_HTTP_PATH=cliservice
     ```

4. Users generate a Knox JWT (Knox home page > Token Generation) and connect:

   ```bash
   claude mcp add --transport http cloudera https://<app>.<workbench-domain>/mcp \
     --header "Authorization: Bearer <knox-jwt>"
   ```

Notes:

- The engines must use the HTTP transport (Hive 10001, Impala 28000).
- Set `HIVE_KRB_HOST` / `IMPALA_KRB_HOST` if the engine's service principal names a different
  host than the one you connect to.
- The user name in the JWT must be a plain name known to Ranger (`alice`, not `alice@REALM`).
- Without `IMPERSONATE`, all callers share the keytab's identity and the server refuses to
  start over HTTP unless `SHARED_IDENTITY=true`.

## Errors

| Error | Cause |
|---|---|
| `Knox token rejected: Signature has expired` | Token expired |
| `Knox token rejected: Unable to find a signing key` | Token issued by a different Knox |
| `does not allow <user>@REALM to run queries as 'alice'` | Missing [cluster setting](#cluster-settings) for that engine |
| `Permission denied: user [alice] does not have [SELECT] privilege` | No Ranger policy for the user |
| `kinit failed for <principal>` | Wrong `KRB5_CONFIG`, or keytab does not match the principal |

# Kerberos: shared server on Workbench

For Hive and Impala on a Kerberized Data Hub or Base cluster that has no Knox. The server runs
as a Cloudera AI Workbench Application and logs in with one service keytab. All callers query as
that service user.

If the cluster has Knox, use `AUTH=knox` instead ([README](../README.md#data-hub-or-base-with-knox)).
For per-user access without Knox, each user runs the server locally with their own keytab
([README](../README.md#local-server-kerberos-your-own-keytab)).

## Service user

- Create a dedicated Kerberos principal for the server, for example `mcp@REALM`, and export its keytab.
- Give it read-only Ranger policies on the databases agents may query. Every caller gets exactly
  this access.
- Do not use an engine's own principal (`hive`, `impala`). Those are superusers.
- No proxy-user or impersonation settings are needed on the cluster.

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
   - Environment variables (set only the engines you have):

     ```
     AUTH=kerberos
     SHARED_IDENTITY=true

     KERBEROS_PRINCIPAL=mcp@EXAMPLE.COM
     KERBEROS_KEYTAB=/home/cdsw/keytabs/mcp.keytab
     KRB5_CONFIG=/home/cdsw/keytabs/krb5.conf
     CA_CERT=/home/cdsw/keytabs/cluster-ca.pem

     HIVE_HOST=<hiveserver2-host>
     HIVE_PORT=10001
     HIVE_HTTP_PATH=cliservice

     IMPALA_HOST=<impala-host>
     ```

4. Connect an agent:

   ```bash
   claude mcp add --transport http cloudera-query-engines-mcp https://<app>.<workbench-domain>/mcp
   ```

Notes:

- `SHARED_IDENTITY=true` is required. It confirms that all callers share the service user.
- With Enable Unauthenticated Access on, anyone who can reach the URL can query as the service
  user. Turn it on only if the URL is reachable from a trusted network alone.
- Omit `HIVE_PORT` and `HIVE_HTTP_PATH` if HiveServer2 uses the binary transport (port 10000).
  For Impala over HTTP set `IMPALA_PORT=28000` and `IMPALA_HTTP_PATH=cliservice`.
- Set `HIVE_KRB_HOST` / `IMPALA_KRB_HOST` if the engine's service principal names a different
  host than the one you connect to.
- The audit log records the service user, not the individual caller.

## Errors

| Error | Cause |
|---|---|
| `With AUTH=kerberos over HTTP, every caller queries as ...` | `SHARED_IDENTITY=true` is not set |
| `kinit failed for <principal>` | Wrong `KRB5_CONFIG`, or keytab does not match the principal |
| `Keytab file not found` | Wrong `KERBEROS_KEYTAB` path |
| `Permission denied: user [mcp] does not have [SELECT] privilege` | No Ranger policy for the service user |

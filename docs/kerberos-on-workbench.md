# Kerberos clusters: hosting the server on Cloudera AI Workbench

For Hive and Impala on a Kerberized cluster (Base or Data Hub). Workbench is only the host:
the Application has an open URL, exactly like the Knox deployment in the README.

## How it works

```
agent --(Authorization: Bearer <user's Knox token>)--> MCP server on Workbench
                                                        | 1. checks the token with Knox's public keys -> "alice"
                                                        | 2. logs in to Hive / Impala with its one service keytab
                                                        | 3. runs the query as alice (doAs)
                                                        v
                                                   Hive / Impala  (Ranger applies alice's policies)
```

- The **server** holds **one** service keytab (a file in the Workbench project) and logs in to
  every engine with it.
- Each **user** proves who they are with their own Knox token, the same way as on CDW. Nothing
  else identifies a caller: a request without a valid token gets nothing.
- The engine runs the query **as that user**, so Ranger policies and audit show the real person.

A keytab on the user's laptop is for the other setup, a server running on the laptop itself
(see "Kerberos: a local server on your machine" in the README). A keytab cannot travel in a
request header to a shared server, which is why the shared server asks for a Knox token.

## Cluster settings for the keytab user

One server has one Kerberos identity: the user in its keytab. That user must be allowed to
impersonate on **every** engine the server fronts. Hive and Impala each have their own setting.
Below, `<user>` is the short name of the keytab's principal (`hive` for `hive@REALM`,
`mcp` for `mcp@REALM`).

**Hive** (Hadoop proxy user, in core-site)

```
hadoop.proxyuser.<user>.hosts=*
hadoop.proxyuser.<user>.groups=*
```

In Cloudera Manager: HDFS -> Configuration -> *Cluster-wide Advanced Configuration Snippet
(Safety Valve) for core-site.xml*, then restart the stale services (HiveServer2 reads it).
The engines' own users (`hive`, `impala`, `hue`, `knox`) usually have these already, so for
`hive` there is normally nothing to do.

**Impala** (its own list, separate from Hive's)

```
authorized_proxy_user_config=hue=*;knox=*;<user>=*
```

In Cloudera Manager: Impala -> Configuration -> *Proxy User Configuration*. Keep the entries
that are already there and add `<user>=*`, then restart Impala. By default only `hue` and `knox`
are listed, so this is needed even when `<user>` is `hive`.

To be stricter, replace `*` with what the server actually needs: the server's host in
`hadoop.proxyuser.<user>.hosts`, and a list of users (`<user>=alice,bob`) in the Impala setting.

**Which user to pick**

| Keytab user | What to set | Notes |
|---|---|---|
| `hive` | Impala only | Simplest on an existing cluster. It is Hive's superuser, so guard the keytab file accordingly. |
| A dedicated user, e.g. `mcp` | Hive and Impala | Best for production: it can impersonate and nothing else, and revoking it affects only this server. |

**The end users** need nothing special: a Ranger policy for whatever they should read, exactly
as if they queried directly. The keytab user itself needs no data policies.

**Knox** must have token generation enabled, so users can create a token (Knox home page ->
Token Generation) and the server can fetch Knox's signing keys.

**Checking it:** until the settings are in place the server reports
`... does not allow <user>@REALM to run queries as 'alice'`. On Hive the engine's own wording is
`Failed to validate proxy privilege of <user> for alice`; on Impala,
`User '<user>@REALM' is not authorized to delegate to 'alice'`.

## Keeping the keytab on Workbench

1. Use a **separate project** just for this server, owned by one admin, with **no collaborators**.
   Anyone with access to a project can read its files and run code in it.
2. Upload the keytab, the cluster's `krb5.conf` and CA certificate into a `keytabs/` folder in
   the project (Files -> Upload), then in a Session: `chmod 700 keytabs && chmod 600 keytabs/*`.
3. **Never commit them.** `*.keytab`, `krb5.conf` and `*.pem` are in this repo's `.gitignore`;
   keep it that way.
4. Reference them by path in the Application's environment variables (below). Do not paste
   the keytab's contents into an environment variable.
5. **Rotation:** when a key is rotated, upload the new file under the same name and restart the
   Application.

## Setup

1. Create the project from this Git repo and upload the files as described above.
2. In `requirements.txt`, uncomment the `kerberos` line (it needs a C compiler and the Kerberos
   headers in the runtime image).
3. Set the Application's environment variables. Hive and Impala must use the HTTP transport,
   because that is how the caller's name is passed on:

   ```
   AUTH=kerberos
   IMPERSONATE=true
   KNOX_JWKS_URL=https://<knox-host>:8443/gateway/homepage/knoxtoken/api/v1/jwks.json

   KERBEROS_PRINCIPAL=mcp@EXAMPLE.COM
   KERBEROS_KEYTAB=/home/cdsw/keytabs/mcp.keytab
   KRB5_CONFIG=/home/cdsw/keytabs/krb5.conf
   CA_CERT=/home/cdsw/keytabs/cluster-ca.pem

   HIVE_HOST=<hiveserver2-host>
   HIVE_PORT=10001
   HIVE_HTTP_PATH=cliservice

   IMPALA_HOST=<impala-host>
   IMPALA_PORT=28000
   IMPALA_HTTP_PATH=cliservice
   ```

   - Set only the engines you have.
   - If an engine's Kerberos principal names a different host than the one you connect to (a
     load balancer, or one principal shared by several servers), set `HIVE_KRB_HOST` /
     `IMPALA_KRB_HOST` to the host in the principal.
   - The user name in the Knox token must be a plain name (`alice`, not `alice@REALM`) and must
     be the name Ranger knows.
4. Applications -> New Application -> Script: `app/server.py`, with **Enable Unauthenticated
   Access** ticked.
5. Each user generates a Knox token and adds the server to their agent:

   ```bash
   claude mcp add --transport http cloudera https://<app-subdomain>.<workbench-domain>/mcp \
     --header "Authorization: Bearer <knox-jwt-token>"
   ```

## Without impersonation

Leaving `IMPERSONATE` off means every caller queries as the identity in the keytab. On an open
URL that hands the keytab's access to anyone who can reach it, so the server refuses to start
over HTTP unless you set `SHARED_IDENTITY=true` to say that is intended. Only do that with a
low-privilege, read-only identity and your own access control in front of the server.

## Simpler alternative: the Knox gateway

If Hive and Impala are reachable through Knox on the cluster, the server needs no keytab at
all: set `AUTH=knox` and `KNOX_HOST`, and Knox does the impersonation itself. Users connect the
same way, with the same token. On a 7.1.9 Base test cluster this worked for both Hive and Impala
without any cluster change, whereas impersonation with a keytab needs Impala to be reconfigured.
Prefer it unless the engines must be reached directly. See the README.

## Messages you may see

| Message | Meaning |
|---|---|
| `Knox token rejected: Signature has expired` | The user's token expired; generate a new one. |
| `... does not allow hive@REALM to run queries as 'alice'` | The engine does not let the server's identity impersonate; see "What the cluster must allow". |
| `Permission denied: user [alice] does not have [SELECT] privilege` | Impersonation worked; Ranger has no policy for that user. |
| `kinit failed for <principal>: ...` | Usually `KRB5_CONFIG` is missing or does not describe the realm, or the keytab does not match the principal. |

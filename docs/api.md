# External API surface

What this deployment exposes to the outside world, and how a remote administration
service should talk to it.

> **Status:** implemented and verified against a running stack. The cloudflared hop is
> configured but not exercised end-to-end. Automated coverage is the five suites listed
> under [Tests](../README.md#tests) in the README, which is a narrower set than this
> document describes; claims outside it, including the endpoint tables and the config
> caveat below, were measured by hand on the dates given.

## Overview

Three HTTP surfaces sit behind a single hostname, plus one raw TCP port that is not part
of the API.

| Surface | Path | Purpose | Auth |
| --- | --- | --- | --- |
| WebDAV | `https://mc-admin.illiniredstone.org/files` | Read/write server data files | HTTP Basic |
| LuckPerms REST | `https://mc-admin.illiniredstone.org/luckperms` | Players, groups, permissions | Bearer token |
| Ops | `https://mc-admin.illiniredstone.org/ops` | Service list, live logs, console commands | Bearer token (`OPS_TOKEN`) |
| Minecraft | `mc.illiniredstone.org:25565` | Game traffic | Minecraft protocol |

Anything else — MariaDB, the Velocity admin surface, the internal Caddy and WebDAV ports
— is **not reachable from outside**. There is no published port for them and no tunnel
route. A remote administration service must work entirely through the three HTTP
surfaces above. All three also require the Cloudflare Access service token -- see
[Cloudflare Access](#cloudflare-access).

### Transport

All three surfaces are reached through a Cloudflare tunnel terminating at an internal
Caddy instance. Consequences worth designing around:

- **TLS is terminated by Cloudflare.** Clients always use `https://`.
- **Cloudflare's request timeouts and body-size limits apply.** Large world uploads over
  WebDAV should be chunked rather than sent as one enormous `PUT`.
- **There is no separate staging hostname.** Treat writes as production.
- **Every request needs the Cloudflare Access service token.** See
  [Cloudflare Access](#cloudflare-access) below.

### Cloudflare Access

The whole `mc-admin.illiniredstone.org` hostname sits behind a Cloudflare Access
application that admits **only** clients presenting the admin panel's Access service
token. It is a layer in front of the per-surface credentials, not a replacement for them:
a request that gets past Access still needs the WebDAV, LuckPerms or `/ops` secret.

Send both headers on **every** request, to every surface:

```http
CF-Access-Client-Id: <client id>
CF-Access-Client-Secret: <client secret>
```

A request without a valid token never reaches the origin. Cloudflare answers it itself,
with a redirect to the Access login page. An HTTP client that follows redirects will
therefore see a login page with status 200 rather than an error. Do not follow redirects
from mc-admin: treat any 3xx as "the token is missing, wrong or expired" (or, for an
unrouted path, Caddy's catch-all redirect).

There is no origin-side check of Access's `Cf-Access-Jwt-Assertion` header. The tunnel is
the hostname's only ingress and Caddy publishes no port, so nothing can reach Caddy
without passing Access first.

**Setup** (one time, in the Cloudflare Zero Trust dashboard; menu names move between
dashboard versions, so the steps name the objects rather than the clicks):

1. **Create a service token** for the panel, under Access service credentials. Name it
   after its holder (e.g. `docker-admin panel`) and pick a duration. Copy the **Client ID**
   and **Client Secret** at once: the secret is shown only on creation. They go into the
   panel's `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET`, never into this repo.
2. **Create a self-hosted Access application** for `mc-admin.illiniredstone.org`, with no
   path, so it covers `/files`, `/luckperms`, `/ops` and anything added later.
3. **Give it exactly one policy:** action **Service Auth**, include rule **Service Token**
   = the token from step 1. Add no Allow policy for people: nobody, maintainers included,
   reaches mc-admin through a browser.
4. **Turn on the expiring-token notification** for Access service tokens, so expiry is a
   warning rather than an outage.

**Rotation**, with no downtime: create a second token, add it to the policy's include
rule alongside the first, switch the panel to it, confirm the panel works, then remove the
old token from the policy and revoke it.

**Verification:** from outside, `curl -s -o /dev/null -w '%{http_code}'
https://mc-admin.illiniredstone.org/luckperms/health` must answer a redirect (3xx), and
the same request with the two headers must answer `200`. **Not yet measured**: the Access
application does not exist at the time of writing. Record the date and the two status
codes here once it is set up.

### Credentials

| Secret | `.env` variable | Used for |
| --- | --- | --- |
| WebDAV username | `WEBDAV_USERNAME` | HTTP Basic user |
| WebDAV password | `WEBDAV_PASSWORD` | HTTP Basic password |
| LuckPerms API key | `LUCKPERMS_SECRET` | `Authorization: Bearer <key>` |
| Ops token | `OPS_TOKEN` | `Authorization: Bearer <token>` on `/ops` |
| Access service token | *(the panel's own config)* | `CF-Access-Client-Id` / `CF-Access-Client-Secret` on every request; issued by Cloudflare, not in `.env` |
| Console websocket password | `CONSOLE_WEBSOCKET_PASSWORD` | **Internal only.** `ops` uses it to reach each game server's console; it never leaves the Docker network and a remote service never needs it. Listed so it is rotated with the rest |

These are **shared service credentials**, not per-person accounts. There is deliberately
no user model at this layer — see [Authorization model](#authorization-model).

## Authorization model

This deployment provides **authentication, not authorization**. The WebDAV service is a
single account with full create/read/update/delete over the entire data volume, the
LuckPerms API key is all-or-nothing, and the `/ops` token can run any console command on
any server that has a console.

Per-user identity, role checks, audit logging, and scoping of who may touch which server
are the **remote administration service's responsibility**. It holds these
credentials, presents its own login to humans, and enforces its own policy before
proxying an action through.

Practical implications for that service:

- Never expose these credentials to a browser or hand them to an end user.
- Scope every request server-side. Nothing here will stop a request that targets the
  wrong directory or the wrong group.
- Keep your own audit trail. LuckPerms records its own actions (see
  [`GET /action`](#actions-and-audit)), but WebDAV writes are not attributed to a human.

## WebDAV surface

Base: `https://mc-admin.illiniredstone.org/files`

A standard WebDAV server ([hacdias/webdav](https://github.com/hacdias/webdav)) exposing
the `managed-files` volume. Supported methods: `GET`, `HEAD`, `PUT`, `DELETE`, `MKCOL`,
`COPY`, `MOVE`, `PROPFIND`, `PROPPATCH`, `LOCK`, `UNLOCK`, `OPTIONS`, `PATCH`.

### Directory layout

Each Minecraft server owns one top-level directory:

```
/files/
├── velocity/       proxy config, plugins
├── lobby/
├── survival/
├── onboarding/
├── mchprs/
├── project-0/
└── project-1/
```

Inside a Fabric server directory the paths that matter are `config/`, `mods/`,
`server.properties`, `world/`, and `logs/`.

### What is safe to write

Writes to some paths are silently reverted on the next container restart, because the
image re-seeds them. This is the single most important thing to get right.

| Path | Durable? | Notes |
| --- | --- | --- |
| `<server>/config/**` | **Yes** | Seeded only if absent |
| `<server>/server.properties` | **Yes** | Seeded only if absent |
| `velocity/velocity.toml` | **Yes** | Seeded only if absent |
| `survival/world/**`, `project-*/world/**`, `mchprs/world/**` | **Yes** | Player-owned state |
| `<server>/mods/**`, `velocity/plugins/**` | **No** | Re-synced from the image every start |
| `lobby/world/**` | **No** | The world is a code artifact, re-synced from the image every start |
| `onboarding/world/**` | **No, but not for the stated reason** | The image ships an empty world, so nothing re-syncs it — the volume copy is a disposable placeholder, see the caveat below |
| `mchprs/Config.toml` | **Yes** | Seeded only if absent, then rendered **in place** -- so it is durable, it holds secrets, and a bad edit is never corrected by a restart. See the caveat below |
| `velocity/forwarding.secret` | **No** | Always rewritten from the environment |

A remote administration service should refuse — or at minimum loudly warn on — writes to
the "No" rows, since they will appear to succeed and then vanish.

**Caveat on `mchprs/Config.toml`.** `mchprs` is not a Fabric server: it has no `config/`
directory, and its configuration is a single file at the server root, so none of the
`<server>/config/**` rows above cover it. Its entrypoint copies the template in only when
the file is absent and then renders the placeholders **in place**, which destroys them.
After the first boot the live file holds literal values and no `${...}` tokens, so a
later render substitutes nothing: the file is durable in the strongest sense, and an
incorrect edit survives every restart. It also carries the Velocity forwarding secret and
the LuckPerms database credentials in plaintext.

**What the WebDAV credential actually reaches.** The single service account has full CRUD
over the whole volume, which includes every secret rendered into it: the Velocity
forwarding secret (`velocity/forwarding.secret`, `<server>/config/FabricProxy-Lite.toml`
on all five Fabric servers, and `mchprs/Config.toml`) and the LuckPerms database
username and password. Holding the WebDAV credential is therefore equivalent to holding
those secrets, and that belongs in the threat model of whatever service holds it. This is
a statement about the existing single-account design, not an argument against it — see
the single-service-account note in [`AGENTS.md`](../AGENTS.md).

**Caveat on `onboarding/world/**`.** The seeding policy treats it as a code artifact, the
same as `lobby`'s, but `src/onboarding/server/world` currently holds only a `.gitkeep`.
The re-sync therefore copies nothing, and the live world is whatever the server
generated in the volume — present in neither git nor the backup set. The maintainer has
confirmed that world is a **disposable placeholder**, so discarding it loses nothing, but
note that it is the one "No" row where a write would in fact persist. Once a real
onboarding world is published into the image this becomes the same case as `lobby`. See
[`AGENTS.md`](../AGENTS.md) item 5.

**Caveat on `<server>/config/**`.** "Durable" in that row means the *seeding* policy will
not overwrite the file. It does not mean a running mod will leave it alone.
`FabricProxy-Lite` **writes its own config file back** — on load, and again at JVM
shutdown. Two consequences a remote administration service has to handle:

- **Comments do not survive.** An appended `# comment` is gone within about ten seconds
  of boot.
- **Edits made while the server is running are silently discarded at shutdown**, because
  the mod serializes its in-memory state over whatever is on disk. Only edits made while
  the server is stopped, or applied through the game, are safe. Value edits made while
  stopped do persist: verified with `disconnectMessage` across a restart, alongside a
  brand-new `zz-admin-probe.toml`, which also survived.

The proof that the mod, and not the entrypoint's `cp -a`, is the writer is a line-ending
conversion no copy can perform. Measured on the running stack on 2026-09-24, on all five
Fabric servers:

| File | In the image | Live in the volume |
| --- | --- | --- |
| `config/FabricProxy-Lite.toml` | *n* bytes, 4 CR | ***n* - 3 bytes, 0 CR** |
| `config/luckperms/luckperms.conf` | 33891–33896 bytes, 684 CR | identical to the image, byte for byte |

The `FabricProxy-Lite.toml` **delta** holds on all five servers: 4 CR removed and one
trailing LF added, a net -3 bytes. The absolute size is deliberately written as *n*
because it tracks the length of `VELOCITY_SECRET`, which the entrypoint substitutes for
the literal `${VELOCITY_SECRET}` token -- so no fixed pair of numbers is reproducible
across deployments. Measured with a 25-character secret: 181 -> 178 on `survival`,
`lobby` and `project-0`. Note also that the "in the image" column means the copy under
`/usr/src/init_data/config`, which the entrypoint renders **in place** before copying it
onward; the pristine file in git is 174 bytes and still holds the token. The `luckperms.conf` byte count does vary, with the length of
its one per-server line, `server = "<name>"`, which is where the range comes from. What is
identical across the five is the 684 CR and the image-to-volume equality, and that is what
the argument rests on: the file LuckPerms only reads still has every CRLF it shipped with,
while the file a mod loads has had all four stripped and a trailing newline added, which
is where 172 becomes 169 rather than 168.

So the rule is neither "config is durable" nor "config is volatile". It is a three-way
split, and the split is mechanical enough to state as a test:

1. **Inert, durable.** Shipped in the image and byte-identical after boot. Today that is
   `config/luckperms/luckperms.conf`, which LuckPerms reads and does not rewrite.
2. **Mod-owned, shipped.** Shipped in the image and rewritten by a loaded mod. Today that
   is `config/FabricProxy-Lite.toml` alone.
3. **Mod-owned, generated.** Not in the image at all; a mod created it on first boot.
   **This set differs from server to server** — it is whatever mods that server loads. At
   the time of writing, among the top-level `config/*` files:
   `ferritecore.mixin.properties` and `lithium.properties` on `lobby`, `survival` and
   `onboarding`; those two plus `c2me.toml` and `vmp.properties` on `project-0` and
   `project-1`. None were individually tested for rewrite-on-shutdown — they are treated
   as category 2 because their writer is a running mod.

Do not hardcode that list, and do not check one server and generalize from it — the
project servers already carry two files the others do not. Derive it. **Compare the
top-level files of `config/` against the image's**, which on every server ships
`FabricProxy-Lite.toml` and a `luckperms/` directory and nothing else:

```bash
docker compose exec <service> sh -c '
  ls -p /data/config              | grep -v / | sort > /tmp/live
  ls -p /usr/src/init_data/config | grep -v / | sort > /tmp/img
  comm -23 /tmp/live /tmp/img'
```

Two things about that command. **It is an operator action, not an API call.**
`/usr/src/init_data` is image content and WebDAV exposes only the volume, so a remote
service cannot run this comparison itself. What it can do is lean on a fact that holds
across this deployment today — *every* top-level file in `config/` is mod-owned, category
2 or 3 — and treat the whole top level as mod-owned by default. That is an approximation
standing in for the test, and it holds only until an inert file is added beside them.

**And keep the comparison top-level.** Run against the whole tree it returns 41 entries on
`lobby`, `survival` and `onboarding` and 43 on the project servers, because
`config/luckperms/translations/` is a 35-file bundle LuckPerms downloads and
`config/spark/` holds the profiler's scratch files — "stop the server before editing this"
is not useful advice about a downloaded translation file. Those two subdirectories are
known quantities and need no test: `config/luckperms/luckperms.conf` is category 1, its
`translations/` sibling is a mod-owned cache that should not be hand-edited, and
`config/spark/config.json` is mod-generated — treat it as category 2.

**So, for a remote administration service:** never rely on a comment as a carrier for
anything, because in a mod-owned file it will not survive the next boot; and treat any
edit to a category 2 or 3 file as one that needs the server stopped first. **Neither
surface in this document can stop a server — there is no lifecycle endpoint here.**
Stopping one is an operator action on the host (`docker compose stop <service>`), so the
service should gate such edits behind that step, or surface the caveat to the human making
the edit, rather than looking for a restart call it will not find.

### Two required client behaviors

**1. The `/files` prefix must be present on both the request path and the `Destination`
header.** The server is configured with `prefix: /files` and strips it itself. The two
halves fail **differently**, and a client that expects one shape for both will mishandle
the other:

- Missing the prefix on the **`Destination` header** is answered `400 Bad Request` by the
  WebDAV server. Measured.
- Missing the prefix on the **request path** never reaches the WebDAV server at all.
  `/files` and `/files/*` are its only routes, so the request falls through to Caddy's
  catch-all and is answered **`302`** to `https://illiniredstone.org`. Measured:
  `PROPFIND /survival/` returns 302. An HTTP client that follows redirects turns that
  into a `200` with an HTML body, which is the worst shape for error handling -- a
  success status carrying a web page. Disable redirect-following, or treat any `3xx` as
  a routing error.

**2. `Destination` must be path-only for `COPY` and `MOVE`.** Caddy rewrites
`https://host/files/x` to `/files/x` on the way in, so a well-behaved client sending an
absolute URL works — but a client sending something Caddy's rewrite does not match will
fail. Sending a path-only `Destination` is the safe choice.

### Examples

List a directory:

```bash
curl -u "$WEBDAV_USERNAME:$WEBDAV_PASSWORD" \
  -X PROPFIND -H 'Depth: 1' \
  https://mc-admin.illiniredstone.org/files/survival/config/
```

Upload a config file:

```bash
curl -u "$WEBDAV_USERNAME:$WEBDAV_PASSWORD" \
  -T ./luckperms.conf \
  https://mc-admin.illiniredstone.org/files/survival/config/luckperms/luckperms.conf
```

Move a file (note the path-only `Destination`):

```bash
curl -u "$WEBDAV_USERNAME:$WEBDAV_PASSWORD" \
  -X MOVE \
  -H 'Destination: /files/survival/config/old.conf' \
  https://mc-admin.illiniredstone.org/files/survival/config/new.conf
```

### Status codes

| Code | Meaning |
| --- | --- |
| `207` | Multi-status — normal `PROPFIND` response |
| `201` / `204` | Created / overwritten |
| `302` | Missing `/files` prefix on the **path** -- Caddy's catch-all redirect, not a WebDAV response. See the note above |
| `400` | Missing `/files` prefix on the `Destination` header |
| `401` | Bad or missing Basic credentials |
| `409` | Parent collection does not exist — `MKCOL` it first |
| `423` | Locked |

## LuckPerms REST surface

Base: `https://mc-admin.illiniredstone.org/luckperms`

Caddy strips the `/luckperms` prefix, so the upstream paths below are what you append.
Authenticate every request with `Authorization: Bearer $LUCKPERMS_SECRET`.
Full upstream reference: [LuckPerms/rest-api](https://github.com/LuckPerms/rest-api).

### Endpoints

**Users**

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/user` | List all users |
| `POST` | `/user` | Create a user |
| `GET` | `/user/lookup` | Resolve a username to a UUID, or vice versa |
| `GET` | `/user/search` | Find users holding given nodes |
| `GET` | `/user/{uniqueId}` | Get a user |
| `PATCH` | `/user/{uniqueId}` | Update a user |
| `DELETE` | `/user/{uniqueId}` | Delete a user |
| `GET` | `/user/{uniqueId}/nodes` | Get a user's nodes |
| `POST` | `/user/{uniqueId}/nodes` | Add one node |
| `PATCH` | `/user/{uniqueId}/nodes` | Add several nodes |
| `PUT` | `/user/{uniqueId}/nodes` | **Replace** all nodes |
| `DELETE` | `/user/{uniqueId}/nodes` | Remove nodes |
| `GET` | `/user/{uniqueId}/meta` | Resolved prefix, suffix, meta, primary group |
| `GET`/`POST` | `/user/{uniqueId}/permission-check` | Test a permission |
| `POST` | `/user/{uniqueId}/promote` | Promote along a track |
| `POST` | `/user/{uniqueId}/demote` | Demote along a track |

**Groups**

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/group` | List all groups |
| `POST` | `/group` | Create a group |
| `GET` | `/group/search` | Find groups holding given nodes |
| `GET` | `/group/{groupName}` | Get a group |
| `DELETE` | `/group/{groupName}` | Delete a group |
| `GET` | `/group/{groupName}/nodes` | Get a group's nodes |
| `POST` | `/group/{groupName}/nodes` | Add one node |
| `PATCH` | `/group/{groupName}/nodes` | Add several nodes |
| `PUT` | `/group/{groupName}/nodes` | **Replace** all nodes |
| `DELETE` | `/group/{groupName}/nodes` | Remove nodes |
| `GET` | `/group/{groupName}/meta` | Resolved metadata |
| `GET`/`POST` | `/group/{groupName}/permission-check` | Test a permission |

**Tracks**

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/track` | List tracks |
| `POST` | `/track` | Create a track |
| `GET` | `/track/{trackName}` | Get a track |
| `PATCH` | `/track/{trackName}` | Set the track's ordered group list |
| `DELETE` | `/track/{trackName}` | Delete a track |

**Messaging, actions, events, health**

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/messaging/update` | Push a full update to all connected servers |
| `POST` | `/messaging/update/{uniqueId}` | Push one user's update |
| `POST` | `/messaging/custom` | Send a custom message |
| `GET` | `/action` | Query the action log |
| `POST` | `/action` | Submit an action log entry |
| `GET` | `/event/log-broadcast` | SSE stream of log broadcasts |
| `GET` | `/event/post-sync` | SSE stream, fired after a sync |
| `GET` | `/event/post-network-sync` | SSE stream, fired after a network sync |
| `GET` | `/event/pre-sync` | SSE stream, fired before a sync |
| `GET` | `/event/pre-network-sync` | SSE stream, fired before a network sync |
| `GET` | `/event/custom-message-receive` | SSE stream of custom messages |
| `GET` | `/health` | Application health |

### The node model

A node is the single unit of permission data. **Its type is encoded in its key**, so you
do not pass a separate type field when creating one:

| Key shape | Meaning |
| --- | --- |
| `minecraft.command.ban` | A plain permission |
| `group.member` | Inheritance — makes the holder a member of `member` |
| `weight.100` | Group weight |
| `prefix.100.&c[Admin] ` | Prefix at priority 100 |
| `suffix.50.&7[dev]` | Suffix at priority 50 |
| `meta.nametag-color.red` | A meta key/value pair |

Node fields:

```json
{
  "key": "minecraft.command.ban",
  "value": true,
  "context": [ { "key": "server", "value": "survival" } ],
  "expiry": 1758499200
}
```

`value: false` is a **negated** permission, which is meaningful — it is not the same as
omitting the node. `context` is an array of `{key, value}` pairs; an empty array means
global. `expiry` is epoch seconds and is optional.

> **Verified:** hyphenated context values such as `project-0` are accepted, even
> though the OpenAPI schema declares context keys and values as `^[a-z0-9]+$`.
> The schema is stricter than the implementation. `context` is sent as an array
> of `{key, value}` pairs.

### Examples

Resolve a username to a UUID:

```bash
curl -H "Authorization: Bearer $LUCKPERMS_SECRET" \
  'https://mc-admin.illiniredstone.org/luckperms/user/lookup?username=Notch'
```

Grant a permission on one server only:

```bash
curl -H "Authorization: Bearer $LUCKPERMS_SECRET" \
  -H 'Content-Type: application/json' \
  -X POST \
  -d '{"key":"minecraft.command.gamemode","value":true,"context":[{"key":"server","value":"survival"}]}' \
  https://mc-admin.illiniredstone.org/luckperms/user/<uuid>/nodes
```

Promote along the onboarding track:

```bash
curl -H "Authorization: Bearer $LUCKPERMS_SECRET" \
  -H 'Content-Type: application/json' \
  -X POST -d '{"track":"onboarding"}' \
  https://mc-admin.illiniredstone.org/luckperms/user/<uuid>/promote
```

## Ops surface

Base: `https://mc-admin.illiniredstone.org/ops`

Logs and console commands for the compose services on an allowlist. Caddy keeps the
`/ops` prefix, so the paths below are complete. Authenticate every request with
`Authorization: Bearer $OPS_TOKEN`. The [admin panel](https://github.com/IlliniRedstoneComputing/Docker-Admin/issues/1)
is built against exactly these shapes, so they are a contract, not an implementation
detail.

### The allowlist

`src/ops/allowlist.json`, version-controlled, maps each compose service name to whether
it has a console. A service that is not on it answers `404` everywhere, whether or not it
exists. At the time of writing:

| Console | Services |
| --- | --- |
| Yes | `velocity`, `lobby`, `survival`, `onboarding`, `project-0`, `project-1` |
| No (logs only) | `mchprs`, `caddy`, `cloudflared`, `webdav`, `luckperms-standalone`, `luckperms-db`, `luckperms-init`, `volume_init`, `backup` |

**`mchprs` has no console**, and none can be added from here. MCHPRS reads nothing from
stdin and has no RCON: its only control input is a ctrl-c handler. That was checked at the
pinned commit and on upstream master (2026-12-08). Its logs work like every other
service's.

### Endpoints

**`GET /ops/services`** → `200`, a JSON array in allowlist order:

```json
[{"name":"survival","console":true,"running":true}, ...]
```

`name` is the compose service name. `running` is false for a stopped container and for a
service with no container at all (e.g. `backup` while its profile is off).

**`GET /ops/logs/{service}?tail=N`** → `200`, `Content-Type: text/event-stream`. First
the last `N` lines, then new lines as they are logged, until the client disconnects. Each
line is one event with a single unnamed `data:` field:

```
data: {"timestamp":"2026-01-01T12:00:00.000Z","stream":"stdout","text":"Done (3.2s)!"}
```

- `timestamp` is Docker's own, in UTC, truncated to milliseconds.
- `stream` is `stdout` or `stderr`.
- `text` has no trailing newline, and terminal colour codes are stripped (MCHPRS and the
  itzg init scripts emit them even without a TTY).
- A comment line (`: keepalive`) is sent after 15 s of silence. It keeps idle streams from
  being cut by Cloudflare. SSE clients ignore it.
- For a **stopped** container the stream is its stored lines, then it ends.
- If the upstream stream drops while the container is still running, `ops` resumes from
  the last line sent, with nothing repeated. The internal Docker proxy does this to a
  follow after 10 idle minutes.

**`POST /ops/console/{service}`** with body `{"command": "say hi"}` → `200`, a JSON array
of log line objects in the same shape (`[]` if nothing was logged). `ops` sends the
command to the server's console, then collects what the server writes until **750 ms pass
with no new line, capped at 5 s**.

- **Unrelated lines can appear.** Anything the server logs during that window is returned,
  whether or not the command caused it. There is no way to tell a reply from a concurrent
  chat message or tick warning.
- Console timestamps are stamped by `ops` when each line arrives, not by Docker, so they
  can differ from the same line's timestamp in the log stream by a few milliseconds.
- `command` must be a single non-empty line. A newline would let one request run two
  commands, so it is refused.

### Status codes

| Code | Meaning |
| --- | --- |
| `200` | Success (for a stopped container's log stream: its stored lines, then the stream ends) |
| `400` | Empty, multi-line, non-string or malformed command; or a non-numeric `tail` |
| `401` | Missing or wrong `OPS_TOKEN` |
| `404` | Service not on the allowlist, or a console request for a logs-only service |
| `409` | Console command to a service that is not running; **or** logs for an allowlisted service with no container at all |
| `502` | The server is running but its console would not take the command (typically still booting) |
| `3xx` | Not from `ops`: Cloudflare Access (no valid service token) or Caddy's catch-all |

The `409` for logs of a missing container is deliberate: a `404` would read as "the
allowlists disagree", which is what the panel reports for a `404`.

### How it works, and what the token reaches

`ops` reads logs and running state from Docker through
[`tecnativa/docker-socket-proxy`](https://github.com/Tecnativa/docker-socket-proxy) with
container reads allowed and every non-`GET` method refused. That proxy, not `ops`, holds
the Docker socket. So even a fully compromised `ops` cannot start, stop, exec into or
create a container, but it **can read every container's configuration**, environment
variables included, and those hold this deployment's secrets.

Consoles go over each game server's [mc-server-runner](https://github.com/itzg/mc-server-runner)
websocket on the internal `minecraft-network`, authenticated with
`CONSOLE_WEBSOCKET_PASSWORD`. Holding the `/ops` token is therefore equivalent to **full
operator access on every server with a console**. Minecraft's `op` and `stop`, and
anything else a console can do, are one request away, and nothing here filters commands.
That belongs in the threat model of whatever holds the token, the same way the
[WebDAV credential's reach](#what-is-safe-to-write) does.

## Behavior a remote service must account for

### Permission changes do not propagate instantly everywhere

| Target | Propagation |
| --- | --- |
| Fabric servers, Velocity | Via the SQL messaging service. Near-immediate; call `POST /messaging/update` to force it. |
| **MCHPRS** | **Only on player relog.** It reads the database directly, has no messaging support, and rebuilds its cache when a player joins. |

After any change that should take effect immediately, call `POST /messaging/update`. For
MCHPRS, tell the operator the player must reconnect.

### MCHPRS ignores parts of the permission model

MCHPRS reads only the `luckperms_user_permissions` and `luckperms_group_permissions`
tables and resolves inheritance through `group.`-prefixed nodes. Therefore:

- **Group membership must exist as an explicit `group.<name>` node on the user.** Setting
  a primary group alone is invisible to MCHPRS.
- **Only `global` and `mchprs` server contexts are visible to it.**
- **Never create a node that is a strict prefix of another node MCHPRS will query.** Its
  matcher panics with an index-out-of-bounds in that case. Use exact keys or explicit `*`
  wildcards.

### Some groups are managed in code

Groups declared in `src/luckperms-init/permissions.yml` are re-applied on every
`docker compose up`, and their node sets are **replaced wholesale**. Changes a remote
service makes to a managed group will be reverted on the next deployment.

Groups *not* in that file are never touched and are safe for runtime management. A remote
administration service should read that file, or maintain its own list, and mark managed
groups read-only in its UI.

**"Never touched" is not the same as "always effective."** A user's parent groups resolve
highest-weight-first and the first value found wins, so an ad-hoc group weighted below a
managed group that **denies** the same key loses — silently, with no error anywhere.
Measured against the live API: against `onboarder`'s deny of `irc.server.survival` at
weight 10, an ad-hoc grant of that key resolves false at weight 0 and true at weight 11.
Give an ad-hoc group a weight above every managed group that denies a key it grants.

### Actions and audit

`GET /action` exposes the LuckPerms action log — who changed what, as recorded by
LuckPerms. `POST /action` lets an external service write its own entries, which is worth
doing so that changes made through the remote service are attributable to a human rather
than to the shared API key.

WebDAV writes are **not** logged this way. Attribution for file changes must come from
the remote service's own audit trail.

## Health checks

| Check | Request | Healthy response |
| --- | --- | --- |
| LuckPerms | `GET /luckperms/health` | `200` with `"healthy":true` in the body |
| WebDAV | `PROPFIND /files/ Depth: 0` | `207` |
| Ops | `GET /ops/services` | `200` with a JSON array; each entry's `running` is the service's own liveness |

**The field is `healthy`, not `up`.** Measured through Caddy on a running stack:

```json
{"healthy":true,"details":{"storageConnected":true,"storagePing":2}}
```

This table previously said `"up":true`. That is the needle the LuckPerms base image's
own healthcheck greps for, and it can never match this version -- the same mistake
`AGENTS.md` item 1 documents for the container healthcheck, repeated here in the document
an external administration tool would be built against. The REST API on 8080 and the
heartbeat server on 3001 were both checked: they return the same schema.

WebDAV has no dedicated health endpoint — the image is built `FROM scratch` and contains
no shell or HTTP client, so a cheap `PROPFIND` is the liveness probe.

## References

- [LuckPerms REST API](https://github.com/LuckPerms/rest-api)
- [LuckPerms OpenAPI specification](https://github.com/LuckPerms/rest-api/blob/main/src/main/resources/luckperms-openapi.yml)
- [LuckPerms context system](https://luckperms.net/wiki/Context)
- [hacdias/webdav](https://github.com/hacdias/webdav)
- [RFC 4918 — HTTP Extensions for WebDAV](https://www.rfc-editor.org/rfc/rfc4918)

# Agent guidance — IRC Minecraft orchestration

This repository orchestrates several Minecraft servers behind a Velocity proxy, with
LuckPerms for permissions, a WebDAV interface over the shared data volume, and a
Cloudflare tunnel for admin access.

`compose.yml` is the live definition. **`compose-old.yml` is historical — do not edit it
and do not use it as a reference for current intent.**

## Verified behaviors — do NOT "fix" these

Each item below looks like a bug, has been investigated against upstream sources,
measured against the running stack, or confirmed with the maintainer, and is correct.
Changing them will break something. Verification evidence for **items 1-5** is in
[`docs/superpowers/specs/2026-09-22-compose-orchestration-completion-design.md`](docs/superpowers/specs/2026-09-22-compose-orchestration-completion-design.md),
Appendix B. **Items 6 to 8 postdate that appendix** and carry their measurements inline
here.

### 1. The `luckperms-standalone` healthcheck must be overridden, and port 3001 is correct

Port 3001 is the LuckPerms **standalone heartbeat server**, started when the app runs
with `--docker`. It is entirely separate from the REST API's port 8080.
`HeartbeatHttpServer` registers `createContext("/health", ...)`, and Java's `HttpServer`
matches contexts by **path prefix**, so `/healthz` also resolves to that handler. `wget`
is present in the image, and the handler returns 503 when unhealthy.

**Do not delete the compose-level `healthcheck:` override to "inherit the base image's".**
The base image declares
`wget http://localhost:3001/health -q -O - | grep -c '"up":true'`, but this version's
endpoint actually returns:

```json
{"healthy":true,"details":{"storageConnected":true,"storagePing":1}}
```

The field is `healthy`, not `up`. The inherited check can **never** pass, leaving the
container permanently `unhealthy` — which in turn stops `luckperms-init` from ever
starting, since it waits on `condition: service_healthy`. Verified by running all three
candidate commands inside the running container.

The override must therefore grep `"healthy":true`. Do not "correct" the port to 8080.

### 2. `velocity` does not need a healthcheck added

`itzg/mc-proxy` declares `HEALTHCHECK --start-period=10s CMD /usr/bin/health.sh`.
`HEALTHCHECK` is inherited unless the derived Dockerfile declares its own, and
`src/velocity/Dockerfile` declares none — which is the whole reason it is inherited.
It is **not** a consequence of that Dockerfile overriding only `CMD`. Those are two
independent facts, and welding them into a causal link is a mistake this repository
has already made twice. The disproof: `lobby`, `onboarding` and `survival` all
replace `ENTRYPOINT` outright and still report the base image's `mc-health` check.

`health.sh` reads `.bind` from `velocity.toml` in WORKDIR `/server` — exactly where
the entrypoint places it — and resolves port 25565.

`depends_on: velocity: {condition: service_healthy}` therefore works as written.

### 3. `mchprs` takes a bare hostname — never add `:3306`

MCHPRS passes its `host` config value to `OptsBuilder::ip_or_hostname()`, which accepts a
**hostname only** and defaults the port. `LUCKPERMS_DATA_ADDRESS=luckperms-db` is correct
for `mchprs`, even though every other service uses `luckperms-db:3306`. Adding the port
would make it try to resolve a host literally named `luckperms-db:3306`.

### 4. `lobby` and `onboarding` overwrite `world/` on every restart — intentionally

Those worlds are **code artifacts**, not player state. Builders publish a new design by
rebuilding the image, so the world is intentionally defined in code rather than allowed
to drift the way a normal Minecraft world does.

Do not convert these to seed-if-absent. Contrast with `survival`, `project-0`,
`project-1`, and `mchprs`, whose worlds are player-owned and must never be overwritten.

**Only `lobby` matches that description today.** The two servers are not in the same
state:

- `lobby` ships a published build — 21 tracked files under `server/world` — and runs
  `gamemode=adventure` with `force-gamemode=true`, so players cannot modify blocks and
  the overwrite costs nothing.
- `onboarding` ships an **empty** `server/world` holding only `.gitkeep`, and runs
  `gamemode=survival`. Its live world is whatever the server generated in the volume,
  that is the only copy, and the overwrite moves no world data today. It is not dead
  code, though: the `cp` is what leaves `/data/world` owned by `minecraft`, as the
  entrypoint comment explains. That volume world is a **disposable placeholder** — see
  item 5 — so nothing is at risk today; publishing a real world into
  `src/onboarding/server/world` is the intended end state, and it makes this server the
  same case as `lobby`, including the part where the image starts overwriting whatever
  players changed.

### 5. `backup` covers `survival`, `project-0`, `project-1` and `mchprs`, and is opt-in

Those are the volumes holding state that accrues over time.

- `lobby`'s world is restored from the image on every start, so backing it up would only
  duplicate what git already holds.
- `velocity` holds no durable state worth restoring — its volume is a jar, config, logs
  and lang files, nothing that accrues.

Do not extend coverage beyond these four.

**The service declares `profiles: [backup]`, so a bare `docker compose up -d` does not
start it.** That is deliberate, and not a convenience. With no `backup.config` and no
storage backend the service is **not inert**: `offen/docker-volume-backup` defaults to
`@daily` and schedules a run with nowhere to write, while the
`docker-volume-backup.stop-during-backup=true` labels on all seven game servers and
`velocity` let that run stop the network. Start it with
`docker compose --profile backup up -d`, once a backend is actually configured.

**`mchprs` was added 2026-10-28, correcting this item.** It previously read "`velocity`
and `mchprs` hold no durable state worth restoring" — false for mchprs, and in direct
contradiction with item 4, which already lists mchprs among the worlds that are
"player-owned and must never be overwritten". Measured: `mchprs/world/plots.db`,
`mchprs/world/plots`, `mchprs/world/players` and `mchprs/schems` hold player-built
redstone and saved schematics, and exist only in the `managed-files` volume — in neither
git nor any image, and until now in no backup either. The incident recorded in
`compose.yml`, where mchprs panicked its plot thread and silently lost every plot save,
is not something that happens to a volume holding nothing worth restoring.

**`onboarding` is excluded for a different reason, settled by the maintainer.** Its
exclusion was originally recorded on the same grounds as `lobby`'s, but `onboarding`
ships no world in its image (item 4), so nothing restores it: its world exists only in
the `managed-files` volume under the `onboarding` subpath, in neither git nor the backup
set. Raised as a possible data-loss risk and **resolved 2026-09-23 — the world currently
in that volume is a disposable placeholder.** A real onboarding world will be published
as a code artifact the way `lobby`'s is, at which point this becomes the same case as
`lobby`. Until then there is nothing to protect, and the backup set is correct as it
stands. Do not reopen this, and do not add `onboarding` to `backup`.

### 6. The shared volume is governed by ownership, and `mchprs` needs `user: 1000:1000`

Every service that mounts `managed-files` ends up running as **uid 1000**. `volume_init`
therefore hands the whole tree to `1000:1000` and sets `u=rwX,g=rwX,o=`. Two things
about that look removable and are not.

**Do not drop `user: "1000:1000"` from the `mchprs` service.** Every other server image
already runs as 1000 — the five Fabric servers and `velocity` via their itzg bases,
`webdav` via its own `user:` key. `mchprs` does not: `src/mchprs/Dockerfile` is
`FROM alpine:3.24` and declares no `USER`, so without this key it writes `/data` as
root. (It is **not** inherited from `stackdoubleflow/mchprs` — that appears only as a
`COPY --from=` source, and `COPY --from=` never contributes the source image's `USER`.
Verified: `docker image inspect --format '{{.Config.User}}'` on the built image is
empty.) Once mchprs writes as root, WebDAV — uid 1000 — can no longer edit a single
mchprs file, which is the point of exposing the volume over WebDAV at all. Measured:
chowning one mchprs file back to root made the WebDAV write fail.

**Do not widen `o=` back to `777` "so everything can write".** That is what this
replaced. Uniform ownership is what grants access now; world-writability added nothing
except a larger blast radius.

What the mode does and does not guarantee, measured rather than assumed:

- **Durable:** nothing in the volume is world-**writable**, and nothing is owned by a
  uid other than 1000. `volume_init` re-runs on every `up`, before any server starts,
  so drift is *healed* rather than merely prevented. Measured: ~2150 inodes in 0.31s.
- **Not durable:** `o=` itself. Service entrypoints `cp -a` files in from their images
  afterwards, which restores the image's mode, and server processes create files under
  their own umask. Measured after a full restart: 101 world-**readable** files, all
  owned by 1000.

So do not read `o=` as "nothing here is readable by another uid". If a file must stay
unreadable, the service that writes it has to set its own mode — `volume_init` completes
before that service starts and cannot hold it. The live case is
`velocity/forwarding.secret`, which returns to `0644` on every velocity start; tracked
as deferral 7 under Task 19 Step 2b of the completion plan.

**Migration hazard, hit once.** A service still running as root can flush state to disk
*after* `volume_init` has chowned the tree, leaving a file uid 1000 cannot write. The
symptom is not a crash: MCHPRS panicked its plot thread with `PermissionDenied`
(`plot/mod.rs:1192`) and kept serving, silently losing every plot save. A normal `up`
cannot hit this, since every server gates on
`volume_init: condition: service_completed_successfully`. Detect and heal with:

```bash
docker run --rm -v irc-minecraft_managed-files:/m alpine find /m ! -user 1000
docker compose stop <offending-service> && docker compose up -d --force-recreate volume_init
```

### 7. A `default`-only player has no stored `group.default` node

LuckPerms does not persist a user whose only membership is the `default` group it assigns
automatically. Such a player gets a row in `luckperms_players` and **no rows at all** in
`luckperms_user_permissions`, so MCHPRS — which resolves membership only through stored
`group.`-prefixed nodes, per constraint 3 under
[MCHPRS permission constraints](#mchprs-permission-constraints) — sees them in no group.

`GET /user/{id}` reports `group.default` for that same player, so **the API view is not
evidence the node is stored.** A `group.default` row does appear once the player has some
other stored node, and disappears again when that node goes. Measured against the live
API and the database behind it.

**What it costs today: nothing.** No permission MCHPRS reads is reachable from `default`
or `onboarder`. `permissions.yml` puts `mchprs.command.*` on `member` (weight 100) and
`mchprs.admin.*` on `admin`, and neither is inherited downward, so a `default`-only player
has nothing on the mchprs server to lose. **That changes the moment a permission MCHPRS
reads is attached to `default` or `onboarder`** — from then on such a player would simply
not receive it, presenting as a silently missing grant rather than as an error. The
trigger is the durable half of this; the current cost is not.

This reads as a flat contradiction of constraint 3, and it is not one to go and fix. Note
what the measurement does and does not cover: it establishes that the node is absent from
storage and that the API reports it anyway, not *why*. The inference — **not** measured —
is that this is consistent with LuckPerms treating the group it assigns automatically as
implied rather than stored. The consequence for this repository holds either way: do not
try to force a `group.default` node into storage to "repair" it. Grant a membership MCHPRS
can see with `lp user <name> parent add <group>`, which writes the `group.<name>` node it
looks for.

### 8. Consoles go through mc-server-runner's websocket, and `ops` sees Docker only through a read-only proxy

`ops` (the `/ops` surface, see [`docs/api.md`](docs/api.md#ops-surface)) sends console
commands over each game server's **mc-server-runner websocket**, never over stdin.
`velocity` gets mc-server-runner from `src/velocity/Dockerfile`, because `itzg/mc-proxy`
does not ship it. Several things here look like leftovers or over-engineering, and none
of them are:

- **No `stdin_open`/`tty` on any game server, deliberately.** Nothing uses stdin any more.
  A TTY merges stderr into stdout in `docker logs`, which would make every line report
  `"stream": "stdout"`. Do not add them back "for `docker attach`". To type into a console
  by hand, use the panel, or connect to `ws://<service>:80/console` from inside
  `minecraft-network`.
- **`docker-proxy` stays between `ops` and the socket.** `ops` needs only `GET` on
  containers, and the proxy refuses everything else. A direct socket mount, even `:ro`,
  would give an internet-reachable service root on the host, because `:ro` does not
  restrict the API. The proxy does **not** hide container configuration: `ops` can still
  read every container's environment, secrets included.
- **`WEBSOCKET_ALLOWED_ORIGINS=http://ops` is load-bearing.** mc-server-runner rejects a
  request whose `Origin` is not on its list, and a *missing* `Origin` counts as not on it
  (`slices.Contains(allowedOrigins, "")`, read in `websocket_shell_service.go` at
  1.18.0). `ops` sends that fixed origin, so the check stays on. Do not "fix" a 403 by
  setting `WEBSOCKET_DISABLE_ORIGIN_CHECK`.
- **`WEBSOCKET_PASSWORD` must always be set.** If both it and `RCON_PASSWORD` are unset,
  mc-server-runner falls back to the literal password `minecraft`. Compose's `:?` guard
  is what prevents that.
- **`mchprs` is `console: false` in the allowlist, and wrapping it in mc-server-runner
  would not change that.** MCHPRS never reads stdin, at the pinned commit or on upstream
  master (2026-12-08). Its only control input is a ctrl-c handler. There is no console to
  reach.

Measured on the running stack (2026-12-08): console round trips on all six console
servers through Caddy. `docker compose stop velocity` under the runner logs LuckPerms'
clean shutdown and `mc-server-runner Done`, so the runner's `stop` on SIGTERM is accepted
as Velocity's shutdown command. MCHPRS and the itzg init scripts emit colour codes even
without a TTY, so `ops` strips them. From inside `ops`, `GET /containers/json` through the
proxy answered `200`, while `POST /containers/ops/stop`, `POST /containers/create` and
`GET /images/json` answered `403`. `tests/test-ops.sh` covers the round trips and the
escape-code stripping. The shutdown, the proxy's refusals and the origin rule were
checked by hand.

## Platform: CRLF files and the Git Bash toolchain

Most tracked text files here are **CRLF**: `compose.yml`, `.gitignore`,
`.env.example`, and all five `luckperms.conf` files (684 CR / 684 LF each).
`.gitattributes` sets `text=auto` with an `eol=lf` override only for `*.sh`, and
`core.autocrlf` is `false`.

On Git Bash for Windows, `sed`, `awk` and `grep` are PE binaries that open files in
**text mode**. They silently translate CRLF to LF on read and never restore it. Measured
on a three-line CRLF fixture:

| Command | CR preserved |
| --- | --- |
| `grep -q $'\r' file` | **cannot detect CR at all** |
| `sed -i 's/x/y/' file` | no — strips CR from *every* line, not just rewritten ones |
| `sed 's/x/y/' < in > out` | no |
| `awk '{...}' < in > out` | no |
| `perl -i -pe 's/x/y/' file` | **yes** |

So:

- **Use `perl -i -pe` to edit CRLF files in place.** Never `sed -i`.
- **Use `[^\r\n]*` rather than `.*`** in those patterns. `.` matches a carriage return,
  so `.*` swallows it and the replacement emits an LF-only line into an otherwise CRLF
  file, leaving mixed endings.
- **Detect line endings by counting bytes**, not with grep:
  `tr -cd '\r' < file | wc -c` versus `tr -cd '\n' < file | wc -c`. Redirection opens in
  binary mode, so `tr` reports correctly.
- `cat -A` through a pipe can also strip CR as an MSYS artifact. Byte counting is
  authoritative.

`scripts/normalize-luckperms-conf.sh` documents this inline and is the worked example.

## Project conventions

- **LuckPerms wiring comes from environment variables, not config files.** LuckPerms
  resolves config in the order: file secrets → system properties → **environment
  variables** → config file. The adapter lives in `AbstractLuckPermsPlugin`, so this
  applies identically on Fabric, Velocity, and standalone. Key mapping is
  `"LUCKPERMS_" + path.toUpperCase().replace('-','_').replace('.','_')`, so `data.address`
  becomes `LUCKPERMS_DATA_ADDRESS`. Config files should carry only `server = "<name>"`.
- **Never inject secrets with `sed`.** A secret containing `/`, `&`, or `\` silently
  corrupts a `sed` replacement. Use the `render_env_placeholders` bash function; its
  docstring explains why.
- **Files with no env-override support** still need templating: `FabricProxy-Lite.toml`,
  `velocity.toml`, `forwarding.secret`, and mchprs `Config.toml`.
- **`25565` is the only published port.** Everything else reaches the outside world
  through Caddy and the Cloudflare tunnel.
- **The four server definitions are in-tree, not submodules.** `src/lobby`,
  `src/onboarding`, `src/project-0` and `src/project-1` were git submodules pointing at
  repositories under the IlliniRedstoneComputing organization, and were flattened into
  this repository. There is nothing to initialize and no gitlink to bump. Those remotes
  still hold the pre-flattening history; do not re-add them as submodules.

## MCHPRS permission constraints

MCHPRS reads the LuckPerms database directly rather than using the plugin, and its
implementation is limited in three ways that constrain how permissions are written:

1. **Never write a node that is a strict prefix of another queried node.**
   `PermissionNode::matches` iterates the queried string's segments while indexing the
   stored node's path, so a stored `mchprs.command` checked against a queried
   `mchprs.command.foo` panics with an index-out-of-bounds. Use exact keys or explicit
   `*` wildcards.
2. **Only `global` and `mchprs` server contexts are visible to it.**
3. **Group membership must be an explicit `group.<name>` node on the user.** MCHPRS
   resolves inheritance through `group.`-prefixed nodes and never consults the
   `luckperms_players` primary-group table. A player whose only membership is the
   auto-assigned `default` group therefore has no stored node at all — see item 7 above
   for why that is not a defect in this constraint.

MCHPRS also has no messaging support; it rebuilds its cache per player on join, so
permission changes take effect on relog rather than needing a restart.

## WebDAV constraints

- The WebDAV service is deliberately a **single service account with full CRUD** over the
  whole volume. User management and per-directory permissions belong to a separate
  administration service that talks to this one over a single connection. Do not add
  multi-user support here.
- Serving under `/files` requires all three of: `prefix: /files` in the WebDAV config,
  Caddy `handle` (**not** `handle_path` — the prefix must reach the server), and a
  `Destination` header rewrite. Without the rewrite every `COPY` and `MOVE` fails.

## References

Sources consulted when verifying the behaviors above.

- [hacdias/webdav — configuration and subpath serving](https://github.com/hacdias/webdav)
- [LuckPerms REST API](https://github.com/LuckPerms/rest-api)
- [LuckPerms `EnvironmentVariableConfigAdapter`](https://github.com/LuckPerms/LuckPerms/blob/master/common/src/main/java/me/lucko/luckperms/common/config/generic/adapter/EnvironmentVariableConfigAdapter.java)
- [LuckPerms `HeartbeatHttpServer`](https://github.com/LuckPerms/LuckPerms/blob/master/standalone/app/src/main/java/me/lucko/luckperms/standalone/app/utils/HeartbeatHttpServer.java)
- [LuckPerms standalone Dockerfile (declares the healthcheck)](https://github.com/LuckPerms/LuckPerms/blob/master/standalone/docker/Dockerfile)
- [MCHPRS permissions module](https://github.com/MCHPR/MCHPRS/blob/master/crates/core/src/permissions/mod.rs)
- [itzg/docker-mc-proxy — healthcheck and `health.sh`](https://github.com/itzg/docker-mc-proxy)
- [Cloudflare Tunnel configuration file](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/configuration-file/)
- [cloudflared#1029 — `--config` is ignored when `--token` is used](https://github.com/cloudflare/cloudflared/issues/1029)
- [cloudflared#563 — ingress cannot rewrite the origin path](https://github.com/cloudflare/cloudflared/issues/563)
- [Compose `env_file` `required` attribute](https://docs.docker.com/reference/compose-file/services/#env_file)

## Further reading

- [`README.md`](README.md) — setup, architecture, and operations
- [`docs/api.md`](docs/api.md) — the HTTP surface exposed to remote administration tools
- [`docs/superpowers/specs/`](docs/superpowers/specs/) — design specifications

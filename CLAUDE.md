# CLAUDE.md

Guidance for Claude Code working in this repository.

`compose.yml` is the live definition. **`compose-old.yml` is historical — do not edit it
and do not treat it as current intent.**

## Stop — eight things that look broken and are not

Each has been verified against upstream source, measured against the running stack, or
confirmed with the maintainer. Do not "fix" them. Full evidence in
[`AGENTS.md`](AGENTS.md), and for **items 1-5** also in Appendix B of
[`docs/superpowers/specs/2026-09-22-compose-orchestration-completion-design.md`](docs/superpowers/specs/2026-09-22-compose-orchestration-completion-design.md).
Items 6 to 8 postdate that appendix; their measurements are in `AGENTS.md` only.

1. **`luckperms-standalone`'s healthcheck must stay overridden, and 3001 is the right
   port.** 3001 is the standalone heartbeat server, separate from the REST API's 8080.
   Do not delete the override to inherit the base image's — the base greps `"up":true`
   but the endpoint reports `"healthy":true`, so inheriting it leaves the container
   permanently unhealthy and `luckperms-init` never starts.
2. **`velocity` needs no healthcheck added.** It inherits one from `itzg/mc-proxy`
   because `src/velocity/Dockerfile` declares no `HEALTHCHECK` of its own — **not**
   because it overrides only `CMD`. Inheritance is independent of how `CMD` or
   `ENTRYPOINT` are overridden: `lobby`, `onboarding` and `survival` all replace
   `ENTRYPOINT` outright and still report the base `mc-health` check.
3. **`mchprs` takes a bare hostname — never add `:3306`.** It passes `host` to
   `OptsBuilder::ip_or_hostname()`, which defaults the port.
4. **`lobby` and `onboarding` overwrite `world/` every restart on purpose.** Those worlds
   are code artifacts published by rebuilding the image. Only `lobby` matches that today
   — it runs adventure mode with its world committed, while `onboarding` ships an empty
   world and runs survival. Read item 4 of [`AGENTS.md`](AGENTS.md) before committing a
   world into `src/onboarding`.
5. **`backup` covers `survival`, `project-0`, `project-1` and `mchprs`, and is opt-in.**
   `lobby` is restored from its image and `velocity` accrues nothing. The service
   declares `profiles: [backup]`, so a bare `up -d` does not start it — unconfigured it
   schedules a daily run with nowhere to write while holding the power to stop every
   server. `onboarding` is excluded for a slightly different reason than `lobby` — its
   world is a disposable placeholder rather than an image-restored artifact — settled by
   the maintainer and recorded in item 5 of [`AGENTS.md`](AGENTS.md), which also records
   why `mchprs` was added to the set.
6. **The shared data volume is governed by ownership, not by world-writability, and
   `mchprs`'s `user: "1000:1000"` is load-bearing.** Everything that mounts
   `managed-files` runs as uid 1000; `mchprs` is the only image that does not do so on
   its own, so dropping that key makes it write as root and WebDAV can no longer edit
   any mchprs file. Do not restore the old `chmod -R 777` either. Item 6 of
   [`AGENTS.md`](AGENTS.md) has the measurements, including why `o=` is not a durable
   promise about readability.
7. **A `default`-only player having no stored `group.default` node is not a bug in the
   MCHPRS group-membership constraint.** LuckPerms does not persist a user whose only
   membership is the auto-assigned `default` group, so MCHPRS sees that player in no
   group — while `GET /user/{id}` still reports `group.default` for them, so the API view
   is not evidence the node is stored. Item 7 of [`AGENTS.md`](AGENTS.md) has the
   measurement.
8. **The game servers have no `stdin_open`/`tty`, and `ops` reaches Docker only through
   `docker-proxy`, on purpose.** Consoles go through mc-server-runner's websocket. A TTY
   would merge stderr into stdout in the logs, and a direct socket mount would give an
   internet-reachable service root on the host. `WEBSOCKET_ALLOWED_ORIGINS=http://ops`
   is required: mc-server-runner rejects a missing `Origin`. `mchprs` has no console
   because MCHPRS reads no stdin. Item 8 of [`AGENTS.md`](AGENTS.md).

## Full guidance

@AGENTS.md

## Agent skills

### Issue tracker

Issues and specs live in this repo's GitHub Issues, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The five default triage labels, each label string equal to its role name. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one root `CONTEXT.md` plus `docs/adr/`, both created lazily. See `docs/agents/domain.md`.

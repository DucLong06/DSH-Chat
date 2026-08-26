# ChatDSH

Multi-user [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) — several
people using the real dsh Web UI at the same time, each in their own container, behind one
login page.

dsh itself has no accounts and binds to loopback on purpose: its API can execute code, so it
must never be exposed. ChatDSH does not change that. It puts an authenticating proxy in front
and gives every account its own isolated harness.

```
Browser ─▶ Caddy ─┬─ /login, /admin ──────────────▶ hub          (login page, admin panel)
                  │
                  └─ everything else
                       ├─ strip client Remote-User
                       ├─ forward_auth ──▶ hub /auth  → 302 /login, or 200 + Remote-User
                       └─ Sablier wakes dsh-<user> ──▶ dsh-<user>:3080

hub      creates containers/volumes/networks, writes Caddy routes  (has the Docker socket)
Sablier  starts a workspace on request, stops it when idle       (socket, read-only)
dsh-*    one per account, no socket, no published port, read-only rootfs, all caps dropped
```

Every account also gets its **own Docker network**, joined by nothing but that account's
container and Caddy. On a shared network any agent could `curl dsh-someone-else:3080` —
and dsh has no authentication and executes code — so one user could take over another's
workspace, and reach the hub and Sablier control APIs besides. Per-user networks make the
authenticated proxy the only way in. Outbound internet still works, because the agent needs
to reach the model API.

Each account owns two volumes that outlive its container:

| volume | mounted at | holds |
|---|---|---|
| `dsh-home-<user>` | `/home/node/.dsh` | sessions, settings, credentials, plugins |
| `dsh-ws-<user>` | `/workspace` | the files the agent works on |

Stopping a workspace never touches them, so an idle account costs nothing but disk.

## Run it locally

```bash
cp .env.example .env      # then set ADMIN_PASSWORD
docker build -t chatdsh/dsh:0.1.1-rc.2 dsh/
docker compose up -d --build
```

Open **http://localhost:8080** and sign in as `admin`.

Use `localhost`, not the machine's LAN IP. The dsh frontend calls `crypto.randomUUID()`, which
browsers only expose in a secure context — `localhost` counts as one, `http://192.168.x.x`
does not, and the UI will fail there. Over a real domain, Caddy's HTTPS takes care of it.

### Check it end to end

```bash
./scripts/smoke-test.sh
```

Creates throwaway accounts and verifies, in order: anonymous requests are redirected, an admin
can provision accounts, a user gets the real dsh UI, users cannot see each other's files, a
forged `Remote-User` header is rejected, non-admins get 403 on `/admin`, idle workspaces stop
and come back with their data, nothing but Caddy is published, backup/restore round-trips, an
account provisioned *while a key is configured* boots, and one user's agent cannot reach
another user's workspace, the hub, or Sablier.

It takes about five minutes — most of it waiting out `SESSION_DURATION` to watch a workspace
get stopped and revived.

### What still needs a human

Sign in as a normal user and send one message. That needs a real API key (below) and a browser,
so the script cannot do it:

- the sidebar lists sessions, and they are still there after the workspace has been idle;
- a bash command from the agent runs inside that user's container only;
- the directory picker shows `/workspace` and nothing above it.

## Accounts

`/admin` is the whole interface — there is no CLI step and nothing to SSH in for.

- **Add an account.** Username and password. This creates the volumes, seeds settings, creates
  the container and writes the Caddy route. The workspace itself starts on the user's first
  request, which takes a few seconds behind a waiting page.
- **Reset a password.** Does not touch the workspace.
- **Delete an account.** Removes the login, container and route. Tick *also delete data* to
  destroy the volumes too — that is irreversible, and it is the only thing here that is.

Usernames become container names and hostnames, so they are `[a-z][a-z0-9-]{1,30}`.

## API keys

One key per provider, shared by every account, set in `/admin` → *Model provider keys*.
DeepSeek, OpenAI and Anthropic have fixed entries; the *Custom* slot takes any
OpenAI-compatible endpoint (base URL + model id).

A key is never written into a user's volume. It is injected into the container as an
environment variable, and the seeded `settings.yaml` points at that variable:

```yaml
llm-pi-ai:
  providers:
    deepseek:
      apiKeyEnv: DSH_KEY_DEEPSEEK
```

That is the whole entry for a provider dsh's catalog already ships. The endpoint and the
model list come from the catalog, and naming `models:` here would *replace* that list —
pinning everyone to whatever was hardcoded and going stale at the next model release. Only
the *Custom* slot describes itself, because nothing else knows it:

```yaml
    custom:
      apiKeyEnv: DSH_KEY_CUSTOM
      api: openai-completions
      baseURL: https://gateway.example/v1
      models:
        - id: my-model
```

Because environment variables are fixed when a container is created, saving a key **re-creates
every workspace**. Both volumes are kept, so sessions and files survive; anyone mid-request
just reloads. Users can still override the shared key in *Settings → Models* inside their own
harness — that lives in their volume and the hub never overwrites an existing `settings.yaml`.

You can also pre-fill keys through `DSH_KEY_*` in `.env`; those are read only while the
corresponding key is still unset in the admin store.

## Backups

```bash
./scripts/backup.sh alice              # -> backups/alice-<stamp>.tgz
./scripts/restore.sh alice backups/alice-20260825-160000.tgz
```

Both volumes go into one archive. `restore.sh` stops the container first and starts it again
afterwards if it was running.

## The image

`dsh/Dockerfile` builds the per-user runtime from the official npm package rather than pulling
a community image: the only thing to trust is `@deepseek-ai/dsh` itself, the tools the agent
can reach are an explicit list, and there is no Chromium or VNC desktop in it (572 MB against
1.6 GB for `runzhliu/deepseek-harness`, which also works — set `DSH_IMAGE` if you prefer it).

Binding to `0.0.0.0` inside the container uses dsh's own `--patch` mechanism
(`dsh/web.patch.yml`, five lines targeting the official `@deepseek-ai/dsh-host-webserver`
plugin). Nothing is patched at the source level. The container still publishes no port to the
host; Caddy on the internal network is the only way in.

To move to a new dsh release, change `DSH_VERSION` and rebuild:

```bash
docker build --build-arg DSH_VERSION=0.1.1-rc.3 -t chatdsh/dsh:0.1.1-rc.3 dsh/
```

Then point `DSH_IMAGE` at the new tag and save the keys page once to re-create the workspaces.
dsh is a developer preview and breaks compatibility between releases — try a throwaway account
before moving everyone.

## When a workspace will not start

`docker logs dsh-<user>` is the first place to look. Two failures account for
almost everything:

- **`ENOSPC: System limit for number of file watchers reached`** — the host's
  inotify budget, not disk space. Workspaces run as uid 1000 with no user-namespace
  remapping, so they all draw on the same per-uid budget as everything else running
  as that uid. Raise it:
  `sudo sysctl -w fs.inotify.max_user_instances=1024` (see [DEPLOY.md](DEPLOY.md)
  for the persistent version). This is the one piece of host tuning ChatDSH
  genuinely requires.
- **`EACCES: permission denied, mkdir '/home/node/.dsh/profiles/node_modules'`** —
  the volume was populated before dsh could seed it, so it is root-owned and empty
  bar one file. Delete that user's home volume and re-create the account.

## Security notes

- **The hub holds the Docker socket, which is root on the host.** It is the spawner, so it
  needs it. Anyone who can reach the hub as an admin can create containers; treat the admin
  password accordingly. User containers never get the socket.
- **Sablier's socket is mounted read-only** — it only starts and stops containers.
- **Caddy strips any client-supplied `Remote-User`** before calling the hub, so the header the
  routes match on can only come from the hub's own auth response. The Caddyfile wraps that in
  an explicit `route` block: Caddy otherwise re-orders directives and would run the strip
  *after* the auth, deleting the header it is supposed to protect.
- **Each workspace sits on its own Docker network** — see the diagram above. Caddy is the only
  other member.
- **Changing a password invalidates that account's existing sessions.** The cookie is signed
  over a fingerprint of the password hash, so resetting the password of a compromised account
  actually locks the intruder out.
- **Agents have unrestricted outbound network access.** They need it to reach the model API,
  and nothing stops an agent from calling anything else. Locking that down means an internal
  network plus an egress allowlist — not done here.
- **Sessions are a signed cookie.** Set `SESSION_SECRET` in production; without it the hub
  generates one at startup and every restart signs everyone out.

## Going to a server

```bash
cp .env.server.example .env    # fill in the four <...> slots
./scripts/deploy.sh            # checks, builds, starts, waits
```

[DEPLOY.md](DEPLOY.md) is the walkthrough behind those two lines. The differences from a local run are the listen address, TLS, real secrets,
a longer idle timeout — and one piece of host tuning (inotify) that is genuinely required.

A server with only an IP and no domain works too: `SITE_ADDRESS=https://<ip>` with
`CADDY_TLS=tls internal`. Plain HTTP over an IP does not, and fails in a way that looks like a
dsh bug rather than a TLS one.

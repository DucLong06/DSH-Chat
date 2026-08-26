# Deploying ChatDSH to a server

Written for Ubuntu 24.04 with a public IP. Everything below assumes the local stack already
passes `./scripts/smoke-test.sh` — the only differences in production are the listen address,
TLS, and the secrets.

## 1. Host

```bash
# Docker Engine + compose plugin
curl -fsSL https://get.docker.com | sh

sudo ufw allow 22/tcp
sudo ufw allow 80/tcp      # ACME challenge + redirect to HTTPS
sudo ufw allow 443/tcp
sudo ufw enable
```

### inotify limits (required, not optional)

dsh watches its profile directory. Workspaces run as uid 1000 and there is no
user-namespace remapping, so every workspace draws on the **host's** per-uid
inotify budget — the default `max_user_instances` of 128 is exhausted by a
handful of concurrent workspaces plus whatever else runs as that uid. A
workspace that hits the ceiling dies at startup with
`ENOSPC: System limit for number of file watchers reached`, which reads like a
disk problem and is not one.

```bash
sudo tee /etc/sysctl.d/60-chatdsh.conf >/dev/null <<'EOF'
fs.inotify.max_user_instances = 1024
fs.inotify.max_user_watches   = 524288
EOF
sudo sysctl --system
```

Budget roughly 8 inotify instances per concurrent workspace and leave headroom.

Do not open 3080 or 8080. Nothing needs them: user containers publish no ports at all, and the
hub is only reachable through Caddy on the internal Docker network.

Size the box by concurrent users, not by accounts. Each *running* workspace is capped at
`USER_MEMORY` (1 GB by default) and idle ones are stopped, so 20 accounts with 5 people online
needs roughly 5 GB plus about 1 GB for the host and the three service containers. Disk is the
per-account cost that does not go away: the image is 572 MB once, plus each account's volumes.

## 2. How it will be reached

**With a domain (recommended).** An `A` record for `chat.example.com` pointing at the
server's IP. Let it resolve *before* the first `docker compose up`, or Caddy's certificate
request fails and backs off for a while.

**With only an IP.** This works, with one wrinkle: the dsh frontend calls
`crypto.randomUUID()`, which browsers only expose in a secure context. Plain HTTP over an IP
is not one, so the UI breaks in a way that looks like a dsh bug. A self-signed certificate is
a secure context, so set `SITE_ADDRESS=https://<ip>` and `CADDY_TLS=tls internal`. Every user
clicks through one browser warning on first visit. Move to a domain before handing accounts
to people who will not understand that warning.

## 3. Configure

```bash
git clone https://github.com/DucLong06/DSH-Chat.git chatdsh && cd chatdsh
cp .env.server.example .env
nano .env          # four <...> slots to fill in
```

`.env.server.example` is a production template — it carries the domain/IP choice above, the
`SESSION_SECRET` you must generate (`openssl rand -hex 32`), a real `ADMIN_PASSWORD`, and
`SESSION_DURATION=30m` instead of the 2m used for local testing.

Leave every `DSH_KEY_*` empty and set the keys in `/admin` after the first login: they land in
the hub's database instead of a file on disk.

If this server can only reach the internet through a proxy, set `USER_HTTP_PROXY` as well —
without it agents cannot reach any model API, and the failure carries no useful error.

## 4. Bring it up

```bash
./scripts/deploy.sh
```

It checks the things that otherwise fail later and confusingly — Docker usable, inotify raised,
no `<...>` left in `.env`, `SESSION_SECRET` present, `ADMIN_PASSWORD` changed, the domain
actually resolving — then builds the workspace image, starts the stack, and waits for it to be
healthy. `./scripts/deploy.sh --check` runs the checks and changes nothing.

Re-running it is also the upgrade path: pull, run it again.

The long steps are the first two builds. The workspace image is ~570 MB and Caddy is compiled
from source with the Sablier plugin, so expect a few minutes on a small box.

Then open the site, sign in as the admin, set the provider keys, and create the accounts.

If Caddy loops on the certificate: the DNS record has not propagated, or port 80 is not
reachable from outside. Both are visible in `docker compose logs caddy`.

## 5. Verify on the server

```bash
BASE_URL=https://chat.example.com SESSION_DURATION=30m ./scripts/smoke-test.sh
```

Step 8 waits out the idle window, so with `SESSION_DURATION=30m` this run takes over half an
hour. To check everything else quickly, run it with `SESSION_DURATION=2m` against a stack
temporarily configured that way, or accept the one failure and confirm auto-stop by hand:

```bash
docker ps --filter name=dsh-        # a workspace nobody has touched for 30m disappears
```

Also confirm from outside the host that only 80 and 443 answer:

```bash
nmap -Pn chat.example.com
```

## 6. Operating it

**Backups.** The volumes are the only state that matters. Nightly, per account:

```bash
0 3 * * * cd /opt/chatdsh && for u in alice bob; do ./scripts/backup.sh "$u"; done
```

Copy `backups/` off the machine — a backup on the same disk is not a backup. Restoring is
`./scripts/restore.sh <user> <archive>`.

The hub's own database (`hub-data` volume, accounts and keys) is worth backing up too:

```bash
docker run --rm -v chatdsh_hub-data:/d -v "$PWD/backups:/b" \
    --entrypoint sh chatdsh/dsh:0.1.1-rc.2 -c 'tar czf /b/hub-$(date +%F).tgz -C /d .'
```

**Upgrading dsh.** Build the new tag, point `DSH_IMAGE` at it, create a throwaway account and
check it works before saving the keys page (which re-creates everyone's container).

**Reading logs.** `docker compose logs hub` for provisioning and auth,
`docker logs dsh-<user>` for one user's harness.

## What this deployment does not do

Worth knowing before you hand out accounts:

- **Agents can reach the whole internet.** They need the model API; nothing restricts the rest.
  A user's agent can `curl` anything the server can. Containing that means an internal network
  plus an egress allowlist.
- **The hub has the Docker socket**, which is equivalent to root on the host. An admin account
  is therefore as powerful as the host. Give admin to as few people as possible and use a
  strong password.
- **No 2FA, no SSO, no password self-service.** Passwords are set by an admin. Moving to
  Authelia or Authentik means swapping `forward_auth` to point at it and reading its
  `Remote-User` header — the per-user routes stay as they are.
- **No rate limiting or per-user cost accounting.** One shared key means one shared bill; the
  provider dashboard cannot tell your users apart.
- **Single host.** Sablier and the hub both talk to a local Docker socket.

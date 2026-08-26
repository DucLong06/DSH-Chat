"""Turns a user account into a running workspace.

Everything that touches Docker or Caddy lives here:

    create_user   volumes + seeded settings + container + Caddy route
    delete_user   the reverse, optionally destroying the data
    apply_keys    re-create every container so new API keys take effect
"""

import io
import os
import re
import tarfile
import time
import textwrap
from typing import Optional

import docker
import yaml

from . import config, store

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")

_client: Optional[docker.DockerClient] = None


def client() -> docker.DockerClient:
    global _client
    if _client is None:
        _client = docker.from_env()
    return _client


class ProvisionError(Exception):
    """Something went wrong that the admin should see verbatim."""


def validate_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not NAME_RE.match(name):
        raise ProvisionError(
            "Username must be 2-31 characters, start with a letter, and contain "
            "only lowercase letters, digits and hyphens."
        )
    return name


def container_name(name: str) -> str:
    return f"dsh-{name}"


def home_volume(name: str) -> str:
    return f"dsh-home-{name}"


def ws_volume(name: str) -> str:
    return f"dsh-ws-{name}"


def user_network(name: str) -> str:
    return f"dshnet-{name}"


def ensure_user_network(name: str):
    """One Docker network per account, joined only by that user's container
    and by Caddy.

    A single shared network would put every workspace one `curl dsh-bob:3080`
    away from every other: dsh has no authentication and its API executes code,
    so any user's agent could take over any other user's workspace, and reach
    the hub and Sablier control APIs besides. Per-user networks make the
    authenticated proxy the only path in.
    """
    net_name = user_network(name)
    try:
        net = client().networks.get(net_name)
    except docker.errors.NotFound:
        net = client().networks.create(
            net_name, driver="bridge", labels={"chatdsh.user": name}
        )

    # Caddy has to be on it to reach the container by name.
    try:
        caddy = client().containers.get(config.CADDY_CONTAINER)
    except docker.errors.NotFound:
        raise ProvisionError(
            f"Caddy container '{config.CADDY_CONTAINER}' not found; cannot attach the network."
        )
    net.reload()
    if caddy.id not in {c.id for c in net.containers}:
        net.connect(caddy)
    return net


def reattach_missing_networks(names: list[str]) -> list[str]:
    """Re-join Caddy to any user network it has fallen off.

    Caddy loses every attachment when its container is re-created, and the
    symptom is invisible: Sablier still answers with its waiting page, HTTP 200,
    so the user waits forever on a screen that says everything is fine. One
    Docker call in the common case, which is why this is cheap to poll.
    """
    try:
        caddy = client().containers.get(config.CADDY_CONTAINER)
    except docker.errors.NotFound:
        return []
    attached = set(caddy.attrs.get("NetworkSettings", {}).get("Networks", {}))

    fixed = []
    for name in names:
        if user_network(name) in attached:
            continue
        try:
            ensure_user_network(name)
            fixed.append(name)
        except Exception:  # noqa: BLE001 - a later pass will retry
            pass
    return fixed


def remove_user_network(name: str) -> None:
    try:
        net = client().networks.get(user_network(name))
    except docker.errors.NotFound:
        return
    try:
        net.disconnect(client().containers.get(config.CADDY_CONTAINER), force=True)
    except (docker.errors.NotFound, docker.errors.APIError):
        pass
    try:
        net.remove()
    except docker.errors.APIError:
        pass


# ── provider keys ───────────────────────────────────────────────────────────

def key_setting(provider_id: str) -> str:
    return f"key:{provider_id}"


def enabled_providers() -> list[dict]:
    """Providers the admin has supplied a key for."""
    out = []
    for p in config.PROVIDERS:
        if not store.get_setting(key_setting(p["id"])).strip():
            continue
        if p["custom"]:
            # A custom endpoint is unusable without a URL and a model id.
            if not store.get_setting("custom:base_url").strip():
                continue
            if not store.get_setting("custom:model").strip():
                continue
        out.append(p)
    return out


def container_env(name: str) -> dict[str, str]:
    env = {"DSH_HOME": "/home/node/.dsh", "DSH_USER": name}
    for p in enabled_providers():
        env[p["key_env"]] = store.get_setting(key_setting(p["id"]))
    if config.USER_HTTP_PROXY:
        env.update(
            {
                "HTTP_PROXY": config.USER_HTTP_PROXY,
                "HTTPS_PROXY": config.USER_HTTP_PROXY,
                "http_proxy": config.USER_HTTP_PROXY,
                "https_proxy": config.USER_HTTP_PROXY,
                "NO_PROXY": config.USER_NO_PROXY,
                "no_proxy": config.USER_NO_PROXY,
            }
        )
    return env


def settings_yaml() -> str:
    """The `settings.yaml` seeded into each user's DSH_HOME.

    Keys are referenced by environment variable name (`apiKeyEnv`), never
    written into the file, so the volume never holds a secret and rotating a
    key is just a container re-create.
    """
    providers: dict[str, dict] = {}
    for p in enabled_providers():
        entry: dict = {"apiKeyEnv": p["key_env"]}
        if p["custom"]:
            entry["api"] = p["api"]
            entry["baseURL"] = store.get_setting("custom:base_url")
            entry["models"] = [{"id": store.get_setting("custom:model")}]
        providers[p["id"]] = entry

    if not providers:
        return ""
    return yaml.safe_dump({"llm-pi-ai": {"providers": providers}}, sort_keys=False)


def seed_settings(name: str) -> None:
    """Write settings.yaml into the user's DSH_HOME volume.

    Uses a short-lived helper container because the volume is only reachable
    from inside Docker. Never overwrites a settings.yaml the user has already
    customised through the UI.
    """
    content = settings_yaml()
    if not content:
        return

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        data = content.encode()
        info = tarfile.TarInfo("settings.yaml")
        info.size = len(data)
        info.mode = 0o600
        # dsh runs as uid 1000 inside the container; the daemon preserves these
        # when it extracts the archive, so no chown pass is needed.
        info.uid = info.gid = 1000
        tar.addfile(info, io.BytesIO(data))
    buf.seek(0)

    # The helper mounts the volume at the *same* path the real container uses,
    # and is actually started (it runs /bin/true and exits). Both matter:
    # Docker seeds an empty named volume from the image directory it is mounted
    # over, and only when a container using it starts. Mounting it somewhere
    # else — or never starting — leaves a root-owned volume holding nothing but
    # this file, and dsh then dies with EACCES on its own profile directory.
    helper = client().containers.create(
        config.DSH_IMAGE,
        entrypoint=["/bin/true"],
        mounts=[
            docker.types.Mount(
                target="/home/node/.dsh", source=home_volume(name), type="volume"
            )
        ],
        network_mode="none",
    )
    try:
        helper.start()
        helper.wait(timeout=60)
        try:
            helper.get_archive("/home/node/.dsh/settings.yaml")
            return  # user already has settings; never clobber them
        except docker.errors.NotFound:
            pass
        helper.put_archive("/home/node/.dsh", buf.getvalue())
    finally:
        helper.remove(force=True)


# ── Caddy ───────────────────────────────────────────────────────────────────

def snippet_path(name: str) -> str:
    return f"{config.CADDY_USERS_DIR}/{name}.caddy"


def write_caddy_snippet(name: str) -> None:
    snippet = textwrap.dedent(
        f"""\
        @{name} header Remote-User {name}
        route @{name} {{
        \tsablier {config.SABLIER_URL} {{
        \t\tnames {container_name(name)}
        \t\tsession_duration {config.SESSION_DURATION}
        \t\tdynamic {{
        \t\t\tdisplay_name "Starting {name}'s workspace"
        \t\t\trefresh_frequency 2s
        \t\t}}
        \t}}
        \treverse_proxy {container_name(name)}:3080
        }}
        """
    )
    with open(snippet_path(name), "w") as fh:
        fh.write(snippet)


def remove_caddy_snippet(name: str) -> None:
    try:
        os.remove(snippet_path(name))
    except FileNotFoundError:
        pass


def reload_caddy(attempts: int = 5) -> None:
    """Apply the current snippet files.

    Retried because the hub can come up while Caddy is still starting, and the
    very first reload happens during bootstrap.
    """
    last = ""
    for attempt in range(attempts):
        try:
            caddy = client().containers.get(config.CADDY_CONTAINER)
            result = caddy.exec_run(
                ["caddy", "reload", "--config", "/etc/caddy/Caddyfile"], workdir="/etc/caddy"
            )
            if result.exit_code == 0:
                return
            last = result.output.decode(errors="replace").strip()
        except docker.errors.NotFound:
            last = f"Caddy container '{config.CADDY_CONTAINER}' not found"
        except docker.errors.APIError as exc:
            last = str(exc)
        if attempt < attempts - 1:
            time.sleep(2)
    raise ProvisionError(f"Caddy did not accept the new configuration: {last}")


# ── containers ──────────────────────────────────────────────────────────────

def create_container(name: str) -> None:
    """Create (but do not start) the user's dsh container.

    Sablier starts it on the first request and stops it after SESSION_DURATION
    of inactivity; the volumes outlive both.
    """
    client().volumes.create(home_volume(name))
    client().volumes.create(ws_volume(name))
    seed_settings(name)
    ensure_user_network(name)

    client().containers.create(
        config.DSH_IMAGE,
        name=container_name(name),
        hostname=container_name(name),
        network=user_network(name),
        labels={"sablier.enable": "true", "sablier.group": name, "chatdsh.user": name},
        environment=container_env(name),
        mounts=[
            docker.types.Mount(
                target="/home/node/.dsh", source=home_volume(name), type="volume"
            ),
            docker.types.Mount(
                target="/workspace", source=ws_volume(name), type="volume"
            ),
        ],
        working_dir="/workspace",
        mem_limit=config.USER_MEMORY,
        nano_cpus=int(config.USER_CPUS * 1_000_000_000),
        pids_limit=512,
        shm_size="1g",
        read_only=True,
        tmpfs={"/tmp": "rw,exec,size=512m"},
        cap_drop=["ALL"],
        security_opt=["no-new-privileges"],
        restart_policy={"Name": "no"},
        # No ports published: the only way in is Caddy, on the internal network.
    )


def remove_container(name: str) -> None:
    try:
        client().containers.get(container_name(name)).remove(force=True)
    except docker.errors.NotFound:
        pass


def ensure_container_isolated(name: str) -> bool:
    """Make sure the user's container exists and sits on its own network.

    Re-creates it when it does not — an account provisioned before per-user
    networks existed is still on the shared one, and moving it is the whole
    point. Both volumes are kept, so nothing the user owns is lost.
    """
    try:
        container = client().containers.get(container_name(name))
    except docker.errors.NotFound:
        create_container(name)
        return True

    attached = set(container.attrs.get("NetworkSettings", {}).get("Networks", {}))
    if attached == {user_network(name)}:
        return False
    remove_container(name)
    create_container(name)
    return True


def container_status(name: str) -> str:
    try:
        return client().containers.get(container_name(name)).status
    except docker.errors.NotFound:
        return "missing"
    except docker.errors.APIError:
        return "unknown"


# ── top-level operations ────────────────────────────────────────────────────

def create_user(name: str, password: str, is_admin: bool = False) -> None:
    name = validate_name(name)
    if store.get_user(name) is not None:
        raise ProvisionError(f"User '{name}' already exists.")
    if not password:
        raise ProvisionError("Password must not be empty.")

    # A container left over from a half-finished delete would make create fail.
    remove_container(name)

    store.add_user(name, password, is_admin=is_admin)
    try:
        create_container(name)
        write_caddy_snippet(name)
        reload_caddy()
    except Exception:
        # Do not leave an account that cannot reach a workspace.
        store.delete_user(name)
        remove_container(name)
        remove_caddy_snippet(name)
        raise


def delete_user(name: str, purge: bool = False) -> None:
    store.delete_user(name)
    remove_container(name)
    remove_user_network(name)
    remove_caddy_snippet(name)
    if purge:
        for vol in (home_volume(name), ws_volume(name)):
            try:
                client().volumes.get(vol).remove(force=True)
            except docker.errors.NotFound:
                pass
    reload_caddy()


def apply_keys() -> int:
    """Re-create every user container so it picks up the current API keys.

    Environment variables are fixed when a container is created, so a key change
    means a re-create. Both volumes are untouched, so sessions, settings and
    files survive.
    """
    count = 0
    for row in store.list_users():
        name = row["name"]
        remove_container(name)
        seed_settings(name)
        create_container(name)
        count += 1
    return count

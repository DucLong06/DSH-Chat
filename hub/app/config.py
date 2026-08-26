"""Environment-backed configuration for the hub."""

import os
import secrets

# Where per-user state lives on the hub's own volume.
DATA_DIR = os.environ.get("HUB_DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "hub.db")

# Directory the hub writes per-user Caddy snippets into. Shared with the Caddy
# container as a bind mount (read-only on Caddy's side).
CADDY_USERS_DIR = os.environ.get("CADDY_USERS_DIR", "/caddy-users")
CADDY_CONTAINER = os.environ.get("CADDY_CONTAINER", "chatdsh-caddy")

DSH_IMAGE = os.environ.get("DSH_IMAGE", "runzhliu/deepseek-harness:0.1.1-rc.2")
DSH_NETWORK = os.environ.get("DSH_NETWORK", "dshnet")
SABLIER_URL = os.environ.get("SABLIER_URL", "http://sablier:10000")
SESSION_DURATION = os.environ.get("SESSION_DURATION", "10m")

# Egress proxy for the workspaces themselves. Containers the hub creates through
# the Docker API do NOT inherit the proxy settings the docker CLI injects, so on
# a network where the only way out is a proxy an agent would silently fail to
# reach any model API. Empty means direct egress.
USER_HTTP_PROXY = os.environ.get("USER_HTTP_PROXY", "").strip()
USER_NO_PROXY = os.environ.get("USER_NO_PROXY", "localhost,127.0.0.1").strip()

USER_MEMORY = os.environ.get("USER_MEMORY", "1g")
USER_CPUS = float(os.environ.get("USER_CPUS", "1"))

# How often the hub checks that Caddy is still attached to every user network.
RECONCILE_INTERVAL = int(os.environ.get("RECONCILE_INTERVAL", "30"))

ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "changeme")

COOKIE_NAME = "chatdsh_session"
# Sessions last a week; the cookie is the only login state.
SESSION_MAX_AGE = int(os.environ.get("SESSION_MAX_AGE", str(7 * 24 * 3600)))

# A real domain in SITE_ADDRESS means Caddy is terminating TLS, so the cookie
# can be marked Secure. ":8080" (local) means plain HTTP and it cannot be.
SITE_ADDRESS = os.environ.get("SITE_ADDRESS", ":8080")
IS_HTTPS = not SITE_ADDRESS.lstrip().startswith(":")


def session_secret() -> str:
    """Signing key for session cookies.

    A generated key is fine for local use — it just logs everyone out on
    restart. Production should set SESSION_SECRET explicitly.
    """
    env = os.environ.get("SESSION_SECRET", "").strip()
    if env:
        return env
    generated = secrets.token_hex(32)
    print(
        "[hub] SESSION_SECRET is not set; generated an ephemeral one. "
        "Every restart will invalidate all sessions. Set SESSION_SECRET in "
        ".env for anything long-lived.",
        flush=True,
    )
    return generated


# Provider slots the admin can fill in. `key_env` is the environment variable
# injected into every user container; the user's settings.yaml points at it
# through `apiKeyEnv`, so the secret never has to be written into the volume.
#
# The first three are ids dsh's own catalog ships, so their entries carry
# nothing but the credential reference: the catalog already knows the endpoint
# and the model list, and a `models:` list in settings.yaml would *replace* that
# list wholesale — pinning users to whatever we hardcoded here and going stale
# with every model release.
PROVIDERS = [
    {"id": "deepseek", "label": "DeepSeek", "key_env": "DSH_KEY_DEEPSEEK", "custom": False},
    {"id": "openai", "label": "OpenAI", "key_env": "DSH_KEY_OPENAI", "custom": False},
    {"id": "anthropic", "label": "Anthropic", "key_env": "DSH_KEY_ANTHROPIC", "custom": False},
    # Not in the catalog, so this one has to describe itself: protocol, endpoint
    # and at least one model id, all supplied by the admin.
    {
        "id": "custom",
        "label": "Custom (OpenAI-compatible)",
        "key_env": "DSH_KEY_CUSTOM",
        "api": "openai-completions",
        "custom": True,
    },
]

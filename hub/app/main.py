"""ChatDSH hub: login, admin panel, and the forward_auth endpoint for Caddy."""

import hashlib
import os
import secrets
import threading
import time
from typing import Optional
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from . import config, provisioner, store

BASE_DIR = os.path.dirname(__file__)

app = FastAPI(title="ChatDSH hub", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/_hub/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

_serializer = URLSafeTimedSerializer(config.session_secret(), salt="chatdsh-session")


# ── session helpers ─────────────────────────────────────────────────────────

def session_fingerprint(pw_hash: str) -> str:
    """Ties a session to the password it was issued under.

    Without this, resetting the password of a compromised account would leave
    the attacker's existing cookie working for the rest of its week-long life.
    """
    return hashlib.sha256(pw_hash.encode()).hexdigest()[:16]


def set_session(response: Response, name: str, pw_hash: str) -> None:
    response.set_cookie(
        config.COOKIE_NAME,
        _serializer.dumps([name, session_fingerprint(pw_hash)]),
        max_age=config.SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=config.IS_HTTPS,
        path="/",
    )


def current_user(request: Request):
    """The signed-in user, or None. Also None once the account is deleted."""
    token = request.cookies.get(config.COOKIE_NAME)
    if not token:
        return None
    try:
        payload = _serializer.loads(token, max_age=config.SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, list) or len(payload) != 2:
        return None
    name, fingerprint = payload
    user = store.get_user(name)
    if user is None:
        return None
    if not secrets.compare_digest(fingerprint, session_fingerprint(user["pw_hash"])):
        return None  # password changed since this cookie was issued
    return user


def safe_next(raw: Optional[str]) -> str:
    """Only allow same-site paths as a post-login redirect target."""
    if not raw:
        return "/"
    parsed = urlparse(raw)
    if parsed.scheme or parsed.netloc or not raw.startswith("/"):
        return "/"
    if raw.startswith("//"):
        return "/"
    return raw


# ── startup ─────────────────────────────────────────────────────────────────

@app.on_event("startup")
def bootstrap() -> None:
    store.init()

    # Seed provider keys from the environment, but never overwrite what the
    # admin has already set through the UI.
    for provider in config.PROVIDERS:
        key = provisioner.key_setting(provider["id"])
        if not store.get_setting(key) and os.environ.get(provider["key_env"], "").strip():
            store.set_setting(key, os.environ[provider["key_env"]].strip())
    for setting, env in (("custom:base_url", "DSH_CUSTOM_BASE_URL"), ("custom:model", "DSH_CUSTOM_MODEL")):
        if not store.get_setting(setting) and os.environ.get(env, "").strip():
            store.set_setting(setting, os.environ[env].strip())

    # Re-attach Caddy to every user network and rewrite the routes. Caddy loses
    # those attachments whenever its container is re-created (any `docker
    # compose up` that touches it), which would otherwise leave every workspace
    # unreachable until the next account change.
    reconciled = 0
    for row in store.list_users():
        try:
            provisioner.ensure_user_network(row["name"])
            if provisioner.ensure_container_isolated(row["name"]):
                print(f"[hub] re-created {row['name']}'s workspace on its own network", flush=True)
            provisioner.write_caddy_snippet(row["name"])
            reconciled += 1
        except Exception as exc:  # noqa: BLE001 - startup must not crash the hub
            print(f"[hub] could not reconcile {row['name']}: {exc}", flush=True)
    if reconciled:
        try:
            provisioner.reload_caddy()
            print(f"[hub] reconciled {reconciled} workspace route(s)", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[hub] could not reload Caddy: {exc}", flush=True)

    if store.count_users() == 0:
        try:
            provisioner.create_user(config.ADMIN_USER, config.ADMIN_PASSWORD, is_admin=True)
            print(f"[hub] created admin account '{config.ADMIN_USER}'", flush=True)
        except Exception as exc:  # noqa: BLE001 - startup must not crash the hub
            print(f"[hub] could not create the admin account: {exc}", flush=True)

    # Warn on every start, not just the first: the default is only dangerous
    # once the thing is actually reachable, which is rarely on day one.
    if config.ADMIN_PASSWORD == "changeme":
        print(
            "[hub] WARNING: admin password is still the default 'changeme'. "
            "Set ADMIN_PASSWORD in .env before exposing this to a network.",
            flush=True,
        )

    threading.Thread(target=_reconcile_loop, daemon=True, name="reconcile").start()


def _reconcile_loop() -> None:
    """Keep Caddy attached to every user network, forever.

    Doing this only at startup is not enough: `docker compose up` re-creates
    Caddy on its own schedule, and the resulting breakage is silent.
    """
    while True:
        time.sleep(config.RECONCILE_INTERVAL)
        try:
            names = [row["name"] for row in store.list_users()]
            fixed = provisioner.reattach_missing_networks(names)
            if fixed:
                for name in fixed:
                    provisioner.write_caddy_snippet(name)
                provisioner.reload_caddy()
                print(f"[hub] re-attached Caddy to: {', '.join(fixed)}", flush=True)
        except Exception as exc:  # noqa: BLE001 - a background loop must not die
            print(f"[hub] reconcile pass failed: {exc}", flush=True)


# ── forward_auth ────────────────────────────────────────────────────────────

@app.get("/auth")
def auth(request: Request):
    """Called by Caddy for every request to a workspace.

    200 + Remote-User  → Caddy proxies on to that user's container.
    302 /login         → Caddy copies the redirect back to the browser.
    """
    user = current_user(request)
    if user is None:
        original = request.headers.get("X-Forwarded-Uri") or "/"
        return RedirectResponse(f"/login?next={quote(original, safe='/?=&')}", status_code=302)
    return Response(status_code=200, headers={"Remote-User": user["name"]})


# ── login ───────────────────────────────────────────────────────────────────

@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/"):
    if current_user(request) is not None:
        return RedirectResponse(safe_next(next), status_code=303)
    return templates.TemplateResponse(
        "login.html", {"request": request, "next": safe_next(next), "error": None}
    )


@app.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
):
    user = store.authenticate(username.strip().lower(), password)
    if user is None:
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "next": safe_next(next), "error": "Wrong username or password."},
            status_code=401,
        )
    response = RedirectResponse(safe_next(next), status_code=303)
    set_session(response, user["name"], user["pw_hash"])
    return response


@app.get("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(config.COOKIE_NAME, path="/")
    return response


@app.get("/healthz", response_class=PlainTextResponse)
def healthz():
    return "ok"


# ── admin ───────────────────────────────────────────────────────────────────

def require_admin(request: Request):
    user = current_user(request)
    if user is None:
        return None, RedirectResponse("/login?next=/admin", status_code=303)
    if not user["is_admin"]:
        return None, PlainTextResponse("Admins only.", status_code=403)
    return user, None


def admin_page(request: Request, user, message: str = "", error: str = "", status: int = 200):
    users = []
    for row in store.list_users():
        users.append(
            {
                "name": row["name"],
                "is_admin": bool(row["is_admin"]),
                "status": provisioner.container_status(row["name"]),
            }
        )

    providers = []
    for provider in config.PROVIDERS:
        value = store.get_setting(provisioner.key_setting(provider["id"]))
        providers.append(
            {
                **provider,
                "is_set": bool(value),
                "masked": mask(value),
                "base_url_value": store.get_setting("custom:base_url"),
                "model_value": store.get_setting("custom:model"),
            }
        )

    return templates.TemplateResponse(
        "admin.html",
        {
            "request": request,
            "user": user,
            "users": users,
            "providers": providers,
            "message": message,
            "error": error,
            "session_duration": config.SESSION_DURATION,
            "image": config.DSH_IMAGE,
        },
        status_code=status,
    )


def mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "••••"
    return f"{value[:4]}••••{value[-4:]}"


@app.get("/admin", response_class=HTMLResponse)
def admin_home(request: Request, message: str = "", error: str = ""):
    user, redirect = require_admin(request)
    if redirect:
        return redirect
    return admin_page(request, user, message=message, error=error)


@app.post("/admin/users", response_class=HTMLResponse)
def admin_create_user(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    is_admin: str = Form(""),
):
    user, redirect = require_admin(request)
    if redirect:
        return redirect
    try:
        provisioner.create_user(username, password, is_admin=bool(is_admin))
    except provisioner.ProvisionError as exc:
        return admin_page(request, user, error=str(exc), status=400)
    except Exception as exc:  # noqa: BLE001 - surface Docker errors to the admin
        return admin_page(request, user, error=f"Could not create workspace: {exc}", status=500)
    return RedirectResponse(
        f"/admin?message={quote(f'Created {username}. Their workspace starts on first login.')}",
        status_code=303,
    )


@app.post("/admin/users/{name}/password", response_class=HTMLResponse)
def admin_reset_password(request: Request, name: str, password: str = Form("")):
    user, redirect = require_admin(request)
    if redirect:
        return redirect
    if store.get_user(name) is None:
        return admin_page(request, user, error=f"No such user: {name}", status=404)
    if not password:
        return admin_page(request, user, error="Password must not be empty.", status=400)
    store.set_password(name, password)

    # The admin's own cookie was signed under the old password hash, so reset
    # it here rather than logging the admin out of their own panel.
    response = RedirectResponse(
        f"/admin?message={quote(f'Password reset for {name}. Any existing sessions for that account are now invalid.')}",
        status_code=303,
    )
    if name == user["name"]:
        set_session(response, name, store.get_user(name)["pw_hash"])
    return response


@app.post("/admin/users/{name}/delete", response_class=HTMLResponse)
def admin_delete_user(request: Request, name: str, purge: str = Form("")):
    user, redirect = require_admin(request)
    if redirect:
        return redirect
    target = store.get_user(name)
    if target is None:
        return admin_page(request, user, error=f"No such user: {name}", status=404)
    if target["is_admin"] and store.count_admins() <= 1:
        return admin_page(
            request, user, error="Cannot delete the only admin account.", status=400
        )
    try:
        provisioner.delete_user(name, purge=bool(purge))
    except Exception as exc:  # noqa: BLE001
        return admin_page(request, user, error=f"Could not delete {name}: {exc}", status=500)
    what = "account and data" if purge else "account (data kept)"
    return RedirectResponse(
        f"/admin?message={quote(f'Deleted {name} — {what}.')}", status_code=303
    )


@app.post("/admin/credentials", response_class=HTMLResponse)
async def admin_credentials(request: Request):
    user, redirect = require_admin(request)
    if redirect:
        return redirect

    form = await request.form()

    for provider in config.PROVIDERS:
        setting = provisioner.key_setting(provider["id"])
        if form.get(f"clear_{provider['id']}"):
            store.set_setting(setting, "")
            continue
        # An empty box means "leave as is" — the form only ever shows a mask,
        # so submitting it must not wipe the stored key.
        submitted = (form.get(f"key_{provider['id']}") or "").strip()
        if submitted:
            store.set_setting(setting, submitted)

    store.set_setting("custom:base_url", (form.get("custom_base_url") or "").strip())
    store.set_setting("custom:model", (form.get("custom_model") or "").strip())

    try:
        count = provisioner.apply_keys()
    except Exception as exc:  # noqa: BLE001
        return admin_page(
            request, user, error=f"Keys saved, but re-creating workspaces failed: {exc}", status=500
        )

    return RedirectResponse(
        f"/admin?message={quote(f'Keys saved. Re-created {count} workspace(s); sessions and files kept.')}",
        status_code=303,
    )

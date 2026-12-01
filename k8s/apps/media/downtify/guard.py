"""Downtify guard (sidecar in the downtify pod; k8s/apps/media/downtify.yaml, docs/downtify.md).

Downtify 3.x creates the admin account `admin` with the built-in password `downtify` on first
start and only warns about it. This sidecar:

1. waits for Downtify's /api/health,
2. signs in with the built-in password; if that works, changes it to DOWNTIFY_ADMIN_PASSWORD
   (Infisical /k8s/media/DOWNTIFY_ADMIN_PASSWORD),
3. proves the built-in password is refused, then writes READY_FILE. The container's readiness
   probe is that file, so the pod (and the Service behind http://downtify on the tailnet) only
   becomes Ready once the default login is dead,
4. re-checks every GUARD_RECHECK_SECONDS and drops READY_FILE again if the default ever works
   (for example after the database was recreated).

Stdlib only. Never prints a password. Costs at most 2 failed sign-ins per check (Downtify allows
10 per 5 min per address). Avoid the dollar sign in this file: Flux postBuild substitution.
"""

import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.request

URL = os.environ.get("DOWNTIFY_URL", "http://127.0.0.1:8000").rstrip("/")
READY = os.environ.get("READY_FILE", "/run/guard/secured")
RECHECK = int(os.environ.get("GUARD_RECHECK_SECONDS", "600"))
ADMIN = "admin"
BUILTIN = "downtify"


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), "guard:", msg, flush=True)


def session():
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def call(op, method: str, path: str, body=None) -> int:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(URL + path, data=data, method=method,
                                 headers={"Content-Type": "application/json",
                                          "Accept": "application/json"})
    try:
        with op.open(req, timeout=30) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return 0


def login(op, password: str) -> int:
    return call(op, "POST", "/api/auth/login", {"username": ADMIN, "password": password})


def set_ready(ok: bool) -> None:
    if ok:
        with open(READY, "w") as f:
            f.write("ok\n")
    elif os.path.exists(READY):
        os.remove(READY)


def secure(secret: str) -> bool:
    op = session()
    status = login(op, BUILTIN)
    if status == 200:
        log("built-in admin password is active: replacing it")
        changed = call(op, "PUT", "/api/me/password",
                       {"current_password": BUILTIN, "new_password": secret})
        call(op, "POST", "/api/auth/logout")
        if changed != 200:
            log(f"password change failed: HTTP {changed}")
            return False
    elif status == 429:
        log("sign-in rate limited; retrying later")
        return False
    elif status != 401:
        log(f"unexpected sign-in answer: HTTP {status}")
        return False
    # Prove it: the built-in password must be refused now.
    if login(session(), BUILTIN) != 401:
        log("built-in password is NOT refused; staying not-ready")
        return False
    if login(session(), secret) != 200:
        # Someone changed it by hand in the UI: still safe (default refused), but the fallback
        # Job will not be able to sign in.
        log("WARNING: the Infisical admin password does not sign in (changed by hand?)")
    return True


def main() -> int:
    secret = os.environ.get("DOWNTIFY_ADMIN_PASSWORD", "")
    if len(secret) < 12:
        log("DOWNTIFY_ADMIN_PASSWORD missing or too short; staying not-ready")
        while True:
            time.sleep(3600)
    set_ready(False)
    secured = False
    while True:
        if call(session(), "GET", "/api/health") != 200:
            time.sleep(5)
            continue
        ok = secure(secret)
        if ok != secured:
            log("secured: default login refused; pod may be Ready" if ok else "NOT secured")
        secured = ok
        set_ready(ok)
        time.sleep(RECHECK if ok else 15)


if __name__ == "__main__":
    sys.exit(main())

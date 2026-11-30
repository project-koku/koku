"""Keycloak admin helper for an ephemeral namespace. Reads credentials from the namespace secret; never prints them.

  NS=<namespace> python3 keycloak_user.py show jdoe               # attribute names and non-secret values
  NS=<namespace> python3 keycloak_user.py create <user> <org_id>  # user in the data's org, jdoe's attributes
  NS=<namespace> python3 keycloak_user.py check-login <user>      # can <user> log in with the default password?
  NS=<namespace> python3 keycloak_user.py session-lifetime <days> # SSO session idle and max lifespan of the realm

Keycloak's database in an ephemeral namespace is not persistent: when its pods are recreated (node
recycling), the realm is re-imported from its template and users created here, and the session
lifetime, are lost. Run create and session-lifetime again (dev/rtu-hardening/ephemeral/demo/restore.sh does).
"""
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

NS = os.environ["NS"]
REALM = "redhat-external"


def secret(key):
    raw = subprocess.check_output(
        ["oc", "--context", "eph", "-n", NS, "get", "secret", f"env-{NS}-keycloak", "-o", f"jsonpath={{.data.{key}}}"]
    )
    return base64.b64decode(raw).decode()


def kc_url():
    host = (
        subprocess.check_output(
            [
                "oc",
                "--context",
                "eph",
                "-n",
                NS,
                "get",
                "routes",
                "-o",
                "jsonpath={range .items[*]}{.spec.host}{'\\n'}{end}",
            ]
        )
        .decode()
        .split()
    )
    return "https://" + next(h for h in host if h.endswith("-auth.apps.crc-eph.r9lp.p1.openshiftapps.com"))


def request(method, url, token=None, data=None, form=None):
    headers = {}
    body = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=60) as resp:
        text = resp.read().decode()
        return resp.status, (json.loads(text) if text else None)


def admin_token(base):
    _, data = request(
        "POST",
        f"{base}/auth/realms/master/protocol/openid-connect/token",
        form={
            "grant_type": "password",
            "client_id": "admin-cli",
            "username": secret("username"),
            "password": secret("password"),
        },
    )
    return data["access_token"]


def find_user(base, token, username):
    _, users = request(
        "GET", f"{base}/auth/admin/realms/{REALM}/users?exact=true&username={urllib.parse.quote(username)}", token
    )
    return users[0] if users else None


def main():
    base = kc_url()
    token = admin_token(base)
    if sys.argv[1] == "show":
        user = find_user(base, token, sys.argv[2])
        print("user:", user["username"], "enabled:", user.get("enabled"))
        for key, value in sorted((user.get("attributes") or {}).items()):
            print(f"  {key} = {value}")
    elif sys.argv[1] == "create":
        username, org_id = sys.argv[2], sys.argv[3]
        template = find_user(base, token, "jdoe")
        attributes = dict(template.get("attributes") or {})
        attributes.update(
            {
                "org_id": [org_id],
                "account_number": [org_id],
                "account_id": [org_id],
                "user_id": [org_id],
                "first_name": ["RTU"],
                "last_name": ["Demo"],
            }
        )
        if find_user(base, token, username):
            print(f"{username} already exists")
            return
        status, _ = request(
            "POST",
            f"{base}/auth/admin/realms/{REALM}/users",
            token,
            data={
                "username": username,
                "enabled": True,
                "email": f"{username}@example.com",
                "firstName": "RTU",
                "lastName": "Demo",
                "emailVerified": True,
                "attributes": attributes,
                "credentials": [{"type": "password", "value": secret("defaultPassword"), "temporary": False}],
            },
        )
        user = find_user(base, token, username)
        print(
            f"created {username} (HTTP {status}); org_id={user['attributes'].get('org_id')}; "
            "password: same as the namespace's default user (bonfire namespace describe)"
        )
    elif sys.argv[1] == "check-login":
        try:
            request(
                "POST",
                f"{base}/auth/realms/{REALM}/protocol/openid-connect/token",
                form={
                    "grant_type": "password",
                    "client_id": "cloud-services",
                    "username": sys.argv[2],
                    "password": secret("defaultPassword"),
                },
            )
        except urllib.error.HTTPError as err:
            print(f"login {sys.argv[2]}: FAILED (HTTP {err.code})")
            sys.exit(1)
        print(f"login {sys.argv[2]}: OK")
    elif sys.argv[1] == "session-lifetime":
        seconds = int(sys.argv[2]) * 24 * 3600
        realm = f"{base}/auth/admin/realms/{REALM}"
        request("PUT", realm, token, data={"ssoSessionIdleTimeout": seconds, "ssoSessionMaxLifespan": seconds})
        _, settings = request("GET", realm, token)
        print(
            f"realm {REALM}: ssoSessionIdleTimeout={settings['ssoSessionIdleTimeout']}s "
            f"ssoSessionMaxLifespan={settings['ssoSessionMaxLifespan']}s"
        )


if __name__ == "__main__":
    main()

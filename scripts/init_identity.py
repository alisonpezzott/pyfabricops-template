"""
The identity and rotate steps of init.py: the service principal each
environment deploys with, in Microsoft Entra.

identity, signed in to az as a person who may register applications in
each tenant of environments.yml, makes or reuses:

- one app registration per tenant, fabric-deploy-<repository>, with no API
  permission, and its service principal;
- one client secret per environment, named after it, which goes straight
  to .env.<environment> and is never printed;
- the service principal as a member of the security group init.local.yml
  names, the one the Fabric administrator allows to call the Fabric APIs.

An environment whose .env.<environment> already holds credentials keeps
them. For a tenant where you may not register applications, or cannot
sign in, it writes handoff/identity-<environments>.md instead: the az
commands for the IT of that tenant, and how to send the secrets back.

rotate makes a new secret for one environment, puts it in
.env.<environment> and in the platform, checks that it works, and only
then removes the old one. doctor reads when each secret expires.

The app registration of each tenant and the ID of the secret of each
environment are kept in init.local.yml, out of Git. No secret is.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests
from dotenv import dotenv_values

import common
import init_fabric
import init_platform
from environments import GUID, ROOT, Environment
from init_fabric import Plan, read_local, remember
from init_platform import Action

GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_RESOURCE = "https://graph.microsoft.com"
HANDOFF = "handoff"
# How long a new secret lasts, by default, and the most it may.
MONTHS = 12
MAX_MONTHS = 24
# doctor warns this many days before a secret expires.
WARN_DAYS = 30
# Entra roles that manage every app registration.
ADMIN_ROLES = {
    "62e90394-69f5-4237-9190-012177145e10",  # Global Administrator
    "9b895d92-2cd3-44c7-9d02-a6ac2d5ea5c3",  # Application Administrator
    "158c047a-c907-4556-b7ef-446551a6b5f7",  # Cloud Application Admin.
}
# The role that may register applications when users may not.
DEVELOPER_ROLE = "cf1c38e5-3621-4004-a7cb-879624dced7c"
SELECT = "$select=id,appId,displayName,passwordCredentials"


# Microsoft Graph, as the person who runs the step ---------------------------


def graph_token(tenant: str | None) -> str:
    """A token of the az sign-in for Microsoft Graph."""
    return init_fabric.operator_token(tenant, GRAPH_RESOURCE)


def default_tenant() -> str | None:
    """The tenant az is signed in to, if any."""
    az = shutil.which("az")
    if az is None:
        return None
    process = subprocess.run(
        [az, "account", "show", "--query", "tenantId", "-o", "tsv"],
        capture_output=True,
        text=True,
        check=False,
    )
    tenant = process.stdout.strip().lower()
    return (
        tenant if process.returncode == 0 and GUID.fullmatch(tenant) else None
    )


def _content(response: requests.Response) -> Any:
    try:
        return response.json() if response.content else None
    except ValueError:
        return response.text


def error_of(content: Any) -> str:
    """The message of an error of Graph."""
    if isinstance(content, dict):
        error = content.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code"))
    return str(content)


class Graph:
    """The calls of Microsoft Graph the steps make, with one token."""

    def __init__(
        self, token: str, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self.token = token
        self.sleep = sleep

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        retry: bool = False,
    ) -> tuple[int, Any]:
        """
        A call, its status and its JSON. With retry, a 400 or 404 is tried
        again for a while: what was just made takes time to be seen.
        """
        url = path if path.startswith("https://") else f"{GRAPH}{path}"
        attempts = 8 if retry else 1
        for attempt in range(attempts):
            response = requests.request(
                method,
                url,
                json=body,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=60,
            )
            if response.status_code not in (400, 404):
                break
            if attempt < attempts - 1:
                self.sleep(5)
        return response.status_code, _content(response)

    def listing(self, path: str) -> list[dict[str, Any]]:
        """Every entry of a list, across its pages."""
        found: list[dict[str, Any]] = []
        url: str | None = path
        while url:
            status, content = self.call("GET", url)
            if status != 200 or not isinstance(content, dict):
                raise RuntimeError(f"reading {path}: {error_of(content)}")
            found += content.get("value") or []
            url = content.get("@odata.nextLink")
        return found


@dataclass(frozen=True)
class Access:
    """What the person may do with app registrations in a tenant."""

    me: str
    admin: bool
    may_register: bool


def access(graph: Graph) -> Access:
    """Who the person is, and whether they may register applications."""
    status, me = graph.call("GET", "/me?$select=id")
    if status != 200 or not isinstance(me, dict):
        raise RuntimeError(f"cannot read your account: {error_of(me)}")
    try:
        roles = graph.listing(
            "/me/transitiveMemberOf/microsoft.graph.directoryRole"
            "?$select=roleTemplateId"
        )
    except RuntimeError:
        roles = []
    templates = {str(role.get("roleTemplateId")) for role in roles}
    admin = bool(templates & ADMIN_ROLES)
    # Users may register applications unless the tenant says otherwise.
    allowed = True
    status, policy = graph.call("GET", "/policies/authorizationPolicy")
    if status == 200 and isinstance(policy, dict):
        permissions = policy.get("defaultUserRolePermissions") or {}
        allowed = bool(permissions.get("allowedToCreateApps", True))
    return Access(
        str(me["id"]), admin, admin or DEVELOPER_ROLE in templates or allowed
    )


# The files of the repository ------------------------------------------------


def env_values(name: str, root: Path = ROOT) -> dict[str, str]:
    """The credentials .env.<name> holds, all or some."""
    file = root / f".env.{name}"
    if not file.is_file():
        return {}
    values = {
        k: v
        for k, v in dotenv_values(file).items()
        if k in common.CREDENTIALS and v
    }
    if "FAB_CLIENT_SECRET" in values:
        common.keep_secret(values["FAB_CLIENT_SECRET"])
    return values


def write_credentials(file: Path, values: Mapping[str, str]) -> None:
    """Credentials into a .env file, keeping its other lines."""
    lines = (
        file.read_text(encoding="utf-8").splitlines() if file.is_file() else []
    )
    pending = dict(values)
    kept: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip().removeprefix("export ").strip()
        if key in pending:
            kept.append(f"{key}={pending.pop(key)}")
        elif key not in values:
            kept.append(line)
    kept += [f"{key}={value}" for key, value in pending.items()]
    file.write_text("\n".join(kept) + "\n", encoding="utf-8")


def local_tenant(tenant: str, root: Path = ROOT) -> dict[str, Any]:
    """What init.local.yml keeps of a tenant."""
    entry = (read_local(root).get("tenants") or {}).get(tenant) or {}
    return entry if isinstance(entry, dict) else {}


def local_credential(name: str, root: Path = ROOT) -> str | None:
    """The ID of the secret init.local.yml says .env.<name> holds."""
    entry = (read_local(root).get("environments") or {}).get(name) or {}
    value = entry.get("credential") if isinstance(entry, dict) else None
    return str(value) if value else None


def app_name(root: Path = ROOT) -> str:
    """The name of the app registration: after the repository."""
    name = root.resolve().name
    try:
        url = init_platform.remote_url(root)
    except SystemExit:
        url = ""
    if init_platform.GITHUB_URL.match(url):
        name = init_platform.github_repository(url).split("/")[1]
    elif url:
        with contextlib.suppress(SystemExit):
            name = init_platform.azure_repository(url).repository
    return f"fabric-deploy-{name}"


# Secrets --------------------------------------------------------------------


def end_after(months: int, now: dt.datetime) -> dt.datetime:
    """The moment some months after now."""
    month = now.month - 1 + months
    return now.replace(
        year=now.year + month // 12,
        month=month % 12 + 1,
        day=min(now.day, 28),
        microsecond=0,
    )


def parse_time(text: str) -> dt.datetime:
    """A time of Graph."""
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def signs_in(values: Mapping[str, str]) -> bool:
    """Whether credentials get a token for Fabric."""
    try:
        init_fabric.spn_object_id(values)
    except (RuntimeError, requests.RequestException):
        return False
    return True


def wait_sign_in(
    values: Mapping[str, str],
    sign_in: Callable[[Mapping[str, str]], bool],
    sleep: Callable[[float], None],
    tries: int = 24,
    streak: int = 3,
) -> bool:
    """
    Whether a new secret signs in, once Entra has spread it: a few times
    in a row, for one sign-in that works does not mean the next will.
    """
    row = 0
    for _ in range(tries):
        row = row + 1 if sign_in(values) else 0
        if row >= streak:
            return True
        sleep(5 if row else 10)
    return False


@dataclass(frozen=True)
class Secret:
    """A new secret: its value, its ID, and the day it expires."""

    value: str
    key: str
    end: str


def add_secret(
    graph: Graph, object_id: str, name: str, months: int, now: dt.datetime
) -> Secret:
    """A new client secret of an app registration, named name."""
    end = end_after(months, now).astimezone(dt.UTC)
    status, made = graph.call(
        "POST",
        f"/applications/{object_id}/addPassword",
        {
            "passwordCredential": {
                "displayName": name,
                "endDateTime": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        },
        retry=True,
    )
    if status != 200 or not isinstance(made, dict):
        raise RuntimeError(f"a new secret: {error_of(made)}")
    value = str(made["secretText"])
    common.keep_secret(value)
    return Secret(value, str(made["keyId"]), str(made["endDateTime"])[:10])


def remove_secret(graph: Graph, object_id: str, key: str) -> None:
    """Remove a client secret of an app registration."""
    status, content = graph.call(
        "POST", f"/applications/{object_id}/removePassword", {"keyId": key}
    )
    if status not in (200, 204):
        raise RuntimeError(f"removing a secret: {error_of(content)}")


# The handoff ----------------------------------------------------------------


def handoff_text(
    tenant: str,
    name: str,
    environments: Sequence[str],
    group: str | None,
    months: int,
    now: dt.datetime,
) -> str:
    """The instructions for the IT of a tenant, with no secret in them."""
    end = end_after(months, now).strftime("%Y-%m-%d")
    listed = ", ".join(environments)
    lines = [
        f"# The service principal of {name.removeprefix('fabric-deploy-')}",
        "",
        "The pipelines of this repository deploy to Microsoft Fabric with "
        f"a service principal of the tenant `{tenant}`: one app "
        f"registration, `{name}`, with no API permission, and one client "
        f"secret for each environment ({listed}), valid until {end}.",
        "",
        "## For the IT of the tenant",
        "",
        "Run this in Azure Cloud Shell (Bash), signed in as an Application "
        "Administrator, or as a person who may register applications. "
        "It can run again: what exists is reused.",
        "",
        "```bash",
        f"az login --tenant {tenant}",
        f'APP_ID=$(az ad app list --display-name "{name}" '
        '--query "[0].appId" -o tsv)',
        f'[ -n "$APP_ID" ] || APP_ID=$(az ad app create --display-name '
        f'"{name}" --sign-in-audience AzureADMyOrg --query appId -o tsv)',
        'az ad sp show --id "$APP_ID" > /dev/null 2>&1 || '
        'az ad sp create --id "$APP_ID" > /dev/null',
        'SP_ID=$(az ad sp show --id "$APP_ID" --query id -o tsv)',
    ]
    if group:
        lines.append(
            f'az ad group member check --group "{group}" --member-id '
            '"$SP_ID" --query value -o tsv | grep -q true || '
            f'az ad group member add --group "{group}" --member-id "$SP_ID"'
        )
    lines.append('echo "Client ID: $APP_ID"')
    for environment in environments:
        lines += [
            f'echo "Secret of {environment}:"',
            'az ad app credential reset --id "$APP_ID" --append '
            f"--display-name {environment} --end-date {end} "
            "--query password -o tsv",
        ]
    lines += [
        "```",
        "",
        "Each secret is printed once. Send the client ID and the secrets "
        "back through a one-time secret link, or the sharing of a password "
        "manager: never by e-mail, chat or a ticket. The client ID is not "
        "a secret.",
        "",
    ]
    if not group:
        lines += [
            "If the Fabric setting *Service principals can call Fabric "
            "public APIs* is enabled for security groups only, add the "
            "service principal (`$SP_ID`) to one of them.",
            "",
        ]
    lines += [
        "## Once the secrets are back",
        "",
        "Put each in `.env.<environment>`, which Git ignores:",
        "",
        "```text",
        f"FAB_TENANT_ID={tenant}",
        "FAB_CLIENT_ID=<client ID>",
        "FAB_CLIENT_SECRET=<the secret of that environment>",
        "```",
        "",
        "Then run `uv run python scripts/init.py fabric`. Before "
        f"{end}, rotate each secret: `uv run python scripts/init.py rotate "
        "--environment <environment>`, by a person who owns the app "
        "registration, or the IT of the tenant with "
        "`az ad app credential reset --append` and the removal of the old "
        "secret.",
        "",
    ]
    return "\n".join(lines)


def handoff_file(names: Sequence[str], root: Path = ROOT) -> Path:
    """Where the handoff of a tenant goes."""
    return root / HANDOFF / f"identity-{'-'.join(names)}.md"


def write_handoff(path: Path, text: str) -> str:
    """Write a handoff file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return f"{path.parent.name}/{path.name} written"


# identity -------------------------------------------------------------------


@dataclass
class Registration:
    """The app registration of a tenant, as the actions learn it."""

    name: str
    object_id: str | None = None
    app_id: str | None = None
    sp_id: str | None = None
    credentials: list[dict[str, Any]] = field(default_factory=list)

    def made(self) -> tuple[str, str]:
        """Its object ID and app ID; fails when it was not made."""
        if not self.object_id or not self.app_id:
            raise RuntimeError("the app registration was not made")
        return self.object_id, self.app_id


def find_registration(
    graph: Graph, name: str, app_id: str | None
) -> Registration | str:
    """The app registration of a tenant, a new one, or why neither."""
    if app_id:
        status, content = graph.call(
            "GET", f"/applications(appId='{app_id}')?{SELECT}"
        )
        if status == 404:
            return (
                "init.local.yml names an app registration that does not "
                "exist: remove it from there to make one"
            )
        if status != 200 or not isinstance(content, dict):
            return f"cannot read its app registration: {error_of(content)}"
        found = [content]
    else:
        quoted = name.replace("'", "''")
        found = graph.listing(
            f"/applications?$filter=displayName eq '{quoted}'&{SELECT}"
        )
        if len(found) > 1:
            return (
                f"several app registrations are named {name}: put the app ID "
                "of the one to use in init.local.yml (tenants: <tenant>: app:)"
            )
        if not found:
            return Registration(name)
    app = found[0]
    return Registration(
        str(app.get("displayName") or name),
        str(app["id"]),
        str(app["appId"]),
        credentials=list(app.get("passwordCredentials") or []),
    )


def lacking(
    environments: Sequence[Environment], root: Path = ROOT
) -> list[Environment]:
    """The environments without all their credentials in .env.<name>."""
    return [
        e
        for e in environments
        if len(env_values(e.name, root)) < len(common.CREDENTIALS)
    ]


def handoff_plan(
    tenant: str,
    environments: Sequence[Environment],
    name: str,
    group: str | None,
    months: int,
    now: dt.datetime,
    why: str,
    root: Path = ROOT,
    secrets: Sequence[Environment] | None = None,
) -> Plan:
    """
    The handoff of a tenant, for its IT: a secret for each environment
    of secrets, by default those without credentials in .env.<name>.
    """
    names = [e.name for e in environments]
    if secrets is None:
        secrets = lacking(environments, root)
        if not secrets:
            return Plan(
                found=[
                    f"tenant of {', '.join(names)}: every environment has "
                    "credentials in its .env file: no handoff"
                ]
            )
    path = handoff_file(names, root)
    text = handoff_text(
        tenant, name, [e.name for e in secrets], group, months, now
    )
    shown = f"{HANDOFF}/{path.name}"
    return Plan(
        actions=[
            Action(
                f"tenant of {', '.join(names)}: write {shown} for its IT",
                lambda: write_handoff(path, text),
            )
        ],
        left=[
            f"tenant of {', '.join(names)}: {why}. Give {shown} to its IT; "
            "the secrets come back to .env.<environment> through a "
            "one-time link, never by e-mail or chat"
        ],
    )


def _owner(graph: Graph, registration: Registration, me: str) -> bool:
    try:
        owners = graph.listing(
            f"/applications/{registration.object_id}/owners?$select=id"
        )
    except RuntimeError:
        return False
    return any(str(o.get("id")) == me for o in owners)


def _group(graph: Graph, group: str) -> dict[str, Any] | str:
    """A security group by ID or name, or why it is not found."""
    if GUID.fullmatch(group):
        status, content = graph.call(
            "GET", f"/groups/{group}?$select=id,displayName"
        )
        if status == 200 and isinstance(content, dict):
            return content
        return f"no security group {group}"
    quoted = group.replace("'", "''")
    found = graph.listing(
        f"/groups?$filter=displayName eq '{quoted}'&$select=id,displayName"
    )
    if len(found) != 1:
        return (
            f"{'no' if not found else 'several'} security group(s) named "
            f"{group}: give its ID in init.local.yml"
        )
    return found[0]


def tenant_plan(
    graph: Graph,
    me: Access,
    tenant: str,
    environments: Sequence[Environment],
    name: str,
    group: str | None,
    months: int,
    now: dt.datetime,
    root: Path = ROOT,
    sign_in: Callable[[Mapping[str, str]], bool] = signs_in,
) -> Plan:
    """The actions of a tenant, made with the token of the person."""
    names = ", ".join(e.name for e in environments)
    where = f"tenant of {names}"
    local = local_tenant(tenant, root)
    found = find_registration(graph, name, local.get("app"))
    if isinstance(found, str):
        return Plan(left=[f"{where}: {found}"])
    registration = found
    plan = Plan()
    new = registration.app_id is None
    manages = me.admin
    if not new:
        plan.found.append(f"{where}: app registration {registration.name}")
        manages = manages or _owner(graph, registration, me.me)
        status, sp = graph.call(
            "GET",
            f"/servicePrincipals(appId='{registration.app_id}')?$select=id",
        )
        if status == 200 and isinstance(sp, dict):
            registration.sp_id = str(sp["id"])
            plan.found.append(f"{where}: its service principal")

    needs: list[Environment] = []
    for environment in environments:
        values = env_values(environment.name, root)
        file = f".env.{environment.name}"
        if len(values) < len(common.CREDENTIALS):
            needs.append(environment)
            continue
        client = values["FAB_CLIENT_ID"].strip().lower()
        if new or client != str(registration.app_id).lower():
            plan.found.append(
                f"{environment.name}: keeps the service principal of {file}"
            )
        elif sign_in(values):
            plan.found.append(
                f"{environment.name}: the secret of {file} works"
            )
        else:
            plan.left.append(
                f"{environment.name}: the secret of {file} does not sign in: "
                f"uv run python scripts/init.py rotate --environment "
                f"{environment.name}"
            )

    lacking = new or registration.sp_id is None or bool(needs)
    if lacking and not (manages or (new and me.may_register)):
        why = (
            "you may not register applications in it"
            if new
            else f"you do not own {registration.name}"
        )
        handoff = handoff_plan(
            tenant, environments, name, group, months, now, why, root, needs
        )
        handoff.found = plan.found
        return handoff

    if new:

        def register() -> str:
            status, made = graph.call(
                "POST",
                "/applications",
                {"displayName": name, "signInAudience": "AzureADMyOrg"},
            )
            if status == 403:
                path = handoff_file([e.name for e in environments], root)
                write_handoff(
                    path,
                    handoff_text(
                        tenant,
                        name,
                        [e.name for e in needs],
                        group,
                        months,
                        now,
                    ),
                )
                raise RuntimeError(
                    "you may not register applications here: "
                    f"{HANDOFF}/{path.name} written for its IT"
                )
            if status != 201 or not isinstance(made, dict):
                raise RuntimeError(error_of(made))
            registration.object_id = str(made["id"])
            registration.app_id = str(made["appId"])
            # Whoever made it can rotate its secrets.
            graph.call(
                "POST",
                f"/applications/{registration.object_id}/owners/$ref",
                {"@odata.id": f"{GRAPH}/directoryObjects/{me.me}"},
                retry=True,
            )
            remember("tenants", tenant, root, app=registration.app_id)
            return "made, with you as owner"

        plan.actions.append(
            Action(f"{where}: register the application {name}", register)
        )
    elif local.get("app") != registration.app_id:
        app_id = str(registration.app_id)

        def keep() -> str:
            remember("tenants", tenant, root, app=app_id)
            return "kept"

        plan.actions.append(
            Action(
                f"{where}: keep the ID of {registration.name} in "
                f"{init_fabric.LOCAL}",
                keep,
            )
        )

    if registration.sp_id is None:

        def make_principal() -> str:
            _, app_id = registration.made()
            status, made = graph.call(
                "POST", "/servicePrincipals", {"appId": app_id}, retry=True
            )
            if status not in (200, 201) or not isinstance(made, dict):
                raise RuntimeError(error_of(made))
            registration.sp_id = str(made["id"])
            return "made"

        plan.actions.append(
            Action(f"{where}: make its service principal", make_principal)
        )

    for environment in needs:

        def secret(environment: Environment = environment) -> str:
            object_id, app_id = registration.made()
            made = add_secret(graph, object_id, environment.name, months, now)
            values = {
                "FAB_TENANT_ID": tenant,
                "FAB_CLIENT_ID": app_id,
                "FAB_CLIENT_SECRET": made.value,
            }
            write_credentials(root / f".env.{environment.name}", values)
            remember(
                "environments", environment.name, root, credential=made.key
            )
            # Entra takes a while to accept a new secret everywhere.
            works = wait_sign_in(values, sign_in, graph.sleep)
            return f"in .env.{environment.name}, until {made.end}" + (
                "" if works else "; it does not sign in yet: wait a while"
            )

        plan.actions.append(
            Action(
                f"{environment.name}: a secret of {months} months, into "
                f".env.{environment.name}",
                secret,
            )
        )

    if group is None:
        plan.left.append(
            f"{where}: no security group in {init_fabric.LOCAL}. If the "
            "Fabric setting Service principals can call Fabric public APIs is "
            "enabled for groups only, add the service principal to one"
        )
        return plan
    target = _group(graph, group)
    if isinstance(target, str):
        plan.left.append(f"{where}: {target}")
        return plan
    group_id = str(target["id"])
    shown = str(target.get("displayName") or group)
    if registration.sp_id:
        status, content = graph.call(
            "POST",
            f"/servicePrincipals/{registration.sp_id}/checkMemberGroups",
            {"groupIds": [group_id]},
        )
        if status == 200 and group_id in (content or {}).get("value", []):
            plan.found.append(f"{where}: service principal in {shown}")
            return plan

    def join() -> str:
        if registration.sp_id is None:
            raise RuntimeError("the service principal was not made")
        status, content = graph.call(
            "POST",
            f"/groups/{group_id}/members/$ref",
            {"@odata.id": f"{GRAPH}/directoryObjects/{registration.sp_id}"},
            retry=True,
        )
        if status == 204 or "already exist" in error_of(content):
            return "member"
        raise RuntimeError(error_of(content))

    plan.actions.append(
        Action(f"{where}: add the service principal to {shown}", join)
    )
    return plan


def tenants_of(
    environments: Sequence[Environment],
    root: Path = ROOT,
    default: Callable[[], str | None] = default_tenant,
) -> dict[str, list[Environment]]:
    """The environments by tenant: environments.yml, .env, or az."""
    found: dict[str, list[Environment]] = {}
    signed: str | None = None
    for environment in environments:
        tenant = (
            environment.tenant
            or env_values(environment.name, root)
            .get("FAB_TENANT_ID", "")
            .strip()
            .lower()
        )
        if not tenant:
            signed = signed or default()
            tenant = signed or ""
        if not tenant:
            raise SystemExit(
                f"No tenant for {environment.name}: give it in "
                "environments.yml, or sign in with az login."
            )
        found.setdefault(tenant, []).append(environment)
    return found


def identity(
    environments: Sequence[Environment],
    dry_run: bool,
    confirm: Callable[[str], bool],
    choose_group: Callable[[str, Sequence[Environment]], str | None],
    say: Callable[[str], None] = print,
    root: Path = ROOT,
    months: int = MONTHS,
    handoff: bool = False,
    token: Callable[[str | None], str] = graph_token,
    now: dt.datetime | None = None,
    sign_in: Callable[[Mapping[str, str]], bool] = signs_in,
    sleep: Callable[[float], None] = time.sleep,
    default: Callable[[], str | None] = default_tenant,
) -> int:
    """Make the service principals; 1 when an action fails."""
    moment = now or dt.datetime.now(dt.UTC)
    name = app_name(root)
    plans: list[Plan] = []
    for tenant, members in tenants_of(environments, root, default).items():
        group = choose_group(tenant, members)
        if handoff:
            plans.append(
                handoff_plan(
                    tenant,
                    members,
                    name,
                    group,
                    months,
                    moment,
                    "asked for a handoff",
                    root,
                )
            )
            continue
        try:
            graph = Graph(token(tenant), sleep)
            me = access(graph)
        except (SystemExit, RuntimeError, requests.RequestException) as error:
            plans.append(
                handoff_plan(
                    tenant,
                    members,
                    name,
                    group,
                    months,
                    moment,
                    f"you cannot sign in to it ({error}), or sign in and "
                    "run again",
                    root,
                )
            )
            continue
        plans.append(
            tenant_plan(
                graph,
                me,
                tenant,
                members,
                name,
                group,
                months,
                moment,
                root,
                sign_in,
            )
        )
    found = [common.hide(f) for p in plans for f in p.found]
    left = [common.hide(f) for p in plans for f in p.left]
    actions = [a for p in plans for a in p.actions]
    return init_fabric.finish(found, actions, left, dry_run, confirm, say)


# rotate ---------------------------------------------------------------------


def _old(
    credentials: Sequence[Mapping[str, Any]],
    name: str,
    current: str | None,
    secret: str,
) -> list[Mapping[str, Any]]:
    """The secrets a rotation replaces: the one .env.<name> holds."""
    if current:
        return [c for c in credentials if c.get("keyId") == current]
    named = [c for c in credentials if c.get("displayName") == name]
    if named:
        return named
    hinted = [c for c in credentials if c.get("hint") == secret[:3]]
    return hinted if len(hinted) == 1 else []


def rotate(
    environment: Environment,
    dry_run: bool,
    confirm: Callable[[str], bool],
    update_platform: Callable[[Environment, Mapping[str, str]], str] | None,
    verify: Callable[[Environment], bool],
    say: Callable[[str], None] = print,
    root: Path = ROOT,
    months: int = MONTHS,
    remove_old: bool = False,
    token: Callable[[str | None], str] = graph_token,
    now: dt.datetime | None = None,
    sign_in: Callable[[Mapping[str, str]], bool] = signs_in,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Replace the secret of an environment; 1 when a step fails."""
    name = environment.name
    file = root / f".env.{name}"
    values = env_values(name, root)
    if len(values) < len(common.CREDENTIALS):
        raise SystemExit(
            f"No credentials in .env.{name}: run init.py identity, or put "
            "them there."
        )
    tenant = values["FAB_TENANT_ID"].strip().lower()
    if environment.tenant and tenant != environment.tenant:
        raise SystemExit(
            f".env.{name} is of another tenant than environments.yml gives."
        )
    client = values["FAB_CLIENT_ID"].strip()
    graph = Graph(token(tenant), sleep)
    status, app = graph.call(
        "GET", f"/applications(appId='{client}')?{SELECT}"
    )
    if status != 200 or not isinstance(app, dict):
        raise SystemExit(
            f"Cannot read the app registration of .env.{name}: you must own "
            "it, or be an Application Administrator. The IT of the tenant "
            "can rotate it: az ad app credential reset --id <client ID> "
            f"--append --display-name {name}, then remove the old secret."
        )
    object_id = str(app["id"])
    credentials = list(app.get("passwordCredentials") or [])
    current = local_credential(name, root)

    if remove_old:
        if not current or not any(
            c.get("keyId") == current for c in credentials
        ):
            raise SystemExit(
                f"{init_fabric.LOCAL} does not say which secret .env.{name} "
                "holds: remove the old ones in Entra, under Certificates & "
                "secrets."
            )
        stale = [
            c
            for c in credentials
            if c.get("keyId") != current and c.get("displayName") == name
        ]
        say(f"To remove: {len(stale)} old secret(s) of {name}.")
        if dry_run or not stale:
            say("Dry run: nothing changed." if dry_run else "Nothing to do.")
            return 0
        if not confirm("Remove them?"):
            say("Nothing changed.")
            return 1
        for credential in stale:
            remove_secret(graph, object_id, str(credential["keyId"]))
        say(f"done  {len(stale)} old secret(s) removed")
        return 0

    old = _old(credentials, name, current, values["FAB_CLIENT_SECRET"])
    end = end_after(months, now or dt.datetime.now(dt.UTC))
    where = (
        "the platform" if update_platform else "no platform (set it yourself)"
    )
    say(f"Rotate the secret of {name}, in {app.get('displayName')}:")
    say(f"  1. a new secret, until {end:%Y-%m-%d}")
    say(f"  2. into .env.{name}")
    say(f"  3. into {where}")
    say("  4. check that it signs in and reaches the workspace")
    say(
        f"  5. remove the old secret ({len(old)})"
        if old
        else "  5. no old secret known to remove: remove it in Entra"
    )
    if dry_run:
        say("\nDry run: nothing changed.")
        return 0
    if not confirm("Rotate it?"):
        say("Nothing changed.")
        return 1

    made = add_secret(
        graph, object_id, name, months, now or dt.datetime.now(dt.UTC)
    )
    new = {**values, "FAB_CLIENT_SECRET": made.value}
    if not wait_sign_in(new, sign_in, sleep):
        remove_secret(graph, object_id, made.key)
        say("FAIL  the new secret does not sign in: removed, nothing changed")
        return 1
    write_credentials(file, new)
    remember("environments", name, root, credential=made.key)
    say(f"done  new secret in .env.{name}, until {made.end}")
    later = (
        "The old secret still works. Once that is fixed: uv run python "
        f"scripts/init.py rotate --environment {name} --remove-old"
    )
    if update_platform:
        try:
            detail = update_platform(environment, new)
        except (RuntimeError, KeyError, requests.RequestException) as error:
            say(f"FAIL  the platform: {common.hide(str(error))[:300]}")
            say(later)
            return 1
        say(f"done  the platform: {detail}")
    checked = verify(environment)
    for _ in range(3):
        if checked:
            break
        say("      the check failed; again in a while, as Entra spreads it")
        sleep(20)
        checked = verify(environment)
    if not checked:
        say("FAIL  the check of the new secret (see init.py doctor)")
        say(later)
        return 1
    say("done  the new secret signs in and reaches the workspace")
    for credential in old:
        if credential.get("keyId") != made.key:
            remove_secret(graph, object_id, str(credential["keyId"]))
    say(
        f"done  {len(old)} old secret(s) removed"
        if old
        else "No old secret removed."
    )
    return 0


# doctor ---------------------------------------------------------------------


def secret_expiry(
    name: str,
    values: Mapping[str, str],
    root: Path = ROOT,
    token: Callable[[str | None], str] | None = None,
    now: dt.datetime | None = None,
) -> tuple[str, str]:
    """pass, warn or fail, and when the secret of .env.<name> expires."""
    tenant = values["FAB_TENANT_ID"].strip().lower()
    try:
        graph = Graph((token or graph_token)(tenant))
        status, app = graph.call(
            "GET",
            f"/applications(appId='{values['FAB_CLIENT_ID'].strip()}')"
            "?$select=passwordCredentials",
        )
    except (SystemExit, requests.RequestException):
        return "warn", "not read: sign in to its tenant with az login"
    if status != 200 or not isinstance(app, dict):
        return "warn", "not read: you cannot read its app registration"
    credentials = list(app.get("passwordCredentials") or [])
    current = local_credential(name, root)
    matches = (
        [c for c in credentials if c.get("keyId") == current]
        if current
        else [
            c
            for c in credentials
            if c.get("hint") == values["FAB_CLIENT_SECRET"][:3]
        ]
    )
    if not matches:
        return "warn", "not among the secrets of its app registration"
    end = min(parse_time(str(c["endDateTime"])) for c in matches)
    days = (end - (now or dt.datetime.now(dt.UTC))).days
    if days < 0:
        return "fail", f"expired on {end:%Y-%m-%d}: init.py rotate"
    if days < WARN_DAYS:
        return (
            "warn",
            f"expires on {end:%Y-%m-%d}, in {days} days: init.py rotate "
            f"--environment {name}",
        )
    return "pass", f"expires on {end:%Y-%m-%d}, in {days} days"

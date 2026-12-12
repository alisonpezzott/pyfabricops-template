"""
The fabric step of init.py: the workspaces of environments.yml, made
ready for the service principal of each environment to deploy to.

Signed in to az as a person who may do it, for each environment:

- the workspace, made when missing, on the capacity init.local.yml names
  or you choose (none for Pro); one that exists is left where it is;
- the service principal of .env.<environment> as a Contributor of it, at
  least;
- for the environment connected to Git: the workspace connected to the
  repository on its branch and folder, with your account, then the Git
  credentials of the service principal (setup_git_credentials.py);
- the service principal as a user of each connection the environment
  names under connections.

Then it reads the settings of each tenant that the pipelines depend on,
when you are a Fabric administrator. It changes no setting of a tenant,
and makes no connection to a data source: those it lists for you.

Everything that exists is left as it is, and the step can run again.
The service principal signs in only to tell its own object ID; its secret
goes nowhere but the sign-in, and nothing prints it.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests
import yaml

import common
import init_platform
from environments import GUID, ROOT, Environment
from init_platform import Action

API = "https://api.fabric.microsoft.com/v1"
FABRIC_RESOURCE = "https://api.fabric.microsoft.com"
GIT_FOLDER = "fabric-workspace"
LOCAL = "init.local.yml"
# Workspace roles, from the least to the most.
ROLES = ("Viewer", "Contributor", "Member", "Admin")
NEEDED_ROLE = "Contributor"
SOURCE_CONTROL = ("AzureDevOpsSourceControl", "GitHubSourceControl")
# The tenant settings the pipelines depend on, and when.
SETTINGS = {
    "ServicePrincipalAccessPermissionAPIs": "always",
    "GitIntegrationTenantSwitch": "git",
    "GitHubTenantSettings": "github",
}


# Fabric, as the person who runs the step ------------------------------------


def operator_token(tenant: str | None, resource: str = FABRIC_RESOURCE) -> str:
    """A token of the az sign-in for a resource, in a tenant if given."""
    az = shutil.which("az")
    if az is None:
        raise SystemExit("az is not installed, or not on the PATH.")
    args = [az, "account", "get-access-token", "--resource", resource]
    if tenant:
        args += ["--tenant", tenant]
    process = subprocess.run(
        [*args, "--query", "accessToken", "-o", "tsv"],
        capture_output=True,
        text=True,
        check=False,
    )
    token = process.stdout.strip()
    if process.returncode != 0 or not token:
        where = f" --tenant {tenant}" if tenant else ""
        raise SystemExit(f"Sign in first: az login{where}.")
    common.keep_secret(token)
    return token


class Fabric:
    """The calls of the Fabric API the step makes, with one token."""

    def __init__(self, token: str) -> None:
        self.token = token

    def _request(
        self, method: str, url: str, body: Any = None
    ) -> requests.Response:
        return requests.request(
            method,
            url,
            json=body,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=60,
        )

    def call(
        self, method: str, path: str, body: Any = None
    ) -> tuple[bool, Any]:
        """A call, and its JSON; waits for a long-running one to end."""
        url = path if path.startswith("https://") else f"{API}{path}"
        response = self._request(method, url, body)
        location = response.headers.get("Location")
        if response.status_code == 202 and location:
            return self._wait(location, response.headers.get("Retry-After"))
        return response.ok, _json(response)

    def _wait(self, location: str, retry: str | None) -> tuple[bool, Any]:
        delay = min(int(retry or 2), 10)
        for _ in range(180):
            time.sleep(delay)
            content = _json(self._request("GET", location)) or {}
            status = (
                content.get("status") if isinstance(content, dict) else None
            )
            if status == "Succeeded":
                result = self._request("GET", location.rstrip("/") + "/result")
                return True, _json(result) if result.ok else {}
            if status in ("Failed", "Cancelled"):
                return False, content.get("error") or content
        return False, "the operation did not end in time"

    def listing(self, path: str) -> list[dict[str, Any]]:
        """Every entry of a list, across its pages."""
        found: list[dict[str, Any]] = []
        url: str | None = path
        while url:
            ok, content = self.call("GET", url)
            if not ok or not isinstance(content, dict):
                raise RuntimeError(
                    f"reading {path}: {common.hide(str(content))}"
                )
            found += content.get("value") or []
            url = content.get("continuationUri")
        return found


def _json(response: requests.Response) -> Any:
    try:
        return response.json() if response.content else None
    except ValueError:
        return response.text


def spn_object_id(values: Mapping[str, str]) -> str:
    """The object ID of a service principal, from a token of its own."""
    response = requests.post(
        common.TOKEN_URL.format(tenant=values["FAB_TENANT_ID"]),
        data={
            "grant_type": "client_credentials",
            "client_id": values["FAB_CLIENT_ID"],
            "client_secret": values["FAB_CLIENT_SECRET"],
            "scope": common.FABRIC_SCOPE,
        },
        timeout=60,
    )
    if response.status_code != 200:
        error = _json(response)
        if isinstance(error, dict):
            error = error.get("error_description", error)
        raise RuntimeError(f"the service principal cannot sign in: {error}")
    token = str(response.json()["access_token"])
    common.keep_secret(token)
    payload = token.split(".")[1]
    claims = json.loads(
        base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    )
    return str(claims["oid"])


def spn_token(values: Mapping[str, str]) -> str:
    """A token of the service principal for Fabric."""
    saved = {k: os.environ.get(k) for k in common.CREDENTIALS}
    os.environ.update(values)
    try:
        return common.fabric_token().value
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# init.local.yml -------------------------------------------------------------


def read_local(root: Path = ROOT) -> dict[str, Any]:
    """init.local.yml, the answers kept out of Git, or nothing."""
    file = root / LOCAL
    if not file.is_file():
        return {}
    loaded = yaml.safe_load(file.read_text(encoding="utf-8-sig"))
    return loaded if isinstance(loaded, dict) else {}


def local_capacity(name: str, root: Path = ROOT) -> str | None:
    """The capacity init.local.yml gives an environment: none for Pro."""
    entry = (read_local(root).get("environments") or {}).get(name) or {}
    value = entry.get("capacity") if isinstance(entry, dict) else None
    return str(value) if value else None


def remember(section: str, key: str, root: Path = ROOT, **values: str) -> None:
    """Keep answers of an environment or a tenant in init.local.yml."""
    local = read_local(root)
    entries = local.setdefault(section, {})
    entry = entries.setdefault(key, {})
    entry.update(values)
    (root / LOCAL).write_text(
        "# The answers of init.py that stay out of Git.\n"
        + yaml.safe_dump(local, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def save_capacity(name: str, capacity: str | None, root: Path = ROOT) -> None:
    """Keep the capacity of an environment in init.local.yml."""
    remember("environments", name, root, capacity=capacity or "none")


# The Git repository of the workspace connected to Git -----------------------


@dataclass(frozen=True)
class GitTarget:
    """Where the environment connected to Git is to be connected."""

    provider: dict[str, str]
    # The connection of the person, for GitHub; None for Azure DevOps.
    connection: str | None = None
    problem: str | None = None


def _normal(url: str) -> str:
    url = urllib.parse.unquote(url).strip().lower().rstrip("/")
    return url.removesuffix(".git")


def git_target(
    url: str,
    environment: Environment,
    connections: Sequence[Mapping[str, Any]],
) -> GitTarget:
    """The provider details of the remote, and its connection on GitHub."""
    branch = environment.branches[0] if environment.branches else "develop"
    if init_platform.GITHUB_URL.match(url):
        owner, name = init_platform.github_repository(url).split("/")
        provider = {
            "gitProviderType": "GitHub",
            "ownerName": owner,
            "repositoryName": name,
            "branchName": branch,
            "directoryName": f"/{GIT_FOLDER}",
        }
        web = f"https://github.com/{owner}/{name}"
        found = [
            c
            for c in connections
            if (c.get("connectionDetails") or {}).get("type")
            == "GitHubSourceControl"
            and _normal(str(c["connectionDetails"].get("path", "")))
            == _normal(web)
        ]
        if not found:
            return GitTarget(
                provider,
                problem=(
                    f"no GitHub source control connection of yours points at "
                    f"{web}: create one in Manage connections and gateways, "
                    "with a token that reads and writes the repository"
                ),
            )
        return GitTarget(provider, str(found[0]["id"]))
    where = init_platform.azure_repository(url)
    return GitTarget(
        {
            "gitProviderType": "AzureDevOps",
            "organizationName": where.organization,
            "projectName": where.project,
            "repositoryName": where.repository,
            "branchName": branch,
            "directoryName": f"/{GIT_FOLDER}",
        }
    )


# The actions of one environment ---------------------------------------------


@dataclass
class Plan:
    """What one environment has, lacks, and leaves to the person."""

    actions: list[Action] = field(default_factory=list)
    found: list[str] = field(default_factory=list)
    left: list[str] = field(default_factory=list)


@dataclass
class Workspace:
    """The workspace of an environment, as the actions learn it."""

    id: str | None
    created: bool = False


def _rank(role: str | None) -> int:
    return ROLES.index(role) if role in ROLES else -1


def environment_plan(
    ops: Fabric,
    environment: Environment,
    values: Mapping[str, str],
    capacity: Callable[[], str | None],
    git: GitTarget | None,
    connections: Sequence[Mapping[str, Any]],
    spn: Callable[[Mapping[str, str]], str] = spn_object_id,
    git_credentials: Callable[[Environment, Mapping[str, str]], str]
    | None = None,
    spn_git: Callable[[Mapping[str, str], str], str | None] | None = None,
) -> Plan:
    """The actions of one environment, made with the token of the person."""
    plan = Plan()
    name = environment.name
    wanted = environment.workspace
    found = next(
        (
            w
            for w in ops.listing("/workspaces")
            if str(w.get("id", "")).lower() == wanted.lower()
            or w.get("displayName") == wanted
        ),
        None,
    )
    workspace = Workspace(str(found["id"]) if found else None)

    if found:
        on = "on a capacity" if found.get("capacityId") else "Pro"
        plan.found.append(f"{name}: workspace {wanted} ({on})")
        if environment.git_connected and not found.get("capacityId"):
            plan.left.append(
                f"{name}: Git integration needs the workspace on a capacity"
            )
    elif GUID.fullmatch(wanted):
        plan.left.append(
            f"{name}: no workspace {wanted} that you see; a workspace given "
            "by ID is not made: give its name in environments.yml"
        )
        return plan
    else:
        chosen = capacity()

        def create() -> str:
            body: dict[str, Any] = {"displayName": wanted}
            if chosen:
                body["capacityId"] = chosen
            ok, made = ops.call("POST", "/workspaces", body)
            if not ok:
                raise RuntimeError(str(made))
            workspace.id = str(made["id"])
            workspace.created = True
            return "on a capacity" if chosen else "Pro"

        plan.actions.append(
            Action(
                f"{name}: create workspace {wanted}"
                + (" on the capacity you chose" if chosen else " (Pro)"),
                create,
            )
        )

    object_id: str | None = None
    if not values:
        plan.left.append(
            f"{name}: no .env.{name}: the role of its service principal is "
            "left to you"
        )
    else:
        try:
            object_id = spn(values)
        except (RuntimeError, requests.RequestException) as error:
            plan.left.append(f"{name}: {common.hide(str(error))}")
    if object_id is not None:
        _role(ops, plan, environment, workspace, values, object_id)

    if environment.git_connected and git is not None:
        _git(
            ops,
            plan,
            environment,
            workspace,
            git,
            values,
            object_id is not None,
            git_credentials,
            spn_git,
        )

    if object_id is not None:
        _connections(ops, plan, environment, connections, object_id)
    else:
        for target in sorted(set(environment.connections.values())):
            plan.left.append(
                f"{name}: make its service principal a user of connection "
                f"{target}"
            )
    return plan


def _role(
    ops: Fabric,
    plan: Plan,
    environment: Environment,
    workspace: Workspace,
    values: Mapping[str, str],
    object_id: str,
) -> None:
    name = environment.name
    current: Mapping[str, Any] | None = None
    if workspace.id:
        ok, roles = ops.call(
            "GET", f"/workspaces/{workspace.id}/roleAssignments"
        )
        if not ok:
            plan.left.append(
                f"{name}: cannot read the roles of the workspace (you are "
                "not its Admin or Member): make the service principal a "
                f"{NEEDED_ROLE} of it"
            )
            return
        client = values["FAB_CLIENT_ID"].lower()
        current = next(
            (
                r
                for r in (roles or {}).get("value") or []
                if str(r["principal"].get("id", "")).lower()
                == object_id.lower()
                or str(
                    (r["principal"].get("servicePrincipalDetails") or {}).get(
                        "aadAppId", ""
                    )
                ).lower()
                == client
            ),
            None,
        )
    if current and _rank(current.get("role")) >= _rank(NEEDED_ROLE):
        plan.found.append(f"{name}: service principal is {current['role']}")
        return

    def assign() -> str:
        if workspace.id is None:
            raise RuntimeError("no workspace")
        if current:
            ok, made = ops.call(
                "PATCH",
                f"/workspaces/{workspace.id}/roleAssignments/{current['id']}",
                {"role": NEEDED_ROLE},
            )
        else:
            ok, made = ops.call(
                "POST",
                f"/workspaces/{workspace.id}/roleAssignments",
                {
                    "principal": {"id": object_id, "type": "ServicePrincipal"},
                    "role": NEEDED_ROLE,
                },
            )
        if not ok:
            raise RuntimeError(str(made))
        return NEEDED_ROLE

    plan.actions.append(
        Action(
            f"{name}: make the service principal {NEEDED_ROLE} of the "
            "workspace" + (f" (now {current['role']})" if current else ""),
            assign,
        )
    )


def _git(
    ops: Fabric,
    plan: Plan,
    environment: Environment,
    workspace: Workspace,
    git: GitTarget,
    values: Mapping[str, str],
    has_spn: bool,
    git_credentials: Callable[[Environment, Mapping[str, str]], str] | None,
    spn_git: Callable[[Mapping[str, str], str], str | None] | None,
) -> None:
    name = environment.name
    branch = git.provider["branchName"]
    connected = False
    if workspace.id:
        ok, state = ops.call(
            "GET", f"/workspaces/{workspace.id}/git/connection"
        )
        state = state if ok and isinstance(state, dict) else {}
        if state.get("gitConnectionState") not in (None, "NotConnected"):
            details = state.get("gitProviderDetails") or {}
            on = details.get("branchName")
            folder = str(details.get("directoryName") or "").strip("/")
            if on == branch and folder == GIT_FOLDER:
                plan.found.append(f"{name}: connected to Git, {on}/{folder}")
                connected = True
            else:
                plan.left.append(
                    f"{name}: connected to Git on {on}/{folder or '/'}, not "
                    f"{branch}/{GIT_FOLDER}: disconnect it and run this again"
                )
                return
    if not connected:
        if git.problem:
            plan.left.append(f"{name}: {git.problem}")
            return

        def connect() -> str:
            if workspace.id is None:
                raise RuntimeError("no workspace")
            body: dict[str, Any] = {"gitProviderDetails": git.provider}
            if git.connection:
                body["myGitCredentials"] = {
                    "source": "ConfiguredConnection",
                    "connectionId": git.connection,
                }
            ok, made = ops.call(
                "POST", f"/workspaces/{workspace.id}/git/connect", body
            )
            if not ok:
                raise RuntimeError(str(made))
            # A new workspace takes the branch; one that held items keeps
            # them, and Git gets them when you commit.
            prefer = "PreferRemote" if workspace.created else "PreferWorkspace"
            ok, started = ops.call(
                "POST",
                f"/workspaces/{workspace.id}/git/initializeConnection",
                {"initializationStrategy": prefer},
            )
            if not ok:
                raise RuntimeError(f"connected, but: {started}")
            started = started or {}
            needed = started.get("requiredAction")
            if needed == "UpdateFromGit":
                ok, updated = ops.call(
                    "POST",
                    f"/workspaces/{workspace.id}/git/updateFromGit",
                    {
                        "remoteCommitHash": started.get("remoteCommitHash"),
                        "workspaceHead": started.get("workspaceHead"),
                        "conflictResolution": {
                            "conflictResolutionType": "Workspace",
                            "conflictResolutionPolicy": prefer,
                        },
                        "options": {"allowOverrideItems": True},
                    },
                )
                if not ok:
                    raise RuntimeError(
                        f"connected, but updating failed: {updated}"
                    )
                return f"{branch}/{GIT_FOLDER}, updated from Git"
            if needed == "CommitToGit":
                return (
                    f"{branch}/{GIT_FOLDER}; commit the items of the "
                    "workspace from Source control"
                )
            return f"{branch}/{GIT_FOLDER}"

        plan.actions.append(
            Action(
                f"{name}: connect the workspace to Git, {branch}/{GIT_FOLDER}",
                connect,
            )
        )

    if not has_spn or git_credentials is None:
        plan.left.append(
            f"{name}: the Git credentials of its service principal "
            "(setup_git_credentials.py)"
        )
        return
    if (
        connected
        and workspace.id
        and spn_git is not None
        and spn_git(values, workspace.id) == "ConfiguredConnection"
    ):
        plan.found.append(f"{name}: Git credentials of the service principal")
        return
    plan.actions.append(
        Action(
            f"{name}: set the Git credentials of the service principal "
            "(setup_git_credentials.py)",
            lambda: git_credentials(environment, values),
        )
    )


def _connections(
    ops: Fabric,
    plan: Plan,
    environment: Environment,
    connections: Sequence[Mapping[str, Any]],
    object_id: str,
) -> None:
    name = environment.name
    for target in sorted(set(environment.connections.values())):
        connection = next(
            (
                c
                for c in connections
                if c.get("displayName") == target
                or str(c.get("id", "")).lower() == target.lower()
            ),
            None,
        )
        if connection is None:
            plan.left.append(
                f"{name}: connection {target} not found: create it in Manage "
                "connections and gateways, and run this again"
            )
            continue
        identifier = str(connection["id"])
        ok, roles = ops.call(
            "GET", f"/connections/{identifier}/roleAssignments"
        )
        if not ok:
            plan.left.append(
                f"{name}: cannot read the users of connection {target} (you "
                "are not its owner): make the service principal a user of it"
            )
            continue
        if any(
            str(r["principal"].get("id", "")).lower() == object_id.lower()
            for r in (roles or {}).get("value") or []
        ):
            plan.found.append(
                f"{name}: service principal uses connection {target}"
            )
            continue

        def share(identifier: str = identifier) -> str:
            ok, made = ops.call(
                "POST",
                f"/connections/{identifier}/roleAssignments",
                {
                    "principal": {"id": object_id, "type": "ServicePrincipal"},
                    "role": "User",
                },
            )
            if not ok:
                raise RuntimeError(str(made))
            return "User"

        plan.actions.append(
            Action(
                f"{name}: make the service principal a user of connection "
                f"{target}",
                share,
            )
        )


# The settings of a tenant ---------------------------------------------------


def tenant_settings(
    ops: Fabric, git: bool, github: bool
) -> tuple[list[str], list[str]]:
    """What is in place and what is left, of the settings of a tenant."""
    ok, content = ops.call("GET", "/admin/tenantsettings")
    if not ok or not isinstance(content, dict):
        return [], [
            "the tenant settings (you are not a Fabric administrator): ask "
            "one to enable Service principals can call Fabric public APIs"
            + (" and Git integration" if git else "")
            + ", for a security group with the service principals"
        ]
    wanted = {
        name
        for name, when in SETTINGS.items()
        if when == "always"
        or (when == "git" and git)
        or (when == "github" and github)
    }
    found: list[str] = []
    left: list[str] = []
    for setting in content.get("tenantSettings") or []:
        if setting.get("settingName") not in wanted:
            continue
        title = str(setting.get("title", setting["settingName"])).strip()
        groups = len(setting.get("enabledSecurityGroups") or [])
        if not setting.get("enabled"):
            left.append(f"tenant setting {title}: disabled; enable it")
        elif groups:
            found.append(
                f"tenant setting {title}: enabled for {groups} security "
                "group(s); the service principals must be in one"
            )
        else:
            found.append(f"tenant setting {title}: enabled")
    return found, left


# The step -------------------------------------------------------------------


def git_credentials_script(
    root: Path = ROOT,
) -> Callable[[Environment, Mapping[str, str]], str] | None:
    """A runner of setup_git_credentials.py, when the repository keeps it."""
    script = root / "scripts" / "setup_git_credentials.py"
    if not script.is_file():
        return None

    def run(environment: Environment, values: Mapping[str, str]) -> str:
        process = subprocess.run(
            [sys.executable, str(script), "--environment", environment.name],
            env={**os.environ, **values},
            capture_output=True,
            text=True,
            check=False,
            cwd=root,
        )
        lines = (process.stdout + process.stderr).strip().splitlines()
        last = common.hide(lines[-1]) if lines else ""
        if process.returncode != 0:
            raise RuntimeError(last)
        return last

    return run


def spn_git_source(values: Mapping[str, str], workspace_id: str) -> str | None:
    """The source of the Git credentials of the service principal."""
    try:
        token = spn_token(values)
    except SystemExit:
        return None
    ok, content = Fabric(token).call(
        "GET", f"/workspaces/{workspace_id}/git/myGitCredentials"
    )
    return content.get("source") if ok and isinstance(content, dict) else None


def fabric(
    environments: Sequence[Environment],
    dry_run: bool,
    confirm: Callable[[str], bool],
    choose_capacity: Callable[[Environment, list[dict[str, Any]]], str | None],
    say: Callable[[str], None] = print,
    root: Path = ROOT,
    token: Callable[[str | None], str] = operator_token,
) -> int:
    """Make what the workspaces lack; 1 when an action fails."""
    url = init_platform.remote_url(root)
    github = bool(init_platform.GITHUB_URL.match(url))
    plans: list[Plan] = []
    settings_found: list[str] = []
    settings_left: list[str] = []
    seen_tenants: set[str | None] = set()
    for environment in environments:
        values = init_platform.secrets_of(environment.name, root)
        given = values.get("FAB_TENANT_ID", "").strip().lower() or None
        if environment.tenant and given and given != environment.tenant:
            plans.append(
                Plan(
                    left=[
                        f"{environment.name}: .env.{environment.name} is of "
                        "another tenant than environments.yml gives"
                    ]
                )
            )
            continue
        tenant = environment.tenant or given
        ops = Fabric(token(tenant))
        connections = ops.listing("/connections")
        git = (
            git_target(url, environment, connections)
            if environment.git_connected
            else None
        )

        def capacity(
            environment: Environment = environment, ops: Fabric = ops
        ) -> str | None:
            listed = [
                c
                for c in ops.listing("/capacities")
                if c.get("state") == "Active"
            ]
            chosen = choose_capacity(environment, listed)
            if chosen is None:
                return None
            match = [
                str(c["id"])
                for c in listed
                if chosen.lower()
                in (
                    str(c.get("displayName")).lower(),
                    str(c.get("id")).lower(),
                )
            ]
            if not match:
                raise SystemExit(
                    f"{environment.name}: no active capacity {chosen} that "
                    f"you may use: give its name or ID in {LOCAL}, or none "
                    "for Pro."
                )
            return match[0]

        plans.append(
            environment_plan(
                ops,
                environment,
                values,
                capacity,
                git,
                connections,
                git_credentials=git_credentials_script(root),
                spn_git=spn_git_source,
            )
        )
        if tenant not in seen_tenants:
            seen_tenants.add(tenant)
            in_tenant = [
                e for e in environments if (e.tenant or tenant) == tenant
            ]
            uses_git = any(e.git_connected for e in in_tenant)
            found, left = tenant_settings(ops, uses_git, uses_git and github)
            settings_found += found
            settings_left += left

    found = [common.hide(f) for p in plans for f in p.found] + settings_found
    left = [common.hide(f) for p in plans for f in p.left] + settings_left
    actions = [a for p in plans for a in p.actions]
    return finish(found, actions, left, dry_run, confirm, say)


def finish(
    found: Sequence[str],
    actions: Sequence[Action],
    left: Sequence[str],
    dry_run: bool,
    confirm: Callable[[str], bool],
    say: Callable[[str], None],
) -> int:
    """Tell what a step found and would do, and do it once confirmed."""
    if found:
        say("In place:")
        say("\n".join(f"  {item}" for item in found))
    if actions:
        say("To do:")
        say(
            "\n".join(
                f"  {common.hide(action.description)}" for action in actions
            )
        )
    if left:
        say("Left to you:")
        say("\n".join(f"  {item}" for item in left))
    if dry_run or not actions:
        say("\nDry run: nothing changed." if dry_run else "\nNothing to do.")
        return 0
    if not confirm("Make these changes?"):
        say("Nothing changed.")
        return 1
    outcomes = init_platform.run_actions(actions, say)
    return 0 if all(o.ok for o in outcomes) else 1

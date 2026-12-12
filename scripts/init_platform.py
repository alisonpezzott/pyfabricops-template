"""
The platform step of init.py: what GitHub or Azure DevOps needs to run
the pipelines of this repository, made from environments.yml.

On GitHub (with the gh CLI, signed in): the branches that deploy, made
from the default branch when missing; one environment per environment
deployed by a branch, with the secrets FAB_TENANT_ID, FAB_CLIENT_ID and
FAB_CLIENT_SECRET of its service principal and, when asked, the signed-in
user as a required reviewer; and the protection of each branch with a
pull request and the check status.

On Azure DevOps (with the az CLI, signed in): the branches; one variable
group fabric-<environment> per environment, with FAB-TENANT-ID,
FAB-CLIENT-ID and FAB-CLIENT-SECRET (a secret); one environment of the same
name; the pipelines of ci.yml and deploy.yml; the permission of deploy to
use the groups and environments; and ci as Build Validation of each
branch. A variable group linked to a Key Vault is left as it is.

The credentials of an environment come from .env.<environment> only: an
environment without that file gets everything but its secrets. They go to
the platform through stdin or a request body, never as an argument, and
are never printed. Everything that exists is left as it is, but for the
secrets, which are set again: the step can run again.
"""

from __future__ import annotations

import functools
import json
import re
import shutil
import subprocess
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from dotenv import dotenv_values

import common
from environments import ROOT, Environment

# The resource of Azure DevOps a token of az is asked for.
ADO_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"
BUILD_POLICY = "0609b952-1397-4640-95ec-e00a01b2c241"
ZERO = "0" * 40
GITHUB_SECRETS = ("FAB_TENANT_ID", "FAB_CLIENT_ID", "FAB_CLIENT_SECRET")
# The pipelines of Azure DevOps, by the YAML file each runs.
PIPELINES = {
    "/azure-pipelines/ci.yml": "continuous-integration",
    "/azure-pipelines/deploy.yml": "continuous-deployment",
}


@dataclass(frozen=True)
class Action:
    """One change to the platform, told before it is made."""

    description: str
    run: Callable[[], str]


@dataclass(frozen=True)
class Outcome:
    """What one action did, or why it failed."""

    description: str
    ok: bool
    detail: str


def secrets_of(name: str, root: Path = ROOT) -> dict[str, str]:
    """The credentials of .env.<name>, if that file has all three."""
    file = root / f".env.{name}"
    if not file.is_file():
        return {}
    values = {
        k: v
        for k, v in dotenv_values(file).items()
        if k in common.CREDENTIALS and v
    }
    if len(values) < len(common.CREDENTIALS):
        return {}
    common.keep_secret(values["FAB_CLIENT_SECRET"])
    return values


def deployed(environments: Sequence[Environment]) -> list[Environment]:
    """The environments a branch deploys to."""
    return [e for e in environments if e.branches]


def branches(environments: Sequence[Environment]) -> list[str]:
    """The branches that deploy, but globs such as release/*."""
    found: list[str] = []
    for environment in deployed(environments):
        for branch in environment.branches:
            if not re.search(r"[*?\[]", branch) and branch not in found:
                found.append(branch)
    return found


def tool(name: str) -> str:
    """The path of a CLI; exits when it is not installed."""
    path = shutil.which(name)
    if path is None:
        raise SystemExit(f"{name} is not installed, or not on the PATH.")
    return path


def remote_url(root: Path = ROOT) -> str:
    """The URL of the origin remote of the repository."""
    process = subprocess.run(
        ["git", "-C", str(root), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=False,
    )
    if process.returncode != 0:
        raise SystemExit("No origin remote: push the repository first.")
    return process.stdout.strip()


# GitHub ---------------------------------------------------------------------


GITHUB_URL = re.compile(
    r"(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:)"
    r"(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$"
)


def github_repository(url: str) -> str:
    """owner/name of a GitHub remote; exits for another host."""
    match = GITHUB_URL.match(url)
    if not match:
        raise SystemExit(f"The origin remote is not on GitHub: {url}")
    return f"{match['owner']}/{match['repo']}"


class GitHub:
    """The calls of the gh CLI the step makes."""

    def __init__(self, repository: str, gh: str | None = None) -> None:
        self.repository = repository
        self.gh = gh or tool("gh")

    def run(
        self, args: Sequence[str], stdin: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """gh with these arguments; the input, if any, through stdin."""
        return subprocess.run(
            [self.gh, *args],
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )

    def api(
        self, method: str, path: str, body: Mapping[str, Any] | None = None
    ) -> tuple[bool, Any]:
        """A call of the REST API of GitHub, and its JSON."""
        args = ["api", "-X", method, path]
        if body is not None:
            args += ["--input", "-"]
        process = self.run(
            args, json.dumps(body) if body is not None else None
        )
        try:
            content = json.loads(process.stdout or "null")
        except json.JSONDecodeError:
            content = process.stdout
        return process.returncode == 0, content

    def set_secret(self, environment: str, name: str, value: str) -> None:
        """A secret of an environment, its value through stdin."""
        process = self.run(
            [
                "secret",
                "set",
                name,
                "--env",
                environment,
                "--repo",
                self.repository,
            ],
            value,
        )
        if process.returncode != 0:
            raise RuntimeError(common.hide(process.stderr.strip()))


def github_actions(
    hub: GitHub,
    environments: Sequence[Environment],
    reviewers: Callable[[Environment], bool],
    root: Path = ROOT,
) -> tuple[list[Action], list[str]]:
    """What GitHub lacks, as actions, and what was found in place."""
    repository = hub.repository
    actions: list[Action] = []
    found: list[str] = []
    ok, info = hub.api("GET", f"repos/{repository}")
    if not ok:
        raise SystemExit(
            f"Cannot read {repository} with gh: sign in with gh auth login, "
            "with access to it."
        )
    default = str(info["default_branch"])

    for branch in branches(environments):
        exists, _ = hub.api(
            "GET", f"repos/{repository}/git/ref/heads/{branch}"
        )
        if exists:
            found.append(f"branch {branch}")
            continue

        def make_branch(branch: str = branch) -> str:
            ok, head = hub.api(
                "GET", f"repos/{repository}/git/ref/heads/{default}"
            )
            if not ok:
                raise RuntimeError(f"no branch {default}")
            ok, made = hub.api(
                "POST",
                f"repos/{repository}/git/refs",
                {"ref": f"refs/heads/{branch}", "sha": head["object"]["sha"]},
            )
            if not ok:
                raise RuntimeError(str(made))
            return f"from {default}"

        actions.append(
            Action(f"create branch {branch} from {default}", make_branch)
        )

    me: int | None = None
    for environment in deployed(environments):
        name = environment.name
        exists, current = hub.api(
            "GET", f"repos/{repository}/environments/{name}"
        )
        reviewed = exists and any(
            rule.get("type") == "required_reviewers"
            for rule in (current or {}).get("protection_rules") or []
        )
        wants_reviewer = not reviewed and reviewers(environment)
        if exists and not wants_reviewer:
            found.append(
                f"environment {name}"
                + (" (with reviewers)" if reviewed else "")
            )
        else:
            if wants_reviewer and me is None:
                ok, user = hub.api("GET", "user")
                me = int(user["id"]) if ok else None

            def make_environment(
                name: str = name, reviewer: int | None = None
            ) -> str:
                body: dict[str, Any] = {}
                if reviewer is not None:
                    body["reviewers"] = [{"type": "User", "id": reviewer}]
                ok, made = hub.api(
                    "PUT", f"repos/{repository}/environments/{name}", body
                )
                if not ok:
                    raise RuntimeError(str(made))
                return "with you as reviewer" if reviewer else "made"

            reviewer = me if wants_reviewer else None
            actions.append(
                Action(
                    f"{'update' if exists else 'create'} environment {name}"
                    + (" (required reviewer: you)" if reviewer else ""),
                    functools.partial(make_environment, name, reviewer),
                )
            )
        values = secrets_of(name, root)
        if not values:
            found.append(
                f"no .env.{name}: the secrets of {name} are left to you"
            )
            continue

        def set_secrets(
            name: str = name, values: Mapping[str, str] = values
        ) -> str:
            for secret in GITHUB_SECRETS:
                hub.set_secret(name, secret, values[secret])
            return f"{len(GITHUB_SECRETS)} secrets set"

        actions.append(
            Action(f"set the secrets of {name} from .env.{name}", set_secrets)
        )

    for branch in branches(environments):
        protected, _ = hub.api(
            "GET", f"repos/{repository}/branches/{branch}/protection"
        )
        if protected:
            found.append(f"protection of {branch}")
            continue

        def protect(branch: str = branch) -> str:
            ok, made = hub.api(
                "PUT",
                f"repos/{repository}/branches/{branch}/protection",
                {
                    "required_status_checks": {
                        "strict": False,
                        "contexts": ["check"],
                    },
                    "enforce_admins": False,
                    "required_pull_request_reviews": {
                        "required_approving_review_count": 0
                    },
                    "restrictions": None,
                },
            )
            if not ok:
                message = (
                    made.get("message") if isinstance(made, dict) else made
                )
                raise RuntimeError(
                    f"{message} (a private repository needs GitHub Pro, "
                    "Team or Enterprise for it)"
                )
            return "pull request and check required"

        actions.append(
            Action(
                f"protect {branch}: pull request and the check status",
                protect,
            )
        )
    return actions, found


# Azure DevOps ---------------------------------------------------------------


ADO_URLS = (
    re.compile(
        r"https://(?:[^@/]+@)?dev\.azure\.com/(?P<org>[^/]+)/(?P<project>[^/]+)"
        r"/_git/(?P<repo>[^/]+?)/?$"
    ),
    re.compile(
        r"https://(?P<org>[^./]+)\.visualstudio\.com/(?:DefaultCollection/)?"
        r"(?P<project>[^/]+)/_git/(?P<repo>[^/]+?)/?$"
    ),
    re.compile(
        r"git@ssh\.dev\.azure\.com:v3/(?P<org>[^/]+)/(?P<project>[^/]+)"
        r"/(?P<repo>[^/]+?)/?$"
    ),
)


@dataclass(frozen=True)
class AzureRepository:
    """Where a repository of Azure DevOps lives."""

    organization: str
    project: str
    repository: str

    @property
    def project_url(self) -> str:
        """The base URL of the APIs of the project."""
        project = urllib.parse.quote(self.project)
        return f"https://dev.azure.com/{self.organization}/{project}"


def azure_repository(url: str) -> AzureRepository:
    """The repository of an Azure DevOps remote; exits for another host."""
    for pattern in ADO_URLS:
        match = pattern.match(url)
        if match:
            return AzureRepository(
                *(
                    urllib.parse.unquote(match[k])
                    for k in ("org", "project", "repo")
                )
            )
    raise SystemExit(f"The origin remote is not on Azure DevOps: {url}")


def az_token() -> str:
    """A token of the signed-in az user for Azure DevOps."""
    process = subprocess.run(
        [
            tool("az"),
            "account",
            "get-access-token",
            "--resource",
            ADO_RESOURCE,
            "--query",
            "accessToken",
            "-o",
            "tsv",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if process.returncode != 0 or not process.stdout.strip():
        raise SystemExit("Sign in to Azure DevOps first: az login.")
    token = process.stdout.strip()
    common.keep_secret(token)
    return token


class AzureDevOps:
    """The calls of the REST API of Azure DevOps the step makes."""

    def __init__(self, where: AzureRepository, token: str) -> None:
        self.where = where
        self.token = token

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        version: str = "7.1",
    ) -> tuple[bool, Any]:
        """A call under the project, and its JSON."""
        url = (
            path
            if path.startswith("https://")
            else (f"{self.where.project_url}/_apis/{path}")
        )
        separator = "&" if "?" in url else "?"
        response = requests.request(
            method,
            f"{url}{separator}api-version={version}",
            json=body,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=60,
        )
        try:
            content = response.json()
        except ValueError:
            content = response.text
        return response.ok, content


def _value(content: Any) -> list[dict[str, Any]]:
    """The list of a response of Azure DevOps."""
    if isinstance(content, dict):
        return list(content.get("value") or [])
    return []


def group_body(
    group_name: str,
    values: Mapping[str, str],
    project_id: str,
    where: AzureRepository,
) -> dict[str, Any]:
    """A variable group of the credentials, the secret marked as one."""
    return {
        "name": group_name,
        "type": "Vsts",
        "variables": {
            key.replace("_", "-"): {
                "value": value,
                "isSecret": key == "FAB_CLIENT_SECRET",
            }
            for key, value in values.items()
        },
        "variableGroupProjectReferences": [
            {
                "name": group_name,
                "projectReference": {"id": project_id, "name": where.project},
            }
        ],
    }


def azure_actions(
    ado: AzureDevOps,
    environments: Sequence[Environment],
    root: Path = ROOT,
) -> tuple[list[Action], list[str]]:
    """What Azure DevOps lacks, as actions, and what was found in place."""
    where = ado.where
    actions: list[Action] = []
    found: list[str] = []
    ok, repository = ado.call(
        "GET", f"git/repositories/{urllib.parse.quote(where.repository)}"
    )
    if not ok:
        raise SystemExit(
            f"Cannot read the repository {where.repository} with the az "
            "sign-in: check that it can, and that the remote is right."
        )
    repo_id = str(repository["id"])
    project_id = str(repository["project"]["id"])
    default = str(repository.get("defaultBranch", "refs/heads/main"))

    for branch in branches(environments):
        ok, refs = ado.call(
            "GET", f"git/repositories/{repo_id}/refs?filter=heads/{branch}"
        )
        if any(r.get("name") == f"refs/heads/{branch}" for r in _value(refs)):
            found.append(f"branch {branch}")
            continue

        def make_branch(branch: str = branch) -> str:
            ok, refs = ado.call(
                "GET",
                f"git/repositories/{repo_id}/refs?filter="
                f"{default.removeprefix('refs/')}",
            )
            heads = [r for r in _value(refs) if r.get("name") == default]
            if not heads:
                raise RuntimeError(f"no branch {default}")
            ok, made = ado.call(
                "POST",
                f"git/repositories/{repo_id}/refs",
                [
                    {
                        "name": f"refs/heads/{branch}",
                        "oldObjectId": ZERO,
                        "newObjectId": heads[0]["objectId"],
                    }
                ],
            )
            if not ok:
                raise RuntimeError(str(made))
            return f"from {default.removeprefix('refs/heads/')}"

        actions.append(
            Action(
                f"create branch {branch} from "
                f"{default.removeprefix('refs/heads/')}",
                make_branch,
            )
        )

    ok, groups = ado.call("GET", "distributedtask/variablegroups")
    groups_by_name = {g["name"]: g for g in _value(groups)}
    ok, envs = ado.call("GET", "distributedtask/environments?$top=500")
    envs_by_name = {e["name"]: e for e in _value(envs)}
    # Resources the deploy pipeline is to be allowed to use, once known.
    resources: list[tuple[str, dict[str, Any], str]] = []

    def identifier(table: Mapping[str, Any], key: str) -> str | None:
        """The ID of a group or environment, once it exists."""
        return str(table[key]["id"]) if key in table else None

    for environment in deployed(environments):
        name = environment.name
        group_name = f"fabric-{name}"
        group = groups_by_name.get(group_name)
        values = secrets_of(name, root)
        if group and group.get("type") == "AzureKeyVault":
            found.append(
                f"variable group {group_name} (linked to a Key Vault)"
            )
        elif group and not values:
            found.append(f"variable group {group_name}")
        elif not values:
            found.append(
                f"no .env.{name}: variable group {group_name} is left to you"
            )
        else:

            def write_group(
                group_name: str = group_name,
                values: Mapping[str, str] = values,
                existing: Mapping[str, Any] | None = group,
            ) -> str:
                body = group_body(group_name, values, project_id, where)
                if existing:
                    ok, made = ado.call(
                        "PUT",
                        f"distributedtask/variablegroups/{existing['id']}",
                        body,
                    )
                else:
                    ok, made = ado.call(
                        "POST", "distributedtask/variablegroups", body
                    )
                if not ok:
                    raise RuntimeError(common.hide(str(made)))
                groups_by_name[group_name] = made
                return "secret set" if existing else "made"

            actions.append(
                Action(
                    f"{'update' if group else 'create'} variable group "
                    f"{group_name} from .env.{name}",
                    write_group,
                )
            )
        if group or values:
            resources.append(("variablegroup", groups_by_name, group_name))

        if name in envs_by_name:
            found.append(f"environment {name}")
        else:

            def make_environment(name: str = name) -> str:
                ok, made = ado.call(
                    "POST",
                    "distributedtask/environments",
                    {
                        "name": name,
                        "description": f"{name} of environments.yml",
                    },
                )
                if not ok:
                    raise RuntimeError(str(made))
                envs_by_name[name] = made
                return "made"

            actions.append(
                Action(f"create environment {name}", make_environment)
            )
        resources.append(("environment", envs_by_name, name))

    ok, definitions = ado.call(
        "GET", "build/definitions?includeAllProperties=true"
    )
    by_file: dict[str, int] = {}
    for definition in _value(definitions):
        file = (definition.get("process") or {}).get("yamlFilename")
        if (definition.get("repository") or {}).get("id") == repo_id and file:
            by_file["/" + str(file).lstrip("/")] = int(definition["id"])
    for file, pipeline in PIPELINES.items():
        if file in by_file:
            found.append(f"pipeline {pipeline} ({file.lstrip('/')})")
            continue

        def make_pipeline(file: str = file, pipeline: str = pipeline) -> str:
            ok, made = ado.call(
                "POST",
                "pipelines",
                {
                    "name": pipeline,
                    "folder": "\\",
                    "configuration": {
                        "type": "yaml",
                        "path": file,
                        "repository": {
                            "id": repo_id,
                            "name": where.repository,
                            "type": "azureReposGit",
                        },
                    },
                },
            )
            if not ok:
                raise RuntimeError(str(made))
            by_file[file] = int(made["id"])
            return f"id {made['id']}"

        actions.append(
            Action(
                f"create pipeline {pipeline} ({file.lstrip('/')})",
                make_pipeline,
            )
        )

    deploy_file = "/azure-pipelines/deploy.yml"

    def missing(pipeline: int) -> list[tuple[str, str]]:
        """The groups and environments the pipeline may not use yet."""
        result: list[tuple[str, str]] = []
        for kind, table, key in resources:
            resource = identifier(table, key)
            if resource is None:
                continue
            ok, current = ado.call(
                "GET",
                f"pipelines/pipelinePermissions/{kind}/{resource}",
                version="7.1-preview.1",
            )
            listed = (
                current.get("pipelines") if isinstance(current, dict) else None
            )
            allowed = {
                p.get("id") for p in listed or [] if p.get("authorized")
            }
            if not ok or pipeline not in allowed:
                result.append((kind, resource))
        return result

    def authorize() -> str:
        pipeline = by_file.get(deploy_file)
        if pipeline is None:
            raise RuntimeError("no deploy pipeline")
        done = 0
        for kind, resource in missing(pipeline):
            ok, made = ado.call(
                "PATCH",
                f"pipelines/pipelinePermissions/{kind}/{resource}",
                {"pipelines": [{"id": pipeline, "authorized": True}]},
                version="7.1-preview.1",
            )
            if not ok:
                raise RuntimeError(str(made))
            done += 1
        return f"{done} permission(s) granted" if done else "already allowed"

    known = all(identifier(table, key) for _, table, key in resources)
    if deploy_file in by_file and known and not missing(by_file[deploy_file]):
        found.append("permissions of the deploy pipeline")
    else:
        actions.append(
            Action(
                "allow the deploy pipeline to use the variable groups and "
                "environments",
                authorize,
            )
        )

    ok, policies = ado.call("GET", "policy/configurations")
    validated = {
        scope.get("refName")
        for policy in _value(policies)
        if (policy.get("type") or {}).get("id") == BUILD_POLICY
        for scope in (policy.get("settings") or {}).get("scope") or []
        if scope.get("repositoryId") == repo_id
    }
    for branch in branches(environments):
        ref = f"refs/heads/{branch}"
        if ref in validated:
            found.append(f"build validation of {branch}")
            continue

        def validate(ref: str = ref) -> str:
            pipeline = by_file.get("/azure-pipelines/ci.yml")
            if pipeline is None:
                raise RuntimeError("no ci pipeline")
            ok, made = ado.call(
                "POST",
                "policy/configurations",
                {
                    "isEnabled": True,
                    "isBlocking": True,
                    "type": {"id": BUILD_POLICY},
                    "settings": {
                        "buildDefinitionId": pipeline,
                        "queueOnSourceUpdateOnly": True,
                        "manualQueueOnly": False,
                        "displayName": None,
                        "validDuration": 720.0,
                        "scope": [
                            {
                                "refName": ref,
                                "matchKind": "Exact",
                                "repositoryId": repo_id,
                            }
                        ],
                    },
                },
            )
            if not ok:
                raise RuntimeError(str(made))
            return "ci required"

        actions.append(
            Action(
                f"require the ci pipeline on pull requests to {branch}",
                validate,
            )
        )
    return actions, found


# A new secret ---------------------------------------------------------------


def update_secrets(
    kind: str,
    name: str,
    values: Mapping[str, str],
    root: Path = ROOT,
    hub: GitHub | None = None,
    ado: AzureDevOps | None = None,
) -> str:
    """Put new credentials of an environment in the platform."""
    url = remote_url(root)
    if kind == "github":
        hub = hub or GitHub(github_repository(url))
        for secret in GITHUB_SECRETS:
            hub.set_secret(name, secret, values[secret])
        return f"the secrets of the GitHub environment {name}"
    ado = ado or AzureDevOps(azure_repository(url), az_token())
    where = ado.where
    ok, repository = ado.call(
        "GET", f"git/repositories/{urllib.parse.quote(where.repository)}"
    )
    if not ok:
        raise RuntimeError(f"cannot read the repository {where.repository}")
    group_name = f"fabric-{name}"
    ok, groups = ado.call("GET", "distributedtask/variablegroups")
    group = {g["name"]: g for g in _value(groups)}.get(group_name)
    if group is None:
        raise RuntimeError(
            f"no variable group {group_name}: run init.py platform"
        )
    if group.get("type") == "AzureKeyVault":
        raise RuntimeError(
            f"{group_name} is linked to a Key Vault: put the new secret in it"
        )
    ok, made = ado.call(
        "PUT",
        f"distributedtask/variablegroups/{group['id']}",
        group_body(
            group_name, values, str(repository["project"]["id"]), where
        ),
    )
    if not ok:
        raise RuntimeError(common.hide(str(made)))
    return f"the variable group {group_name}"


# The step -------------------------------------------------------------------


def left_to_do(platform: str, environments: Sequence[Environment]) -> str:
    """What the step cannot do, for the person to do by hand."""
    names = ", ".join(e.name for e in deployed(environments))
    if platform == "github":
        return (
            "Left to you: the service principals and their access to the "
            "workspaces, and the cloud connections of the models (see "
            "init.py doctor)."
        )
    return (
        "Left to you: in Pipelines > Environments, an Exclusive Lock check "
        f"on each of {names}, and an Approval on production; a minimum of "
        "reviewers on the branches, if you want one; the service "
        "principals and their access to the workspaces (see init.py "
        "doctor)."
    )


def run_actions(
    actions: Sequence[Action], say: Callable[[str], None]
) -> list[Outcome]:
    """Run the actions in order; one failing does not stop the others."""
    outcomes: list[Outcome] = []
    for action in actions:
        try:
            detail = action.run()
            outcomes.append(Outcome(action.description, True, detail))
            say(f"done  {action.description}: {detail}")
        except (RuntimeError, KeyError, requests.RequestException) as error:
            detail = common.hide(str(error))[:300]
            outcomes.append(Outcome(action.description, False, detail))
            say(f"FAIL  {action.description}: {detail}")
    return outcomes


def platform(
    kind: str,
    environments: Sequence[Environment],
    dry_run: bool,
    confirm: Callable[[str], bool],
    ask_reviewer: Callable[[Environment], bool],
    say: Callable[[str], None] = print,
    root: Path = ROOT,
) -> int:
    """Make what the platform lacks; 1 when an action fails."""
    url = remote_url(root)
    if kind == "github":
        actions, found = github_actions(
            GitHub(github_repository(url)), environments, ask_reviewer, root
        )
    else:
        where = azure_repository(url)
        actions, found = azure_actions(
            AzureDevOps(where, az_token()), environments, root
        )
    if found:
        say("In place:")
        say("\n".join(f"  {item}" for item in found))
    if actions:
        say("To do:")
        say("\n".join(f"  {action.description}" for action in actions))
    if dry_run or not actions:
        say("\nDry run: nothing changed." if dry_run else "\nNothing to do.")
        say(left_to_do(kind, environments))
        return 0
    if not confirm("Make these changes?"):
        say("Nothing changed.")
        return 1
    outcomes = run_actions(actions, say)
    say(left_to_do(kind, environments))
    return 0 if all(o.ok for o in outcomes) else 1

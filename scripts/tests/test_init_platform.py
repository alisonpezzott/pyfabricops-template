"""Tests of init_platform.py, against fakes of gh and Azure DevOps."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

import common
import init
import init_platform
from environments import Environment, parse
from init_platform import Action, AzureDevOps, AzureRepository, GitHub

TENANT = "11111111-1111-1111-1111-111111111111"
CLIENT = "33333333-3333-3333-3333-333333333333"
SECRET = "not-a-real-secret-value"

CONFIG = """
environments:
  dev:
    workspace: Sales-DEV
    branch: develop
    gitConnected: true
  prod:
    workspace: Sales-PRD
    branch: main
  preview:
    workspace: Sales-PREVIEW
"""


@pytest.fixture
def environments() -> list[Environment]:
    return parse(CONFIG)


def write_env(root: Path, name: str, secret: str = SECRET) -> None:
    (root / f".env.{name}").write_text(
        f"FAB_TENANT_ID={TENANT}\nFAB_CLIENT_ID={CLIENT}\n"
        f"FAB_CLIENT_SECRET={secret}\n",
        encoding="utf-8",
    )


# The remotes -----------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/owner/repo.git",
        "https://github.com/owner/repo",
        "https://token@github.com/owner/repo/",
        "git@github.com:owner/repo.git",
    ],
)
def test_github_repository(url: str) -> None:
    assert init_platform.github_repository(url) == "owner/repo"


def test_github_repository_refuses_another_host() -> None:
    with pytest.raises(SystemExit):
        init_platform.github_repository("https://dev.azure.com/o/p/_git/r")


@pytest.mark.parametrize(
    "url",
    [
        "https://org@dev.azure.com/org/My%20Project/_git/repo",
        "https://org.visualstudio.com/My%20Project/_git/repo",
        "https://org.visualstudio.com/DefaultCollection/My%20Project/_git/repo",
        "git@ssh.dev.azure.com:v3/org/My%20Project/repo",
    ],
)
def test_azure_repository(url: str) -> None:
    where = init_platform.azure_repository(url)
    assert where == AzureRepository("org", "My Project", "repo")
    assert where.project_url == "https://dev.azure.com/org/My%20Project"


def test_azure_repository_refuses_another_host() -> None:
    with pytest.raises(SystemExit):
        init_platform.azure_repository("https://github.com/owner/repo")


# The credentials -------------------------------------------------------------


def test_secrets_come_only_from_the_file_of_the_environment(
    tmp_path: Path,
) -> None:
    write_env(tmp_path, "prod")
    (tmp_path / ".env").write_text(
        "FAB_CLIENT_SECRET=other\n", encoding="utf-8"
    )
    assert init_platform.secrets_of("dev", tmp_path) == {}
    values = init_platform.secrets_of("prod", tmp_path)
    assert values["FAB_CLIENT_SECRET"] == SECRET
    assert SECRET not in common.hide(f"the secret is {SECRET}")


def test_secrets_need_all_three(tmp_path: Path) -> None:
    (tmp_path / ".env.prod").write_text(
        f"FAB_TENANT_ID={TENANT}\nFAB_CLIENT_SECRET={SECRET}\n",
        encoding="utf-8",
    )
    assert init_platform.secrets_of("prod", tmp_path) == {}


def test_branches_leave_globs_out() -> None:
    found = parse(
        CONFIG
        + "  release:\n    workspace: Sales-REL\n    branch: release/*\n"
    )
    assert init_platform.branches(found) == ["develop", "main"]
    assert [e.name for e in init_platform.deployed(found)] == [
        "dev",
        "prod",
        "release",
    ]


# GitHub ----------------------------------------------------------------------


class FakeGh(GitHub):
    """gh against a repository kept in memory."""

    def __init__(
        self,
        refs: Sequence[str] = ("main",),
        environments: dict[str, Any] | None = None,
        protected: Sequence[str] = (),
        protect_fails: bool = False,
    ) -> None:
        super().__init__("owner/repo", gh="gh")
        self.refs = {r: f"sha-{r}" for r in refs}
        self.environments = environments or {}
        self.protected = set(protected)
        self.protect_fails = protect_fails
        self.calls: list[tuple[list[str], str | None]] = []
        self.secrets: dict[tuple[str, str], str] = {}

    def run(
        self, args: Sequence[str], stdin: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(args), stdin))
        if args[0] == "secret":
            self.secrets[(args[4], args[2])] = stdin or ""
            return subprocess.CompletedProcess(list(args), 0, "", "")
        method, path = args[2], args[3].removeprefix("repos/owner/repo")
        body = json.loads(stdin) if stdin else None
        ok, content = self.route(method, path, body)
        return subprocess.CompletedProcess(
            list(args), 0 if ok else 1, json.dumps(content), ""
        )

    def route(self, method: str, path: str, body: Any) -> tuple[bool, Any]:
        if path == "":
            return True, {"default_branch": "main"}
        if path == "user":
            return True, {"id": 42}
        if path.startswith("/git/ref/heads/"):
            name = path.removeprefix("/git/ref/heads/")
            if name in self.refs:
                return True, {"object": {"sha": self.refs[name]}}
            return False, {"message": "Not Found"}
        if path == "/git/refs" and method == "POST":
            name = body["ref"].removeprefix("refs/heads/")
            self.refs[name] = body["sha"]
            return True, {}
        if path.startswith("/environments/"):
            name = path.removeprefix("/environments/")
            if method == "PUT":
                rules = (
                    [{"type": "required_reviewers"}]
                    if body.get("reviewers")
                    else []
                )
                self.environments[name] = {"protection_rules": rules}
                return True, {}
            if name in self.environments:
                return True, self.environments[name]
            return False, {"message": "Not Found"}
        if path.endswith("/protection"):
            name = path.split("/")[2]
            if method == "PUT":
                if self.protect_fails:
                    return False, {"message": "Upgrade to GitHub Pro"}
                self.protected.add(name)
                return True, {}
            return name in self.protected, {}
        raise AssertionError(f"unexpected call {method} {path}")


def run_all(actions: Sequence[Action]) -> list[init_platform.Outcome]:
    return init_platform.run_actions(actions, lambda _: None)


def test_github_makes_what_is_missing(
    tmp_path: Path, environments: list[Environment]
) -> None:
    write_env(tmp_path, "prod")
    hub = FakeGh()
    actions, found = init_platform.github_actions(
        hub, environments, lambda e: e.name == "prod", tmp_path
    )
    described = [a.description for a in actions]
    assert described == [
        "create branch develop from main",
        "create environment dev",
        "create environment prod (required reviewer: you)",
        "set the secrets of prod from .env.prod",
        "protect develop: pull request and the check status",
        "protect main: pull request and the check status",
    ]
    assert "branch main" in found
    assert "no .env.dev: the secrets of dev are left to you" in found
    assert all(o.ok for o in run_all(actions))
    assert hub.refs["develop"] == "sha-main"
    assert hub.environments["prod"]["protection_rules"]
    assert not hub.environments["dev"]["protection_rules"]
    assert hub.secrets[("prod", "FAB_CLIENT_SECRET")] == SECRET
    assert hub.protected == {"develop", "main"}


def test_github_secrets_never_go_in_arguments(
    tmp_path: Path, environments: list[Environment]
) -> None:
    write_env(tmp_path, "prod")
    hub = FakeGh()
    actions, _ = init_platform.github_actions(
        hub, environments, lambda _: False, tmp_path
    )
    run_all(actions)
    assert any(stdin == SECRET for _, stdin in hub.calls)
    assert not any(SECRET in " ".join(args) for args, _ in hub.calls)


def test_github_runs_again_with_nothing_to_do(
    tmp_path: Path, environments: list[Environment]
) -> None:
    hub = FakeGh(
        refs=("main", "develop"),
        environments={
            "dev": {"protection_rules": []},
            "prod": {"protection_rules": [{"type": "required_reviewers"}]},
        },
        protected=("main", "develop"),
    )
    asked: list[str] = []

    def reviewer(environment: Environment) -> bool:
        asked.append(environment.name)
        return False

    actions, found = init_platform.github_actions(
        hub, environments, reviewer, tmp_path
    )
    assert actions == []
    assert "environment prod (with reviewers)" in found
    assert asked == ["dev"]


def test_github_protection_explains_the_plan(
    tmp_path: Path, environments: list[Environment]
) -> None:
    hub = FakeGh(refs=("main", "develop"), protect_fails=True)
    actions, _ = init_platform.github_actions(
        hub, environments, lambda _: False, tmp_path
    )
    failed = [o for o in run_all(actions) if not o.ok]
    assert len(failed) == 2
    assert "GitHub Pro" in failed[0].detail


# Azure DevOps ----------------------------------------------------------------

REPO_ID = "repo-id"


class FakeAdo(AzureDevOps):
    """Azure DevOps against a project kept in memory."""

    def __init__(
        self,
        refs: Sequence[str] = ("main",),
        groups: Sequence[dict[str, Any]] = (),
        environments: Sequence[str] = (),
        pipelines: dict[str, int] | None = None,
        allowed: bool = False,
        validated: Sequence[str] = (),
    ) -> None:
        super().__init__(AzureRepository("org", "project", "repo"), "token")
        self.refs = {f"refs/heads/{r}": f"sha-{r}" for r in refs}
        self.groups = {g["name"]: g for g in groups}
        self.envs = {
            name: {"id": 100 + i, "name": name}
            for i, name in enumerate(environments)
        }
        self.pipelines = dict(pipelines or {})
        self.allowed: set[tuple[str, str]] = set()
        if allowed:
            self.allowed = {
                ("variablegroup", str(g["id"])) for g in self.groups.values()
            } | {("environment", str(e["id"])) for e in self.envs.values()}
        self.validated = {f"refs/heads/{b}" for b in validated}
        self.bodies: list[Any] = []

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        version: str = "7.1",
    ) -> tuple[bool, Any]:
        self.bodies.append(body)
        if path == "git/repositories/repo":
            return True, {
                "id": REPO_ID,
                "project": {"id": "project-id"},
                "defaultBranch": "refs/heads/main",
            }
        if path.startswith(f"git/repositories/{REPO_ID}/refs?filter="):
            name = "refs/" + path.split("filter=")[1]
            value = (
                [{"name": name, "objectId": self.refs[name]}]
                if name in self.refs
                else []
            )
            return True, {"value": value}
        if path == f"git/repositories/{REPO_ID}/refs":
            self.refs[body[0]["name"]] = body[0]["newObjectId"]
            return True, {}
        if path == "distributedtask/variablegroups":
            if method == "POST":
                made = {**body, "id": len(self.groups) + 1}
                self.groups[body["name"]] = made
                return True, made
            return True, {"value": list(self.groups.values())}
        if path.startswith("distributedtask/variablegroups/"):
            return True, {**body, "id": int(path.rsplit("/", 1)[1])}
        if path.startswith("distributedtask/environments"):
            if method == "POST":
                made = {"id": 200 + len(self.envs), "name": body["name"]}
                self.envs[body["name"]] = made
                return True, made
            return True, {"value": list(self.envs.values())}
        if path.startswith("build/definitions"):
            return True, {
                "value": [
                    {
                        "id": i,
                        "process": {"yamlFilename": file},
                        "repository": {"id": REPO_ID},
                    }
                    for file, i in self.pipelines.items()
                ]
            }
        if path == "pipelines":
            made = {"id": 10 + len(self.pipelines)}
            self.pipelines[body["configuration"]["path"]] = made["id"]
            return True, made
        if path.startswith("pipelines/pipelinePermissions/"):
            _, _, kind, resource = path.split("/")
            if method == "PATCH":
                self.allowed.add((kind, resource))
                return True, {}
            deploy = self.pipelines.get("/azure-pipelines/deploy.yml")
            listed = (
                [{"id": deploy, "authorized": True}]
                if (kind, resource) in self.allowed
                else []
            )
            return True, {"pipelines": listed}
        if path == "policy/configurations":
            if method == "POST":
                self.validated.add(body["settings"]["scope"][0]["refName"])
                return True, {}
            return True, {
                "value": [
                    {
                        "type": {"id": init_platform.BUILD_POLICY},
                        "settings": {
                            "scope": [{"refName": r, "repositoryId": REPO_ID}]
                        },
                    }
                    for r in self.validated
                ]
            }
        raise AssertionError(f"unexpected call {method} {path}")


def key_vault(name: str, identifier: int) -> dict[str, Any]:
    return {"id": identifier, "name": name, "type": "AzureKeyVault"}


def test_azure_leaves_a_project_in_place_alone(
    tmp_path: Path, environments: list[Environment]
) -> None:
    write_env(tmp_path, "prod")
    ado = FakeAdo(
        refs=("main", "develop"),
        groups=(key_vault("fabric-dev", 6), key_vault("fabric-prod", 7)),
        environments=("dev", "prod"),
        pipelines={
            "/azure-pipelines/ci.yml": 10,
            "/azure-pipelines/deploy.yml": 11,
        },
        allowed=True,
        validated=("main", "develop"),
    )
    actions, found = init_platform.azure_actions(ado, environments, tmp_path)
    assert actions == []
    assert "variable group fabric-prod (linked to a Key Vault)" in found
    assert "permissions of the deploy pipeline" in found


def test_azure_makes_a_new_project(
    tmp_path: Path, environments: list[Environment]
) -> None:
    write_env(tmp_path, "prod")
    ado = FakeAdo()
    actions, found = init_platform.azure_actions(ado, environments, tmp_path)
    assert [a.description for a in actions] == [
        "create branch develop from main",
        "create environment dev",
        "create variable group fabric-prod from .env.prod",
        "create environment prod",
        "create pipeline continuous-integration (azure-pipelines/ci.yml)",
        "create pipeline continuous-deployment (azure-pipelines/deploy.yml)",
        "allow the deploy pipeline to use the variable groups and "
        "environments",
        "require the ci pipeline on pull requests to develop",
        "require the ci pipeline on pull requests to main",
    ]
    assert "no .env.dev: variable group fabric-dev is left to you" in found
    outcomes = run_all(actions)
    assert all(o.ok for o in outcomes), outcomes
    variables = ado.groups["fabric-prod"]["variables"]
    assert set(variables) == {
        "FAB-TENANT-ID",
        "FAB-CLIENT-ID",
        "FAB-CLIENT-SECRET",
    }
    assert [k for k, v in variables.items() if v["isSecret"]] == [
        "FAB-CLIENT-SECRET"
    ]
    # The group of prod and both environments; dev has no group yet.
    assert len(ado.allowed) == 3
    assert ado.validated == {"refs/heads/main", "refs/heads/develop"}
    again, _ = init_platform.azure_actions(ado, environments, tmp_path)
    assert [a.description for a in again] == [
        "update variable group fabric-prod from .env.prod"
    ]


def test_run_actions_go_on_after_a_failure() -> None:
    common.keep_secret(SECRET)
    said: list[str] = []

    def fail() -> str:
        raise RuntimeError(f"refused {SECRET}")

    outcomes = init_platform.run_actions(
        [Action("first", fail), Action("second", lambda: "fine")], said.append
    )
    assert [o.ok for o in outcomes] == [False, True]
    assert SECRET not in "\n".join(said)
    assert said[1] == "done  second: fine"


# init.py platform ------------------------------------------------------------


def test_platform_of_the_pipelines_the_repository_holds(
    tmp_path: Path,
) -> None:
    (tmp_path / "azure-pipelines").mkdir()
    (tmp_path / "azure-pipelines" / "deploy.yml").write_text("")
    assert init.platform_of(tmp_path) == "azure"


def test_platform_refuses_placeholders(tmp_path: Path) -> None:
    (tmp_path / "environments.yml").write_text(
        "environments:\n  dev:\n    workspace: workspace-name-or-id\n"
        "    branch: develop\n",
        encoding="utf-8",
    )
    (tmp_path / ".gitignore").write_text(".env.*\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="init.py repo"):
        init.run_platform("github", True, True, init.Prompter(), tmp_path)

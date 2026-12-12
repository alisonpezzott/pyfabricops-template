"""Tests of init_fabric.py, against a fake of the Fabric API."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

import init_fabric
import init_platform
from environments import Environment, parse
from init_fabric import Fabric, GitTarget, Plan

CLIENT = "33333333-3333-3333-3333-333333333333"
OBJECT = "44444444-4444-4444-4444-444444444444"
VALUES = {
    "FAB_TENANT_ID": "11111111-1111-1111-1111-111111111111",
    "FAB_CLIENT_ID": CLIENT,
    "FAB_CLIENT_SECRET": "not-a-real-secret-value",
}
ADO = "https://dev.azure.com/org/project/_git/repo"

CONFIG = """
environments:
  dev:
    workspace: Sales-DEV
    branch: develop
    gitConnected: true
  prod:
    workspace: Sales-PRD
    branch: main
    connections:
      Sales DEV: Sales PRD
"""


@pytest.fixture
def environments() -> dict[str, Environment]:
    return {e.name: e for e in parse(CONFIG)}


class FakeFabric(Fabric):
    """Fabric against a tenant kept in memory."""

    def __init__(
        self,
        workspaces: Sequence[dict[str, Any]] = (),
        roles: dict[str, list[dict[str, Any]]] | None = None,
        git: dict[str, dict[str, Any]] | None = None,
        connection_roles: dict[str, list[dict[str, Any]] | None] | None = None,
        required: str = "None",
    ) -> None:
        super().__init__("token")
        self.workspaces = [dict(w) for w in workspaces]
        self.roles = roles or {}
        self.git = git or {}
        self.connection_roles = connection_roles or {}
        self.required = required
        self.posted: list[tuple[str, str, Any]] = []

    def call(
        self, method: str, path: str, body: Any = None
    ) -> tuple[bool, Any]:
        if method != "GET":
            self.posted.append((method, path, body))
        if path == "/workspaces":
            if method == "POST":
                made = {"id": "new-id", **body}
                self.workspaces.append(made)
                return True, made
            return True, {"value": self.workspaces}
        parts = path.strip("/").split("/")
        if parts[0] == "workspaces" and parts[2] == "roleAssignments":
            if parts[1] not in self.roles and method == "GET":
                return False, {"errorCode": "InsufficientPrivileges"}
            return True, {"value": self.roles.get(parts[1], [])}
        if parts[0] == "workspaces" and parts[2] == "git":
            if parts[3] == "connection":
                return True, self.git.get(
                    parts[1], {"gitConnectionState": "NotConnected"}
                )
            if parts[3] == "initializeConnection":
                return True, {
                    "requiredAction": self.required,
                    "remoteCommitHash": "abc",
                    "workspaceHead": None,
                }
            return True, {}
        if parts[0] == "connections":
            listed = self.connection_roles.get(parts[1])
            if listed is None:
                return False, {"errorCode": "Forbidden"}
            return True, {"value": listed}
        raise AssertionError(f"unexpected call {method} {path}")


def plan_of(
    ops: FakeFabric,
    environment: Environment,
    values: Mapping[str, str] = VALUES,
    capacity: str | None = None,
    git: GitTarget | None = None,
    connections: Sequence[Mapping[str, Any]] = (),
    spn_git: str | None = None,
) -> Plan:
    return init_fabric.environment_plan(
        ops,
        environment,
        values,
        lambda: capacity,
        git,
        connections,
        spn=lambda _: OBJECT,
        git_credentials=lambda e, v: "set",
        spn_git=lambda v, w: spn_git,
    )


def run(plan: Plan) -> list[str]:
    outcomes = init_platform.run_actions(plan.actions, lambda _: None)
    assert all(o.ok for o in outcomes), outcomes
    return [o.detail for o in outcomes]


def spn(role: str) -> dict[str, Any]:
    return {
        "id": "assignment",
        "role": role,
        "principal": {
            "id": OBJECT,
            "type": "ServicePrincipal",
            "servicePrincipalDetails": {"aadAppId": CLIENT},
        },
    }


# Workspaces and roles --------------------------------------------------------


def test_a_new_workspace_on_a_capacity(
    environments: dict[str, Environment],
) -> None:
    ops = FakeFabric()
    plan = plan_of(ops, environments["prod"], capacity="capacity-id")
    assert [a.description for a in plan.actions] == [
        "prod: create workspace Sales-PRD on the capacity you chose",
        "prod: make the service principal Contributor of the workspace",
    ]
    assert run(plan) == ["on a capacity", "Contributor"]
    assert ops.posted[0] == (
        "POST",
        "/workspaces",
        {"displayName": "Sales-PRD", "capacityId": "capacity-id"},
    )
    assert ops.posted[1][2] == {
        "principal": {"id": OBJECT, "type": "ServicePrincipal"},
        "role": "Contributor",
    }


def test_a_workspace_given_by_id_is_not_made() -> None:
    environment = parse(
        "environments:\n  prod:\n"
        "    workspace: 55555555-5555-5555-5555-555555555555\n"
        "    branch: main\n"
    )[0]
    plan = plan_of(FakeFabric(), environment)
    assert plan.actions == []
    assert "not made" in plan.left[0]


@pytest.mark.parametrize(
    ("role", "actions"), [("Admin", 0), ("Contributor", 0), ("Viewer", 1)]
)
def test_a_lower_role_is_raised(
    environments: dict[str, Environment], role: str, actions: int
) -> None:
    ops = FakeFabric(
        workspaces=[
            {"id": "w", "displayName": "Sales-PRD", "capacityId": "c"}
        ],
        roles={"w": [spn(role)]},
        connection_roles={"conn": []},
    )
    plan = plan_of(
        ops,
        environments["prod"],
        connections=[{"id": "conn", "displayName": "Sales PRD"}],
    )
    roles = [a for a in plan.actions if "Contributor" in a.description]
    assert len(roles) == actions
    if actions:
        run(Plan(actions=roles))
        assert ops.posted[-1] == (
            "PATCH",
            "/workspaces/w/roleAssignments/assignment",
            {"role": "Contributor"},
        )


def test_roles_the_person_cannot_read_are_left(
    environments: dict[str, Environment],
) -> None:
    ops = FakeFabric(workspaces=[{"id": "w", "displayName": "Sales-PRD"}])
    plan = plan_of(ops, environments["prod"])
    assert not any("Contributor" in a.description for a in plan.actions)
    assert any("cannot read the roles" in item for item in plan.left)


def test_without_credentials_the_service_principal_is_left(
    environments: dict[str, Environment],
) -> None:
    ops = FakeFabric(workspaces=[{"id": "w", "displayName": "Sales-PRD"}])
    plan = plan_of(ops, environments["prod"], values={})
    assert plan.actions == []
    assert any("no .env.prod" in item for item in plan.left)
    assert any("connection Sales PRD" in item for item in plan.left)


# Git -------------------------------------------------------------------------


def ado_target(environment: Environment) -> GitTarget:
    return init_fabric.git_target(ADO, environment, [])


def test_a_new_workspace_takes_the_branch(
    environments: dict[str, Environment],
) -> None:
    ops = FakeFabric(required="UpdateFromGit")
    dev = environments["dev"]
    plan = plan_of(ops, dev, capacity="c", git=ado_target(dev))
    assert [a.description for a in plan.actions][2:] == [
        "dev: connect the workspace to Git, develop/fabric-workspace",
        "dev: set the Git credentials of the service principal "
        "(setup_git_credentials.py)",
    ]
    details = run(plan)
    assert details[2] == "develop/fabric-workspace, updated from Git"
    connect = next(p for p in ops.posted if p[1].endswith("/git/connect"))
    assert connect[2]["gitProviderDetails"] == {
        "gitProviderType": "AzureDevOps",
        "organizationName": "org",
        "projectName": "project",
        "repositoryName": "repo",
        "branchName": "develop",
        "directoryName": "/fabric-workspace",
    }
    initialize = next(p for p in ops.posted if "initialize" in p[1])
    assert initialize[2] == {"initializationStrategy": "PreferRemote"}


def test_a_workspace_with_items_keeps_them(
    environments: dict[str, Environment],
) -> None:
    ops = FakeFabric(
        workspaces=[
            {"id": "w", "displayName": "Sales-DEV", "capacityId": "c"}
        ],
        roles={"w": [spn("Contributor")]},
        required="CommitToGit",
    )
    dev = environments["dev"]
    plan = plan_of(ops, dev, git=ado_target(dev))
    details = run(plan)
    assert "commit the items" in details[0]
    initialize = next(p for p in ops.posted if "initialize" in p[1])
    assert initialize[2] == {"initializationStrategy": "PreferWorkspace"}
    assert not any("updateFromGit" in p[1] for p in ops.posted)


def test_a_workspace_on_another_branch_is_left(
    environments: dict[str, Environment],
) -> None:
    ops = FakeFabric(
        workspaces=[
            {"id": "w", "displayName": "Sales-DEV", "capacityId": "c"}
        ],
        roles={"w": [spn("Contributor")]},
        git={
            "w": {
                "gitConnectionState": "ConnectedAndInitialized",
                "gitProviderDetails": {
                    "branchName": "main",
                    "directoryName": "/",
                },
            }
        },
    )
    dev = environments["dev"]
    plan = plan_of(ops, dev, git=ado_target(dev))
    assert plan.actions == []
    assert any("disconnect it" in item for item in plan.left)


def test_a_workspace_in_place_with_credentials(
    environments: dict[str, Environment],
) -> None:
    ops = FakeFabric(
        workspaces=[
            {"id": "w", "displayName": "Sales-DEV", "capacityId": "c"}
        ],
        roles={"w": [spn("Member")]},
        git={
            "w": {
                "gitConnectionState": "ConnectedAndInitialized",
                "gitProviderDetails": {
                    "branchName": "develop",
                    "directoryName": "/fabric-workspace",
                },
            }
        },
    )
    dev = environments["dev"]
    plan = plan_of(
        ops, dev, git=ado_target(dev), spn_git="ConfiguredConnection"
    )
    assert plan.actions == []
    assert plan.left == []


def test_github_needs_a_connection(
    environments: dict[str, Environment],
) -> None:
    dev = environments["dev"]
    url = "https://github.com/owner/repo.git"
    missing = init_fabric.git_target(url, dev, [])
    assert missing.problem and "GitHub source control" in missing.problem
    found = init_fabric.git_target(
        url,
        dev,
        [
            {
                "id": "gh-connection",
                "connectionDetails": {
                    "type": "GitHubSourceControl",
                    "path": "https://github.com/Owner/repo",
                },
            }
        ],
    )
    assert found.connection == "gh-connection"
    assert found.provider["ownerName"] == "owner"
    ops = FakeFabric(
        workspaces=[
            {"id": "w", "displayName": "Sales-DEV", "capacityId": "c"}
        ],
        roles={"w": [spn("Contributor")]},
    )
    run(Plan(actions=plan_of(ops, dev, git=found).actions[:1]))
    connect = next(p for p in ops.posted if p[1].endswith("/git/connect"))
    assert connect[2]["myGitCredentials"] == {
        "source": "ConfiguredConnection",
        "connectionId": "gh-connection",
    }


# Connections -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("connections", "roles", "outcome"),
    [
        ([], {}, "left"),
        ([{"id": "c", "displayName": "Sales PRD"}], {"c": None}, "left"),
        (
            [{"id": "c", "displayName": "Sales PRD"}],
            {"c": [{"principal": {"id": OBJECT}}]},
            "found",
        ),
        ([{"id": "c", "displayName": "Sales PRD"}], {"c": []}, "action"),
    ],
)
def test_connections(
    environments: dict[str, Environment],
    connections: list[dict[str, Any]],
    roles: dict[str, Any],
    outcome: str,
) -> None:
    ops = FakeFabric(
        workspaces=[
            {"id": "w", "displayName": "Sales-PRD", "capacityId": "c"}
        ],
        roles={"w": [spn("Contributor")]},
        connection_roles=roles,
    )
    plan = plan_of(ops, environments["prod"], connections=connections)
    named = {
        "left": [i for i in plan.left if "Sales PRD" in i],
        "found": [i for i in plan.found if "Sales PRD" in i],
        "action": [a for a in plan.actions if "Sales PRD" in a.description],
    }
    assert [k for k, v in named.items() if v] == [outcome]
    if outcome == "action":
        run(plan)
        assert ops.posted[-1] == (
            "POST",
            "/connections/c/roleAssignments",
            {
                "principal": {"id": OBJECT, "type": "ServicePrincipal"},
                "role": "User",
            },
        )


# Tenant settings -------------------------------------------------------------


class Settings(Fabric):
    def __init__(self, settings: list[dict[str, Any]] | None) -> None:
        super().__init__("token")
        self.settings = settings

    def call(
        self, method: str, path: str, body: Any = None
    ) -> tuple[bool, Any]:
        if self.settings is None:
            return False, {"errorCode": "Unauthorized"}
        return True, {"tenantSettings": self.settings}


def setting(name: str, enabled: bool, groups: int = 0) -> dict[str, Any]:
    return {
        "settingName": name,
        "title": name,
        "enabled": enabled,
        "enabledSecurityGroups": [{}] * groups,
    }


def test_tenant_settings_of_a_person_who_is_no_administrator() -> None:
    found, left = init_fabric.tenant_settings(Settings(None), True, False)
    assert found == []
    assert "not a Fabric administrator" in left[0]


def test_tenant_settings() -> None:
    ops = Settings(
        [
            setting("ServicePrincipalAccessPermissionAPIs", True, 2),
            setting("GitIntegrationTenantSwitch", False),
            setting("GitHubTenantSettings", False),
        ]
    )
    found, left = init_fabric.tenant_settings(ops, git=True, github=False)
    assert found == [
        "tenant setting ServicePrincipalAccessPermissionAPIs: enabled for 2 "
        "security group(s); the service principals must be in one"
    ]
    assert left == [
        "tenant setting GitIntegrationTenantSwitch: disabled; enable it"
    ]


# init.local.yml --------------------------------------------------------------


def test_the_capacity_is_kept_out_of_git(tmp_path: Path) -> None:
    assert init_fabric.local_capacity("prod", tmp_path) is None
    init_fabric.save_capacity("prod", "F4 West", tmp_path)
    init_fabric.save_capacity("dev", None, tmp_path)
    assert init_fabric.local_capacity("prod", tmp_path) == "F4 West"
    assert init_fabric.local_capacity("dev", tmp_path) == "none"

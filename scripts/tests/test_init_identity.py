"""Tests of init_identity.py, against a fake of Microsoft Graph."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

import init_fabric
import init_identity
import init_platform
from environments import Environment, parse
from init_identity import Access, Graph

TENANT_A = "11111111-1111-1111-1111-111111111111"
TENANT_B = "22222222-2222-2222-2222-222222222222"
ME = "55555555-5555-5555-5555-555555555555"
GROUP = "66666666-6666-6666-6666-666666666666"
OLD_SECRET = "old-secret-value-not-real"
NOW = dt.datetime(2026, 12, 12, 10, 0, tzinfo=dt.UTC)
NAME = "fabric-deploy-sales"

CONFIG = f"""
environments:
  dev:
    workspace: Sales-DEV
    branch: develop
    gitConnected: true
    tenant: {TENANT_A}
  prod:
    workspace: Sales-PRD
    branch: main
    tenant: {TENANT_A}
  client-b:
    workspace: Sales
    branch: main
    tenant: {TENANT_B}
"""


@pytest.fixture
def environments() -> dict[str, Environment]:
    return {e.name: e for e in parse(CONFIG)}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "sales"
    folder.mkdir()
    return folder


class FakeGraph(Graph):
    """Graph against a tenant kept in memory."""

    def __init__(
        self,
        apps: Sequence[dict[str, Any]] = (),
        principals: Mapping[str, str] | None = None,
        owners: Mapping[str, Sequence[str]] | None = None,
        groups: Sequence[dict[str, Any]] = (),
        members: Mapping[str, Sequence[str]] | None = None,
        may_create: bool = True,
    ) -> None:
        super().__init__("token", lambda _: None)
        self.apps = [dict(a) for a in apps]
        self.principals = dict(principals or {})
        self.owners = {k: list(v) for k, v in (owners or {}).items()}
        self.groups = list(groups)
        self.members = {k: list(v) for k, v in (members or {}).items()}
        self.may_create = may_create
        self.changes: list[tuple[str, str]] = []
        self.count = 0

    def _app(self, key: str, value: str) -> dict[str, Any] | None:
        return next((a for a in self.apps if a[key] == value), None)

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        retry: bool = False,
    ) -> tuple[int, Any]:
        if method != "GET":
            self.changes.append((method, path.split("?")[0]))
        if path == "/me?$select=id":
            return 200, {"id": ME}
        if path.startswith("/me/transitiveMemberOf"):
            return 200, {"value": []}
        if path == "/policies/authorizationPolicy":
            return 200, {
                "defaultUserRolePermissions": {
                    "allowedToCreateApps": self.may_create
                }
            }
        match = re.fullmatch(r"/applications\(appId='([^']+)'\)\?.*", path)
        if match:
            app = self._app("appId", match[1])
            return (200, app) if app else (404, {"error": {"code": "x"}})
        match = re.fullmatch(
            r"/applications\?\$filter=displayName eq '(.+)'&.*", path
        )
        if match:
            name = match[1]
            return 200, {
                "value": [a for a in self.apps if a["displayName"] == name]
            }
        if path == "/applications" and method == "POST":
            if not self.may_create:
                return 403, {"error": {"message": "Insufficient privileges"}}
            self.count += 1
            made = {
                "id": f"object-{self.count}",
                "appId": f"app-{self.count}",
                "displayName": body["displayName"],
                "passwordCredentials": [],
            }
            self.apps.append(made)
            return 201, made
        match = re.fullmatch(r"/applications/([^/]+)/owners(.*)", path)
        if match:
            if method == "POST":
                self.owners.setdefault(match[1], []).append(ME)
                return 204, None
            return 200, {
                "value": [{"id": o} for o in self.owners.get(match[1], [])]
            }
        match = re.fullmatch(r"/applications/([^/]+)/addPassword", path)
        if match:
            app = self._app("id", match[1])
            assert app is not None
            self.count += 1
            credential = {
                "keyId": f"key-{self.count}",
                "displayName": body["passwordCredential"]["displayName"],
                "endDateTime": body["passwordCredential"]["endDateTime"],
                "hint": "new",
            }
            app["passwordCredentials"].append(credential)
            return 200, {
                **credential,
                "secretText": f"new-secret-{self.count}",
            }
        match = re.fullmatch(r"/applications/([^/]+)/removePassword", path)
        if match:
            app = self._app("id", match[1])
            assert app is not None
            app["passwordCredentials"] = [
                c
                for c in app["passwordCredentials"]
                if c["keyId"] != body["keyId"]
            ]
            return 204, None
        match = re.fullmatch(
            r"/servicePrincipals\(appId='([^']+)'\)\?.*", path
        )
        if match:
            found = self.principals.get(match[1])
            return (200, {"id": found}) if found else (404, {"error": {}})
        if path == "/servicePrincipals":
            self.principals[body["appId"]] = f"sp-{body['appId']}"
            return 201, {"id": f"sp-{body['appId']}"}
        match = re.fullmatch(
            r"/servicePrincipals/([^/]+)/checkMemberGroups", path
        )
        if match:
            return 200, {
                "value": [
                    g
                    for g in body["groupIds"]
                    if match[1] in self.members.get(g, [])
                ]
            }
        match = re.fullmatch(
            r"/groups\?\$filter=displayName eq '(.+)'&.*", path
        )
        if match:
            name = match[1]
            return 200, {
                "value": [g for g in self.groups if g["displayName"] == name]
            }
        match = re.fullmatch(r"/groups/([^/]+)/members/\$ref", path)
        if match:
            member = body["@odata.id"].rsplit("/", 1)[1]
            self.members.setdefault(match[1], []).append(member)
            return 204, None
        raise AssertionError(f"unexpected call {method} {path}")


def existing_app(credentials: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    return {
        "id": "object-0",
        "appId": "app-0",
        "displayName": NAME,
        "passwordCredentials": [dict(c) for c in credentials],
    }


def write_env(
    root: Path, name: str, client: str, tenant: str = TENANT_A
) -> None:
    (root / f".env.{name}").write_text(
        f"FAB_TENANT_ID={tenant}\nFAB_CLIENT_ID={client}\n"
        f"FAB_CLIENT_SECRET={OLD_SECRET}\nOTHER=kept\n",
        encoding="utf-8",
    )


def plan_of(
    graph: FakeGraph,
    environments: Sequence[Environment],
    root: Path,
    group: str | None = "Fabric API",
    admin: bool = False,
    may_register: bool = True,
    sign_in: bool = True,
) -> init_fabric.Plan:
    return init_identity.tenant_plan(
        graph,
        Access(ME, admin, may_register),
        TENANT_A,
        environments,
        NAME,
        group,
        12,
        NOW,
        root,
        lambda _: sign_in,
    )


def run(plan: init_fabric.Plan) -> list[str]:
    outcomes = init_platform.run_actions(plan.actions, lambda _: None)
    assert all(o.ok for o in outcomes), outcomes
    return [o.detail for o in outcomes]


def same_tenant(environments: Mapping[str, Environment]) -> list[Environment]:
    return [environments["dev"], environments["prod"]]


# identity -------------------------------------------------------------------


def test_a_new_tenant_gets_an_app_and_a_secret_per_environment(
    environments: dict[str, Environment], root: Path
) -> None:
    graph = FakeGraph(groups=[{"id": GROUP, "displayName": "Fabric API"}])
    plan = plan_of(graph, same_tenant(environments), root)
    assert [a.description for a in plan.actions] == [
        f"tenant of dev, prod: register the application {NAME}",
        "tenant of dev, prod: make its service principal",
        "dev: a secret of 12 months, into .env.dev",
        "prod: a secret of 12 months, into .env.prod",
        "tenant of dev, prod: add the service principal to Fabric API",
    ]
    details = run(plan)
    assert details[2] == "in .env.dev, until 2027-12-12"
    dev = (root / ".env.dev").read_text(encoding="utf-8")
    assert f"FAB_TENANT_ID={TENANT_A}" in dev
    assert "FAB_CLIENT_ID=app-1" in dev
    assert "FAB_CLIENT_SECRET=new-secret-" in dev
    assert graph.owners["object-1"] == [ME]
    assert graph.members[GROUP] == ["sp-app-1"]
    local = yaml.safe_load((root / init_fabric.LOCAL).read_text())
    assert local["tenants"][TENANT_A] == {"app": "app-1"}
    assert set(local["environments"]) == {"dev", "prod"}
    assert "secret" not in (root / init_fabric.LOCAL).read_text()


def test_a_second_run_has_nothing_to_do(
    environments: dict[str, Environment], root: Path
) -> None:
    graph = FakeGraph(groups=[{"id": GROUP, "displayName": "Fabric API"}])
    run(plan_of(graph, same_tenant(environments), root))
    again = plan_of(graph, same_tenant(environments), root)
    assert again.actions == []
    assert again.left == []
    assert "dev: the secret of .env.dev works" in again.found
    assert (
        "tenant of dev, prod: service principal in Fabric API" in again.found
    )


def test_credentials_of_another_app_are_kept(
    environments: dict[str, Environment], root: Path
) -> None:
    write_env(root, "prod", "someone-elses-app")
    graph = FakeGraph(
        apps=[existing_app()],
        principals={"app-0": "sp-0"},
        owners={"object-0": [ME]},
    )
    plan = plan_of(graph, same_tenant(environments), root, group=None)
    descriptions = [a.description for a in plan.actions]
    assert "dev: a secret of 12 months, into .env.dev" in descriptions
    assert not any(d.startswith("prod:") for d in descriptions)
    assert "prod: keeps the service principal of .env.prod" in plan.found
    assert any("no security group" in item for item in plan.left)


def test_a_secret_that_no_longer_signs_in_is_left_to_rotate(
    environments: dict[str, Environment], root: Path
) -> None:
    write_env(root, "dev", "app-0")
    write_env(root, "prod", "app-0")
    graph = FakeGraph(
        apps=[existing_app()],
        principals={"app-0": "sp-0"},
        owners={"object-0": [ME]},
    )
    plan = plan_of(
        graph, same_tenant(environments), root, group=None, sign_in=False
    )
    assert [a.description for a in plan.actions] == [
        f"tenant of dev, prod: keep the ID of {NAME} in init.local.yml"
    ]
    assert any("rotate --environment dev" in item for item in plan.left)


def test_without_permission_a_handoff_is_written(
    environments: dict[str, Environment], root: Path
) -> None:
    graph = FakeGraph(may_create=False)
    plan = plan_of(graph, same_tenant(environments), root, may_register=False)
    assert [a.description for a in plan.actions] == [
        "tenant of dev, prod: write handoff/identity-dev-prod.md for its IT"
    ]
    assert "never by e-mail or chat" in plan.left[0]
    run(plan)
    text = (root / "handoff" / "identity-dev-prod.md").read_text()
    assert f"az login --tenant {TENANT_A}" in text
    assert "--display-name dev --end-date 2027-12-12" in text
    assert 'az ad group member add --group "Fabric API"' in text
    assert "new-secret" not in text
    assert graph.changes == []


def test_an_app_the_person_does_not_own_goes_to_the_handoff(
    environments: dict[str, Environment], root: Path
) -> None:
    graph = FakeGraph(apps=[existing_app()], principals={"app-0": "sp-0"})
    plan = plan_of(graph, same_tenant(environments), root)
    assert len(plan.actions) == 1
    assert "you do not own" in plan.left[0]
    assert f"tenant of dev, prod: app registration {NAME}" in plan.found


def test_a_refused_registration_writes_the_handoff(
    environments: dict[str, Environment], root: Path
) -> None:
    graph = FakeGraph(may_create=False)
    plan = plan_of(graph, same_tenant(environments), root, group=None)
    outcomes = init_platform.run_actions(plan.actions, lambda _: None)
    assert not outcomes[0].ok
    assert "handoff/identity-dev-prod.md written" in outcomes[0].detail
    assert (root / "handoff" / "identity-dev-prod.md").is_file()
    assert not (root / ".env.dev").exists()


def test_several_apps_of_the_name_are_left(
    environments: dict[str, Environment], root: Path
) -> None:
    graph = FakeGraph(
        apps=[existing_app(), {**existing_app(), "id": "o2", "appId": "a2"}]
    )
    plan = plan_of(graph, same_tenant(environments), root)
    assert plan.actions == []
    assert "several app registrations" in plan.left[0]


def test_each_tenant_has_its_own_app_and_a_tenant_out_of_reach_a_handoff(
    environments: dict[str, Environment],
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graphs = {TENANT_A: FakeGraph()}

    def token(tenant: str | None) -> str:
        if tenant not in graphs:
            raise SystemExit(f"Sign in first: az login --tenant {tenant}.")
        return str(tenant)

    monkeypatch.setattr(
        init_identity, "Graph", lambda token, sleep: graphs[token]
    )
    printed: list[str] = []
    asked: list[str] = []

    def group(tenant: str, members: Sequence[Environment]) -> None:
        asked.append(tenant)

    code = init_identity.identity(
        list(environments.values()),
        False,
        lambda _: True,
        group,
        printed.append,
        root,
        token=token,
        now=NOW,
        sign_in=lambda _: True,
    )
    assert code == 0
    assert sorted(asked) == [TENANT_A, TENANT_B]
    output = "\n".join(printed)
    assert "handoff/identity-client-b.md" in output
    assert (root / "handoff" / "identity-client-b.md").is_file()
    assert (root / ".env.dev").is_file()
    assert not (root / ".env.client-b").exists()
    assert "new-secret" not in output
    assert TENANT_A not in output


def test_credentials_keep_the_other_lines(tmp_path: Path) -> None:
    file = tmp_path / ".env.dev"
    file.write_text(
        "# comment\nFAB_CLIENT_ID=old\nSQL_PASSWORD=x\nFAB_CLIENT_ID=twice\n",
        encoding="utf-8",
    )
    init_identity.write_credentials(
        file, {"FAB_CLIENT_ID": "new", "FAB_CLIENT_SECRET": "s"}
    )
    assert file.read_text(encoding="utf-8").splitlines() == [
        "# comment",
        "FAB_CLIENT_ID=new",
        "SQL_PASSWORD=x",
        "FAB_CLIENT_SECRET=s",
    ]


def test_a_handoff_asks_only_for_the_secrets_missing(
    environments: dict[str, Environment], root: Path
) -> None:
    write_env(root, "dev", "app-0")
    plan = init_identity.handoff_plan(
        TENANT_A, same_tenant(environments), NAME, None, 12, NOW, "asked", root
    )
    run(plan)
    text = (root / "handoff" / "identity-dev-prod.md").read_text()
    assert "--display-name prod" in text
    assert "--display-name dev" not in text
    write_env(root, "prod", "app-0")
    plan = init_identity.handoff_plan(
        TENANT_A, same_tenant(environments), NAME, None, 12, NOW, "asked", root
    )
    assert plan.actions == []
    assert "no handoff" in plan.found[0]


def test_the_handoff_without_a_group_says_what_to_ask() -> None:
    text = init_identity.handoff_text(TENANT_A, NAME, ["prod"], None, 6, NOW)
    assert "group member" not in text
    assert "Service principals can call Fabric public APIs" in text
    assert "--end-date 2027-06-12" in text


# rotate ---------------------------------------------------------------------


def rotate(
    graph: FakeGraph,
    environment: Environment,
    root: Path,
    update: Any = lambda e, v: "updated",
    verify: bool = True,
    sign_in: bool = True,
    remove_old: bool = False,
    printed: list[str] | None = None,
) -> int:
    return init_identity.rotate(
        environment,
        False,
        lambda _: True,
        update,
        lambda _: verify,
        (printed if printed is not None else []).append,
        root,
        remove_old=remove_old,
        token=lambda _: "token",
        now=NOW,
        sign_in=lambda _: sign_in,
        sleep=lambda _: None,
    )


@pytest.fixture
def rotating(root: Path) -> FakeGraph:
    write_env(root, "prod", "app-0")
    init_fabric.remember("environments", "prod", root, credential="key-old")
    old = {
        "keyId": "key-old",
        "displayName": "prod",
        "endDateTime": "2027-01-01T00:00:00Z",
        "hint": "old",
    }
    other = {**old, "keyId": "key-dev", "displayName": "dev"}
    return FakeGraph(apps=[existing_app([old, other])])


def patch_graph(monkeypatch: pytest.MonkeyPatch, graph: FakeGraph) -> None:
    monkeypatch.setattr(
        init_identity, "Graph", lambda token, sleep=None: graph
    )


def test_a_rotation_replaces_the_secret_everywhere(
    environments: dict[str, Environment],
    root: Path,
    rotating: FakeGraph,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_graph(monkeypatch, rotating)
    given: dict[str, str] = {}

    def update(environment: Environment, values: Mapping[str, str]) -> str:
        given.update(values)
        return "the secrets of the GitHub environment prod"

    printed: list[str] = []
    assert (
        rotate(rotating, environments["prod"], root, update, printed=printed)
        == 0
    )
    text = (root / ".env.prod").read_text(encoding="utf-8")
    assert "FAB_CLIENT_SECRET=new-secret-" in text
    assert "OTHER=kept" in text
    assert given["FAB_CLIENT_SECRET"].startswith("new-secret-")
    keys = {c["keyId"] for c in rotating.apps[0]["passwordCredentials"]}
    assert "key-old" not in keys
    assert "key-dev" in keys
    assert init_identity.local_credential("prod", root) in keys
    assert "new-secret" not in "\n".join(printed)


def test_a_platform_that_fails_keeps_the_old_secret(
    environments: dict[str, Environment],
    root: Path,
    rotating: FakeGraph,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_graph(monkeypatch, rotating)

    def refused(environment: Environment, values: Mapping[str, str]) -> str:
        raise RuntimeError("linked to a Key Vault")

    printed: list[str] = []
    assert (
        rotate(rotating, environments["prod"], root, refused, printed=printed)
        == 1
    )
    keys = {c["keyId"] for c in rotating.apps[0]["passwordCredentials"]}
    assert "key-old" in keys
    assert "--remove-old" in "\n".join(printed)
    assert "new-secret" in (root / ".env.prod").read_text(encoding="utf-8")

    assert rotate(rotating, environments["prod"], root, remove_old=True) == 0
    keys = {c["keyId"] for c in rotating.apps[0]["passwordCredentials"]}
    assert keys == {"key-dev", init_identity.local_credential("prod", root)}


def test_a_new_secret_that_does_not_sign_in_changes_nothing(
    environments: dict[str, Environment],
    root: Path,
    rotating: FakeGraph,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_graph(monkeypatch, rotating)
    before = (root / ".env.prod").read_text(encoding="utf-8")
    assert rotate(rotating, environments["prod"], root, sign_in=False) == 1
    assert (root / ".env.prod").read_text(encoding="utf-8") == before
    keys = {c["keyId"] for c in rotating.apps[0]["passwordCredentials"]}
    assert keys == {"key-old", "key-dev"}


def test_a_failed_check_keeps_the_old_secret(
    environments: dict[str, Environment],
    root: Path,
    rotating: FakeGraph,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_graph(monkeypatch, rotating)
    assert rotate(rotating, environments["prod"], root, verify=False) == 1
    keys = {c["keyId"] for c in rotating.apps[0]["passwordCredentials"]}
    assert "key-old" in keys


def test_a_dry_rotation_changes_nothing(
    environments: dict[str, Environment],
    root: Path,
    rotating: FakeGraph,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_graph(monkeypatch, rotating)
    printed: list[str] = []
    code = init_identity.rotate(
        environments["prod"],
        True,
        lambda _: True,
        None,
        lambda _: True,
        printed.append,
        root,
        token=lambda _: "token",
        now=NOW,
    )
    assert code == 0
    assert rotating.changes == []
    assert "5. remove the old secret (1)" in "\n".join(printed)


def test_rotation_needs_credentials(
    environments: dict[str, Environment], root: Path
) -> None:
    with pytest.raises(SystemExit, match="No credentials in .env.prod"):
        rotate(FakeGraph(), environments["prod"], root)


# doctor ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("end", "status"),
    [
        ("2027-06-01T00:00:00Z", "pass"),
        ("2026-12-30T00:00:00Z", "warn"),
        ("2026-12-01T00:00:00Z", "fail"),
    ],
)
def test_the_expiry_of_a_secret(
    root: Path, monkeypatch: pytest.MonkeyPatch, end: str, status: str
) -> None:
    graph = FakeGraph(
        apps=[
            existing_app(
                [
                    {
                        "keyId": "k",
                        "displayName": "prod",
                        "endDateTime": end,
                        "hint": OLD_SECRET[:3],
                    }
                ]
            )
        ]
    )
    patch_graph(monkeypatch, graph)
    values = {
        "FAB_TENANT_ID": TENANT_A,
        "FAB_CLIENT_ID": "app-0",
        "FAB_CLIENT_SECRET": OLD_SECRET,
    }
    found, detail = init_identity.secret_expiry(
        "prod", values, root, lambda _: "token", NOW
    )
    assert found == status
    assert end[:10] in detail


def test_an_expiry_that_cannot_be_read_warns(root: Path) -> None:
    def no_sign_in(tenant: str | None) -> str:
        raise SystemExit("Sign in first")

    values = {
        "FAB_TENANT_ID": TENANT_A,
        "FAB_CLIENT_ID": "app-0",
        "FAB_CLIENT_SECRET": OLD_SECRET,
    }
    assert (
        init_identity.secret_expiry("prod", values, root, no_sign_in)[0]
        == "warn"
    )

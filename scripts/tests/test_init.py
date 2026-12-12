"""Tests of init.py: what repo writes and deletes, and what doctor tells."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

import common
import init
import init_identity
from environments import parse

TENANT_A = "11111111-1111-1111-1111-111111111111"
TENANT_B = "22222222-2222-2222-2222-222222222222"
SECRET = "not-a-real-secret-value"

TEMPLATE_FILES = (
    "environments.yml",
    ".gitignore",
    ".github/workflows/ci.yml",
    ".github/workflows/deploy.yml",
    ".github/workflows/template-quality.yml",
    "azure-pipelines/ci.yml",
    "azure-pipelines/deploy.yml",
    "apps/README.md",
    "scripts/deploy.py",
    "scripts/deploy_app.py",
    "scripts/export_apps.py",
    "scripts/setup_git_credentials.py",
    "scripts/tests/test_deploy.py",
    "tests/README.md",
    "fabric-workspace/README.md",
)

AZURE = """\
parameters:
  - name: environments
    displayName: The environments
    type: object
    default:
      - dev
      - prod
  - name: components
    default: all
"""

PLACEHOLDERS = """\
environments:
  dev:
    workspace: workspace-name-or-id-dev
    branch: develop
    gitConnected: true
  prod:
    workspace: workspace-name-or-id-prod
    branch: main
"""


def make_repository(root: Path) -> Path:
    """A repository as the template makes it, with placeholder content."""
    for name in TEMPLATE_FILES:
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("", encoding="utf-8")
    (root / "environments.yml").write_text(PLACEHOLDERS, encoding="utf-8")
    (root / "azure-pipelines" / "deploy.yml").write_text(
        AZURE, encoding="utf-8"
    )
    (root / ".gitignore").write_text(".env\n.env.*\n", encoding="utf-8")
    return root


def setup(**changes: Any) -> init.Setup:
    """The answers of a repository with dev in Git and prod, on GitHub."""
    answers = init.Setup(
        platform="github",
        git_apps=False,
        keep_tests=True,
        config={
            "environments": {
                "dev": {
                    "workspace": "Sales DEV",
                    "branch": "develop",
                    "gitConnected": True,
                },
                "prod": {
                    "workspace": "Sales PRD",
                    "branch": "main",
                    "tenant": TENANT_A,
                },
            }
        },
    )
    for key, value in changes.items():
        setattr(answers, key, value)
    return answers


def relative(paths: list[Path], root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in paths}


# environments.yml -----------------------------------------------------------


def test_what_is_written_reads_back_as_answered() -> None:
    config = {
        "apps": {"sales": {"item": "Sales App"}},
        "defaults": {"valueSet": "Production"},
        "environments": {
            "dev": {
                "workspace": "Sales DEV",
                "branch": "develop",
                "gitConnected": True,
            },
            "prod": {
                "workspace": "yes",
                "branch": "main",
                "tenant": TENANT_A,
                "parameters": {"Sales": {"Port": "5432", "Server": "a: b"}},
                "connections": {"erp-dev": "erp-prod"},
                "keep": ["Sandbox .*"],
                "apps": {"sales": {"semanticModels": {"sales": "Sales"}}},
            },
            "prod-client-b": {
                "workspace": "Sales PRD",
                "branch": "main",
                "tenant": TENANT_B,
            },
        },
    }
    text = init.render(config)
    assert yaml.safe_load(text) == config
    prod = {e.name: e for e in parse(text)}["prod"]
    assert prod.workspace == "yes"
    assert prod.parameters == {"Sales": {"Port": "5432", "Server": "a: b"}}
    assert prod.value_set == "Production"


def test_the_file_keeps_its_explanations() -> None:
    text = init.render(setup().config)
    assert "# The tenant of the workspace." in text
    assert "# parameters:" in text
    assert "# apps:" in text


# What goes ------------------------------------------------------------------


def test_github_without_apps_keeps_only_what_it_uses(tmp_path: Path) -> None:
    root = make_repository(tmp_path)
    gone = init.deletions(setup(), root)
    assert relative(gone, root) == {
        "scripts/tests",
        ".github/workflows/template-quality.yml",
        "azure-pipelines",
        "scripts/deploy_app.py",
        "apps",
        "scripts/export_apps.py",
    }


def test_azure_without_git_or_tests(tmp_path: Path) -> None:
    root = make_repository(tmp_path)
    answers = setup(platform="azure", keep_tests=False, git_apps=False)
    del answers.config["environments"]["dev"]["gitConnected"]
    answers.config["apps"] = {"sales": {"item": "Sales App"}}
    gone = init.deletions(answers, root)
    assert relative(gone, root) == {
        "scripts/tests",
        ".github",
        "scripts/export_apps.py",
        "scripts/setup_git_credentials.py",
        "tests",
    }


def test_the_azure_list_names_the_environments_and_nothing_else() -> None:
    text = init.azure_list(AZURE, ["dev", "prod", "prod-client-b"])
    parameters = yaml.safe_load(text)["parameters"]
    assert parameters[0]["default"] == ["dev", "prod", "prod-client-b"]
    assert parameters[1] == {"name": "components", "default": "all"}


def test_the_azure_list_keeps_windows_line_ends() -> None:
    text = init.azure_list(AZURE.replace("\n", "\r\n"), ["prod"])
    assert "      - prod\r\n" in text
    assert yaml.safe_load(text)["parameters"][0]["default"] == ["prod"]


# repo -----------------------------------------------------------------------


def test_a_dry_run_writes_nothing(tmp_path: Path) -> None:
    root = make_repository(tmp_path)
    init.repo(setup(), True, lambda _: True, lambda _: None, root)
    assert (root / "environments.yml").read_text() == PLACEHOLDERS
    assert (root / "apps").is_dir()


def test_without_confirmation_nothing_is_written(tmp_path: Path) -> None:
    root = make_repository(tmp_path)
    assert init.repo(setup(), False, lambda _: False, lambda _: None, root)
    assert (root / "environments.yml").read_text() == PLACEHOLDERS


def test_repo_writes_and_deletes(tmp_path: Path) -> None:
    root = make_repository(tmp_path)
    answers = setup(platform="azure")
    answers.config["environments"]["prod-client-b"] = {
        "workspace": "Sales PRD",
        "branch": "main",
        "tenant": TENANT_B,
    }
    assert init.repo(answers, False, lambda _: True, lambda _: None, root) == 0
    written = parse((root / "environments.yml").read_text(encoding="utf-8"))
    assert [e.name for e in written] == ["dev", "prod", "prod-client-b"]
    azure = yaml.safe_load(
        (root / "azure-pipelines" / "deploy.yml").read_text()
    )
    assert azure["parameters"][0]["default"] == [
        "dev",
        "prod",
        "prod-client-b",
    ]
    assert not (root / ".github").exists()
    assert not (root / "scripts" / "tests").exists()
    # The template's placeholders are not worth a backup.
    assert not (root / "environments.yml.bak").exists()


def test_a_filled_file_is_backed_up_before_it_changes(tmp_path: Path) -> None:
    root = make_repository(tmp_path)
    init.repo(setup(), False, lambda _: True, lambda _: None, root)
    first = (root / "environments.yml").read_text(encoding="utf-8")
    changed = setup()
    changed.config["environments"]["prod"]["workspace"] = "Sales PRD 2"
    init.repo(changed, False, lambda _: True, lambda _: None, root)
    assert (root / "environments.yml.bak").read_text(encoding="utf-8") == first


def test_wrong_answers_stop_before_anything_is_written(tmp_path: Path) -> None:
    root = make_repository(tmp_path)
    answers = setup()
    answers.config["environments"]["prod"]["tenant"] = "not-a-tenant"
    with pytest.raises(SystemExit, match="tenant"):
        init.repo(answers, False, lambda _: True, lambda _: None, root)
    assert (root / "environments.yml").read_text() == PLACEHOLDERS


def test_apps_from_git_need_an_environment_in_git() -> None:
    answers = setup(git_apps=True)
    del answers.config["environments"]["dev"]["gitConnected"]
    with pytest.raises(SystemExit, match="connected to Git"):
        init.validate(answers)


def test_answers_from_a_file() -> None:
    answers = init.from_answers(
        "init: { platform: azure, keepTests: false }\n" + PLACEHOLDERS
    )
    assert answers.platform == "azure"
    assert not answers.keep_tests
    assert set(answers.environments) == {"dev", "prod"}


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("init: { platform: gitlab }\n", "platform"),
        ("init: { tests: true }\n", "unknown key tests"),
    ],
)
def test_wrong_answer_files(text: str, error: str) -> None:
    with pytest.raises(SystemExit, match=error):
        init.from_answers(text + PLACEHOLDERS)


# Asking ---------------------------------------------------------------------


def scripted(*answers: str) -> init.Prompter:
    """A prompter that reads these answers, in order."""
    queue = list(answers)
    return init.Prompter(read=lambda _: queue.pop(0), say=lambda _: None)


def test_the_questions_of_a_new_repository(tmp_path: Path) -> None:
    base = init.current(make_repository(tmp_path))
    ask = scripted(
        "",  # platform: github
        "",  # dev connected to Git: yes
        "",
        "Sales DEV",
        "",
        "",  # keep dev, its workspace, branch, tenant
        "",
        "Sales PRD",
        "",
        TENANT_A,  # keep prod
        "y",
        "prod-client-b",
        "Sales PRD",
        "",
        TENANT_B,  # one more client
        "n",  # no more
        "",  # the environment in Git: dev
        "Production",  # value set
        "n",  # no apps from Git
        "y",  # apps from Rayfin
        "y",
        "sales",
        "Sales App",
        "sales",  # one app, one alias
        "",
        "Sales Model",  # to prod
        "n",  # not to prod-client-b
        "n",  # no other app
        "",  # keep tests
    )
    answers = init.ask_setup(ask, base)
    environments = {e.name: e for e in init.validate(answers)}
    assert environments["dev"].git_connected
    assert environments["prod"].tenant == TENANT_A
    assert environments["prod-client-b"].branches == ("main",)
    assert (
        environments["prod"].apps["sales"].semantic_models["sales"].model
        == "Sales Model"
    )
    assert "sales" not in environments["prod-client-b"].apps
    assert environments["prod"].value_set == "Production"


def test_a_second_run_starts_from_the_file(tmp_path: Path) -> None:
    root = make_repository(tmp_path)
    answers = setup()
    answers.config["environments"]["prod"]["parameters"] = {
        "Sales": {"Server": "prd"}
    }
    init.repo(answers, False, lambda _: True, lambda _: None, root)
    ask = scripted(*([""] * 30))
    again = init.ask_setup(ask, init.current(root))
    prod = {e.name: e for e in init.validate(again)}["prod"]
    # What is not asked about stays.
    assert prod.parameters == {"Sales": {"Server": "prd"}}
    assert prod.workspace == "Sales PRD"


def test_a_second_run_keeps_what_the_first_kept(tmp_path: Path) -> None:
    root = make_repository(tmp_path)
    init.repo(
        setup(git_apps=True), False, lambda _: True, lambda _: None, root
    )
    again = init.ask_setup(scripted(*([""] * 30)), init.current(root))
    assert again.git_apps
    assert init.deletions(again, root) == []


def test_a_new_repository_offers_no_apps_from_git(tmp_path: Path) -> None:
    assert not init.current(make_repository(tmp_path)).git_apps


def test_a_tenant_must_be_an_id() -> None:
    ask = scripted("Sales", "main", "contoso", TENANT_A)
    result = init.ask_environment(ask, "prod", {}, "main")
    assert result["tenant"] == TENANT_A


# doctor ---------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """doctor reads no secret expiry from Entra in these tests."""

    def refused(tenant: str | None) -> str:
        raise SystemExit("Sign in first")

    monkeypatch.setattr(init_identity, "graph_token", refused)


@pytest.fixture
def repository(tmp_path: Path) -> Iterator[Path]:
    root = make_repository(tmp_path)
    init.repo(setup(), False, lambda _: True, lambda _: None, root)
    yield root


def credentials_file(root: Path, name: str, tenant: str) -> None:
    (root / f".env.{name}").write_text(
        f"FAB_TENANT_ID={tenant}\nFAB_CLIENT_ID=app\n"
        f"FAB_CLIENT_SECRET={SECRET}\n",
        encoding="utf-8",
    )


def test_the_placeholders_of_the_template_fail(tmp_path: Path) -> None:
    checks, _ = init.check_repository(make_repository(tmp_path))
    assert ("environments.yml", "fail") in {(c.name, c.status) for c in checks}


def test_a_placeholder_in_a_comment_is_no_placeholder(
    repository: Path,
) -> None:
    file = repository / "environments.yml"
    file.write_text(
        file.read_text() + "#   workspace: workspace-name-or-id-of-the-app\n"
    )
    checks, _ = init.check_repository(repository)
    assert {c.status for c in checks} == {"pass"}


def test_credentials_left_out_of_gitignore_fail(repository: Path) -> None:
    (repository / ".gitignore").write_text(".env\n", encoding="utf-8")
    checks, _ = init.check_repository(repository)
    assert (".gitignore", "fail") in {(c.name, c.status) for c in checks}


def test_without_credentials_the_online_checks_are_skipped(
    repository: Path,
) -> None:
    prod = {
        e.name: e for e in parse((repository / "environments.yml").read_text())
    }["prod"]
    checks = init.check_environment(prod, False, repository)
    assert [(c.name, c.status) for c in checks] == [("credentials", "warn")]


def test_credentials_of_another_tenant_stop_before_any_call(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credentials_file(repository, "prod", TENANT_B)

    def no_call() -> None:
        raise AssertionError("no call to Fabric")

    monkeypatch.setattr(common, "fabric_token", no_call)
    prod = {
        e.name: e for e in parse((repository / "environments.yml").read_text())
    }["prod"]
    checks = init.check_environment(prod, False, repository)
    assert checks[-1].name == "tenant"
    assert checks[-1].status == "fail"


class Response:
    def __init__(self, status: int, content: dict[str, Any]) -> None:
        self.status_code = status
        self._content = content

    def json(self) -> dict[str, Any]:
        return self._content


def test_an_environment_in_good_order(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credentials_file(repository, "dev", TENANT_A)
    monkeypatch.setattr(
        common, "fabric_token", lambda: common.Token("token", 3600)
    )
    answers = {
        "/workspaces": Response(
            200,
            {
                "value": [
                    {
                        "id": "w1",
                        "displayName": "Sales DEV",
                        "capacityId": "c1",
                    }
                ]
            },
        ),
        "/workspaces/w1/git/connection": Response(
            200,
            {
                "gitConnectionState": "ConnectedAndInitialized",
                "gitProviderDetails": {
                    "branchName": "develop",
                    "directoryName": "/fabric-workspace",
                },
            },
        ),
        "/workspaces/w1/git/myGitCredentials": Response(
            200, {"source": "ConfiguredConnection"}
        ),
    }
    monkeypatch.setattr(init, "fabric", lambda path, token: answers[path])
    dev = {
        e.name: e for e in parse((repository / "environments.yml").read_text())
    }["dev"]
    checks = init.check_environment(dev, False, repository)
    assert {c.status for c in checks} - {"warn"} == {"pass"}
    assert [c.name for c in checks][-2:] == ["git", "git credentials"]


def test_a_workspace_on_another_branch_fails(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = {
        "/workspaces/w1/git/connection": Response(
            200,
            {
                "gitProviderDetails": {
                    "branchName": "main",
                    "directoryName": "fabric-workspace",
                }
            },
        ),
        "/workspaces/w1/git/myGitCredentials": Response(
            200, {"source": "Automatic"}
        ),
    }
    monkeypatch.setattr(init, "fabric", lambda path, token: responses[path])
    dev = {
        e.name: e for e in parse((repository / "environments.yml").read_text())
    }["dev"]
    checks = init.check_git(dev, "w1", "token")
    assert [c.status for c in checks] == ["fail", "fail"]
    assert "setup_git_credentials" in checks[1].detail


def test_doctor_never_prints_the_secret(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credentials_file(repository, "prod", TENANT_A)

    def refused() -> common.Token:
        raise SystemExit(f"Could not get a token: bad secret {SECRET}")

    monkeypatch.setattr(common, "fabric_token", refused)
    printed: list[str] = []
    assert init.doctor("prod", False, printed.append, repository) == 1
    assert SECRET not in "\n".join(printed)
    assert "sign-in" in "\n".join(printed)

"""
Set up a repository made from this template, and check it.

``repo`` asks what the repository deploys and writes it: environments.yml,
the environments of the Azure DevOps pipeline, and the files of the
template the answers leave unused, which it deletes once you confirm. It
calls nothing outside the repository. Run it again to change the answers:
it starts from what environments.yml says, and keeps what it does not ask
about (parameters, connections, keep). ``--answers`` takes the answers
from a file instead of asking: environments.yml as it should be, plus an
``init`` mapping::

    init:
      platform: github          # or azure
      gitApps: false            # Fabric Apps from the workspace in Git
      keepTests: true           # keep tests/ for the repository's tests
    environments:
      dev: { workspace: Sales-DEV, branch: develop, gitConnected: true }
      prod: { workspace: Sales-PRD, branch: main }

``doctor`` checks the repository and, for each environment deployed by a
branch, its service principal and workspace, with the credentials of
``.env.<environment>`` (or ``.env``): that they authenticate, in the
tenant the environment names, that the workspace is found, and that the
environment connected to Git is on its branch and folder, with Git
credentials, and when its secret expires. ``--plan`` also runs
``deploy.py --plan`` for the others. It changes nothing.

``identity`` makes the service principals in Entra (init_identity.py),
``fabric`` the workspaces (init_fabric.py), ``platform`` the pipelines
(init_platform.py), and ``rotate`` replaces the secret of an environment.

::

    uv run python scripts/init.py repo [--answers FILE] [--dry-run] [--yes]
    uv run python scripts/init.py identity [--handoff] [--dry-run] [--yes]
    uv run python scripts/init.py fabric [--environment ENV] [--dry-run]
    uv run python scripts/init.py platform [--dry-run] [--yes]
    uv run python scripts/init.py doctor [--environment ENV] [--plan]
    uv run python scripts/init.py rotate --environment ENV [--remove-old]

No secret is asked for, written or printed: the credentials stay in the
``.env`` files, which Git ignores.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests
import yaml
from dotenv import dotenv_values

import common
import init_fabric
import init_identity
import init_platform
from environments import (
    CONFIG,
    GUID,
    NAME,
    NOT_CONNECTED,
    ROOT,
    Environment,
    azure_pipelines_mismatch,
    parse,
)

# The value environments.yml of the template holds in place of a workspace.
PLACEHOLDER = "workspace-name-or-id"
# The folder Fabric Git integration writes the items to.
GIT_FOLDER = "fabric-workspace"
API = "https://api.fabric.microsoft.com/v1"
GITHUB = ROOT / ".github"
AZURE = ROOT / "azure-pipelines"
AZURE_DEPLOY = AZURE / "deploy.yml"
PLATFORMS = ("github", "azure")


@dataclass
class Setup:
    """What repo writes: environments.yml, and what the repository keeps."""

    platform: str
    # Fabric Apps written by Git integration, deployed from their definition.
    git_apps: bool
    # Whether tests/ stays, for the repository's own tests.
    keep_tests: bool
    # The content of environments.yml: apps, defaults and environments.
    config: dict[str, Any] = field(default_factory=dict)

    @property
    def environments(self) -> dict[str, dict[str, Any]]:
        """The environments of the configuration, by name."""
        found = self.config.get("environments") or {}
        return found if isinstance(found, dict) else {}

    @property
    def rayfin_apps(self) -> bool:
        """Whether the repository has Fabric Apps from Rayfin projects."""
        return bool(self.config.get("apps"))

    @property
    def git_connected(self) -> bool:
        """Whether an environment is connected to Git."""
        return any(
            raw.get("gitConnected") for raw in self.environments.values()
        )


# Writing environments.yml ---------------------------------------------------


def scalar(value: Any) -> str:
    """A value as YAML reads it back the same, plain when it can be."""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    try:
        if yaml.safe_load(f"k: {text}") == {"k": text}:
            return text
    except yaml.YAMLError:
        pass
    return json.dumps(text, ensure_ascii=False)


def block(content: Mapping[str, Any], indent: int) -> list[str]:
    """A mapping as YAML lines, indented."""
    dumped = yaml.safe_dump(
        dict(content),
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=1000,
    )
    return [" " * indent + line for line in dumped.splitlines()]


HEADER = """\
# Every environment this repository deploys to (see scripts/environments.py).
# Written by scripts/init.py: edit it by hand, or run that again.
# Names: lowercase letters, digits and "-"; each is also the name of an
# environment of GitHub or Azure DevOps, with the credentials of its
# service principal.
"""

APPS_COMMENT = """\
# The Fabric Apps of the repository, one Rayfin project in apps/<name>/
# each (see apps/README.md). An app is deployed only to the environments
# that list it below, and only once its folder holds package.json."""

NO_APPS = (
    APPS_COMMENT
    + """
# apps:
#   sales:
#     item: Sales App            # the name of its item in each workspace
"""
)

DEFAULTS_COMMENT = """\
# What every environment deployed through the API has unless it says
# otherwise: tenant, valueSet, parameters, connections and keep. valueSet
# is the value set made active in every variable library after a
# deployment: every library must have one of this exact name."""

NO_DEFAULTS = (
    DEFAULTS_COMMENT
    + """
# defaults:
#   valueSet: Production
"""
)

GIT_COMMENT = """\
  # The environment Fabric Git integration writes: its workspace is
  # connected to its branch, on the fabric-workspace folder. No run deploys
  # its items; a run of its branch updates it from Git, and deploy.py reads
  # its items to translate their IDs into those of the others."""

TENANT_COMMENT = """\
    # The tenant of the workspace. When given, a run whose credentials are
    # of another tenant stops before it calls Fabric."""

EXAMPLES = """\
    # The text parameters of each semantic model, by model and parameter
    # name. Quote every value: YAML reads 5432 as a number and yes as true.
    # parameters:
    #   Sales:
    #     Server: "<server>.database.windows.net"

    # The connection of this environment in place of each connection of
    # dev, by name or ID, such as the source of a mirrored database.
    # connections:
    #   sql-erp-dev: sql-erp-prod

    # The orphans --allow-deletions leaves in the workspace, as regular
    # expressions matched against the whole display name.
    # keep:
    #   - "Sandbox .*"
"""

# The order of the keys of an environment in the file.
ORDER = (
    "workspace",
    "branch",
    "gitConnected",
    "tenant",
    "valueSet",
    "parameters",
    "connections",
    "keep",
    "apps",
)


def render_environment(
    name: str, raw: Mapping[str, Any], examples: bool
) -> list[str]:
    """The lines of one environment, with what explains it."""
    lines: list[str] = []
    if raw.get("gitConnected"):
        lines.append(GIT_COMMENT)
    lines.append(f"  {name}:")
    for key in ("workspace", "branch"):
        if raw.get(key) is not None:
            value = raw[key]
            if isinstance(value, list):
                lines += block({key: value}, 4)
            else:
                lines.append(f"    {key}: {scalar(value)}")
    if raw.get("gitConnected"):
        lines.append("    gitConnected: true")
    if raw.get("tenant"):
        lines.append(TENANT_COMMENT)
        lines.append(f"    tenant: {scalar(raw['tenant'])}")
    else:
        lines.append(TENANT_COMMENT)
        lines.append("    # tenant: 00000000-0000-0000-0000-000000000000")
    rest = {
        k: raw[k]
        for k in ORDER[4:]
        if k in raw and raw[k] not in (None, {}, [])
    }
    rest.update(
        {k: v for k, v in raw.items() if k not in ORDER and v is not None}
    )
    if rest:
        lines += block(rest, 4)
    if examples and not raw.get("gitConnected"):
        missing = [
            k for k in ("parameters", "connections", "keep") if k not in rest
        ]
        if missing == ["parameters", "connections", "keep"]:
            lines.append("")
            lines.append(EXAMPLES.rstrip("\n"))
    return lines


def render(config: Mapping[str, Any]) -> str:
    """environments.yml for a configuration, with comments."""
    parts = [HEADER]
    apps = config.get("apps")
    if apps:
        parts.append(APPS_COMMENT + "\n" + "\n".join(block({"apps": apps}, 0)))
    else:
        parts.append(NO_APPS.rstrip("\n"))
    defaults = config.get("defaults")
    if defaults:
        parts.append(
            DEFAULTS_COMMENT
            + "\n"
            + "\n".join(block({"defaults": defaults}, 0))
        )
    else:
        parts.append(NO_DEFAULTS.rstrip("\n"))
    environments = config.get("environments") or {}
    lines = ["environments:"]
    examples = True
    for index, (name, raw) in enumerate(environments.items()):
        if index:
            lines.append("")
        lines += render_environment(name, raw or {}, examples)
        if not (raw or {}).get("gitConnected"):
            examples = False
    parts.append("\n".join(lines))
    return "\n\n".join(parts) + "\n"


# What the repository keeps -------------------------------------------------


def deletions(setup: Setup, root: Path = ROOT) -> list[Path]:
    """The files and folders of the template the answers leave unused."""
    candidates = [
        root / "scripts" / "tests",
        root / ".github" / "workflows" / "template-quality.yml",
    ]
    if setup.platform == "github":
        candidates.append(root / "azure-pipelines")
    else:
        candidates.append(root / ".github")
    if not setup.rayfin_apps:
        candidates += [root / "scripts" / "deploy_app.py", root / "apps"]
    if not setup.git_apps:
        candidates.append(root / "scripts" / "export_apps.py")
    if not setup.git_connected:
        candidates.append(root / "scripts" / "setup_git_credentials.py")
    if not setup.keep_tests:
        candidates.append(root / "tests")
    found = [path for path in candidates if path.exists()]
    # A folder that goes takes what is in it.
    return [
        path
        for path in found
        if not any(path != other and other in path.parents for other in found)
    ]


def azure_list(text: str, names: Sequence[str]) -> str:
    """deploy.yml of Azure DevOps with these names in its environments."""
    lines = text.splitlines(keepends=True)
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if line.strip() == "- name: environments"
        ),
        None,
    )
    if start is None:
        raise SystemExit(f"{AZURE_DEPLOY.name}: no environments parameter.")
    default = next(
        i for i in range(start, len(lines)) if lines[i].strip() == "default:"
    )
    indent = lines[default][
        : len(lines[default]) - len(lines[default].lstrip())
    ]
    end = default + 1
    while (
        end < len(lines)
        and lines[end].strip().startswith("- ")
        and (len(lines[end]) - len(lines[end].lstrip()) > len(indent))
    ):
        end += 1
    newline = "\r\n" if lines[default].endswith("\r\n") else "\n"
    items = [f"{indent}  - {name}{newline}" for name in names]
    return "".join(lines[: default + 1] + items + lines[end:])


# Asking -------------------------------------------------------------------


class Prompter:
    """Asks the questions of repo, with a default for each."""

    def __init__(
        self,
        read: Callable[[str], str] = input,
        say: Callable[[str], None] = print,
    ) -> None:
        self.read = read
        self.say = say

    def text(
        self,
        question: str,
        default: str | None = None,
        required: bool = True,
        check: Callable[[str], str | None] | None = None,
    ) -> str:
        """A line of text; blank takes the default."""
        hint = f" [{default}]" if default else ""
        while True:
            answer = self.read(f"{question}{hint}: ").strip() or default or ""
            if not answer and required:
                self.say("  An answer is needed.")
                continue
            problem = check(answer) if (check and answer) else None
            if problem:
                self.say(f"  {problem}")
                continue
            return answer

    def yes(self, question: str, default: bool) -> bool:
        """Yes or no."""
        hint = "Y/n" if default else "y/N"
        while True:
            answer = self.read(f"{question} [{hint}]: ").strip().lower()
            if not answer:
                return default
            if answer in ("y", "yes", "s", "sim"):
                return True
            if answer in ("n", "no", "nao", "não"):
                return False
            self.say("  Answer y or n.")

    def choice(
        self, question: str, options: Sequence[str], default: str
    ) -> str:
        """One of some options."""
        listed = "/".join(options)
        return self.text(
            f"{question} ({listed})",
            default,
            check=lambda a: None if a in options else f"One of {listed}.",
        )


def _name(taken: Sequence[str]) -> Callable[[str], str | None]:
    """A check of a new name: its form, and that it is free."""

    def check(answer: str) -> str | None:
        if not NAME.fullmatch(answer):
            return "Lowercase letters, digits and '-'."
        if answer in taken:
            return f"{answer} is taken."
        return None

    return check


def _tenant(answer: str) -> str | None:
    """A check of a tenant ID."""
    return None if GUID.fullmatch(answer) else "The ID of a tenant (a GUID)."


def placeholders(text: str) -> bool:
    """Whether a workspace of environments.yml is still the template's."""
    try:
        loaded = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return False
    environments = (
        loaded.get("environments") if isinstance(loaded, dict) else None
    )
    return isinstance(environments, dict) and any(
        isinstance(raw, dict)
        and str(raw.get("workspace", "")).startswith(PLACEHOLDER)
        for raw in environments.values()
    )


def _workspace(raw: Mapping[str, Any]) -> str | None:
    """The workspace of an environment, unless it is the placeholder."""
    workspace = raw.get("workspace")
    if not isinstance(workspace, str) or workspace.startswith(PLACEHOLDER):
        return None
    return workspace


def ask_environment(
    ask: Prompter, name: str, raw: Mapping[str, Any], branch: str
) -> dict[str, Any]:
    """The workspace, branch and tenant of an environment."""
    result = dict(raw)
    result["workspace"] = ask.text(
        f"  Workspace of {name} (name or ID)", _workspace(raw)
    )
    current = raw.get("branch")
    result["branch"] = ask.text(
        f"  Branch that deploys to {name}",
        current if isinstance(current, str) else branch,
    )
    tenant = ask.text(
        f"  Tenant of {name} (ID; blank: not checked)",
        raw.get("tenant") or None,
        required=False,
        check=_tenant,
    )
    if tenant:
        result["tenant"] = tenant.lower()
    else:
        result.pop("tenant", None)
    return result


def ask_apps(
    ask: Prompter, base: Setup, environments: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """The Fabric Apps of Rayfin projects, and where each goes."""
    declared: dict[str, Any] = {}
    apps = dict(base.config.get("apps") or {})
    targets = [
        name
        for name, raw in environments.items()
        if not raw.get("gitConnected") and raw.get("branch")
    ]
    names = list(apps)
    while True:
        if names:
            name = names.pop(0)
            if not ask.yes(f"Keep the app {name}?", True):
                for raw in environments.values():
                    (raw.get("apps") or {}).pop(name, None)
                continue
        elif ask.yes("Add a Fabric App from a Rayfin project?", not declared):
            name = ask.text(
                "  Folder of the app in apps/", check=_name(list(declared))
            )
        else:
            break
        item = ask.text(
            f"  Name of the {name} item in the workspaces",
            (apps.get(name) or {}).get("item"),
        )
        declared[name] = {"item": item}
        first: dict[str, Any] = next(
            (
                raw["apps"][name]
                for raw in environments.values()
                if name in (raw.get("apps") or {})
            ),
            {},
        )
        aliases = ask.text(
            f"  Semantic model aliases the code of {name} reads "
            "(comma-separated; blank: none)",
            ", ".join(first.get("semanticModels") or {}) or None,
            required=False,
        )
        wanted = [a.strip() for a in aliases.split(",") if a.strip()]
        for target in targets:
            raw = environments[target]
            current = (raw.get("apps") or {}).get(name)
            if not ask.yes(f"  Deploy {name} to {target}?", True):
                (raw.get("apps") or {}).pop(name, None)
                continue
            entry = dict(current or {})
            models = dict(entry.get("semanticModels") or {})
            entry["semanticModels"] = {
                alias: ask.text(
                    f"    Semantic model of {alias} in {target} (name or ID)",
                    models.get(alias)
                    if isinstance(models.get(alias), str)
                    else None,
                )
                for alias in wanted
            } or None
            if entry["semanticModels"] is None:
                entry.pop("semanticModels")
            raw.setdefault("apps", {})[name] = entry
    for raw in environments.values():
        if raw.get("apps") == {}:
            raw.pop("apps")
    return declared


def ask_setup(ask: Prompter, base: Setup) -> Setup:
    """The answers of repo, asked one by one from those of base."""
    platform = ask.choice("CI platform", PLATFORMS, base.platform)
    connected = ask.yes(
        "Is dev connected to Git (Fabric Git integration)?",
        base.git_connected,
    )
    existing = dict(base.environments) or {
        "dev": {"branch": "develop"},
        "prod": {"branch": "main"},
    }
    environments: dict[str, dict[str, Any]] = {}
    for name, raw in existing.items():
        ask.say(f"\nEnvironment {name}")
        if not ask.yes(f"Keep {name}?", True):
            continue
        environments[name] = ask_environment(
            ask, name, raw or {}, "develop" if not environments else "main"
        )
    while ask.yes(
        "\nAdd an environment? (each client on the same branch is one more)",
        False,
    ):
        name = ask.text("  Name", check=_name(list(environments)))
        environments[name] = ask_environment(ask, name, {}, "main")
    if not environments:
        raise SystemExit("No environment: nothing to deploy to.")
    git_name = None
    if connected:
        current = next(
            (n for n, r in environments.items() if r.get("gitConnected")),
            next(iter(environments)),
        )
        git_name = ask.choice(
            "Which environment is connected to Git",
            list(environments),
            current,
        )
    for name, raw in environments.items():
        if name == git_name:
            raw["gitConnected"] = True
            for key in NOT_CONNECTED:
                raw.pop(key, None)
        else:
            raw.pop("gitConnected", None)

    defaults = dict(base.config.get("defaults") or {})
    value_set = ask.text(
        "Value set made active in the variable libraries (blank: none)",
        defaults.get("valueSet"),
        required=False,
    )
    if value_set:
        defaults["valueSet"] = value_set
    else:
        defaults.pop("valueSet", None)

    git_apps = connected and ask.yes(
        "Fabric Apps from the workspace connected to Git (no Node)?",
        base.git_apps,
    )
    rayfin = ask.yes(
        "Fabric Apps from Rayfin projects in apps/?", base.rayfin_apps
    )
    apps = ask_apps(ask, base, environments) if rayfin else {}
    if not rayfin:
        for raw in environments.values():
            raw.pop("apps", None)
    keep_tests = ask.yes(
        "Keep tests/ for the repository's own tests?", base.keep_tests
    )
    config: dict[str, Any] = {}
    if apps:
        config["apps"] = apps
    if defaults:
        config["defaults"] = defaults
    config["environments"] = environments
    return Setup(platform, git_apps, keep_tests, config)


# Reading what there is ------------------------------------------------------


def current(root: Path = ROOT) -> Setup:
    """The answers the repository gives as it is, for defaults."""
    config_file = root / CONFIG.name
    config: dict[str, Any] = {}
    if config_file.is_file():
        loaded = yaml.safe_load(config_file.read_text(encoding="utf-8-sig"))
        if isinstance(loaded, dict):
            config = {
                k: loaded[k]
                for k in ("apps", "defaults", "environments")
                if loaded.get(k)
            }
    has_github = (root / ".github").is_dir()
    has_azure = (root / "azure-pipelines").is_dir()
    platform = "azure" if has_azure and not has_github else "github"
    # The template holds every script; once repo ran, what stayed tells.
    pristine = config_file.is_file() and placeholders(
        config_file.read_text(encoding="utf-8-sig")
    )
    git_apps = (root / "scripts" / "export_apps.py").is_file() and (
        not pristine or any((root / GIT_FOLDER).glob("*.AppBackend"))
    )
    keep_tests = (root / "tests").is_dir()
    return Setup(platform, git_apps, keep_tests, config)


def from_answers(text: str) -> Setup:
    """The answers of a file: environments.yml with an init mapping."""
    loaded = yaml.safe_load(text) or {}
    if not isinstance(loaded, dict):
        raise SystemExit("The answers are not a mapping.")
    init = loaded.pop("init", None) or {}
    if not isinstance(init, dict):
        raise SystemExit("init of the answers is not a mapping.")
    unknown = set(init) - {"platform", "gitApps", "keepTests"}
    if unknown:
        raise SystemExit(f"init: unknown key {', '.join(sorted(unknown))}.")
    platform = init.get("platform", "github")
    if platform not in PLATFORMS:
        raise SystemExit(f"init: platform is one of {', '.join(PLATFORMS)}.")
    return Setup(
        platform=platform,
        git_apps=bool(init.get("gitApps", False)),
        keep_tests=bool(init.get("keepTests", True)),
        config=loaded,
    )


def validate(setup: Setup) -> list[Environment]:
    """The environments of the answers; exits when they are wrong."""
    environments = parse(render(setup.config))
    if setup.git_apps and not setup.git_connected:
        raise SystemExit(
            "Fabric Apps from Git need an environment connected to Git."
        )
    return environments


# repo -----------------------------------------------------------------------


def _relative(path: Path, root: Path) -> str:
    """A path of the repository, for a message."""
    shown = path.relative_to(root).as_posix()
    return shown + "/" if path.is_dir() else shown


def next_steps(setup: Setup, environments: Sequence[Environment]) -> str:
    """What is left to do, after repo."""
    signed = "gh auth login" if setup.platform == "github" else "az login"
    lines = [
        "Next steps:",
        "- Push the repository.",
        "- Make a service principal per tenant, its secrets in "
        ".env.<environment>, signed in with az login: uv run python "
        "scripts/init.py identity (or put credentials you have there, see "
        ".env.example)",
        "- Make the workspaces ready, signed in with az login: "
        "uv run python scripts/init.py fabric",
    ]
    if setup.git_connected:
        lines.append(
            "- Commit the items of the workspace connected to Git, if it "
            "held some, from Source control."
        )
    lines += [
        f"- Make the pipelines and their settings, signed in with {signed}: "
        "uv run python scripts/init.py platform",
        "- Check everything: uv run python scripts/init.py doctor --plan",
    ]
    return "\n".join(lines)


def repo(
    setup: Setup,
    dry_run: bool,
    confirm: Callable[[str], bool],
    say: Callable[[str], None] = print,
    root: Path = ROOT,
) -> int:
    """Write what the answers say, and delete what they leave unused."""
    environments = validate(setup)
    text = render(setup.config)
    config_file = root / CONFIG.name
    deployed = [e.name for e in environments if e.branches]
    azure_file = root / "azure-pipelines" / "deploy.yml"
    azure_text: str | None = None
    if setup.platform == "azure" and azure_file.is_file():
        azure_text = azure_list(
            azure_file.read_text(encoding="utf-8"), deployed
        )
    gone = deletions(setup, root)

    say(f"\n{CONFIG.name}:\n")
    say(text)
    if azure_text is not None:
        say(
            "azure-pipelines/deploy.yml: the environments parameter lists "
            + ", ".join(deployed)
            + "."
        )
    if gone:
        say("To delete:")
        say("\n".join(f"  {_relative(p, root)}" for p in gone))
    if dry_run:
        say("\nDry run: nothing written.")
        return 0
    if not confirm("Write this and delete what is listed?"):
        say("Nothing written.")
        return 1

    if config_file.is_file():
        before = config_file.read_text(encoding="utf-8-sig")
        if before != text and not placeholders(before):
            backup = config_file.with_name(CONFIG.name + ".bak")
            backup.write_text(before, encoding="utf-8")
            say(f"The former {CONFIG.name} is in {backup.name}.")
    config_file.write_text(text, encoding="utf-8")
    if azure_text is not None:
        azure_file.write_text(azure_text, encoding="utf-8")
    for path in gone:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    mismatch = azure_pipelines_mismatch(environments, azure_file)
    if mismatch:
        raise SystemExit(mismatch)
    say(f"\nWritten. {next_steps(setup, environments)}")
    return 0


# doctor ---------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    """The outcome of one check."""

    where: str
    name: str
    status: str  # pass, warn or fail
    detail: str


def credentials(name: str, root: Path = ROOT) -> tuple[dict[str, str], str]:
    """The credentials of an environment, and the file they come from."""
    for file in (root / f".env.{name}", root / ".env"):
        if file.is_file():
            values = {
                k: v
                for k, v in dotenv_values(file).items()
                if k in common.CREDENTIALS and v
            }
            if values:
                return values, file.name
    return {}, ""


@contextmanager
def using(values: Mapping[str, str]) -> Iterator[None]:
    """The process environment with these credentials, for a while."""
    saved = {k: os.environ.get(k) for k in common.CREDENTIALS}
    for key in common.CREDENTIALS:
        os.environ.pop(key, None)
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def fabric(path: str, token: str) -> requests.Response:
    """A GET of the Fabric API."""
    url = path if path.startswith("https://") else f"{API}{path}"
    return requests.get(
        url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


def find_workspace(workspace: str, token: str) -> dict[str, Any] | None:
    """The workspace of a name or ID the service principal sees, if any."""
    url: str | None = "/workspaces"
    while url:
        response = fabric(url, token)
        if response.status_code != 200:
            raise RuntimeError(f"listing workspaces: {response.status_code}")
        content = response.json()
        for found in content.get("value") or []:
            if str(found.get("id", "")).lower() == workspace.lower() or (
                found.get("displayName") == workspace
            ):
                return dict(found)
        url = content.get("continuationUri")
    return None


def check_git(
    environment: Environment, workspace_id: str, token: str
) -> list[Check]:
    """The Git connection of the environment connected to Git."""
    where = environment.name
    response = fabric(f"/workspaces/{workspace_id}/git/connection", token)
    if response.status_code != 200:
        return [
            Check(where, "git", "fail", f"connection: {response.status_code}")
        ]
    content = response.json()
    if content.get("gitConnectionState") == "NotConnected":
        return [Check(where, "git", "fail", "the workspace is not connected")]
    details = content.get("gitProviderDetails") or {}
    checks: list[Check] = []
    branch = details.get("branchName")
    folder = str(details.get("directoryName") or "").strip("/")
    if environment.branches and branch not in environment.branches:
        checks.append(
            Check(
                where,
                "git",
                "fail",
                f"on branch {branch}, not {environment.branches[0]}",
            )
        )
    elif folder != GIT_FOLDER:
        checks.append(
            Check(
                where,
                "git",
                "fail",
                f"on folder {folder or '/'}, not {GIT_FOLDER}",
            )
        )
    else:
        checks.append(
            Check(where, "git", "pass", f"{branch}, folder {GIT_FOLDER}")
        )
    mine = fabric(f"/workspaces/{workspace_id}/git/myGitCredentials", token)
    source = mine.json().get("source") if mine.status_code == 200 else None
    if source == "ConfiguredConnection":
        checks.append(Check(where, "git credentials", "pass", "set"))
    else:
        checks.append(
            Check(
                where,
                "git credentials",
                "fail",
                f"{source or mine.status_code}: run "
                "uv run python scripts/setup_git_credentials.py",
            )
        )
    return checks


def run_plan(environment: Environment, values: Mapping[str, str]) -> Check:
    """deploy.py --plan for an environment deployed through the API."""
    process = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "deploy.py"),
            "--environment",
            environment.name,
            "--plan",
        ],
        env={**os.environ, **values},
        capture_output=True,
        text=True,
        check=False,
    )
    output = (process.stdout + process.stderr).strip().splitlines()
    last = common.hide(output[-1]) if output else ""
    return Check(
        environment.name,
        "plan",
        "pass" if process.returncode == 0 else "fail",
        last,
    )


def check_environment(
    environment: Environment, plan: bool, root: Path = ROOT
) -> list[Check]:
    """The checks of one environment, with its own credentials."""
    where = environment.name
    values, source = credentials(where, root)
    if len(values) < len(common.CREDENTIALS):
        return [
            Check(
                where,
                "credentials",
                "warn",
                f"none in .env.{where} or .env: online checks skipped",
            )
        ]
    common.keep_secret(values["FAB_CLIENT_SECRET"])
    checks = [Check(where, "credentials", "pass", f"from {source}")]
    tenant = values["FAB_TENANT_ID"].strip().lower()
    if environment.tenant and tenant != environment.tenant:
        checks.append(
            Check(
                where,
                "tenant",
                "fail",
                f"the credentials of {source} are of another tenant",
            )
        )
        return checks
    checks.append(
        Check(
            where,
            "tenant",
            "pass" if environment.tenant else "warn",
            "matches" if environment.tenant else "not given: not checked",
        )
    )
    status, detail = init_identity.secret_expiry(where, values, root)
    checks.append(Check(where, "secret", status, detail))
    with using(values):
        try:
            token = common.fabric_token().value
        except SystemExit as error:
            checks.append(Check(where, "sign-in", "fail", str(error)))
            return checks
        checks.append(Check(where, "sign-in", "pass", "token issued"))
        try:
            workspace = find_workspace(environment.workspace, token)
        except (RuntimeError, requests.RequestException) as error:
            checks.append(
                Check(where, "workspace", "fail", common.hide(str(error)))
            )
            return checks
        if workspace is None:
            checks.append(
                Check(
                    where,
                    "workspace",
                    "fail",
                    "not found, or the service principal has no role in it",
                )
            )
            return checks
        kind = "on a capacity" if workspace.get("capacityId") else "Pro"
        checks.append(Check(where, "workspace", "pass", f"found, {kind}"))
        if environment.git_connected:
            checks += check_git(environment, str(workspace["id"]), token)
        elif plan:
            checks.append(run_plan(environment, values))
    return checks


def check_repository(
    root: Path = ROOT,
) -> tuple[list[Check], list[Environment]]:
    """The checks of the files, and the environments they give."""
    checks: list[Check] = []
    config_file = root / CONFIG.name
    text = config_file.read_text(encoding="utf-8-sig")
    try:
        environments = parse(text)
    except SystemExit as error:
        return [Check("repository", CONFIG.name, "fail", str(error))], []
    if placeholders(text):
        checks.append(
            Check(
                "repository",
                CONFIG.name,
                "fail",
                "still holds the placeholders of the template: run "
                "init.py repo",
            )
        )
    else:
        checks.append(Check("repository", CONFIG.name, "pass", "valid"))
    mismatch = azure_pipelines_mismatch(
        environments, root / "azure-pipelines" / "deploy.yml"
    )
    if mismatch:
        checks.append(Check("repository", "azure-pipelines", "fail", mismatch))
    ignored = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    if ".env.*" not in ignored:
        checks.append(
            Check(
                "repository",
                ".gitignore",
                "fail",
                "does not ignore .env.*, which holds credentials",
            )
        )
    return checks, environments


def doctor(
    only: str | None,
    plan: bool,
    say: Callable[[str], None] = print,
    root: Path = ROOT,
) -> int:
    """Check the repository and each environment; 1 when one fails."""
    checks, environments = check_repository(root)
    for environment in environments:
        if only and environment.name != only:
            continue
        if not environment.branches and not only:
            continue
        checks += check_environment(environment, plan, root)
    marks = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}
    width = max((len(c.where) for c in checks), default=0)
    for check in checks:
        say(
            f"{marks[check.status]}  {check.where:<{width}}  "
            f"{check.name}: {common.hide(check.detail)}"
        )
    failed = sum(c.status == "fail" for c in checks)
    say(f"\n{failed} failed." if failed else "\nAll good.")
    return 1 if failed else 0


# The platform ---------------------------------------------------------------


def platform_of(root: Path = ROOT) -> str:
    """github or azure: the pipelines the repository holds, or its remote."""
    has_github = (root / ".github" / "workflows" / "deploy.yml").is_file()
    has_azure = (root / "azure-pipelines" / "deploy.yml").is_file()
    if has_github != has_azure:
        return "github" if has_github else "azure"
    url = init_platform.remote_url(root)
    return "github" if "github.com" in url else "azure"


def run_platform(
    kind: str | None,
    dry_run: bool,
    yes: bool,
    ask: Prompter,
    root: Path = ROOT,
) -> int:
    """The platform step, with the answers of the person."""
    environments = ready_environments(root)

    def reviewer(environment: Environment) -> bool:
        default = "prod" in environment.name
        if yes or dry_run:
            return default
        return ask.yes(
            f"Require your approval to deploy to {environment.name}?", default
        )

    return init_platform.platform(
        kind or platform_of(root),
        environments,
        dry_run,
        confirm=(lambda _: True) if yes else (lambda q: ask.yes(q, False)),
        ask_reviewer=reviewer,
        say=ask.say,
        root=root,
    )


# The workspaces -------------------------------------------------------------


def ready_environments(root: Path = ROOT) -> list[Environment]:
    """The environments of a repository fit to set up; exits otherwise."""
    checks, environments = check_repository(root)
    failed = [c for c in checks if c.status == "fail"]
    if failed or not environments:
        raise SystemExit(
            "Fix the repository first:\n"
            + "\n".join(f"  {c.name}: {c.detail}" for c in failed)
        )
    return environments


def ask_capacity(
    ask: Prompter,
    environment: Environment,
    capacities: Sequence[Mapping[str, Any]],
) -> str | None:
    """The capacity of a new workspace, by number; blank for Pro."""
    ask.say(
        f"The capacities you may use, for the workspace of {environment.name}:"
    )
    for number, capacity in enumerate(capacities, 1):
        ask.say(
            f"  {number}. {capacity.get('displayName')} "
            f"({capacity.get('sku')}, {capacity.get('region')})"
        )
    numbers = [str(n) for n in range(1, len(capacities) + 1)]
    answer = ask.text(
        "Its capacity (a number; blank for Pro)",
        required=False,
        check=lambda a: (
            None if a in numbers else f"One of {', '.join(numbers)}."
        ),
    )
    return str(capacities[int(answer) - 1]["id"]) if answer else None


def run_fabric(
    only: str | None,
    dry_run: bool,
    yes: bool,
    ask: Prompter,
    root: Path = ROOT,
) -> int:
    """The fabric step, with the answers of the person."""
    environments = [
        e for e in ready_environments(root) if only is None or e.name == only
    ]
    if not environments:
        raise SystemExit(f"No environment {only} in {CONFIG.name}.")

    def choose(
        environment: Environment, capacities: list[dict[str, Any]]
    ) -> str | None:
        kept = init_fabric.local_capacity(environment.name, root)
        if kept is not None:
            return None if kept == "none" else kept
        if yes or dry_run or not capacities:
            return None
        chosen = ask_capacity(ask, environment, capacities)
        init_fabric.save_capacity(environment.name, chosen, root)
        return chosen

    return init_fabric.fabric(
        environments,
        dry_run,
        confirm=(lambda _: True) if yes else (lambda q: ask.yes(q, False)),
        choose_capacity=choose,
        say=ask.say,
        root=root,
    )


# The service principals -----------------------------------------------------


def run_identity(
    dry_run: bool,
    yes: bool,
    handoff: bool,
    months: int,
    ask: Prompter,
    root: Path = ROOT,
) -> int:
    """The identity step, with the answers of the person."""
    environments = ready_environments(root)

    def choose(tenant: str, members: Sequence[Environment]) -> str | None:
        kept = init_identity.local_tenant(tenant, root).get("group")
        if kept:
            return None if kept == "none" else str(kept)
        if yes or dry_run:
            return None
        names = ", ".join(e.name for e in members)
        answer = ask.text(
            "Security group the Fabric administrator allows to call the "
            f"Fabric APIs, in the tenant of {names} (name or ID; blank: "
            "none)",
            required=False,
        )
        init_fabric.remember("tenants", tenant, root, group=answer or "none")
        return answer or None

    return init_identity.identity(
        environments,
        dry_run,
        confirm=(lambda _: True) if yes else (lambda q: ask.yes(q, False)),
        choose_group=choose,
        say=ask.say,
        root=root,
        months=months,
        handoff=handoff,
    )


def platform_update(
    root: Path = ROOT,
) -> Callable[[Environment, Mapping[str, str]], str] | None:
    """What puts new credentials in the platform, if it can be told."""
    try:
        kind = platform_of(root)
    except SystemExit:
        return None

    def update(environment: Environment, values: Mapping[str, str]) -> str:
        if not environment.branches:
            return "no branch deploys it: no secret to set"
        return init_platform.update_secrets(
            kind, environment.name, values, root
        )

    return update


def run_rotate(
    name: str,
    dry_run: bool,
    yes: bool,
    remove_old: bool,
    months: int,
    ask: Prompter,
    root: Path = ROOT,
) -> int:
    """The rotate step, with the answers of the person."""
    found = [e for e in ready_environments(root) if e.name == name]
    if not found:
        raise SystemExit(f"No environment {name} in {CONFIG.name}.")

    def verify(environment: Environment) -> bool:
        checks = check_environment(environment, False, root)
        for check in checks:
            if check.status == "fail":
                ask.say(f"  {check.name}: {common.hide(check.detail)}")
        return all(c.status != "fail" for c in checks)

    return init_identity.rotate(
        found[0],
        dry_run,
        confirm=(lambda _: True) if yes else (lambda q: ask.yes(q, False)),
        update_platform=platform_update(root),
        verify=verify,
        say=ask.say,
        root=root,
        months=months,
        remove_old=remove_old,
    )


def months(text: str) -> int:
    """The months a new secret lasts."""
    value = int(text)
    if not 1 <= value <= init_identity.MAX_MONTHS:
        raise argparse.ArgumentTypeError(
            f"from 1 to {init_identity.MAX_MONTHS}"
        )
    return value


# The command ----------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Set up the repository, or check it."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    steps = parser.add_subparsers(dest="step", required=True)
    setup = steps.add_parser(
        "repo", help="write environments.yml and remove what is unused"
    )
    setup.add_argument(
        "--answers", type=Path, help="take the answers from this file"
    )
    setup.add_argument(
        "--dry-run", action="store_true", help="show, write nothing"
    )
    setup.add_argument(
        "--yes", action="store_true", help="write without asking to confirm"
    )
    check = steps.add_parser("doctor", help="check the repository")
    check.add_argument("--environment", help="only this environment")
    check.add_argument(
        "--plan",
        action="store_true",
        help="also run deploy.py --plan for each environment",
    )
    make = steps.add_parser(
        "platform",
        help="make the branches, environments, secrets and pipelines",
    )
    make.add_argument(
        "--platform",
        choices=("github", "azure"),
        help="where the pipelines run (default: what the repository holds)",
    )
    make.add_argument(
        "--dry-run", action="store_true", help="show, change nothing"
    )
    make.add_argument(
        "--yes",
        action="store_true",
        help="change without asking; reviewers only on names with prod",
    )
    ready = steps.add_parser(
        "fabric",
        help="make the workspaces, roles, Git connection and connections",
    )
    ready.add_argument("--environment", help="only this environment")
    ready.add_argument(
        "--dry-run", action="store_true", help="show, change nothing"
    )
    ready.add_argument(
        "--yes",
        action="store_true",
        help="change without asking; a new workspace takes the capacity "
        f"of {init_fabric.LOCAL}, or none",
    )
    who = steps.add_parser(
        "identity",
        help="make a service principal per tenant and a secret per "
        "environment, or a handoff for its IT",
    )
    who.add_argument(
        "--handoff",
        action="store_true",
        help="write the handoff of each tenant, change nothing in Entra",
    )
    who.add_argument(
        "--months",
        type=months,
        default=init_identity.MONTHS,
        help="how long a new secret lasts (default: %(default)s)",
    )
    who.add_argument(
        "--dry-run", action="store_true", help="show, change nothing"
    )
    who.add_argument(
        "--yes", action="store_true", help="change without asking"
    )
    turn = steps.add_parser(
        "rotate", help="replace the secret of an environment"
    )
    turn.add_argument("--environment", required=True)
    turn.add_argument(
        "--months",
        type=months,
        default=init_identity.MONTHS,
        help="how long the new secret lasts (default: %(default)s)",
    )
    turn.add_argument(
        "--remove-old",
        action="store_true",
        help="only remove the secrets the last rotation left",
    )
    turn.add_argument(
        "--dry-run", action="store_true", help="show, change nothing"
    )
    turn.add_argument(
        "--yes", action="store_true", help="change without asking"
    )
    args = parser.parse_args(argv)
    if args.step == "doctor":
        return doctor(args.environment, args.plan)
    ask = Prompter()
    if args.step == "platform":
        return run_platform(args.platform, args.dry_run, args.yes, ask)
    if args.step == "fabric":
        return run_fabric(args.environment, args.dry_run, args.yes, ask)
    if args.step == "identity":
        return run_identity(
            args.dry_run, args.yes, args.handoff, args.months, ask
        )
    if args.step == "rotate":
        return run_rotate(
            args.environment,
            args.dry_run,
            args.yes,
            args.remove_old,
            args.months,
            ask,
        )
    if args.answers:
        answers = from_answers(args.answers.read_text(encoding="utf-8-sig"))
    else:
        answers = ask_setup(ask, current())
    return repo(
        answers,
        args.dry_run,
        confirm=(lambda _: True)
        if args.yes
        else (lambda q: ask.yes(q, False)),
    )


if __name__ == "__main__":
    sys.exit(main())

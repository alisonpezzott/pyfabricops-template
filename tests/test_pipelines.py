"""Checks that the pipelines of this repository fit environments.yml."""

from __future__ import annotations

import yaml

from environments import ROOT, read_all


def test_azure_pipelines_lists_every_environment_of_a_branch() -> None:
    """
    Azure DevOps needs the environments when it compiles the pipeline, so
    the deploy pipeline lists them; an environment of environments.yml
    that a branch deploys to and the list lacks would never be deployed.
    """
    pipeline = yaml.safe_load(
        (ROOT / "azure-pipelines" / "deploy.yml").read_text(encoding="utf-8")
    )
    (parameter,) = (
        p for p in pipeline["parameters"] if p["name"] == "environments"
    )
    deployed = sorted(e.name for e in read_all() if e.branches)
    assert sorted(parameter["default"]) == deployed, (
        "List the environments of environments.yml that have a branch in "
        "the environments parameter of azure-pipelines/deploy.yml."
    )

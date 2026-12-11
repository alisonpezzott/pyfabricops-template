# tests/

The tests of this repository: yours. The scripts carry their own tests in
`scripts/tests/`, which the template checks; you may delete that folder.

| Where | When it runs | With |
| :--- | :--- | :--- |
| `tests/test_*.py` | On every pull request, by the CI | No secret, no workspace: the files of the repository |
| `tests/post_deploy/test_*.py` | After each deploy, in the job of each environment | The credentials of that environment |

While a folder holds no `test_*.py`, its step is skipped. Both run with
`pytest` from the `test` group of `pyproject.toml`; the scripts are on the
path, so a test may import `environments` to read `environments.yml`.

## A test of the files

Checks what a pull request changes before it reaches a workspace, such as
a measure every report relies on:

```python
"""The Sales model keeps the measures its reports use."""

from environments import ROOT

MODEL = ROOT / "fabric-workspace" / "Sales.SemanticModel" / "definition"


def test_the_sales_model_has_total_sales() -> None:
    tables = (MODEL / "tables").glob("*.tmdl")
    text = "\n".join(t.read_text(encoding="utf-8") for t in tables)
    assert "measure 'Total Sales'" in text
```

Run them as the CI does:

```bash
uv run pytest tests
```

## A test of the workspace, after a deploy

`tests/post_deploy/` runs once the workspace and the apps of an
environment are deployed, with `ENVIRONMENT` and the `FAB_*` credentials
of that environment set. A failing test fails the deploy job, after the
deploy: it tells you the environment is wrong, it does not undo it.

```python
"""The workspace of the environment holds the Sales model."""

import os

import pyfabricops as pf

from common import check_tenant, load_credentials
from environments import read_environment

ENVIRONMENT = read_environment(os.environ["ENVIRONMENT"])


def test_the_workspace_holds_the_sales_model() -> None:
    load_credentials()
    check_tenant(ENVIRONMENT)
    models = pf.list_semantic_models(ENVIRONMENT.workspace, df=False) or []
    assert "Sales" in {m["displayName"] for m in models}
```

Run them locally against an environment, with its credentials in `.env`:

```bash
ENVIRONMENT=dev uv run pytest tests/post_deploy
```

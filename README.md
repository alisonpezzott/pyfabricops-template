# Deploy a Fabric workspace and its Fabric Apps with pyfabricops

A template repository: the scripts and the pipelines that deploy the items
of a Fabric or Power BI workspace, with
[pyfabricops](https://github.com/alisonpezzott/pyfabricops), and the
[Fabric Apps](https://learn.microsoft.com/fabric/apps/overview) that read
them, with the Rayfin CLI, to one workspace per environment.
`environments.yml` names each environment, its workspace, its tenant and
the branch that deploys to it: by default, `dev` from `develop` and `prod`
from `main`. Make a repository from it, fill in `environments.yml`, put
the items in `fabric-workspace/` and the apps in `apps/`.

One repository serves:

| Case | How |
| :--- | :--- |
| A workspace on a **Fabric capacity** | every item type pyfabricops deploys |
| A **Power BI Pro** workspace, without a capacity | semantic models and reports; the environments may mix Pro and capacity |
| **Fabric Apps** | one Rayfin project per folder of `apps/`, deployed after the workspace |
| **One tenant** | one service principal per environment, or one for all |
| **Several tenants** | dev in one tenant and prod in another, or the same solution for each client of a consultancy: one environment per client, each with the service principal of its tenant, all deployed by the same branch |

The workspace can be written in two ways, and the script tells them apart
by `environments.yml`:

- **dev connected to Git** (the default of this template). Fabric Git
  integration syncs the dev workspace with `fabric-workspace/`. A run of
  `develop` only updates dev from Git; no item is deployed to it through
  the API. The items hold the IDs of dev, so for prod the script maps each
  dev ID to the ID of the same item in prod before sending it. Every item
  type pyfabricops deploys can go this way, within one tenant.
- **No workspace connected to Git.** Power BI Desktop saves a Power BI
  Project, which holds no workspace IDs, and the repository is the source of
  every environment, dev included, in any tenant. Only variable libraries,
  semantic models and reports go this way.

Nothing records what a run deployed: each run compares the repository with
the workspace and sends what differs. A run deploys only what changed since
the last run that succeeded: a change to an app installs Node.js and
compares no workspace, and a change to the workspace installs no Node.js.

```text
.
├── environments.yml                  every environment: workspace, branch, tenant, apps
├── fabric-workspace/                 the items: Git folder of dev, or a Power BI Project
├── apps/<name>/                      one Fabric App (a Rayfin project) per folder
├── scripts/deploy.py                 deploys the workspace, plans, reconciles; updates dev from Git
├── scripts/deploy_app.py             binds the semantic models of each app, rayfin up, checks
├── scripts/environments.py           reads environments.yml, tells the environments of a branch
├── scripts/resolve.py                tells a pipeline run what changed, and where to deploy it
├── scripts/common.py                 credentials, tenant check, logs without secrets
├── scripts/init.py                   sets up a new repository (repo, identity, fabric, platform), checks it (doctor), rotates secrets
├── scripts/init_identity.py          the identity and rotate steps: service principals and their secrets
├── scripts/init_fabric.py            the fabric step: workspaces, roles, Git connection, connections
├── scripts/init_platform.py          the platform step: branches, environments, secrets, pipelines
├── scripts/setup_git_credentials.py  gives the service principal Git credentials on dev, once
├── scripts/export_apps.py            writes the Fabric Apps of dev into fabric-workspace/
├── scripts/tests/                    the tests of the scripts, for the template
├── tests/                            your tests: of the files, and of the workspace after a deploy
├── pyproject.toml, uv.lock           the Python dependencies, installed by uv
├── azure-pipelines/{ci,deploy}.yml   Azure DevOps: pull request checks, deployment
├── .github/workflows/{ci,deploy}.yml GitHub Actions: pull request checks, deployment
├── .github/workflows/template-quality.yml  checks the scripts, in the template only
└── .env.example                      the credentials, for local runs
```

| Environment | Branch | Who writes the workspace |
| :--- | :--- | :--- |
| `dev` | `develop` | Fabric Git integration, updated from Git by the pipeline |
| `prod` | `main` | `scripts/deploy.py`, then `scripts/deploy_app.py` |

## Set up a new repository

1. **Make the repository.**
   - On GitHub: **Use this template** > **Create a new repository**, then
     create `develop` from `main`.
   - On Azure DevOps: **Repos** > **Import repository**, with the clone URL
     of this repository, then create `develop` from `main`. Importing a
     private repository asks for a personal access token with read access
     to it.
2. **Answer `init.py repo`:** `uv run python scripts/init.py repo`. It
   asks for the platform, the environments (workspace, branch and tenant of
   each; one more per client on the same branch), the value set and the
   apps, then writes `environments.yml`, lists the environments in the
   Azure DevOps pipeline, and deletes what the answers leave unused (see
   [What to keep](#what-to-keep)) once you confirm. It calls nothing
   outside the repository; `--dry-run` only shows what it would do, and
   running it again starts from `environments.yml`. To fill in
   `environments.yml` by hand instead, see
   [The environments](#the-environments). Give `valueSet` only if the
   workspace has a variable library with a value set of that exact name.
3. **Push the repository, and make the service principals:**
   `uv run python scripts/init.py identity`, signed in with `az login`
   (`az login --tenant <tenant>` for each other tenant). For each tenant
   of `environments.yml` it shows what is in place and what it would do,
   and does it once you confirm:
   - registers one application, `fabric-deploy-<repository>`, with no API
     permission, and its service principal, with you as its owner;
   - makes one client secret per environment, valid for 12 months
     (`--months`), and writes it straight to `.env.<environment>`, which
     Git ignores: no secret is shown;
   - adds the service principal to the security group you name, the one
     the Fabric administrator allows to call the Fabric APIs (kept in
     `init.local.yml`, with the ID of the application).

   An environment whose `.env.<environment>` already holds credentials
   keeps them. For a tenant where you may not register applications, or
   cannot sign in, it writes `handoff/identity-<environments>.md` instead
   (Git ignores it), with the `az` commands for the IT of that tenant;
   `--handoff` writes it for every tenant. The secrets come back through
   a one-time link, never by e-mail, chat or a ticket, and go in
   `.env.<environment>` as `.env.example` shows. Paste only the values of
   that environment, and take care with the data of clients. Prepare the
   connections listed in [Before you start](#before-you-start).
4. **Make the workspaces ready:** `uv run python scripts/init.py fabric`,
   signed in with `az login` (`az login --tenant <tenant>` for each other
   tenant) as someone who may create workspaces and manage their access.
   For each environment it shows what is in place and what it would do,
   and does it once you confirm:
   - makes the workspace when missing, on the capacity you choose by
     number (blank for Pro; the answer is kept in `init.local.yml`, which
     Git ignores); a workspace that exists stays where it is;
   - makes the service principal of `.env.<environment>` a Contributor of
     it, unless it has a higher role;
   - connects the workspace of the environment connected to Git to the
     repository, on its branch and `fabric-workspace`, with your account:
     a new workspace takes the items of the branch, and one that holds
     items keeps them; on GitHub it needs a GitHub source control
     connection of yours to the repository. Then it gives the service
     principal its own Git credentials, as
     [Git credentials of the service principal](#git-credentials-of-the-service-principal)
     tells;
   - makes the service principal a user of each connection of
     `connections`;
   - reads the tenant settings the pipelines depend on, when you are a
     Fabric administrator.

   What it cannot do it lists under **Left to you**: a connection to
   create, a setting of the tenant to enable, a workspace whose roles you
   may not change. It can run again, and `--dry-run` only shows. By hand
   instead: connect dev to Git (Workspace settings > Git integration) on
   `develop` with `fabric-workspace` as the Git folder, and run
   `uv run python scripts/setup_git_credentials.py`.
5. **Commit the items of dev** from **Source control** in the workspace,
   when it held items before: Fabric writes one folder per item into
   `fabric-workspace/`.
6. **Add the apps**, if any, to `apps/` and `environments.yml` (see
   [Fabric Apps](#fabric-apps)).
7. **Make the pipelines and their settings:**
   `uv run python scripts/init.py platform`, signed in with `gh auth login`
   (GitHub) or `az login` (Azure DevOps). It
   shows what is in place and what it would make, and makes it once you
   confirm (see [Deploy from CI](#deploy-from-ci)); `--dry-run` only shows.
   It can run again: it leaves what exists as it is, and sets the secrets
   again from `.env.<environment>`. An environment without that file gets
   everything but its secrets, and a variable group linked to a Key Vault
   is left as it is.
8. **Check everything** before the first run:
   `uv run python scripts/init.py doctor --plan`.
   For each environment deployed by a branch it checks that the service
   principal signs in, in the tenant `environments.yml` gives, when its
   secret expires (a warning 30 days before), that it finds the workspace, that the environment connected to Git is on its
   branch and folder with Git credentials, and what `deploy.py --plan`
   would send to the others. It changes nothing and prints no secret.

### What to keep

A new repository needs only what it uses; `init.py repo` deletes the
rest for you, from your answers. Always keep `environments.yml`,
`pyproject.toml`, `uv.lock`, `.python-version`, `.gitignore`,
`fabric-workspace/`, `scripts/environments.py`, `common.py`, `resolve.py`
and `deploy.py`, and the pipelines of one platform. The rest can go:

| Delete | When |
| :--- | :--- |
| `azure-pipelines/` or `.github/` | the platform you do not use |
| `.github/workflows/template-quality.yml`, `scripts/tests/` | always: they check the scripts in the template, and do nothing elsewhere |
| `scripts/deploy_app.py`, `apps/` | no app from a Rayfin project |
| `scripts/export_apps.py` | no app from the workspace connected to Git |
| `scripts/setup_git_credentials.py` | no environment connected to Git, or once it has run |
| `scripts/init.py`, `init_identity.py`, `init_fabric.py`, `init_platform.py` | once set up, if you will not run `doctor`, rotate a secret or add an environment again |
| `tests/` | you write no test; the CI and the deploy skip it while it holds none |

Keep `scripts/tests/` and `template-quality.yml`, without its condition on
the repository, if you change the scripts and want them checked.

`fabric-workspace/README.md` only keeps the folder in Git while it has no
items. Fabric Git integration ignores it, and so does the script. A
repository with no item in `fabric-workspace/` deploys no workspace, and
one with no `apps/<name>/package.json` deploys no app.

### Rotate a secret

A secret expires, and the pipelines of its environment stop on that day.
`uv run python scripts/init.py doctor` tells when each one does. Before
then, signed in with `az login` as an owner of the application (or an
Application Administrator):

```bash
uv run python scripts/init.py rotate --environment prod
```

It makes a new secret, waits until Entra accepts it, writes it to
`.env.prod`, sets it in the platform (the GitHub environment, or the
`fabric-prod` variable group), and checks that it signs in and reaches
the workspace. Only then does it remove the old secret. When a step
fails, the old secret still works: fix what failed (a variable group
linked to a Key Vault takes the new secret by hand), then run it again
with `--remove-old`, which only removes the old one. `--dry-run` only
shows.

## What can go in `fabric-workspace/`

| dev connected to Git | No workspace connected |
| :--- | :--- |
| Every item type pyfabricops deploys, such as lakehouses, warehouses, mirrored databases, eventhouses and their KQL databases, notebooks, pipelines, Direct Lake models, variable libraries, semantic models, reports, eventstreams, ontologies and data agents | Variable libraries, import or DirectQuery semantic models, and reports |

An item of a type pyfabricops does not deploy, such as a type newer than
the pyfabricops of the pipeline, is not deployed: make it by hand in each
workspace, with the same name. The run sends nothing of it, but what refers
to it goes pointed at the one of the target. `--reconcile` does not count
it as unmanaged, and no run deletes it.

The script stops before it deploys anything when the repository has:

- an item of a type pyfabricops does not deploy that the target workspace
  lacks;
- without an environment connected to Git, any item but a variable library,
  a semantic model or a report, or a Direct Lake model: their IDs would
  still point to dev;
- for a Pro workspace, any item but a semantic model or a report;
- a model saved as `model.bim`: the script reads the parameters of TMDL
  only.

### Mirrored databases

A mirrored database is deployed before the lakehouses, whose shortcuts may
point to its tables, and each environment needs a source of its own: a
source database feeds one mirrored database only, so prod mirrors another
database, on another server or under another name. `connections` of the
environment in `environments.yml` gives the connection to it in place of
the one of dev (see [The environments](#the-environments)); the run says when a
mirrored database is left on the connection of dev, or when the connection
of the environment reaches the same server and database as the one of dev.

Its replication is not part of its definition: each run checks that it
runs, starts it when it does not, and waits for it before deploying the
lakehouses. `--reconcile` checks that it runs. What no Fabric API does,
before the first deployment to an environment, at its source:

- the identity of its connection, such as the service principal, needs a
  user in the source database with `SELECT`, `ALTER ANY EXTERNAL MIRROR`,
  `VIEW DATABASE PERFORMANCE STATE` and `VIEW DATABASE SECURITY STATE`;
- for Azure SQL Database, the system-assigned managed identity of the
  logical server must be on.

Check the Fabric documentation on mirroring for the source in use: its
prerequisites change. When the replication cannot start, the run fails and
points at the error shown on the mirrored database in Fabric, such as a
rejected secret of its connection, a source already mirrored elsewhere or a
missing permission.

## How you work

1. Work in the dev workspace, or in Power BI Desktop against dev.
2. Commit from **Source control** in the dev workspace to `develop`, or
   from a feature branch through a pull request to `develop`. The pipeline
   then updates dev from Git, so that what reached `develop` from outside
   the workspace, such as a merged pull request, gets there too.
3. Open a pull request from `develop` to `main`. Once it is merged, the
   pipeline deploys to prod.

Never edit or publish to prod by hand: the next deployment overwrites it.
`uv run python scripts/deploy.py --environment prod --reconcile` tells, at
any time, whether prod still matches `main`.

## The environments

Everything that tells the environments apart is in `environments.yml`, in
Git and reviewed in pull requests like the items, side by side, so that a
reviewer sees in one diff what differs between dev and prod. An
environment's name is the one passed to `--environment`, and the name of
the environment in GitHub or Azure DevOps. Use lowercase letters, digits
and `-`. `uv run python scripts/environments.py --check` validates the file.

```yaml
apps:                           # the Fabric Apps, by folder of apps/
  sales:
    item: Sales App

defaults:                       # what every environment deployed through
  valueSet: Production          # the API has, unless it says otherwise

environments:
  dev:
    workspace: workspace-name-or-id-dev
    branch: develop
    gitConnected: true
    tenant: <tenant-id>
  prod:
    workspace: workspace-name-or-id-prod
    branch: main
    tenant: <tenant-id>
    parameters:
      <model name>:
        <parameter name>: "<value in prod>"
    connections:
      <connection of dev>: <connection of prod>
    keep:
      - "Sandbox .*"
    apps:
      sales:
        semanticModels:
          sales: Sales Model
```

The pipelines name no environment: they pass their branch, and every
environment whose `branch` matches is deployed, each in its own job, with
its own credentials and approvals.

| Key | What it does |
| :--- | :--- |
| `workspace` | The workspace to deploy to, by name or ID. `--workspace` overrides it for a local run. |
| `branch` | The branch that deploys to it, by name or as a glob such as `release/*`, or a list of them. Several environments may have the same branch: a push deploys to all of them. Without it, the environment is deployed only with `--environment`. |
| `tenant` | The ID of the tenant of the workspace. A run whose credentials are of another tenant stops before it calls Fabric, so that the credentials of one client never reach the workspace of another one, whose name may be the same. Optional, and recommended as soon as there is more than one tenant. |
| `gitConnected` | `true` for the environment Fabric Git integration writes. No item is deployed to it through the API: a run of its branch updates it from Git, and the runs of the other environments read its items to translate their IDs. It gives no `valueSet`, `parameters`, `connections` nor `keep`. |
| `valueSet` | The value set made active in every variable library after the deployment. Every library must have it, with this exact name, and the run stops when the repository has no variable library. Without it, the libraries keep their default values, which are those of dev. |
| `parameters` | The text parameters of each semantic model, by model and parameter name. Quote every value, and any name YAML could read otherwise: YAML reads `5432` as a number and `yes` or `on` as true, and the run stops on a name or a value that is not text. A parameter left out keeps the value of the repository, the one of dev, and the run says which; so does a parameter that is not text, such as a date, which the file cannot set. A model or parameter the repository does not have stops the run, so a misspelled name never goes unnoticed. |
| `connections` | The connection of this environment in place of each connection of dev, both by name or by ID; the ID of the one of dev is in the items, such as `mirroring.json` of a mirrored database. Every ID of the one of dev in the items becomes the ID of the other, as the source of a mirrored database, the connection of a shortcut or of a copy activity. A mirrored database also gets the database its new connection names. The service principal must be a user of both: a name it cannot see stops the run, and an ID it cannot see leaves the database of a mirrored database as it is, which the run says. Prefer names. |
| `keep` | The names of the items `--allow-deletions` leaves in the workspace although the repository does not have them, as regular expressions matched against the whole display name, such as `"Sandbox .*"`. Escape `.`, `(` and the other special characters of a literal name. |
| `apps` | The Fabric Apps of the environment, by folder of `apps/`, each with the semantic models it reads (see [Fabric Apps](#fabric-apps)). |

`defaults` gives `tenant`, `valueSet`, `parameters`, `connections` or
`keep` to every environment that does not give its own; an environment
connected to Git takes only its `tenant`.

Whether the workspace is on a capacity is not in the file: the script reads
it from Fabric.

To add an environment, such as `test` from `release/*`, add it under
`environments:` with `branch: release/*`, and the environment `test` in
GitHub or Azure DevOps. GitHub Actions needs nothing else; in Azure DevOps,
add `test` to the `environments` parameter of `azure-pipelines/deploy.yml`,
which must know its environments before it reads any file, and a variable
group `fabric-test`. The CI checks that the parameter lists every
environment of a branch.

## Several tenants

Each environment has its own credentials, so each one may live in its own
tenant:

- **The same solution for several clients.** One environment per client,
  all with `branch: main` and each with its `tenant`. A push to `main`
  deploys to every client in parallel, each with the service principal of
  its tenant and its own approvals; one failing leaves the others.

  ```yaml
  environments:
    prod-client-a:
      workspace: Sales
      branch: main
      tenant: <tenant-of-client-a>
    prod-client-b:
      workspace: Sales
      branch: main
      tenant: <tenant-of-client-b>
  ```

  `init.py identity` makes one application in each tenant, signed in to
  it, or writes a handoff for the IT of a client whose tenant you cannot
  sign in to; each secret then has its own date, and `rotate` replaces
  one at a time.

- **dev in one tenant, prod in another.** The items must then hold no ID
  of dev: the repository has no environment connected to Git, and Power BI
  Desktop writes it. With dev connected to Git, the run translates the IDs
  of dev by reading the dev workspace with the credentials of prod, which
  another tenant refuses: when both environments give their `tenant` and
  they differ, the run says so and stops before anything is sent. The
  connections of `connections` are then given by the ID of the one of dev,
  which the service principal of prod cannot see by name.

Workspace names, tenant IDs and connection names in `environments.yml` are
the data of a client: keep the repository of a client private, and never
paste them in an issue, a chat or a public log. The scripts print no ID.

## Migrating from an earlier setup

From an earlier copy of this template or from `fabric-apps-cicd`. Before
`environments.yml`, each environment was a file of `environments/`. The
scripts stop while that folder holds a `.yml` file. To move:

1. Put the content of each `environments/<name>.yml` under
   `environments: <name>:` in `environments.yml`, indented once.
2. Move what every environment but dev repeats, such as `valueSet`, to
   `defaults`, if you like.
3. Delete `environments/`.
4. In Azure DevOps, rename the variable group `fabric` to `fabric-<name>`,
   one per environment (or make one per environment with the same values).
5. From `fabric-apps-cicd`: move `app/` to `apps/<name>/`, and `item` and
   `semanticModels` of each environment file under `apps: <name>:` of its
   environment, with `apps: { <name>: { item: ... } }` at the top. Its
   pipelines and `scripts/` give way to those of this template, and
   `scripts/requirements.txt` to `pyproject.toml` and `uv.lock`; on GitHub,
   the secrets move to the GitHub environment of each environment.
6. From an earlier copy of this template: the tests of the scripts moved
   from `tests/` to `scripts/tests/`, and `ci` no longer runs ruff and
   mypy on them; `tests/` is yours (see [Tests](#tests)).

## The environment connected to Git

Fabric Git integration does not bring into the workspace what reaches its
branch from elsewhere, such as a pull request merged into `develop` or a
push from a laptop, until someone selects **Update** in **Source control**.
A run of `develop` does that instead, through the Git API of Fabric, and
deploys no item through the item API:

- a workspace already on the commit of `develop` is left alone, as after a
  commit made from the workspace itself, which also triggers the pipeline;
- a workspace with changes not committed yet is not updated, as the update
  would discard them: the run fails and names them, to be committed or
  undone in **Source control**;
- otherwise it is updated to the commit of `develop`, and the run waits.
  When the commits since touch no item, such as a change to the scripts,
  the update only moves the workspace to the commit.

`--plan` tells what an update would bring; `--reconcile` fails when the
workspace is not on the commit of its branch, or has changes not committed.

### Git credentials of the service principal

The service principal calls the Git API as itself, so it needs Git
credentials of its own on the dev workspace: Fabric keeps them per identity
and per workspace, and the connection of the workspace to Git, made by
whoever connected it, is not the service principal's. Set them up once:

1. Have a source control connection to the repository in **Manage
   connections and gateways**: for Azure DevOps, of type Azure DevOps
   source control; for GitHub, of type GitHub with a fine-grained token
   that can read and write the contents of the repository. Make the
   service principal a user of it. When the connection takes its
   credentials from Azure Key Vault, give the service principal access to
   that Azure Key Vault reference and to the secrets of the key vault
   (such as Key Vault Secrets User) too.
2. With the `.env` of the service principal of the pipeline of dev (the
   secrets of the `dev` environment, or the `fabric-dev` variable group):

   ```bash
   uv run python scripts/setup_git_credentials.py
   ```

   It finds the connection that points at the repository of the workspace
   (or takes `--connection <name or ID>`), points the credentials of the
   service principal at it, and reads the Git status back with them.
   `--check` only tells whether they work.

Until then, a run of `develop` fails with `GitCredentialsNotConfigured` and
a pointer here. The script names the errors it knows and what to do:

| Error | Cause |
| :--- | :--- |
| `GitCredentialsNotConfigured` | The service principal has no Git credentials on the workspace yet. |
| `DMTS_UserIsNotAllowedToAccessAzureKeyVaultConnectionErrorCode` | The connection takes its credentials from Azure Key Vault, which the service principal may not read. |
| `ConnectionNotFound` | The service principal is not a user of the connection. |
| `InsufficientPrivileges` | The service principal may not change the Git settings of the workspace. |

The setting belongs to one service principal on one workspace, and Fabric
keeps it. Run the script again when:

- a repository made from this template has a dev workspace of its own;
- the pipeline uses another service principal;
- the workspace is disconnected from Git and connected again;
- the source control connection is deleted.

When the token of the connection expires, the runs of `develop` fail
reading the Git status again: renew the token in the connection, and leave
the credentials of the service principal as they are. The connection types
that hold Git credentials for a service principal change with Fabric:
check the Fabric documentation on Git integration with service principals
before the first setup.

## What a deployment does

For the environment of the branch, `scripts/deploy.py`:

1. When the environment is connected to Git, updates it from Git and
   stops there (see
   [The environment connected to Git](#the-environment-connected-to-git)).
2. Copies `fabric-workspace/` to a staging folder, without what Git ignores
   (the data cache and local settings of `.pbi`) and without
   `diagramLayout.json`, which the service does not keep. The repository is
   never changed.
3. Stops when the staging copy has what it cannot deploy (see
   [What can go in `fabric-workspace/`](#what-can-go-in-fabric-workspace)),
   and checks the environment file: its parameters and its value set.
4. Sets the text parameters of each model in the staging copy, and puts
   the connections of `connections` in place of those of dev.
5. With dev connected to Git, maps each ID of dev in the staging copy to the
   ID of the same item, by type and name, in the target workspace. Fabric
   lists both workspaces at every run. This covers, for example, the
   default lakehouse of a notebook, the OneLake source of a Direct Lake
   model and the items a pipeline runs. A shortcut to a lakehouse of the
   same workspace gets the logical ID of that lakehouse in the target; a
   shortcut to any other item, such as the tables of a mirrored database,
   gets the ID of the item and of the target workspace, as Fabric resolves
   no other logical ID in a shortcut. The query URI of each eventhouse and
   the SQL endpoint of dev become those of the target as well.
6. Reconciles the staging copy with the workspace: reads the definition of
   every item found on both sides, once, and compares them, leaving out
   what Fabric rewrites by itself. The workspace is the deployment state,
   so nothing else records what a run sent.
7. Sends only the items the workspace lacks or that differ from the
   repository, whether Git changed them or someone changed them in the
   workspace; a model whose parameters there differ is one of them. An
   item whose definition Fabric does not return cannot be compared, so
   every item of its type is sent. A run that failed leaves nothing to
   resume: the next one sends what still differs.
8. Sends them one item type at a time, in the dependency order of
   pyfabricops, with pipelines last, without reading their definitions
   again. An item then refers by ID only to items already in the target,
   and a report bound to its model by path goes bound to the ID of the
   model there. Within a type, the items the others refer to go first,
   such as a lakehouse a shortcut points to. The run stops before it sends
   an item that would still refer to dev.
9. Makes the value set of the environment active in each variable library,
   and reads it back. The active value set is not part of the definition, so
   no deployment sets it otherwise. Likewise, once the mirrored databases
   are deployed, checks that each one replicates, starts it when it does
   not, and waits for it, before the lakehouses.
10. With `--allow-deletions`, deletes the orphans: the items of the types
    the run manages that the workspace holds and the repository does not.
    See [Deletions](#deletions).
11. For each import model deployed, never refreshed, or whose last
    refresh failed: the service principal takes the model over; each SQL
    data source is bound to the **shareable cloud connection** of the same
    `server;database`; and the model is refreshed and the run waits for it.
    The refresh is a plain one, without the options of an enhanced refresh,
    which a workspace without a capacity refuses. A Direct Lake model is
    left alone: it reads its tables as they are loaded.
12. Publishes each data agent it deployed: its users get only what is
    published.

The run fails when any step fails, and the next run retries a model that was
deployed but neither bound nor refreshed.

## Deletions

An orphan is an item the workspace holds and the repository does not, of a
type the run manages. Nothing tells whether it was deleted in Git or created
in the workspace by hand, so every run lists the orphans, and only a run
with `--allow-deletions` deletes them, once every other item is deployed and
in the reverse of the deployment order, so that a report goes before its
model. `--plan` lists what it would delete.

Some orphans are never deleted, with or without the option:

- **Items that hold data:** lakehouses, warehouses, mirrored databases,
  eventhouses and KQL databases. Delete them by hand.
- **Items whose name matches `keep`** of the environment.
- **The items of the Fabric Apps** of the environment: the app, its SQL
  database and its functions.
- **Items of a type the run does not manage**, such as a dashboard, or
  without dev connected to Git, any item but a variable library, a semantic
  model or a report.

A semantic model or a report deleted this way is gone for good; Fabric keeps
other types in the workspace recycle bin. The pipeline does not pass
`--allow-deletions`: add it once the repository holds every item the
workspace should have.

## Before you start

- **uv**, which installs the Python dependencies of `pyproject.toml`, at
  the versions of `uv.lock`, and Python 3.13 (`.python-version`). The
  scripts use `pyfabricops>=0.12.0,<0.13.0`: before 1.0, a new minor
  version may change behavior, so move to one on purpose with `uv lock
  --upgrade-package pyfabricops`.
- **Node.js 20, 22 or 24**, only for the apps.
- **A service principal per tenant, with a secret per environment**
  (`init.py identity` makes them), allowed to call the Fabric and Power BI
  APIs by the tenant settings, Contributor of each workspace it deploys to, able to
  read the items of dev when dev is connected to Git, and with Git
  credentials of its own on dev (see
  [Git credentials of the service principal](#git-credentials-of-the-service-principal)).
  Add no API permission to it: Fabric does not use them.
- **A shareable cloud connection per environment** to each SQL server and
  database an import model reads, with the service principal as a user of
  it. The script finds it by server and database, so no connection name or
  ID is configured.
- **The connections the items use, valid in each environment**, with the
  service principal as a user of each: those of the shortcuts of a
  lakehouse to an external source, such as ADLS Gen2, and those of
  `connections`. A connection that signs in with a secret, such as that of
  a service principal, must hold one that is still valid: a lakehouse whose
  shortcut connection holds an expired or replaced secret fails to deploy
  with `AADSTS7000215`.
- **For each mirrored database**, a source of its own per environment, and
  the access at that source of [Mirrored databases](#mirrored-databases).
- **A `.env` file**, copied from `.env.example`, with the credentials of the
  service principal of the environment you run against. Keep it out of
  Git, and never paste its values anywhere else.

## Run it

From the root of the repository:

```bash
uv sync
uv run python scripts/deploy.py --environment prod --plan
uv run python scripts/deploy_app.py --environment dev
```

`deploy.py`:

| Option | What it does |
| :--- | :--- |
| *(none)* | Deploys, activates the value set, starts mirroring, binds and refreshes. For the environment connected to Git, updates it from Git. |
| `--branch` | Instead of `--environment`, runs for the environment whose `branch` matches, such as `--branch main`, when only one does. |
| `--plan` | Prints what a run would send, delete or update from Git, and changes nothing. |
| `--reconcile` | Reports how the workspace stands against the repository, including the active value sets and the mirroring of each mirrored database, or the Git status for the environment connected to Git, and changes nothing. Exits with 1 when anything differs, an orphan included. |
| `--workspace` | Runs for another workspace than the one of `environments.yml`. |
| `--source` | Reads the items from another folder than `fabric-workspace`. |
| `--no-refresh` | Binds the models but does not refresh them. |
| `--allow-deletions` | Deletes the orphans of the workspace, but those that hold data, those of `keep` and those of the apps. Without it, they are only reported. |
| `--log-level` | How much pyfabricops logs as the run goes: `INFO` by default, which names each definition it reads; `DEBUG` for each API call, payloads included. |

`deploy_app.py`:

| Option | What it does |
| :--- | :--- |
| `--environment` | The environment whose apps to deploy. |
| `--apps` | Only these apps, by folder, comma-separated. |
| `--bind-only` | Binds the semantic models and stops. |
| `--placeholder` | With `--bind-only`: placeholder IDs, no lookup and no secret, for the CI. |
| `--force` | Allows schema changes that lose data (`rayfin up --force`). |

## Deploy from CI

Two pipelines on each platform: `ci` checks every pull request, with no
secret, and `deploy` deploys. A first job of `deploy`, with no secret, runs
`scripts/resolve.py`: it lists the environments of the branch and, for
each, whether its workspace or which of its apps changed since the last
run of the pipeline that succeeded on that branch. Then one job per
environment that has something to deploy installs the scripts with uv,
deploys the workspace, then installs Node.js and deploys the apps. A
deployment that failed leaves its change to the next run, which compares
with the last run that succeeded; when that run is unknown, everything is
deployed, which costs time and never correctness. A manual run deploys
what it is asked to (`components`: all, workspace or apps), compared with
nothing.

| | Azure DevOps | GitHub Actions |
| :--- | :--- | :--- |
| Definitions | `azure-pipelines/ci.yml`, `azure-pipelines/deploy.yml` | `.github/workflows/ci.yml`, `.github/workflows/deploy.yml` |
| Credentials | a variable group `fabric-<environment>` per environment | the secrets of the GitHub environment of each environment |
| Environments of a run | one stage per name of the `environments` parameter; only those `resolve.py` names run | one job per environment `resolve.py` names, from a matrix |
| Adding an environment | its entry, its name in the `environments` parameter, and its variable group | its entry, and its GitHub environment |
| Approval | an Approval check on the environment | required reviewers on the environment |
| One run at a time | an Exclusive Lock check on each environment | `concurrency`, per environment |
| The last successful run | the Builds API, with `System.AccessToken` | the Actions API, with `actions: read` |
| Cache | `Cache@2`: uv, npm | uv, `node_modules` of the apps |
| Pull request check | a Build Validation policy with `ci.yml` | the required status `check` |

`init.py platform` makes all of this but the checks of Azure DevOps:

| | Azure DevOps | GitHub Actions |
| :--- | :--- | :--- |
| Branches that deploy | made from the default branch when missing | the same |
| Credentials | the variable group `fabric-<environment>`, `FAB-CLIENT-SECRET` as a secret | the three secrets of the environment |
| Environments | made, without checks: add Exclusive Lock and Approval by hand | made, with you as required reviewer when you answer yes (the default for a name with `prod`) |
| Pipelines | `continuous-integration` and `continuous-deployment`, allowed to use the groups and environments | (the workflows) |
| Pull request check | Build Validation with `ci.yml` on each branch that deploys | protection with a pull request and the `check` status (a private repository needs GitHub Pro, Team or Enterprise) |

It never sends a secret as an argument or prints one. By hand: in Azure
DevOps, create both pipelines from **Existing Azure Pipelines
YAML file**. Allow `deploy` to use the variable groups and the
environments, or **Permit** them on the first run; until then, a run fails
with "Variable group was not found or is not authorized for use". In
GitHub Actions, create the environments, with their secrets and reviewers,
before the first push: a job creates an environment it names that does not
exist, with no protection rule. Protect the branches that deploy with a
required pull request and the `check` status.

There is no scheduled drift report: every deployment reconciles and sends
back what differs, and `--reconcile` checks a workspace by hand at any time.

## Tests

`ci` checks `environments.yml` (and, on Azure DevOps, that the
`environments` parameter of `deploy.yml` lists its environments), runs the
tests of `tests/` and checks the apps. `deploy` runs the tests of
`tests/post_deploy/` at the end of the job of each environment, with its
credentials and `ENVIRONMENT`. Each step is skipped while its folder holds
no `test_*.py`. See [tests/README.md](tests/README.md) for examples.

The scripts carry their own tests in `scripts/tests/`; the template checks
them with ruff, mypy and pytest in `template-quality.yml`, which runs only
in the template repository.

```bash
uv run pytest                             # tests/ and scripts/tests/
ENVIRONMENT=dev uv run pytest tests/post_deploy
```

## Fabric Apps

A Fabric App goes one of two ways.

**From the workspace connected to Git (no Node).** Fabric Git integration
writes a Fabric App of dev in `fabric-workspace/<name>.AppBackend/`:
`rayfin.yml`, the schema of its database (`data/dab-config.json`) and its
built frontend (`frontend/static-app.zip`). `scripts/deploy.py` creates or
updates the app from that definition, after the other items, and Fabric
makes the SQL database and the functions of its backend. The IDs of dev
become those of the target in `rayfin.yml` and in the files of the
frontend, as the ID of a semantic model the code of the app holds. The
frontend finds its backend at run time, from the `rayfin.config.json` the
app is served with, so the build of dev serves prod. Nothing builds the
app in the pipeline: it is the build of dev, as last committed.

Fabric Git integration does not see an app deployed again to dev with
`rayfin up`: its definition changes, but Source control shows nothing to
commit. Write it into the repository instead, with the `.env` of dev:

```bash
uv run python scripts/export_apps.py            # all the apps of dev
uv run python scripts/export_apps.py --check    # exit 1 when one differs
```

Commit `fabric-workspace/` and bring it to `develop` as any change. The
run of `develop` then updates dev from Git, and Fabric does not let a
service principal update a Fabric App whose connectors read semantic
models, even one with Build on them (`Could not verify Build permission`).
dev has the app already: select **Update all** in Source control of dev,
as a user with Build on those models, such as the owner of the app, and
run the pipeline of `develop` again. The other environments are deployed
as usual.

**From its Rayfin project in `apps/<name>/`.** `scripts/deploy_app.py`
runs the [Rayfin CLI](https://learn.microsoft.com/fabric/apps/cli-reference)
(`rayfin up`) for each app of the environment, after the workspace, and
builds it for each one:

1. looks up the workspace of the app and the semantic models it reads, by
   name, so the repository holds no ID of the tenant;
2. binds the app to those models: a `dataapp`-style app reads semantic
   models through `@microsoft/fabric-app-data`, which writes their IDs into
   the bundle at build time, so each environment gets its own build;
3. runs `rayfin up --workspace-id <id> --item-name <item> --yes`, which
   builds the app, syncs its settings, applies the database schema and
   uploads the bundle; `--yes` reuses the app of that name;
4. checks the deployed endpoint (`rayfin up status`, HTTP 200).

The Rayfin CLI gets an access token of the service principal in
`RAYFIN_TOKEN`, never its secret: no `rayfin login`, no secret on a command
line, nothing stored on the agent. Neither the CLI nor the build of the
app sees `FAB_CLIENT_SECRET`.

```yaml
apps:
  sales:
    item: Sales App               # the Fabric App item, in every environment

environments:
  prod:
    workspace: Sales-PRD
    apps:
      sales:
        workspace: Apps-PRD       # optional: the app in another workspace
        item: Sales               # optional: another name in this one
        semanticModels:           # by the alias the app code uses
          sales: Sales Model      # a model of the app's workspace, name or ID
          finance: { workspace: Shared, model: Finance }
```

Every environment of an app binds the same aliases, as its code reads
them all. An app is deployed only to the environments that list it, and
only once its folder holds `package.json` (see `apps/README.md`).

Pick one way for each app: the same app in `fabric-workspace/` and in
`apps/` would be deployed twice.

**Only the owner of a Fabric App can deploy to it.** Being Admin of the
workspace is not enough: a deployment by anyone else fails with
`403 Forbidden: Only AppBackend artifact owner can perform this operation`.
The identity that first deploys an app becomes its owner, and stays so.
So each environment that has apps has a service principal of its own,
whose secret lives only where that environment is deployed from: the
pipeline for prod, `.env` on the developers' machines for dev. There is no
transfer of ownership: to give an app another owner, delete it, delete it
for good from the workspace recycle bin (its name stays taken there), and
deploy again. Its SQL data is lost.

The items an app makes in its workspace, the app itself, its SQL database
and its functions, are not the workspace's: `deploy.py --reconcile` does
not count them as orphans, and `--allow-deletions` never deletes them.

**Schema changes.** The SQL database of an app gets its schema from the
entities of `apps/<name>/rayfin/data/`, applied by every `rayfin up`. A
change that loses data, such as dropping a column, fails the deployment;
to apply it on purpose, run the deploy pipeline by hand with *force*, or
`deploy_app.py --force` locally for dev.

A tenant admin enables **Fabric Apps (preview)**, **Service principals can
use Fabric APIs** and, for apps that read semantic models, **Semantic Model
Execute Queries REST API**. The users of an app need Build and Read on the
models it reads: it queries them as the signed-in user.

## Good to know

- **A model carries no credentials, and an import model arrives empty.**
  That is why each deployed model is bound and refreshed. A workspace without
  a capacity refreshes a model at most eight times a day, and each
  deployment of a model uses one.
- **A scheduled refresh is not part of the definition.** Set it once on the
  model in prod; no deployment sets or changes it.
- **An environment without `valueSet` stays on the default values.** The
  Fabric API documents no way back to them, so the script leaves the active
  value set of such an environment alone.
- **The service principal owns the models it deploys.** It also takes over a
  model first published to the workspace by someone else.
- **Moving a workspace to a capacity, or off one, changes nothing here,**
  unless the repository has items a Pro workspace cannot hold.
- **Pointing an environment at another workspace is safe.** Nothing is
  recorded about the old one, so the first run sends every item to the new
  one.
- **Each run reads every definition of the workspace, once.** That is the
  price of keeping no state: a workspace of dozens of items takes a minute
  or two to compare, and nothing has to be stored, pushed or locked. The
  log names each definition as it is read.
- **A run with nothing to send sends nothing.** Right after a deployment,
  `--reconcile` should report every item in sync. pyfabricops leaves out of
  the comparison what Fabric rewrites by itself, such as the logical ID in
  `.platform`, the `artifactType` of a shortcut or what publishing a data
  agent writes. An item that still comes back different on every run would
  be sent, and an import model refreshed, every time: report it.
- **Dataflow Gen2 creates staging items**, a lakehouse and a warehouse
  named `StagingLakehouseForDataflows_…` and `StagingWarehouseForDataflows_…`.
  They are orphans that hold data, so no run deletes them, but
  `--reconcile` lists them and exits with 1.

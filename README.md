# pyfabricops-template (archived)

> **This template is retired.** Since pyfabricops 0.14.0, the package
> itself sets up the CI/CD of a Fabric repository. Do not make a repository
> from this one.

In an empty folder, or in a repository you already have:

```bash
pip install pyfabricops
pyfabricops cicd-init
```

`cicd-init` asks for the environments and the platform (GitHub Actions or
Azure Pipelines). It writes `environments.yml`, the pipelines and the
folders, then lists the steps left outside the repository.
`pyfabricops git-connect` connects the dev workspace to Git, and
`pyfabricops cicd-check` checks the repository and the access of the
service principal before the first run.

- Documentation: [CI/CD](https://pyfabricops.readthedocs.io/en/latest/cicd/)
- A repository made from this template:
  [Migrating](https://pyfabricops.readthedocs.io/en/latest/cicd/migrating/)
- Source and issues: [pyfabricops](https://github.com/alisonpezzott/pyfabricops)

The pipelines now install pyfabricops and run its commands (`deploy`,
`deploy-app`, `resolve`), so a repository no longer carries `scripts/`.
The history and branches of this repository stay here, read-only.

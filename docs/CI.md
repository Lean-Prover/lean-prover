# CI

GitHub Actions, hosted runners only. No secrets are needed for any gate.

## Gates

| Workflow | What it runs | Trigger |
| --- | --- | --- |
| `.github/workflows/ci.yml` | See the repo's `ci.yml` for the job list. | push + PR to `main`, manual |
| `.github/workflows/rehearse.yml` (studio / studio-web) | Full multi-OS release rehearsal on self-hosted runners. | Manual only — needs reviewed SHAs and special runners. |

## Rules

- Actions are pinned by full SHA, never by a moving tag. Dependabot proposes bumps.
- `permissions: contents: read` on every job. No job writes, deploys, or touches secrets.
- Runners are `ubuntu-latest` unless a job is inherently platform-specific.
- `cancel-in-progress` on PRs; `fail-fast: false` on matrices so one leg does not hide the others.
- Installers (Blood) are verified against a pinned SHA-256 before execution.
- Keep the local gate identical to CI: run the same `make` / `npm` / `pytest` commands before pushing.

## Local check

```sh
actionlint .github/workflows/*.yml
```

(`actionlint` is a single binary: `curl` the release tarball and put it on `PATH`.)

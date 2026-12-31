# Review two trusted commits locally

[Project review](PROJECTS.md) · [Verification and clients](ECOSYSTEM.md)

The [change review script](../scripts/review_changes.py) is free and runs on the user's own machine or CI worker. It needs a reviewed tooling checkout, Python 3.11+, a built native `prover`, Git with `--no-lazy-fetch`, both commits available locally and a separate Lake project checked out at the trusted base. No service account, GitHub token, external model or paid runner is needed.

The supported change consists solely of edits to existing proof modules in one project at the repository root. Use an independently reviewed original with intact theorem statements. Commit the dependency manifest and toolchain. Resolve new files, deleted declarations, configuration changes, renames and changes to imports or package layout in a separate review. A new theorem needs a trusted specification before this workflow can check a proposed proof.

## Prepare the inputs

Set the following variables in the controlling job. Use trusted configuration for the tooling checkout, branch protection and approval. Pull request text or code from a proposed revision must never grant trust.

| Name | Value |
|---|---|
| `TOOLS` | Absolute path to the independently reviewed Lean-Prover CLI checkout |
| `PROJECT` | Absolute path to the separate checkout of the trusted Lake project |
| `BASE` | Full commit ID containing the original declarations |
| `HEAD_COMMIT` | Full candidate commit ID in the same local object store |
| `OUTPUT` | Private directory for new JSON files, outside either checkout |

Set up the pinned Lean, Lake and leanchecker installation in advance. Use a disposable trusted checkout with no checkout filters, untracked Lean modules, linked sources or stale build outputs. Have a reviewer inspect the complete proposed diff independently. **Compiling Lean or a Lake configuration can execute code.** Keep untrusted code outside this workflow. Use a separately reviewed, isolated environment for external contributions. Never automatically run candidate code in a privileged pull request job.

```sh
umask 077
git -C "$PROJECT" rev-parse HEAD
git -C "$PROJECT" --no-lazy-fetch diff --no-ext-diff --no-textconv "$BASE" "$HEAD_COMMIT" --
(cd "$PROJECT" && lake build)
python3 -I "$TOOLS/scripts/review_changes.py" --repo "$PROJECT" \
  --base "$BASE" --head "$HEAD_COMMIT" --out "$OUTPUT/plan.json"
cat "$OUTPUT/plan.json"
```

The base and the two reviewed commit IDs must match the plan. The script reads the local [Git trees](https://git-scm.com/docs/git-ls-tree) and [file objects](https://git-scm.com/docs/git-cat-file) and recomputes the identities of the actual base files. It reads no candidate working tree. The manifest records the toolchain, metadata and original input hashes, proposed file hashes, verifier and script. A plan performs no proof check. If the build needs to change a dependency manifest, review and pin that manifest first.

## Request the check

After the trusted operator approves the exact change and environment, supply the plan's `approval_sha256` as `APPROVAL`. Use the same inputs and a new report filename. A job can fail closed when no authorized digest was supplied.

```sh
set -eu
: "${APPROVAL:?Set the separately reviewed approval digest}"
python3 -I "$TOOLS/scripts/review_changes.py" --repo "$PROJECT" \
  --base "$BASE" --head "$HEAD_COMMIT" --approve "$APPROVAL" \
  --out "$OUTPUT/review.json"
```

The script runs the native `prover review --project ... --dependents --json` in a private, read-only review. Candidate files are staged together. The original statements are drawn from the trusted base. The verifier checks declaration preservation, disallowed assumptions, unfinished proofs, kernel replay and affected modules in the **last local Lake build**. The current branch and source files remain unchanged. The tool never passes `--apply`. It does not post a commit status, write to a remote repository or deploy.

| Invocation | Outcome |
|---|---|
| Plan, exit 0 | `planned`. No Lean acceptance. |
| Approved check, exit 0 | `reviewed`. Inspect `modules` for the selected and dependent files, diffs and matching native certificates. |
| Exit 1 | Completed negative batch. Review the findings and checker states. |
| Exit 2 | Refused, missing requirements, stale input or incomplete result. Do not accept. |

Require a **fresh approved** invocation, its successful exit status, the matching full commit IDs and a newly created report. An unchanged import-only dependent may have no theorem targets. The reviewed scope excludes unbuilt modules, consumers in other projects and the correctness of external libraries. Review the build configuration and dependencies independently. Rerun if the base, candidate, helper, build or dependencies change.

Reports can contain private source, diagnostics, file names and diffs. Store them only with the authorized project. A saved report is historical. Never use it as permission to write files or establish acceptance for new bytes.

## Rehearsal in the four-repository workspace

On Linux, `make test-ci` in the parent workspace creates a disposable Git repository using `prover init --demo`. It tests two proposed proofs, five refusals, preservation of the base checkout and a missing Lake failure. After toolchain setup, `make verify-local` also builds the demo and requires a live batch check and replay for both edits and the built importing module. Neither target touches a real pull request.

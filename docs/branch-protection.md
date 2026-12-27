# Main branch protection and required checks

This document records the repository's protected-main release gate and the
settings that maintainers must verify in GitHub. A green workflow badge alone
does not prove that GitHub blocks a merge when a required check is missing.

## Required status checks

The `main` branch protection rule was observed to require these exact check
contexts (verify them again in GitHub Settings before changing the workflow):

- `Python 3.10 Tests`
- `Python 3.11 Tests`
- `Python 3.12 Tests`
- `Python 3.10 Lint & Type Check`
- `Python 3.11 Lint & Type Check`
- `Python 3.12 Lint & Type Check`
- `Python PGVector Integration Tests`
- `Node.js Frontend & Gateway Build (20.x)`
- `Node.js Frontend & Gateway Build (22.x)`
- `Helm Template Validation`
- `Docker Container Image Validation`
- `Split Docker Images + Compose Smoke`
- `Secret Scan`

These are the required contexts; the workflow also runs additional jobs
including version consistency, production startup guard, deployment smoke,
fault injection, and retrieval/semantic evaluation. Review all outcomes even
where a job is not listed as a required status context.

## Settings to verify in GitHub

For `main`:

- Require a pull request before merging.
- Require the intended number of approvals; dismiss stale approvals when the
  head changes.
- Require CODEOWNERS review only if the repository has a maintained
  `CODEOWNERS` file and the review policy is actually configured.
- Require all status checks above to pass and require the branch to be up to
  date when merging.
- Require conversation resolution before merging.
- Disable force pushes and branch deletion.
- Review admin bypass settings and document any emergency exception.
- Keep the branch-protection policy aligned with workflow job names when CI
  changes; renamed or deleted check contexts can silently break merge gates.

The current source has one default development branch, `main`. Do not copy
historical instructions for the retired `production-hardening` branch.

## Verification after a policy change

1. Open a test pull request.
2. Confirm all required check contexts appear in the merge box.
3. Confirm merge is blocked while any required check is pending or failing.
4. Confirm an unresolved review conversation blocks merge if that setting is
   enabled.
5. Record the effective rule and its date in the repository's operational
   notes.

GitHub policy settings are mutable. Re-check the live repository settings
rather than assuming this document is permanently current.

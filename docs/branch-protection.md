# Main branch protection and intended release checks

This document describes the checks maintainers should require for `main` and
the policy settings to verify in GitHub. The checked-in workflow does not by
itself prove that GitHub blocks a merge when a check is missing. The live
branch-protection/ruleset configuration has not been verified from this
repository connection; do not describe the list below as currently enforced.

## Intended required status checks

The following check contexts are the proposed release gate. A maintainer with
repository administration access must confirm the exact required contexts in
GitHub Settings and record the verification date before relying on enforcement:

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

These are the intended check contexts, not verified active rules. The workflow
also runs version consistency, production startup guard, deployment smoke,
fault injection, and retrieval/semantic evaluation. Review every outcome even
where a job is not configured as a required status context. If a workflow job
is renamed or removed, update the intended list and re-verify the live policy.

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

The connected repository integration may not have permission to read branch protection. A maintainer with repository administration access must verify the live rule/ruleset directly in GitHub, confirm required checks block a test PR when pending/failing, and record the effective policy and date here. GitHub policy settings are mutable; re-check after changes.

# CI

## The PR-title check runs on pull_request, not pull_request_target

**Id:** d18b28f6-451d-497a-84f8-2dd9a68e0bfa
**Type:** decision
**Type:** constraint
**Status:** active
**Evidence:** confirmed
**Source:** maintainer decision, 2026-12-06; run 47587407982's startup error; GitHub's "Securely using pull_request_target" docs
**Revisit when:** croupier becomes private, or the check needs secrets or write access on fork PRs

`.github/workflows/check-pr-title.yml` triggers on `pull_request`. Its sticky-comment steps run only for PRs from branches of this repository.

**Reason:** GitHub blocks `pull_request_target` in public repositories by default and has enforced this since 2026-12-02. Croupier is public, so every run ended in `startup_failure` with no jobs and no error visible through the API. The private repositories using the same workflow were not affected. The job only reads the PR title and posts a comment, so it needs neither the base-branch workflow nor secrets. Under `pull_request`, fork PRs get a read-only token, which is why the comment steps skip them.

**Rejected alternatives:**
- A repository Actions policy that explicitly allows `pull_request_target`. It is an admin setting outside the code, and its rule allows only the events it lists, so every trigger the other workflows use would have to be listed too.
- Bumping `amannn/action-semantic-pull-request` from v6.1.2 to v6.1.4 (#150). It was tried first, as a guess, and did not help; the version was never the cause.

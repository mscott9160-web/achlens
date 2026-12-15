# Release

The workflow in `.github/workflows/release.yml` has two triggers:

- **Pushing a `v*` tag** (including creating a release on the GitHub Releases
  page, which pushes its tag) runs the quality gates and builds the package.
  It does **not** publish anything.
- **Actions → Release → Run workflow** with `release_tag` (for example
  `v0.2.0`) runs the same gates and build, then publishes to PyPI, pushes the
  `ghcr.io/mscott9160-web/achlens` image, and creates the GitHub release. If a
  release with that tag already exists, it is kept as is.

The tag must match the version in `pyproject.toml`, `src/achlens/__init__.py`,
and `server.json`, or `scripts/check_release_metadata.py` stops the run.

Before the first release, configure PyPI trusted publishing for:

- GitHub owner: `mscott9160-web`
- Repository: `achlens`
- Workflow: `release.yml`
- Environment: `pypi`
- Package: `achlens`

The workflow builds with `uv`, checks distribution metadata, publishes through
PyPI's OIDC trusted-publishing action, and creates a GitHub release with
generated notes. It does not contain a long-lived PyPI token.

Do not create a release until the project name, Nacha verification, reference
status policy, and release quality gates have been accepted by the product
owner.

## Approval Ownership

The repository owner is the release approver and is responsible for confirming
the product-owner acceptance above before a release tag is pushed. Maintainers
may prepare a release candidate and evidence, but they must not treat a green
CI run as product or compliance approval.

Record the approval in the release pull request or GitHub release discussion,
including the version, quality-check result, unresolved-risk decision, and the
approver's GitHub account. Configure required reviewers for the `pypi`
environment in repository settings before enabling the first production
release. This documentation does not itself grant permissions or change the
release workflow.

Dependency review is part of release approval. Follow
[Dependency Governance](dependency-governance.md) for lockfile checks,
`pip-audit` exceptions, ownership, and expiry requirements.

Performance verification for the documented 100,000-entry target passed. The
streaming suite recorded 193 passed and 1 skipped; hosted Windows, Ubuntu, and
macOS runs each completed in under one second, used 53.8 MB, produced valid
reports with no errors, and matched the legacy path exactly. Optimized
streaming is enabled by default for built-in runners, while
`ACHLENS_DISABLE_STREAMING_VALIDATION=1` remains an internal rollback switch.

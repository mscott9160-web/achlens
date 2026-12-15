# Changelog

## Unreleased

- Added a reproducible demo (`scripts/demo.py`) that drives a real MCP stdio
  session: generate a broken synthetic file, validate, explain control totals,
  repair, and re-validate. Its transcript is in the README and `docs/demo.md`,
  and CI fails if it drifts from the tools' output.

## 0.2.0

- Added an opt-in Streamable HTTP transport (`achlens serve --transport
  streamable-http`) for running one shared instance. It requires a bearer token
  beyond loopback, disables path input and sensitive-value reveal, caps request
  bodies, guards loopback against DNS rebinding, and serves `GET /healthz`.
  stdio remains the default.
- HTTP mode: named, individually revocable client tokens
  (`ACHLENS_HTTP_TOKENS=name:token,...`), per-client rate limiting (429 with
  `Retry-After`, `ACHLENS_HTTP_RATE_LIMIT`), a concurrency cap (503,
  `ACHLENS_HTTP_MAX_CONCURRENT`), and token-protected `GET /metrics` with no
  file content or tokens in the output.
- Added a non-root container image with pinned dependencies and a health check,
  published to `ghcr.io/mscott9160-web/achlens` by the release workflow.
- Fixed the README client configurations to run `achlens serve`.
- Added the Sprint 0 repository foundation and CLI entry point.

## 0.1.7

- Updated the published README badge row. No functional changes.

## 0.1.6

- Updated package metadata, PyPI classifiers, project links, and repository
  discoverability settings. No functional changes.

## 0.1.5

- Documented the MCP tool, resource, and prompt surface and added tested
  configuration examples for VS Code/Copilot and Claude Desktop.
- Added an end-to-end stdio protocol smoke test of the built wheel.
- Updated audited runtime and development transitive dependencies.

## 0.1.2

- Enabled streaming validation by default for built-in runners, with
  `ACHLENS_DISABLE_STREAMING_VALIDATION=1` available as a rollback switch.
- Verified exact streaming/legacy parity and cross-platform benchmark evidence:
  hosted Windows, Ubuntu, and macOS runs completed in under one second, used
  53.8 MB, and produced valid reports with no errors.
- Repaired CI `PYTHONPATH` handling and hardened dependency and security checks.

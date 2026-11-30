# Codebase cleanup and dependency coverage

Maintenance jobs use Blacksmith `blacksmith-2vcpu-ubuntu-2404` consistently
through native `runs-on`, `runs-on-slim` and threat-detection runner settings so the compiled
workspace matches the runner. The supported engine environment setting
`GH_AW_CODEX_CONTEXT_REBUILD_CIRCUIT_BREAKER: "false"` disables the cumulative
context heuristic; existing credit and timeout bounds remain in force. Native
credits are estimated accounting, not a provider invoice ceiling. Hosted
workspace access and successful completion still require execution evidence.

`.github/workflows/maintainer.md` is the source for the checked-in
`maintainer.lock.yml`. Compile it directly with unmodified GH-AW v1.2.2;
no generated YAML corrections, runtime patches or delivery adapters are used.
The retained AWF v0.28.25 release uses an explicit SHA-256 pin for its official
checksum manifest through supported `sandbox.agent.checksums-sha256` configuration;
v1.2.2 does not include a built-in checksum for that older release.
Shared instructions are embedded from immutable imports. Local daemon policy owns
scope, investigation, checks, caps, deduplication and human selection.

The daily schedule is 09:00 UTC. Admission requires `MAINTAINER_ENABLED=true`. Dispatch
accepts only the default branch and no prompt context. Compilation and CI do not
establish hosted execution, credential access or activation. Changes on an
unmerged branch do not change the active default-branch workflow.

The agent has read-only GitHub access. Native safe outputs publish through the
separate `gumbot-publisher` environment using the existing `GUMBOT_CLIENT_ID`
variable and `GUMBOT_PRIVATE_KEY` secret for the repository-scoped App.
`CODEX_API_KEY` supports inference and detection. Publication requires a successful
agent job and native threat detection. The existing installed App permissions
include Contents, Pull requests, Issues and Workflows write, and Administration
read; native token minting requests the permissions needed by configured outputs.
The agent never receives the App key or publisher token.

The native conclusion job declares Actions read plus Contents, Issues and Pull
requests write. Its failure-summary step falls back to the workflow token
(`${{ github.token }}`) when App token minting fails. That token is write capable;
`report-failure-as-issue: false` disables issue creation in the handler, rather
than reducing the token's permissions. Inference and detection retain read-only
job permissions and do not receive the publisher App credential.

Native publication creates same-repository PRs and repairs the role's existing
PRs carrying the `maintainer` label under the shared existing-PR repair policy.
Workflow and security-file edits
within the role's scope may be proposed for ordinary CI and human review. There is
no custom path validator or captured-head rejection. Native transport cannot
upload Git LFS objects; defer proposals requiring new uploads. Repairs retain
the existing PR identity and append commits within the role's scope and work
limits; failed repairs cannot open a fallback PR. Inspect uncertain publication
through GitHub readback before retrying.

Human handoff uses a native numeric review target on a later
activation, after exact-head checks pass, actionable findings are resolved and
mergeability with main is known. Never hand off code changed in the same run.
Existing eligible assignments, pending requests and current-head reviews satisfy
their actions. No daemon approves, merges, creates a report or measures cost.
Native budgets bound execution and rolling admission; manual dispatch bypasses
the daily admission check. Preserve completed check evidence and distinguish
publication, readiness, review, merge and deployment.

```bash
gh-aw compile maintainer --action-tag v1.2.2 --no-check-update
node --test .github/maintainer/native-policy.test.cjs
uv run --no-config --locked --script scripts/lint_docs.py --base origin/main
git diff --check
```

Workflow CI regenerates all three maintenance lockfiles directly and compares
them byte for byte.

## Optional locked dependency indexing

`maintainer-dependencies.yml` is an inference-free, default-branch-only GitHub
Dependency Submission API publisher. It remains disabled unless
`MAINTAINER_DEPENDENCIES_ENABLED=true`. The separate native agent gate is
`MAINTAINER_ENABLED`; neither gate is an activation instruction.

The reviewed lock parser reads Git objects at the exact source SHA, never
installs dependencies or runs package scripts, and discovers every committed
`uv.lock`, `*.py.lock` (uv script lock), and `bun.lock`. It includes every locked
registry version across development, optional, and platform resolutions. Exact
npm name/version identities are deduplicated per manifest, including aliases.
Repository project/workspace entries are recorded as explicit exclusions.
Each manifest must have its own lock or matching declared and locked workspace membership.
Unsupported lock formats, VCS/direct/local dependencies, custom/private
registries, and uncovered package manifests fail closed rather than disappear.
Bun text formats 1/2 require the reviewed Bun 1.4.2 native JSONC parser. uv format
1/revision <=3 uses Python's standard TOML parser.

Public PyTorch CPU registry packages retain exact `+cpu` identities
and additionally submit the upstream public version for conservative advisory
matching. These builds may contain different code; CPU-only vulnerabilities
outside GitHub's npm/PyPI advisory database are not covered. Local repository
code, OS packages, container images, private/VCS packages, uncommitted or
unlocked dependencies, and vendor advisories outside that database need separate
security ownership. A public-registry lock entry cannot establish whether a package is private; indexing its identity does not prove advisory availability. The parser blocks newly unsupported dependency sources.

GitHub's API requires Contents write. Only the indexing job uses the existing
`gumbot-publisher` environment and a repository-only, Contents-write App token.
The agent receives neither that token nor the App private key. Dependency graph
readback uses a separate native read token. Cleanup receives no alert-reader token.

Before activation, the rollout owner must obtain authorization for dependency
submission and any required repository security setting, provision these gates
and credentials, and enable Dependabot alerts/dependency graph where necessary.
No workflow enables security settings. First run the indexing workflow on merged
main and retain its exact SHA, snapshot acceptance ID, per-manifest lock hashes,
counts, exclusions/limitations, and complete paginated graph readback artifact.
A POST acceptance is insufficient: a missing manifest, missing exact package
URL/version, graph truncation, mismatched inventory, or advanced branch fails.
Indexing runs on main pushes, every six hours, and manual dispatch when its gate
is enabled. Keep failed coverage visible rather than treating it as a no-alert
result. Dependabot settings/configuration determine its alert and update coverage.
This maintenance workflow does not provide an advisory-response SLA.

Primary contracts:
- https://docs.github.com/en/rest/dependency-graph/dependency-submission
- https://docs.github.com/en/graphql/reference/dependency-graph
- https://docs.astral.sh/uv/concepts/projects/layout/#the-lockfile
- https://bun.sh/docs/pm/lockfile
- https://github.com/oven-sh/bun/blob/main/packages/bun-types/bun.d.ts
- https://packaging.python.org/en/latest/specifications/version-specifiers/#local-version-identifiers

# CLAUDE.md: wtctl

wtctl: Git worktrees, throwaway checkouts, and the mapping from repo ids to local clones. It is a Layer 1 (primitive) tool in the awkit system and must work fully
standalone: no harness, bus, shared library or shared contracts package is required.

**Naming.** Tools have no shared prefix; see design guide §1 naming rules.

## Read first

- `../awkit-docs/architecture.md`: this tool's §5.1 entry and its §20 entry (plus the sections
  listed in `docs/design.md`).
- `../awkit-docs/design-guide.md`: conventions every awkit tool follows.
- `docs/design.md`: this tool's design doc, constraints and open topics.

## Rules

- Open source: nothing confidential. No company names, hostnames, ticket project keys, custom-field
  IDs, repo/org names or people's names in code, docs, tests or fixtures. Organization specifics
  belong in the user's local config.
- Never import sibling repos. Read their docs and schemas by path only; copying a sibling's schema
  files into tests, pinned to a version, is allowed.
- No upward awareness: this tool never knows about, or behaves differently for, the tools that call
  it. Behavior may differ only by explicit arguments.
- Interface first: write `docs/interface.md` and `schemas/` before implementation.
- Semver. wtctl is 1.0: a breaking interface change is a `!` commit (major bump); the title becomes the changelog line (details go in the PR body). Update `awkit-docs/interface-registry.md`. Never hand-edit CHANGELOG.md or the version.
- Run `make verify` before every commit. `make test` runs 4 xdist workers (`WORKERS=N` overrides); plain `uv run pytest` is serial.
- All subprocess and HTTP calls go through `src/wtctl/gateway.py` so tests can substitute fakes.
- Never run destructive git commands (reset, checkout --, clean, restore, forced push) and never
  kill processes by pattern; signal only exact, verified PIDs this tool started.
- Minimize dependencies; justify each one in `docs/design.md`.

## Workflow

1. Start with a design session that resolves the open topics in `docs/design.md`.
2. Write `docs/interface.md` and `schemas/`.
3. Implement test-first.

## Repository workflow

- Work in a git worktree on a branch named `<type>/<short-slug>`, never in the main checkout (design guide section 17).
- PR titles are Conventional Commit headers; they become the squash commit, the version bump and the changelog line (architecture section 18.3). A breaking interface change is a `!` title (wtctl is 1.0; design guide section 13).
- Never use `--no-verify`. Check PR titles, bodies and comments with `guard text` where the private-content guard is installed (architecture section 18.7).
- Never merge a PR without the maintainer's explicit instruction for that PR; merges go through `awkit-ci`'s `scripts/pr-merge` (architecture section 18.6).
- Never hand-edit `CHANGELOG.md` or the version in `pyproject.toml`; the release job owns them.

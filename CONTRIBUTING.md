# Contributing to LocalShift

Thanks for helping. LocalShift controls a real home battery, so the bar for a
change that alters what the battery does is higher than for most integrations.
This page is the short version of how to get a change in.

## Before you start

- **Bugs:** open an issue with the bug template. Include your Home Assistant
  version, the LocalShift version (or commit) and the relevant log lines.
- **Small fixes and docs:** go straight to a pull request.
- **Behaviour changes** (anything that changes when the battery charges,
  discharges, exports or holds): open an issue first and describe the
  scenario. These need replay evidence before review; see
  [Behaviour changes](#behaviour-changes) below.

## Dev setup

You need Python 3.13, [uv](https://docs.astral.sh/uv/), and Node.js for the
`npx pyright` type check. You do not need a
running Home Assistant, a Powerwall or an Amber account to develop or test:
the suite runs against mocks and recorded captures.

```bash
git clone https://github.com/<you>/localshift.git
cd localshift
uv sync                                 # creates .venv with the dev dependencies
git config core.hooksPath .githooks     # turn on the repo's git hooks
```

The hooks block commits to `main` and run a TDD check on commit: when you
change a file under `custom_components/localshift/`, it needs a matching test
file and at least 95% of the lines you add or change must be covered. Work on
a branch, and write the failing test first.

## Run the checks

These are the checks CI runs. Run them before you push. CI differs in two
ways: it runs pytest with `-n auto` on its own runners (keep it at `-n 4` or
below locally), and it runs the replay baseline below with `--full-diff`.

```bash
uv run pytest -n 4                                   # tests; keep -n at 4 or below
uv run pytest tests/test_optimizer_dp_solve.py      # one file
uv run pytest -n 4 --cov=custom_components/localshift --cov-report=term-missing

uv run ruff check custom_components/localshift       # lint
uv run ruff format --check custom_components/localshift
uv run ruff check tests --select F811                # no shadowed tests
uv run python scripts/dead_code_gate.py              # dead-code ratchet
uv run bandit -r custom_components/localshift -x tests/     # security lint
uv run interrogate custom_components/localshift --fail-under 50   # docstring coverage
uv run deptry custom_components/localshift --ignore DEP002,DEP003   # dependency check (advisory)
npx pyright custom_components/localshift             # type check (advisory)
```

The dead-code gate is a ratchet: it fails on new unused code and on a
baseline entry you have just made obsolete. Its failure message says which
file to edit; [docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md) explains it.

## Behaviour changes

Passing tests are not enough evidence for a change to the optimizer, the
state machine or anything on the plan or command path. Two gates cover it:

- **Replay baseline.** Real days are recorded under `simulations/` and
  replayed through the planner:

  ```bash
  uv run scripts/replay_plan_baseline.py           # compare with the baseline (about 90 s)
  uv run scripts/replay_plan_baseline.py --write   # regenerate it
  ```

  A refactor must leave the baseline untouched. A change that means to alter
  plans commits the regenerated baseline, and the PR explains which plans
  moved and why.
- **Swallowed-failure tripwire.** A test fails if a guarded `except` block on
  the plan or command path catches an error while it runs. Do not add the
  opt-out marker to make a test pass; find out what broke.

Before changing the optimizer, read [docs/PLANNING_MODEL.md](docs/PLANNING_MODEL.md):
every rule belongs in exactly one of `feasible_actions()` (impossible),
`stage_cost()` (discouraged) or `terminal_cost()` (required by the deadline).

If you add or remove an entity, update
[docs/ENTITY_REFERENCE.md](docs/ENTITY_REFERENCE.md) in the same PR.

## Pull requests

1. Fork the repo and branch from `main`.
2. Keep the PR to one change. Fill in the template: what changed, why, and
   how you tested it. Link the issue with `Fixes #N` where there is one.
3. Open the PR against `main`.

What happens next:

- **CI.** Pull requests run `lint` (ruff, the dead-code gate, bandit,
  interrogate), `test` (pytest with coverage), `Replay baseline`, a duplicate
  code check and `pyright` (advisory). `lint` and `test` must pass to merge,
  and they run on every pull request, docs-only ones included. The replay
  and duplicate-code checks skip docs-only changes.
- **First-time contributors:** GitHub holds the workflows on a fork's first
  pull request until a maintainer approves the run, so your checks may show
  as waiting for a while. That is normal; nothing is wrong with your PR.
- **Review.** Every merge to `main` needs an approving review from the code
  owner. Pushing new commits dismisses an earlier approval.
- **After merge.** `main` is what the maintainer runs, so approved changes
  reach a real battery soon after merge. HACS users get them in the next
  release, which is cut per shipped batch. That is why behaviour changes get the
  extra scrutiny above.

## Code style

- Python 3.13 with type hints, async throughout, no blocking calls.
- Magic numbers live in `const.py`.
- Log at INFO only for a state change or something actionable; per-cycle
  detail goes to DEBUG.
- More conventions and extension points are in
  [docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md).

## Security

Please do not open a public issue for a security problem. Use GitHub's
private vulnerability reporting on this repo (**Security > Report a
vulnerability**) if it is enabled, or contact the maintainer through their
GitHub profile.

## License

By contributing you agree that your contribution is licensed under the
[MIT License](LICENSE).

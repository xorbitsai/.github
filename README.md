
## Label and milestone policy

Reusable workflow `.github/workflows/label-milestone-policy.yml` labels issues and
PRs from the title prefix (`feat:`, `fix(scope):`, `[BUG]`, ...), adds `gpu` when
the title/body mention gpu/cuda/cupy/cudf, removes policy labels that no longer
match, attaches the earliest-created open milestone when none is set, and, when a
milestone is closed, moves its open non-`stale` items to the earliest open one
(nothing happens if there is none). Rules live in `scripts/label_milestone_policy.py`.

Caller (copy into a repo as `.github/workflows/label-milestone-policy.yml`):

```yaml
name: Label and milestone policy
on:
  issues:
    types: [opened, edited, reopened, closed]
  pull_request_target:   # base-branch context; never check out PR code here
    types: [opened, edited, reopened, closed]
  milestone:
    types: [closed]
permissions:
  contents: read
  issues: write
  pull-requests: write
jobs:
  policy:
    uses: xorbitsai/.github/.github/workflows/label-milestone-policy.yml@main
    # with:
    #   skip-removal-on-issues: true   # repos whose issue templates add labels
    #   attach-milestone: false
```

Dry run against real items (read-only):
`GH_TOKEN=$(gh auth token) python3 scripts/label_milestone_policy.py --repo xorbitsai/inference --numbers 6235-6250 --dry-run`

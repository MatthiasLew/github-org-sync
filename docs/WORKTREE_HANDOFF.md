# Verify a worktree before switching environments

Use this read-only check on the source and destination when both worktrees are available. Stop editing while you take the readings. Account for any in-progress Git operation, stashes and work in other checkouts separately. Agree on the repository, the local task branch, its upstream branch on `origin`, and the **full expected task commit SHA** before checking. Use the same inputs on both computers.

`github-org-sync status --org ORG --workspace WORKSPACE --json` is useful for an organization overview. It requires GitHub CLI authentication and repository discovery, compares against cached tracking refs, and does not include the checkout's commit SHA. Its JSON envelope can include a workspace path. Use the local commands below for the handoff and share only the small record described here.

## Check the selected worktree

In a shell at the root of the intended checkout on each computer, run these commands in order. The output is for local inspection.

```sh
git --no-pager worktree list --porcelain
git --no-pager rev-parse --show-prefix
git --no-pager rev-parse --is-shallow-repository
git --no-pager config --name-only --get-regexp '^(extensions\.partialclone|remote\..*\.promisor|filter\..*\.(clean|process))$'
git --no-pager --no-optional-locks --no-lazy-fetch -c core.fsmonitor=false ls-files --stage -v
git --no-pager remote get-url origin
```

Continue only if all of the following hold.

- The worktree list contains the exact checkout you opened, with a `HEAD` and the agreed `branch refs/heads/…`. Its own record must lack `bare`, `detached`, and `prunable` markers. The prefix is empty. Check the effective origin URL against the agreed repository identity locally. Keep the path and URL on that computer.
- This is a full clone. The shallow check prints `false`. The config check may return 1 to indicate no matching keys. Git LFS filter keys alone are allowed because the next command disables that external filter for this read. A partial clone marker or any other listed external filter is outside this recipe.
- The index listing has no `S` or lowercase tags and no mode `160000`. This excludes entries hidden by skip-worktree or assume-unchanged and excludes submodules. Check ignored files and any required LFS objects separately. If the work you need includes any of them, this recipe cannot certify the handoff.

If a prerequisite or the status read fails, use **cannot confirm**. This includes a Git version that does not support the read options. Run the procedure against trusted local repositories. The status command disables the filesystem monitor, lazy object downloads, optional index refresh writes and the standard external LFS clean/process filters.

## Read and share the minimum

```sh
git --no-pager --no-optional-locks --no-lazy-fetch --no-replace-objects -c core.fsmonitor=false -c filter.lfs.process= -c filter.lfs.clean= -c filter.lfs.required=true status --porcelain=v2 --branch --ahead-behind --untracked-files=all
git --no-pager --no-lazy-fetch --no-replace-objects rev-parse --symbolic-full-name '@{upstream}'
git --no-pager --no-lazy-fetch --no-replace-objects rev-parse --verify '@{upstream}^{commit}'
```

- Read `head` from `# branch.oid`. Check it and the branch against the selected worktree's record. A mismatch means the reading changed or was taken in the wrong checkout. Repeat from the intended checkout.
- Set `dirty` to true if any status records begin with `1`, `2`, `u` or `?` followed by a space. These records represent staged, unstaged, conflicted or untracked work. Share the boolean and keep those lines local.
- Confirm that the upstream resolves to the full agreed `refs/remotes/origin/…` ref. If it matches and all the upstream reads succeed, record its commit as `upstream_tip` and the two integers from `# branch.ab +A -B` as `ahead` and `behind`. If the upstream is missing, differs from the agreed ref or cannot be read, use `null` for those three fields. In particular, missing tracking data never means zero.
- An independently observed server SHA for the **same** upstream branch is required for a positive handoff or a conclusion about commits missing from that branch. Use a trusted observation taken after the source stopped changing, at the handoff cutoff you agreed on, for example from the branch page while connected. The local check does not contact the server. An old observation, an unknown observation time, or the cached `origin/…` ref by itself cannot establish freshness.

Share a record in this shape for each checkout. The all-zero hashes below are placeholders for full commit IDs. Share only the five fields after confirming the checkout locally. Keep the raw command output, URLs, branch names, paths, filenames and file contents out of the report.

```json
{
  "head": "0000000000000000000000000000000000000000",
  "dirty": false,
  "upstream_tip": "0000000000000000000000000000000000000000",
  "ahead": 0,
  "behind": 0
}
```

## Decide before leaving the source

Apply the first matching row.

| Verdict | Evidence |
| --- | --- |
| **Work only here** | The confirmed source is dirty, or its cached upstream tip matches the fresh, independently observed server SHA and its `ahead` count is greater than zero. The first case identifies uncommitted work on the source. The second identifies commits absent from the agreed upstream at the time of observation. Neither checks whether someone copied that work separately. |
| **Same state** | Both checkouts are confirmed and clean, both `head` values equal the full expected task SHA, both `upstream_tip` values match the fresh observation, and both `ahead` and `behind` are zero on both computers. |
| **Cannot confirm** | Any remaining case, including a missing or stale observation, absent upstream, unknown values, a different destination SHA, or an unavailable checkout. Use the available fields to identify which evidence is missing. |

The verdict describes the agreed Git state at the time of the check. Keep access to the source until the required work is accounted for. This procedure creates no backup.

See the Git documentation for [worktree porcelain](https://git-scm.com/docs/git-worktree#_list_output_format), [status porcelain](https://git-scm.com/docs/git-status#_porcelain_format_version_2) and [global read options](https://git-scm.com/docs/git).

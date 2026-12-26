# CLI Contract Specification & Reference

`github-org-sync` provides a deterministic, CLI-first interface designed for scripting, CI/CD automation, AI agent tool calls, and desktop workflows.

---

## 1. Exit Codes

All CLI subcommands return consistent, machine-readable exit codes:

| Code | Constant | Meaning | Description |
| :---: | :--- | :--- | :--- |
| **0** | `EXIT_SUCCESS` | Clean success | All operations completed with clean status; repository is clean or synced without conflicts. |
| **1** | `EXIT_ERROR` | System / Git error | Network failure, GitHub CLI authentication error, process timeout, or a failed sync operation. |
| **2** | `EXIT_ATTENTION` | Attention required | Repositories require human review. The argument parser also uses code 2 for command-line syntax errors. |
| **3** | `EXIT_USAGE` | Usage error | Invalid organization name or workspace rejected during command validation. |

---

## 2. Standard Structured JSON Envelope (`--json`)

When `--json` is supplied to any command, output written to `stdout` is formatted as a single, valid JSON object following this envelope schema:

```json
{
  "schema_version": "1.0",
  "tool_version": "1.10.0",
  "command": "sync",
  "status": "success",
  "exit_code": 0,
  "summary": "Synchronized 10 repositories.",
  "data": {},
  "errors": []
}
```

### Envelope Fields
- `schema_version` *(string)*: Contract schema version (e.g. `"1.0"`).
- `tool_version` *(string)*: Version of `github-org-sync` (e.g. `"1.10.0"`).
- `command` *(string)*: Name of the executed subcommand (`doctor`, `list`, `status`, `identity`, `plan`, `sync`, `summary`, `gui`).
- `status` *(string)*: One of `"success"`, `"warning"`, or `"error"`.
- `exit_code` *(integer)*: Corresponding numerical exit code (0, 1, 2, or 3).
- `summary` *(string)*: Human-readable single-line summary suitable for logging or notifications.
- `data` *(object | array)*: Command-specific payload.
- `errors` *(array of strings)*: List of error details or diagnostic messages if an error occurred.

---

## 3. Command Reference

### `doctor`
Performs environment diagnostics, checking Python runtime, Git installation, GitHub CLI (`gh`), authentication state, SSH connectivity, Git LFS extension, workspace permissions, and concurrency file locking.

```bash
github-org-sync doctor [--workspace PATH] [--json]
```

**JSON Payload (`data`):**
```json
{
  "status": "success",
  "passed_checks": 7,
  "total_checks": 7,
  "checks": [
    {
      "key": "python",
      "label": "Python Runtime",
      "status": "ok",
      "message": "Python 3.11.8 (C:\\...\\python.exe)",
      "required": true
    },
    {
      "key": "git",
      "label": "Git Tooling",
      "status": "ok",
      "message": "git version 2.40.1.windows.1",
      "required": true
    }
  ]
}
```

---

### `list`
Discovers and lists all repositories belonging to the specified GitHub organization.

```bash
github-org-sync list --org <NAME> [--include-archived] [--include-forks] [--json]
```

**JSON Payload (`data`):**
```json
[
  {
    "name": "backend-api",
    "url": "https://github.com/myorg/backend-api",
    "ssh_url": "git@github.com:myorg/backend-api.git",
    "default_branch": "main",
    "is_archived": false,
    "is_fork": false
  }
]
```

---

### `status`
Inspects local workspace repositories against GitHub organization identity and reports branch, tracking, uncommitted files, and ahead/behind counts.

```bash
github-org-sync status --org <NAME> --workspace <DIR> [--json]
```

**Exit codes:**
- `0`: All inspected repositories exist and are `UP_TO_DATE`.
- `2`: One or more repositories require attention, for example when they are `DIRTY`, `AHEAD`, `BEHIND`, `DIVERGED`, or `CONFLICT`.

---

### `identity`

`github-org-sync identity --org <NAME> --workspace <DIR> [--json]`

Opt-in, read-only preview before planning or synchronizing. Scans direct workspace children, includes archived repositories and forks in the current GitHub catalog, and compares GitHub IDs with the current configured origin. For origins not in that catalog, an authenticated GET to GitHub may resolve a redirect; no Git fetch or clone is performed. Origins from other hosts, unsupported URL forms, missing or inaccessible metadata, multiple origin URLs, and ID-format mismatches remain unknown. No local paths, contents, raw URLs, or credentials are sent to GitHub; only validated GitHub owner/repository names are used in lookup requests.

The JSON envelope's `data.folders` array contains folder, status, sanitized origin name, current repository name, ID, linked-worktree indicator and possible-duplicate indicator. Statuses:

- `MATCHING_ORIGIN`: current origin ID matches the listed repository and folder name.
- `POSSIBLE_RENAMED`: current origin ID matches a listed repository but the folder name differs.
- `LINKED_WORKTREE`: linked Git worktree with a listed current identity; a shared common directory is not counted as a separate clone.
- `IDENTITY_CONFLICT`: target folder contains a different resolved identity or is not a repository.
- `NOT_IN_LIST`: resolved current ID absent from the returned catalog; not proof of deletion.
- `UNKNOWN`: insufficient or conflicting evidence.

Separate Git common directories sharing an ID are marked as possible duplicates, not safe-to-delete copies. `unmatched_repositories` lists catalog repository names whose IDs were not observed in the inspected folders; the catalog may be partial (1000-item limit, missing IDs or access restrictions). A reused origin name may now resolve to a different repository than the original clone; `historical_identity_verified` is always false, and matching IDs do not prove which history belongs to that clone. A worktree whose Git metadata points outside the chosen workspace is not followed. Symlinks and reparse points are skipped; this is a point-in-time review, not an atomic scan.

Exit 2 indicates a review is needed; 1 indicates an inaccessible workspace. The command never changes local folders, origin URLs or the ordinary sync plan. Review before manually changing anything.

### `plan`
Generates a pure, deterministic execution plan (`SyncPlan`) detailing the exact Git steps that would be performed, without making any modifications.

```bash
github-org-sync plan --org <NAME> --workspace <DIR> [--no-stash] [--fetch-only] [--checkout-default] [--use-ssh] [--json]
```

**Planned Action Types (`action`):**
- `NONE`: Repository is already up-to-date.
- `CLONE`: Repository directory is missing locally; atomic clone required.
- `FAST_FORWARD`: Clean working directory; pull fast-forward.
- `STASH_FF_RESTORE`: Uncommitted changes present; autostash, fast-forward, and restore uncommitted changes.
- `FETCH`: Remote fetch only (`--fetch-only`).
- `BLOCKED`: Operation unsafe (e.g. uncommitted changes with `--no-stash`, or branch diverged).
- `SKIPPED`: Branch is ahead of remote; skipping to avoid overwriting unpushed work.

---

### `sync`
Executes repository synchronization (cloning missing repositories, fetching remote commits, and pulling fast-forward changes).

```bash
github-org-sync sync --org <NAME> --workspace <DIR> [OPTIONS]
```

**Options:**
- `--dry-run`: Simulates the execution without modifying any files or branches.
- `--no-stash`: Disables automatic stashing of uncommitted changes (dirty repositories are safely blocked).
- `--fetch-only`: Fetches remote tracking branches without merging or checking out.
- `--checkout-default`: Safely switches clean repositories to their remote default branch before updating.
- `--use-ssh`: Clones using SSH URLs (`git@github.com:...`) rather than HTTPS.
- `--jobs N`: Number of concurrent workers for parallel cloning/fetching (default: 4).
- `--timeout SEC`: Command timeout in seconds for Git operations (default: 45s, 180s for network).
- `--json`: Formats output as structured JSON envelope.

**Sync outcome codes in text and JSON**

- `1` (`error`) if any repository has `performed_action` or `after_status` equal to `FAILED`, even in a batch with successful results or repositories that require attention. A failed fetch can retain an `after_status` of `UP_TO_DATE` because that field reports repository state.
- `2` (`warning`) when there are results with `after_status` of `CONFLICT`, `DIVERGED`, `BLOCKED`, or `WRONG_REMOTE` and no failures.
- `0` (`success`) when neither condition applies, including a successful sync that leaves an already up-to-date repository unchanged.

---

### `summary`
Queries GitHub GraphQL API to generate monthly activity and contribution reports (commits, PRs, technologies).

```bash
github-org-sync summary --month YYYY-MM [--org <NAME>] [--md report.md] [--json report.json]
```

The summary writes the existing Markdown and JSON report formats. JSON has an additive
`completeness` object with a `status` of `complete` or `partial` and an `issues` array
containing `dataset` and `reason` fields. Markdown names any affected datasets above
the statistics. This describes gaps detected while collecting activity, before applying
`--org` or `--exclude`. Totals can include per-repository PR counts when some individual
PR details are unavailable.

A complete report exits with 0. A partial report saves the available data, prints a
warning and exits with 2. A failed request with no usable report exits with 1.

---

### `gui`
Launches the optional desktop GUI application (requires `github-org-sync[gui]` extra with PySide6).

```bash
github-org-sync gui
# Or directly:
github-org-sync-gui
```

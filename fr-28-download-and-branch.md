# FR-28: the user can download the app as a .zip or open its Git branch

- [x] Download the project's generated files as one `.zip`.
- [x] Show where the project's Git branch is, its latest commit and its files, with the command that opens it.
- [x] Link straight to the branch on a Git host when the repository is published there.
- [x] Works on a project at any stage: task outputs so far, or the integrated project.
- [x] No new tables and no migration: the files are read from the FR-18 repository.

Open **Task plans** for a project. Under **Integration** there is a **Generated code** section with
**Download .zip** and **Open Git branch**.

Code: `django_modules/project_download.py`. Tests: `django_modules/test_project_download.py`.

## API

| Request | Answer |
|---|---|
| `GET /api/projects/{id}/repository/` | `available`, `branch`, `commit`, `committedAt`, `message`, `fileCount`, `files`, `integrated`, `repositoryPath`, `checkoutCommand`, `url`, `downloadUrl`, `downloadName`. When there is nothing to show: `available: false` and a `reason`. |
| `GET /api/projects/{id}/download/` | The branch's latest commit as `<branch name>.zip` (`application/zip`). `404 NO_GENERATED_CODE` with the reason when there is nothing to download. |
| `GET /api/projects/{id}/download/?plan={plan id}` | Only that plan's result: the files of its latest completed integration (FR-20) and the documentation pages written for it (FR-29), as `<branch name>-plan-<id>.zip`. A project has one branch for all of its plans, so the plain download holds every plan's files; this one does not. `404` when the plan is not in the project or is not integrated yet. The Task plans dialog offers it as "Download this plan (.zip)" in the Integration section. |

Both follow the usual workspace access rule (staff session, or local access) and also work for archived projects.

## How it works

- **The files.** FR-18 commits every task's output to the branch `project/<id>-<name>` in the generated-projects
  repository (`GENERATED_REPO_DIR`), and FR-20 adds the integrated project as one more commit on the same branch.
  The download is `git archive` of that branch's latest commit, so it always matches what is in Git.
- **Inside the .zip.** One folder named after the branch (`12-todo-app/`), with the project's files in it. Line
  endings and file names are exactly as committed.
- **`integrated`.** True when the latest commit is a completed FR-20 integration. Otherwise the branch holds the
  task outputs so far, and the page says so.
- **Open its Git branch.** The repository is a folder on the master's computer, so there is no web page for it by
  default. The page shows the folder, the branch, the commit, the file list and a ready command:
  `git -C "<folder>" checkout project/<id>-<name>`. If the team also pushes that repository to a Git host, set
  `GENERATED_REPO_URL` (for example `https://github.com/team/generated-projects`) and the button becomes a link to
  `<url>/tree/<branch>`.
- **Read-only.** Nothing is written to the repository, so a download cannot disturb a commit that is in progress.

## Safety

- The branch name is stored on the project and can be edited through the API, so it is checked before any git
  command runs: only `project/` followed by letters, digits, `-` and `_`. Anything else is treated as "no files yet".
- Git is given the full reference (`refs/heads/...`) and then the commit id, never a raw name that could be read as
  an option.
- `GENERATED_REPO_URL` is used only if it starts with `http://` or `https://`.

## Also changed

- `workspace_api.endpoint` passes a file response through unchanged (it used to wrap every answer in JSON).
- `git_repo.git` reads git's output as UTF-8. On Windows it was read with the computer's code page, which fails on
  letters such as Ş or Ğ in a commit message.

## Verification

- Full suite: 374 passed, 5 skipped on SQLite; 376 passed, 3 skipped on PostgreSQL 16. 21 new tests.
- Checked in a browser against a demo database: the section for a project with files and for one without, the
  branch details, and a real download.
- Not run on Windows before the pull request was opened.

## Not covered

- Pushing the generated-projects repository to a Git host is still not automated (decision C1).
- Downloading an older commit or a `cancelled/...` tag (FR-30) rather than the latest commit.

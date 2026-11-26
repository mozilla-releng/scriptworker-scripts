# githubscript

Script to handle sensitive operation on Github with Taskcluster. For instance: creating a Github release and publishing Taskcluster artifacts to it.
It's is aimed to be run with [scriptworker](https://github.com/mozilla-releng/scriptworker) (but runs perfectly fine as a standalone script).


## Get the code


First, you need `python>=3.14`.

```sh
# create the virtualenv in ./venv3
virtualenv3 venv3
# activate it
. venv3/bin/activate
git clone https://github.com/mozilla-releng/scriptworker-scripts
cd scriptworker-scripts/githubscript
python setup.py develop
```

### Configure

#### config.json
```sh
cp examples/config.example.json config.json
# edit it with your favorite text editor
```

There are many values to edit. Example values should give you a hint about what to provide. If not, please see [signingscript's README](https://github.com/mozilla-releng/scriptworker-scripts/tree/master/signingscript#config-json) for more details about allowing URLs, or contact the author for other unclear areas.

#### GitHub authentication

Each project's `github_token`, when set, takes precedence and produces a
deprecation warning. Without it, githubscript requests one-hour GitHub App
installation tokens from Taskcluster's `auth.githubRepoToken`, using the GitHub
App each action declares (`GITHUB_APP` in `githubscript/actions/*.py`) and the
worker's Taskcluster credentials (`taskcluster_root_url`,
`taskcluster_client_id` and `taskcluster_access_token`). If a token can't be obtained, the task fails
without falling back to a PAT.

The worker's client, not the task, needs a scope for each app it uses, all
lowercase:

* `auth:github-repo-token:write/<owner>/<repo>:contents:write` for releases and
  commits.
* `auth:github-repo-token:comment/<owner>/<repo>:issues:write` for comments.

Don't grant these scopes to tasks or repository roles: any task holding it could
request a token directly and bypass githubscript's checks.
The token is restricted to the project's repository.
Projects with `contact_github: false` skip token requests and GitHub requests.
Existing PAT entries remain in use until removed.

#### directories and file naming

If you aren't running through scriptworker, you need to manually create the directories that `work_dir` points to.  It's better to use new directories for these rather than cluttering and potentially overwriting an existing directory.  Once you set up scriptworker, `work_dir` will be regularly wiped and recreated.


### task.json

```sh
cp examples/task.example.json /path/to/work_dir
# edit it with your favorite text editor
```

Ordinarily, scriptworker would get the task definition from TaskCluster, and write it to a `task.json` in the `work_dir`.  Since you're initially not going to run through scriptworker, you need to put this file on disk yourself.

The important entries to edit are the:
 * `payload.upstreamArtifacts`: tell where the artifacts should be taken from (you need to download and create the directories locally if you run the script outside of scriptworker)
 * `payload.artifactMap`: tell where the artifacts should be uploaded to
 * `dependencies`: need to match the `taskId` in `payload.upstreamArtifacts`.
 * `payload.gitTag`, `payload.gitRevision`, `payload.isPrerelease`, `payload.releaseName`, `payload.releaseBody` are the release data given to Github.
 * `scopes`: `<prefix>project:<owner>/<repo>` names the Github repository to update and `<prefix>action:<action>` the action to perform.

### run

You're ready to run githubscript!

```sh
githubscript CONFIG_FILE
```

where `CONFIG_FILE` is the config json you created above.

This should download the file(s) specified in the payload and create or update the Github Release associated to it.

### running through scriptworker

Follow the [scriptworker readme](https://github.com/mozilla-releng/scriptworker/blob/master/README.rst) to set up scriptworker, and use `["path/to/githubscript", "path/to/script_config.json"]` as your `task_script`.

:warning: Make sure your `work_dir` points to the same directories between the scriptworker config and the githubscript config!

#### Commit action

The `<prefix>action:commit` scope selects a repository commit. The project must
explicitly include `commit` in `allowed_actions`; no deployed project enables it
by default. Commits authenticate with the same `write` GitHub App as releases
(see [GitHub authentication](#github-authentication)) and never use
`github_token`.

Configure `allowed_branches` (for example `["main", "release/*"]`) on the
project. A missing or empty allowlist rejects every branch. Branches use
case-sensitive fnmatch globs.

Every added or deleted repository path needs a `<prefix>path:<path>` scope on
the task, for example `<prefix>path:version.txt`. A trailing `*` matches any
suffix, following Taskcluster's scope semantics, so `<prefix>path:l10n/*` allows
everything under `l10n/`. Paths are case-sensitive. Upstream tasks control the
contents of the files, so only grant path scopes for files that are safe to
hold arbitrary contents; never grant scopes for build scripts, CI configuration
or other files that get executed. Repository paths are normalized before
matching; absolute paths and any `..` component are rejected for both
additions and deletions.

See [the commit task example](examples/commit_task.example.json). The payload
requires `branch`, `commitMessage`, `upstreamArtifacts`, and `artifactMap`.
Artifact destinations name repository paths; file contents are read as bytes
from the downloaded upstream artifacts. Optional `deletions` lists repository
paths to remove. `githubOwner` and `githubRepoName` work with the project's
`allow_github_repo_override` setting, and must match the scope project.
Multiline messages use the first line as the headline and the remainder as body.
With `contact_github: false`, the worker validates and logs the planned commit.

#### Comment action

The `<prefix>action:comment` scope comments on an issue or pull request. The
project must explicitly include `comment` in `allowed_actions`. Comments
authenticate with the `comment` GitHub App, requesting `issues: write`, and
never use `github_token`.

See [the comment task example](examples/comment_task.example.json). The payload
requires `issueNumber` and `body` (at most 65536 characters). `githubOwner` and
`githubRepoName` work with the project's `allow_github_repo_override` setting,
and must match the scope project. With `contact_github: false`, the worker
validates and logs the planned comment.

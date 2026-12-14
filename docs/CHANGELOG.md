# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `deploy quarto`, `deploy notebook`, `write-manifest quarto`, and `write-manifest notebook` accept `--entrypoint`, like the other deploy commands. `deploy quarto DIR --entrypoint doc.qmd` deploys the same content as `deploy quarto DIR/doc.qmd`, and the positional path defaults to the current directory when `--entrypoint` is given. [#824](https://github.com/posit-dev/rsconnect-python/issues/824)
- `version`, `list` (`server list`), `info`, `details` (`server details`), `environment list`, `integration list`, and `integration templates list` accept `--format [text|json]`, so other tools can read their output. Text is the default. With `--format json`, stdout holds a single JSON document and errors go to stderr. `list --format json` describes each saved server (nickname, URL, kind, default, TLS settings) and never prints secrets. `--json` is an alias for `--format json` on these commands and on `token`, `content build logs`, and `content build run`. [#760](https://github.com/posit-dev/rsconnect-python/issues/760)

### Changed

- `rsconnect bootstrap` requires Connect 2024.05.0 or later. It uses the stable provisioning endpoint.

### Fixed

- Help text and messages name commands the way the CLI was invoked, so when another CLI mounts these commands (e.g. `posit connect`), they say `posit connect server add` rather than `rsconnect add`. They name the server-management commands under `server` (`server add`, `server remove`, `server bootstrap`) rather than their hidden top-level aliases. [#1005](https://github.com/posit-dev/rsconnect-python/issues/1005)
- `rsconnect bootstrap` exits with status 1 when Connect returns an HTTP error (such as 404 from a Connect version that lacks the bootstrap endpoint), a 2xx status other than 200, or no API key. It reports the real status, writes errors to stderr only, and gives a clear message when the response body is not a JSON object. [#716](https://github.com/posit-dev/rsconnect-python/issues/716)
- `rsconnect bootstrap` no longer prints the bootstrap JWT in `-vv` output. [#716](https://github.com/posit-dev/rsconnect-python/issues/716)
- `details` (`server details`) shows the Connect version and installed Python versions for servers added with `login`, using the OAuth login, as it does for servers added with an API key.

## [1.34.1] - 2026-11-19

### Fixed

- `write-manifest --overwrite` with `-r uv.lock` regenerates the exported `requirements.txt.lock`, so the file on disk matches the checksum recorded in the manifest. Requirements files supplied directly are preserved. [#991](https://github.com/posit-dev/rsconnect-python/pull/991)

## [1.34.0] - 2026-11-18

### Added

- Reads deployment settings from `[tool.posit.connect]` in `pyproject.toml` and generates it in quickstart projects. The legacy `[tool.rsconnect]` name remains supported with a deprecation warning. [#976](https://github.com/posit-dev/rsconnect-python/pull/976)

### Removed

- **Breaking:** Removes support for running the CLI on Python 3.8–3.10. Installing on those versions resolves to 1.33.2, the last compatible release. Content can still target those versions: install the CLI in its own environment with `uv tool install rsconnect-python` ([Installation](index.md#installation)), and select the content Python with `--python` ([Choosing the content Python](deploying.md#choosing-the-content-python)) [#972](https://github.com/posit-dev/rsconnect-python/pull/972).

### Fixed

- `rsconnect quickstart` without `--python` targets the newest Python available on the configured Connect server, instead of the CLI Python. It falls back to the CLI Python with a warning when the server is unavailable. [#978](https://github.com/posit-dev/rsconnect-python/pull/978)
- Follows symlinks when bundling content: linked files are archived with their target contents and linked directories are included, instead of archiving broken links or omitting the directories. [#955](https://github.com/posit-dev/rsconnect-python/pull/955)
- Passes `--package-installer` through in `write-manifest <framework>` and `deploy quarto`. The option was accepted but ignored, so the manifest always recorded `pip`. [#877](https://github.com/posit-dev/rsconnect-python/pull/877)
- `system caches delete` exits with status 1 when the Connect task that deletes the cache fails. [#876](https://github.com/posit-dev/rsconnect-python/pull/876)

## [1.33.2] - 2026-11-10

### Fixed

- Explains when the latest rsconnect-python release requires a different Python version and suggests installing it with `uv tool install`. [#953](https://github.com/posit-dev/rsconnect-python/pull/953)

## [1.33.1] - 2026-11-09

### Fixed

- Imports in environments that have the `uv` executable but not its Python module, such as conda-forge, instead of failing with `ModuleNotFoundError: No module named 'uv'`. Finds `uv` on `PATH` instead. [#938](https://github.com/posit-dev/rsconnect-python/pull/938)

## [1.33.0] - 2026-11-09

### Added

- Adds `rsconnect token`, which prints the OAuth access token from `rsconnect login` for tools such as the Connect SDKs. It never prints API keys [#884](https://github.com/posit-dev/rsconnect-python/pull/884).
- Adds `--refresh` to `rsconnect token` to get a new token after the server rejects the current one, and `--format json` for machine-readable output [#884](https://github.com/posit-dev/rsconnect-python/pull/884).
- `rsconnect token` exits with status 4 when you must log in again [#884](https://github.com/posit-dev/rsconnect-python/pull/884).
- Adds `--guid` to the `deploy` commands and `preflight` to target existing Connect content, matching the `content` commands. Use `--app-id` for Connect Cloud and shinyapps.io [#915](https://github.com/posit-dev/rsconnect-python/pull/915).
- Warns when `deploy notebook --static` receives options or extra files that do not affect the rendered HTML, such as `--requirements-file`, `--force-generate`, and `--image` [#925](https://github.com/posit-dev/rsconnect-python/pull/925).
- Warns when `pip freeze` generates requirements with a local Python version that does not satisfy the project requirement, as `rsconnect preflight` does [#932](https://github.com/posit-dev/rsconnect-python/pull/932).
- Recommends `rsconnect login` for Connect in the getting-started documentation, with API keys as an alternative [#919](https://github.com/posit-dev/rsconnect-python/pull/919).

### Removed

- **Breaking:** Removes support for targeting Posit Connect content by numeric ID. Use the content's globally unique identifier (GUID) instead. Numeric `--app-id` values fail with instructions for finding the GUID. Connect Cloud and shinyapps.io IDs still work [#915](https://github.com/posit-dev/rsconnect-python/pull/915).

### Fixed

- Stops requiring a requirements file or `--force-generate` for `deploy notebook --static`, and stops reading `renv.lock`. The environment needs only `nbconvert`, `ipykernel`, and the notebook imports [#924](https://github.com/posit-dev/rsconnect-python/pull/924).
- Deploys and activates rendered and static content, such as R Markdown, Quarto, notebooks, and HTML, in one step. Verifying a draft first made Connect render the content twice [#883](https://github.com/posit-dev/rsconnect-python/pull/883).
- Deploys rendered and static content as a draft with `--draft`, without verifying it [#883](https://github.com/posit-dev/rsconnect-python/pull/883).
- Requests the latest patch release when `--override-python-version` has only a major and minor version, such as `3.11`. Connect versions before 2025.03.0 need a full version, such as `3.11.5` [#911](https://github.com/posit-dev/rsconnect-python/pull/911).
- Inspects activated or project virtual environments, including from `uv tool install`, and checks the same environment in `rsconnect preflight`. Use `--python` to choose a different environment [#920](https://github.com/posit-dev/rsconnect-python/pull/920).
- Updates existing content when deploying to Connect in Snowpark Container Services (SPCS) with `--app-id` or `--guid`, instead of failing with "Unable to infer Connect client" [#915](https://github.com/posit-dev/rsconnect-python/pull/915).
- Uses the `/__api__/v1/bootstrap` endpoint for `rsconnect bootstrap`, falling back to the deprecated experimental endpoint before Connect 2024.05.0 [#879](https://github.com/posit-dev/rsconnect-python/pull/879).
- Serializes OAuth token refreshes across processes, so concurrent commands do not invalidate each other's rotated refresh tokens [#884](https://github.com/posit-dev/rsconnect-python/pull/884).
- Explains that single sign-on (SSO) blocks publishing to a Connect Cloud account with client credentials, instead of suggesting the publisher role [#868](https://github.com/posit-dev/rsconnect-python/pull/868) [#878](https://github.com/posit-dev/rsconnect-python/pull/878).
- Reports editable dependencies outside the deployment directory, which Connect cannot install, in generated and user-provided requirements [#909](https://github.com/posit-dev/rsconnect-python/pull/909).
- Keeps packages whose name or path contains `rsconnect` when filtering requirements [#909](https://github.com/posit-dev/rsconnect-python/pull/909).
- Requires pip 20.3 or later to generate requirements from an environment. For older environments, upgrade pip or provide a requirements file [#909](https://github.com/posit-dev/rsconnect-python/pull/909).
- Rewrites editable dependencies inside the deployment directory, written as absolute paths or `file:` URLs, as paths relative to the bundle so Connect can install them [#931](https://github.com/posit-dev/rsconnect-python/pull/931).
- Reports local editable dependencies in single-notebook bundles, which do not include local packages, instead of failing on the server [#931](https://github.com/posit-dev/rsconnect-python/pull/931).
- Excludes development dependencies and other dependency groups from requirements exported from `uv.lock` [#928](https://github.com/posit-dev/rsconnect-python/pull/928).
- Exports `uv.lock` for notebooks and Quarto documents that you pass as a bare or relative path [#929](https://github.com/posit-dev/rsconnect-python/pull/929).
- Regenerates `requirements.txt` with `--force-generate` in the `write-manifest` commands for Python frameworks, such as `write-manifest api` [#891](https://github.com/posit-dev/rsconnect-python/pull/891).
- Records requirements file paths relative to the deployment directory in manifests, including absolute paths and paths such as `deps/../requirements.txt` [#910](https://github.com/posit-dev/rsconnect-python/pull/910).
- Rejects a requirements file outside the deployment directory, including through a symlink, instead of warning [#910](https://github.com/posit-dev/rsconnect-python/pull/910).
- Writes the manifest for `write-manifest voila` to the given directory and uses its requirements file, instead of the parent directory's [#890](https://github.com/posit-dev/rsconnect-python/pull/890).
- Accepts `pyproject.toml` files that start with a UTF-8 byte order mark [#905](https://github.com/posit-dev/rsconnect-python/pull/905).
- Reports a malformed `pyproject.toml` as an error instead of a traceback [#903](https://github.com/posit-dev/rsconnect-python/pull/903).
- Reports `project.dependencies` entries in `pyproject.toml` that are not strings as invalid [#904](https://github.com/posit-dev/rsconnect-python/pull/904).
- Shows the current directory as `.` in the missing requirements file error instead of leaving it blank [#906](https://github.com/posit-dev/rsconnect-python/pull/906).
- Reports a dangling symlink and how to fix it during bundling, instead of a traceback [#907](https://github.com/posit-dev/rsconnect-python/pull/907).
- Reports a concise error instead of a traceback when `nbconvert` fails to render a notebook for `deploy notebook --static` [#908](https://github.com/posit-dev/rsconnect-python/pull/908).
- Removes the duplicate `--verbose` option from `content build ls` [#912](https://github.com/posit-dev/rsconnect-python/pull/912).
- Requires `snowflake-cli` 2.8.2 or later on Python 3.8 and 3.9, and 3.23.0 or later on Python 3.10 and later, in the `snowflake` extra [#933](https://github.com/posit-dev/rsconnect-python/pull/933).

## [1.32.0] - 2026-10-16

- OAuth clients now register with Posit Connect as "Posit CLI", the name shown on
  the consent screen. Previously registered clients keep their existing name.
- Resumable device login stores approved tokens in a separate system keyring
  entry when available, keeping only a reference in pending state. Protected-file
  fallback and retries from existing plaintext checkpoints remain supported.
  Cloud retries preserve rotated tokens without replacing a saved login before account lookup completes.
- Credential files written through the default file backend are created with
  private permissions, and existing files have their permissions repaired before
  new credentials are written. Unchanged files also have their permissions repaired.
  Saves retain existing symlinks and hardlinks and can update writable files
  without write access to the parent directory.
- Authentication errors and verbose HTTP diagnostics omit provider-supplied
  error descriptions, response reasons and redirect headers that could expose
  credentials. OAuth response bodies and redirect destinations are also omitted
  from verbose logs, along with all OAuth response header values.
  Resumable Cloud account lookup uses the same protection. Encoded credential
  query names are redacted, and cookie diagnostics omit names as well as values.
- Generated manifests and bundles exclude `.rsconnect-python` directories and
  the configured CLI credential directory, including explicit extra files and
  symlink aliases. Publishing from inside that directory is rejected, including
  static notebook rendering before execution. Prepared
  bundle archives remain unchanged.
- `login` and `add --connect-cloud` can start device-code authentication and return
  approval details as JSON. Finish a pending login by nickname with `--finish`.
  Use `--timeout` to bound the entire finish invocation, including account lookup.
  Resumable login requires POSIX (Linux or macOS). Pending state is validated
  before saving and uses owner-only permissions. Connect Cloud finish retains the original OAuth client.
- Added `rsconnect preflight` to check Python and Node.js runtime availability on
  self-hosted Posit Connect and Snowpark Container Services (SPCS), from POSIX systems. For first
  publishes, it considers server installations marked publishable. Python
  preflight can add a missing `.python-version` for new content with no
  constraint; Node.js preflight checks `package.json`'s `engines.node` range and
  server runtime availability.
  Preflight accepts Python file targets as well as directories. Its JSON reports
  distinguish unresolved checks from operational errors. Runtime incompatibility
  exits with status 3; operational errors exit with status 1.
  Unsafe or oversized deployment records return actionable uncertainty.
- `write-manifest` now writes `requirements.txt` with the same bytes that it uses for
  the manifest checksum. On Windows, the file had CRLF line endings and the checksum did
  not match. An existing requirements file with CRLF line endings also has the correct
  checksum now.
- `rsconnect quickstart` without `--python` now creates the project's virtual environment
  with the Python that runs `rsconnect`. Before, uv picked the newest installed Python
  that satisfied `requires-python`. Dependencies could then fail to install on a
  Python version so new that they had no wheels for it yet.
- On Python 3.9 and later, rsconnect-python now requires PyJWT 2.15.0 or later, which
  fixes several security advisories. Python 3.8 keeps the old minimum, because no fixed
  PyJWT release supports it.

## [1.31.1] - 2026-09-10

- Deploys to Posit Connect Cloud now request the Python version the content needs,
  instead of leaving Connect Cloud to fall back to Python 3.9. The version comes from
  the same `.python-version`, `pyproject.toml`, or `setup.cfg` requirement that already
  goes into the manifest. The requested version is logged on each deploy. It names a
  minor version only -- a `.python-version` of `3.11.5` requests 3.11 -- because Connect
  Cloud selects the patch release itself.

## [1.31.0] - 2026-09-08

- Posit Connect Cloud is now a supported deployment target, alongside Posit
  Connect and shinyapps.io.
- New `rsconnect content migrate-to-connect-cloud` points a directory's local
  deployment record at an existing Posit Connect Cloud content item, so the next
  deploy from that directory updates that item instead of creating a second one.
  Use it after migrating shinyapps.io content to Connect Cloud:
  `rsconnect content migrate-to-connect-cloud ./my-app -n cloud
  --content-id <id>`. Nothing is copied and no bundle is uploaded — the content
  must already exist in Connect Cloud, and only local files change. A
  shinyapps.io record is removed once its content has been migrated, since that
  record is then dead; a record for a Posit Connect server is kept, so the
  directory can go on deploying to both. Pass `--from-server` to choose which
  record to migrate when there are several.
- A deploy with no target now reuses the directory's single deployment record before
  the default server. Ambiguous records, removed credentials, and shared server URLs
  must be resolved explicitly; first deploys and `--new` still use the default.
- Deploying to a saved shinyapps.io server no longer sends a Posit Connect API key to
  shinyapps.io. Previously `rsconnect deploy ... -n <shinyapps-nickname>` with
  `CONNECT_API_KEY` set in the environment failed with an unrelated protocol error;
  that key is now ignored, as are `CONNECT_INSECURE` and `CONNECT_CA_CERTIFICATE`.
  Passing `-k/--api-key`, `-i/--insecure`, `-c/--cacert`, or
  `--snowflake-connection-name` on the command line is now reported as a conflict.
  Other Posit Connect deploy options remain accepted and ignored for shinyapps.io.
- `rsconnect add` now reports invalid option combinations and unreadable
  certificate files as plain error messages. Previously these surfaced as raw
  Python tracebacks.
- Deploying with a nickname (`-n`) no longer fails when `SHINYAPPS_ACCOUNT`,
  `SHINYAPPS_TOKEN`, or `SHINYAPPS_SECRET` happen to be set in the environment.
  Those values are ignored for nickname deploys — the saved credential is what
  the nickname means. A typed `-T/--token` or `-S/--secret` still conflicts with
  `-n`.
- Credentials are now redacted from verbose (`-v`) log output and from error
  messages that quote a request URL. This covers authorization and signing
  headers, OAuth tokens and client secrets in request and response bodies, the
  query-string credentials of presigned bundle-upload URLs, and the values of
  environment variables passed with `-E` (names are still logged).
- `rsconnect deploy manifest` and `rsconnect deploy bundle` no longer overwrite
  the title of existing content when `-t/--title` is not given. Previously a
  redeploy reset the server-side title to one derived from the manifest or
  bundle; now, as with the other deploy commands, a redeploy without `-t`
  leaves the existing title unchanged.
- `rsconnect deploy pyproject` no longer uses the server nickname (`-n`) as a
  title override. The title now comes from `-t/--title` or the pyproject
  metadata, so redeploying with a nickname no longer renames existing content
  after the nickname.
- Added support for Python 3.14. The test suite now runs on Python 3.14 in CI.
- `rsconnect deploy` subcommands now accept `--quiet`, which suppresses the
  step-by-step progress lines and the streamed server build log, printing only
  the deployed content URL to stdout so it can be captured with
  `URL=$(rsconnect deploy ... --quiet)`. Errors still go to stderr, and on a
  failed deploy the server task log is emitted to stderr so failures remain
  diagnosable. `--quiet` cannot be combined with `-v/--verbose`, and for
  shinyapps.io deploys it also skips opening a browser.

## [1.30.0] - 2026-07-16

- Fixed a bug where `rsconnect deploy notebook --static` failed with `Unable to
  include the file <version> in the bundle: No such file or directory`. The
  Python version string recorded for the manifest was passed to `nbconvert` as
  if it were the local interpreter path; the actual interpreter is now used.
- Fixed a bug where `rsconnect deploy manifest manifest.json` (and other deploy
  commands given a bare filename) failed to detect git metadata. The directory
  passed to git detection was empty in that case, which caused detection to be
  silently skipped; it now falls back to the current directory.
- The `CONNECT_SERVER_VERSION` environment variable can now be set to tell
  rsconnect-python which Connect version to assume for feature-availability
  checks. Some servers can be configured to suppress their version, which makes
  version-gated features (such as draft deploys and git metadata) default to
  off; setting `CONNECT_SERVER_VERSION` opts back in. When it is set, its value
  is used directly and the `server_settings` request for the version is skipped.
- `rsconnect deploy` commands now verify content before activating it. The new
  bundle is deployed as a draft, its preview URL is accessed to confirm the
  content starts, and only then is the bundle activated. If verification fails,
  the bundle is left as a draft and the previously-active bundle keeps serving,
  so a broken build never becomes the active version. `--draft` still deploys
  without activating (and now verifies the draft rather than the active
  content), and `--no-verify` skips verification and activates immediately.
  Draft deploys require Connect 2025.06.0 or later; against older servers the
  bundle is deployed and activated in one step and the active content is
  verified, as before.
- `rsconnect deploy` commands now check PyPI once a day for a newer release of
  rsconnect-python and print an upgrade hint to stderr when one is available.
  The result is cached so most invocations make no network request. Set
  `RSCONNECT_DISABLE_VERSION_CHECK=1` to turn the check off entirely.
- The "no package-lock.json" error when deploying Node.js content now states
  that Connect installs Node.js dependencies with npm, helping publishers who
  build with yarn or pnpm understand why a `package-lock.json` is required.
- `pyproject.toml` can now be supplied via `--requirements-file` for deploy and
  write-manifest.
- Perform case insensitive matching of the configured Snowflake connection authenticator.
- New `login` and `logout` subcommands for authenticating to Connect via OAuth.
  `login` opens a browser interactively (or uses `--use-device-code` for
  headless environments). Alternatively, `--identity-token` (or
  `--identity-token-file`, and the `CONNECT_IDENTITY_TOKEN` /
  `CONNECT_IDENTITY_TOKEN_FILE` environment variables) exchanges an OIDC
  identity token, such as a GitHub Actions OIDC token, for a short-lived
  Connect API key. In all cases the resulting credential is saved for the
  server.
- Servers can now be marked as the default with `rsconnect add --set-default`.
  When neither `-n/--name` nor `-s/--server` is provided, the default server is
  used automatically. `rsconnect login` sets the server as default unless
  `--no-set-default` is passed. `CONNECT_SERVER` still takes precedence. An
  already-saved server can be made the default without re-adding it using
  `rsconnect server set-default -n <name>`. The new `rsconnect server` command
  group also aliases `add`, `list`, `remove`, `details`, and `bootstrap`.
  These commands are now listed under `rsconnect server` in `rsconnect --help`;
  the top-level forms (`rsconnect add`, etc.) continue to work unchanged.
- New `environment` subcommand for managing execution environments on Connect.
- New `integration` subcommand for managing OAuth integrations on Connect.

### Added

- R dependency detection from an `renv.lock` file. When deploying Python content
  that also uses R (e.g. `rpy2`), rsconnect-python reads the lockfile and adds the
  R version and packages to the manifest so Posit Connect can restore the R
  library. The lockfile location honors the `RENV_PATHS_LOCKFILE` environment
  variable. Use `--exclude-renv` to opt out.
- `rsconnect quickstart` command for scaffolding a new Connect-ready project.
  Supported types: `streamlit`, `shiny`, `fastapi`, `api`, `flask`, `notebook`,
  `voila`, `quarto`. Creates a uv-managed virtualenv and prints
  the local-run and deploy commands.
- `rsconnect deploy pyproject` command for deploying a project described by
  `pyproject.toml` with a `[tool.rsconnect]` table containing `app_mode` and
  `entrypoint`. Designed as the deploy partner for projects scaffolded by
  `rsconnect quickstart` but works with any conforming `pyproject.toml`.
- `rsconnect write-manifest pyproject` command for creating a `manifest.json`
  from a project's `pyproject.toml` with a `[tool.rsconnect]` table. Also
  writes the environment file the manifest references (e.g. `requirements.txt`),
  regenerating it on each run unless it is itself the requirements source.
- `rsconnect deploy bundle` command for deploying a previously built content
  bundle (a `.tar.gz`, such as one downloaded from a Connect server) directly to
  a server. The bundle is uploaded as-is and its existing `manifest.json`
  determines the content type and dependencies, making it easy to copy content
  from one server to another.
- `rsconnect deploy git` command for creating a [git-backed deployment](https://docs.posit.co/connect/user/git-backed/).
  Use `--branch` to specify a branch (default: main) and `--subdirectory` to deploy content from a subdirectory.

### Changed

- Bumped the `click` dependency floor to `>=8.2.0`. The newer `click.Choice`
  generic support is used by `rsconnect quickstart` to validate the project
  type argument.
- Added `uv>=0.9.0` as a runtime dependency. `rsconnect quickstart` invokes
  `uv venv` and `uv sync` to populate the scaffolded project's virtualenv.
  `uv` installs as a self-contained wheel from PyPI alongside `rsconnect`.

### Removed

- Removed the experimental `rsconnect mcp-server` command. Modern coding agents
  are already able to discover and invoke command-line tools directly, so the
  command is no longer needed. The optional `mcp` install extra has also been
  removed.
- Removed minimum Connect version indicators from CLI help for versions older
  than 2024 (e.g. `[v2021.08.0+]`), since those releases are no longer supported.
  Indicators for 2024 and newer versions are retained.
- Removed references to Posit Cloud from command help and docstrings, as
  publishing to Posit Cloud is no longer supported.

### Fixed

- Python virtual environments (e.g. `.venv`) in a Node.js project directory are
  now excluded from the generated `manifest.json`, matching the behavior of the
  Python and Quarto content types.

## [1.29.0] - 2026-04-29

- Added `rsconnect deploy nodejs` command for deploying Node.js applications
  (Express, Fastify, etc.) to Posit Connect. Supports JavaScript and TypeScript
  entry points with auto-detection from package.json. Requires Posit Connect with
  Node.js runtime enabled.

### Added

- `rsconnect content get-lockfile` command allows fetching a lockfile with the
  dependencies installed by connect to run the deployed content
- `rsconnect content venv` command recreates a local python environment
  equal to the one used by connect to run the content.
- Added `--requirements-file` option on deploy and write-manifest commands to
  supply an explicit requirements file instead of detecting the environment.
- `uv.lock` can now be supplied via `--requirements-file` for deploy and write-manifest.
- Bundle uploads now include git metadata (source, source_repo, source_branch, source_commit)
  when deploying from a git repository. This metadata is automatically detected and sent to
  Posit Connect 2025.12.0 or later. Use `--metadata key=value` to provide additional metadata
  or override detected values. Use `--no-metadata` to disable automatic detection. (#736)

## [1.28.2] - 2025-12-05

### Fixed

- Corrected Changelog to show the correct version number of the 1.28.1 release.

### Removed

- Removed support for publishing to Posit Cloud. Posit Cloud no longer hosts
  deployed content. Users should migrate to Connect Cloud or Posit Connect.


## [1.28.1] - 2025-12-05

### Fixed

- `rsconnect list` now properly functions when a stored server has no nickname.
- Fixes the HTTP User-Agent string to use PascalCase formatting. HTTP requests now identify the client as `RSConnectPython/x.y.z` instead of `rsconnect-python/x.y.z`.

### Changed

- Most callers of internal, undocumented Connect APIs have been updated to use
  documented v1 APIs.

## [1.28.0] - 2025-11-06

### Added

- Added `rsconnect mcp-server` command to expose rsconnect-python functionality to
  LLM clients via the Model Context Protocol. The server provides a `get_command_info`
  tool that returns parameter schemas for any rsconnect command, allowing LLMs
  to more easily construct valid CLI commands.

- You can now deploy Holoviz Panel applications. This requires Posit Connect release 2025.11.0
  or later. Use `rsconnect deploy panel` to deploy, or `rsconnect write-manifest panel`
  to create a manifest file.

### Fixed

- Snowflake SPCS (Snowpark Container Services) authentication now properly handles API keys
  and aligns with codebase patterns for server type detection and initialization.

### Added

- Introduced `--package-installer=uv|pip` option to enforce a specific package installer
  to be used when deploying content. When omitted, the server will decide.

## [1.27.1] - 2025-08-12

### Fixed

- Python Shiny apps can be deployed when Connect server version is hidden. (#695)

## [1.27.0] - 2025-07-10

### Added

- Added support for the `--draft` option when deploying content,
  this allows to deploy a new bundle for the content without exposing
  it as a the activated one.
- Improved support for Posit Connect deployments
  hosted in Snowpark Container Services.
- Relicensed package from GPL to MIT.

### Fixed

- Command-line options like `--api-key` and associated environment variables
  like `CONNECT_API_KEY` take precedence over values in a stored deployment
  target. (#684)

## [1.26.0] - 2025-05-28

### Added

- Added support for interaction with Posit Connect deployments
  hosted in Snowpark Container Services.
- `rsconnect` now detects Python interpreter version requirements from
  `.python-version`, `pyproject.toml` and `setup.cfg`
- `--python` and `--override-python-version` options are now deprecated
  in favor of using `.python-version` requirement file.

## [1.25.2] - 2025-02-26

### Fixed

- Display system error message when `rsconnect.environment` inspection fails

## [1.25.1] - 2024-12-20

### Added

- Added validation for required flags for the `rsconnect system caches delete` command.
- Added `--force` flag to `rsconnect content build run` command. This allows users
  to force builds when a build is already marked as running. (#630)

## [1.25.0] - 2024-12-18

### Added

- You can now deploy Gradio applications. This requires Posit Connect release 2024.12.0
  or later. Use `rsconnect deploy gradio` to deploy, or `rsconnect write-manifest gradio`
  to create a manifest file.

### Changed

- The `rsconnect content build run --poll-wait` argument specifies an integral
  number of seconds. It previously allowed fractional seconds. (#608)

- Uses the public Connect server API endpoint `/v1/tasks/{id}` to poll task
  progress. (#608)

### Removed

- Uncalled `RSConnectClient.app_publish()` function, which referenced an
  obsolete workflow.

## [1.24.0] - 2024-05-28

### Added
- Added support for creating manifests for TensorFlow models.
- Added support for deploying TensorFlow models.

## [1.23.0] - 2024-04-04

### Added
- Added support for creating manifests for Shiny Express apps.
- Added support for deploying interactive Quarto dashboards that use Shiny Express syntax.

### Changed

- When deploying Shiny for Python applications on servers using a version of
  Connect prior to 2024.01.0, there is an incompatibility with
  `starlette>=0.35.0`. When deploying to these servers, the starlette version
  is now automatically set to `starlette<0.35.0`.

### Fixed

- Quarto content is marked as a "site" only when there are multiple input
  files. (#552)

- Quarto content automatically ignores `name.html` and `name_files` when
  `name.md`, `name.ipynb`, `name.Rmd`, or `name.qmd` is an input. (#553)

- Patterns provided to `--exclude` allow NT-style paths on Windows. (#320)

### Removed

- Python 3.7 support.

## [1.22.0] - 2024-01-23

### Added
- Added support for deploying Shiny express apps.
- Added support for deploying Shiny Express applications.
- Added a `--retry` flag to the `rsconnect content build run` command to re-run
  builds for all content in the NEEDS_BUILD, ABORTED, ERROR, or RUNNING state.

### Changed
- Improved the error and warning outputs when options conflict by providing the source
  from which the values have been determined. This allows for faster resolution of issues
  when combinations of stored credentials, environment variables and command line options
  are used.
- Updated verbose mode to output the source of all options being used when processing the
  CLI command.

### Fixed
- Interrupting a long-running `rsconnect content build run` command with `^C`
  will now update the local state file before attempting graceful cleanup. This
  should help prevent users from getting stuck a "build already running" state.
  See [#467](https://github.com/posit-dev/rsconnect-python/issues/467) for details.

- Addressed an error which occurred when attempting to create manifests for
  Quarto documents. (#534)

## [1.21.0] - 2023-10-26

### Fixed
- The `https_proxy` environment variable is recognized as a synonym for
  `HTTPS_PROXY`.
- When adding a new server, the initial request now includes an
  authorization header containing the API key. This is needed
  for Connect installations behind a proxy that only passes
  authenticated requests.
- Common environment directories (`env, venv, .env, .venv`) are no longer
  excluded by name. Environments are detected by the presence of a python
  executable in `bin` or `Scripts` and excluded.
- Lines output from `pip freeze` which start with [notice] are filtered out from the generated `requirements.txt`.

### Added
- Added support for the `no_proxy` or `NO_PROXY` environment variables to specify
  hosts that should not be accessed via proxy server. It's a comma-separated list
  of host or domain suffixes. For example, specifying `example.com` will
  bypass the proxy for example.com, host.example.com, etc.
- If an entrypoint is not specified with `--entrypoint`, rsconnect-python will try
  harder than before to choose an entrypoint file. In addition to the previously
  recognized filename patterns, the file patterns `app-*.py`, `app_*.py`, `*-app.py`,
  and `*_app.py` are now considered. However, if the directory contains more than
  one file matching these new patterns, you must provide rsconnect-python with an
  explicit `--entrypoint` argument.
- Added a new verbose logging level. Specifying `-v` on the command line uses this
  new level. Currently this will cause filenames to be logged as they are added to
  a bundle. To enable maximum verbosity (debug level), use `-vv`.
- Added a verification step to the deployment process that accesses the deployed content.
  This is a `GET` request to the content without parameters. The request is
  considered successful if there isn't a 5xx code returned (errors like
  400 Bad Request or 405 Method Not Allowed because not all apps support `GET /`).
  For cases where this is not desired, use the `--no-verify` flag on the command line.
- Added the `deploy flask` command.
- Added the `write-manifest flask` command.

### Changed
- Removing experimental support for Conda. Connect does not support restoring Conda environments.

## [1.20.0] - 2023-09-11

### Fixed
- Python virtualenvs are now detected in Windows environments, and are automatically
  excluded from the uploaded bundle.
- Error deploying to shinyapps.io when `--app-id` is provided [#464](https://github.com/posit-dev/rsconnect-python/issues/464).

### Added

- Add `--disable-env-management`, `--disable-env-management-py` and `--disable-env-management-r` flags for all content types
  that support environment restores. These flags indicate to Connect that the user is responsible for Python/R package
  installation, and Connect should not install packages during the build. The Python/R packages must still be available in the runtime
  environment in order to run the content. This is especially useful if off-host execution is enabled when the execution environment
  (specified by `--image`) already contains the required packages. Requires Posit Connect `>=2023.07.0`.

## [1.19.1] - 2023-08-01

### Added
- Failed deploys to shinyapps.io will now output build logs. Posit Cloud application deploys will also output build logs once supported server-side.
- Redeploy to Posit Cloud from a project now correctly associates the content with that project.

## [1.19.0] - 2023-07-12

### Added

- The `CONNECT_TASK_TIMEOUT` environment variable, which configures the timeout for [task based operations](https://docs.posit.co/connect/api/#get-/v1/tasks/-id-). This value translates into seconds (e.g., `CONNECT_TASK_TIMEOUT=60` is equivalent to 60 seconds.) By default, this value is set to 86,400 seconds (e.g., 24 hours).
- Deploys for Posit Cloud now support Quarto source files or projects with `markdown` or `jupyter` engines.


## [1.18.0] - 2023-06-27

### Added
- Deploys for Posit Cloud and shinyapps.io now accept the `--visibility` flag.

### Changed
- Removes redundant client-side compatibility checks in favor of server-side compatibility checks when deploying Python content. Note that the error handling may differ between versions of Connect. See Connect release notes for additional details regarding compatibility.

## [1.17.1] - 2023-05-25

### Fixed
- Shiny app deployment fails when static content is present in the app [#373](https://github.com/posit-dev/rsconnect-python/issues/373).

## [1.17.0] - 2023-05-12

### Added
- `deploy html` and `deploy manifest` now support deployment to Posit Cloud.

- Added `system caches list` and `system caches delete` commands which allow administrators to enumerate and delete R and Python runtime caches from Connect servers [#384](https://github.com/posit-dev/rsconnect-python/pull/384). Read more about the feature in our [docs](https://docs.posit.co/connect/admin/server-management/runtime-caches/).

### Changed
- Cloud deployments accept the content id instead of application id in the --app-id field.
- The `app_id` field in application store files also stores the content id instead of the application id.
- Application store files include a `version` field, set to 1 for this release.

### Fixed
- cacert read error when adding/updating a server [#403](https://github.com/posit-dev/rsconnect-python/issues/403).
- getdefaultlocale no longer work with newer versions of Python [#397](https://github.com/posit-dev/rsconnect-python/issues/397) [#399](https://github.com/posit-dev/rsconnect-python/issues/399).
- extra files not being included in write-manifest [#416](https://github.com/posit-dev/rsconnect-python/issues/416).

## [1.16.0] - 2023-03-27

### Added
- The `CONNECT_REQUEST_TIMEOUT` environment variable, which configures the request timeout for all blocking HTTP and HTTPS operations. This value translates into seconds (e.g., `CONNECT_REQUEST_TIMEOUT=60` is equivalent to 60 seconds.) By default, this value is 300.

### Fixed

- Extra files were not being included in deploy Voila.

- Error message to indicate the Python also has to be configured in Connect.

## [1.15.0] - 2023-03-15

### Added
- Added `deploy voila` command to deploy Jupyter Voila notebooks. See the [user documentation](https://docs.posit.co/connect/user/publishing-cli-notebook/#interactive-voila-deployment)
    for more information.

### Changed
- `deploy html` was refactored. Its behavior is described below.

#### Deploying HTML
Specifying a directory in the path will result in that entire directory*, subdirectories, and sub contents included in the deploy bundle. The entire directory is included whether or not an entrypoint was supplied


e.g.
using the following directory,
```
├─ my_project/
│ ├─ index.html
│ ├─ second.html
```
and the following command:
```
rsconnect deploy html -n local my_project
```
or this command:
```
rsconnect deploy html -n local my_project -e my_project/index.html
```
we will have a bundle which includes both `index.html` and `second.html`

- specifying a file in the path will result in that file* - not the entire directory - included in the deploy bundle

e.g.
using the following directory,
```
├─ my_project/
│ ├─ index.html
│ ├─ second.html
```
and the following command:
```
rsconnect deploy html -n local my_project/second.html
```
we will have a bundle which includes `second.html`

- a note regarding entrypiont
    - providing an entrypoint is optional if there's an `index.html` inside the project directory, or if there's a *single* html file in the project directory.
    - if there are multiple html files in the project directory and it contains no `index.html`, we will get an exception when deploying that directory unless an entrypoint is specified.

- if we want to specify an entrypint, and we are executing the deploy command outside a project folder, we must specify the full path of the entrypoint:

```
rsconnect deploy html -n local my_project -e my_project/second.html
```

- if we want to specify an entrypint,  and we are executing the deploy command inside the project folder, we can abbreviate the entrypoint, like so:
```
cd my_project
rsconnect deploy html -n local ./ -e second.html
```


*Plus the manifest & other necessary files needed for the bundle to work on Connect.

## [1.14.1] - 2023-02-09

### Fixed

- Extra files were not being included in certain deploy and write-manifest commands.

### Added

- The `--cacert` option now supports certificate files encoded in the Distinguished Encoding Rules (DER) binary format. Certificate files with DER encoding must end in a `.cer` or `.der` suffix.
- The `--python` option now provides additional user guidance when an invalid path is provided.

### Changed

- The `--cacert` option now requires that Privacy Enhanced Mail (PEM) formatted certificate files end in a `.ca-bundle`, `.crt`, `.key`, or `.pem` suffix.

## [1.14.0] - 2023-01-19

### Changed
- You can now redeploy to a content with an "unknown" app mode. A content item's app mode is "unknown" if it was created, but never deployed to, or its deployment failed before an app mode could be determined.

### Removed

- Python 3.5 & 3.6 support.

- `rsconnect-python` no longer considers the `RETICULATE_PYTHON` environment variable.
  In environments where `RETICULATE_PYTHON` is set outside a project context (e.g. by a Posit Workbench administrator),
  attempting to deploy content or write manifests in projects using virtual environments required explicitly setting `--python /path/to/virtualenv/python`.
  Removing `RETICULATE_PYTHON` detection should simplify the use of the CLI in this case.

## [1.13.0] - 2022-12-02

### Added
- When running rsconnect bootstrap, you can now specify the jwt secret using the CONNECT_BOOTSTRAP_SECRETKEY environment variable.

### Changed
- Update pip_freeze to use `pip freeze` since Connect filters for valid package paths in the backend and it no longer depends on the undocumented behavior of `pip list --format=freeze`. This reverts the change made in 1.5.2.

- Renamed the deploy_html `excludes` flag to `exclude` for consistency with other deploy commands.

## [1.12.1] - 2022-11-07

### Changed
- Updated actions.py to reuse code in main, minus the CLI parts. As a result deploy_jupyter_notebook and deploy_by_manifest had their return signatures changed. They now return None.

## [1.12.0] - 2022-10-26

### Added
- You can now use the new rsconnect bootstrap command to programmatically provision an initial administrator api key on a fresh Connect instance. This requires RStudio Connect release 2022.10.0 or later and Python version >= 3.6.

## [1.11.0] - 2022-10-12

### Added
- Add support for deployment on RStudio Cloud

### Changed
- rsconnect-python will now issue warnings if it detects environmental variables that overlap with stored credentials

## [1.10.0] - 2022-07-27

### Added
- You can now deploy Shiny for Python applications with `deploy shiny`
- In addition to deploying to Connect, you can now deploy to shinyapps.io with `deploy shiny` or `deploy manifest`
- The `add` option now supports shinyapps.io credentials.

## [1.9.0] - 2022-07-06
### Added

- You can now deploy Quarto documents in addition to Quarto projects. This
  requires RStudio Connect release 2021.08.0 or later. Use `rsconnect deploy
  quarto` to deploy, or `rsconnect write-manifest quarto` to create a manifest
  file.

### Changed

- As a prelude to setting and documenting rsconnect-python APIs, various functions in `actions` have been moved to `bundle`, or replaced with RSConnectExecutor. The moved functions now include a deprecation warning, and will be fully deprecated in a future release.

## [1.8.1] - 2022-05-31

### Changed

Corrected changelog heading.

## [1.8.0] - 2022-05-31

### Added

- You can now set environment variables for the deployed content with the `-E` option.
  These will be passed to RStudio Connect during the deployment process,
  so they are available in your code whenever it runs within RStudio Connect.
  Requires RStudio Connect version 1.8.6 or later.

- You can now deploy Quarto projects. This requires RStudio Connect release
  2021.08.0 or later. Use `rsconnect deploy quarto` to deploy, or `rsconnect
  write-manifest quarto` to create a manifest file.

- An `image` command line option has been added to the `write-manifest` and
  `deploy` commands to specify the target image to be used on the RStudio Connect
  server during content execution. This is only supported for the `api`, `bokeh`, `dash`,
  `fastapi`, `notebook`, `quarto` and `streamlit` sub-commands. It is only
  applicable if the RStudio Connect server is configured to use off-host execution.

- You can now deploy static content such as html and its associated assets with
  `rsconnect deploy html`.

## [1.7.1] - 2022-02-15

### Added

- Publish supported python versions announcement.

## [1.7.0] - 2022-02-11

### Added

- Adds `rsconnect content` subcommands for interacting with RStudio Connect's `/v1/content`
  REST API. This allows users to search, download, and (re)build content. Users should
  note that the `rsconnect content build` subcommand requires RStudio Connect release 2021.11.1
  or later.

### Changed

- Support for Python 2.7 has been removed in this release.

## [1.6.0] - 2021-08-30

### Added

- You can now deploy FastAPI applications. This requires RStudio Connect release 2021.08.0
  or later. Use `rsconnect deploy fastapi` to deploy, or `rsconnect write-manifest fastapi`
  to create a manifest file.
- In addition to FastAPI, you can also deploy Quart, Sanic, and Falcon ASGI applications.

### Changed

- rsconnect-python will now issue a warning during deployment if there isn't a requirements.txt
  file in the deployment directory. Using a requirements file ensures consistency in the
  environment that will be created by the RStudio Connect server during deployment. This helps avoid
  unnecessary package installations and issues that can occur if rsconnect-python falls back
  to inferring packages from the local Python environment.

## [1.5.4] - 2021-07-29

### Added

- If an entrypoint is not specified with `--entrypoint`, rsconnect-python will attempt
  to choose an entrypoint file. It looks for common names (`app.py`, `application.py`,
  `main.py`, `api.py`). If there is a single python source file in the directory,
  that will be used as the entrypoint.
  rsconnect-python does not inspect the file contents to identify the object name, which must be
  one of the default names that Connect expects (`app`, `application`, `create_app`, or `make_app`).

- Ability to hide code cells when rendering Jupyter notebooks.

After setting up Connect (>=1.9.0) and rsconnect-python, the user can render a Jupyter notebook without its corresponding code cells by passing the ' hide-all-input' flag through the rsconnect cli:

```
rsconnect deploy notebook \
    --server https://connect.example.org:3939 \
    --api-key my-api-key \
    --hide-all-input \
    mynotebook.ipynb
```

To selectively hide the input of cells, the user can add a tag call 'hide_input' to the cell, then pass the ' hide-tagged-input' flag through the rsconnect cli:

```
rsconnect deploy notebook \
    --server https://connect.example.org:3939 \
    --api-key my-api-key \
    --hide-tagged-input \
    mynotebook.ipynb
```

## [1.5.3] - 2021-05-06

### Added
- Support for generating md5 file upload checksums, even if Python's `hashlib`
  was configured for FIPS mode. The fallback uses the `usedforsecurity` option which is
  available in Python 3.9 and later.


## [1.5.2] - 2021-04-02

### Added
- support for HTTPS_PROXY

### Changed
- Environments are now introspected with `pip list --format=freeze` instead of `pip freeze`,
  since the latter injects nonexistent paths into the requirements file when run in a conda environment.
  This issue started occurring when pip 20.1 added support for PEP 610 metadata.
- Conda environments contain Conda-only versions of setuptools, which are now filtered out from requirements.txt for non-Conda environments.

## [1.5.1] - 2020-11-02

### Fixed
- Python 2 encoding error when using rsconnect-jupyter to publish a notebook containing binary data.
- Preserve more details when raising exceptions.

## [1.5.0] - 2020-07-10

### Added
- support for deploying Streamlit and Bokeh applications
- improved handling of HTTP timeouts
- CI verification on macos with python3.8
- trigger [rsconnect-jupyter](https://github.com/rstudio/rsconnect-jupyter) workflow on
  successful pushes to main branch

### Changed
- default exclusion list to include common virtual environment directory names (`env`,
  `venv`, `.env`, and `.venv`)
- environment internally represented as data class instead of dict
- replace all internal "compatibility mode" references with "conda mode"
- CI moved to GitHub Actions

### Removed
- generation and publishing of `sdist` artifact

### Fixed
- explicitly set the `--to-html` option to `nbconvert` when publishing a static notebook,
  as required by the latest version of `nbconvert`


## [1.4.5] - 2020-04-10

### Changed
- provide clearer feedback when errors happen while building bundles from a manifest
- pin required versions of the `click` and `six` libraries that we use
- help text touch up

### Fixed
- output alignment under Python 2


## [1.4.4] - 2020-04-02

### Changed
- converted a traceback to a more appropriate message
- updated `CookieJar` class to support marshalling/un-marshalling
  to/from a dictionary

### Fixed
- an issue with cookie jar continuity across connections


## [1.4.3] - 2020-04-01

### Changed
- being more distinguishing between a server that's not running Connect and a credentials
  problem


## [1.4.2] - 2020-03-27

### Added
- more helpful feedback when a "requested object does not exist" error is returned by
  Connect

### Changed
- be more distinguishing between a server that's not running Connect and a credentials
  problem

### Fixed
- an issue where cookie header size could grow inappropriately (#107)
- corrected the instructions to enable auto-completion


## [1.4.1] - 2020-03-26

### Fixed
- sticky sessions so we will track deploys correctly when RStudio Connect is in an
  HA/clustered environment


## [1.4.0] - 2020-03-16

### Added
- functions in `actions` that provide the same functionality as the CLI

### Changed
- command line handling of options is more consistent across all commands
- `test` command replaced with a more broadly functional `details` command
- errors handled much more consistently and are more informative
- CLI output is more clean
- overall code has been refactored and improved for clarity, testability and stability
- all CLI help has been improved for consistency, correctness and completeness
- many documentation improvements in content and appearance


## [1.3.0] - 2020-01-07

### Added
- first release


[Unreleased]: https://github.com/posit-dev/rsconnect-python/compare/1.33.2...HEAD
[1.33.2]: https://github.com/posit-dev/rsconnect-python/compare/1.33.1...1.33.2
[1.33.1]: https://github.com/posit-dev/rsconnect-python/compare/1.33.0...1.33.1
[1.33.0]: https://github.com/posit-dev/rsconnect-python/compare/1.32.0...1.33.0
[1.32.0]: https://github.com/posit-dev/rsconnect-python/compare/1.31.1...1.32.0
[1.31.1]: https://github.com/posit-dev/rsconnect-python/compare/1.31.0...1.31.1
[1.31.0]: https://github.com/posit-dev/rsconnect-python/compare/1.30.0...1.31.0
[1.30.0]: https://github.com/posit-dev/rsconnect-python/compare/1.29.0...1.30.0
[1.29.0]: https://github.com/posit-dev/rsconnect-python/compare/1.28.2...1.29.0
[1.28.2]: https://github.com/posit-dev/rsconnect-python/compare/1.28.1...1.28.2
[1.28.1]: https://github.com/posit-dev/rsconnect-python/compare/1.28.0...1.28.1
[1.28.0]: https://github.com/posit-dev/rsconnect-python/compare/1.27.1...1.28.0
[1.27.1]: https://github.com/posit-dev/rsconnect-python/compare/1.27.0...1.27.1
[1.27.0]: https://github.com/posit-dev/rsconnect-python/compare/1.26.0...1.27.0
[1.26.0]: https://github.com/posit-dev/rsconnect-python/compare/1.25.2...1.26.0
[1.25.2]: https://github.com/posit-dev/rsconnect-python/compare/1.25.1...1.25.2
[1.25.1]: https://github.com/posit-dev/rsconnect-python/compare/1.25.0...1.25.1
[1.25.0]: https://github.com/posit-dev/rsconnect-python/compare/1.24.0...1.25.0
[1.24.0]: https://github.com/posit-dev/rsconnect-python/compare/1.23.0...1.24.0
[1.23.0]: https://github.com/posit-dev/rsconnect-python/compare/1.22.0...1.23.0
[1.22.0]: https://github.com/posit-dev/rsconnect-python/compare/1.21.0...1.22.0
[1.21.0]: https://github.com/posit-dev/rsconnect-python/compare/1.20.0...1.21.0
[1.20.0]: https://github.com/posit-dev/rsconnect-python/compare/1.19.1...1.20.0
[1.19.1]: https://github.com/posit-dev/rsconnect-python/compare/1.19.0...1.19.1
[1.19.0]: https://github.com/posit-dev/rsconnect-python/compare/1.18.0...1.19.0
[1.18.0]: https://github.com/posit-dev/rsconnect-python/compare/1.17.1...1.18.0
[1.17.1]: https://github.com/posit-dev/rsconnect-python/compare/1.17.0...1.17.1
[1.17.0]: https://github.com/posit-dev/rsconnect-python/compare/1.16.0...1.17.0
[1.16.0]: https://github.com/posit-dev/rsconnect-python/compare/1.15.0...1.16.0
[1.15.0]: https://github.com/posit-dev/rsconnect-python/compare/1.14.1...1.15.0
[1.14.1]: https://github.com/posit-dev/rsconnect-python/compare/1.14.0...1.14.1
[1.14.0]: https://github.com/posit-dev/rsconnect-python/compare/1.13.0...1.14.0
[1.13.0]: https://github.com/posit-dev/rsconnect-python/compare/1.12.1...1.13.0
[1.12.1]: https://github.com/posit-dev/rsconnect-python/compare/1.12.0...1.12.1
[1.12.0]: https://github.com/posit-dev/rsconnect-python/compare/1.11.0...1.12.0
[1.11.0]: https://github.com/posit-dev/rsconnect-python/compare/1.10.0...1.11.0
[1.10.0]: https://github.com/posit-dev/rsconnect-python/compare/1.9.0...1.10.0
[1.9.0]: https://github.com/posit-dev/rsconnect-python/compare/1.8.1...1.9.0
[1.8.1]: https://github.com/posit-dev/rsconnect-python/compare/1.8.0...1.8.1
[1.8.0]: https://github.com/posit-dev/rsconnect-python/compare/1.7.1...1.8.0
[1.7.1]: https://github.com/posit-dev/rsconnect-python/compare/1.7.0...1.7.1
[1.7.0]: https://github.com/posit-dev/rsconnect-python/compare/1.6.0...1.7.0
[1.6.0]: https://github.com/posit-dev/rsconnect-python/compare/1.5.4...1.6.0
[1.5.4]: https://github.com/posit-dev/rsconnect-python/compare/1.5.3...1.5.4
[1.5.3]: https://github.com/posit-dev/rsconnect-python/compare/1.5.2...1.5.3
[1.5.2]: https://github.com/posit-dev/rsconnect-python/compare/1.5.1...1.5.2
[1.5.1]: https://github.com/posit-dev/rsconnect-python/compare/1.5.0...1.5.1
[1.5.0]: https://github.com/posit-dev/rsconnect-python/compare/1.4.5...1.5.0
[1.4.5]: https://github.com/posit-dev/rsconnect-python/compare/1.4.4...1.4.5
[1.4.4]: https://github.com/posit-dev/rsconnect-python/compare/1.4.3...1.4.4
[1.4.3]: https://github.com/posit-dev/rsconnect-python/compare/1.4.2...1.4.3
[1.4.2]: https://github.com/posit-dev/rsconnect-python/compare/1.4.1...1.4.2
[1.4.1]: https://github.com/posit-dev/rsconnect-python/compare/1.4.0...1.4.1
[1.4.0]: https://github.com/posit-dev/rsconnect-python/compare/1.3.0...1.4.0
[1.3.0]: https://github.com/posit-dev/rsconnect-python/releases/tag/1.3.0

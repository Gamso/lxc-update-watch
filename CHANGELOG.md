# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org).

## [Unreleased]

## [0.8.1] - 2027-01-02

### Changed
- The README is shorter: the details are now in separate pages under `docs/`, with new screenshots.
- After an update, only the containers concerned are checked again instead of all of them: the page is up to date
  sooner. Both the collector and the service must be redeployed, otherwise everything is still checked.
- A check starts two fewer commands in each container (the system, the disk usage and the presence of an `update` command
  are read at once).

### Fixed
- A package repository that cannot be reached is no longer taken for "nothing to update": the container is shown as
  *Unknown*, and its system update fails with the cause instead of ending well without installing anything.
- A command that exceeds its time limit is stopped with everything it started. Before, a process left behind could block
  the job, and with it every later check and update, until the host was restarted. An application update that makes its
  own backup gets 2 h 30 instead of one hour.
- The page no longer freezes for up to 30 seconds when a browser opens a connection in advance without using it: the
  service runs with 16 threads.
- New versions of Docker images with more than 10,000 tags are found (Immich for example). Checking such an
  image takes longer: about 12 seconds for Immich and its 36,000 tags.
- A Docker image known locally under several digests is no longer shown as having an update that never goes away.
- A connection cut while talking to GitHub or a registry no longer makes the check of a container fail: the copy in
  the cache is used. A cached script can no longer be read, or run, while it is only half written.
- When the console of a job goes over 1 MB, the end of each container is still shown: a container that succeeded no
  longer looks failed, and a long job is no longer taken for a dead one.
- When Proxmox does not give the list of containers, the page keeps its last report instead of becoming empty.
- A container where Docker does not answer says so, instead of looking like a container without Docker.
- *Upgrade the host* shows why a repository failed: the message of apt was lost. A repository that cannot be reached is
  reported too.
- The console no longer shows lines twice when the network is slow.

## [0.8.0] - 2026-12-26

### Added
- *Remove unused packages (autoremove)* option (Options menu, off by default): runs
  `apt-get autoremove` in Debian and Ubuntu containers after a successful *Update system*. The console lists the
  packages and their versions first; a failed removal is reported without making the update a failure.
- A failed update says why: a full disk, a locked package manager, an interrupted installation, a conflict between
  packages, unmet dependencies, a DNS failure, a refused repository signature or the package dpkg stopped on, instead
  of the generic last line (`Sub-process /usr/bin/dpkg returned an error code (1)`). The cause is repeated at the end
  of the console output and translated on the page.
- Disk usage of every running container (its root file system), highlighted from 85 % and in red from 90 %, with a
  notice for each container concerned. The page asks for a confirmation before updating a container with less than
  512 MB free.
- `notify_url` collector option (with `notify_format` and `notify_token`): a message listing the failed updates is sent
  to ntfy, Gotify, a Home Assistant webhook… when a job ends with failures.
- *Proxmox snapshot* option (Options menu, off by default): faster than a
  `vzdump` backup. The last two snapshots taken this way are kept; if the snapshot fails, the container is not updated.
- Choice of the containers to update: a box on each row (all ticked by default, with *Select all*), and an *Update*
  button to update one container alone. `POST /api/actions` accepts the list as `ctids`.
- Search by name or number, and counters that filter the list (to update, system, applications, disk almost full).
- *History* tab: the last 20 jobs with their results.
- A container whose update failed shows the date and the cause on its row until that update succeeds.
- Each notice at the top of the page can be hidden until it changes (for example a disk going from 90 % to 91 %).

### Changed
- The types of update (system, applications, Docker stacks) are three boxes instead of a drop-down menu, and the
  browser remembers them. The button says how many containers it will update.
- More compact list: one line per container, with the disk usage as a thin bar.
- The counters give a number of containers. *Untracked* gives way to *Disk almost full*.
- Options menu: shorter labels, grouped into *Before each update* and *After a successful update*.
- The console tabs show the state of each container with a sign (✓, ✗, ●, …) and in words for screen readers, not only
  with a color.
- *Update system* empties the apt package cache (`apt-get clean`) of Debian and Ubuntu containers after a successful
  upgrade: the downloaded packages used to pile up and could fill a small disk. No installed
  package is touched, and a failed clean does not make the update a failure.

## [0.7.0] - 2026-11-29

### Added
- *Update applications* now updates community-scripts add-ons (FileBrowser Quantum, code-server, cronmaster…), which
  have no `update` command in their container: the collector runs the add-on's script inside the container and
  answers its questions itself (*Uninstall?* no, *Update?* yes; any other question gets no answer and the script
  stops). The installed version is read again afterwards, so an update the script skipped is reported as a failure.
  The script comes from the same `scripts_ref`; `addon_sha256` pins one, and is required while `update_apps_sha256`
  is set.

## [0.6.1] - 2026-11-14

### Added
- *Update Docker stacks* installs a version published under a new tag (`1.2.1 → 1.2.2`): it writes the newest tag of
  the same major version in the compose files (a `.lxc-update-watch.bak` copy is kept, and put back if the pull or the
  restart fails), then pulls and recreates the stack. A new major version is still left to the user, and containers of
  a helper script are not touched.

## [0.6.0] - 2026-11-14

### Added
- A Docker image with a versioned tag is compared with the registry's tags of the same shape: a new version published
  under a new tag (`ghcr.io/o/app:1.2.1` → `1.2.2`) is now reported. Containers of a helper script are left out, since
  their `update` command decides which version runs.
- The application column lists every Docker image with its name and version (the `org.opencontainers.image.version`
  label for a tag such as `latest`), instead of a count.

## [0.5.0] - 2026-11-14

### Added
- `server_ca_file` collector option: the PEM certificate (or private CA) of an `https` `server_url`, so the token and
  the reports can be encrypted with a self-signed certificate. The daily check prints a note while `server_url` is not
  `https`; the README explains how to serve the page over HTTPS.
- `scripts_ref` and `update_apps_sha256` collector options: pin the official `update-apps.sh` to a branch, tag or
  commit, and refuse any other content. The console of every application update shows the version and SHA-256 of the
  script it runs.
- "GitHub rate limit reached (set github_token)" instead of "version unavailable" when the GitHub API quota is spent.
- "Check failed" badge for a container the collector could not check at all.
- *Check now* before the first report, and the page reloads itself when the report arrives.
- CI runs ruff and checks the JavaScript syntax; Dependabot proposes the dependency updates.

### Changed
- The host upgrade runs `apt-get update` first (a failing repository is reported but does not stop it), then checks
  again for a new kernel.
- The time limits of the system upgrade, the Docker stacks, the image cleanup and the checks are enforced inside the
  containers (`timeout`), not only by killing `pct exec` on the host.
- A job is considered stuck after 3 hours without any activity (console output), no longer 3 hours after it was
  requested.
- The latest GitHub releases are cached on disk for 15 minutes, like the helper scripts' releases.
- The time of the last check is shown in the browser's time zone.
- The service dependencies are pinned to exact versions (Flask 3.1.3, gunicorn 27.0.1, Authlib 1.9.5,
  requests 2.34.2).
- The report goes through the same code as every other request to the service, with the collector version header.

### Fixed
- A container whose package lists could not be refreshed (mirror down, timeout) was shown as up to date; it is now
  "unknown".
- A job whose result was lost (network error, collector killed) blocked new actions for 3 hours: the result is retried
  for about two minutes, and the next poll of the collector closes an abandoned job as "interrupted".
- An error in one container stopped the whole check (no report sent) or lost the results of a whole job; it now only
  marks that container as failed.
- Version comparison: `1.2` and `1.2.0` are the same version, and `2.0.0` is newer than `2.0.0-rc1`. An installed
  version newer than the one a helper script would install is no longer shown as an update.
- A Docker container whose tag was pulled again but not recreated was reported as "registry unreachable" instead of
  "update available".
- Console output that could not be sent to the service grew without limit in the collector.
- Simultaneous requests could overwrite each other's changes to the state files (with more than one gunicorn worker
  or thread); they are now serialized.

### Security
- The page can no longer be shown in another site's frame (clickjacking): `X-Frame-Options`, `frame-ancestors`,
  `nosniff` and `Referrer-Policy` headers.
- `/api/refresh` requires a JSON body, like the other actions, so a form on another site cannot start a check.
- Names read from the downloaded helper scripts, `version_file` and `apt_package` are quoted in the shell commands run
  in the containers.

## [0.4.0] - 2026-11-03

### Added
- Updates of the Proxmox host itself: the packages `apt-get dist-upgrade` would install (what the node's *Updates*
  panel lists), grouped by origin (Proxmox, Debian), with a note when a new kernel needs a reboot.
- *Upgrade the host* button: `apt-get dist-upgrade` on the node, non-interactive, with the output in the console.
  Refused when a new kernel is included; `allow_host_upgrade: false` in the collector config removes the button.
  Afterwards only the host's list is read again, not every container.

### Added
- *Clear* button on the card of the last job (once it is over): it removes the results and the console output from
  the page. When more than three containers succeeded, their lines are folded into one ("22 succeeded"); the
  failures always stay visible.

### Changed
- Two backup options instead of one, in the Options menu: back up before updating applications and Docker stacks (on
  by default, as before) and back up before upgrading system packages (off by default). A combined update backs the
  container up right before its first step that has its option ticked. The API takes `backup_apps` and
  `backup_system` (`backup` still means `backup_apps`).

### Removed
- The *Refresh PVE scripts* button, its `update_pve_scripts` action and everything that supported it: the
  `pve_scripts_local` setting, `lxc_collect.py --probe-pve-scripts` and `deploy.ps1 -Action probe-pve` (the menu of
  `deploy.ps1` is renumbered). It only refreshed the scripts of PVE Scripts Local, which the application updates of
  this project never use: they read the helper scripts straight from GitHub.

## [0.3.1] - 2026-11-01

### Fixed
- The *collector and service versions differ* banner no longer lingers after a redeploy until the next check: the
  collector announces its version in every request (every minute) and the page uses it instead of the one written in
  the last report.

## [0.3.0] - 2026-11-01

### Added
- Optional sign-in with OpenID Connect (Authelia, Keycloak, Authentik...), turned on by `OIDC_ISSUER` in the
  web service environment: authorization code flow with PKCE, optional allow-lists of groups or users, a *Sign out*
  button in the Options menu. The collector keeps its token and nothing changes when the variable is not set.
- *Update Docker stacks* button: runs `docker compose pull` then `docker compose up -d` for the Compose stacks of the
  containers that have an image to update (found through the labels Compose puts on its containers), with an optional
  backup first and an option, on by default, to remove the old images afterwards (`docker image prune -f` only, and
  only when every stack succeeded). Containers not started by Compose are listed as to update by hand.
- Several updates in one go: tick any of system, applications and Docker stacks. They run as one job, in that order
  for each container (containers in parallel); a container is backed up once and stops at its first failed step.
- Options: *Back up before updating applications and Docker stacks* and *Remove old Docker images* (on by default).

### Changed
- The page's CSS and JavaScript moved out of `index.html` into `server/static/style.css` and `server/static/app.js`
  (loaded with the version in the URL, so a new release is never served from an old cache). The page hands its data
  to the script through one small `window.LXCW` object.
- No update asks for a confirmation any more: the button starts the job right away (the choices of the Options menu
  still apply).
- The three update buttons (system, applications, Docker stacks) are replaced by a menu with check boxes and a *Run*
  button; an entry with nothing to update is greyed out.

## [0.2.0] - 2026-10-31

### Added
- Options menu (gear icon): language selector and the *Back up before updating applications* choice, which is
  remembered by the browser.
- Console per container: one tab per container with its state (waiting, running, ok, failed), a color per
  container on the `[CT n]` prefixes in the *All* view, and the ASCII-art banners of the official scripts filtered
  out. The console stays open on the same tab when the page reloads at the end of a job.
- Live check: when a check runs, the collector reports each step of each container (system packages, application
  version, Docker images) and the page animates every row as results arrive, with a progress bar. The final report
  reloads the page with the sorted result.

### Changed
- The *Refresh PVE scripts* button moved under *Check now*, at the right of the page.
- The minimum supported Python version is 3.13 (the version Proxmox VE 9 ships), and the automated tests run on it.

### Fixed
- Refreshing the PVE scripts no longer triggers a full check of the containers afterwards; only system and
  application updates are followed by a check.
- The collector's one-minute poll no longer fails when the service drops the connection.

### Removed
- The administration password: the action buttons no longer ask for anything. `LXC_WATCH_ADMIN_PASSWORD` is ignored
  and `deploy.ps1 -Action password` is gone. Protect the page with the network or a reverse proxy instead (see the
  security notes in the README).

## [0.1.0] - 2026-10-31

First public release.

### Added
- Web page listing the LXC containers with system updates (apt, apk), application updates and Docker image updates.
- Collector for the Proxmox host (Python, standard library only) with a daily systemd timer and a one-minute
  polling timer for requests made from the page.
- Automatic detection of applications for containers created by community-scripts helper scripts and add-ons,
  following each script's own `check_for_gh_release` rule (pinned versions and tag prefixes included).
- Manual application entries: GitHub releases, apt packages, version files and commands.
- Docker image comparison against the registry digest (Docker Hub, ghcr.io, quay.io, private registries).
- Action buttons protected by an administration password: parallel system update, application update with the
  official *PVE LXC Apps Update* script and optional `vzdump` backup, refresh of the *PVE Scripts Local* scripts.
- Live console on the page, with colors, streamed from the collector.
- English and French interface, selectable on the page.
- `deploy.ps1`: guided installation, update of changed files, dry run, status and logs from Windows, with a single
  password prompt and no key installed on Proxmox.
- Project versioning (`VERSION`, changelog, versions shown in the page footer, in the report and by `deploy.ps1`)
  and an automated test suite.

[Unreleased]: https://github.com/Gamso/lxc-update-watch/compare/v0.8.1...HEAD
[0.8.1]: https://github.com/Gamso/lxc-update-watch/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/Gamso/lxc-update-watch/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/Gamso/lxc-update-watch/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/Gamso/lxc-update-watch/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/Gamso/lxc-update-watch/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/Gamso/lxc-update-watch/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/Gamso/lxc-update-watch/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/Gamso/lxc-update-watch/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/Gamso/lxc-update-watch/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Gamso/lxc-update-watch/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Gamso/lxc-update-watch/releases/tag/v0.1.0

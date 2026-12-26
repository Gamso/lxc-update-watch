# lxc-update-watch

A small web page that shows which of your Proxmox LXC containers have **system updates** (apt / apk), **application
updates** (community-scripts helper scripts, add-ons, GitHub releases, apt packages) and **Docker image updates**,
and applies them from the page, with a live console and an optional backup or snapshot first.

<picture>
  <source media="(prefers-color-scheme: light)" srcset="docs/images/containers-light.png">
  <img src="docs/images/containers-dark.png" alt="The page: updates to choose, disk notices, counters, and the list of containers">
</picture>

## Features

- **No configuration** for the containers created by the
  [community-scripts](https://github.com/community-scripts/ProxmoxVE) helper scripts: the collector reads the scripts
  and applies the same rule they do.
- **Docker images** from Docker Hub, ghcr.io, quay.io and private registries, including new versions published under a
  new tag.
- **Updates from the page:** every container, some of them or a single one, for the system, the applications and the
  Docker Compose stacks. The Proxmox host can be upgraded too.
- **Safety nets:** `vzdump` backup, Proxmox snapshot, warning when a disk is almost full, confirmation when there is
  little space left for an update.
- **Follow-up:** live console, cause of each failure, history, optional notification (ntfy, Gotify, Home Assistant…).
- **Pull-based:** the Proxmox host never accepts incoming connections.
- In English and French, with an optional OpenID Connect login.

## Quick start

You need Proxmox VE 9, an empty Debian 13 container for the web service, and a Windows machine to deploy from:

```powershell
.\deploy.ps1 -Action full
```

The script asks for the Proxmox host and the container, then installs everything. The page is on `http://<lxc-ip>:8080`.
To install without Windows, see [Installation](docs/installation.md#by-hand).

> [!WARNING]
> By default the page has no login: anyone who can open it can start the updates, which run as root. Keep it on your
> local network or read [Security](docs/security.md) first.

## How it works

```
 Proxmox host                                   LXC "web service"
 ┌──────────────────────────┐   report (HTTP)   ┌──────────────────────────┐
 │ collector (Python, root) │ ────────────────► │ Flask page + job queue   │
 │  - pct exec in each CT   │ ◄──────────────── │  - shows the report      │
 │  - systemd timers        │  polls every min  │  - stores action requests│
 └──────────────────────────┘                   └──────────────────────────┘
```

- `collector/lxc_collect.py` runs **on the Proxmox host** (it needs `pct exec`), once a day and whenever the page asks
  for a check or an action. Standard library only.
- `server/` is a Flask service running in **its own LXC**. It never talks to the host: the collector polls it every
  minute for requests, runs them and streams the output back.
- `deploy.ps1` installs and updates both from a Windows machine (see [Installation](docs/installation.md)).

## Documentation

| Page | Content |
| --- | --- |
| [Installation](docs/installation.md) | Requirements, `deploy.ps1`, installation by hand, redeploying a new version |
| [Configuration](docs/configuration.md) | Settings of the collector and the service, detection of the applications, notifications |
| [Using the page](docs/usage.md) | Choosing the updates, options, filters, notices, history |
| [What each update does](docs/updates.md) | Commands that are run, backups, snapshots, limits |
| [Security](docs/security.md) | Who can do what, HTTPS, OpenID Connect login |
| [Development](docs/development.md) | Tests, translations, versions and releases |

The changes of each version are in the [changelog](CHANGELOG.md).

# Configuration

[← Documentation](../README.md#documentation)

## Collector

The collector reads `/etc/lxc-update-watch.json` (override with `LXC_WATCH_CONFIG`).

| Key | Meaning |
| --- | --- |
| `server_url`, `token` | Address of the web service and its `LXC_WATCH_TOKEN` (required). |
| `github_token` | Optional. Raises the GitHub API rate limit (60 requests/hour without it). |
| `auto_apps` | `true` by default. `false` disables the automatic helper-script detection. |
| `apps` | Manual entries, keyed by CTID. They take precedence over the automatic detection (see [Manual entries](#manual-entries-apps)). |
| `backup_storage` | Proxmox storage for the *Backup* options (`pvesm status --content backup` lists them). Without it the option is unavailable. |
| `upgrade_workers` | Containers upgraded in parallel by the system update button (default 4). |
| `app_update_workers` | Containers updated in parallel by the application update button (default 2). |
| `docker_update_workers` | Containers whose Docker stacks are updated in parallel by the Docker update button (default 2). |
| `allow_host_upgrade` | `true` by default; set it to `false` to remove the *Upgrade the host* button (the host's updates are still listed). |
| `registry_auth` | Credentials for private registries: `{"ghcr.io": {"username": "...", "token": "..."}}`. |
| `scripts_ref` | Branch, tag or commit of community-scripts the official `update-apps.sh` is downloaded from (default `main`). A commit pins the script the application update runs as root. |
| `update_apps_sha256` | Optional. SHA-256 the downloaded `update-apps.sh` must have; any other content is refused. The console of every application update shows the hash it ran. |
| `addon_sha256` | Optional. `{"<add-on>": "<sha256>"}`: SHA-256 the script of an add-on (`tools/addon/<add-on>.sh`) must have. While `update_apps_sha256` is set, an add-on without an entry here is not updated. |
| `notify_url` | Optional. Address that receives a message when a job ends with failed updates, for example `https://ntfy.sh/<your-topic>`. Nothing is sent when everything succeeds. |
| `notify_format` | `text` by default: the message as plain text and a `Title` header (ntfy). `json` sends `{"title": "...", "message": "..."}` (Gotify, a Home Assistant webhook). |
| `notify_token` | Optional. Sent to `notify_url` as `Authorization: Bearer <token>`. |
| `server_ca_file` | Optional. PEM file of the certificate (or private CA) of an `https` `server_url` that is not signed by a public CA. |

## Web service

Environment variables, in `/etc/lxc-update-watch.env`:

| Variable | Meaning |
| --- | --- |
| `LXC_WATCH_TOKEN` | Shared secret used by the collector (required). |
| `LXC_WATCH_DATA` | State directory (`/var/lib/lxc-update-watch` with the provided unit). |

The variables of the optional login are in [Security](security.md#optional-login-with-openid-connect).

## Automatic detection of applications

For every running container the collector:

1. finds the helper script from the container's host name (`filebrowserquantum` matches `filebrowser-quantum`),
   among `ct/` scripts and `tools/addon/` add-ons;
2. reads its `check_for_gh_release` calls: tracked component, GitHub repository, pinned version, tag prefix;
3. checks that the version file `/root/.<component>` exists in the container (otherwise the container is ignored);
4. applies the script's own rule: an update exists when the installed version differs from the pinned version or,
   if nothing is pinned, from the latest stable release.

So the page shows what the script itself would offer, and follows changes (a newly pinned version, a new component).
Scripts and the index are cached for 24 hours in `/var/cache/lxc-update-watch`.

## Manual entries (`apps`)

Only needed for what the automatic detection does not cover.

```json
"apps": {
  "103": {"name": "cloudflared", "apt_package": "cloudflared"},
  "106": {"name": "Technitium DNS", "repo": "TechnitiumSoftware/DnsServer",
          "version_file": "/root/.technitium", "update_cmd": "update"}
}
```

| Key | Meaning |
| --- | --- |
| `name` | Displayed name. |
| `apt_package` | Application installed with apt: an update exists when this package is in the pending upgrades. |
| `repo` | GitHub repository whose latest release is compared. |
| `version_file` or `version_cmd` | File, or command run inside the container, giving the installed version. |
| `version_regex` | Optional; group 1 is the version when the format is unusual. |
| `version_prefix` | Optional; only compare with releases whose version starts with this prefix (`"1."` stays on the 1.x branch). |
| `pve_script` / `pve_repo` | Optional; read the version a helper script pins instead of using the latest release. |
| `update_cmd` | Optional; command shown on the page to update the application. |

## Docker images

The images of the running containers are compared with their registry in two ways:

- the digest of the tag in use, which tells that `latest` or `16-alpine` points to a newer image;
- for a versioned tag (`1.2.1`, `v2.0`, `16-alpine`), the registry's tags of the same shape, which tell that a new
  version was published under a new tag (`1.2.2`). Containers of a helper script are left out: their `update` command
  decides which version runs.

Every image is listed with its name and version. Private registries need `registry_auth`.

## Notifications

With `notify_url`, a job that ends with failures sends the list of the containers concerned and the reasons. Nothing is
sent when everything succeeds, nor when a job is interrupted before its end (host rebooted, collector killed).

On a public service such as ntfy.sh, anyone who knows the topic can read the messages.

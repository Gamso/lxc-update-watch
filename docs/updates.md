# What each update does

[← Documentation](../README.md#documentation)

## System

Runs `apt-get upgrade` (never `dist-upgrade`) or `apk upgrade` in the containers with pending packages, in parallel.
Services may restart, Docker included. If a package repository cannot be reached, the update fails without installing
anything.

After a successful `apt-get upgrade` the downloaded packages are deleted from the cache (`apt-get clean`).

With *Remove unused packages (autoremove)*, the collector then runs `apt-get autoremove` in the Debian and Ubuntu
containers it has just upgraded, and lists the packages and their versions in the console. apt only knows what other
packages need: a library used by an application installed without apt (in `/opt`, a Python environment…) can be removed.
Install it again with `apt-get install <package>` if something stops working.

## Applications

Runs the official `tools/pve/update-apps.sh` unattended, one instance per container, for the containers created by a
helper script, or running an add-on, whose application has an update. Containers that need a reboot are listed in the
console.

Add-ons (`tools/addon/`) have no `update` command. For them the collector downloads the add-on's script and runs it
inside the container, answering *Uninstall?* no and *Update?* yes (or `1` in an *Update (1), Uninstall (2)* menu). Any
other question gets no answer, so the script stops instead of guessing. The version is read again afterwards: an update
the script skipped is a failure.

`scripts_ref`, `update_apps_sha256` and `addon_sha256` pin the scripts that run as root (see
[Configuration](configuration.md#collector)).

## Docker stacks

For the containers that have a Docker image with a newer version. Inside each container the collector finds the Docker
Compose stacks of the running containers (Compose records the project directory and files in labels on every container
it creates), then runs `docker compose pull` and `docker compose up -d` for each one. Only the services whose image
changed are recreated, and volumes are never touched. If a stack fails, nothing is removed.

Containers started another way (`docker run`) cannot be recreated safely and are listed as "to update by hand".

**New tag of the same major version** (`1.2.1 → 1.2.2`): before pulling, the newest tag is written on the `image:` lines
of the compose files. A copy of each file is kept as `<file>.lxc-update-watch.bak`, and put back if the pull or the
restart fails.

**Only shown, never installed:**

- a new major version (`1.x → 2.0`, `postgres:16 → 17`): change the tag by hand;
- an image whose tag comes from a variable (`${TAG}`);
- every image of a helper script's container, whose `update` command decides the version.

Beware of mobile tags such as `latest` on databases: a new major version can need a migration.

With *Remove old Docker images*, the collector runs `docker image prune -f` once every stack succeeded. It only removes
images that no longer have a name and are used by no container (never `-a`, never volumes).

## Proxmox host

The *Proxmox host* section lists the packages `apt-get dist-upgrade` would install on the node (the *Updates* panel of
the Proxmox interface), by origin. The daily check reads the package lists Proxmox refreshes itself every day.

**Upgrade the host** runs `apt-get update` (a failing repository is reported in the console but does not stop it), then
`apt-get dist-upgrade`, non-interactive and keeping your configuration files (`--force-confold`).

- It is refused when the list contains a Proxmox or PVE kernel, because the node must then be rebooted and that is
  better watched from the Proxmox interface. This is checked again right before the upgrade.
- Running guests are not stopped, but the Proxmox services (the web interface included) can restart during the upgrade,
  so the page of Proxmox may blink.
- Once it is done, only the host's list is read again (the containers are not checked again).
- `allow_host_upgrade` set to `false` in the collector's configuration removes the button.

## Several updates at once

The ticked updates form one job. The containers run in parallel (as many as the smallest of the workers settings of the
ticked updates), but each container goes through the steps one after the other, always in this order: system,
applications, Docker stacks.

A container stops at its first failed step (the rest is shown as not run in its console tab); the other containers carry
on.

## Backups

With `backup_storage` in the collector's configuration, two options run a `vzdump` before the update: one for
applications and Docker stacks (on by default), one for the system (off by default).

A container is backed up once, right before its first step that has its backup option ticked. So the system step can run
without a backup, then the applications are backed up.

## Snapshots

With *Proxmox snapshot*, every container gets a snapshot named `lxcw_<date>` right before its first update, in addition
to the backup if that one is ticked too. The last two are kept and the older ones removed; your own snapshots are never
touched. The host upgrade takes none.

If the snapshot fails (storage without snapshots, bind mount…), the container is not updated.

To go back: the container's *Snapshots* panel in Proxmox, or `pct rollback <ctid> <name>`. **Everything written since the
snapshot is lost.**

A snapshot is not a backup: it lives on the same disk, and it takes more and more room in the storage as the container
changes.

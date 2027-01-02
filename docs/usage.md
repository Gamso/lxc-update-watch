# Using the page

[← Documentation](../README.md#documentation)

## Checking for updates

The collector checks every container once a day. **Check now** asks for a check right away: it starts within a minute,
and each row shows its progress while its system packages, application and Docker images are checked.

## Choosing the updates

- The three boxes at the top say **what** to install: system, applications, Docker stacks, each with the number of
  containers concerned. The browser remembers them.
- The box of each row says **where**. Every container is ticked by default: untick those to leave aside, or use
  *Select all*.
- **Update n containers** starts them together. The **Update** button of a row updates that container alone, with the
  types ticked at the top.

There is no password: anyone who can open the page can start an update (see [Security](security.md)).

If a container concerned has less than 512 MB free on its root file system (at the last check), the page lists it and
asks for a confirmation first: an upgrade needs room for the downloads and for the new files next to the old ones.
Other mount points are not checked.

What each type of update runs is described in [What each update does](updates.md).

## Options

The gear icon opens the Options menu. The browser remembers every choice.

| When | Option | Default |
| --- | --- | --- |
| Before each update | [Backup](updates.md#backups), for applications and Docker | On |
| | [Backup](updates.md#backups), for the system | Off |
| | [Proxmox snapshot](updates.md#snapshots) | Off |
| After a successful update | [Remove old Docker images](updates.md#docker-stacks) | On |
| | [Remove unused packages (autoremove)](updates.md#system) | Off |

The backup options need `backup_storage` in the [collector's configuration](configuration.md#collector). The menu also
holds the language.

## Finding a container

The counters are filters: a click shows only their containers, a second click shows them all again. The search box
filters by name or number.

*Select all* only concerns the rows on screen, but **a ticked container that is hidden is still updated**: the button
always gives the total.

The containers without an update (up to date, untracked or stopped) are listed below the others.

## Disk usage

The bar of each row is the usage of the container's root file system: highlighted from 85 %, in red from 90 %. A click
on the row shows the free space.

## Notices

Notices tell that a disk is almost full, that the collector and the service run different versions, or that the last
report is too old. The ✕ hides a notice in every browser until what it says changes: a disk hidden at 90 % is shown
again at 91 %. The row and the counter still show the disk usage.

## Following an update

A click records a request on the service. The host's timer picks it up within a minute, runs it and streams the output
to the console of the page, with one tab per container (waiting, running, done or failed) and a color per container in
the *All* tab.

The results stay on the page once the job is over, with the console. More than three successes are folded into one line;
failures always stay visible. A failure shows its cause when the output tells it (disk full, package manager locked,
conflict between packages, DNS…) with the package concerned, otherwise the last line of the output. *Clear* removes the
results of the last job.

Once the job is over, only its containers are checked again. The date of the last check at the top of the page is the one
of the last full check (every day, or with *Check now*).

A container whose update failed also shows the date and the cause on its row, until the same type of update succeeds or
until a check finds nothing left to install.

## History

<picture>
  <source media="(prefers-color-scheme: light)" srcset="images/history-light.png">
  <img src="images/history-dark.png" alt="The History tab: the last updates with their failures and successes">
</picture>

The *History* tab lists the last 20 jobs, with the containers that failed (and why) and those that succeeded. *With
failures* hides the others. The console output is only kept for the last job, and *Clear* does not touch the history.

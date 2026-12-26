# Installation

[← Documentation](../README.md#documentation)

## Requirements

- Proxmox VE 9 or any host with **Python 3.13 or newer** (Proxmox VE 9 is based on Debian 13, which ships 3.13).
  The collector uses the standard library only.
- An LXC with Python 3.13 or newer for the web service (a Debian 13 container works out of the box; Flask and
  gunicorn are installed in a virtual environment).
- Python 3.13 is the only version the automated tests run against.

## With `deploy.ps1` (Windows, recommended)

Requires the OpenSSH client (`ssh`, `scp`) and PowerShell 5.1+. Create an empty Debian/Ubuntu LXC for the web
service, then:

```powershell
.\deploy.ps1                      # interactive menu
.\deploy.ps1 -Action full         # guided installation, step by step
.\deploy.ps1 -Action update       # redeploy only what differs from your local copy
.\deploy.ps1 -Action dry-run      # collect without sending anything, readable summary
.\deploy.ps1 -Action status       # services, timers, page, versions, deployed files
```

If PowerShell refuses to run the script: `powershell -ExecutionPolicy Bypass -File .\deploy.ps1`.

- The Proxmox password is asked **once** per run, kept in memory only and handed to `ssh`/`scp` through `SSH_ASKPASS`.
  Nothing is written to disk or installed on Proxmox (a permanent SSH key is possible but optional: `-Action ssh-key`).
- On the first run the script asks for the Proxmox host (IP or name) and the CTID of the web service's LXC, then
  remembers them in `deploy.settings.json` (no secret in it, git-ignored). They can also be given with
  `-ProxmoxHost`, `-User` (default `root`) and `-ServiceCtid`, which override the saved values.
- Replaced files are backed up on Proxmox (`.bak-YYYYMMDDHHMMSS`, three kept). Your
  `/etc/lxc-update-watch.json` is never overwritten: only the token (aligned with the service's) and missing keys
  are added, with a backup.
- Other actions: `collector`, `service`, `config`, `run-now`, `logs`.

## By hand

Web service, inside the LXC:

```bash
apt install -y python3-venv openssl
mkdir -p /opt/lxc-update-watch && cd /opt/lxc-update-watch
# copy VERSION, server/ and deploy/ here
python3 -m venv venv && venv/bin/pip install -r server/requirements.txt
echo "LXC_WATCH_TOKEN=$(openssl rand -hex 24)" > /etc/lxc-update-watch.env
cp deploy/lxc-update-watch.service /etc/systemd/system/
systemctl enable --now lxc-update-watch          # page on http://<lxc-ip>:8080
```

Collector, on the Proxmox host:

```bash
mkdir -p /opt/lxc-update-watch/collector
# copy VERSION to /opt/lxc-update-watch/ and lxc_collect.py to the collector/ folder
cp collector/config.example.json /etc/lxc-update-watch.json   # then edit it (server_url, token)
cp deploy/lxc-collect.service deploy/lxc-collect.timer deploy/lxc-collect-poll.service deploy/lxc-collect-poll.timer /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now lxc-collect.timer lxc-collect-poll.timer
python3 /opt/lxc-update-watch/collector/lxc_collect.py --dry-run     # test without sending
```

## Installing a new version

Redeploy the collector and the web service together: `.\deploy.ps1 -Action update` copies only the files that differ.
While the two run different versions, the page shows a notice. The footer of the page gives both versions.

#!/usr/bin/env python3
"""Collect system and application updates of the LXC containers and send them to the web service.

Run as root on the Proxmox host (it uses `pct`). Python 3.13+, standard library only.

  lxc_collect.py              collect, then send the report to the service (server_url of the config)
  lxc_collect.py --dry-run    collect and print the JSON without sending anything
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
import queue
import re
import shlex
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

CONFIG_PATH = os.environ.get("LXC_WATCH_CONFIG", "/etc/lxc-update-watch.json")
CACHE_DIR = os.environ.get("LXC_WATCH_CACHE", "/var/cache/lxc-update-watch")
SCRIPTS_REPO = "community-scripts/ProxmoxVE"
UPDATE_APPS_PATH = "tools/pve/update-apps.sh"
USER_AGENT = "lxc-update-watch"

VERSION_RE = re.compile(r"v?(\d+(?:\.\d+)+[\w.+~-]*)")
APT_INST_RE = re.compile(r"^Inst (\S+)(?: \[([^\]]+)\])? \((\S+)")
APT_PKG_RE = re.compile(r"(\S+) (?:(\S+) )?→ (\S+)")
PRERELEASE_RE = re.compile(r"alpha|beta|rc\d|preview|nightly", re.IGNORECASE)
GH_CALL_RE = re.compile(r'check_for_gh_release\s+((?:"[^"]*"\s*){2,5})')
CHECK_RELEASE_RE = re.compile(r'check_for_gh_release\s+"[^"]*"\s+"([^"/]+/[^"]+)"(?:\s+"([^"]*)")?')
RELEASE_VAR_RE = re.compile(r'^\s*RELEASE="([^"$]+)"', re.MULTILINE)
PVE_SCRIPT_URL = "https://raw.githubusercontent.com/community-scripts/{repo}/main/ct/{name}.sh"


def read_version():
    # Same function as in server/app.py, on purpose: the collector is deployed alone on the Proxmox host (standard
    # library only, no import from server/), and both read the VERSION file deployed next to them.
    try:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


VERSION = read_version()


# ---------------------------------------------------------------- Proxmox helpers

def run(cmd, timeout=120, errors=False):
    """(exit code, output) of a command; with `errors`, what it writes on its error output too."""
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT if errors else subprocess.PIPE,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, ""
    return p.returncode, p.stdout.strip()


# Run "$@" under `timeout` inside the container when it has one ($0 is the number of seconds). Killing `pct exec` on
# the host does not reliably stop what it started in the container (a hung apt or docker pull would keep running
# and keep its locks), so the limit is enforced in the container itself. What ignores the request to stop is killed 10 s
# later, where `timeout` knows -k (an old BusyBox does not).
TIMEOUT_GUARD = ('if timeout -k 1 1 true >/dev/null 2>&1; then exec timeout -k 10 "$0" "$@"; fi; '
                 'if command -v timeout >/dev/null 2>&1; then exec timeout "$0" "$@"; fi; exec "$@"')
HOST_TIMEOUT_MARGIN = 30   # the host only kills `pct exec` if the container's own timeout did not end it first


def in_container(ctid, argv, seconds):
    """Command line running `argv` in container `ctid`, stopped there after `seconds` (exit code 124)."""
    return ["pct", "exec", str(ctid), "--", "sh", "-c", TIMEOUT_GUARD, str(int(seconds)), *argv]


def pct_exec(ctid, script, timeout=120):
    return run(in_container(ctid, ["sh", "-c", script], timeout), timeout + HOST_TIMEOUT_MARGIN)


def list_containers():
    """(CTID, status, name) of every container. A failure is an error, never an empty list: it would clear the page."""
    code, out = run(["pct", "list"])
    if code != 0:
        raise RuntimeError("pct list timed out" if code == 124 else f"pct list failed (exit code {code})")
    containers = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 3:
            # The Lock column can be empty: the status is the 2nd field and the name the last one.
            containers.append((parts[0], parts[1], parts[-1]))
    return containers


# ---------------------------------------------------------------- Proxmox host updates

HOST_INST_RE = re.compile(r"^Inst (\S+)(?: \[([^\]]+)\])? \((\S+) ([^\s:\]]+)")
KERNEL_RE = re.compile(r"^(?:proxmox|pve)-kernel-\d")


def parse_host_upgrades(text):
    """Packages of an `apt-get -s dist-upgrade` output, with the origin (Proxmox, Debian...) the new version comes from."""
    packages = []
    for line in text.splitlines():
        match = HOST_INST_RE.match(line)
        if match:
            name, current, new, origin = match.groups()
            packages.append({"name": name, "current": current or "", "new": new, "origin": origin.split("-")[0]})
    return sorted(packages, key=lambda p: (p["origin"], p["name"]))


def host_updates():
    """What `apt-get dist-upgrade` would install on the Proxmox host, like the Upgrade button of the node's Updates panel.

    Nothing is changed: Proxmox refreshes the package lists itself (pve-daily-update), this only reads them."""
    code, out = run(["env", "LC_ALL=C", "apt-get", "-s", "dist-upgrade"], timeout=120)
    if code != 0:
        return {"error": "apt_failed"}
    packages = parse_host_upgrades(out)
    return {"count": len(packages), "packages": packages, "kernel": any(KERNEL_RE.match(p["name"]) for p in packages)}


# ---------------------------------------------------------------- operating system updates

OS_CHECK_FAILED = "__LXCW_CHECK_FAILED__"
# Both scripts print OS_CHECK_FAILED when the package lists cannot be refreshed or read: an empty output must only
# ever mean "nothing to upgrade", never "the mirror was unreachable".
# By default `apt-get update` exits with 0 when a repository cannot be reached (it keeps the old lists and only prints
# a warning): with this option, known since apt 2.1 and ignored by older versions, it fails.
APT_UPDATE = "apt-get -o APT::Update::Error-Mode=any update -qq"
APT_CHECK_SCRIPT = (
    f"{APT_UPDATE} >/dev/null 2>&1 || {{ echo {OS_CHECK_FAILED}; exit 0; }}; "
    f"out=$(LC_ALL=C apt-get -s upgrade 2>/dev/null) || {{ echo {OS_CHECK_FAILED}; exit 0; }}; "
    "printf '%s\\n' \"$out\" | grep '^Inst'; true"
)
APK_CHECK_SCRIPT = (
    f"apk update >/dev/null 2>&1 || {{ echo {OS_CHECK_FAILED}; exit 0; }}; "
    f"apk list -u 2>/dev/null || echo {OS_CHECK_FAILED}"
)


def os_updates(ctid, osid):
    """(number of pending packages, package lines). The number is None when it cannot be known: unsupported OS, package
    lists that could not be refreshed, or a check that timed out."""
    if osid in ("debian", "ubuntu"):
        code, out = pct_exec(ctid, APT_CHECK_SCRIPT, timeout=300)
        if code != 0 or OS_CHECK_FAILED in out:
            return None, []
        packages = []
        for line in out.splitlines():
            m = APT_INST_RE.match(line)
            if m:
                name, old, new = m.groups()
                packages.append(f"{name} {old} → {new}" if old else f"{name} → {new}")
        return len(packages), packages
    if osid == "alpine":
        code, out = pct_exec(ctid, APK_CHECK_SCRIPT, timeout=300)
        if code != 0 or OS_CHECK_FAILED in out:
            return None, []
        packages = [line.split()[0] for line in out.splitlines() if line.strip()]
        return len(packages), packages
    return None, []


# ---------------------------------------------------------------- what a container is

# Everything that can be read at once: starting a command in a container costs more than these commands.
INFO_SCRIPT = ('. /etc/os-release 2>/dev/null; echo "os=$ID"; [ ! -f /usr/bin/update ] || echo helper_script; '
               'df -Pk / 2>/dev/null; true')

# Read from the end of the line: the file system name can be empty or hold spaces.
DF_RE = re.compile(r"(\d+)\s+(\d+)\s+(\d+)\s+(\d+)%\s+/$")


def container_info(ctid):
    """(OS id, whether a helper script created the container, disk usage or None) of a container."""
    code, out = pct_exec(ctid, INFO_SCRIPT, timeout=30)
    lines = out.splitlines() if code == 0 else []
    osid = next((line[3:] for line in lines if line.startswith("os=")), "")
    return osid or "unknown", "helper_script" in lines, disk_usage(lines[-1] if lines else "")


def disk_usage(out):
    """Root file system in the output of df: {"size", "free" (bytes), "percent" (used)}, or None if it does not tell.
    Other mount points are not looked at."""
    match = DF_RE.search(out)
    if not match:
        return None
    size, _, free, percent = map(int, match.groups())
    return {"size": size * 1024, "free": free * 1024, "percent": percent}


# ---------------------------------------------------------------- versions

def parse_version(text, pattern=None):
    m = re.search(pattern, text) if pattern else VERSION_RE.search(text)
    if not m:
        return None
    return (m.group(1) if m.groups() else m.group(0)).lstrip("v")


PRE_TAG_RE = re.compile(r"alpha|beta|rc|pre|dev|nightly|snapshot", re.IGNORECASE)


def version_key(version):
    """Sortable key of a version, () when there is no number to compare.

    1.2 and 1.2.0 are the same version; a pre-release (2.0.0-rc1) comes before its release (2.0.0); a packaging
    revision (1.2.3-2) comes after 1.2.3-1."""
    m = re.match(r"v?(\d+(?:\.\d+)*)(.*)", (version or "").split("+")[0])
    if not m:
        return ()
    numbers = [int(x) for x in m.group(1).split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    rest = m.group(2)
    stage = 0 if PRE_TAG_RE.search(rest) else 1
    return tuple(numbers), stage, tuple(int(x) for x in re.findall(r"\d+", rest))


def is_newer(latest, installed):
    """True when `latest` is a newer version than `installed` (plain inequality when they cannot be compared)."""
    a, b = version_key(installed), version_key(latest)
    return b > a if a and b else installed != latest


def strip_v(version):
    return version[1:] if re.match(r"v\d", version) else version


def latest_github_release(repo, token, cache, prefix=None):
    """Tag of the latest release; with `prefix`, the newest one whose version starts with that prefix.

    Read through the disk cache, like the helper scripts' releases: every check would otherwise cost one GitHub API
    request per application, and 60 per hour is all there is without a token."""
    key = f"{repo}@{prefix}" if prefix else repo
    if key in cache:
        return cache[key]
    url = f"https://api.github.com/repos/{repo}/releases" + ("?per_page=100" if prefix else "/latest")
    try:
        data = json.loads(cached_fetch(url, RELEASE_TTL, token) or "null")
        if prefix:
            candidates = [
                r["tag_name"] for r in data
                if not r["draft"] and not r["prerelease"] and not PRERELEASE_RE.search(r["tag_name"])
                and (parse_version(r["tag_name"]) or "").startswith(prefix)
            ]
            cache[key] = max(candidates, key=lambda t: version_key(parse_version(t)), default=None)
        else:
            cache[key] = data["tag_name"]
    except (KeyError, ValueError, TypeError):
        cache[key] = None
    return cache[key]


RELEASE_TTL = 900
# Set once GitHub refused a request because the hourly quota is spent: the versions it could not give are then
# reported as such, so that the page says why instead of a vague "unavailable".
GITHUB_RATE_LIMITED = threading.Event()


def is_rate_limited(error):
    return error.code == 429 or (error.code == 403 and error.headers.get("X-RateLimit-Remaining") == "0")


def unavailable(code):
    """Error code of a version GitHub did not give: the rate limit when that is the reason, else `code`."""
    return "github_rate_limited" if GITHUB_RATE_LIMITED.is_set() else code


# What a request can raise: a refused or dropped connection, a timeout and an HTTP error are all OSError; a reply cut
# halfway is not.
NETWORK_ERRORS = (OSError, http.client.HTTPException)


def write_cache(path, text):
    """Write a cache file in one step: another thread, or the next run after a full disk, must never read half of it
    (some of these files are scripts that run as root). Best effort."""
    tmp = None
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=CACHE_DIR, prefix="tmp-")
        with open(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError:
        try:
            if tmp:
                os.unlink(tmp)
        except OSError:
            pass


def cached_fetch(url, ttl, token=None):
    """GET with a disk cache (spares GitHub); returns None when unavailable and nothing is cached."""
    path = os.path.join(CACHE_DIR, hashlib.sha1(url.encode()).hexdigest())
    try:
        if time.time() - os.path.getmtime(path) < ttl:
            with open(path, encoding="utf-8") as f:
                return f.read()
    except OSError:
        pass
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as resp:
            text = resp.read().decode("utf-8", "replace")
    except NETWORK_ERRORS as e:
        if isinstance(e, urllib.error.HTTPError) and "api.github.com" in url and is_rate_limited(e):
            GITHUB_RATE_LIMITED.set()
        try:
            with open(path, encoding="utf-8") as f:  # on failure, a stale copy beats nothing
                return f.read()
        except OSError:
            return None
    write_cache(path, text)
    return text


# ---------------------------------------------------------------- applications declared in the config

def pve_script_release(name, repo_name, cache):
    """Read a helper script: the GitHub repository it tracks and its pinned version (None = latest release)."""
    key = ("pve", repo_name, name)
    if key not in cache:
        cache[key] = None
        try:
            req = urllib.request.Request(PVE_SCRIPT_URL.format(repo=repo_name, name=name),
                                         headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=15) as resp:
                text = resp.read().decode("utf-8", "replace")
            m = CHECK_RELEASE_RE.search(text)
            if m:
                repo, arg = m.groups()
                pinned = None
                if arg and re.match(r"v?\d", arg):
                    pinned = arg
                elif arg and "RELEASE" in arg:
                    var = RELEASE_VAR_RE.search(text)
                    pinned = var.group(1) if var else None
                cache[key] = {"repo": repo, "pinned": pinned}
        except (*NETWORK_ERRORS, ValueError):
            pass
    return cache[key]


def app_status(ctid, app_cfg, github_token, cache):
    """Compare the installed version with the GitHub release (or the version a helper script pins)."""
    name = app_cfg.get("name", f"CT {ctid}")
    if "version_file" in app_cfg:
        _, raw = pct_exec(ctid, f"cat {shlex.quote(app_cfg['version_file'])}")
    elif "version_cmd" in app_cfg:
        _, raw = pct_exec(ctid, app_cfg["version_cmd"])
    else:
        return {"name": name, "error": "missing_version_source"}
    installed = parse_version(raw, app_cfg.get("version_regex"))
    if not installed:
        return {"name": name, "error": "installed_version_not_found"}
    # Priority: the version the helper script will install, then the latest GitHub release.
    script = pve_script_release(app_cfg["pve_script"], app_cfg.get("pve_repo", "ProxmoxVE"), cache) \
        if "pve_script" in app_cfg else None
    gh_repo = app_cfg.get("repo") or (script or {}).get("repo")
    if script and script["pinned"]:
        tag, source = script["pinned"], "helper-script"
    else:
        tag = latest_github_release(gh_repo, github_token, cache, app_cfg.get("version_prefix")) if gh_repo else None
        source = "GitHub"
    latest = parse_version(tag, app_cfg.get("version_regex")) if tag else None
    if not latest:
        return {"name": name, "installed": installed, "error": unavailable("latest_version_unavailable")}
    result = {"name": name, "installed": installed, "latest": latest, "update": is_newer(latest, installed),
              "source": source}
    if app_cfg.get("update_cmd"):
        result["update_cmd"] = app_cfg["update_cmd"]
    return result


def apt_app_status(ctid, app_cfg, packages):
    """Application installed with apt: an update exists when its package is in the list of pending upgrades (None when
    that list could not be read)."""
    name, pkg = app_cfg.get("name", f"CT {ctid}"), app_cfg["apt_package"]
    if packages is None:
        return {"name": name, "error": "latest_version_unavailable"}
    for p in packages:
        m = APT_PKG_RE.match(p)
        if m and m.group(1) == pkg:
            result = {"name": name, "installed": m.group(2) or "?", "latest": m.group(3), "update": True}
            break
    else:
        _, installed = pct_exec(ctid, f"dpkg-query -W -f='${{Version}}' {shlex.quote(pkg)} 2>/dev/null")
        if not installed:
            return {"name": name, "error": "package_not_installed"}
        result = {"name": name, "installed": installed, "latest": installed, "update": False}
    if app_cfg.get("update_cmd"):
        result["update_cmd"] = app_cfg["update_cmd"]
    return result


# ---------------------------------------------------------------- Docker images

MANIFEST_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
# One line per running image: <name it was started from>\t<RepoDigests of the image the container really runs>\t
# <its org.opencontainers.image.version label>. `docker ps --format {{.Image}}` is not enough: once the tag has been
# pulled again (a newer image downloaded but the container not recreated), it prints the bare image ID, and the running
# image could no longer be compared.
DOCKER_FAILED = "__LXCW_DOCKER_FAILED__"
DOCKER_LIST_SCRIPT = (
    "command -v docker >/dev/null 2>&1 || exit 0; "
    f"ids=$(docker ps -q 2>/dev/null) || {{ echo {DOCKER_FAILED}; exit 0; }}; "
    "for id in $ids; do docker inspect -f '{{.Config.Image}}|{{.Image}}' \"$id\"; done "
    "| sort -u | while IFS='|' read -r img imgid; do "
    "d=$(docker image inspect -f '{{json .RepoDigests}}' \"$imgid\" 2>/dev/null) || d='[]'; "
    "v=$(docker image inspect -f '{{index .Config.Labels \"org.opencontainers.image.version\"}}' \"$imgid\" "
    "2>/dev/null) || v=''; "
    "printf '%s\\t%s\\t%s\\n' \"$img\" \"$d\" \"$v\"; "
    "done"
)
# Pages of 1000 tags read at most per repository. Some registries (ghcr.io) list the oldest tags first and some projects
# publish one per commit: stopping too early hides precisely the newest versions.
TAG_PAGES = 100


def parse_image(image):
    """'ghcr.io/o/app:1.2' -> (registry, repository, tag, name without tag); None if pinned by digest."""
    if "@" in image:
        return None
    name, tag = image, "latest"
    last = image.rsplit("/", 1)[-1]
    if ":" in last:
        name, tag = image.rsplit(":", 1)
    first, _, rest = name.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, repo = first, rest
    else:
        registry, repo = "docker.io", name
    if registry == "docker.io" and "/" not in repo:
        repo = f"library/{repo}"
    return registry, repo, tag, name


def registry_request(registry, repo, url, auth, cache, method="GET", accept=None):
    """(headers, body) of a registry API call, with an anonymous or configured token (reused for the repository)."""
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    token_key = ("token", registry, repo)
    if cache.get(token_key):
        headers["Authorization"] = cache[token_key]
    for _ in range(2):
        req = urllib.request.Request(url, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.headers, resp.read() if method == "GET" else b""
        except urllib.error.HTTPError as e:
            challenge = e.headers.get("WWW-Authenticate", "")
            if e.code != 401 or not challenge.startswith("Bearer ") or "Authorization" in headers:
                raise
            params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
            token_req = urllib.request.Request(
                f"{params['realm']}?service={params.get('service', '')}&scope=repository:{repo}:pull",
                headers={"User-Agent": USER_AGENT},
            )
            creds = auth.get(registry)
            if creds:
                basic = base64.b64encode(f"{creds['username']}:{creds['token']}".encode()).decode()
                token_req.add_header("Authorization", f"Basic {basic}")
            with urllib.request.urlopen(token_req, timeout=15) as resp:
                body = json.load(resp)
            cache[token_key] = headers["Authorization"] = f"Bearer {body.get('token') or body['access_token']}"
    raise urllib.error.URLError("authentication refused")


def registry_host(registry):
    return "registry-1.docker.io" if registry == "docker.io" else registry


def registry_digest(registry, repo, tag, auth, cache):
    """Current digest of `tag` in the registry (HEAD on the manifest)."""
    key = (registry, repo, tag)
    if key in cache:
        return cache[key]
    url = f"https://{registry_host(registry)}/v2/{repo}/manifests/{tag}"
    try:
        headers, _ = registry_request(registry, repo, url, auth, cache, method="HEAD", accept=MANIFEST_ACCEPT)
        digest = headers.get("Docker-Content-Digest")
    except (*NETWORK_ERRORS, KeyError, ValueError):
        digest = None
    cache[key] = digest
    return digest


def registry_tags(registry, repo, auth, cache):
    """Every tag of a repository (following the pagination); None if the registry does not list them."""
    key = ("tags", registry, repo)
    if key in cache:
        return cache[key]
    host = registry_host(registry)
    url, tags = f"https://{host}/v2/{repo}/tags/list?n=1000", []
    try:
        for _ in range(TAG_PAGES):
            headers, body = registry_request(registry, repo, url, auth, cache, accept="application/json")
            tags += json.loads(body or b"{}").get("tags") or []
            link = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', headers.get("Link", ""))
            if not link:
                break
            url = urllib.parse.urljoin(f"https://{host}/", link.group(1))
        else:
            print(f"{registry}/{repo}: more than {TAG_PAGES * 1000} tags, a newer version may be missed", file=sys.stderr)
    except (*NETWORK_ERRORS, KeyError, ValueError):
        tags = None
    cache[key] = tags
    return tags


VERSION_TAG = re.compile(r"^([A-Za-z_-]*?)(\d+(?:\.\d+)*)(.*)$")


def newer_tag(tag, tags, same_major=False):
    """Highest tag of the same shape as `tag` and newer than it: '1.2.1' -> '1.2.2' (same prefix such as 'v', same
    number of components, same suffix such as '-alpine'); None for a mobile tag such as 'latest'.

    same_major keeps the first number ('1.2.1' -> '1.3.0', never '2.0.0'), and needs at least two numbers: a tag
    such as '16-alpine' only moves to a new major version."""
    match = VERSION_TAG.match(tag)
    if not match:
        return None
    prefix, numbers, suffix = match.groups()
    current = tuple(int(n) for n in numbers.split("."))
    if same_major and len(current) < 2:
        return None
    best, best_key = None, current
    for candidate in tags or []:
        m = VERSION_TAG.match(candidate)
        if not m or m.group(1) != prefix or m.group(3) != suffix:
            continue
        parts = m.group(2).split(".")
        if len(parts) != len(current) or any(len(p) > 1 and p.startswith("0") for p in parts):
            continue
        key = tuple(int(n) for n in parts)
        if key > best_key and not (same_major and key[0] != current[0]):
            best, best_key = candidate, key
    return best


class DockerUnreachable(Exception):
    """Docker is installed in the container but does not answer: its images are unknown, not missing."""


def docker_status(ctid, auth, cache, new_tags=True):
    """For every image running in the LXC: compare its local digest with the registry's (same tag rebuilt) and, with
    new_tags, look for a newer tag of the same shape (a new version published under a new tag).

    new_tags is off for a container installed by a community-scripts helper script: its `update` command decides
    which image version to run, a newer tag it does not support yet is not an update."""
    code, out = pct_exec(ctid, DOCKER_LIST_SCRIPT, timeout=60)
    if code in (124, 137) or DOCKER_FAILED in out:   # stopped by the time limit, or refused by the daemon
        raise DockerUnreachable
    images = []
    for line in out.splitlines():
        image, _, rest = line.partition("\t")
        digests_json, _, version = rest.partition("\t")
        parsed = parse_image(image)
        entry = {"image": image}
        version = version.strip()
        if version and version != "<no value>":
            entry["version"] = version
        try:
            digests = json.loads(digests_json or "[]")
        except ValueError:
            digests = []
        if not parsed:
            entry["error"] = "pinned_by_digest"
        elif not digests:
            entry["local"] = True  # built locally: no registry to compare with
        else:
            registry, repo, tag, name = parsed
            # An image can have several digests under the same name: a tag published again with the same content for this
            # platform adds one, next to the old one.
            local = {d.split("@", 1)[1] for d in digests if d.split("@", 1)[0] == name}
            local = local or ({digests[0].split("@", 1)[1]} if len(digests) == 1 else set())
            remote = registry_digest(registry, repo, tag, auth, cache)
            if not local:
                entry["error"] = "local_digest_not_found"
            elif not remote:
                entry["error"] = "registry_unreachable"
            else:
                entry["update"] = remote not in local
            if new_tags and VERSION_TAG.match(tag):
                tags = registry_tags(registry, repo, auth, cache)
                latest = newer_tag(tag, tags)
                if latest:
                    entry["latest_tag"] = latest
                    target = newer_tag(tag, tags, same_major=True)
                    if target:
                        entry["update_tag"] = target   # what Update Docker stacks moves it to
        images.append(entry)
    return images


# ---------------------------------------------------------------- automatic detection from the helper scripts

def normalize_name(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def script_index(config, cache):
    """Container scripts (ct/) and add-ons (tools/addon/) of community-scripts, indexed by normalized name."""
    if "script_index" not in cache:
        index = {}
        text = cached_fetch(f"https://api.github.com/repos/{SCRIPTS_REPO}/git/trees/main?recursive=1", 86400,
                            config.get("github_token"))
        try:
            for entry in json.loads(text or "{}").get("tree", []):
                m = re.match(r"(ct|tools/addon)/([^/]+)\.sh$", entry["path"])
                if m:
                    kind = "ct" if m.group(1) == "ct" else "addon"
                    index.setdefault(normalize_name(m.group(2)), []).append((kind, m.group(2), entry["path"]))
        except (ValueError, KeyError, TypeError):
            index = {}
        for entries in index.values():
            entries.sort(key=lambda e: e[0] != "ct")  # a container script comes before an add-on
        cache["script_index"] = index
    return cache["script_index"]


def script_components(text):
    """Components tracked by a script: its check_for_gh_release calls (name, repository, pinned version, tag prefix)."""
    release_var = RELEASE_VAR_RE.search(text)
    components = []
    for match in GH_CALL_RE.finditer(text):
        args = re.findall(r'"([^"]*)"', match.group(1))
        name, repo = args[0], args[1]
        pin = args[2] if len(args) > 2 else ""
        prefix = args[4] if len(args) > 4 else ""
        if re.fullmatch(r"\$\{?RELEASE\}?", pin):
            pin = release_var.group(1) if release_var else "?"
        if "$" in name or "$" in repo or "$" in pin or "$" in prefix or pin == "?":
            continue  # computed at run time: cannot be known from here
        components.append({"name": name, "repo": repo, "pin": pin, "prefix": prefix})
    return components


def release_target(comp, token):
    """Version the script would offer: the pinned one, else the latest stable release (with an optional tag prefix)."""
    if comp["pin"]:
        return comp["pin"]
    api = f"https://api.github.com/repos/{comp['repo']}/releases"
    if comp["prefix"]:
        text = cached_fetch(api + "?per_page=100", RELEASE_TTL, token)
        try:
            tags = [r["tag_name"] for r in json.loads(text or "[]") if not r["draft"] and not r["prerelease"]
                    and r["tag_name"].startswith(comp["prefix"])]
        except (ValueError, KeyError, TypeError):
            return None
        return tags[0] if tags else None
    text = cached_fetch(api + "/latest", RELEASE_TTL, token)
    try:
        return json.loads(text or "{}").get("tag_name")
    except ValueError:
        return None


def auto_app_status(ctid, name, config, cache):
    """Same rule as the helper scripts: version read from ~/.<app>, compared with the release the script would install."""
    token = config.get("github_token")
    for kind, slug, path in script_index(config, cache).get(normalize_name(name), []):
        text = cached_fetch(f"https://raw.githubusercontent.com/{SCRIPTS_REPO}/main/{path}", 86400)
        components = script_components(text or "")
        if not components:
            continue
        files = {c["name"]: "/root/." + c["name"].lower().replace(" ", "") for c in components}
        # The names come from a script downloaded from GitHub: quoted, they can only ever be file names.
        probe = " ".join(shlex.quote(path) for path in files.values())
        _, out = pct_exec(ctid, f"for f in {probe}; do [ -f \"$f\" ] && printf '%s\\t%s\\n' \"$f\" \"$(head -c 120 \"$f\")\"; done; true")
        installed = dict(line.split("\t", 1) for line in out.splitlines() if "\t" in line)
        found = []
        for comp in components:
            if files[comp["name"]] not in installed:
                continue
            current = strip_v(installed[files[comp["name"]]].strip())
            tag = release_target(comp, token)
            target = strip_v(tag) if tag else None
            found.append({"name": comp["name"], "installed": current, "latest": target,
                          "update": bool(target) and is_newer(target, current),
                          "error": None if target else unavailable("target_version_unavailable")})
        if not found:
            continue  # the host name looks like this script but nothing from it is installed here
        main = next((c for c in found if c["update"]), found[0])
        app = {"name": main["name"], "source": "helper-script (auto)",
               "components": [{k: v for k, v in c.items() if k != "error"} for c in found]}
        if main["error"]:
            app["error"] = main["error"]
        else:
            app.update(installed=main["installed"], latest=main["latest"], update=main["update"])
        app["update_cmd"] = ("update" if kind == "ct" else
                             f'bash -c "$(curl -fsSL https://raw.githubusercontent.com/{SCRIPTS_REPO}/main/tools/addon/{slug}.sh)"')
        if kind == "addon":
            app["addon"] = slug   # no `update` command in the container: the application update runs this script
        return app
    return None


class ProgressReporter:
    """Tells the web page what the collection is doing, step by step, so that it can animate each container.

    Best effort: events are sent in the background, once every half second, and the collection never waits for them."""

    MAX_PENDING = 2000

    def __init__(self, config, run_id):
        self.config, self.run_id = config, run_id
        self.lock = threading.Lock()
        self.pending = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def event(self, **fields):
        with self.lock:
            self.pending.append(fields)

    def _flush(self):
        with self.lock:
            events, self.pending = self.pending, []
        if not events:
            return
        try:
            server_call(self.config, "POST", "/api/progress", {"run": self.run_id, "events": events}, timeout=5)
        except (urllib.error.URLError, ValueError, TimeoutError, OSError, KeyError):
            with self.lock:
                self.pending = (events + self.pending)[-self.MAX_PENDING:]  # retried on the next pass

    def _loop(self):
        while not self.stop.wait(0.5):
            self._flush()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=5)
        self._flush()


def report_step(progress, ctid, step, state, data=None):
    if progress:
        progress.event(type="step", ctid=int(ctid), step=step, state=state, data=data or {})


def collect_one(entry, config, cache, progress=None):
    ctid, status, name = entry
    ct = {"ctid": int(ctid), "name": name, "status": status}
    if status != "running":
        return ct
    report_step(progress, ctid, "system", "running")
    ct["os"], ct["helper_script"], ct["disk"] = container_info(ctid)
    ct["os_updates"], ct["packages"] = os_updates(ctid, ct["os"])
    report_step(progress, ctid, "system", "done",
                {k: ct[k] for k in ("os", "os_updates", "packages", "helper_script", "disk")})

    report_step(progress, ctid, "app", "running")
    app_cfg = config.get("apps", {}).get(ctid)
    if app_cfg and "apt_package" in app_cfg:
        ct["app"] = apt_app_status(ctid, app_cfg, ct["packages"] if ct["os_updates"] is not None else None)
    elif app_cfg:
        ct["app"] = app_status(ctid, app_cfg, config.get("github_token"), cache)
    elif config.get("auto_apps", True):
        auto = auto_app_status(ctid, name, config, cache)
        if auto:
            ct["app"] = auto
    report_step(progress, ctid, "app", "done", {"app": ct["app"]} if "app" in ct else None)

    report_step(progress, ctid, "docker", "running")
    try:
        docker = docker_status(ctid, config.get("registry_auth", {}), cache, not ct["helper_script"])
        if docker:
            ct["docker"] = docker
    except DockerUnreachable:
        ct["docker_error"] = "docker_unreachable"
    report_step(progress, ctid, "docker", "done", {k: ct[k] for k in ("docker", "docker_error") if k in ct})
    return ct


def safe_collect_one(entry, config, cache, progress=None):
    """collect_one, but a bug or an unexpected reply in one container (a bad version_regex in the config, an odd
    output...) only marks that container as failed: the others are still checked and the report is still sent."""
    try:
        return collect_one(entry, config, cache, progress)
    except Exception as e:
        ctid, status, name = entry
        print(f"CT {ctid}: check failed: {e!r}", file=sys.stderr)
        for step in ("system", "app", "docker"):
            report_step(progress, ctid, step, "done")  # the live view must not wait for this container forever
        return {"ctid": int(ctid), "name": name, "status": status, "os_updates": None,
                "error": f"check_failed: {e}"[:200]}


# ---------------------------------------------------------------- jobs requested from the web page

# apt-get keeps every .deb it downloads, which ends up filling small containers: the cache is emptied once the upgrade
# succeeded. The braces keep a failed upgrade a failure, while a failed clean does not turn a success into one.
UPGRADE_SCRIPT = (
    '. /etc/os-release 2>/dev/null; '
    'case "$ID" in '
    'debian|ubuntu) export DEBIAN_FRONTEND=noninteractive LC_ALL=C; ' + APT_UPDATE + ' && '
    'apt-get -y -o Dpkg::Options::=--force-confold upgrade && { apt-get clean || true; };; '
    'alpine) apk update && apk upgrade;; '
    '*) echo "unsupported OS"; exit 2;; esac'
)

# Optional, after a successful upgrade. The packages are listed first, with their version, so that one an application
# still needed can be installed again: apt only knows the needs of other packages, not of what was installed without it.
AUTOREMOVE_SCRIPT = (
    '. /etc/os-release 2>/dev/null; '
    'case "$ID" in debian|ubuntu) ;; *) echo "Unused packages: only handled on Debian and Ubuntu, skipped"; exit 0;; esac; '
    'export DEBIAN_FRONTEND=noninteractive LC_ALL=C; '
    'plan=$(apt-get -s autoremove) || exit 1; '
    r"""list=$(printf '%s\n' "$plan" | sed -n 's/^Remv \([^ ]*\) \[\([^]]*\)\].*/  - \1 \2/p'); """
    '[ -n "$list" ] || { echo "No unused package to remove"; exit 0; }; '
    'echo "Unused packages to remove:"; echo "$list"; '
    'apt-get -y autoremove'
)

CSI_RE = re.compile(r"\x1b\[[0-9;?]*([@-~])")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f]|\x1b(?!\[)[()]?[A-Za-z0-9]?")


READABLE_RE = re.compile(r"[^\W_]")  # a letter or a digit: lines without one are banner art and frames


def clean_line(raw):
    """Keep colors (SGR) but drop cursor moves, erasures and spinners: a \\r rewrites the current line."""
    text = CSI_RE.sub(lambda m: m.group(0) if m.group(1) == "m" else "", raw.rstrip("\n"))
    segments = [s for s in text.split("\r") if s.strip()]
    return CONTROL_RE.sub("", segments[-1]) if segments else ""


def finish(shipper, ctid, ok, note=""):
    """Last lines of a container in the console. The page recognizes the marker and shows the container as done."""
    if note:
        shipper.write(f"[CT {ctid}] {note}\n")
    shipper.write(f"[CT {ctid}] \x1b[{'32' if ok else '31'};1m== finished: {'ok' if ok else 'failed'} ==\x1b[0m\n")


class LogShipper:
    """Sends the output of the commands to the web page in batches (once a second) without ever blocking the job.

    While the service is unreachable the output waits in memory, up to MAX_PENDING_CHARS (the service keeps no more
    than about that much anyway): beyond it the oldest waiting output is dropped. A job the service no longer knows
    (cleared, replaced) gets nothing more."""

    MAX_PENDING_CHARS = 1_000_000
    DROPPED = "\n[console output dropped while the web service was unreachable]\n"

    def __init__(self, config, job_id):
        self.config, self.job_id = config, job_id
        self.lock = threading.Lock()
        self.pending = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def write(self, text):
        with self.lock:
            self.pending.append(text)

    def _flush(self):
        with self.lock:
            text, self.pending = "".join(self.pending), []
        if not text:
            return
        try:
            server_call(self.config, "POST", f"/api/jobs/{self.job_id}/log", {"text": text}, timeout=10)
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                return  # unknown job or refused: sending it again would never work
            self._requeue(text)
        except (urllib.error.URLError, ValueError, TimeoutError, OSError):
            self._requeue(text)

    def _requeue(self, text):
        """Put back output that could not be sent, for the next pass, within MAX_PENDING_CHARS."""
        with self.lock:
            text = "".join([text] + self.pending)
            if len(text) > self.MAX_PENDING_CHARS:
                text = self.DROPPED + text[-(self.MAX_PENDING_CHARS - len(self.DROPPED)):]
            self.pending = [text]

    def _loop(self):
        while not self.stop.wait(1.0):
            self._flush()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=5)
        self._flush()


# What a failed command complained about, most telling first: a full disk also leaves broken packages behind, and apt
# always ends with the same "Sub-process /usr/bin/dpkg returned an error code (1)". The page translates these phrases
# (the "cause.*" keys of server/i18n.py, checked by a test).
FAILURE_CAUSES = [(re.compile(pattern, re.IGNORECASE), phrase) for pattern, phrase in (
    (r"no space left on device|you don't have enough free space in|disk quota exceeded", "disk full"),
    (r"read-only file system", "read-only file system"),
    (r"could not get lock|unable to (?:acquire|lock)", "package manager locked by another process"),
    (r"dpkg was interrupted", "earlier installation interrupted, run dpkg --configure -a"),
    (r"trying to overwrite .* which is also in package", "conflict between packages"),
    (r"unmet dependencies|held broken packages", "unmet dependencies"),
    (r"temporary failure (?:in name resolution|resolving)|could not resolve", "DNS name resolution failed"),
    (r"NO_PUBKEY|EXPKEYSIG|repository .* is not signed", "repository signature refused"),
    (r"some index files failed to download", "package repository unreachable"),
)]
DPKG_ERROR_RE = re.compile(r"^dpkg: error processing (?:package|archive) (\S+)")


class FailureCause:
    """Finds in the output of a command why it failed, for the case where its last line does not say it."""

    def __init__(self):
        self.rank, self.package, self.reason = len(FAILURE_CAUSES), "", None

    def feed(self, line):
        if self.package and self.reason is None:
            self.reason = line   # dpkg gives its reason on the line after the package
        match = DPKG_ERROR_RE.match(line)
        if match and not self.package:   # "/var/cache/apt/archives/name_1.2_amd64.deb" or "name"
            self.package = match.group(1).rsplit("/", 1)[-1].split("_", 1)[0]
        for rank, (pattern, _) in enumerate(FAILURE_CAUSES[:self.rank]):
            if pattern.search(line):
                self.rank = rank
                break

    def text(self):
        """The cause in a few words, with the package concerned if any; empty when nothing was recognized."""
        if self.rank < len(FAILURE_CAUSES):
            return FAILURE_CAUSES[self.rank][1] + (f" ({self.package})" if self.package else "")
        return f"package error ({self.package}): {self.reason or 'see the console'}" if self.package else ""


KILL_GRACE = 10   # seconds left to a command asked to stop, then to the end of its output once it is killed


class CommandOutput:
    """Runs a command and gives its output as it comes, for `timeout` seconds at most.

    A command is not alone: bash starts pct, which starts others. Killing the first one leaves the rest running with the
    output still open, and the job would wait for them forever. So the command runs in a process group of its own, which
    is stopped as a whole (asked first, so that vzdump can release the container), and whatever escaped from it is no
    longer waited for."""

    def __init__(self, cmd, timeout, env=None, stdin=False):
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, env=env, start_new_session=True)
        self.deadline, self.timed_out = time.monotonic() + timeout, False
        self.steps = [signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)]   # what is left to try
        self.queue = queue.Queue(maxsize=256)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        # Output is read as bytes: text mode would turn the \r of spinners into as many lines.
        try:
            for chunk in iter(lambda: os.read(self.proc.stdout.fileno(), 65536), b""):
                self.queue.put(chunk)
        finally:
            self.queue.put(None)

    def _expire(self):
        """The time is up: stop the command, then kill it. False when there is nothing left to try."""
        self.timed_out = True
        if not self.steps:
            return False
        sig = self.steps.pop(0)
        try:
            os.killpg(self.proc.pid, sig)
        except AttributeError:   # Windows (development only): no process groups
            self.proc.kill()
        except OSError:
            pass   # already ended
        self.deadline = time.monotonic() + KILL_GRACE
        return True

    def __iter__(self):
        ended = None
        while True:
            now = time.monotonic()
            if self.proc.poll() is not None:
                ended = ended or now
                if now - ended > KILL_GRACE:
                    return   # the command is over: a service it started still holds the output
            if now >= self.deadline:
                if not self._expire():
                    return
                continue
            try:
                chunk = self.queue.get(timeout=min(0.5, self.deadline - now))
            except queue.Empty:
                continue
            if chunk is None:
                return
            yield chunk

    def wait(self):
        """Exit code of the command, 124 if it ran out of time."""
        while True:
            try:
                code = self.proc.wait(timeout=max(0, self.deadline - time.monotonic()))
                return 124 if self.timed_out else code
            except subprocess.TimeoutExpired:
                if not self._expire():
                    return 124


def stream_process(cmd, prefix, shipper, timeout, env=None, answer=None):
    """Run a command and stream its output line by line; returns (exit code, last line, error seen).

    When the command fails and its output tells why (FailureCause), that cause replaces the last line.

    Without `answer` the command gets no input. With it, `answer(prompt)` is shown every unfinished line the command
    leaves on screen (a question waiting for a reply) and returns None (not a question), or (reply, close): the reply
    to type (None for none), and whether to close the input afterwards, so that any later question reads end of file."""
    output = CommandOutput(cmd, timeout, env, stdin=bool(answer))
    proc, pending = output.proc, b""
    state = {"last": "", "error": False}
    cause = FailureCause()

    def emit(line, suffix=""):
        if not READABLE_RE.search(CSI_RE.sub("", line)):
            return  # nothing readable: the ASCII-art banner of the official scripts, frames, blank lines
        shipper.write(f"{prefix}{line}\x1b[0m{suffix}\n")
        state["last"] = CSI_RE.sub("", line).strip()
        cause.feed(state["last"])
        state["error"] = state["error"] or "[ERROR]" in line

    try:
        for chunk in output:
            *lines, pending = (pending + chunk).split(b"\n")
            for raw in lines:
                emit(clean_line(raw.decode("utf-8", "replace")))
            if answer is None:
                continue
            prompt = clean_line(pending.decode("utf-8", "replace"))
            reply = answer(CSI_RE.sub("", prompt).strip()) if prompt and not proc.stdin.closed else None
            if reply is None:
                continue
            text, close = reply
            emit(prompt, f" \x1b[36m[{'answered ' + text if text is not None else 'no answer'}]\x1b[0m")
            pending = b""
            try:
                if text is not None:
                    proc.stdin.write(text.encode() + b"\n")
                    proc.stdin.flush()
                if close:
                    proc.stdin.close()
            except OSError:
                pass   # the command already ended
        if pending:
            emit(clean_line(pending.decode("utf-8", "replace")))
        code = output.wait()
    finally:
        if proc.stdin and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
    if (code != 0 or state["error"]) and not output.timed_out and cause.text():
        state["last"] = cause.text()
        shipper.write(f"{prefix}\x1b[31;1mCause: {state['last']}\x1b[0m\n")
    return code, state["last"], state["error"]


def upgrade_step(ctid, shipper, autoremove=False):
    """Upgrade the system packages of one LXC (plain upgrade, never dist-upgrade); returns (ok, message, note).

    With `autoremove`, the packages nothing depends on any more are removed once the upgrade succeeded. A failure
    there is reported, but the upgrade remains a success."""
    code, last, _ = stream_process(in_container(ctid, ["sh", "-c", UPGRADE_SCRIPT], 1800),
                                   f"[CT {ctid}] ", shipper, 1800 + HOST_TIMEOUT_MARGIN)
    if code == 124:
        return False, "timed out after 30 minutes", "timed out after 30 minutes"
    message = last[:200]
    if code == 0 and autoremove:
        removal, _, _ = stream_process(in_container(ctid, ["sh", "-c", AUTOREMOVE_SCRIPT], 900),
                                       f"[CT {ctid}] ", shipper, 900 + HOST_TIMEOUT_MARGIN)
        if removal != 0:
            shipper.write(f"[CT {ctid}] The upgrade succeeded, but removing the unused packages failed\n")
            message = f"{last[:160]}, unused packages not removed"
    return code == 0, message, ""


def backup_actions(job):
    """The steps of a job that are backed up first. A job without the list (older service) backs up what it used to:
    applications and Docker stacks."""
    if "backup_actions" in job:
        return set(job["backup_actions"])
    return {"update_apps", "update_docker"} if job.get("backup") else set()


def upgrade_one(ctid, name, shipper, storage=None, autoremove=False):
    if storage and not backup_container(ctid, storage, shipper):
        ok, message, note = False, "backup failed: nothing was updated", "backup failed, nothing was updated"
    else:
        ok, message, note = upgrade_step(ctid, shipper, autoremove)
    finish(shipper, ctid, ok, note)
    return {"label": f"CT {ctid} {name}", "ok": ok, "message": message}


def upgrade_containers(ctids, config, shipper, backup=False, autoremove=False, snapshot=False):
    storage = config.get("backup_storage")
    if backup and not storage:
        return [{"label": "Backup", "ok": False, "message": "backup_storage is not set in the collector config"}]
    running = {int(c[0]): c[2] for c in list_containers() if c[1] == "running"}
    results, todo, skipped = [], [], []
    for ctid in ctids:
        if ctid in running:
            todo.append((ctid, running[ctid]))
        else:
            results.append({"label": f"CT {ctid}", "ok": False, "message": "container stopped or not found"})
            skipped.append(ctid)
    workers = int(config.get("upgrade_workers", 4))
    shipper.write(f"System update of {len(todo)} container(s), {workers} in parallel"
                  f"{', backing up first' if backup else ', no backup'}\n")
    for ctid in skipped:
        finish(shipper, ctid, False, "container stopped or not found")
    results += map_containers(lambda t: upgrade_one(*t, shipper, storage if backup else None, autoremove),
                              todo, workers, shipper, snapshot)
    return sorted(results, key=lambda r: r["label"])


SNAPSHOT_RE = re.compile(r"\blxcw_\d{14}\b")   # only the snapshots taken here: the user's own are never removed
SNAPSHOTS_KEPT = 2   # the one before the last update, and the one before that if a failed update was run again


def snapshot_container(ctid, shipper):
    """Proxmox snapshot of a container before touching it, then removal of the older ones taken here.

    Returns (ok, reason of the failure). A snapshot that cannot be removed is only reported."""
    prefix = f"[CT {ctid}] "
    name = f"lxcw_{datetime.now():%Y%m%d%H%M%S}"
    shipper.write(f"{prefix}Taking snapshot {name} before updating...\n")
    code, last, _ = stream_process(["pct", "snapshot", str(ctid), name, "--description", "lxc-update-watch: before an update"],
                                   prefix, shipper, 600)
    if code != 0:
        return False, "timed out after 10 minutes" if code == 124 else last or f"exit code {code}"
    _, listing = run(["pct", "listsnapshot", str(ctid)])
    for old in sorted(set(SNAPSHOT_RE.findall(listing)))[:-SNAPSHOTS_KEPT]:
        shipper.write(f"{prefix}Removing the old snapshot {old}\n")
        if stream_process(["pct", "delsnapshot", str(ctid), old], prefix, shipper, 600)[0] != 0:
            shipper.write(f"{prefix}Could not remove the snapshot {old}, remove it by hand\n")
    return True, ""


def map_containers(fn, todo, workers, shipper, snapshot=False):
    """Run fn((ctid, name, ...)) for every container, a few at a time. An exception in one container becomes a failed
    result for that container alone: the results of the others are kept.

    With `snapshot`, each container gets a Proxmox snapshot first; without it, nothing is updated there."""
    def safe(item):
        ctid, name = item[:2]
        try:
            if snapshot:
                ok, reason = snapshot_container(ctid, shipper)
                if not ok:
                    finish(shipper, ctid, False, "snapshot failed, nothing was updated")
                    return {"label": f"CT {ctid} {name}", "ok": False,
                            "message": f"snapshot failed, nothing was updated: {reason}"[:200]}
            return fn(item)
        except Exception as e:
            message = f"internal error: {e}"[:200]
            finish(shipper, ctid, False, message)
            return {"label": f"CT {ctid} {name}", "ok": False, "message": message}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(safe, todo))


NO_UPDATE_COMMAND = ("stopped, or no update command (neither created by a helper script nor running a "
                     "community-scripts add-on with an update)")


SCRIPT_UNAVAILABLE = "official script unavailable or rejected (see the console)"


def fetch_update_apps_script(ref="main"):
    return cached_fetch(f"https://raw.githubusercontent.com/{SCRIPTS_REPO}/{ref}/{UPDATE_APPS_PATH}", 3600)


def scripts_ref(config, shipper):
    """The branch, tag or commit of community-scripts the update scripts come from, or None if it is not valid."""
    ref = str(config.get("scripts_ref") or "main")
    if not re.fullmatch(r"[\w.-]+", ref):
        shipper.write(f"scripts_ref {ref!r} is not a valid branch, tag or commit\n")
        return None
    return ref


def official_update_script(config, shipper):
    """The official update script, downloaded from GitHub and run as root on the host: say exactly which one runs.

    `scripts_ref` (a commit, tag or branch of community-scripts, default main) pins the version, and
    `update_apps_sha256` refuses any other content. Returns None when it cannot be used."""
    ref = scripts_ref(config, shipper)
    if not ref:
        return None
    script = fetch_update_apps_script(ref)
    if not script:
        shipper.write(f"Could not download {UPDATE_APPS_PATH} at {ref} (network issue?)\n")
        return None
    digest = hashlib.sha256(script.encode()).hexdigest()
    shipper.write(f"Official script {SCRIPTS_REPO}/{UPDATE_APPS_PATH} at {ref}, sha256 {digest}\n")
    expected = str(config.get("update_apps_sha256") or "").strip().lower()
    if expected and expected != digest:
        shipper.write(f"Refused: update_apps_sha256 in the collector config is {expected}\n")
        return None
    return script


def apps_step(ctid, script, backup_storage, shipper):
    """Run the official update script for one LXC; returns (ok, message, note).

    The script makes the backup itself when `backup_storage` is given, hence the longer limit."""
    minutes = 150 if backup_storage else 60
    env = {**os.environ, "TERM": "xterm", "var_container": str(ctid), "var_unattended": "yes",
           "var_skip_confirm": "yes", "var_continue_on_error": "yes", "var_auto_reboot": "no",
           "var_backup": "yes" if backup_storage else "no"}
    if backup_storage:
        env["var_backup_storage"] = backup_storage
    code, last, saw_error = stream_process(["bash", "-c", script], f"[CT {ctid}] ", shipper, minutes * 60, env)
    if code == 124:
        return False, f"timed out after {minutes} minutes", f"timed out after {minutes} minutes"
    ok = code == 0 and not saw_error
    return ok, (last if ok else (last or f"exit code {code}"))[:200], ""


# ---------------------------------------------------------------- community-scripts add-ons

ADDON_TIMEOUT = 1800
ADDON_CHOICE_RE = re.compile(r"update\s*\(1\).*uninstall\s*\(2\)", re.IGNORECASE)   # "Update (1), Uninstall (2), ..."
ADDON_YES_NO_RE = re.compile(r"[(<\[]\s*y\s*/\s*n\s*[)>\]]", re.IGNORECASE)          # (y/N), <y/N>, [y/n]
ADDON_PROMPT_RE = re.compile(r"(?:[)>\]]|:)\s*:?\s*$")                              # any other question


def addon_answerer():
    """Replies to the questions of an add-on script, the way someone who only wants the update would.

    "Uninstall?" (the script asks it first) gets no, "Update?" gets yes and the "Update (1), Uninstall (2), Cancel
    (3)" menu gets 1; the input is then closed. Any other question (a port, a password, removing a legacy install)
    is not answered: the input is closed, so the script reads end of file and stops instead of guessing."""
    noes = []

    def answer(prompt):
        if ADDON_CHOICE_RE.search(prompt):
            return "1", True
        if ADDON_YES_NO_RE.search(prompt):
            if re.search(r"uninstall|remove|delete", prompt, re.IGNORECASE):
                noes.append(prompt)
                return ("n", False) if len(noes) <= 3 else (None, True)
            if re.search(r"\bupdate\b", prompt, re.IGNORECASE):
                return "y", True
            return None, True
        return (None, True) if ADDON_PROMPT_RE.search(prompt) else None

    return answer


def addon_app(ctid, name, config, cache):
    """The add-on application found in a container by the automatic detection, or None."""
    if str(ctid) in config.get("apps", {}) or not config.get("auto_apps", True):
        return None   # a manual entry: whatever the name says, the detection is not what the page shows
    app = auto_app_status(str(ctid), name, config, cache)
    return app if app and app.get("addon") and re.fullmatch(r"[\w.-]+", app["addon"]) else None


def addon_script(slug, config, shipper):
    """The add-on script, downloaded from GitHub (same `scripts_ref` as update-apps.sh) to run as root in a container.

    `addon_sha256` ({"<add-on>": "<sha256>"}) pins one; with `update_apps_sha256` set, an add-on must be pinned too."""
    ref = scripts_ref(config, shipper)
    if not ref:
        return None
    path = f"tools/addon/{slug}.sh"
    script = cached_fetch(f"https://raw.githubusercontent.com/{SCRIPTS_REPO}/{ref}/{path}", 3600)
    if not script:
        shipper.write(f"Could not download {path} at {ref} (network issue?)\n")
        return None
    digest = hashlib.sha256(script.encode()).hexdigest()
    shipper.write(f"Add-on script {SCRIPTS_REPO}/{path} at {ref}, sha256 {digest}\n")
    expected = str((config.get("addon_sha256") or {}).get(slug) or "").strip().lower()
    if expected and expected != digest:
        shipper.write(f"Refused: addon_sha256.{slug} in the collector config is {expected}\n")
        return None
    if not expected and config.get("update_apps_sha256"):
        shipper.write(f"Refused: update_apps_sha256 pins the official script, pin this one too with "
                      f"addon_sha256.{slug}\n")
        return None
    return script


def addon_step(ctid, name, config, shipper, storage=None):
    """Update the add-on of one LXC by running its script inside the container; returns (ok, message, note).

    The container is backed up first when `storage` is given. The installed version is read again afterwards: an
    exit code of 0 is not enough, the script also exits with 0 when it skips the update."""
    prefix = f"[CT {ctid}] "
    app = addon_app(ctid, name, config, {})
    if not app:
        return False, NO_UPDATE_COMMAND, NO_UPDATE_COMMAND
    if not app.get("update"):
        return True, f"{app['name']} {app.get('installed', '?')}: already up to date", ""
    script = addon_script(app["addon"], config, shipper)
    if not script:
        return False, "add-on script unavailable or rejected (see the console)", ""
    if storage and not backup_container(ctid, storage, shipper):
        return False, "backup failed: nothing was updated", "backup failed, nothing was updated"
    shipper.write(f"{prefix}Add-on {app['addon']}: {app['name']} {app['installed']} -> {app['latest']}, "
                  f"run inside the container (Uninstall? no, Update? yes, any other question: no answer)\n")
    code, last, saw_error = stream_process(
        in_container(ctid, ["env", "HOME=/root", "TERM=xterm", "bash", "-c", script], ADDON_TIMEOUT),
        prefix, shipper, ADDON_TIMEOUT + HOST_TIMEOUT_MARGIN, answer=addon_answerer())
    if code == 124:
        return False, "timed out after 30 minutes", "timed out after 30 minutes"
    if code != 0 or saw_error:
        return False, (last or f"exit code {code}")[:200], ""
    after = addon_app(ctid, name, config, {})
    if not after or after.get("update"):
        found = after.get("installed", "?") if after else "nothing"
        message = f"{found} installed, {app['latest']} expected: the add-on script did not update it (see the console)"
        return False, message[:200], message
    return True, f"{after['name']} {after.get('installed', '?')}"[:200], ""


def update_apps(job, config, shipper):
    """Run the official "PVE LXC Apps Update" script without interaction, one instance per container. A container
    without the `update` command of a helper script runs the script of its add-on instead, if one was detected."""
    storage = config.get("backup_storage")
    backup = "update_apps" in backup_actions(job)
    if backup and not storage:
        return [{"label": "Backup", "ok": False, "message": "backup_storage is not set in the collector config"}]
    running = {int(c[0]): c[2] for c in list_containers() if c[1] == "running"}
    results, todo, skipped = [], [], []
    for ctid in job["ctids"]:
        if ctid not in running:
            results.append({"label": f"CT {ctid}", "ok": False, "message": NO_UPDATE_COMMAND})
            skipped.append(ctid)
        else:
            official = pct_exec(ctid, "test -f /usr/bin/update")[0] == 0
            todo.append((ctid, running[ctid], official))
    script = official_update_script(config, shipper) if any(item[2] for item in todo) else None
    workers = int(config.get("app_update_workers", 2))
    backup_note = f", backing up to {storage} first" if backup else ", no backup"
    shipper.write(f"Application update of {len(todo)} container(s) with the official script or their add-on script "
                  f"({workers} in parallel{backup_note})\n")
    for ctid in skipped:
        finish(shipper, ctid, False, NO_UPDATE_COMMAND)

    def one(item):
        ctid, name, official = item
        if not official:
            ok, message, note = addon_step(ctid, name, config, shipper, storage if backup else None)
        elif not script:
            ok, message, note = False, SCRIPT_UNAVAILABLE, ""
        else:
            ok, message, note = apps_step(ctid, script, storage if backup else None, shipper)
        finish(shipper, ctid, ok, note)
        return {"label": f"CT {ctid} {name}", "ok": ok, "message": message}

    results += map_containers(one, todo, workers, shipper, bool(job.get("snapshot")))
    return sorted(results, key=lambda r: r["label"])


# ---------------------------------------------------------------- Docker stacks

# One line per running container: <compose project>|<working dir>|<compose files>|<name>|<image>. Docker Compose
# records the first three as labels on every container it creates, which is how a stack is found again.
DOCKER_INVENTORY_SCRIPT = (
    "command -v docker >/dev/null 2>&1 || { echo NODOCKER; exit 0; }; "
    "for id in $(docker ps -q); do docker inspect --format "
    "'{{index .Config.Labels \"com.docker.compose.project\"}}|"
    "{{index .Config.Labels \"com.docker.compose.project.working_dir\"}}|"
    "{{index .Config.Labels \"com.docker.compose.project.config_files\"}}|"
    "{{.Name}}|{{.Config.Image}}' \"$id\"; done"
)


def parse_docker_inventory(text):
    """Split the running containers of an LXC into Compose stacks and containers started another way.

    Returns (stacks, unmanaged), or None when Docker is not installed."""
    if text.strip() == "NODOCKER":
        return None
    stacks, unmanaged = {}, []
    for line in text.splitlines():
        parts = line.split("|", 4)
        if len(parts) != 5:
            continue
        project, workdir, files, name, image = parts
        name = name.lstrip("/")
        if project and files:
            stack = stacks.setdefault((project, workdir, files), {"containers": [], "images": []})
            stack["containers"].append(name)
            if image not in stack["images"]:
                stack["images"].append(image)
        else:
            unmanaged.append(f"{name} ({image})")
    return ([{"project": key[0], "workdir": key[1], "files": key[2], **stack}
             for key, stack in stacks.items()], unmanaged)


IMAGE_REF = re.compile(r"^[A-Za-z0-9._/:-]+$")   # an image reference safe to put in a sed expression
BACKUP_SUFFIX = ".lxc-update-watch.bak"


def tag_bumps(images, auth, cache):
    """(running image, image with the newest tag of the same major version) of the images of a stack that have one."""
    bumps = []
    for image in images:
        parsed = parse_image(image) if IMAGE_REF.match(image) else None
        if not parsed or not VERSION_TAG.match(parsed[2]):
            continue
        registry, repo, tag, name = parsed
        target = newer_tag(tag, registry_tags(registry, repo, auth, cache), same_major=True)
        if target:
            bumps.append((image, f"{name}:{target}"))
    return bumps


def bump_script(files, bumps):
    """Shell lines that write the new tags in the compose files (`image: <old>` lines only), after a copy of each."""
    if not bumps:
        return ""
    quoted = " ".join(shlex.quote(f) for f in files)
    lines = "".join(f"cp -p {shlex.quote(f)} {shlex.quote(f + BACKUP_SUFFIX)} || exit 4\n" for f in files)
    for old, new in bumps:
        ere = old.replace(".", "\\.")
        find = f"^[[:space:]]*image:[[:space:]]*[\"']?{ere}[\"']?([[:space:]]|$)"
        replace = f"s|^([[:space:]]*image:[[:space:]]*[\"']?){ere}([\"']?([[:space:]].*)?)$|\\1{new}\\2|"
        lines += (f"if grep -Eq {shlex.quote(find)} {quoted}; then sed -E -i {shlex.quote(replace)} {quoted} && "
                  f"echo {shlex.quote(f'tag: {old} -> {new}')}; "
                  f"else echo {shlex.quote(f'{old}: not written as is in the compose files, change its tag by hand')}"
                  f"; fi\n")
    return lines


def compose_script(stack, bumps=()):
    """Shell script run inside the LXC: check the files, write the newer tags if any, download the new images,
    recreate what changed. If that fails, the compose files are put back as they were."""
    files = [f for f in stack["files"].split(",") if f]
    options = f"--project-directory {shlex.quote(stack['workdir'])} -p {shlex.quote(stack['project'])} " + \
              " ".join(f"-f {shlex.quote(f)}" for f in files)
    checks = "".join(f"[ -f {shlex.quote(f)} ] || {{ echo 'compose file not found: '{shlex.quote(f)}; exit 3; }}\n"
                     for f in files)
    run = f"$C {options} pull && $C {options} up -d"
    if bumps:
        restore = "; ".join(f"mv -f {shlex.quote(f + BACKUP_SUFFIX)} {shlex.quote(f)}" for f in files)
        run = f"{run} || {{ code=$?; {restore}; echo 'compose files restored'; exit $code; }}"
    return ('if docker compose version >/dev/null 2>&1; then C="docker compose"; else C=docker-compose; fi\n'
            f"{checks}{bump_script(files, bumps)}{run}\n")


def backup_container(ctid, storage, shipper):
    """vzdump of the whole container before touching it (the same command as the official update script)."""
    shipper.write(f"[CT {ctid}] Backing up to {storage} before updating...\n")
    code, _, _ = stream_process(["vzdump", str(ctid), "--compress", "zstd", "--storage", storage,
                                 "--notes-template", "{{guestname}} - lxc-update-watch backup"],
                                f"[CT {ctid}] ", shipper, 7200)
    return code == 0


def docker_step(ctid, job, shipper, config=None):
    """docker compose pull, then up -d, for every Compose stack of one LXC, then remove the old images. A versioned
    tag with a newer release of the same major version is written in the compose file first, except in a container
    of a helper script, whose `update` command decides the version.

    Returns (ok, message, note)."""
    prefix = f"[CT {ctid}] "
    inventory = parse_docker_inventory(pct_exec(ctid, DOCKER_INVENTORY_SCRIPT, timeout=60)[1])
    if inventory is None:
        return False, "Docker is not installed in this container", "Docker is not installed"
    stacks, unmanaged = inventory
    if unmanaged:
        shipper.write(f"{prefix}Not managed by Docker Compose, update them by hand: {', '.join(unmanaged)}\n")
    if not stacks:
        return False, "no running Docker Compose stack found", "no running Docker Compose stack found"

    new_tags = pct_exec(ctid, "test -f /usr/bin/update")[0] != 0
    auth, cache = (config or {}).get("registry_auth", {}), {}
    failed = []
    for stack in stacks:
        shipper.write(f"{prefix}== stack {stack['project']} ({', '.join(stack['containers'])}) ==\n")
        bumps = tag_bumps(stack.get("images", []), auth, cache) if new_tags else []
        code, last, _ = stream_process(in_container(ctid, ["sh", "-c", compose_script(stack, bumps)], 3600),
                                       prefix, shipper, 3600 + HOST_TIMEOUT_MARGIN)
        if code != 0:
            known = any(last.startswith(phrase) for _, phrase in FAILURE_CAUSES)
            failed.append(f"{stack['project']}: {last}" if known else stack["project"])
            shipper.write(f"{prefix}stack {stack['project']} failed (exit code {code})\n")
    if failed:
        return False, f"failed: {', '.join(failed)}"[:200], "old images kept" if job.get("cleanup") else ""

    summary = f"{len(stacks)} stack(s) updated"
    if job.get("cleanup"):  # only dangling images: the ones the pull left without a name and nothing uses
        code, last, _ = stream_process(in_container(ctid, ["docker", "image", "prune", "-f"], 900),
                                       prefix, shipper, 900 + HOST_TIMEOUT_MARGIN)
        summary += f", {last}" if code == 0 and last else ", image cleanup failed" if code else ""
    if unmanaged:
        summary += f"; {len(unmanaged)} container(s) not managed by Compose"
    return True, summary[:200], ""


def update_docker_one(ctid, name, job, config, shipper):
    """Back up if asked, then update the Docker stacks of one LXC."""
    if "update_docker" in backup_actions(job) and not backup_container(ctid, config.get("backup_storage"), shipper):
        ok, message, note = False, "backup failed: nothing was updated", "backup failed, nothing was updated"
    else:
        ok, message, note = docker_step(ctid, job, shipper, config)
    finish(shipper, ctid, ok, note)
    return {"label": f"CT {ctid} {name}", "ok": ok, "message": message}


def update_docker(job, config, shipper):
    """Update the Docker Compose stacks of the containers of a job, a few containers at a time."""
    if "update_docker" in backup_actions(job) and not config.get("backup_storage"):
        return [{"label": "Backup", "ok": False, "message": "backup_storage is not set in the collector config"}]
    running = {int(c[0]): c[2] for c in list_containers() if c[1] == "running"}
    results, todo = [], []
    for ctid in job["ctids"]:
        if ctid in running:
            todo.append((ctid, running[ctid]))
        else:
            results.append({"label": f"CT {ctid}", "ok": False, "message": "container stopped or not found"})
    workers = int(config.get("docker_update_workers", 2))
    notes = [f"{workers} in parallel", "backup first" if "update_docker" in backup_actions(job) else "no backup",
             "old images removed afterwards" if job.get("cleanup") else "old images kept"]
    shipper.write(f"Docker stack update of {len(todo)} container(s) ({', '.join(notes)})\n")
    for ctid in [r for r in job["ctids"] if r not in running]:
        finish(shipper, ctid, False, "container stopped or not found")
    results += map_containers(lambda item: update_docker_one(*item, job, config, shipper), todo, workers, shipper,
                              bool(job.get("snapshot")))
    return sorted(results, key=lambda r: r["label"])


def upgrade_host(job, config, shipper):
    """apt-get dist-upgrade on the Proxmox host, like the Upgrade button of the node's Updates panel.

    Refused when a new kernel is included (it needs a reboot someone should watch) or when the config forbids it."""
    label = "Proxmox host"
    if not config.get("allow_host_upgrade", True):
        return [{"label": label, "ok": False, "message": "allow_host_upgrade is false in the collector config"}]
    # Refresh the lists first, like the Refresh button of the Updates panel: lists up to a day old can point to
    # package versions the mirror no longer has. A repository that fails (an enterprise repository without a
    # subscription, a mirror down) is not a reason to stop: the upgrade then works with the lists it has.
    shipper.write("[PVE] Refreshing the package lists (apt-get update)\n")
    code, out = run(["env", "LC_ALL=C", "apt-get", "-o", "APT::Update::Error-Mode=any", "update"], timeout=600, errors=True)
    if code != 0:
        problems = [line for line in out.splitlines() if line.startswith(("E:", "W:", "Err:"))][-3:]
        shipper.write("[PVE] apt-get update reported errors, continuing with the lists as they are"
                      + "".join(f"\n[PVE]   {line}" for line in problems) + "\n")
    current = host_updates()   # read again: the list may have changed since the page was built, kernel included
    if "error" in current:
        return [{"label": label, "ok": False, "message": "could not read the host updates (apt-get failed)"}]
    if not current["count"]:
        return [{"label": label, "ok": True, "message": "already up to date"}]
    if current["kernel"]:
        message = "a new kernel is included: upgrade from the Proxmox interface, then reboot"
        shipper.write(f"[PVE] {message}\n")
        return [{"label": label, "ok": False, "message": message}]
    shipper.write(f"Upgrading {current['count']} package(s) on the Proxmox host\n")
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive", "LC_ALL": "C"}
    code, last, _ = stream_process(
        ["apt-get", "-y", "-o", "Dpkg::Options::=--force-confold", "-o", "Dpkg::Options::=--force-confdef",
         "dist-upgrade"], "[PVE] ", shipper, 3600, env)
    if code == 124:
        return [{"label": label, "ok": False, "message": "timed out after one hour"}]
    return [{"label": label, "ok": code == 0,
             "message": f"{current['count']} package(s) upgraded" if code == 0 else (last or f"exit code {code}")[:200]}]


def send_host_updates(config):
    """Send the service the host's new list of updates alone, once the host is upgraded."""
    try:
        server_call(config, "POST", "/api/report/host",
                    {**host_updates(), "allowed": bool(config.get("allow_host_upgrade", True))}, timeout=30)
    except (OSError, ValueError):   # the page keeps the previous list until the next check
        pass


# ---------------------------------------------------------------- several updates in one job

CHAIN_ORDER = ("upgrade_os", "update_apps", "update_docker")  # base system first, then the application, then its images
CHAIN_NAMES = {"upgrade_os": "system", "update_apps": "applications", "update_docker": "Docker stacks"}
CHAIN_WORKERS = {"upgrade_os": ("upgrade_workers", 4), "update_apps": ("app_update_workers", 2),
                 "update_docker": ("docker_update_workers", 2)}


def update_chain(job, config, shipper):
    """Run several updates in one job: containers in parallel, the steps of each container one after the other.

    job["actions"] lists the steps and job["targets"] the containers of each. A container is backed up once, right
    before its first step that is backed up, and stops at its first failed step; the other containers carry on."""
    actions = [a for a in CHAIN_ORDER if a in job.get("actions", [])]
    targets = {a: {int(c) for c in job.get("targets", {}).get(a, [])} for a in actions}
    storage = config.get("backup_storage")
    backed = backup_actions(job) & set(actions)
    if backed and not storage:
        return [{"label": "Backup", "ok": False, "message": "backup_storage is not set in the collector config"}]
    script = official_update_script(config, shipper) if "update_apps" in actions else None
    running = {int(c[0]): c[2] for c in list_containers() if c[1] == "running"}
    results, todo = [], []
    for ctid in sorted(set().union(*targets.values())):
        if ctid in running:
            todo.append((ctid, running[ctid]))
        else:
            results.append({"label": f"CT {ctid}", "ok": False, "message": "container stopped or not found"})
            finish(shipper, ctid, False, "container stopped or not found")
    workers = max(1, min(int(config.get(CHAIN_WORKERS[a][0], CHAIN_WORKERS[a][1])) for a in actions))
    shipper.write(f"Update of {len(todo)} container(s): {' then '.join(CHAIN_NAMES[a] for a in actions)} "
                  f"({workers} in parallel, "
                  f"{'backup before ' + ', '.join(CHAIN_NAMES[a] for a in actions if a in backed) if backed else 'no backup'})\n")

    def run_step(action, ctid, name):
        if action == "upgrade_os":
            return upgrade_step(ctid, shipper, bool(job.get("autoremove")))
        if action == "update_apps":
            # The backup, if any, was made before the first backed up step.
            if pct_exec(ctid, "test -f /usr/bin/update")[0] != 0:
                return addon_step(ctid, name, config, shipper)
            if not script:
                return False, SCRIPT_UNAVAILABLE, ""
            return apps_step(ctid, script, None, shipper)
        return docker_step(ctid, job, shipper, config)

    def one(item):
        ctid, name = item
        label, prefix, done, backed_up = f"CT {ctid} {name}", f"[CT {ctid}] ", [], False
        mine = [a for a in actions if ctid in targets[a]]
        for index, action in enumerate(mine):
            if action in backed and not backed_up:
                if not backup_container(ctid, storage, shipper):
                    note = "nothing more was updated" if done else "nothing was updated"
                    finish(shipper, ctid, False, f"backup failed, {note}")
                    done.append(f"backup failed: {note}")
                    return {"label": label, "ok": False, "message": "; ".join(done)[:200]}
                backed_up = True
            shipper.write(f"{prefix}== {CHAIN_NAMES[action]} ==\n")
            ok, message, note = run_step(action, ctid, name)
            done.append(f"{CHAIN_NAMES[action]}: {message or ('ok' if ok else 'failed')}")
            if not ok:
                later = [CHAIN_NAMES[a] for a in mine[index + 1:]]
                if later:
                    done.append(f"not run: {', '.join(later)}")
                    shipper.write(f"{prefix}Stopped after the {CHAIN_NAMES[action]} failure, not run: {', '.join(later)}\n")
                finish(shipper, ctid, False, note)
                return {"label": label, "ok": False, "message": "; ".join(done)[:200]}
        finish(shipper, ctid, True)
        return {"label": label, "ok": True, "message": "; ".join(done)[:200]}

    results += map_containers(one, todo, workers, shipper, bool(job.get("snapshot")))
    return sorted(results, key=lambda r: r["label"])


def server_tls(config):
    """TLS context for an https server_url: the system's CAs, or `server_ca_file` (a self-signed certificate or a
    private CA, in PEM). None for http, where nothing is encrypted and the token travels in clear text."""
    ca_file = config.get("server_ca_file")
    return ssl.create_default_context(cafile=ca_file) if ca_file else None


def server_call(config, method, path, body=None, timeout=15):
    req = urllib.request.Request(
        config["server_url"].rstrip("/") + path,
        data=json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None),
        method=method,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {config['token']}",
                 "X-Collector-Version": VERSION},  # lets the page tell which collector is installed right now
    )
    with urllib.request.urlopen(req, timeout=timeout, context=server_tls(config)) as resp:
        return json.load(resp)


def run_job(config, job):
    server_call(config, "POST", f"/api/jobs/{job['id']}/start")
    shipper = LogShipper(config, job["id"])
    try:
        if job["action"] == "upgrade_os":
            results = upgrade_containers(job["ctids"], config, shipper, "upgrade_os" in backup_actions(job),
                                         bool(job.get("autoremove")), bool(job.get("snapshot")))
        elif job["action"] == "update_apps":
            results = update_apps(job, config, shipper)
        elif job["action"] == "update_docker":
            results = update_docker(job, config, shipper)
        elif job["action"] == "upgrade_host":
            results = upgrade_host(job, config, shipper)
            send_host_updates(config)   # only the host changed: no need to check every container again
        elif job["action"] == "update_chain":
            results = update_chain(job, config, shipper)
        else:
            results = [{"label": job["action"], "ok": False, "message": "unknown action"}]
    except Exception as e:  # the job must always finish on the service side
        results = [{"label": job["action"], "ok": False, "message": str(e)[:200]}]
    failed = sum(1 for r in results if not r["ok"])
    shipper.write(f"\n== Done: {len(results) - failed} succeeded, {failed} failed ==\n")
    shipper.close()
    send_result(config, job["id"], results)
    notify_failures(config, results)


def notify_failures(config, results):
    """Tell `notify_url` which updates of a job failed; nothing is sent when everything succeeded.

    The body is plain text with the title in a header (what ntfy expects), or {"title", "message"} with
    `notify_format` "json" (Gotify, a Home Assistant webhook...). A notification that cannot be sent is only printed:
    the URL is left out because it may hold a secret."""
    url, failed = config.get("notify_url"), [r for r in results if not r["ok"]]
    if not url or not failed:
        return
    title = f"lxc-update-watch: {len(failed)} update(s) failed on {socket.gethostname()}"
    message = "\n".join(f"{r['label']}: {r['message']}" for r in failed)
    headers = {"User-Agent": USER_AGENT}
    if config.get("notify_token"):
        headers["Authorization"] = f"Bearer {config['notify_token']}"
    if config.get("notify_format") == "json":
        headers["Content-Type"], body = "application/json", json.dumps({"title": title, "message": message})
    else:
        headers.update({"Content-Type": "text/plain; charset=utf-8", "Title": title})
        body = message
    try:
        if not str(url).startswith(("http://", "https://")):
            raise ValueError("notify_url must start with http:// or https://")
        with urllib.request.urlopen(urllib.request.Request(url, body.encode(), headers), timeout=15):
            pass
    except urllib.error.HTTPError as e:
        print(f"Could not send the notification: HTTP {e.code}", file=sys.stderr)
    except (OSError, ValueError, http.client.HTTPException) as e:
        print(f"Could not send the notification: {type(e).__name__}", file=sys.stderr)


RESULT_RETRY_DELAYS = (5, 15, 30, 60)


def send_result(config, job_id, results):
    """Deliver the results of a job, retrying for about two minutes: without them the page would wait until the
    service gives up on the job."""
    for delay in RESULT_RETRY_DELAYS + (None,):
        try:
            server_call(config, "POST", f"/api/jobs/{job_id}/result", {"results": results}, timeout=30)
            return True
        except (OSError, ValueError) as e:
            if delay is None:
                print(f"Could not send the result of job {job_id}: {e}", file=sys.stderr)
                return False
            time.sleep(delay)


# ---------------------------------------------------------------- entry point

def handle_requests(config):
    """Run the job requested from the web page, if any. Returns (whether a check must follow, the containers to check
    or None for all of them).

    The service asks for that check itself (a refresh request) when it records an update, so that the page shows
    the new state of the containers concerned."""
    try:
        pending = server_call(config, "GET", "/api/jobs/pending", timeout=10)
    except (OSError, ValueError):  # unreachable service, dropped connection, reply that is not JSON
        return False, None
    if pending.get("job"):
        run_job(config, pending["job"])
    return bool(pending.get("refresh")), pending.get("refresh_ctids")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--dry-run", action="store_true", help="print the JSON report without sending it")
    parser.add_argument("--if-requested", action="store_true",
                        help="only act if the web page requested a check or an action")
    args = parser.parse_args()

    if run(["which", "pct"])[0] != 0:
        sys.exit("pct not found: run this on the Proxmox host.")
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            config = json.load(f)
    except FileNotFoundError:
        config = {}
        if not args.dry_run:
            sys.exit(f"Config file not found: {CONFIG_PATH}")
    if not args.dry_run and not args.if_requested and not config.get("server_url", "").startswith("https://"):
        # Once a day (the full check), not every minute: the poll would fill the journal.
        print("Note: server_url is not https, the token and the reports travel in clear text "
              "(see 'Encrypting the traffic' in docs/security.md).", file=sys.stderr)

    only = None   # the containers to check again after an update; None: all of them
    if args.if_requested:
        wanted, only = handle_requests(config)
        if not wanted:
            return

    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cache = {}
    try:
        to_check = list_containers()
    except RuntimeError as e:   # the page keeps its last report
        sys.exit(f"Check abandoned: {e}")
    if only is not None:
        to_check = [entry for entry in to_check if int(entry[0]) in only]
    progress = None if args.dry_run else ProgressReporter(config, started_at)
    if progress:
        progress.event(type="start", containers=[{"ctid": int(c[0]), "name": c[2], "status": c[1]} for c in to_check])
    with ThreadPoolExecutor(max_workers=4) as pool:
        containers = list(pool.map(lambda e: safe_collect_one(e, config, cache, progress), to_check))
    if progress:
        progress.close()  # every event must be delivered before the report ends the live view
    containers.sort(key=lambda c: c["ctid"])
    report = {
        "host": socket.gethostname(),
        "collector_version": VERSION,
        "started_at": started_at,
        "backup_storage": config.get("backup_storage") or None,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "containers": containers,
    }
    if only is None:
        report["host_updates"] = {**host_updates(), "allowed": bool(config.get("allow_host_upgrade", True))}
    else:
        report["partial"] = only   # the service keeps what it knows about the host and the other containers

    if args.dry_run:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return
    try:
        server_call(config, "POST", "/api/report", report, timeout=30)
    except (OSError, ValueError) as e:   # unreachable, refused (HTTPError is an OSError), or a reply that is not JSON
        sys.exit(f"Could not send the report: {e}")
    print(f"Report sent: {len(containers)} container(s).")


if __name__ == "__main__":
    main()

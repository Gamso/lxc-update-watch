"""Web service: receives the collector's reports and shows which LXC containers can be updated."""
import functools
import hmac
import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, abort, jsonify, make_response, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException

try:
    import fcntl
except ImportError:   # Windows (development only): the in-process lock is all there is
    fcntl = None

import auth
from i18n import COOKIE, LANGUAGE_NAMES, SUPPORTED, Translator, pick_language

STATE_FILE = Path(os.environ.get("LXC_WATCH_DATA", "data")) / "state.json"
REFRESH_FILE = STATE_FILE.with_name("refresh.json")
JOB_FILE = STATE_FILE.with_name("job.json")
LOG_FILE = STATE_FILE.with_name("job.log")
PROGRESS_FILE = STATE_FILE.with_name("progress.json")
COLLECTOR_FILE = STATE_FILE.with_name("collector.json")
HISTORY_FILE = STATE_FILE.with_name("history.json")
HIDDEN_FILE = STATE_FILE.with_name("hidden.json")      # notices the user has hidden
TOKEN = os.environ.get("LXC_WATCH_TOKEN", "")
# The updates the page can start: a full check of the containers follows, and a backup can be taken first.
CONTAINER_ACTIONS = ("upgrade_os", "update_apps", "update_docker")
JOB_ACTIONS = set(CONTAINER_ACTIONS) | {"upgrade_host"}
BACKUP_ACTIONS = ("update_apps", "update_docker")
LOG_MAX_BYTES = 1_000_000      # beyond it, only what tells how each container ended is kept
HISTORY_SHOWN = 20             # finished jobs listed in the History tab
HISTORY_KEPT = 50              # more are kept, so that a failure stays on its row after many updates of other containers
PROGRESS_MAX_AGE_S = 600       # a collection that sent nothing for this long is considered dead
CHECK_STEPS = ("system", "app", "docker")
JOB_MAX_AGE_H = 3
STALE_HOURS = 36
DISK_WARNING, DISK_CRITICAL = 85, 90      # percent used
LOW_SPACE_BYTES = 512 * 1024 ** 2         # with less free space, the page asks for a confirmation before an update
UPGRADABLE_OS = ("debian", "ubuntu", "alpine")
LANG_COOKIE_MAX_AGE = 365 * 24 * 3600


def read_version():
    try:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


VERSION = read_version()

app = Flask(__name__)

# Endpoints used by the collector (shared token): the optional OIDC login does not apply to them.
COLLECTOR_ENDPOINTS = {"api_report", "api_refresh_pending", "api_progress_post", "api_jobs_pending", "api_job_start",
                       "api_job_result", "api_job_log_append", "api_report_host"}
app.before_request(auth.guard)


# ---------------------------------------------------------------- storage

def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


STATE_LOCK = threading.Lock()


def serialized(view):
    """Run a view that reads then writes the state files alone.

    The state is a few JSON files changed in read-modify-write steps (a job, its log, the live progress). One lock
    per process covers threads; a lock file covers several gunicorn workers. Without both, two requests at the same
    moment could each overwrite the other's change."""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        with STATE_LOCK:
            if fcntl is None:
                return view(*args, **kwargs)
            lock_path = STATE_FILE.with_name(".lock")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with open(lock_path, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    return view(*args, **kwargs)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
    return wrapper


def load_state():
    return read_json(STATE_FILE)


def load_job():
    return read_json(JOB_FILE)


def refresh_request():
    """The pending refresh request: (time, containers to check again or None for all of them); (None, None) without one."""
    try:
        request_ = read_json(REFRESH_FILE)
        return datetime.fromisoformat(request_["requested_at"]), request_.get("ctids")
    except (TypeError, ValueError, KeyError):
        return None, None


def refresh_requested_at():
    return refresh_request()[0]


def request_refresh(ctids=None):
    """Ask for a check of these containers, or of everything: a full check already asked for covers the others."""
    requested, pending = refresh_request()
    if requested and pending is None:
        return
    if ctids is not None:
        ctids = sorted({*ctids, *(pending or [])})
    write_json(REFRESH_FILE, {"requested_at": now_iso(), "ctids": ctids})


def last_report(state):
    """Time of the last report, partial or not: the open pages reload when it changes."""
    return (state.get("rechecked_at") or state["checked_at"]) if state else None


def merge_partial(state, report):
    """The last full report with the containers of a partial one in place of the old ones (or gone, if Proxmox no longer
    has them). `checked_at` stays the time of the last full check."""
    replaced = {*report["partial"], *(ct["ctid"] for ct in report["containers"])}
    kept = [ct for ct in state["containers"] if ct["ctid"] not in replaced]
    changed = {key: report[key] for key in ("started_at", "collector_version", "backup_storage") if key in report}
    return {**state, **changed, "rechecked_at": report["checked_at"],
            "containers": sorted(kept + report["containers"], key=lambda ct: ct["ctid"])}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- authentication and errors

def note_collector():
    """Remember the version the collector announces in its requests: it tells which collector is installed now, which
    the last report cannot (it only changes at the next collection)."""
    version = request.headers.get("X-Collector-Version", "").strip()[:40]
    if version and (read_json(COLLECTOR_FILE) or {}).get("version") != version:
        write_json(COLLECTOR_FILE, {"version": version, "seen_at": now_iso()})


def installed_collector_version(state):
    seen = read_json(COLLECTOR_FILE) or {}
    return seen.get("version") or state.get("collector_version")


def api_error(status, code, message):
    """Abort with a JSON body: `message` is for humans and logs, `code` lets the page show a translated text."""
    abort(make_response(jsonify(error=message, code=code), status))


def same_secret(given, expected):
    return hmac.compare_digest(given.encode(), expected.encode())


def require_token():
    if not TOKEN:
        api_error(503, "token_not_set", "LXC_WATCH_TOKEN is not set")
    if not same_secret(request.headers.get("Authorization", ""), f"Bearer {TOKEN}"):
        api_error(401, "unauthorized", "invalid token")


SECURITY_HEADERS = {
    # The page starts updates as root with a single click: it must never be shown inside another site's frame,
    # where a visitor could be tricked into clicking its buttons (clickjacking).
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


@app.after_request
def security_headers(response):
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


@app.errorhandler(HTTPException)
def json_errors(error):
    if error.response is not None:
        return error.response
    if request.path.startswith("/api/"):
        return jsonify(error=error.description), error.code
    return error


# ---------------------------------------------------------------- jobs

def job_last_activity(job):
    """When the job last showed a sign of life: its request, its start, or the last output the collector sent.

    A long job (several backups, many containers) keeps writing to the console, so it is never mistaken for a
    stuck one; every command it runs has its own timeout, all shorter than JOB_MAX_AGE_H."""
    times = [datetime.fromisoformat(job[key]) for key in ("requested_at", "started_at") if job.get(key)]
    if job["status"] == "running":
        try:
            times.append(datetime.fromtimestamp(LOG_FILE.stat().st_mtime, timezone.utc))
        except OSError:
            pass
    return max(times)


def job_is_active(job):
    """A pending or running job blocks new requests, unless nothing happened for JOB_MAX_AGE_H (a stuck job)."""
    if not job or job["status"] not in ("pending", "running"):
        return False
    age = datetime.now(timezone.utc) - job_last_activity(job)
    return age.total_seconds() < JOB_MAX_AGE_H * 3600


def docker_updatable_containers(state):
    """Running containers with at least one Docker image the Docker update brings: its tag points to a newer image
    (`docker compose pull`), or a newer tag of the same major version exists (written in the compose file first)."""
    return [ct for ct in state["containers"]
            if ct["status"] == "running" and any(i.get("update") or i.get("update_tag") for i in remote_images(ct))]


def app_updatable_containers(state):
    """Containers whose application has an update AND that the collector can update: the `update` command of a helper
    script, or the script of a community-scripts add-on (run inside the container)."""
    return [ct for ct in state["containers"]
            if ct["status"] == "running" and (ct.get("app") or {}).get("update")
            and (ct.get("helper_script") or (ct.get("app") or {}).get("addon"))]


def upgradable_containers(state):
    return [ct for ct in state["containers"]
            if ct["status"] == "running" and ct.get("os") in UPGRADABLE_OS and (ct.get("os_updates") or 0) > 0]


CONTAINER_LISTS = {"upgrade_os": upgradable_containers, "update_apps": app_updatable_containers,
                   "update_docker": docker_updatable_containers}


def job_title(job, tr):
    """Name of a job in the page's language: one action, or the list of steps of a combined update."""
    if not job:
        return ""
    suffix = "_backup" if job.get("backup") else ""
    if job["action"] == "update_chain":
        steps = ", ".join(tr(f"chain_{action}") for action in job["actions"])
        return tr(f"job_update_chain{suffix}", steps=steps)
    return tr(f"job_{job['action']}{suffix}")


HISTORY_KEYS = ("id", "action", "actions", "targets", "ctids", "backup", "finished_at", "ok", "results")


def load_history():
    """The finished jobs, latest first, without their console output."""
    history = read_json(HISTORY_FILE)
    return history if isinstance(history, list) else []


def record_job(job):
    """Add a finished job to the history. The collector can deliver a result twice: the last one counts."""
    entry = {key: job[key] for key in HISTORY_KEYS if key in job}
    write_json(HISTORY_FILE, [entry, *(e for e in load_history() if e["id"] != job["id"])][:HISTORY_KEPT])


CT_LABEL_RE = re.compile(r"CT (\d+)\b")


def last_failure(ctid, actions, history):
    """The last failed update of a container, until the same types of update succeed: {"at", "message"}, or None.

    `actions` are the updates the container still needs: a failure of something it no longer needs is over."""
    remaining = set(actions)
    for job in history:
        result = next((r for r in job["results"] if (m := CT_LABEL_RE.match(r["label"])) and int(m[1]) == ctid), None)
        if not result:
            continue
        tried = {a for a, ctids in job["targets"].items() if ctid in ctids} if job.get("targets") else {job["action"]}
        if not result["ok"] and tried & remaining:
            return {"at": job["finished_at"], "message": result["message"]}
        if result["ok"]:
            remaining -= tried
    return None


def local_time(iso, fmt):
    return datetime.fromisoformat(iso).astimezone().strftime(fmt)


def failure_view(ct, actions, history, tr):
    failure = last_failure(ct["ctid"], actions, history)
    if not failure:
        return None
    return {"at": failure["at"], "day": local_time(failure["at"], tr("date_short")),
            "cause": tr.cause(failure["message"]), "message": tr.message(failure["message"])}


def history_view(history, tr):
    return [{"title": job_title(job, tr), "at": job["finished_at"], "date": local_time(job["finished_at"], tr("date_fmt")),
             "failed": [r for r in job["results"] if not r["ok"]], "passed": [r for r in job["results"] if r["ok"]]}
            for job in history[:HISTORY_SHOWN]]


def job_for_collector(job_id):
    job = load_job()
    if not job or job["id"] != job_id:
        api_error(404, "unknown_job", "unknown job")
    return job


# ---------------------------------------------------------------- page model

def system_badge(ct, tr):
    if ct["status"] != "running":
        return tr("b_stopped"), "n"
    n = ct.get("os_updates")
    if n is None:
        return tr("b_unknown"), "n"
    if n == 0:
        return tr("b_system_ok"), "s"
    return tr.plural("b_packages", n), "w"


def disk_of(ct):
    """The disk usage of a running container, or None (stopped, not read, or a report from an older collector)."""
    disk = ct.get("disk")
    if ct["status"] != "running" or not isinstance(disk, dict):
        return None
    return disk if all(isinstance(disk.get(k), int) for k in ("size", "free", "percent")) else None


def size_text(size, tr):
    mega = size / 1024 ** 2
    return tr("size_gb", n=f"{mega / 1024:.1f}") if mega >= 1024 else tr("size_mb", n=int(mega))


def disk_view(ct, tr):
    """The disk usage of a container, ready to display (kind: "n", "w" or "e"), or None."""
    disk = disk_of(ct)
    if not disk:
        return None
    kind = "e" if disk["percent"] >= DISK_CRITICAL else "w" if disk["percent"] >= DISK_WARNING else "n"
    title = tr("disk_free", free=size_text(disk["free"], tr), size=size_text(disk["size"], tr))
    text = tr("b_disk" if kind != "n" else "b_disk_ok", n=disk["percent"])
    return {"text": text, "kind": kind, "title": title, "percent": disk["percent"]}


def notices(state, tr):
    """The notices at the top of the page: [{"key", "text"}], hidden ones included.

    The key identifies what a notice says, values included and whatever the language: a hidden notice whose value
    changes has another key, so it is shown again."""
    found = []
    checked = datetime.fromisoformat(state["checked_at"])
    if datetime.now(timezone.utc) - checked > timedelta(hours=STALE_HOURS):
        found.append({"key": f"stale:{state['checked_at']}", "text": tr("stale", hours=STALE_HOURS)})
    full = [(disk["percent"], ct) for ct in state["containers"]
            if (disk := disk_of(ct)) and disk["percent"] >= DISK_WARNING]
    for percent, ct in sorted(full, key=lambda item: -item[0]):
        found.append({"key": f"disk:{ct['ctid']}:{percent}",
                      "text": tr("disk_full", ct=f"CT {ct['ctid']} {ct['name']} ({percent}%)")})
    collector = installed_collector_version(state)
    if collector and collector != VERSION:
        found.append({"key": f"version:{collector}:{VERSION}",
                      "text": tr("version_mismatch", collector=collector, server=VERSION)})
    return found


def hidden_notices():
    hidden = read_json(HIDDEN_FILE)
    return hidden if isinstance(hidden, list) else []


def row_filters(ct, disk):
    """The counters of the page a container belongs to: a click on one of them only shows its containers."""
    system, application, docker = pending_flags(ct)
    return [name for name, on in (("pending", system or application or docker), ("system", system),
                                  ("apps", application or docker), ("disk", disk and disk["kind"] != "n")) if on]


def low_space(ct, tr):
    """The container and its free space if it has too little left for an update, otherwise an empty text."""
    disk = disk_of(ct)
    if not disk or disk["free"] >= LOW_SPACE_BYTES:
        return ""
    return f"CT {ct['ctid']} {ct['name']} ({size_text(disk['free'], tr)})"


def remote_images(ct):
    """The Docker images of a container that come from a registry (not built locally)."""
    return [i for i in ct.get("docker") or [] if not i.get("local")]


def pending_flags(ct):
    """(system packages pending, application update pending, Docker images with an update or a newer tag)."""
    docker = [i for i in remote_images(ct) if i.get("update") or i.get("latest_tag")]
    return (ct.get("os_updates") or 0) > 0, bool((ct.get("app") or {}).get("update")), docker


def image_label(image):
    """'ghcr.io/o/app:1.2.1' -> 'app 1.2.1'; a mobile tag ('latest') shows the version label of the image if any."""
    name, tag = image["image"].split("@", 1)[0], "latest"
    if ":" in name.rsplit("/", 1)[-1]:
        name, tag = name.rsplit(":", 1)
    short = name.rsplit("/", 1)[-1]
    version = image.get("version")
    if version and not any(ch.isdigit() for ch in tag):
        return f"{short} {version}"
    return f"{short} {tag}"


def image_badge(image, tr):
    """(text, kind, title) of one Docker image of the application column; the title is the full image name."""
    label = image_label(image)
    if image.get("local"):
        return tr("b_image_local", image=label), "n", image["image"]
    if image.get("latest_tag"):
        return f"{label} → {image['latest_tag']}", "w", image["image"]
    if image.get("update"):
        return tr("b_image_new", image=label), "w", image["image"]
    if "error" in image:
        error = tr.error(image["error"])
        return tr("b_app_error", name=label, error=error), "n", f"{image['image']}: {error}"
    return label, "s", image["image"]


def app_badges(ct, tr, final=True):
    """Badges of the application column: the tracked application and/or the Docker images.

    With final=False (a check still running) a container without anything to show yet gets no badge,
    instead of the "not tracked" placeholder."""
    if ct["status"] != "running":
        return []
    if ct.get("error"):   # the collector could not check this container at all
        return [(tr("b_check_failed"), "n", tr("b_check_failed"))]
    badges = []
    app_info = ct.get("app")
    if app_info:
        if "error" in app_info:
            text, kind = tr("b_app_error", name=app_info["name"], error=tr.error(app_info["error"])), "n"
        elif app_info["update"]:
            text, kind = f"{app_info['name']} {app_info['installed']} → {app_info['latest']}", "w"
        else:
            text, kind = f"{app_info['name']} {app_info['installed']}", "s"
        badges.append((text, kind, text))
    badges += [image_badge(i, tr) for i in ct.get("docker") or []]
    if ct.get("docker_error"):
        text = tr("b_app_error", name="Docker", error=tr.error(ct["docker_error"]))
        badges.append((text, "n", text))
    if not badges and final:
        badges.append((tr("b_app_untracked"), "n", tr("b_app_untracked")))
    return badges


HOST_PACKAGES_SHOWN = 15


def host_view(state, tr):
    """The Proxmox host's own updates (what the node's Updates panel lists), ready to display; None if not reported."""
    host = state.get("host_updates")
    if not isinstance(host, dict):
        return None
    view = {"name": state.get("host", ""), "count": 0, "kind": "n", "badges": [], "groups": [], "kernel": False,
            "allowed": True, "error": ""}
    if "error" in host:
        return {**view, "text": tr("b_host_error"), "error": tr.error(host["error"])}
    packages = host.get("packages") or []
    view.update(count=host.get("count", len(packages)), kernel=bool(host.get("kernel")),
                allowed=bool(host.get("allowed", True)))
    if not view["count"]:
        return {**view, "text": tr("b_host_ok"), "kind": "s"}
    for origin in sorted({p["origin"] for p in packages}, key=lambda o: (o != "Proxmox", o)):
        lines = [f"{p['name']}  {p['current'] or '-'} \u2192 {p['new']}" for p in packages if p["origin"] == origin]
        view["groups"].append({"origin": origin, "n": len(lines), "lines": lines[:HOST_PACKAGES_SHOWN],
                               "more": max(len(lines) - HOST_PACKAGES_SHOWN, 0)})
        view["badges"].append((f"{origin} {len(lines)}", "n"))
    if view["kernel"]:
        view["badges"].append((tr("b_host_kernel"), "w"))
    return {**view, "text": tr.plural("b_packages", view["count"]), "kind": "w"}


def build_view(state, tr):
    rows, history = [], load_history()
    updatable = {action: {ct["ctid"] for ct in CONTAINER_LISTS[action](state)} for action in CONTAINER_ACTIONS}
    for ct in state["containers"]:
        app_info = ct.get("app") or {}
        images = remote_images(ct)
        sys_text, sys_kind = system_badge(ct, tr)
        disk = disk_view(ct, tr)
        actions = [action for action in CONTAINER_ACTIONS if ct["ctid"] in updatable[action]]
        sys_pending, app_pending, docker_pending = pending_flags(ct)
        rows.append({
            **ct,
            "packages": ct.get("packages") or [],
            "sys_text": sys_text, "sys_kind": sys_kind,
            "app_badges": app_badges(ct, tr), "disk_view": disk, "filters": row_filters(ct, disk),
            "actions": actions, "failure": failure_view(ct, actions, history, tr),
            "low": low_space(ct, tr),
            "pending": sys_pending or app_pending or bool(docker_pending),
            "sys_pending": sys_pending, "app_pending": app_pending,
            "docker_pending": docker_pending,
            "docker_rebuilt": [i for i in docker_pending if i.get("update")],
            "docker_newer": [i for i in docker_pending if i.get("latest_tag")],
            "docker_unchecked": [{"image": i["image"], "error": tr.error(i["error"])} for i in images if "error" in i],
            "update_cmd": app_info.get("update_cmd") or ("update" if ct.get("helper_script") else None),
        })
    pending = [r for r in rows if r["pending"]]
    others = [r for r in rows if not r["pending"]]
    running = [r for r in rows if r["status"] == "running"]
    checked = datetime.fromisoformat(state["checked_at"])
    hidden = hidden_notices()
    job = load_job()
    names = {ct["ctid"]: ct["name"] for ct in state["containers"]}
    return {
        "host": state.get("host", ""),
        "checked_raw": state["checked_at"],
        "last_report": last_report(state),
        "checked_at": checked.astimezone().strftime(tr("date_fmt")),
        "notices": [n for n in notices(state, tr) if n["key"] not in hidden],
        "refreshing": refresh_requested_at() is not None,
        "update_types": [{"action": action, "text": tr(f"type_{action}", n=len(updatable[action])),
                          "n": len(updatable[action])} for action in CONTAINER_ACTIONS],
        "backup_storage": state.get("backup_storage"),
        "history": history_view(history, tr),
        "job": job,
        "job_title": job_title(job, tr),
        "job_active": job_is_active(job),
        "job_containers": [{"ctid": ctid, "name": names.get(ctid, "")} for ctid in (job or {}).get("ctids", [])],
        "pending": pending,
        "others": others,
        "counters": [{"filter": name, "label": tr(f"m_{name}"), "n": sum(name in r["filters"] for r in rows),
                      "total": len(running) if name == "pending" else None} for name in ("pending", "system", "apps", "disk")],
        "host_updates": host_view(state, tr),
        "collector_version": installed_collector_version(state),
    }


def translator():
    return Translator(pick_language(request.cookies.get(COOKIE), request.accept_languages))


# ---------------------------------------------------------------- pages

@app.get("/")
def index():
    chosen = request.args.get("lang")
    if chosen in SUPPORTED:  # language switcher: remember the choice, then show the clean URL
        response = redirect(url_for("index"))
        response.set_cookie(COOKIE, chosen, max_age=LANG_COOKIE_MAX_AGE, samesite="Lax")
        return response
    tr = translator()
    state = load_state()
    return render_template("index.html", view=build_view(state, tr) if state else None, t=tr, lang=tr.lang,
                           languages=[(code, LANGUAGE_NAMES[code]) for code in SUPPORTED],
                           i18n=tr.browser_strings(), version=VERSION,
                           login=bool(app.config.get("OIDC")), user=auth.current_user(),
                           refreshing=refresh_requested_at() is not None)


@app.get("/healthz")
def healthz():
    return "ok"


# ---------------------------------------------------------------- optional OIDC login

def login_enabled_or_404():
    if not app.config.get("OIDC"):
        abort(404)


def login_error(denied):
    tr = translator()
    text = tr("login_denied") if denied else tr("login_failed")
    return make_response(text + "\n", 403 if denied else 400, {"Content-Type": "text/plain; charset=utf-8"})


@app.get("/auth/login")
def oidc_login():
    login_enabled_or_404()
    return auth.login(app.config)


@app.get("/auth/callback")
def oidc_callback():
    login_enabled_or_404()
    user, error = auth.callback(app.config)
    if error:
        return login_error(error == "denied")
    return redirect(url_for("index"))


@app.post("/auth/logout")
def oidc_logout():
    login_enabled_or_404()
    session.clear()
    return redirect(url_for("oidc_logged_out"))


SIGNED_OUT_PAGE = """<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>:root{{--bg:#f6f6f4;--fg:#1c1c1a;--line:#e2e2dd;--card:#fff}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161615;--fg:#ececE8;--line:#34342f;--card:#1f1f1d}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:100vh}}
main{{text-align:center;padding:24px}}a{{display:inline-block;margin-top:12px;color:var(--fg);background:var(--card);
border:1px solid var(--line);border-radius:8px;padding:8px 16px;text-decoration:none}}</style></head>
<body><main><p>{message}</p><a href="{href}">{link}</a></main></body></html>
"""


@app.get("/auth/logged-out")
def oidc_logged_out():
    """Shown after signing out. Going straight back to the page would sign the user in again, because the identity
    provider keeps its own session."""
    login_enabled_or_404()
    tr = translator()
    return make_response(SIGNED_OUT_PAGE.format(lang=tr.lang, title=tr("page_title"), message=tr("signed_out"),
                                                href=url_for("oidc_login"), link=tr("sign_in_again")))


# ---------------------------------------------------------------- API: reports and refresh

@app.get("/api/state")
def api_state():
    state = load_state()
    if not state:
        api_error(404, "no_report", "no report received yet")
    return jsonify(state)


@app.get("/api/status")
def api_status():
    state = load_state()
    job = load_job()
    return jsonify(checked_at=state["checked_at"] if state else None, last_report=last_report(state),
                   refreshing=refresh_requested_at() is not None,
                   job=job["status"] if job else None, job_id=job["id"] if job else None, version=VERSION)


@app.post("/api/report")
@serialized
def api_report():
    require_token()
    note_collector()
    report = request.get_json(silent=True)
    if not isinstance(report, dict) or not isinstance(report.get("containers"), list) or "checked_at" not in report:
        api_error(400, "invalid_report", "invalid report")
    try:
        datetime.fromisoformat(report["checked_at"])
        started = datetime.fromisoformat(report.get("started_at", report["checked_at"]))
    except ValueError:
        api_error(400, "invalid_date", "invalid date")
    partial = report.get("partial")   # the containers a job has just updated, checked again alone
    if partial is not None:
        if not (isinstance(partial, list) and all(type(ctid) is int for ctid in partial)
                and all(isinstance(ct, dict) and type(ct.get("ctid")) is int for ct in report["containers"])):
            api_error(400, "invalid_report", "invalid report")
        state = load_state()
        if not state:   # nothing to complete: everything must be checked
            request_refresh()
            return jsonify(ok=True, containers=0)
        report = merge_partial(state, report)
    write_json(STATE_FILE, report)
    hidden = hidden_notices()
    if hidden:   # forget those that are over: the same notice coming back later is a new one
        current = {n["key"] for n in notices(report, translator())}
        write_json(HIDDEN_FILE, [key for key in hidden if key in current])
    PROGRESS_FILE.unlink(missing_ok=True)  # the collection is complete: the live view is over
    # A request made while the collector was running is not covered by this report and stays pending.
    requested, asked = refresh_request()
    covered = partial is None or (asked is not None and set(asked) <= set(partial))
    if requested and requested <= started and covered:
        REFRESH_FILE.unlink(missing_ok=True)
    return jsonify(ok=True, containers=len(report["containers"]))


@app.post("/api/report/host")
@serialized
def api_report_host():
    """The collector's new reading of the Proxmox host's updates alone (after an upgrade of the host): the containers
    are not checked again, so the rest of the last report stays as it is."""
    require_token()
    note_collector()
    host = request.get_json(silent=True)
    state = load_state()
    if not isinstance(host, dict):
        api_error(400, "invalid_report", "invalid report")
    if not state:
        api_error(400, "no_report", "no report received yet")
    state["host_updates"] = host
    write_json(STATE_FILE, state)
    return jsonify(ok=True)


def load_progress():
    """Progress of the collection in progress, or None (no collection, or it stopped sending events)."""
    progress = read_json(PROGRESS_FILE)
    if not progress:
        return None
    age = datetime.now(timezone.utc) - datetime.fromisoformat(progress["updated_at"])
    return progress if age.total_seconds() < PROGRESS_MAX_AGE_S else None


def apply_progress_events(progress, events):
    """Merge the collector's events: "start" lists the containers, "step" reports a step of one container."""
    for event in events:
        try:
            if event.get("type") == "start":
                progress["containers"] = {}
                for ct in event.get("containers", []):
                    running = ct.get("status") == "running"
                    progress["containers"][str(ct["ctid"])] = {
                        "ctid": ct["ctid"], "name": ct.get("name", ""), "status": ct.get("status", ""),
                        "steps": {step: "queued" if running else "done" for step in CHECK_STEPS}, "data": {}}
            elif event.get("type") == "step":
                entry = progress["containers"].get(str(event.get("ctid")))
                if entry and event.get("step") in CHECK_STEPS and event.get("state") in ("running", "done"):
                    entry["steps"][event["step"]] = event["state"]
                    if isinstance(event.get("data"), dict):
                        entry["data"].update(event["data"])
        except (AttributeError, KeyError, TypeError):
            continue  # a malformed event must not break the others


@app.post("/api/progress")
@serialized
def api_progress_post():
    require_token()
    body = request.get_json(silent=True) or {}
    run, events = str(body.get("run", "")), body.get("events")
    if not run or not isinstance(events, list):
        api_error(400, "invalid_progress", "invalid progress")
    state = load_state()
    if state and state.get("started_at") == run:
        return jsonify(ok=True, ignored=True)  # this collection is already committed: late events are dropped
    progress = read_json(PROGRESS_FILE)
    if not progress or progress.get("run") != run:
        progress = {"run": run, "containers": {}}
    apply_progress_events(progress, events)
    progress["updated_at"] = now_iso()
    write_json(PROGRESS_FILE, progress)
    return jsonify(ok=True)


@app.get("/api/progress")
def api_progress_get():
    """Live view of a collection: step of every container, with the badges already rendered and translated."""
    tr = translator()
    state = load_state()
    result = {"checked_at": state["checked_at"] if state else None, "last_report": last_report(state)}
    progress = load_progress()
    if not progress:
        return jsonify(active=False, **result)
    containers, finished_count = {}, 0
    for key, entry in progress["containers"].items():
        steps, ct = entry["steps"], {"status": entry["status"], **entry["data"]}
        finished = all(step == "done" for step in steps.values())
        finished_count += finished
        item = {"steps": steps, "status": entry["status"]}
        if entry["status"] == "running":
            if steps["system"] == "done":
                text, kind = system_badge(ct, tr)
                item["sys"] = {"text": text, "kind": kind}
                disk = disk_view(ct, tr)
                if disk:
                    item["disk"] = disk
            if steps["app"] == "done":
                item["apps"] = [{"text": text, "kind": kind, "title": title}
                                for text, kind, title in app_badges(ct, tr, final=steps["docker"] == "done")]
            if finished:
                sys_pending, app_pending, docker_pending = pending_flags(ct)
                item["pending"] = bool(sys_pending or app_pending or docker_pending)
        containers[key] = item
    return jsonify(active=True, run=progress["run"], done=finished_count, total=len(containers),
                   containers=containers, **result)


def require_json_body():
    """Refuse a request whose body is not JSON. A form on another site can post to this service without any
    preflight, but only with a form encoding: requiring JSON keeps the browser's same-origin rules in charge."""
    if not isinstance(request.get_json(silent=True), dict):
        api_error(400, "json_required", "the body must be a JSON object")


@app.post("/api/notices/hide")
@serialized
def api_notice_hide():
    """Hide a notice of the page until it changes. A notice that is no longer current is ignored."""
    require_json_body()
    key, state = request.get_json().get("key"), load_state()
    hidden = hidden_notices()
    if state and key not in hidden and key in [n["key"] for n in notices(state, translator())]:
        write_json(HIDDEN_FILE, [*hidden, key])
    return jsonify(ok=True)


@app.post("/api/refresh")
@serialized
def api_refresh():
    require_json_body()
    request_refresh()
    return jsonify(refreshing=True), 202


@app.get("/api/refresh/pending")
def api_refresh_pending():
    require_token()
    return jsonify(pending=refresh_requested_at() is not None)


# ---------------------------------------------------------------- API: jobs

def start_host_upgrade(state):
    host = host_view(state, Translator("en"))
    if not host or not host["count"]:
        api_error(400, "no_host_updates", "no update to install on the host")
    if not host["allowed"]:
        api_error(403, "host_upgrade_disabled", "allow_host_upgrade is false in the collector config")
    if host["kernel"]:
        api_error(400, "host_kernel", "a new kernel is included: upgrade from the Proxmox interface")
    job = {"id": uuid.uuid4().hex, "action": "upgrade_host", "ctids": [], "status": "pending", "backup": False,
           "cleanup": False, "requested_at": now_iso(), "results": []}
    LOG_FILE.unlink(missing_ok=True)
    write_json(JOB_FILE, job)   # no refresh request: the collector sends the host's new list itself when it is done
    return jsonify(job), 202


@app.post("/api/actions")
@serialized
def api_actions():
    # No password: access control belongs to the network or a reverse proxy. The body must be JSON, which a
    # cross-site form cannot send (and a cross-site fetch would need a CORS preflight this service never answers).
    body = request.get_json(silent=True) or {}
    asked = body["actions"] if isinstance(body.get("actions"), list) else [body.get("action")]
    host_upgrade = asked == ["upgrade_host"]   # the host is upgraded on its own, never chained with the containers
    actions = [a for a in CONTAINER_ACTIONS if a in asked]  # fixed order, no duplicates
    if not all(isinstance(a, str) for a in asked) or len(asked) != len(set(asked)) \
            or any(a not in JOB_ACTIONS for a in asked) or not (actions or host_upgrade) \
            or ("upgrade_host" in asked and not host_upgrade):
        api_error(400, "unknown_action", "unknown action")
    state = load_state()
    if not state:
        api_error(400, "no_report", "no report received yet")
    if job_is_active(load_job()):
        api_error(409, "job_running", "a job is already running")
    if host_upgrade:
        return start_host_upgrade(state)
    chosen = body.get("ctids")   # the containers ticked on the page; without the list, all those with an update
    if chosen is not None and not (isinstance(chosen, list) and all(type(ctid) is int for ctid in chosen)):
        api_error(400, "invalid_containers", "ctids must be a list of container numbers")
    targets = {a: [ct["ctid"] for ct in CONTAINER_LISTS[a](state) if chosen is None or ct["ctid"] in chosen]
               for a in actions}
    targets = {a: ctids for a, ctids in targets.items() if ctids}
    if not targets:
        api_error(400, "no_containers", "no container to update")
    actions = [a for a in actions if a in targets]
    backup_apps = bool(body.get("backup_apps", body.get("backup")))   # "backup" is the former name of this option
    backup_system = bool(body.get("backup_system"))
    backup_actions = [a for a in actions
                      if (a == "upgrade_os" and backup_system) or (a in BACKUP_ACTIONS and backup_apps)]
    backup = bool(backup_actions)
    cleanup = bool(body.get("cleanup")) and "update_docker" in actions   # remove the old images afterwards
    autoremove = body.get("autoremove") is True and "upgrade_os" in actions   # remove the unused packages afterwards
    if backup and not state.get("backup_storage"):
        api_error(400, "backup_not_configured", "backup_storage is not set in the collector config")
    job = {"id": uuid.uuid4().hex, "action": actions[0], "ctids": targets[actions[0]], "status": "pending",
           "backup": backup, "backup_actions": backup_actions, "cleanup": cleanup, "autoremove": autoremove,
           "snapshot": body.get("snapshot") is True, "requested_at": now_iso(), "results": []}
    if len(actions) > 1:  # several updates: each container runs its steps one after the other
        job.update(action="update_chain", actions=actions, targets=targets,
                   ctids=sorted({ctid for ctids in targets.values() for ctid in ctids}))
    LOG_FILE.unlink(missing_ok=True)
    write_json(JOB_FILE, job)
    request_refresh(job["ctids"])   # these containers must be checked again once the updates are installed
    return jsonify(job), 202


@app.post("/api/jobs/dismiss")
@serialized
def api_job_dismiss():
    """Clear the card of the last job (its results and its console output) once it is over."""
    require_json_body()
    if job_is_active(load_job()):
        api_error(409, "job_running", "a job is already running")
    JOB_FILE.unlink(missing_ok=True)
    LOG_FILE.unlink(missing_ok=True)
    return jsonify(ok=True)


INTERRUPTED_MESSAGE = "interrupted: the collector stopped before sending the result (see its journal)"


def close_orphaned_job(job):
    """The collector polls only between two runs (its systemd units share a lock): a job still marked running at
    that point was abandoned (collector killed, host rebooted, result lost on the network). Close it, so that the
    page stops waiting and new actions are accepted again."""
    if job and job["status"] == "running":
        job.update(status="done", ok=False, finished_at=now_iso(),
                   results=job.get("results") or [{"label": job["action"], "ok": False, "message": INTERRUPTED_MESSAGE}])
        write_json(JOB_FILE, job)
        record_job(job)
    return job


@app.get("/api/jobs/pending")
@serialized
def api_jobs_pending():
    require_token()
    note_collector()
    job = close_orphaned_job(load_job())
    requested, ctids = refresh_request()
    return jsonify(refresh=requested is not None, refresh_ctids=ctids,
                   job=job if job and job["status"] == "pending" and job_is_active(job) else None)


@app.post("/api/jobs/<job_id>/start")
@serialized
def api_job_start(job_id):
    require_token()
    job = job_for_collector(job_id)
    job.update(status="running", started_at=now_iso())
    write_json(JOB_FILE, job)
    return jsonify(ok=True)


@app.post("/api/jobs/<job_id>/result")
@serialized
def api_job_result(job_id):
    require_token()
    job = job_for_collector(job_id)
    body = request.get_json(silent=True) or {}
    results = [{"label": str(r.get("label", ""))[:80], "ok": bool(r.get("ok")), "message": str(r.get("message", ""))[:300]}
               for r in body.get("results", []) if isinstance(r, dict)][:100]
    job.update(status="done", results=results, ok=all(r["ok"] for r in results), finished_at=now_iso())
    write_json(JOB_FILE, job)
    record_job(job)
    return jsonify(ok=True)


# The lines of the collector that say how a container or the whole job ended (finish, stream_process and run_job).
LOG_ESSENTIAL_RE = re.compile(r"== finished: (?:ok|failed) ==|Cause: |^== Done: ")


@app.post("/api/jobs/<job_id>/log")
@serialized
def api_job_log_append(job_id):
    require_token()
    job_for_collector(job_id)
    text = str((request.get_json(silent=True) or {}).get("text", ""))
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    size = LOG_FILE.stat().st_size if LOG_FILE.exists() else 0
    if size >= LOG_MAX_BYTES:
        text = "".join(f"{line}\n" for line in text.split("\n") if LOG_ESSENTIAL_RE.search(line))
        if size >= 2 * LOG_MAX_BYTES:
            text = ""
    with LOG_FILE.open("a", encoding="utf-8", newline="") as f:
        f.write(text)
        if size < LOG_MAX_BYTES <= size + len(text.encode()):
            f.write("\n[output truncated: size limit reached, only the end of each container follows]\n")
    LOG_FILE.touch()   # even when nothing was kept: the time of the last output tells that the job is alive
    return jsonify(ok=True)


@app.get("/api/jobs/<job_id>/log")
def api_job_log_read(job_id):
    job = job_for_collector(job_id)
    try:
        text = LOG_FILE.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        text = ""
    offset = max(request.args.get("offset", 0, type=int), 0)
    return jsonify(text=text[offset:], offset=len(text), status=job["status"])


def configure_login():
    settings = auth.Settings.from_env(os.environ)
    if settings:
        auth.enable(app, settings, COLLECTOR_ENDPOINTS)


configure_login()

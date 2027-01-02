import json
import re
from datetime import datetime, timezone


def post_report(web, token_headers, report):
    response = web.post("/api/report", json=report, headers=token_headers)
    assert response.status_code == 200, response.get_json()


# ---------------------------------------------------------------- authentication and reports

def test_report_requires_the_token(web, sample_report):
    assert web.post("/api/report", json=sample_report).status_code == 401
    assert web.post("/api/report", json=sample_report, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_invalid_reports_are_rejected(web, token_headers):
    assert web.post("/api/report", json={"x": 1}, headers=token_headers).status_code == 400
    bad_date = {"checked_at": "not a date", "containers": []}
    response = web.post("/api/report", json=bad_date, headers=token_headers)
    assert response.status_code == 400 and response.get_json()["code"] == "invalid_date"


def test_page_without_report(web):
    assert "No report received yet" in web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)


def test_the_first_check_can_be_asked_from_the_page(web):
    page = web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert 'id="refresh"' in page and "Check now" in page and "app.js" in page
    assert '"lastCheck": null' in page and '"refreshing": false' in page
    assert web.post("/api/refresh", json={}).status_code == 202
    assert '"refreshing": true' in web.get("/").get_data(as_text=True)   # the page keeps waiting after a reload


def test_report_is_stored_and_served(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    assert web.get("/api/state").get_json()["host"] == "pve"
    assert web.get("/healthz").get_data(as_text=True) == "ok"


# ---------------------------------------------------------------- page and languages

def test_page_defaults_to_english_and_follows_the_browser(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    english = web.get("/").get_data(as_text=True)
    assert '<html lang="en">' in english and "Check now" in english and "Applications (1)" in english and "System (2)" in english
    french = web.get("/", headers={"Accept-Language": "fr-FR,fr;q=0.9"}).get_data(as_text=True)
    assert '<html lang="fr">' in french and "Vérifier maintenant" in french and "Système (2)" in french


def test_language_selector_lists_every_language(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    english = web.get("/").get_data(as_text=True)
    assert '<option value="en" selected>English</option>' in english and '<option value="fr">Français</option>' in english
    french = web.get("/", headers={"Accept-Language": "fr"}).get_data(as_text=True)
    assert '<option value="fr" selected>Français</option>' in french
    assert "<select" in web.get("/").get_data(as_text=True)  # also shown before the first report


def test_language_switch_sets_a_cookie(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    response = web.get("/?lang=fr")
    assert response.status_code == 302 and "lang=fr" in response.headers["Set-Cookie"]
    assert "Vérifier maintenant" in web.get("/").get_data(as_text=True)  # the test client keeps the cookie
    web.get("/?lang=en")
    assert "Check now" in web.get("/").get_data(as_text=True)
    assert web.get("/?lang=xx").status_code == 200  # unsupported language: ignored, page shown


def test_collector_error_codes_are_shown_translated(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    english = web.get("/").get_data(as_text=True)
    assert "Paperless: latest version unavailable" in english
    assert "registry unreachable or private" in english
    web.get("/?lang=fr")
    french = web.get("/").get_data(as_text=True)
    assert "Paperless : dernière version indisponible" in french
    assert "registre injoignable ou privé" in french


def test_every_docker_image_is_shown_with_its_version(web, token_headers, sample_report):
    sample_report["containers"][1]["docker"][0]["version"] = "2.15.3"   # 'latest' shows the image's version label
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert 'title="paperless-ngx:latest">paperless-ngx 2.15.3: new image<' in page
    assert 'title="redis:7">redis 7<' in page and "mybuild dev (local)" in page
    assert "app 1: registry unreachable or private" in page


def test_a_newer_tag_of_the_same_major_version_can_be_updated(web, token_headers, sample_report):
    sample_report["containers"][1]["docker"] = [
        {"image": "ghcr.io/gamso/kresus_docker:1.2.1", "update": False, "latest_tag": "1.2.2", "update_tag": "1.2.2"}]
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert "kresus_docker 1.2.1 → 1.2.2" in page and "writes the new tag in the compose file" in page
    assert '<div class="row pick" data-ctid="101"' in page      # listed with the pending updates
    assert "Docker stacks (1)" in page


def test_a_new_major_version_is_shown_but_left_to_the_user(web, token_headers, sample_report):
    sample_report["containers"][1]["docker"] = [
        {"image": "postgres:16", "update": False, "latest_tag": "17"},
        {"image": "ghcr.io/o/app:1.2.1", "update": False, "latest_tag": "2.0.0", "update_tag": "1.4.0"}]
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert "postgres:16 → 17 (new major version: change the tag by hand)" in page
    assert "ghcr.io/o/app:1.2.1 → 2.0.0 (the update moves to 1.4.0" in page
    assert "Docker stacks (1)" in page                    # thanks to 1.4.0 only
    sample_report["containers"][1]["docker"].pop()
    post_report(web, token_headers, sample_report)
    assert "Docker stacks (0)" in web.get("/").get_data(as_text=True)


def test_versions_are_shown_and_a_mismatch_is_flagged(web, token_headers, sample_report):
    sample_report["collector_version"] = "0.0.1"
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert "collector v0.0.1" in page and "redeploy with deploy.ps1" in page


def test_pending_rows_come_first_with_details(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert page.index("vaultwarden") < page.index("alpine-box") < page.index("idle")
    assert "Components: vaultwarden 1.32.5 → 1.33.0, vaultwarden_webvault 2026.7.0" in page


# ---------------------------------------------------------------- refresh requests

def test_refresh_request_lifecycle(web, token_headers, sample_report):
    assert web.post("/api/refresh", json={}).status_code == 202
    assert web.get("/api/jobs/pending", headers=token_headers).get_json()["refresh"] is True
    assert web.get("/api/refresh/pending").status_code == 401
    post_report(web, token_headers, {**sample_report, "started_at": "2999-01-01T00:00:00+00:00"})
    assert web.get("/api/jobs/pending", headers=token_headers).get_json()["refresh"] is False


def test_a_request_made_during_a_collection_stays_pending(web, token_headers, sample_report):
    web.post("/api/refresh", json={})
    post_report(web, token_headers, {**sample_report, "started_at": "2000-01-01T00:00:00+00:00"})
    assert web.get("/api/jobs/pending", headers=token_headers).get_json()["refresh"] is True


def pending(web, token_headers):
    answer = web.get("/api/jobs/pending", headers=token_headers).get_json()
    return answer["refresh"], answer["refresh_ctids"]


def partial_report(ctids, containers, started="2999-01-01T00:00:00+00:00"):
    return {"started_at": started, "checked_at": started, "partial": ctids, "containers": containers, "collector_version": "9"}


def test_an_update_only_asks_for_its_containers_to_be_checked_again(web, token_headers, sample_report):
    post_report(web, token_headers, {**sample_report, "host_updates": {"count": 0, "packages": []}})
    before = web.get("/api/status").get_json()
    web.post("/api/actions", json={"action": "upgrade_os", "ctids": [100]})
    assert pending(web, token_headers) == (True, [100])
    fresh = {**sample_report["containers"][0], "os_updates": 0, "packages": []}
    post_report(web, token_headers, partial_report([100], [fresh]))
    state, after = web.get("/api/state").get_json(), web.get("/api/status").get_json()
    assert [ct["ctid"] for ct in state["containers"]] == [ct["ctid"] for ct in sample_report["containers"]]
    assert state["containers"][0]["os_updates"] == 0 and state["containers"][1:] == sample_report["containers"][1:]
    assert state["host_updates"]["count"] == 0 and state["collector_version"] == "9"
    # The time of the last full check does not move, but the open pages see that there is something new.
    assert after["checked_at"] == before["checked_at"] and after["last_report"] != before["last_report"]
    assert f'"lastCheck": "{after["last_report"]}"' in web.get("/").get_data(as_text=True)
    assert web.get("/api/progress").get_json()["last_report"] == after["last_report"]
    assert pending(web, token_headers) == (False, None)
    post_report(web, token_headers, sample_report)
    assert "rechecked_at" not in web.get("/api/state").get_json()


def test_a_container_deleted_meanwhile_leaves_the_page(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    post_report(web, token_headers, partial_report([100], []))
    assert 100 not in [ct["ctid"] for ct in web.get("/api/state").get_json()["containers"]]


def test_a_full_check_asked_meanwhile_is_not_lost(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    web.post("/api/actions", json={"action": "upgrade_os", "ctids": [100]})
    web.post("/api/refresh", json={})                                       # "Check now" takes over
    assert pending(web, token_headers) == (True, None)
    post_report(web, token_headers, partial_report([100], []))
    assert pending(web, token_headers) == (True, None)                      # still to be done
    post_report(web, token_headers, {**sample_report, "started_at": "2999-01-01T00:00:00+00:00"})
    assert pending(web, token_headers) == (False, None)


def test_containers_to_check_again_add_up(web, token_headers, sample_report):
    import app as web_app
    post_report(web, token_headers, sample_report)
    web_app.request_refresh([102])
    web_app.request_refresh([100])
    post_report(web, token_headers, partial_report([100], []))
    assert pending(web, token_headers) == (True, [100, 102])                # 102 was not in that report


def test_a_partial_report_without_a_full_one_asks_for_everything(web, token_headers, sample_report):
    post_report(web, token_headers, partial_report([100], sample_report["containers"][:1]))
    assert web.get("/api/state").status_code == 404 and pending(web, token_headers) == (True, None)
    bad = partial_report(["100"], [])
    assert web.post("/api/report", json=bad, headers=token_headers).status_code == 400


# ---------------------------------------------------------------- jobs





def test_invalid_actions(web, token_headers, sample_report):
    assert web.post("/api/actions", json={"action": "upgrade_os"}).get_json()["code"] == "no_report"
    post_report(web, token_headers, sample_report)
    assert web.post("/api/actions", json={"action": "rm -rf"}).get_json()["code"] == "unknown_action"


def test_upgrade_and_app_update_target_the_right_containers(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    upgrade = web.post("/api/actions", json={"action": "upgrade_os"})
    assert upgrade.status_code == 202 and upgrade.get_json()["ctids"] == [100, 102]
    pending = web.get("/api/jobs/pending", headers=token_headers).get_json()["job"]
    web.post(f"/api/jobs/{pending['id']}/result", json={"results": []}, headers=token_headers)
    apps = web.post("/api/actions", json={"action": "update_apps"})
    assert apps.get_json()["ctids"] == [100]  # 101 has no helper-script command, 102 has no application update


def test_an_addon_application_update_is_offered(web, token_headers, sample_report):
    sample_report["containers"][2]["app"] = {"name": "filebrowser-quantum", "installed": "1.5.6-stable",
                                             "latest": "2.1.0-stable", "update": True, "addon": "filebrowser-quantum"}
    sample_report["containers"][1]["app"] = {"name": "Paperless", "installed": "3.3.4", "latest": "3.4", "update": True}
    post_report(web, token_headers, sample_report)
    apps = web.post("/api/actions", json={"action": "update_apps"})
    assert apps.get_json()["ctids"] == [100, 102]   # 102 runs an add-on; 101 has neither `update` nor an add-on


def test_backup_needs_a_configured_storage(web, token_headers, sample_report):
    sample_report["backup_storage"] = None
    post_report(web, token_headers, sample_report)
    response = web.post("/api/actions", json={"action": "update_apps", "backup": True})
    assert response.status_code == 400 and response.get_json()["code"] == "backup_not_configured"
    assert "backup_storage</code> is not set" in web.get("/").get_data(as_text=True)


def test_only_one_job_at_a_time(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    assert web.post("/api/actions", json={"action": "upgrade_os"}).status_code == 202
    again = web.post("/api/actions", json={"action": "update_apps"})
    assert again.status_code == 409 and again.get_json()["code"] == "job_running"


def test_full_job_cycle_with_live_log(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "update_apps", "backup": True}).get_json()
    assert job["backup"] is True
    pending = web.get("/api/jobs/pending", headers=token_headers).get_json()["job"]
    assert pending["id"] == job["id"]
    assert web.post(f"/api/jobs/{job['id']}/start", headers=token_headers).status_code == 200

    log_url = f"/api/jobs/{job['id']}/log"
    web.post(log_url, json={"text": "[CT 100] \x1b[32m[OK]\x1b[0m start\n"}, headers=token_headers)
    first = web.get(log_url).get_json()
    assert "[OK]" in first["text"] and first["status"] == "running"
    web.post(log_url, json={"text": "second chunk\n"}, headers=token_headers)
    assert web.get(f"{log_url}?offset={first['offset']}").get_json()["text"] == "second chunk\n"

    results = [{"label": "CT 100 vaultwarden", "ok": True, "message": "done"},
               {"label": "CT 102", "ok": False, "message": "boom"}]
    web.post(f"/api/jobs/{job['id']}/result", json={"results": results}, headers=token_headers)
    page = web.get("/").get_data(as_text=True)
    assert "Application update (with backup)" in page and "finished with errors" in page and "boom" in page
    assert web.get("/api/status").get_json()["job"] == "done"
    assert web.post("/api/actions", json={"action": "update_docker"}).status_code == 202


def test_a_job_abandoned_by_the_collector_is_closed_at_its_next_poll(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    web.get("/api/jobs/pending", headers=token_headers)
    web.post(f"/api/jobs/{job['id']}/start", headers=token_headers)
    assert web.post("/api/actions", json={"action": "update_docker"}).status_code == 409
    # The collector was killed: the result never came. Its next poll means nothing is running any more.
    assert web.get("/api/jobs/pending", headers=token_headers).get_json()["job"] is None
    status = web.get("/api/status").get_json()
    assert status["job"] == "done" and status["job_id"] == job["id"]
    assert "interrupted" in web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert web.post("/api/actions", json={"action": "update_docker"}).status_code == 202


def test_a_pending_job_is_left_alone_by_the_poll(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    for _ in range(2):
        assert web.get("/api/jobs/pending", headers=token_headers).get_json()["job"]["id"] == job["id"]


def test_log_is_capped(web, token_headers, sample_report, monkeypatch):
    import app as web_app
    monkeypatch.setattr(web_app, "LOG_MAX_BYTES", 100)
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    for _ in range(5):
        web.post(f"/api/jobs/{job['id']}/log", json={"text": "x" * 60}, headers=token_headers)
    text = web.get(f"/api/jobs/{job['id']}/log").get_json()["text"]
    assert "output truncated" in text and len(text) < 300


def test_a_full_log_still_tells_how_each_container_ended(web, token_headers, sample_report, monkeypatch):
    import os

    import app as web_app
    monkeypatch.setattr(web_app, "LOG_MAX_BYTES", 1000)
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    log_url = f"/api/jobs/{job['id']}/log"
    web.post(log_url, json={"text": "[CT 100] output\n" * 100}, headers=token_headers)
    end = ("[CT 102] more output\n[CT 102] \x1b[31;1mCause: disk full\x1b[0m\n"
           "[CT 102] \x1b[31;1m== finished: failed ==\x1b[0m\n[CT 100] \x1b[32;1m== finished: ok ==\x1b[0m\n"
           "\n== Done: 1 succeeded, 1 failed ==\n")
    web.post(log_url, json={"text": end}, headers=token_headers)
    after = web.get(log_url).get_json()["text"].split("container follows]\n")[1]
    assert after == end.replace("[CT 102] more output\n", "").replace("\n\n", "\n")
    os.utime(web_app.LOG_FILE, (0, 0))
    web.post(log_url, json={"text": "[CT 100] output\n"}, headers=token_headers)      # not kept, but a sign of life
    assert web_app.LOG_FILE.stat().st_mtime > 1_000_000_000
    for _ in range(50):
        web.post(log_url, json={"text": end}, headers=token_headers)
    assert web_app.LOG_FILE.stat().st_size < 3000


def test_unknown_job_is_a_404(web, token_headers):
    assert web.post("/api/jobs/nope/start", headers=token_headers).status_code == 404
    assert web.get("/api/jobs/nope/log").status_code == 404


def test_status_exposes_the_version(web):
    status = json.loads(web.get("/api/status").get_data(as_text=True))
    assert status["version"]


# ---------------------------------------------------------------- live progress of a collection

def progress(web, token_headers, run, *events):
    response = web.post("/api/progress", json={"run": run, "events": list(events)}, headers=token_headers)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


START = {"type": "start", "containers": [{"ctid": 100, "name": "vaultwarden", "status": "running"},
                                          {"ctid": 103, "name": "idle", "status": "stopped"}]}


def step(ctid, name, state, **data):
    return {"type": "step", "ctid": ctid, "step": name, "state": state, "data": data}


def test_progress_requires_the_token(web):
    assert web.post("/api/progress", json={"run": "r", "events": []}).status_code == 401
    assert web.get("/api/progress").get_json()["active"] is False  # reading is public


def test_progress_rejects_a_malformed_body(web, token_headers):
    assert web.post("/api/progress", json={"events": []}, headers=token_headers).status_code == 400
    assert web.post("/api/progress", json={"run": "r", "events": "x"}, headers=token_headers).status_code == 400


def test_progress_follows_the_steps_of_each_container(web, token_headers):
    progress(web, token_headers, "run-1", START, step(100, "system", "running"))
    view = web.get("/api/progress").get_json()
    assert view["active"] and view["total"] == 2 and view["done"] == 1  # the stopped container needs no check
    assert view["containers"]["100"]["steps"] == {"system": "running", "app": "queued", "docker": "queued"}
    assert "sys" not in view["containers"]["100"]

    progress(web, token_headers, "run-1", step(100, "system", "done", os="debian", os_updates=3, packages=["a", "b", "c"]))
    assert web.get("/api/progress").get_json()["containers"]["100"]["sys"] == {"text": "3 packages", "kind": "w"}


def test_application_badges_wait_for_the_docker_step_before_the_placeholder(web, token_headers):
    progress(web, token_headers, "run-1", START, step(100, "system", "done", os="debian", os_updates=0),
             step(100, "app", "done"), step(100, "docker", "running"))
    assert web.get("/api/progress").get_json()["containers"]["100"]["apps"] == []  # no "not tracked" flash yet
    progress(web, token_headers, "run-1", step(100, "docker", "done"))
    container = web.get("/api/progress").get_json()["containers"]["100"]
    assert container["apps"] == [{"text": "App not tracked", "kind": "n", "title": "App not tracked"}] and container["pending"] is False


def test_finished_containers_with_updates_are_flagged_and_translated(web, token_headers):
    progress(web, token_headers, "run-1", START, step(100, "system", "done", os="debian", os_updates=0),
             step(100, "app", "done", app={"name": "vaultwarden", "installed": "1", "latest": "2", "update": True}),
             step(100, "docker", "done"))
    english = web.get("/api/progress").get_json()["containers"]["100"]
    assert english["pending"] is True and english["apps"][0]["text"] == "vaultwarden 1 → 2"
    web.get("/?lang=fr")
    assert web.get("/api/progress").get_json()["containers"]["100"]["sys"]["text"] == "Système à jour"


def test_a_new_run_replaces_the_previous_one(web, token_headers):
    progress(web, token_headers, "run-1", START)
    progress(web, token_headers, "run-2", {"type": "start", "containers": [{"ctid": 7, "name": "x", "status": "running"}]})
    assert list(web.get("/api/progress").get_json()["containers"]) == ["7"]


def test_bad_events_are_ignored(web, token_headers):
    progress(web, token_headers, "run-1", START, {"type": "step", "ctid": 999, "step": "system", "state": "done"},
             {"type": "step", "ctid": 100, "step": "nonsense", "state": "done"}, "garbage", {"type": "start"})
    assert web.get("/api/progress").get_json()["active"] is True


def test_the_final_report_ends_the_live_view(web, token_headers, sample_report):
    run = "2026-10-27T04:58:00+00:00"  # the collector identifies a run by its start time
    progress(web, token_headers, run, START)
    post_report(web, token_headers, {**sample_report, "started_at": run})
    assert web.get("/api/progress").get_json()["active"] is False
    assert progress(web, token_headers, run, step(100, "system", "running")).get("ignored") is True  # late event
    assert web.get("/api/progress").get_json()["active"] is False


def test_a_collection_that_went_silent_is_not_shown(web, token_headers, monkeypatch):
    import app as web_app
    progress(web, token_headers, "run-1", START)
    monkeypatch.setattr(web_app, "PROGRESS_MAX_AGE_S", -1)
    assert web.get("/api/progress").get_json()["active"] is False


def test_page_rows_can_be_animated(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert 'data-ctid="100"' in page and 'class="sys-cell"' in page and "app-cell" in page and 'id="progress"' in page


# ---------------------------------------------------------------- options menu and layout

def test_options_menu_holds_the_language_and_the_backup_choice(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert 'class="icon-btn"' in page and 'aria-label="Options"' in page      # the gear button
    dialog = page[page.index('<dialog id="options-dialog"'):]
    dialog = dialog[:dialog.index("</dialog>")]
    assert '<select id="lang-select"' in dialog and "Language" in dialog
    assert 'id="opt-backup"' in dialog and "Backup, for applications and Docker (backup)" in dialog
    assert 'id="opt-backup"' not in page.replace(dialog, "")                   # nowhere else on the page
    assert 'id="opt-backup-system"' in dialog and "Backup, for the system (backup)" in dialog
    assert 'id="opt-backup" checked' in dialog and 'id="opt-backup-system" checked' not in dialog   # system: off by default


def test_options_menu_without_a_backup_storage(web, token_headers, sample_report):
    sample_report["backup_storage"] = None
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert 'id="opt-backup"' not in page and "backup_storage</code> is not set" in page


def test_options_menu_is_available_before_the_first_report(web):
    page = web.get("/").get_data(as_text=True)
    assert 'id="options-dialog"' in page and '<select id="lang-select"' in page


def test_page_has_no_pve_scripts_button_any_more(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert page.index('id="refresh"') < page.index('class="actions"') and 'id="act-pve"' not in page
    assert web.post("/api/actions", json={"action": "update_pve_scripts"}).status_code == 400


# ---------------------------------------------------------------- actions need no password

def test_actions_run_without_any_password(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    for action, expected in (("update_docker", [101]), ("upgrade_os", [100, 102])):
        response = web.post("/api/actions", json={"action": action})
        assert response.status_code == 202 and response.get_json()["ctids"] == expected
        pending = web.get("/api/jobs/pending", headers=token_headers).get_json()["job"]
        web.post(f"/api/jobs/{pending['id']}/result", json={"results": []}, headers=token_headers)


def test_page_has_no_password_prompt(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert "pw-dialog" not in page and "X-Admin-Password" not in page and "lxcw_pw" not in page
    assert all(f'id="{button}"' in page for button in ("act-types", "act-run")) and 'id="msg"' in page


def test_actions_only_accept_a_json_body(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    form = web.post("/api/actions", data="action=upgrade_os", content_type="application/x-www-form-urlencoded")
    assert form.status_code == 400 and form.get_json()["code"] == "unknown_action"  # a cross-site form cannot start one
    assert web.get("/api/jobs/pending", headers=token_headers).get_json()["job"] is None





# ---------------------------------------------------------------- console tabs

def test_console_has_one_tab_per_container_of_the_job(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    web.post("/api/actions", json={"action": "upgrade_os"})
    page = web.get("/").get_data(as_text=True)
    assert 'id="console-tabs"' in page and ">All</button>" in page
    assert 'data-ct="100"' in page and "CT 100 vaultwarden" in page and 'data-ct="102"' in page and "CT 102 alpine-box" in page
    web.get("/?lang=fr")
    assert ">Tous</button>" in web.get("/").get_data(as_text=True)




# ---------------------------------------------------------------- Docker stack updates

def test_docker_update_targets_containers_with_image_updates(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "update_docker", "backup": True, "cleanup": True}).get_json()
    assert job["ctids"] == [101] and job["backup"] is True and job["cleanup"] is True   # only 101 has an image to update
    assert web.get("/api/jobs/pending", headers=token_headers).get_json()["refresh"] is True   # a check follows


def test_cleanup_only_applies_to_docker_updates(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os", "backup": True, "cleanup": True}).get_json()
    assert job["backup"] is False and job["cleanup"] is False


def test_the_cause_of_a_failure_is_translated_on_the_page(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    result = {"label": "CT 100 vaultwarden", "ok": False, "message": "disk full (google-chrome-stable)"}
    web.post(f"/api/jobs/{job['id']}/result", json={"results": [result]}, headers=token_headers)
    assert "disk full (google-chrome-stable)" in web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert "disque plein (google-chrome-stable)" in web.get("/", headers={"Accept-Language": "fr"}).get_data(as_text=True)


def test_autoremove_is_off_by_default_and_only_applies_to_system_updates(web, token_headers, sample_report):
    import app as web_app
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert 'id="opt-autoremove">' in page and "Remove unused packages (autoremove)" in page
    for body, expected in (({"action": "upgrade_os"}, False),
                           ({"action": "upgrade_os", "autoremove": True}, True),
                           ({"action": "update_docker", "autoremove": True}, False),
                           ({"actions": ["upgrade_os", "update_docker"], "autoremove": True}, True)):
        web_app.JOB_FILE.unlink(missing_ok=True)
        assert web.post("/api/actions", json=body).get_json()["autoremove"] is expected


def test_docker_update_needs_something_to_update_and_a_storage_for_backups(web, token_headers, sample_report):
    sample_report["containers"][1]["docker"] = [{"image": "redis:7", "update": False}]
    post_report(web, token_headers, sample_report)
    assert web.post("/api/actions", json={"action": "update_docker"}).get_json()["code"] == "no_containers"
    sample_report["containers"][1]["docker"] = [{"image": "redis:7", "update": True}]
    sample_report["backup_storage"] = None
    post_report(web, token_headers, sample_report)
    refused = web.post("/api/actions", json={"action": "update_docker", "backup": True})
    assert refused.get_json()["code"] == "backup_not_configured"
    assert web.post("/api/actions", json={"action": "update_docker"}).status_code == 202


def test_page_offers_the_docker_update(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert 'value="update_docker"' in page and "Docker stacks (1)" in page and 'data-actions="update_docker"' in page
    assert 'id="opt-cleanup"' in page and "Remove old Docker images" in page
    web.post("/api/actions", json={"action": "update_docker", "backup": True})
    assert "Docker stack update (with backup)" in web.get("/").get_data(as_text=True)
    web.get("/?lang=fr")
    assert "Piles Docker (1)" in web.get("/").get_data(as_text=True)


def update_types(web):
    page = web.get("/").get_data(as_text=True)
    start = page.index('id="act-types"')
    return page[start:page.index("</fieldset>", start)]


def test_the_three_types_of_update_are_listed_and_the_empty_ones_disabled(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    types = update_types(web)
    assert [f'value="{a}"' in types for a in ("upgrade_os", "update_apps", "update_docker")] == [True] * 3
    assert types.count('type="checkbox"') == 3
    sample_report["containers"] = [c for c in sample_report["containers"] if c.get("status") != "running"]
    post_report(web, token_headers, sample_report)
    assert update_types(web).count(" disabled>") == 3


# ---------------------------------------------------------------- choice of the containers

def row_of(web, ctid):
    page = web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    start = page.index(f'data-ctid="{ctid}"')
    return page[start:page.index("</details>", start) + 200]


def test_each_updatable_container_has_a_box_and_a_button(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    page = web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert page.count('class="ct-box" checked') == 3 and page.count('class="ct-run"') == 3 and 'id="select-all"' in page
    row = row_of(web, 100)
    assert 'data-actions="upgrade_os update_apps"' in row and 'aria-label="Select CT 100 vaultwarden"' in row


def test_a_container_no_button_can_update_has_no_box(web, token_headers, sample_report):
    sample_report["containers"] = [{"ctid": 7, "name": "manual", "status": "running", "os": "debian", "os_updates": 0,
                                    "app": {"name": "X", "installed": "1.0", "latest": "1.1", "update": True}}]
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert 'data-search="7 manual" data-actions=""' in page
    assert "ct-box" not in page and 'class="ct-run"' not in page and 'id="select-all"' not in page


def test_only_the_chosen_containers_are_updated(web, token_headers, sample_report):
    import app as web_app
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os", "ctids": [102]}).get_json()
    assert job["ctids"] == [102]
    web_app.JOB_FILE.unlink()
    job = web.post("/api/actions", json={"actions": ["upgrade_os", "update_docker"], "ctids": [100, 101]}).get_json()
    assert job["targets"] == {"upgrade_os": [100], "update_docker": [101]} and job["ctids"] == [100, 101]
    web_app.JOB_FILE.unlink()
    job = web.post("/api/actions", json={"actions": ["upgrade_os", "update_docker"], "ctids": [102]}).get_json()
    assert job["action"] == "upgrade_os" and job["ctids"] == [102]    # nothing to do for Docker there


def test_a_choice_that_matches_nothing_or_is_invalid_starts_nothing(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    for ctids, code in (([], "no_containers"), ([103, 999], "no_containers"), ("102", "invalid_containers"),
                        (["102"], "invalid_containers"), ([True], "invalid_containers")):
        response = web.post("/api/actions", json={"action": "upgrade_os", "ctids": ctids})
        assert response.status_code == 400 and response.get_json()["code"] == code, ctids
    assert web.get("/api/status").get_json()["job"] is None


# ---------------------------------------------------------------- several updates in one request

def test_several_actions_make_one_combined_job(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    response = web.post("/api/actions", json={"actions": ["update_docker", "upgrade_os"], "cleanup": True})
    assert response.status_code == 202
    job = response.get_json()
    assert job["action"] == "update_chain" and job["actions"] == ["upgrade_os", "update_docker"]   # fixed order
    assert job["targets"]["upgrade_os"] == [100, 102] and job["targets"]["update_docker"] == [101]
    assert job["ctids"] == [100, 101, 102] and job["cleanup"] is True and job["backup"] is False
    assert web.get("/api/refresh/pending", headers=token_headers).get_json()["pending"] is True
    assert web.get("/api/jobs/pending", headers=token_headers).get_json()["job"]["id"] == job["id"]
    page = web.get("/").get_data(as_text=True)
    assert "Update: system, Docker stacks" in page
    for ctid in (100, 101, 102):
        assert f'data-ct="{ctid}"' in page


def test_combined_job_with_backup_and_french_title(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"actions": ["update_apps", "update_docker"], "backup": True}).get_json()
    assert job["backup"] is True
    page = web.get("/", headers={"Accept-Language": "fr"}).get_data(as_text=True)
    assert "Mise à jour : applications, piles Docker (avec sauvegarde)" in page


def test_a_single_entry_in_the_list_stays_a_plain_job(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"actions": ["update_docker"]}).get_json()
    assert job["action"] == "update_docker" and job["ctids"] == [101] and "targets" not in job


def test_actions_with_nothing_to_update_are_dropped(web, token_headers, sample_report):
    sample_report["containers"] = [ct for ct in sample_report["containers"] if ct["ctid"] != 101]
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"actions": ["upgrade_os", "update_docker"]}).get_json()
    assert job["action"] == "upgrade_os" and job["ctids"] == [100, 102]


def test_invalid_lists_of_actions_are_refused(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    for actions in ([], ["nope"], ["upgrade_os", "upgrade_os"], ["update_pve_scripts"], [["upgrade_os"]], "upgrade_os"):
        response = web.post("/api/actions", json={"actions": actions})
        assert response.status_code == 400, actions
    assert web.get("/api/status").get_json()["job"] is None


def test_page_lets_you_tick_several_updates(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert 'id="act-types"' in page and 'id="act-run"' in page
    script = web.get("/static/app.js").get_data(as_text=True)
    assert "actions: action" in script and "window.confirm" not in script


def test_style_and_script_are_static_files_with_the_version_in_their_url(web, token_headers, sample_report):
    import app as web_app
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert f'/static/style.css?v={web_app.VERSION}' in page and f'/static/app.js?v={web_app.VERSION}' in page
    assert "<style>" not in page and page.count("<script") == 2          # the data for the script, then the script
    assert web.get("/static/style.css").status_code == 200 and web.get("/static/app.js").status_code == 200
    assert "window.LXCW" in page and "window.LXCW" in web.get("/static/app.js").get_data(as_text=True)


def test_the_page_hands_its_data_to_the_script(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    page = web.get("/").get_data(as_text=True)
    assert f'"jobId": "{job["id"]}"' in page and '"jobActive": true' in page and '"jobStatus": "pending"' in page


def test_version_banner_follows_the_installed_collector_not_the_last_report(web, token_headers, sample_report):
    import app as web_app
    sample_report["collector_version"] = "0.2.0"
    post_report(web, token_headers, sample_report)
    assert "differ" in web.get("/").get_data(as_text=True)                   # the report comes from an old collector
    web.get("/api/jobs/pending", headers={**token_headers, "X-Collector-Version": web_app.VERSION})
    page = web.get("/").get_data(as_text=True)                               # ...but the new one is already polling
    assert "differ" not in page and f"collector v{web_app.VERSION}" in page
    web.get("/api/jobs/pending", headers={**token_headers, "X-Collector-Version": "0.2.0"})
    assert "differ" in web.get("/").get_data(as_text=True)                   # a rollback is noticed too


def test_the_version_header_is_only_trusted_from_the_collector(web, sample_report):
    import app as web_app
    sample_report["collector_version"] = "0.2.0"
    web.get("/api/jobs/pending", headers={"X-Collector-Version": web_app.VERSION})    # no token: refused, not recorded
    assert not web_app.COLLECTOR_FILE.exists()


# ---------------------------------------------------------------- clearing the last job

def finished_job(web, token_headers, results):
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    web.post(f"/api/jobs/{job['id']}/start", headers=token_headers)
    web.post(f"/api/jobs/{job['id']}/log", json={"text": "output\n"}, headers=token_headers)
    web.post(f"/api/jobs/{job['id']}/result", json={"results": results}, headers=token_headers)
    return job


def test_many_successes_are_folded_and_failures_stay_visible(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    finished_job(web, token_headers, [{"label": f"CT {n}", "ok": True, "message": "done"} for n in range(5)]
                 + [{"label": "CT 9", "ok": False, "message": "boom"}])
    page = web.get("/").get_data(as_text=True)
    assert "5 succeeded" in page and 'class="res ko">\u2717 CT 9 : boom' in page
    assert page.index("CT 9 : boom") < page.index("5 succeeded")
    assert 'id="job-dismiss"' in page and "Clear" in page


def test_a_few_successes_are_listed_as_they_are(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    finished_job(web, token_headers, [{"label": "CT 1", "ok": True, "message": "done"}])
    page = web.get("/").get_data(as_text=True)
    assert "succeeded" not in page[:page.index('id="panel-history"')]        # the History tab does count them


def test_the_last_job_can_be_cleared_once_it_is_over(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    assert web.post("/api/jobs/dismiss", json={}).status_code == 409           # still pending
    assert 'id="job-dismiss"' not in web.get("/").get_data(as_text=True)
    web.post(f"/api/jobs/{job['id']}/start", headers=token_headers)
    web.post(f"/api/jobs/{job['id']}/result", json={"results": []}, headers=token_headers)
    assert web.post("/api/jobs/dismiss", data="x=1").status_code == 400         # a form cannot clear it
    assert web.post("/api/jobs/dismiss", json={}).status_code == 200
    page = web.get("/").get_data(as_text=True)
    assert 'class="job"' not in page and web.get("/api/status").get_json()["job"] is None
    assert web.post("/api/jobs/dismiss", json={}).status_code == 200            # nothing left: still fine
    assert web.post("/api/actions", json={"action": "upgrade_os"}).status_code == 202   # and a new one can start


# ---------------------------------------------------------------- the two backup options

def complete_job(web, token_headers, job):
    web.post(f"/api/jobs/{job['id']}/result", json={"results": []}, headers=token_headers)


def test_backup_applies_to_the_steps_whose_option_is_ticked(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"actions": ["upgrade_os", "update_docker"], "backup_apps": True}).get_json()
    assert job["backup"] is True and job["backup_actions"] == ["update_docker"]
    complete_job(web, token_headers, job)
    job = web.post("/api/actions", json={"actions": ["upgrade_os", "update_docker"], "backup_system": True}).get_json()
    assert job["backup_actions"] == ["upgrade_os"]
    complete_job(web, token_headers, job)
    job = web.post("/api/actions", json={"actions": ["upgrade_os", "update_docker"], "backup_system": True,
                                         "backup_apps": True}).get_json()
    assert job["backup_actions"] == ["upgrade_os", "update_docker"]


def test_no_option_ticked_means_no_backup_and_the_old_name_still_works(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    assert job["backup"] is False and job["backup_actions"] == []
    complete_job(web, token_headers, job)
    job = web.post("/api/actions", json={"action": "upgrade_os", "backup_system": True}).get_json()
    assert job["backup"] is True and job["backup_actions"] == ["upgrade_os"]
    complete_job(web, token_headers, job)
    job = web.post("/api/actions", json={"action": "update_docker", "backup": True}).get_json()   # former name
    assert job["backup_actions"] == ["update_docker"]


def test_the_system_backup_needs_a_storage_too(web, token_headers, sample_report):
    sample_report["backup_storage"] = None
    post_report(web, token_headers, sample_report)
    refused = web.post("/api/actions", json={"action": "upgrade_os", "backup_system": True})
    assert refused.status_code == 400 and refused.get_json()["code"] == "backup_not_configured"


def test_simultaneous_requests_do_not_overwrite_each_other(web, token_headers, monkeypatch):
    import threading
    import time

    import app as web_app
    containers = [{"ctid": n, "name": f"ct{n}", "status": "running"} for n in range(12)]
    web.post("/api/progress", json={"run": "r", "events": [{"type": "start", "containers": containers}]},
             headers=token_headers)
    slow_read = web_app.read_json

    def read_json(path):           # widen the gap between reading and writing the file
        data = slow_read(path)
        time.sleep(0.01)
        return data

    monkeypatch.setattr(web_app, "read_json", read_json)

    def finish(n):
        events = [{"type": "step", "ctid": n, "step": step, "state": "done"} for step in ("system", "app", "docker")]
        web_app.app.test_client().post("/api/progress", json={"run": "r", "events": events}, headers=token_headers)

    threads = [threading.Thread(target=finish, args=(n,)) for n in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert web.get("/api/progress").get_json()["done"] == 12
def test_a_form_on_another_site_cannot_start_a_check(web):
    assert web.post("/api/refresh", data="x=1", content_type="application/x-www-form-urlencoded").status_code == 400
    assert web.post("/api/refresh", data="").status_code == 400
    assert web.get("/api/status").get_json()["refreshing"] is False
    assert web.post("/api/refresh", json={}).status_code == 202
def test_the_page_cannot_be_framed_by_another_site(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    for path in ("/", "/api/status", "/healthz"):
        headers = web.get(path).headers
        assert headers["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert headers["X-Content-Type-Options"] == "nosniff"
def test_a_long_job_that_keeps_writing_stays_active(web, token_headers, sample_report):
    import os
    import time

    import app as web_app
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    web.post(f"/api/jobs/{job['id']}/start", headers=token_headers)
    stored = json.loads(web_app.JOB_FILE.read_text(encoding="utf-8"))
    four_hours_ago = "2000-01-01T00:00:00+00:00"
    stored.update(requested_at=four_hours_ago, started_at=four_hours_ago)
    web_app.JOB_FILE.write_text(json.dumps(stored), encoding="utf-8")
    web.post(f"/api/jobs/{job['id']}/log", json={"text": "still backing up\n"}, headers=token_headers)
    assert web.post("/api/actions", json={"action": "update_docker"}).status_code == 409   # output just arrived
    old = time.time() - 4 * 3600
    os.utime(web_app.LOG_FILE, (old, old))
    assert web.post("/api/actions", json={"action": "update_docker"}).status_code == 202   # silent for 4 hours
def test_docker_that_does_not_answer_is_shown(web, token_headers, sample_report):
    sample_report["containers"][0]["docker_error"] = "docker_unreachable"
    post_report(web, token_headers, sample_report)
    assert "Docker: not responding" in web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)


def test_a_container_the_collector_could_not_check_says_so(web, token_headers, sample_report):
    sample_report["containers"][0].update(error="check_failed: boom", os_updates=None)
    sample_report["containers"][0].pop("app", None)
    post_report(web, token_headers, sample_report)
    page = web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert "Check failed" in page
def test_the_check_time_is_marked_for_the_browser_time_zone(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    page = web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert f'<time datetime="{sample_report["checked_at"]}">' in page and "last check: <time" in page
    assert '"date_fmt": "%Y-%m-%d %H:%M"' in page    # the browser formats it like the server


# ---------------------------------------------------------------- hidden notices

def notices_in(web, lang="en"):
    return re.findall(r'<span id="notice-\d+">(.*?)</span><button type="button" data-notice="(.*?)"', page_in(web, lang))


def with_disks(report, *percents):
    for ct, percent in zip(report["containers"], percents, strict=False):
        ct["disk"] = disk(percent, 600)
    return report


def hide(web, key):
    return web.post("/api/notices/hide", json={"key": key})


def test_a_notice_is_hidden_alone_until_it_changes(web, token_headers, sample_report):
    sample_report["checked_at"] = datetime.now(timezone.utc).isoformat()
    post_report(web, token_headers, with_disks(sample_report, 90, 86))
    assert notices_in(web) == [("Disk almost full: CT 100 vaultwarden (90%)", "disk:100:90"),
                               ("Disk almost full: CT 101 paperless (86%)", "disk:101:86")]
    assert hide(web, "disk:100:90").status_code == 200
    assert [key for _, key in notices_in(web)] == ["disk:101:86"]
    assert [key for _, key in notices_in(web, "fr")] == ["disk:101:86"]         # whatever the language
    assert 'class="disk e"' in row_of(web, 100)                                 # the row still says it

    post_report(web, token_headers, sample_report)                              # a new check, the same value
    assert [key for _, key in notices_in(web)] == ["disk:101:86"]
    post_report(web, token_headers, with_disks(sample_report, 91, 86))
    assert [key for _, key in notices_in(web)] == ["disk:100:91", "disk:101:86"]
    post_report(web, token_headers, with_disks(sample_report, 90, 86))          # back to the hidden value: news again
    assert [key for _, key in notices_in(web)] == ["disk:100:90", "disk:101:86"]


def test_the_other_notices_can_be_hidden_too(web, token_headers, sample_report):
    sample_report["collector_version"] = "0.1.0"
    post_report(web, token_headers, sample_report)                              # an old report, from an old collector
    stale, version = [key for _, key in notices_in(web)]
    assert stale.startswith("stale:") and version.startswith("version:0.1.0:")
    hide(web, version)
    assert [key for _, key in notices_in(web)] == [stale]
    hide(web, stale)
    assert 'id="notices"' not in page_in(web)


def test_hiding_only_accepts_a_current_notice(web, token_headers, sample_report):
    import app as web_app
    assert hide(web, "disk:100:90").status_code == 200                          # no report yet
    post_report(web, token_headers, with_disks(sample_report, 90))
    for key in ("disk:100:91", "x" * 1000, None, ["disk:100:90"], {"a": 1}):
        assert hide(web, key).status_code == 200
    assert web_app.hidden_notices() == []
    assert web.post("/api/notices/hide", data={"key": "disk:100:90"}).status_code == 400     # a form of another site


# ---------------------------------------------------------------- counters and search

def test_the_counters_and_the_rows_agree(web, token_headers, sample_report):
    sample_report["containers"][2]["disk"] = {"size": 4096 ** 3, "free": 10, "percent": 99}
    sample_report["containers"].append({"ctid": 104, "name": "Full", "status": "running", "os": "debian", "os_updates": 0,
                                        "disk": {"size": 4096 ** 3, "free": 10, "percent": 90}})
    post_report(web, token_headers, sample_report)
    page = web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    filters = dict(re.findall(r'data-ctid="(\d+)" data-filters="([^"]*)"', page))
    assert filters == {"100": "pending system apps", "101": "pending apps", "102": "pending system disk", "103": "", "104": "disk"}
    counters = dict(re.findall(r'data-filter="(\w+)".*?<strong>(.*?)</strong>', page))
    assert counters == {"pending": "3 / 4", "system": "2", "apps": "2", "disk": "2"}
    assert 'data-search="104 full"' in page and 'id="search"' in page


def test_the_containers_without_an_update_are_always_listed(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    page = web.get("/").get_data(as_text=True)
    assert '<section id="others">' in page and '<span id="others-n">1</span>' in page
    assert page.index('<section id="others">') < page.index('data-ctid="103"')


def test_the_console_tabs_say_their_state_in_words(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    web.post("/api/actions", json={"action": "upgrade_os"})
    page = web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert page.count('<span class="sr-only state">waiting</span>') == 2 and '"state_failed": "failed"' in page


# ---------------------------------------------------------------- snapshot option

def test_the_snapshot_option_is_off_by_default_and_applies_to_every_update(web, token_headers, sample_report):
    import app as web_app
    post_report(web, token_headers, sample_report)
    page = web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert 'id="opt-snapshot">' in page and "Proxmox snapshot (the last 2 are kept)" in page
    for action in ("upgrade_os", "update_apps", "update_docker"):
        for body, expected in (({}, False), ({"snapshot": True}, True), ({"snapshot": "yes"}, False)):
            web_app.JOB_FILE.unlink(missing_ok=True)
            assert web.post("/api/actions", json={"action": action, **body}).get_json()["snapshot"] is expected


# ---------------------------------------------------------------- disk space

MB = 1024 ** 2


def disk(percent, free_mb):
    return {"size": 4000 * MB, "free": free_mb * MB, "percent": percent}


def test_disk_usage_is_shown_with_a_warning_when_almost_full(web, token_headers, sample_report):
    for ct, usage in zip(sample_report["containers"], (disk(43, 2280), disk(85, 600), disk(100, 0), disk(99, 1)),
                         strict=True):
        ct["disk"] = usage          # the last one is stopped: nothing is shown for it
    post_report(web, token_headers, sample_report)
    page = web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    for kind, free, text, percent in (("n", "2.2 GB", "43%", 43), ("w", "600 MB", "Disk 85%", 85), ("e", "0 MB", "Disk 100%", 100)):
        assert (f'<span class="disk {kind}" title="Disk: {free} free of 3.9 GB">{text}'
                f'<span class="meter"><i style="width:{percent}%">') in page
    assert "Disk: 600 MB free of 3.9 GB<br>" in page        # also in the detail of the row
    assert page.index("Disk almost full: CT 102 alpine-box (100%)<") < page.index("Disk almost full: CT 101 paperless (85%)<")
    assert page.count("almost full:") == 2 and "Disk 99%" not in page


def test_the_rows_of_the_containers_with_little_space_are_marked(web, token_headers, sample_report):
    sample_report["containers"][0]["disk"] = disk(43, 2280)
    sample_report["containers"][2]["disk"] = disk(92, 319)
    post_report(web, token_headers, sample_report)
    assert 'data-low="CT 102 alpine-box (319 MB)"' in row_of(web, 102) and 'data-low=""' in row_of(web, 100)
    assert '<dialog id="low-dialog"' in web.get("/").get_data(as_text=True)


def test_a_report_without_disk_usage_still_works(web, token_headers, sample_report):
    sample_report["containers"][0]["disk"] = None
    sample_report["containers"][1]["disk"] = {"percent": "?"}
    post_report(web, token_headers, sample_report)
    page = web.get("/", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert "almost full:" not in page and 'class="disk ' not in page and 'data-low=""' in page


def test_the_live_check_shows_the_disk_usage(web, token_headers):
    events = [{"type": "start", "containers": [{"ctid": 5, "name": "a", "status": "running"}]},
              {"type": "step", "ctid": 5, "step": "system", "state": "done", "data": {"os_updates": 0, "disk": disk(91, 300)}}]
    web.post("/api/progress", json={"run": "r", "events": events}, headers=token_headers)
    live = web.get("/api/progress", headers={"Accept-Language": "en"}).get_json()["containers"]["5"]
    assert live["disk"] == {"text": "Disk 91%", "kind": "e", "title": "Disk: 300 MB free of 3.9 GB", "percent": 91}


# ---------------------------------------------------------------- history and last failure

def finish(web, token_headers, action, *results, **body):
    """Start a job and deliver its results, given as (label, ok, message)."""
    job = web.post("/api/actions", json={"actions": action if isinstance(action, list) else [action], **body}).get_json()
    results = [{"label": label, "ok": ok, "message": message} for label, ok, message in results]
    assert web.post(f"/api/jobs/{job['id']}/result", json={"results": results}, headers=token_headers).status_code == 200
    return job


def page_in(web, lang="en"):
    return web.get("/", headers={"Accept-Language": lang}).get_data(as_text=True)


DISK_FULL = ("CT 100 vaultwarden", False, "disk full (google-chrome-stable)")
FIXED = ("CT 100 vaultwarden", True, "3 upgraded")


def test_finished_jobs_are_listed_latest_first(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    assert "No update has been started from this page yet." in page_in(web)
    finish(web, token_headers, "update_docker", ("CT 101 paperless", True, "1 stack(s) updated"))
    finish(web, token_headers, "upgrade_os", DISK_FULL, ("CT 102 alpine-box", True, "OK"))
    web.post("/api/jobs/dismiss", json={})                       # clearing the last job keeps the history
    page = page_in(web)
    history = page[page.index('id="panel-history"'):]
    assert history.index("System update") < history.index("Docker stack update")
    assert "✗ 1 failed" in history and "✗ CT 100 vaultwarden : disk full (google-chrome-stable)" in history
    assert "Succeeded: CT 102 alpine-box" in history and history.count(" data-failed>") == 1


def test_a_result_delivered_twice_is_recorded_once(web, token_headers, sample_report):
    import app as web_app
    post_report(web, token_headers, sample_report)
    job = finish(web, token_headers, "upgrade_os", FIXED)
    web.post(f"/api/jobs/{job['id']}/result", json={"results": []}, headers=token_headers)
    assert len(web_app.load_history()) == 1


def test_the_history_is_limited(web, token_headers, sample_report, monkeypatch):
    import app as web_app
    monkeypatch.setattr(web_app, "HISTORY_KEPT", 3)
    monkeypatch.setattr(web_app, "HISTORY_SHOWN", 2)
    post_report(web, token_headers, sample_report)
    for _ in range(4):
        finish(web, token_headers, "upgrade_os", FIXED)
    assert len(web_app.load_history()) == 3 and page_in(web).count('class="row hist"') == 2


def test_an_interrupted_job_is_in_the_history(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    job = web.post("/api/actions", json={"action": "upgrade_os"}).get_json()
    web.post(f"/api/jobs/{job['id']}/start", headers=token_headers)
    web.get("/api/jobs/pending", headers=token_headers)
    page = page_in(web)
    assert "interrupted: the collector stopped" in page[page.index('id="panel-history"'):]


def test_a_failure_stays_on_the_row_until_the_same_update_succeeds(web, token_headers, sample_report):
    sample_report["containers"][0]["docker"] = [{"image": "redis:7", "update": True}]
    post_report(web, token_headers, sample_report)
    finish(web, token_headers, "upgrade_os", DISK_FULL)
    assert "Failed on <time" in row_of(web, 100) and "</time>: disk full</span>" in row_of(web, 100)
    assert "Failed on" not in row_of(web, 102)
    french = page_in(web, "fr")
    assert "Échec le <time" in french and "</time> : disque plein</span>" in french
    finish(web, token_headers, "update_docker", FIXED, ctids=[100])             # another type: the failure still stands
    assert "Failed on" in row_of(web, 100)
    finish(web, token_headers, "upgrade_os", FIXED, ctids=[100])
    assert "Failed on" not in row_of(web, 100)


def test_a_failure_of_several_updates_stands_until_each_of_them_succeeds(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    finish(web, token_headers, ["upgrade_os", "update_apps"], DISK_FULL)
    finish(web, token_headers, "upgrade_os", FIXED)
    assert "Failed on" in row_of(web, 100)          # the application was not updated
    finish(web, token_headers, "update_apps", FIXED)
    assert "Failed on" not in row_of(web, 100)


def test_a_failure_is_over_once_the_container_is_up_to_date(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    finish(web, token_headers, "upgrade_os", DISK_FULL)
    sample_report["containers"][0].update(os_updates=0, packages=[])         # repaired by hand
    post_report(web, token_headers, sample_report)
    assert "Failed on" not in page_in(web)


def test_an_unknown_cause_is_only_in_the_tooltip_and_the_detail(web, token_headers, sample_report):
    post_report(web, token_headers, sample_report)
    finish(web, token_headers, "upgrade_os", ("CT 100 vaultwarden", False, "exit <code> 3"))
    row = row_of(web, 100)
    assert 'title="exit &lt;code&gt; 3">Failed on <time' in row and "</time></span>" in row
    assert "Last update failed: exit &lt;code&gt; 3" in row

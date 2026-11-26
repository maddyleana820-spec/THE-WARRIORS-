"""
Automated tests for the Smart Campus Issue Tracker.
Covers handout tests T1-T14 plus extra security / workflow checks.

Run:  python -m pytest -v
"""
import io
import os
import sys
import threading
from datetime import timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as tracker  # noqa: E402

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


@pytest.fixture()
def app(tmp_path):
    a = tracker.create_app({
        "DATABASE": str(tmp_path / "test.db"),
        "UPLOAD_DIR": str(tmp_path / "uploads"),
        "SEED_DEMO": False,          # no sample tickets -> exact metric checks
        "SEED_USERS": True,          # sample users with password demo123
        "TESTING": True,
    })
    a.init_db()
    return a


@pytest.fixture()
def client(app):
    return app.test_client()


def login(client, email):
    r = client.post("/auth/login", json={"email": email, "password": "demo123"})
    assert r.status_code == 200, r.get_json()
    return {"Authorization": "Bearer " + r.get_json()["token"]}


@pytest.fixture()
def H(client):
    return {
        "admin": login(client, "admin@campus.edu"),
        "ravi": login(client, "ravi.tech@campus.edu"),
        "meena": login(client, "meena.tech@campus.edu"),
        "karthik": login(client, "karthik@student.campus.edu"),
        "divya": login(client, "divya.staff@campus.edu"),
    }


def uid(app, email):
    c = app.connect_db()
    r = c.execute("SELECT user_id FROM users WHERE email=?", (email,)).fetchone()[0]
    c.close()
    return r


VALID = {
    "title": "Lab PC not starting",
    "description": "Workstation does not power on.",
    "category": "Hardware",
    "priority": "High",
    "location": "CSE AI Lab - PC-12",
    "department": "CSE (AI&ML)",
}


def create(client, h, **over):
    body = dict(VALID)
    body.update(over)
    return client.post("/tickets", json=body, headers=h)


def ticket_count(app):
    c = app.connect_db()
    n = c.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    c.close()
    return n


# ---------------------------------------------------------------- T1
def test_T1_valid_ticket(client, H):
    r = create(client, H["karthik"])
    assert r.status_code == 201
    j = r.get_json()
    assert j["ticket_id"].startswith("TKT-")
    assert j["status"] == "Open"
    assert j["message"] == "Ticket created successfully"
    assert j["ticket"]["reporter_name"] == "Karthik S"
    assert j["ticket"]["created_at"]
    d = client.get("/tickets/" + j["ticket_id"], headers=H["karthik"]).get_json()
    assert d["history"][0]["action"] == "created" and d["history"][0]["new_status"] == "Open"
    # unique IDs
    r2 = create(client, H["karthik"], location="Library - 1st Floor")
    assert r2.get_json()["ticket_id"] != j["ticket_id"]


# ---------------------------------------------------------------- T2
@pytest.mark.parametrize("missing", ["title", "category", "location", "description", "priority"])
def test_T2_missing_fields(app, client, H, missing):
    body = dict(VALID)
    body.pop(missing)
    r = client.post("/tickets", json=body, headers=H["karthik"])
    assert r.status_code == 400
    j = r.get_json()
    assert missing in j["fields"]
    assert ticket_count(app) == 0


# ---------------------------------------------------------------- T3
def test_T3_invalid_category(app, client, H):
    r = create(client, H["karthik"], category="Plumbing")
    assert r.status_code == 400
    assert "Invalid category" in r.get_json()["error"]
    assert ticket_count(app) == 0
    r = create(client, H["karthik"], priority="Urgent!!")
    assert r.status_code == 400 and ticket_count(app) == 0


# ---------------------------------------------------------------- T4
def test_T4_photo_validation(app, client, H):
    def post(fname, data, mime):
        body = dict(VALID)
        body["photo"] = (io.BytesIO(data), fname, mime)
        return client.post("/tickets", data=body, headers=H["karthik"], content_type="multipart/form-data")

    # unsupported extension
    r = post("virus.exe", b"MZ\x90\x00", "application/octet-stream")
    assert r.status_code == 400 and "Unsupported file type" in r.get_json()["error"]
    # fake image: .png extension but not image bytes
    r = post("fake.png", b"this is not an image", "image/png")
    assert r.status_code == 400 and "not a valid image" in r.get_json()["error"]
    # oversized (> 5 MB but under request cap)
    r = post("big.png", PNG + b"\x00" * (5 * 1024 * 1024), "image/png")
    assert r.status_code == 400 and "too large" in r.get_json()["error"]
    # way oversized -> request cap
    r = post("huge.png", PNG + b"\x00" * (7 * 1024 * 1024), "image/png")
    assert r.status_code == 413
    assert ticket_count(app) == 0
    assert os.listdir(app.config["UPLOAD_DIR"]) == []
    # valid photo is accepted and linked
    r = post("pc12.png", PNG, "image/png")
    assert r.status_code == 201
    tid = r.get_json()["ticket_id"]
    d = client.get("/tickets/" + tid, headers=H["karthik"]).get_json()
    assert len(d["attachments"]) == 1 and d["attachments"][0]["file_type"] == "image/png"
    img = client.get(d["attachments"][0]["url"], headers=H["karthik"])
    assert img.status_code == 200 and img.data == PNG
    # other reporter cannot fetch the photo
    assert client.get(d["attachments"][0]["url"], headers=H["divya"]).status_code == 403
    # separate attachment endpoint also validates
    r = client.post("/tickets/%s/attachments" % tid, headers=H["karthik"], content_type="multipart/form-data",
                    data={"photo": (io.BytesIO(b"GIF89a-but-text"), "x.txt", "text/plain")})
    assert r.status_code == 400
    assert len(os.listdir(app.config["UPLOAD_DIR"])) == 1


# ---------------------------------------------------------------- T5
def test_T5_duplicate_warning(client, H):
    first = create(client, H["karthik"]).get_json()
    assert first["duplicate_warning"] is False
    # pre-submit check (what the form calls before submitting)
    r = client.get("/tickets/duplicate-check", query_string={"location": "cse ai lab pc 12", "title": "PC won't boot",
                                                             "category": "Hardware"}, headers=H["divya"])
    j = r.get_json()
    assert r.status_code == 200
    assert j["duplicate_warning"] is True
    assert j["message"] == "A similar open ticket exists at this location."
    assert first["ticket_id"] in j["matches"]
    # creating anyway is allowed (no silent merge) and response carries the warning
    second = create(client, H["divya"], title="PC-12 will not boot").get_json()
    assert second["status"] == "Open" and second["ticket_id"] != first["ticket_id"]
    assert second["duplicate_warning"] is True and first["ticket_id"] in second["matches"]
    # different location -> no warning
    j = client.get("/tickets/duplicate-check", query_string={"location": "Seminar Hall A"}, headers=H["divya"]).get_json()
    assert j["duplicate_warning"] is False


def test_T5b_resolved_tickets_not_flagged(client, H, app):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    ravi = uid(app, "ravi.tech@campus.edu")
    client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}, headers=H["admin"])
    client.patch("/tickets/%s/status" % t, json={"status": "In Progress"}, headers=H["ravi"])
    client.patch("/tickets/%s/status" % t, json={"status": "Resolved", "note": "Replaced PSU"}, headers=H["ravi"])
    j = client.get("/tickets/duplicate-check", query_string={"location": VALID["location"]}, headers=H["divya"]).get_json()
    assert j["duplicate_warning"] is False


# ---------------------------------------------------------------- T6
def test_T6_reporter_cannot_assign(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    ravi = uid(app, "ravi.tech@campus.edu")
    r = client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}, headers=H["karthik"])
    assert r.status_code == 403
    r = client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}, headers=H["ravi"])
    assert r.status_code == 403
    r = client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi})  # no token
    assert r.status_code == 401
    d = client.get("/tickets/" + t, headers=H["admin"]).get_json()
    assert d["status"] == "Open" and d["technician_id"] is None and len(d["history"]) == 1


# ---------------------------------------------------------------- T7
def test_T7_valid_assignment(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    ravi = uid(app, "ravi.tech@campus.edu")
    r = client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}, headers=H["admin"])
    assert r.status_code == 200
    tk = r.get_json()["ticket"]
    assert tk["status"] == "Assigned" and tk["technician_id"] == ravi and tk["technician_name"] == "Ravi Kumar"
    d = client.get("/tickets/" + t, headers=H["admin"]).get_json()
    assert d["history"][-1]["action"] == "assigned"
    assert d["history"][-1]["old_status"] == "Open" and d["history"][-1]["new_status"] == "Assigned"
    # technician sees it in their queue, the other technician doesn't
    assert t in [x["ticket_code"] for x in client.get("/tickets", headers=H["ravi"]).get_json()["tickets"]]
    assert client.get("/tickets", headers=H["meena"]).get_json()["count"] == 0
    assert client.get("/tickets/" + t, headers=H["meena"]).status_code == 403
    # cannot assign again (already Assigned) -> 409
    r = client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}, headers=H["admin"])
    assert r.status_code == 409


# ---------------------------------------------------------------- T8
def test_T8_invalid_technician(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    divya = uid(app, "divya.staff@campus.edu")
    r = client.patch("/tickets/%s/assign" % t, json={"technician_id": divya}, headers=H["admin"])
    assert r.status_code == 400 and "not 'technician'" in r.get_json()["error"]
    old = uid(app, "old.tech@campus.edu")  # inactive technician
    r = client.patch("/tickets/%s/assign" % t, json={"technician_id": old}, headers=H["admin"])
    assert r.status_code == 400 and "inactive" in r.get_json()["error"]
    r = client.patch("/tickets/%s/assign" % t, json={"technician_id": 99999}, headers=H["admin"])
    assert r.status_code == 404
    d = client.get("/tickets/" + t, headers=H["admin"]).get_json()
    assert d["status"] == "Open" and d["technician_id"] is None


# ---------------------------------------------------------------- T9
def test_T9_status_transition(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    ravi = uid(app, "ravi.tech@campus.edu")
    client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}, headers=H["admin"])
    # other technician / reporter cannot start it
    assert client.patch("/tickets/%s/status" % t, json={"status": "In Progress"}, headers=H["meena"]).status_code == 403
    assert client.patch("/tickets/%s/status" % t, json={"status": "In Progress"}, headers=H["karthik"]).status_code == 403
    r = client.patch("/tickets/%s/status" % t, json={"status": "In Progress"}, headers=H["ravi"])
    assert r.status_code == 200 and r.get_json()["ticket"]["status"] == "In Progress"
    d = client.get("/tickets/" + t, headers=H["ravi"]).get_json()
    assert [h["new_status"] for h in d["history"]] == ["Open", "Assigned", "In Progress"]
    assert d["history"][-1]["changed_by_name"] == "Ravi Kumar"


# ---------------------------------------------------------------- T10
def test_T10_invalid_transition(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    r = client.patch("/tickets/%s/status" % t, json={"status": "Resolved", "note": "done"}, headers=H["admin"])
    assert r.status_code == 409 and "Invalid transition Open" in r.get_json()["error"]
    r = client.patch("/tickets/%s/status" % t, json={"status": "In Progress"}, headers=H["admin"])
    assert r.status_code == 409
    r = client.patch("/tickets/%s/status" % t, json={"status": "Assigned"}, headers=H["admin"])
    assert r.status_code == 409
    r = client.patch("/tickets/%s/status" % t, json={"status": "Closed"}, headers=H["admin"])
    assert r.status_code == 400
    d = client.get("/tickets/" + t, headers=H["admin"]).get_json()
    assert d["status"] == "Open" and len(d["history"]) == 1


# ---------------------------------------------------------------- T11
def test_T11_resolution_note_required(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    ravi = uid(app, "ravi.tech@campus.edu")
    client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}, headers=H["admin"])
    client.patch("/tickets/%s/status" % t, json={"status": "In Progress"}, headers=H["ravi"])
    r = client.patch("/tickets/%s/status" % t, json={"status": "Resolved"}, headers=H["ravi"])
    assert r.status_code == 400 and "resolution note" in r.get_json()["error"]
    r = client.patch("/tickets/%s/status" % t, json={"status": "Resolved", "note": "   "}, headers=H["ravi"])
    assert r.status_code == 400
    d = client.get("/tickets/" + t, headers=H["ravi"]).get_json()
    assert d["status"] == "In Progress" and d["resolved_at"] is None
    r = client.patch("/tickets/%s/status" % t, json={"status": "Resolved", "note": "Replaced faulty SMPS unit"},
                     headers=H["ravi"])
    assert r.status_code == 200
    d = client.get("/tickets/" + t, headers=H["karthik"]).get_json()
    assert d["status"] == "Resolved" and d["resolved_at"]
    assert d["resolution"]["resolution_note"] == "Replaced faulty SMPS unit"
    assert d["resolution"]["technician_name"] == "Ravi Kumar"


# ---------------------------------------------------------------- T12
def test_T12_metrics(app, client, H):
    ravi = uid(app, "ravi.tech@campus.edu")
    ids = [create(client, H["karthik"], location="Room %d" % i).get_json()["id"] for i in range(4)]
    for tid in ids[:2]:
        client.patch("/tickets/%d/assign" % tid, json={"technician_id": ravi}, headers=H["admin"])
        client.patch("/tickets/%d/status" % tid, json={"status": "In Progress"}, headers=H["ravi"])
        client.patch("/tickets/%d/status" % tid, json={"status": "Resolved", "note": "Fixed it ok"}, headers=H["ravi"])
    # force known durations: 2h and 6h  -> average must be exactly 4.0h
    c = app.connect_db()
    for tid, hrs in ((ids[0], 2), (ids[1], 6)):
        res = c.execute("SELECT resolved_at FROM tickets WHERE ticket_id=?", (tid,)).fetchone()[0]
        created = tracker.iso(tracker.parse_iso(res) - timedelta(hours=hrs))
        c.execute("UPDATE tickets SET created_at=? WHERE ticket_id=?", (created, tid))
    c.close()
    m = client.get("/dashboard/metrics", headers=H["admin"]).get_json()
    assert m["open_count"] == 2
    assert m["resolved_count"] == 2
    assert m["unassigned_count"] == 2
    assert m["avg_resolution_hours"] == 4.0
    assert m["avg_resolution_time"] == "4h"
    assert m["status_counts"] == {"Open": 2, "Assigned": 0, "In Progress": 0, "Resolved": 2}
    ravi_row = [t for t in m["technician_workload"] if t["name"] == "Ravi Kumar"][0]
    assert ravi_row["resolved"] == 2 and ravi_row["avg_resolution_hours"] == 4.0
    # metrics are admin-only
    assert client.get("/dashboard/metrics", headers=H["ravi"]).status_code == 403
    assert client.get("/dashboard/metrics", headers=H["karthik"]).status_code == 403


# ---------------------------------------------------------------- T13
def test_T13_unknown_id(client, H):
    for path in ("/tickets/TKT-99999", "/tickets/99999", "/tickets/not-a-ticket"):
        r = client.get(path, headers=H["admin"])
        assert r.status_code == 404
        assert "not found" in r.get_json()["error"]
    r = client.patch("/tickets/TKT-99999/status", json={"status": "In Progress"}, headers=H["admin"])
    assert r.status_code == 404
    r = client.patch("/tickets/TKT-99999/assign", json={"technician_id": 2}, headers=H["admin"])
    assert r.status_code == 404


# ---------------------------------------------------------------- T14
def test_T14_concurrent_assignment(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    ravi = uid(app, "ravi.tech@campus.edu")
    meena = uid(app, "meena.tech@campus.edu")
    admin_h = H["admin"]
    results = []
    barrier = threading.Barrier(8)

    def worker(tech):
        c = app.test_client()
        barrier.wait()
        r = c.patch("/tickets/%s/assign" % t, json={"technician_id": tech}, headers=admin_h)
        results.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(ravi if i % 2 else meena,)) for i in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sorted(results).count(200) == 1, results
    assert all(code == 409 for code in results if code != 200)
    d = client.get("/tickets/" + t, headers=H["admin"]).get_json()
    assigned = [h for h in d["history"] if h["action"] == "assigned"]
    assert len(assigned) == 1
    assert d["status"] == "Assigned" and d["technician_id"] in (ravi, meena)
    assert d["technician_name"] in assigned[0]["note"]


# ---------------------------------------------------------------- extras
def test_X1_login_rules(client):
    assert client.post("/auth/login", json={"email": "admin@campus.edu", "password": "wrong"}).status_code == 401
    assert client.post("/auth/login", json={"email": "nobody@campus.edu", "password": "demo123"}).status_code == 401
    assert client.post("/auth/login", json={}).status_code == 400
    assert client.post("/auth/login", json={"email": "old.tech@campus.edu", "password": "demo123"}).status_code == 403
    r = client.post("/auth/login", json={"email": "ADMIN@campus.edu", "password": "demo123"})
    assert r.status_code == 200 and r.get_json()["role"] == "admin"
    assert client.get("/tickets").status_code == 401
    assert client.get("/tickets", headers={"Authorization": "Bearer forged"}).status_code == 401


def test_X2_reporter_privacy(client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    assert client.get("/tickets/" + t, headers=H["divya"]).status_code == 403
    assert client.get("/tickets", headers=H["divya"]).get_json()["count"] == 0
    assert client.get("/tickets", headers=H["karthik"]).get_json()["count"] == 1
    assert client.get("/tickets", headers=H["admin"]).get_json()["count"] == 1
    r = client.post("/tickets/%s/notes" % t, json={"note": "hack"}, headers=H["divya"])
    assert r.status_code == 403


def test_X3_return_and_reassign_keep_history(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    ravi, meena = uid(app, "ravi.tech@campus.edu"), uid(app, "meena.tech@campus.edu")
    client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}, headers=H["admin"])
    client.patch("/tickets/%s/status" % t, json={"status": "In Progress"}, headers=H["ravi"])
    # return requires admin + reason
    assert client.patch("/tickets/%s/status" % t, json={"status": "Open", "note": "x"}, headers=H["ravi"]).status_code == 403
    assert client.patch("/tickets/%s/status" % t, json={"status": "Open"}, headers=H["admin"]).status_code == 400
    # reassign requires reason
    assert client.patch("/tickets/%s/reassign" % t, json={"technician_id": meena}, headers=H["admin"]).status_code == 400
    r = client.patch("/tickets/%s/reassign" % t, json={"technician_id": meena, "reason": "Ravi on leave"}, headers=H["admin"])
    assert r.status_code == 200 and r.get_json()["ticket"]["technician_name"] == "Meena Sundar"
    assert client.get("/tickets/" + t, headers=H["ravi"]).status_code == 403  # no longer his
    r = client.patch("/tickets/%s/status" % t, json={"status": "Open", "note": "Needs vendor"}, headers=H["admin"])
    assert r.status_code == 200 and r.get_json()["ticket"]["technician_id"] is None
    d = client.get("/tickets/" + t, headers=H["admin"]).get_json()
    assert [h["action"] for h in d["history"]] == ["created", "assigned", "started", "returned", "reassigned", "returned"]
    assert "Ravi on leave" in d["history"][3]["note"]


def test_X4_history_is_append_only(app, client, H):
    create(client, H["karthik"])
    c = app.connect_db()
    with pytest.raises(Exception):
        c.execute("UPDATE ticket_history SET note='tampered'")
    with pytest.raises(Exception):
        c.execute("DELETE FROM ticket_history")
    c.close()


def test_X5_reopen_and_feedback(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    ravi = uid(app, "ravi.tech@campus.edu")
    client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}, headers=H["admin"])
    client.patch("/tickets/%s/status" % t, json={"status": "In Progress"}, headers=H["ravi"])
    client.patch("/tickets/%s/status" % t, json={"status": "Resolved", "note": "Reseated RAM"}, headers=H["ravi"])
    assert client.post("/tickets/%s/feedback" % t, json={"rating": 5}, headers=H["karthik"]).status_code == 201
    assert client.patch("/tickets/%s/status" % t, json={"status": "Open", "note": "again"}, headers=H["ravi"]).status_code == 403
    r = client.patch("/tickets/%s/status" % t, json={"status": "Open", "note": "Still not booting"}, headers=H["karthik"])
    assert r.status_code == 200
    tk = r.get_json()["ticket"]
    assert tk["status"] == "Open" and tk["resolved_at"] is None and tk["technician_id"] is None


def test_X6_filters_and_search(app, client, H):
    create(client, H["karthik"], department="AI&DS", priority="Low", location="A1")
    create(client, H["karthik"], department="CSE", priority="Critical", category="Network", location="B2")
    j = client.get("/tickets?department=AI%26DS", headers=H["admin"]).get_json()
    assert j["count"] == 1 and j["tickets"][0]["department"] == "AI&DS"
    j = client.get("/tickets?priority=Critical", headers=H["admin"]).get_json()
    assert j["count"] == 1 and j["tickets"][0]["category"] == "Network"
    assert client.get("/tickets?priority=Critical,Low", headers=H["admin"]).get_json()["count"] == 2
    assert client.get("/tickets?q=TKT-1", headers=H["admin"]).get_json()["count"] >= 1
    assert client.get("/tickets?priority=bogus", headers=H["admin"]).status_code == 400
    today = tracker.utcnow().date().isoformat()
    assert client.get("/tickets?date_from=%s&date_to=%s" % (today, today), headers=H["admin"]).get_json()["count"] == 2
    assert client.get("/tickets?date_from=2000-01-01&date_to=2000-01-02", headers=H["admin"]).get_json()["count"] == 0


def test_X7_health(client):
    j = client.get("/health").get_json()
    assert j["status"] == "ok" and j["database"] == "ok"


# ---------------------------------------------------------------- production features
@pytest.fixture()
def empty_app(tmp_path):
    a = tracker.create_app({"DATABASE": str(tmp_path / "prod.db"), "UPLOAD_DIR": str(tmp_path / "up"), "TESTING": True})
    a.init_db()
    return a


def test_P1_first_run_setup_creates_admin_once(empty_app):
    c = empty_app.test_client()
    assert c.get("/setup/status").get_json()["needs_setup"] is True
    assert c.post("/auth/register", json={"name": "Early", "email": "e@x.edu", "password": "longpass1"}).status_code == 409
    r = c.post("/setup", json={"name": "Principal Office", "email": "admin@rtc.edu", "password": "short"})
    assert r.status_code == 400
    r = c.post("/setup", json={"name": "Principal Office", "email": "admin@rtc.edu", "password": "S3cure-pass"})
    assert r.status_code == 201 and r.get_json()["role"] == "admin"
    assert c.get("/setup/status").get_json()["needs_setup"] is False
    r = c.post("/setup", json={"name": "Attacker", "email": "evil@x.edu", "password": "S3cure-pass"})
    assert r.status_code == 409
    assert c.post("/auth/login", json={"email": "admin@rtc.edu", "password": "S3cure-pass"}).status_code == 200


def test_P2_signup_is_reporter_only_and_persists(empty_app, tmp_path):
    c = empty_app.test_client()
    c.post("/setup", json={"name": "Admin", "email": "admin@rtc.edu", "password": "S3cure-pass"})
    r = c.post("/auth/register", json={"name": "Lena", "email": "lena@rtc.edu", "password": "student-pass", "role": "admin",
                                       "department": "AI&DS"})
    assert r.status_code == 201 and r.get_json()["user"]["role"] == "reporter"
    assert c.post("/auth/register", json={"name": "Lena", "email": "LENA@rtc.edu", "password": "student-pass"}).status_code == 409
    # a brand-new app instance on the same data folder still has the users (simulates restart)
    again = tracker.create_app({"DATABASE": empty_app.config["DATABASE"], "UPLOAD_DIR": empty_app.config["UPLOAD_DIR"]})
    again.init_db()
    assert again.test_client().post("/auth/login", json={"email": "lena@rtc.edu", "password": "student-pass"}).status_code == 200


def test_P3_email_domain_and_signup_toggle(tmp_path):
    a = tracker.create_app({"DATABASE": str(tmp_path / "d.db"), "UPLOAD_DIR": str(tmp_path / "u"),
                            "ALLOWED_EMAIL_DOMAIN": "rathinam.in"})
    a.init_db()
    c = a.test_client()
    c.post("/setup", json={"name": "Admin", "email": "admin@rathinam.in", "password": "S3cure-pass"})
    assert c.post("/auth/register", json={"name": "Xavier", "email": "x@gmail.com", "password": "longpass1"}).status_code == 400
    assert c.post("/auth/register", json={"name": "Xavier", "email": "x@rathinam.in", "password": "longpass1"}).status_code == 201
    a.config["ALLOW_SIGNUP"] = False
    assert c.post("/auth/register", json={"name": "Yamini", "email": "y@rathinam.in", "password": "longpass1"}).status_code == 403


def test_P4_change_password_and_admin_reset(client, H, app):
    r = client.post("/auth/change-password", json={"current_password": "wrong", "new_password": "newpass123"}, headers=H["karthik"])
    assert r.status_code == 400
    r = client.post("/auth/change-password", json={"current_password": "demo123", "new_password": "newpass123"}, headers=H["karthik"])
    assert r.status_code == 200
    assert client.post("/auth/login", json={"email": "karthik@student.campus.edu", "password": "newpass123"}).status_code == 200
    k = uid(app, "karthik@student.campus.edu")
    assert client.patch("/users/%d" % k, json={"password": "reset-pass-1"}, headers=H["ravi"]).status_code == 403
    assert client.patch("/users/%d" % k, json={"password": "reset-pass-1"}, headers=H["admin"]).status_code == 200
    assert client.get("/tickets", headers=H["karthik"]).status_code == 401   # old sessions revoked
    assert client.post("/auth/login", json={"email": "karthik@student.campus.edu", "password": "reset-pass-1"}).status_code == 200


def test_P5_login_rate_limit(client):
    for _ in range(5):
        assert client.post("/auth/login", json={"email": "admin@campus.edu", "password": "nope"}).status_code == 401
    assert client.post("/auth/login", json={"email": "admin@campus.edu", "password": "demo123"}).status_code == 429


def test_P6_sync_revision_changes_in_realtime(client, H):
    r1 = client.get("/sync", headers=H["admin"]).get_json()["rev"]
    create(client, H["karthik"])
    r2 = client.get("/sync", headers=H["admin"]).get_json()["rev"]
    assert r1 != r2
    assert client.get("/sync").status_code == 401


def test_P7_admin_creates_technician_and_changes_role(client, H, app):
    r = client.post("/users", json={"name": "New Tech", "email": "newtech@rtc.edu", "role": "technician",
                                    "department": "IT Services", "password": "tech-pass-1"}, headers=H["admin"])
    assert r.status_code == 201
    assert client.post("/users", json={"name": "No Pw", "email": "nopw@rtc.edu", "role": "technician"}, headers=H["admin"]).status_code == 400
    nid = r.get_json()["user"]["user_id"]
    assert client.patch("/users/%d" % nid, json={"role": "admin"}, headers=H["admin"]).status_code == 200
    me = uid(app, "admin@campus.edu")
    assert client.patch("/users/%d" % me, json={"role": "reporter"}, headers=H["admin"]).status_code == 400


def test_P8_forgot_and_reset_password(client, app):
    r = client.post("/auth/forgot", json={"email": "nobody@nowhere.edu"})
    assert r.status_code == 200                          # same answer, no account enumeration
    r = client.post("/auth/forgot", json={"email": "karthik@student.campus.edu"})
    assert r.status_code == 200
    link = app.last_reset_link
    token = link.split("reset=")[1]
    assert client.post("/auth/reset", json={"token": token, "new_password": "short"}).status_code == 400
    assert client.post("/auth/reset", json={"token": "forged", "new_password": "brand-new-pw"}).status_code == 400
    assert client.post("/auth/reset", json={"token": token, "new_password": "brand-new-pw"}).status_code == 200
    assert client.post("/auth/reset", json={"token": token, "new_password": "another-pw-1"}).status_code == 400   # single use
    assert client.post("/auth/login", json={"email": "karthik@student.campus.edu", "password": "brand-new-pw"}).status_code == 200

"""
Automated tests for the RTC Service Desk (version 2).
Covers the original handout tests T1-T14, the production features, and every v2 rule:
three admin levels, inspection -> approval -> quotation -> approval workflow, emergencies,
Me too / merge / undo, edit / cancel / delete, assets, scheduled maintenance, technician leave,
escalation, spending report, phone push and the database upgrade.

Run:  python -m pytest -v
"""
import io
import json
import os
import sqlite3
import struct
import sys
import threading
from datetime import timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as tracker  # noqa: E402
import webpush  # noqa: E402

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")
ROOM = "A305 - Steve Jobs Computer Laboratory"


@pytest.fixture()
def app(tmp_path):
    a = tracker.create_app({
        "DATABASE": str(tmp_path / "test.db"),
        "UPLOAD_DIR": str(tmp_path / "uploads"),
        "SEED_DEMO": False,
        "SEED_USERS": True,          # sample users with password demo123
        "TESTING": True,
    })
    a.init_db()
    return a


@pytest.fixture()
def client(app):
    return app.test_client()


def login(client, email, pw="demo123"):
    r = client.post("/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.get_json()
    return {"Authorization": "Bearer " + r.get_json()["token"]}


@pytest.fixture()
def H(client):
    return {
        "admin": login(client, "admin@campus.edu"),        # Super Admin
        "manager": login(client, "manager@campus.edu"),    # Service Manager
        "finance": login(client, "finance@campus.edu"),    # Management Team
        "ravi": login(client, "ravi.tech@campus.edu"),
        "meena": login(client, "meena.tech@campus.edu"),
        "karthik": login(client, "karthik@student.campus.edu"),
        "divya": login(client, "divya.staff@campus.edu"),
        "nisha": login(client, "nisha@student.campus.edu"),
    }


def uid(app, email):
    c = app.connect_db()
    r = c.execute("SELECT user_id FROM users WHERE email=?", (email,)).fetchone()[0]
    c.close()
    return r


def sql(app, q, args=()):
    c = app.connect_db()
    r = c.execute(q, args).fetchall()
    c.close()
    return r


VALID = {
    "title": "Lab PC not starting",
    "description": "Workstation does not power on.",
    "category": "IT / Computers",
    "priority": "High",
    "location": ROOM + " \u00b7 PC-12",
    "department": "CSE (AI&ML)",
    "lat": "10.9330",
    "lng": "76.9786",
}
QUOTE = {"items": [{"kind": "material", "description": "SMPS 450W", "qty": 1, "unit_cost": 1850},
                   {"kind": "labour", "description": "Fitting and testing", "qty": 2, "unit_cost": 200}],
         "note": "Local vendor price"}


def create(client, h, **over):
    body = dict(VALID)
    body.update(over)
    data = {k: v for k, v in body.items() if v is not None}
    if "photo" not in over:
        data["photo"] = (io.BytesIO(PNG), "evidence.png", "image/png")
    return client.post("/tickets", data=data, headers=h, content_type="multipart/form-data")


def assign(client, H, app, t, tech="ravi", who="manager"):
    email = {"ravi": "ravi.tech@campus.edu", "meena": "meena.tech@campus.edu"}[tech]
    return client.patch("/tickets/%s/assign" % t, json={"technician_id": uid(app, email)}, headers=H[who])


def review(client, H, t, tech="ravi", **over):
    data = {"findings": "Power supply unit is dead, needs replacement", "materials": "1 x SMPS 450W", "rough_cost": "2000"}
    data.update(over)
    return client.post("/tickets/%s/review" % t, data=data, headers=H[tech], content_type="multipart/form-data")


def decide_review(client, H, t, decision="approve", note="", who="manager"):
    return client.post("/tickets/%s/review-decision" % t, json={"decision": decision, "note": note}, headers=H[who])


def quote(client, H, t, who="finance", body=None):
    return client.post("/tickets/%s/quotations" % t, json=body or QUOTE, headers=H[who])


def decide_quote(client, H, t, decision="approve", note="", who="manager"):
    return client.post("/tickets/%s/quotation-decision" % t, json={"decision": decision, "note": note}, headers=H[who])


def start(client, H, t, who="ravi"):
    return client.patch("/tickets/%s/status" % t, json={"status": "In Progress"}, headers=H[who])


def fix(client, H, t, tech="ravi", note="Replaced faulty SMPS unit"):
    return client.patch("/tickets/%s/status" % t, headers=H[tech], content_type="multipart/form-data",
                        data={"status": "Awaiting Verification", "note": note,
                              "photo": (io.BytesIO(PNG), "fixed.png", "image/png")})


def verify(client, H, t, rep="karthik"):
    return client.patch("/tickets/%s/status" % t, json={"status": "Resolved"}, headers=H[rep])


def to_approved(client, H, app, t, tech="ravi"):
    assert assign(client, H, app, t, tech).status_code == 200
    assert review(client, H, t, tech).status_code == 201
    assert decide_review(client, H, t).status_code == 200
    assert quote(client, H, t).status_code == 201
    assert decide_quote(client, H, t).status_code == 200


def full_cycle(client, H, app, t, tech="ravi", rep="karthik"):
    to_approved(client, H, app, t, tech)
    assert start(client, H, t, tech).status_code == 200
    assert fix(client, H, t, tech).status_code == 200
    assert verify(client, H, t, rep).status_code == 200


def ticket_count(app):
    return sql(app, "SELECT COUNT(*) FROM tickets")[0][0]


def get(client, h, t):
    return client.get("/tickets/%s" % t, headers=h).get_json()


# ================================================================ handout tests T1-T14
def test_T1_valid_ticket(client, H):
    r = create(client, H["karthik"])
    assert r.status_code == 201
    j = r.get_json()
    assert j["ticket_id"].startswith("TKT-") and j["status"] == "Open"
    assert j["message"] == "Ticket created successfully"
    assert j["ticket"]["reporter_name"] == "Karthik S" and j["ticket"]["created_at"]
    d = get(client, H["karthik"], j["ticket_id"])
    assert d["history"][0]["action"] == "created" and d["history"][0]["new_status"] == "Open"
    r2 = create(client, H["karthik"], location="Library - 1st Floor")
    assert r2.get_json()["ticket_id"] != j["ticket_id"]


@pytest.mark.parametrize("missing", ["title", "category", "location", "description", "priority"])
def test_T2_missing_fields(app, client, H, missing):
    body = dict(VALID)
    body.pop(missing)
    r = client.post("/tickets", json=body, headers=H["karthik"])
    assert r.status_code == 400 and missing in r.get_json()["fields"]
    assert ticket_count(app) == 0


def test_T3_invalid_category_and_priority(app, client, H):
    r = create(client, H["karthik"], category="Hardware")          # old category no longer exists
    assert r.status_code == 400 and "Invalid category" in r.get_json()["error"]
    r = create(client, H["karthik"], priority="Critical")           # only Low / Medium / High now
    assert r.status_code == 400 and "Invalid priority" in r.get_json()["error"]
    assert ticket_count(app) == 0
    m = client.get("/meta").get_json()
    assert m["categories"][:3] == ["Electrical", "Plumbing", "Carpentry"] and len(m["categories"]) == 10
    assert m["priorities"] == ["Low", "Medium", "High"] and m["sla_hours"] == {"High": 8, "Medium": 24, "Low": 72}


def test_T4_photo_validation(app, client, H):
    def post(fname, data, mime):
        body = dict(VALID)
        body["photo"] = (io.BytesIO(data), fname, mime)
        return client.post("/tickets", data=body, headers=H["karthik"], content_type="multipart/form-data")
    r = post("virus.exe", b"MZ\x90\x00", "application/octet-stream")
    assert r.status_code == 400 and "Unsupported file type" in r.get_json()["error"]
    r = post("fake.png", b"this is not an image", "image/png")
    assert r.status_code == 400 and "not a valid image" in r.get_json()["error"]
    r = post("big.png", PNG + b"\x00" * (5 * 1024 * 1024), "image/png")
    assert r.status_code == 400 and "too large" in r.get_json()["error"]
    r = post("huge.png", PNG + b"\x00" * (7 * 1024 * 1024), "image/png")
    assert r.status_code == 413
    assert ticket_count(app) == 0 and os.listdir(app.config["UPLOAD_DIR"]) == []
    r = post("pc12.png", PNG, "image/png")
    assert r.status_code == 201
    tid = r.get_json()["ticket_id"]
    d = get(client, H["karthik"], tid)
    assert len(d["attachments"]) == 1 and d["attachments"][0]["file_type"] == "image/png"
    img = client.get(d["attachments"][0]["url"], headers=H["karthik"])
    assert img.status_code == 200 and img.data == PNG
    assert client.get(d["attachments"][0]["url"], headers=H["divya"]).status_code == 403


def test_T5_duplicate_check_finds_same_room_problem(client, H):
    first = create(client, H["karthik"]).get_json()
    assert first["duplicate_warning"] is False
    # different wording, same room + same category -> offered as "same problem" (Me too)
    j = client.get("/tickets/duplicate-check", query_string={"location": ROOM + " \u00b7 near window", "title": "Computer won't boot",
                                                             "category": "IT / Computers"}, headers=H["divya"]).get_json()
    assert j["duplicate_warning"] is True and first["ticket_id"] in j["same_problem"]
    assert j["details"][0]["same_problem"] is True and j["details"][0]["match_type"] == "room"
    # same room, different category -> warning but not the same problem
    j = client.get("/tickets/duplicate-check", query_string={"location": ROOM, "category": "Plumbing"}, headers=H["divya"]).get_json()
    assert j["duplicate_warning"] is True and j["same_problem"] == []
    # still allowed to create a separate ticket (never merged automatically)
    second = create(client, H["divya"], title="PC-12 will not boot").get_json()
    assert second["status"] == "Open" and second["duplicate_warning"] is True
    j = client.get("/tickets/duplicate-check", query_string={"location": "A101 - Seminar Hall"}, headers=H["divya"]).get_json()
    assert j["duplicate_warning"] is False


def test_T6_only_approvers_can_assign(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    ravi = uid(app, "ravi.tech@campus.edu")
    for who in ("karthik", "ravi", "finance"):
        assert client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}, headers=H[who]).status_code == 403
    assert client.patch("/tickets/%s/assign" % t, json={"technician_id": ravi}).status_code == 401
    d = get(client, H["admin"], t)
    assert d["status"] == "Open" and d["technician_id"] is None


def test_T7_valid_assignment(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    r = assign(client, H, app, t)
    assert r.status_code == 200
    tk = r.get_json()["ticket"]
    assert tk["status"] == "Assigned" and tk["technician_name"] == "Ravi Kumar"
    d = get(client, H["admin"], t)
    assert d["history"][-1]["action"] == "assigned"
    assert t in [x["ticket_code"] for x in client.get("/tickets", headers=H["ravi"]).get_json()["tickets"]]
    assert client.get("/tickets", headers=H["meena"]).get_json()["count"] == 0
    assert client.get("/tickets/" + t, headers=H["meena"]).status_code == 403
    assert assign(client, H, app, t).status_code == 409
    # the Super Admin can assign too
    t2 = create(client, H["karthik"], location="A101 - Seminar Hall").get_json()["ticket_id"]
    assert assign(client, H, app, t2, who="admin").status_code == 200


def test_T8_invalid_technician(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    r = client.patch("/tickets/%s/assign" % t, json={"technician_id": uid(app, "divya.staff@campus.edu")}, headers=H["manager"])
    assert r.status_code == 400 and "not 'technician'" in r.get_json()["error"]
    r = client.patch("/tickets/%s/assign" % t, json={"technician_id": uid(app, "old.tech@campus.edu")}, headers=H["manager"])
    assert r.status_code == 400 and "inactive" in r.get_json()["error"]
    assert client.patch("/tickets/%s/assign" % t, json={"technician_id": 99999}, headers=H["manager"]).status_code == 404
    assert get(client, H["admin"], t)["status"] == "Open"


def test_T9_full_approval_workflow(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    assign(client, H, app, t)
    # work cannot start before inspection + two approvals
    r = start(client, H, t)
    assert r.status_code == 409 and "after the Service Manager approves" in r.get_json()["error"]
    # only the assigned technician can send the inspection report
    assert review(client, H, t, tech="meena").status_code == 403
    assert client.post("/tickets/%s/review" % t, data={"findings": "short"}, headers=H["ravi"]).status_code == 400
    r = review(client, H, t)
    assert r.status_code == 201 and r.get_json()["ticket"]["status"] == "Pending Approval"
    # only the Service Manager / Super Admin approve; Management cannot
    assert decide_review(client, H, t, who="finance").status_code == 403
    assert decide_review(client, H, t, who="ravi").status_code == 403
    r = decide_review(client, H, t)
    assert r.status_code == 200 and r.get_json()["ticket"]["status"] == "Awaiting Quotation"
    # only Management (or Super Admin) prepare the quotation
    assert quote(client, H, t, who="manager").status_code == 403
    assert quote(client, H, t, who="ravi").status_code == 403
    assert quote(client, H, t, body={"items": []}).status_code == 400
    assert quote(client, H, t, body={"items": [{"kind": "material", "description": "x", "qty": 1, "unit_cost": 5}]}).status_code == 400
    assert quote(client, H, t, body={"items": [{"kind": "gift", "description": "Cable", "qty": 1, "unit_cost": 5}]}).status_code == 400
    r = quote(client, H, t)
    assert r.status_code == 201 and r.get_json()["total"] == 2250 and r.get_json()["ticket"]["status"] == "Quote Review"
    assert start(client, H, t).status_code == 409
    assert decide_quote(client, H, t, who="finance").status_code == 403
    r = decide_quote(client, H, t)
    assert r.status_code == 200 and r.get_json()["ticket"]["status"] == "Approved"
    assert start(client, H, t, who="meena").status_code == 403
    r = start(client, H, t)
    assert r.status_code == 200 and r.get_json()["ticket"]["status"] == "In Progress"
    d = get(client, H["ravi"], t)
    actions = [h["action"] for h in d["history"] if h["action"] != "attachment"]
    assert actions == ["created", "assigned", "inspected", "inspection approved", "quotation", "quotation approved", "started"]


def test_T10_invalid_transitions(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    for st, code in (("Resolved", 409), ("In Progress", 409), ("Assigned", 409), ("Approved", 409), ("Closed", 400)):
        r = client.patch("/tickets/%s/status" % t, json={"status": st, "note": "done"}, headers=H["admin"])
        assert r.status_code == code, (st, r.get_json())
    assert decide_review(client, H, t).status_code == 409
    assert decide_quote(client, H, t).status_code == 409
    d = get(client, H["admin"], t)
    assert d["status"] == "Open" and len(d["history"]) == 2


def test_T11_fix_needs_note_and_photo_and_only_reporter_closes(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    to_approved(client, H, app, t)
    start(client, H, t)
    assert client.patch("/tickets/%s/status" % t, json={"status": "Resolved", "note": "Fixed"}, headers=H["ravi"]).status_code == 409
    r = client.patch("/tickets/%s/status" % t, json={"status": "Awaiting Verification"}, headers=H["ravi"])
    assert r.status_code == 400 and "Describe what you fixed" in r.get_json()["error"]
    r = client.patch("/tickets/%s/status" % t, json={"status": "Awaiting Verification", "note": "Replaced SMPS"}, headers=H["ravi"])
    assert r.status_code == 400 and "photo" in r.get_json()["error"]
    assert fix(client, H, t).status_code == 200
    for who in ("ravi", "admin", "manager", "divya"):
        assert verify(client, H, t, rep=who).status_code == 403
    assert verify(client, H, t).status_code == 200
    d = get(client, H["karthik"], t)
    assert d["status"] == "Resolved" and d["resolved_at"] and d["fixed_at"]
    assert d["resolution"]["technician_name"] == "Ravi Kumar"
    assert sorted(a["kind"] for a in d["attachments"]) == ["fix", "report"]


def test_T11b_reporter_rejects_fix(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    to_approved(client, H, app, t)
    start(client, H, t)
    fix(client, H, t)
    assert client.patch("/tickets/%s/status" % t, json={"status": "In Progress"}, headers=H["karthik"]).status_code == 400
    assert client.patch("/tickets/%s/status" % t, json={"status": "In Progress", "note": "x y"}, headers=H["ravi"]).status_code == 403
    r = client.patch("/tickets/%s/status" % t, json={"status": "In Progress", "note": "Still no display"}, headers=H["karthik"])
    assert r.status_code == 200 and r.get_json()["ticket"]["fixed_at"] is None


def test_T12_metrics(app, client, H):
    ids = [create(client, H["karthik"], location="Room %d" % i).get_json()["id"] for i in range(4)]
    for tid in ids[:2]:
        full_cycle(client, H, app, tid)
    c = app.connect_db()
    for tid, hrs in ((ids[0], 2), (ids[1], 6)):
        res = c.execute("SELECT resolved_at FROM tickets WHERE ticket_id=?", (tid,)).fetchone()[0]
        c.execute("UPDATE tickets SET created_at=? WHERE ticket_id=?", (tracker.iso(tracker.parse_iso(res) - timedelta(hours=hrs)), tid))
    c.close()
    m = client.get("/dashboard/metrics", headers=H["manager"]).get_json()
    assert m["open_count"] == 2 and m["resolved_count"] == 2 and m["unassigned_count"] == 2
    assert m["avg_resolution_hours"] == 4.0 and m["avg_resolution_time"] == "4h"
    assert m["status_counts"]["Open"] == 2 and m["status_counts"]["Resolved"] == 2
    ravi_row = [t for t in m["technician_workload"] if t["name"] == "Ravi Kumar"][0]
    assert ravi_row["resolved"] == 2 and ravi_row["avg_resolution_hours"] == 4.0
    for who in ("admin", "manager", "finance"):
        assert client.get("/dashboard/metrics", headers=H[who]).status_code == 200
    for who in ("ravi", "karthik"):
        assert client.get("/dashboard/metrics", headers=H[who]).status_code == 403


def test_T13_unknown_id(client, H):
    for path in ("/tickets/TKT-99999", "/tickets/99999", "/tickets/not-a-ticket"):
        r = client.get(path, headers=H["admin"])
        assert r.status_code == 404 and "not found" in r.get_json()["error"]
    assert client.patch("/tickets/TKT-99999/status", json={"status": "In Progress"}, headers=H["admin"]).status_code == 404
    assert client.patch("/tickets/TKT-99999/assign", json={"technician_id": 2}, headers=H["manager"]).status_code == 404


def test_T14_concurrent_assignment(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    ravi, meena = uid(app, "ravi.tech@campus.edu"), uid(app, "meena.tech@campus.edu")
    results, barrier = [], threading.Barrier(8)

    def worker(tech):
        c = app.test_client()
        barrier.wait()
        results.append(c.patch("/tickets/%s/assign" % t, json={"technician_id": tech}, headers=H["manager"]).status_code)
    threads = [threading.Thread(target=worker, args=(ravi if i % 2 else meena,)) for i in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sorted(results).count(200) == 1 and all(c == 409 for c in results if c != 200), results
    d = get(client, H["admin"], t)
    assert len([h for h in d["history"] if h["action"] == "assigned"]) == 1


# ================================================================ approval workflow details
def test_W1_money_is_visible_to_the_three_admin_levels_only(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    to_approved(client, H, app, t)
    for who in ("admin", "manager", "finance"):
        d = get(client, H[who], t)
        assert d["reviews"][0]["rough_cost"] == 2000
        assert d["quotations"][0]["total"] == 2250 and len(d["quotations"][0]["items"]) == 2
        row = [x for x in client.get("/tickets", headers=H[who]).get_json()["tickets"] if x["ticket_code"] == t][0]
        assert row["cost_total"] == 2250 and row["rough_cost"] == 2000
    # the technician sees the approved work list WITHOUT prices; the reporter sees nothing
    d = get(client, H["ravi"], t)
    assert "quotations" not in d and "rough_cost" not in d["reviews"][0]
    assert d["approved_work"] == [{"kind": "material", "description": "SMPS 450W", "qty": 1.0},
                                  {"kind": "labour", "description": "Fitting and testing", "qty": 2.0}]
    for who in ("karthik", "ravi"):
        blobs = [client.get("/tickets/" + t, headers=H[who]).data, client.get("/tickets", headers=H[who]).data,
                 client.get("/tickets/export.csv", headers=H[who]).data, client.get("/notifications", headers=H[who]).data]
        for b in blobs:
            text = b.decode("utf-8", "ignore")
            assert "2250" not in text and "2,250" not in text and "1850" not in text and "cost_total" not in text
    assert "reviews" not in get(client, H["karthik"], t)
    csv_admin = client.get("/tickets/export.csv", headers=H["finance"]).data.decode("utf-8-sig")
    assert "Approved cost (INR)" in csv_admin and "2250" in csv_admin


def test_W2_rejections_and_revised_quotation(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    assign(client, H, app, t)
    review(client, H, t)
    assert decide_review(client, H, t, "reject").status_code == 400        # reason needed
    app.outbox.clear()
    r = decide_review(client, H, t, "reject", "Check the power cable first")
    assert r.status_code == 200 and r.get_json()["ticket"]["status"] == "Assigned"
    assert [m["to"] for m in app.outbox] == ["ravi.tech@campus.edu"]
    review(client, H, t, findings="Cable fine, SMPS dead (tested with spare)")
    decide_review(client, H, t)
    app.outbox.clear()
    quote(client, H, t)
    assert {m["to"] for m in app.outbox} == {"manager@campus.edu", "admin@campus.edu"}
    # Management may revise while it waits: the old one is superseded
    q2 = dict(QUOTE, items=[{"kind": "material", "description": "SMPS 400W", "qty": 1, "unit_cost": 1500}])
    assert quote(client, H, t, body=q2).status_code == 201
    st = [r[0] for r in sql(app, "SELECT status FROM quotations ORDER BY quotation_id")]
    assert st == ["superseded", "pending"]
    assert decide_quote(client, H, t, "reject").status_code == 400
    r = decide_quote(client, H, t, "reject", "Get a branded SMPS")
    assert r.status_code == 200 and r.get_json()["ticket"]["status"] == "Awaiting Quotation"
    q = client.get("/quotations/queue", headers=H["finance"]).get_json()
    assert q["waiting"][0]["sent_back"]["note"] == "Get a branded SMPS"
    quote(client, H, t)
    assert decide_quote(client, H, t).get_json()["ticket"]["status"] == "Approved"
    # decided quotations are locked
    c = app.connect_db()
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("UPDATE quotations SET total = 1 WHERE status = 'approved'")
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("UPDATE reviews SET findings = 'changed'")
    c.close()


def test_W3_sla_clock_pauses_while_waiting_for_approval(app, client, H):
    t = create(client, H["karthik"], priority="High").get_json()["id"]
    assign(client, H, app, t)
    review(client, H, t)
    d = get(client, H["manager"], t)
    assert d["sla_paused"] is True and d["overdue"] is False
    # pretend it waited 30 hours for approvals (longer than the 8 h target)
    c = app.connect_db()
    old = tracker.iso(tracker.utcnow() - timedelta(hours=30))
    c.execute("UPDATE tickets SET sla_paused_at = ?, created_at = ?, due_at = ? WHERE ticket_id = ?",
              (old, tracker.iso(tracker.utcnow() - timedelta(hours=31)),
               tracker.iso(tracker.utcnow() - timedelta(hours=31) + timedelta(hours=8)), t))
    c.close()
    assert get(client, H["manager"], t)["overdue"] is False
    decide_review(client, H, t)
    quote(client, H, t)
    decide_quote(client, H, t)
    d = get(client, H["manager"], t)
    assert d["sla_paused"] is False and d["sla_paused_secs"] >= 30 * 3600 - 5
    assert d["overdue"] is False and 5 * 3600 < d["sla_seconds_remaining"] <= 7 * 3600 + 60


def test_W4_escalation_to_super_admin(app, client, H):
    t = create(client, H["karthik"]).get_json()["id"]
    assign(client, H, app, t)
    review(client, H, t)
    app.outbox.clear()
    assert app.run_jobs()["escalated"] == 0
    c = app.connect_db()
    c.execute("UPDATE tickets SET stage_since = ? WHERE ticket_id = ?", (tracker.iso(tracker.utcnow() - timedelta(hours=13)), t))
    c.close()
    assert app.run_jobs()["escalated"] == 1
    assert {m["to"] for m in app.outbox} >= {"admin@campus.edu", "manager@campus.edu"}
    assert any("Escalation" in m["subject"] for m in app.outbox if m["to"] == "admin@campus.edu")
    assert app.run_jobs()["escalated"] == 0                              # only once per stage
    assert get(client, H["admin"], t)["escalated_at"]
    decide_review(client, H, t)
    quote(client, H, t)
    c = app.connect_db()
    c.execute("UPDATE tickets SET stage_since = ? WHERE ticket_id = ?", (tracker.iso(tracker.utcnow() - timedelta(hours=13)), t))
    c.close()
    assert app.run_jobs()["escalated"] == 1                              # quotation stage escalates separately


def test_W5_overdue_alert_to_service_manager(app, client, H):
    t = create(client, H["karthik"], priority="High").get_json()["id"]
    c = app.connect_db()
    c.execute("UPDATE tickets SET due_at = ? WHERE ticket_id = ?", (tracker.iso(tracker.utcnow() - timedelta(minutes=5)), t))
    c.close()
    app.outbox.clear()
    assert app.run_jobs()["overdue"] == 1
    assert [m["to"] for m in app.outbox] == ["manager@campus.edu"] and "Overdue" in app.outbox[0]["subject"]
    assert app.run_jobs()["overdue"] == 0


# ================================================================ emergency
def emergency(client, h, **over):
    data = {"emergency_type": "Sparking wires / electric shock", "location": "A101 - Seminar Hall",
            "description": "Socket near stage is sparking", "lat": "10.9330", "lng": "76.9786",
            "terms_accepted": "1", "confirm": "EMERGENCY"}
    data.update(over)
    return client.post("/tickets/emergency", data={k: v for k, v in data.items() if v is not None}, headers=h,
                       content_type="multipart/form-data")


def test_E1_emergency_needs_terms_and_typed_confirmation(app, client, H):
    assert emergency(client, H["karthik"], terms_accepted=None).status_code == 400
    assert emergency(client, H["karthik"], confirm="yes").status_code == 400
    assert emergency(client, H["karthik"], emergency_type="Bored").status_code == 400
    assert emergency(client, H["karthik"], lat=None).status_code == 400
    assert ticket_count(app) == 0


def test_E2_emergency_alerts_everyone_and_skips_approvals(app, client, H):
    client.post("/me/location", json={"lat": 10.9335, "lng": 76.9790}, headers=H["ravi"])
    app.outbox.clear()
    r = emergency(client, H["karthik"])
    assert r.status_code == 201
    j = r.get_json()
    tk = j["ticket"]
    assert tk["is_emergency"] and tk["priority"] == "High" and tk["category"] == "Electrical"
    assert tk["status"] == "Assigned" and j["auto_assigned"]["technician_name"] == "Ravi Kumar"
    to = {m["to"] for m in app.outbox}
    assert {"admin@campus.edu", "manager@campus.edu", "finance@campus.edu", "ravi.tech@campus.edu"} <= to
    assert all("[EMERGENCY]" in m["subject"] for m in app.outbox)
    # red banner: each admin + the technician sees the alert until they press "Seen"
    for who in ("admin", "manager", "finance", "ravi"):
        assert [a["ticket_code"] for a in client.get("/sync", headers=H[who]).get_json()["alerts"]] == [j["ticket_id"]]
    assert client.get("/sync", headers=H["meena"]).get_json()["alerts"] == []
    assert client.get("/sync", headers=H["karthik"]).get_json()["alerts"] == []
    assert client.post("/tickets/%s/ack" % j["id"], headers=H["manager"]).status_code == 200
    assert client.get("/sync", headers=H["manager"]).get_json()["alerts"] == []
    d = get(client, H["admin"], j["id"])
    assert [s["name"] for s in d["seen_by"]] == ["Suresh Babu"] and d["seen_by"][0]["role_label"] == "Service Manager"
    # no inspection / approval: the technician starts straight away
    assert review(client, H, j["id"]).status_code == 409
    assert start(client, H, j["id"]).status_code == 200
    assert fix(client, H, j["id"]).status_code == 200
    # the cost is recorded afterwards by Management and approved by the Service Manager
    assert get(client, H["finance"], j["id"])["can"]["quote"] is True
    assert quote(client, H, j["id"]).status_code == 201
    assert decide_quote(client, H, j["id"]).status_code == 200
    assert get(client, H["admin"], j["id"])["status"] == "Awaiting Verification"
    assert verify(client, H, j["id"]).status_code == 200


def test_E3_one_emergency_per_hour_and_false_alarms_are_recorded(app, client, H):
    j = emergency(client, H["karthik"]).get_json()
    r = emergency(client, H["karthik"], location="C401 - Library")
    assert r.status_code == 429 and "one emergency per hour" in r.get_json()["error"]
    assert emergency(client, H["divya"], location="C401 - Library").status_code == 201
    assert client.post("/tickets/%s/downgrade" % j["id"], json={"reason": "Only a loose plug"}, headers=H["ravi"]).status_code == 403
    app.outbox.clear()
    r = client.post("/tickets/%s/downgrade" % j["id"], json={"reason": "Only a loose plug"}, headers=H["manager"])
    assert r.status_code == 200 and r.get_json()["ticket"]["is_emergency"] is False
    assert "karthik@student.campus.edu" in {m["to"] for m in app.outbox}
    users = client.get("/users", headers=H["admin"]).get_json()["users"]
    assert [u["false_emergencies"] for u in users if u["email"] == "karthik@student.campus.edu"] == [1]
    # now a normal ticket: it has to follow the approval workflow
    assign(client, H, app, j["id"])
    assert start(client, H, j["id"]).status_code == 409


# ================================================================ Me too + merge
def test_D1_me_too_joins_the_same_problem(app, client, H):
    t = create(client, H["karthik"], priority="Low", category="Electrical", title="Fan not working").get_json()
    tid = t["id"]
    # joining needs the same room
    assert client.post("/tickets/%d/join" % tid, data={"location": "C401 - Library"}, headers=H["divya"]).status_code == 403
    r = client.post("/tickets/%d/join" % tid, data={"location": ROOM + " \u00b7 back row", "note": "Fan near my seat too"},
                    headers=H["divya"], content_type="multipart/form-data")
    assert r.status_code == 201 and r.get_json()["affected_count"] == 2
    assert client.post("/tickets/%d/join" % tid, data={"location": ROOM}, headers=H["divya"]).status_code == 409
    assert client.post("/tickets/%d/join" % tid, data={"location": ROOM}, headers=H["karthik"]).status_code == 409
    # the co-reporter can now follow the ticket
    assert get(client, H["divya"], tid)["affected_count"] == 2
    assert tid in [x["id"] for x in client.get("/tickets", headers=H["divya"]).get_json()["tickets"]]
    # third person -> priority goes up one level and the deadline gets shorter
    r = client.post("/tickets/%d/join" % tid, data={"location": ROOM, "photo": (io.BytesIO(PNG), "fan.png", "image/png")},
                    headers=H["nisha"], content_type="multipart/form-data")
    assert r.get_json()["priority_raised_to"] == "Medium"
    d = get(client, H["admin"], tid)
    assert d["priority"] == "Medium" and d["affected_count"] == 3 and len(d["attachments"]) == 2
    assert any(h["action"] == "priority raised" for h in d["history"])
    # everyone who reported is told when it is fixed; only the first reporter closes it
    to_approved(client, H, app, tid)
    start(client, H, tid)
    app.outbox.clear()
    fix(client, H, tid)
    assert [m["to"] for m in app.outbox] == ["karthik@student.campus.edu"]
    assert sql(app, "SELECT COUNT(*) FROM notifications WHERE ticket_id = ? AND message LIKE '%%was fixed%%'", (tid,))[0][0] == 3
    assert verify(client, H, tid, rep="divya").status_code == 403
    assert verify(client, H, tid).status_code == 200
    # any of them may reopen
    r = client.patch("/tickets/%d/status" % tid, json={"status": "Open", "note": "Stopped again"}, headers=H["nisha"])
    assert r.status_code == 200


def test_D2_merge_moves_photos_and_reporters_and_can_be_undone(app, client, H):
    a = create(client, H["karthik"], category="Electrical", title="Light flickering").get_json()["id"]
    b = create(client, H["divya"], category="Electrical", title="Tube light blinking").get_json()["id"]
    assert get(client, H["manager"], a)["possible_duplicates"][0]["id"] == b
    appr = client.get("/approvals", headers=H["manager"]).get_json()
    assert {(p["a"]["id"], p["b"]["id"]) for p in appr["duplicates"]} == {(a, b)}
    assert client.post("/tickets/%d/merge" % b, json={"into": a}, headers=H["karthik"]).status_code == 403
    assert client.post("/tickets/%d/merge" % b, json={"into": b}, headers=H["manager"]).status_code == 400
    app.outbox.clear()
    r = client.post("/tickets/%d/merge" % b, json={"into": a, "note": "Same tube light"}, headers=H["manager"])
    assert r.status_code == 200
    da, db_ = get(client, H["admin"], a), get(client, H["admin"], b)
    assert db_["status"] == "Duplicate" and db_["merged_into_code"] == "TKT-%d" % a
    assert len(da["attachments"]) == 2 and da["affected_count"] == 2 and da["merged_from"][0]["id"] == b
    assert "divya.staff@campus.edu" in {m["to"] for m in app.outbox}
    assert get(client, H["divya"], a)["id"] == a                       # the merged reporter follows the original now
    c = client.get("/tickets/%d/comments" % a, headers=H["admin"]).get_json()["comments"]
    assert "Merged from TKT-%d" % b in c[-1]["body"]
    # undo
    assert client.post("/tickets/%d/unmerge" % b, headers=H["ravi"]).status_code == 403
    r = client.post("/tickets/%d/unmerge" % b, headers=H["manager"])
    assert r.status_code == 200 and r.get_json()["ticket"]["status"] == "Open"
    da, db_ = get(client, H["admin"], a), get(client, H["admin"], b)
    assert len(da["attachments"]) == 1 and len(db_["attachments"]) == 1 and da["affected_count"] == 1
    assert client.get("/tickets/%d" % a, headers=H["divya"]).status_code == 403
    assert client.post("/tickets/%d/unmerge" % b, headers=H["manager"]).status_code == 409


def test_D3_technician_can_merge_into_own_ticket(app, client, H):
    a = create(client, H["karthik"], category="Electrical").get_json()["id"]
    b = create(client, H["divya"], category="Electrical").get_json()["id"]
    assign(client, H, app, a)
    assert client.post("/tickets/%d/merge" % b, json={"into": a}, headers=H["meena"]).status_code == 403
    assert client.post("/tickets/%d/merge" % b, json={"into": a}, headers=H["ravi"]).status_code == 200


# ================================================================ edit / cancel / delete
def test_X1_edit_permissions(app, client, H):
    t = create(client, H["karthik"], priority="Low").get_json()["id"]
    # reporter edits before the visit, no reason needed
    r = client.patch("/tickets/%d" % t, json={"title": "Lab PC not booting at all", "priority": "High"}, headers=H["karthik"])
    assert r.status_code == 200
    tk = r.get_json()["ticket"]
    assert tk["priority"] == "High"
    assert tracker.parse_iso(tk["due_at"]) - tracker.parse_iso(tk["created_at"]) == timedelta(hours=8)
    assert client.patch("/tickets/%d" % t, json={"title": "Hacked title"}, headers=H["divya"]).status_code == 403
    assert client.patch("/tickets/%d" % t, json={"title": "Management edit"}, headers=H["finance"]).status_code == 403
    assign(client, H, app, t)
    review(client, H, t)
    r = client.patch("/tickets/%d" % t, json={"title": "Changed after visit"}, headers=H["karthik"])
    assert r.status_code == 403 and "before the technician has inspected" in r.get_json()["error"]
    # technician: only category / location, and only with a reason
    assert client.patch("/tickets/%d" % t, json={"title": "Tech title"}, headers=H["ravi"]).status_code == 403
    assert client.patch("/tickets/%d" % t, json={"category": "Electrical"}, headers=H["ravi"]).status_code == 400
    r = client.patch("/tickets/%d" % t, json={"category": "Electrical", "reason": "Wall socket fault, not the PC"}, headers=H["ravi"])
    assert r.status_code == 200 and r.get_json()["ticket"]["category"] == "Electrical"
    # Service Manager: anything, with a reason
    assert client.patch("/tickets/%d" % t, json={"description": "New text"}, headers=H["manager"]).status_code == 400
    assert client.patch("/tickets/%d" % t, json={"description": "New text", "reason": "Clarified"}, headers=H["manager"]).status_code == 200
    h = [x for x in get(client, H["admin"], t)["history"] if x["action"] == "edited"]
    assert len(h) == 3 and "Category: IT / Computers \u2192 Electrical" in h[1]["note"] and "Wall socket" in h[1]["note"]


def test_X2_cancel_restore_and_permanent_delete(app, client, H):
    t = create(client, H["karthik"]).get_json()["id"]
    assert client.post("/tickets/%d/cancel" % t, json={"reason": "x"}, headers=H["karthik"]).status_code == 400
    assert client.post("/tickets/%d/cancel" % t, json={"reason": "It works now"}, headers=H["divya"]).status_code == 403
    r = client.post("/tickets/%d/cancel" % t, json={"reason": "It works now"}, headers=H["karthik"])
    assert r.status_code == 200 and r.get_json()["ticket"]["status"] == "Cancelled"
    assert client.post("/tickets/%d/restore" % t, headers=H["karthik"]).status_code == 403
    r = client.post("/tickets/%d/restore" % t, headers=H["manager"])
    assert r.status_code == 200 and r.get_json()["ticket"]["status"] == "Open"
    # reporter can no longer cancel once inspected; the Service Manager can
    assign(client, H, app, t)
    review(client, H, t)
    assert client.post("/tickets/%d/cancel" % t, json={"reason": "Not needed"}, headers=H["karthik"]).status_code == 403
    assert client.post("/tickets/%d/cancel" % t, json={"reason": "Lab closing for renovation"}, headers=H["manager"]).status_code == 200
    # restore goes back to where it was
    assert client.post("/tickets/%d/restore" % t, headers=H["admin"]).get_json()["ticket"]["status"] == "Pending Approval"
    # permanent delete: Super Admin only, typed confirmation, logged, files removed
    assert client.delete("/tickets/%d" % t, json={"confirm": "DELETE", "reason": "Test"}, headers=H["manager"]).status_code == 403
    assert client.delete("/tickets/%d" % t, json={"confirm": "yes", "reason": "Test ticket"}, headers=H["admin"]).status_code == 400
    assert len(os.listdir(app.config["UPLOAD_DIR"])) == 1
    r = client.delete("/tickets/%d" % t, json={"confirm": "DELETE", "reason": "Test ticket"}, headers=H["admin"])
    assert r.status_code == 200
    assert client.get("/tickets/%d" % t, headers=H["admin"]).status_code == 404
    assert sql(app, "SELECT COUNT(*) FROM ticket_history WHERE ticket_id = ?", (t,))[0][0] == 0
    assert sql(app, "SELECT COUNT(*) FROM reviews WHERE ticket_id = ?", (t,))[0][0] == 0
    assert os.listdir(app.config["UPLOAD_DIR"]) == []
    log = client.get("/deleted-tickets", headers=H["admin"]).get_json()["deleted"]
    assert log[0]["ticket_code"] == "TKT-%d" % t and log[0]["reason"] == "Test ticket"
    # the record tables still refuse ordinary deletes
    t2 = create(client, H["karthik"]).get_json()["id"]
    c = app.connect_db()
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("DELETE FROM ticket_history WHERE ticket_id = ?", (t2,))
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("UPDATE ticket_history SET note = 'tampered'")
    c.close()


# ================================================================ assets, maintenance, availability, money
def test_A1_asset_history_and_replace_advice(app, client, H):
    assert client.post("/assets", json={"name": "AC", "kind": "Air conditioner", "room_label": ROOM}, headers=H["karthik"]).status_code == 403
    r = client.post("/assets", json={"name": "Split AC 2 ton", "kind": "Air conditioner", "room_label": ROOM, "purchase_cost": 40000},
                    headers=H["manager"])
    assert r.status_code == 201
    a = r.get_json()["asset"]
    assert a["code"] == "AC-A305-01" and a["block"] == "A Block"
    assert client.post("/assets", json={"code": "AC-A305-01", "name": "Dup", "kind": "Air conditioner", "room_label": ROOM},
                       headers=H["manager"]).status_code == 409
    ids = []
    for i in range(4):
        t = create(client, H["karthik"], category="Air Conditioning", title="AC not cooling %d" % i, asset_id=a["asset_id"]).get_json()["id"]
        full_cycle(client, H, app, t)
        ids.append(t)
    j = client.get("/assets/%d" % a["asset_id"], headers=H["finance"]).get_json()
    assert j["asset"]["repairs"] == 4 and j["asset"]["total_cost"] == 9000
    assert "Consider replacing" in j["asset"]["advice"] and len(j["tickets"]) == 4 and j["tickets"][0]["cost"] == 2250
    # technicians see the history without money, students not at all
    j = client.get("/assets/%d" % a["asset_id"], headers=H["ravi"]).get_json()
    assert j["asset"]["repairs"] == 4 and "total_cost" not in j["asset"] and "cost" not in j["tickets"][0]
    assert client.get("/assets/%d" % a["asset_id"], headers=H["karthik"]).status_code == 403
    lst = client.get("/assets", query_string={"room": ROOM + " \u00b7 PC-1"}, headers=H["karthik"]).get_json()["assets"]
    assert lst == [{"asset_id": a["asset_id"], "code": "AC-A305-01", "name": "Split AC 2 ton", "kind": "Air conditioner", "room_label": ROOM}]


def test_M1_scheduled_maintenance_creates_tickets(app, client, H):
    ravi = uid(app, "ravi.tech@campus.edu")
    body = {"title": "AC servicing - A305", "category": "Air Conditioning", "priority": "Low", "location": ROOM,
            "every_n": 3, "unit": "months", "technician_id": ravi}
    assert client.post("/maintenance", json=body, headers=H["finance"]).status_code == 403
    assert client.post("/maintenance", json=dict(body, start_date="2001-01-01"), headers=H["manager"]).status_code == 400
    r = client.post("/maintenance", json=body, headers=H["manager"])
    assert r.status_code == 201
    pid = r.get_json()["plan"]["plan_id"]
    res = app.run_jobs()
    assert len(res["created"]) == 1
    t = res["created"][0]
    d = get(client, H["ravi"], t)
    assert d["status"] == "Approved" and d["source"] == "scheduled" and d["technician_name"] == "Ravi Kumar"
    assert d["plan"]["title"] == "AC servicing - A305"
    plan = client.get("/maintenance", headers=H["manager"]).get_json()["plans"][0]
    today = tracker.local_today()
    assert plan["next_due"] == tracker.add_interval(today, 3, "months").isoformat() and plan["count"] == 1
    assert app.run_jobs()["created"] == []                               # not due again
    # pre-approved: the technician starts straight away; the Service Manager (creator) confirms
    assert start(client, H, t).status_code == 200
    assert fix(client, H, t).status_code == 200
    assert verify(client, H, t, rep="manager").status_code == 200
    # due again while the previous one is open -> no pile-up
    client.post("/maintenance/%d/run" % pid, headers=H["manager"])
    c = app.connect_db()
    c.execute("UPDATE maintenance_plans SET next_due = ? WHERE plan_id = ?", (today.isoformat(), pid))
    c.close()
    assert app.run_jobs()["created"] == []
    assert client.post("/maintenance/%d/run" % pid, headers=H["manager"]).status_code == 409
    assert tracker.add_interval(tracker.date(2026, 1, 31), 1, "months") == tracker.date(2026, 2, 28)


def test_L1_technician_leave_is_respected(app, client, H):
    ravi, meena = uid(app, "ravi.tech@campus.edu"), uid(app, "meena.tech@campus.edu")
    client.post("/me/location", json={"lat": 10.9335, "lng": 76.9790}, headers=H["ravi"])     # very close
    client.post("/me/location", json={"lat": 10.9500, "lng": 76.9900}, headers=H["meena"])    # ~2 km
    assert client.patch("/users/%d/availability" % ravi, json={"availability": "on_leave"}, headers=H["meena"]).status_code == 403
    assert client.patch("/users/%d/availability" % ravi, json={"availability": "holiday"}, headers=H["ravi"]).status_code == 400
    r = client.patch("/users/%d/availability" % ravi, json={"availability": "on_leave", "note": "Till Monday"}, headers=H["ravi"])
    assert r.status_code == 200 and r.get_json()["user"]["availability"] == "on_leave"
    t = create(client, H["karthik"]).get_json()
    assert t["auto_assigned"]["technician_name"] == "Meena Sundar"
    t2 = create(client, H["karthik"], location="A101 - Seminar Hall").get_json()
    client.post("/tickets/%d/cancel" % t2["id"], json={"reason": "test"}, headers=H["manager"])
    t3 = create(client, H["divya"], location="C401 - Library", lat="11.5", lng="77.5").get_json()
    client.patch("/tickets/%d/reassign" % t3["id"], json={"technician_id": ravi, "reason": "closer"}, headers=H["manager"])
    r = client.patch("/tickets/%d/reassign" % t3["id"], json={"technician_id": ravi, "reason": "closer"}, headers=H["manager"])
    assert r.status_code == 409 and "on leave" in r.get_json()["error"]
    # off shift: skipped by auto-assign, but called in for an emergency if nobody else is free
    client.patch("/users/%d/availability" % meena, json={"availability": "off_shift"}, headers=H["manager"])
    assert create(client, H["karthik"], location="B101 - Classroom").get_json()["auto_assigned"] is None
    e = emergency(client, H["karthik"]).get_json()
    assert e["auto_assigned"]["technician_name"] == "Meena Sundar"
    techs = {x["name"]: x for x in client.get("/technicians", headers=H["manager"]).get_json()["technicians"]}
    assert techs["Ravi Kumar"]["availability_label"] == "On leave" and techs["Meena Sundar"]["availability"] == "off_shift"


def test_S1_monthly_spending_report_and_budget(app, client, H):
    t1 = create(client, H["karthik"]).get_json()["id"]
    t2 = create(client, H["divya"], category="Plumbing", location="B004 - Wash Room").get_json()["id"]
    to_approved(client, H, app, t1)
    to_approved(client, H, app, t2, tech="meena")
    month = tracker.local_today().strftime("%Y-%m")
    assert client.get("/reports/spending", headers=H["ravi"]).status_code == 403
    assert client.put("/settings/budget", json={"monthly_budget": 10000}, headers=H["manager"]).status_code == 403
    assert client.put("/settings/budget", json={"monthly_budget": 10000}, headers=H["finance"]).status_code == 200
    r = client.get("/reports/spending", query_string={"month": month}, headers=H["finance"]).get_json()
    assert r["total"] == 4500 and r["material_total"] == 3700 and r["labour_total"] == 800 and r["count"] == 2
    assert r["by_category"] == {"Plumbing": 2250, "IT / Computers": 2250}
    assert r["by_block"] == {"A Block": 2250, "B Block": 2250}
    assert r["budget"] == 10000 and r["remaining"] == 5500 and r["used_pct"] == 45.0
    assert r["trend"][-1] == {"month": month, "total": 4500} and len(r["trend"]) == 6
    assert client.get("/reports/spending", query_string={"month": "2001-01"}, headers=H["finance"]).get_json()["total"] == 0
    assert client.get("/reports/spending", query_string={"month": "bad"}, headers=H["finance"]).status_code == 400
    csv_ = client.get("/reports/spending.csv", query_string={"month": month}, headers=H["admin"]).data.decode("utf-8-sig")
    assert "TKT-%d" % t1 in csv_ and "4500" in csv_
    assert client.get("/dashboard/metrics", headers=H["finance"]).get_json()["spend_month_total"] == 4500


# ================================================================ phone push
def test_P0_push_subscription_and_encryption(app, client, H):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    meta = client.get("/meta").get_json()
    assert meta["push"]["enabled"] and len(webpush.b64u_decode(meta["push"]["public_key"])) == 65
    ua = ec.generate_private_key(ec.SECP256R1())
    ua_pub = ua.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = os.urandom(16)
    sub = {"endpoint": "https://push.example.com/abc", "keys": {"p256dh": webpush.b64u(ua_pub), "auth": webpush.b64u(auth)}}
    assert client.post("/push/subscribe", json=dict(sub, endpoint="http://insecure"), headers=H["manager"]).status_code == 400
    assert client.post("/push/subscribe", json=sub, headers=H["manager"]).status_code == 201
    app.pushbox.clear()
    emergency(client, H["karthik"])
    pushed = [p for p in app.pushbox if p["user_id"] == uid(app, "manager@campus.edu")]
    assert pushed and pushed[0]["data"]["urgent"] is True and pushed[0]["data"]["title"].startswith("EMERGENCY")
    # the encrypted body decrypts with the browser's keys (RFC 8291)
    body = webpush.encrypt(json.dumps({"hello": "rtc"}).encode(), sub["keys"]["p256dh"], sub["keys"]["auth"])
    salt, rs, idlen = body[:16], struct.unpack("!I", body[16:20])[0], body[20]
    server_pub = body[21:21 + idlen]
    shared = ua.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), server_pub))
    ikm = webpush._hkdf(auth, shared, b"WebPush: info\x00" + ua_pub + server_pub, 32)
    cek = webpush._hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = webpush._hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    plain = AESGCM(cek).decrypt(nonce, body[21 + idlen:], None)
    assert rs == 4096 and plain.rstrip(b"\x00")[:-1] == b'{"hello": "rtc"}'
    # the VAPID token is a valid ES256 JWT for the push service
    v = webpush.Vapid(str(app.config["UPLOAD_DIR"]) + "/../vapid_private.pem")
    tok = v.token("https://push.example.com", "mailto:x@y.z")
    head = json.loads(webpush.b64u_decode(tok.split(".")[0]))
    assert head == {"typ": "JWT", "alg": "ES256"} and len(webpush.b64u_decode(tok.split(".")[2])) == 64


# ================================================================ accounts + production features
def test_X3_login_rules(client):
    assert client.post("/auth/login", json={"email": "admin@campus.edu", "password": "wrong"}).status_code == 401
    assert client.post("/auth/login", json={"email": "nobody@campus.edu", "password": "demo123"}).status_code == 401
    assert client.post("/auth/login", json={}).status_code == 400
    assert client.post("/auth/login", json={"email": "old.tech@campus.edu", "password": "demo123"}).status_code == 403
    r = client.post("/auth/login", json={"email": "ADMIN@campus.edu", "password": "demo123"})
    assert r.status_code == 200 and r.get_json()["role"] == "superadmin"
    assert r.get_json()["user"]["role_label"] == "Super Admin"
    assert client.get("/tickets").status_code == 401
    assert client.get("/tickets", headers={"Authorization": "Bearer forged"}).status_code == 401


def test_X4_reporter_privacy(client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    assert client.get("/tickets/" + t, headers=H["divya"]).status_code == 403
    assert client.get("/tickets", headers=H["divya"]).get_json()["count"] == 0
    assert client.get("/tickets", headers=H["karthik"]).get_json()["count"] == 1
    for who in ("admin", "manager", "finance"):
        assert client.get("/tickets", headers=H[who]).get_json()["count"] == 1
    assert client.post("/tickets/%s/notes" % t, json={"note": "hack"}, headers=H["divya"]).status_code == 403


def test_X5_return_reassign_reopen_and_feedback(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    to_approved(client, H, app, t)
    start(client, H, t)
    assert client.patch("/tickets/%s/status" % t, json={"status": "Open", "note": "x y z"}, headers=H["ravi"]).status_code == 403
    assert client.patch("/tickets/%s/status" % t, json={"status": "Open"}, headers=H["manager"]).status_code == 400
    meena = uid(app, "meena.tech@campus.edu")
    assert client.patch("/tickets/%s/reassign" % t, json={"technician_id": meena}, headers=H["manager"]).status_code == 400
    r = client.patch("/tickets/%s/reassign" % t, json={"technician_id": meena, "reason": "Ravi on leave"}, headers=H["manager"])
    assert r.status_code == 200
    tk = r.get_json()["ticket"]
    assert tk["technician_name"] == "Meena Sundar" and tk["status"] == "Approved"       # new technician must start again
    assert client.get("/tickets/" + t, headers=H["ravi"]).status_code == 403
    start(client, H, t, who="meena")
    fix(client, H, t, tech="meena")
    verify(client, H, t)
    assert client.post("/tickets/%s/feedback" % t, json={"rating": 5}, headers=H["karthik"]).status_code == 201
    assert client.patch("/tickets/%s/status" % t, json={"status": "Open", "note": "again"}, headers=H["meena"]).status_code == 403
    r = client.patch("/tickets/%s/status" % t, json={"status": "Open", "note": "Still not booting"}, headers=H["karthik"])
    assert r.status_code == 200 and r.get_json()["ticket"]["technician_id"] is None


def test_X6_filters_and_search(app, client, H):
    create(client, H["karthik"], department="AI&DS", priority="Low", location="A1")
    create(client, H["karthik"], department="CSE", priority="High", category="Network / Wi-Fi", location="B2")
    j = client.get("/tickets?department=AI%26DS", headers=H["admin"]).get_json()
    assert j["count"] == 1 and j["tickets"][0]["department"] == "AI&DS"
    j = client.get("/tickets?priority=High", headers=H["admin"]).get_json()
    assert j["count"] == 1 and j["tickets"][0]["category"] == "Network / Wi-Fi"
    assert client.get("/tickets?priority=High,Low", headers=H["admin"]).get_json()["count"] == 2
    assert client.get("/tickets?q=TKT-1", headers=H["admin"]).get_json()["count"] >= 1
    assert client.get("/tickets?priority=bogus", headers=H["admin"]).status_code == 400
    assert client.get("/tickets?stage=active", headers=H["admin"]).get_json()["count"] == 2
    today = tracker.utcnow().date().isoformat()
    assert client.get("/tickets?date_from=%s&date_to=%s" % (today, today), headers=H["admin"]).get_json()["count"] == 2


def test_X7_health(client):
    j = client.get("/health").get_json()
    assert j["status"] == "ok" and j["database"] == "ok" and j["version"] == 2


@pytest.fixture()
def empty_app(tmp_path):
    a = tracker.create_app({"DATABASE": str(tmp_path / "prod.db"), "UPLOAD_DIR": str(tmp_path / "up"), "TESTING": True})
    a.init_db()
    return a


def test_P1_first_run_setup_creates_super_admin_once(empty_app):
    c = empty_app.test_client()
    assert c.get("/setup/status").get_json()["needs_setup"] is True
    assert c.post("/auth/register", json={"name": "Early", "email": "e@x.edu", "password": "longpass1"}).status_code == 409
    assert c.post("/setup", json={"name": "Principal Office", "email": "admin@rtc.edu", "password": "short"}).status_code == 400
    r = c.post("/setup", json={"name": "Leana", "email": "admin@rtc.edu", "password": "S3cure-pass"})
    assert r.status_code == 201 and r.get_json()["role"] == "superadmin"
    assert c.post("/setup", json={"name": "Attacker", "email": "evil@x.edu", "password": "S3cure-pass"}).status_code == 409


def test_P2_signup_is_reporter_only_and_persists(empty_app):
    c = empty_app.test_client()
    c.post("/setup", json={"name": "Admin", "email": "admin@rtc.edu", "password": "S3cure-pass"})
    r = c.post("/auth/register", json={"name": "Lena", "email": "lena@rtc.edu", "password": "student-pass", "role": "superadmin"})
    assert r.status_code == 201 and r.get_json()["user"]["role"] == "reporter"
    again = tracker.create_app({"DATABASE": empty_app.config["DATABASE"], "UPLOAD_DIR": empty_app.config["UPLOAD_DIR"]})
    again.init_db()
    assert again.test_client().post("/auth/login", json={"email": "lena@rtc.edu", "password": "student-pass"}).status_code == 200


def test_P3_email_domain_and_signup_toggle(tmp_path):
    a = tracker.create_app({"DATABASE": str(tmp_path / "d.db"), "UPLOAD_DIR": str(tmp_path / "u"), "ALLOWED_EMAIL_DOMAIN": "rathinam.in"})
    a.init_db()
    c = a.test_client()
    c.post("/setup", json={"name": "Admin", "email": "admin@rathinam.in", "password": "S3cure-pass"})
    assert c.post("/auth/register", json={"name": "Xavier", "email": "x@gmail.com", "password": "longpass1"}).status_code == 400
    assert c.post("/auth/register", json={"name": "Xavier", "email": "x@rathinam.in", "password": "longpass1"}).status_code == 201
    a.config["ALLOW_SIGNUP"] = False
    assert c.post("/auth/register", json={"name": "Yamini", "email": "y@rathinam.in", "password": "longpass1"}).status_code == 403


def test_P4_super_admin_manages_accounts_and_roles(client, H, app):
    r = client.post("/users", json={"name": "New Manager", "email": "mgr2@rtc.edu", "role": "Service Manager",
                                    "department": "Facilities", "password": "mgr-pass-1"}, headers=H["admin"])
    assert r.status_code == 201 and r.get_json()["user"]["role"] == "manager"
    assert client.post("/users", json={"name": "X", "email": "x2@rtc.edu", "role": "technician", "password": "p-pass-12"},
                       headers=H["manager"]).status_code == 403
    assert client.get("/users", headers=H["manager"]).status_code == 403
    nid = r.get_json()["user"]["user_id"]
    assert client.patch("/users/%d" % nid, json={"role": "management"}, headers=H["admin"]).status_code == 200
    me = uid(app, "admin@campus.edu")
    assert client.patch("/users/%d" % me, json={"role": "reporter"}, headers=H["admin"]).status_code == 400
    assert client.patch("/users/%d" % me, json={"active": 0}, headers=H["admin"]).status_code == 400
    k = uid(app, "karthik@student.campus.edu")
    assert client.patch("/users/%d" % k, json={"password": "reset-pass-1"}, headers=H["admin"]).status_code == 200
    assert client.get("/tickets", headers=H["karthik"]).status_code == 401
    r = client.post("/auth/change-password", json={"current_password": "demo123", "new_password": "newpass123"}, headers=H["divya"])
    assert r.status_code == 200


def test_P5_login_rate_limit(client):
    for _ in range(5):
        assert client.post("/auth/login", json={"email": "admin@campus.edu", "password": "nope"}).status_code == 401
    assert client.post("/auth/login", json={"email": "admin@campus.edu", "password": "demo123"}).status_code == 429


def test_P6_sync_revision_changes_in_realtime(client, H):
    r1 = client.get("/sync", headers=H["admin"]).get_json()["rev"]
    create(client, H["karthik"])
    r2 = client.get("/sync", headers=H["admin"]).get_json()["rev"]
    assert r1 != r2 and client.get("/sync").status_code == 401


def test_P8_forgot_and_reset_password(client, app):
    assert client.post("/auth/forgot", json={"email": "nobody@nowhere.edu"}).status_code == 200
    assert client.post("/auth/forgot", json={"email": "karthik@student.campus.edu"}).status_code == 200
    token = app.last_reset_link.split("reset=")[1]
    assert client.post("/auth/reset", json={"token": token, "new_password": "short"}).status_code == 400
    assert client.post("/auth/reset", json={"token": token, "new_password": "brand-new-pw"}).status_code == 200
    assert client.post("/auth/reset", json={"token": token, "new_password": "another-pw-1"}).status_code == 400
    assert client.post("/auth/login", json={"email": "karthik@student.campus.edu", "password": "brand-new-pw"}).status_code == 200


def test_F1_photo_and_gps_are_mandatory(app, client, H):
    assert "photo" in create(client, H["karthik"], photo=None).get_json()["fields"]
    assert "gps" in create(client, H["karthik"], lat=None, lng=None).get_json()["fields"]
    assert "gps" in create(client, H["karthik"], lat="999").get_json()["fields"]
    assert ticket_count(app) == 0
    tk = create(client, H["karthik"]).get_json()["ticket"]
    assert tk["reporter_lat"] == 10.933 and tk["reporter_lng"] == 76.9786


def test_F2_auto_assign_to_nearest_available_technician(app, client, H):
    assert create(client, H["karthik"]).get_json()["status"] == "Open"
    client.post("/me/location", json={"lat": 10.9335, "lng": 76.9790}, headers=H["ravi"])
    client.post("/me/location", json={"lat": 11.0168, "lng": 76.9558}, headers=H["meena"])
    app.outbox.clear()
    r = create(client, H["karthik"], location="A101 - Seminar Hall").get_json()
    assert r["status"] == "Assigned" and r["auto_assigned"]["technician_name"] == "Ravi Kumar"
    assert any(m["to"] == "ravi.tech@campus.edu" and "inspect" in m["text"] for m in app.outbox)
    r = create(client, H["divya"], location="City office", lat="11.0169", lng="76.9559").get_json()
    assert r["auto_assigned"]["technician_name"] == "Meena Sundar"


def test_F3_ticket_chat(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    assign(client, H, app, t)
    app.outbox.clear()
    assert client.post("/tickets/%s/comments" % t, json={"body": "Which PC exactly?"}, headers=H["ravi"]).status_code == 201
    assert client.post("/tickets/%s/comments" % t, json={"body": "Near the window"}, headers=H["karthik"]).status_code == 201
    assert client.post("/tickets/%s/comments" % t, json={"body": "  "}, headers=H["karthik"]).status_code == 400
    assert client.post("/tickets/%s/comments" % t, json={"body": "hi"}, headers=H["divya"]).status_code == 403
    c = client.get("/tickets/%s/comments" % t, headers=H["manager"]).get_json()["comments"]
    assert [x["user_name"] for x in c] == ["Ravi Kumar", "Karthik S"] and c[0]["user_role_label"] == "Technician"
    assert {m["to"] for m in app.outbox} == {"karthik@student.campus.edu", "ravi.tech@campus.edu"}


def test_F4_emails_follow_the_workflow(app, client, H):
    t = create(client, H["karthik"]).get_json()["ticket_id"]
    app.outbox.clear()
    assign(client, H, app, t)
    assert {m["to"] for m in app.outbox} == {"ravi.tech@campus.edu", "karthik@student.campus.edu"}
    app.outbox.clear()
    review(client, H, t)
    assert [m["to"] for m in app.outbox] == ["manager@campus.edu"]
    app.outbox.clear()
    decide_review(client, H, t)
    assert [m["to"] for m in app.outbox] == ["finance@campus.edu"]
    quote(client, H, t)
    app.outbox.clear()
    decide_quote(client, H, t)
    assert [m["to"] for m in app.outbox] == ["ravi.tech@campus.edu"] and "SMPS 450W" in app.outbox[0]["text"]
    app.outbox.clear()
    start(client, H, t)
    assert [m["to"] for m in app.outbox] == ["karthik@student.campus.edu"]
    app.outbox.clear()
    fix(client, H, t)
    assert [m["to"] for m in app.outbox] == ["karthik@student.campus.edu"] and "Please check it" in app.outbox[0]["text"]
    app.outbox.clear()
    verify(client, H, t)
    assert [m["to"] for m in app.outbox] == ["ravi.tech@campus.edu"]
    app.outbox.clear()
    client.patch("/tickets/%s/status" % t, json={"status": "Open"}, headers=H["karthik"])      # fails -> nothing sent
    assert app.outbox == []


def test_F5_csv_export(app, client, H):
    create(client, H["karthik"])
    create(client, H["divya"], location="Library - 1st Floor")
    r = client.get("/tickets/export.csv", headers=H["manager"])
    assert r.status_code == 200 and r.mimetype == "text/csv"
    lines = r.data.decode("utf-8-sig").strip().splitlines()
    assert lines[0].startswith("Ticket,Title,Category") and len(lines) == 3
    assert len(client.get("/tickets/export.csv", headers=H["karthik"]).data.decode("utf-8-sig").strip().splitlines()) == 2
    assert client.get("/tickets/export.csv").status_code == 401


def test_F6_v1_database_is_upgraded_without_losing_data(tmp_path):
    dbp = str(tmp_path / "old.db")
    c = sqlite3.connect(dbp)
    c.executescript("""
      CREATE TABLE users (user_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
        password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK (role IN ('reporter','technician','admin')), department TEXT,
        active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
      CREATE TABLE tickets (ticket_id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT NOT NULL,
        category TEXT NOT NULL CHECK (category IN ('Hardware','Software','Network','Facility')),
        priority TEXT NOT NULL CHECK (priority IN ('Low','Medium','High','Critical')), location TEXT NOT NULL,
        location_key TEXT NOT NULL, department TEXT, reporter_id INTEGER NOT NULL REFERENCES users(user_id), technician_id INTEGER,
        status TEXT NOT NULL CHECK (status IN ('Open','Assigned','In Progress','Awaiting Verification','Resolved')),
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, due_at TEXT NOT NULL, resolved_at TEXT,
        version INTEGER NOT NULL DEFAULT 1, feedback_rating INTEGER, feedback_comment TEXT);
      CREATE TABLE attachments (attachment_id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id INTEGER NOT NULL, file_name TEXT NOT NULL,
        file_type TEXT NOT NULL, file_path TEXT NOT NULL, file_size INTEGER NOT NULL, uploaded_by INTEGER NOT NULL, uploaded_at TEXT NOT NULL);
      CREATE TABLE ticket_history (history_id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id INTEGER NOT NULL, changed_by INTEGER NOT NULL,
        action TEXT NOT NULL, old_status TEXT, new_status TEXT, note TEXT, changed_at TEXT NOT NULL);
      CREATE TRIGGER history_no_delete BEFORE DELETE ON ticket_history BEGIN SELECT RAISE(ABORT, 'append-only'); END;
      INSERT INTO users VALUES (1,'Leana','leana@x.edu','h','admin',NULL,1,'2026-11-26T10:00:00Z');
      INSERT INTO users VALUES (2,'Tech','tech@x.edu','h','technician',NULL,1,'2026-11-26T10:00:00Z');
      INSERT INTO tickets (title,description,category,priority,location,location_key,reporter_id,technician_id,status,created_at,updated_at,due_at)
        VALUES ('Old ticket','kept','Hardware','Critical','A305 - Steve Jobs Computer Laboratory \u00b7 PC-3','x',1,2,'In Progress',
                '2026-11-26T10:00:00Z','2026-11-26T10:00:00Z','2026-12-03T10:00:00Z');
      INSERT INTO ticket_history (ticket_id, changed_by, action, new_status, changed_at) VALUES (1,1,'created','Open','2026-11-26T10:00:00Z');
    """)
    c.commit()
    c.close()
    a = tracker.create_app({"DATABASE": dbp, "UPLOAD_DIR": str(tmp_path / "u"), "TESTING": True})
    a.init_db()
    c = a.connect_db()
    assert c.execute("SELECT title, status, category, priority, room_key FROM tickets").fetchone()[:] == \
        ("Old ticket", "In Progress", "IT / Computers", "High", "a305stevejobscomputerlaboratory")
    assert c.execute("SELECT role FROM users WHERE user_id = 1").fetchone()[0] == "superadmin"
    assert c.execute("SELECT availability FROM users WHERE user_id = 2").fetchone()[0] == "available"
    assert c.execute("SELECT COUNT(*) FROM ticket_history").fetchone()[0] == 1
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    c.close()
    assert any(f.startswith("old.before-v2-") for f in os.listdir(str(tmp_path)))     # a backup was made first
    a.init_db()                                                                         # running again is harmless


def test_F7_technician_sees_distance_and_nearest_first(app, client, H):
    near = create(client, H["karthik"], location="Near lab", lat="10.9331", lng="76.9787").get_json()["ticket_id"]
    far = create(client, H["divya"], location="City office", lat="11.0169", lng="76.9559").get_json()["ticket_id"]
    for t in (far, near):
        assign(client, H, app, t)
    assert "distance_km" not in client.get("/tickets", headers=H["ravi"]).get_json()["tickets"][0]
    client.post("/me/location", json={"lat": 10.9335, "lng": 76.9790}, headers=H["ravi"])
    rows = client.get("/tickets?sort=nearest", headers=H["ravi"]).get_json()["tickets"]
    assert [r["ticket_code"] for r in rows] == [near, far]
    assert rows[0]["distance"].endswith(" m") and rows[1]["distance"].endswith(" km")


def test_R1_official_campus_rooms(client, H):
    m = client.get("/meta").get_json()
    rooms = {r["code"]: r for r in m["rooms"]}
    assert len(m["rooms"]) == 172 and rooms["A305"]["label"] == ROOM
    assert rooms["C401"]["floor"] == "Fourth floor" and rooms["B004"]["kind"] == "restroom"


def test_Z1_permissions_summary_drives_the_ui(app, client, H):
    t = create(client, H["karthik"]).get_json()["id"]
    assign(client, H, app, t)
    review(client, H, t)
    can = lambda who: get(client, H[who], t)["can"]
    assert can("manager")["decide_review"] and not can("finance")["decide_review"] and not can("ravi")["decide_review"]
    assert can("karthik")["edit"] == [] and not can("karthik")["cancel"]
    assert can("ravi")["edit"] == ["category", "location", "asset_id"]
    assert can("admin")["delete"] and not can("manager")["delete"]
    decide_review(client, H, t)
    assert can("finance")["quote"] and can("admin")["quote"] and not can("manager")["quote"]

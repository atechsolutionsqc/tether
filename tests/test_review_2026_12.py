"""Regression tests for the bug review of December 2026 (T1-T46)."""
import itertools
import json
import os
from unittest.mock import patch

import pytest

_n = itertools.count(1)


@pytest.fixture
def other(client, auth):
    """A second client company, with one asset, category and person."""
    n = next(_n)
    t = client.post("/api/tenants", json={"name": f"Other {n}", "slug": f"other-{n}"}, headers=auth).json()
    t["h"] = {**auth, "host": f"{t['slug']}.localhost"}
    t["person"] = client.post("/api/employees", json={"name": f"Secret Person {n}"}, headers=t["h"]).json()["id"]
    t["category"] = client.get("/api/categories", headers=t["h"]).json()["items"][0]["id"]
    return t


@pytest.fixture
def make_user(client, auth, roles, tenant):
    def make(role="client_admin", tenant_id=None, password="clientpass123"):
        email = f"rev{next(_n)}@example.com"
        r = client.post("/api/users", json={"name": "Rev User", "email": email, "password": password,
                                            "role_id": roles[role]["id"], "tenant_id": tenant_id or tenant["id"]}, headers=auth)
        assert r.status_code == 200, r.text
        u = r.json()
        u["login"] = client.post("/api/auth/login", data={"username": email, "password": password}).json()
        u["h"] = {"Authorization": f"Bearer {u['login']['access_token']}"}
        return u
    return make


def _asset(client, h, **kw):
    r = client.post("/api/assets", json={"asset_tag": f"RV-{next(_n)}", "name": "Rev", **kw}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _person(client, h, name="Ann"):
    return client.post("/api/employees", json={"name": f"{name} {next(_n)}"}, headers=h).json()["id"]


def _import(client, h, text, path="/api/assets/import/csv"):
    raw = text if isinstance(text, bytes) else text.encode()
    return client.post(path, files={"file": ("a.csv", raw, "text/csv")}, headers=h)


class TestRights:
    def test_client_admin_cannot_take_msp_rights(self, client, make_user, roles):
        u, colleague = make_user(), make_user()
        for uid in (u["id"], colleague["id"]):
            r = client.put(f"/api/users/{uid}/permissions",
                           json={"permission_key": "tenants.manage", "granted": True}, headers=u["h"])
            assert r.status_code == 400
        assert client.get("/api/tenants", headers=u["h"]).status_code == 403
        r = client.post("/api/users", json={"name": "x", "email": f"x{next(_n)}@example.com", "password": "clientpass123",
                                            "role_id": roles["msp_admin"]["id"]}, headers=u["h"])
        assert r.status_code == 400
        r = client.put(f"/api/users/{colleague['id']}", json={"name": "x", "email": colleague["email"],
                                                              "role_id": roles["msp_admin"]["id"]}, headers=u["h"])
        assert r.status_code == 400

    def test_stored_msp_right_has_no_effect(self, client, make_user):
        """Rights given by an older version must not work either."""
        from db.database import SessionLocal
        from models.models import Permission, UserPermissionOverride
        u = make_user()
        db = SessionLocal()
        pid = db.query(Permission).filter(Permission.key == "tenants.manage").first().id
        db.add(UserPermissionOverride(user_id=u["id"], permission_id=pid, granted=True)); db.commit(); db.close()
        assert client.get("/api/tenants", headers=u["h"]).status_code == 403

    def test_permissions_of_another_client(self, client, make_user, other):
        u, foreign = make_user(), make_user(tenant_id=other["id"])
        url = f"/api/users/{foreign['id']}/permissions"
        assert client.get(url, headers=u["h"]).status_code == 403
        assert client.put(url, json={"permission_key": "assets.view", "granted": False}, headers=u["h"]).status_code == 403
        assert client.delete(url + "/assets.view", headers=u["h"]).status_code == 403

    def test_user_without_client(self, client, auth, roles, make_user):
        r = client.post("/api/users", json={"name": "x", "email": f"n{next(_n)}@example.com", "password": "clientpass123",
                                            "role_id": roles["client_viewer"]["id"]}, headers=auth)
        assert r.status_code == 400
        from db.database import SessionLocal
        from models.models import User
        u = make_user("client_viewer")
        db = SessionLocal(); db.query(User).get(u["id"]).tenant_id = None; db.commit(); db.close()
        assert client.get("/api/assets", headers=u["h"]).status_code == 403

    def test_msp_staff_can_be_made_from_a_user(self, client, auth, roles, make_user):
        u = make_user()
        r = client.put(f"/api/users/{u['id']}", json={"name": "x", "email": u["email"], "is_msp_staff": True,
                                                      "role_id": roles["msp_technician"]["id"]}, headers=auth)
        assert r.status_code == 200 and r.json()["tenant_id"] is None

    def test_unknown_client_is_not_all_clients(self, client, auth):
        assert client.get("/api/assets?tenant=does-not-exist", headers=auth).status_code == 404

    def test_preview_account_cannot_sign_in(self, client, auth, tenant):
        r = client.post(f"/api/admin/tenants/{tenant['id']}/preview-token", headers=auth)
        assert r.status_code == 200
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {r.json()['token']}"}).status_code == 200
        r = client.post("/api/auth/login", data={"username": f"__preview@{tenant['slug']}.tether", "password": "preview"})
        assert r.status_code == 401

    def test_two_factor_cannot_be_skipped(self, client):
        from security import create_totp_challenge_token
        h = {"Authorization": f"Bearer {create_totp_challenge_token(1)}"}
        assert client.get("/api/auth/me", headers=h).status_code == 401
        assert client.post("/api/auth/totp/setup", headers=h).status_code == 401

    def test_password_change_ends_other_sessions(self, client, make_user):
        u = make_user()
        r = client.post("/api/auth/change-password", json={"current_password": "clientpass123",
                                                           "new_password": "clientpass456"}, headers=u["h"])
        assert client.get("/api/auth/me", headers=u["h"]).status_code == 401
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        assert client.get("/api/auth/me", headers=h).status_code == 200

    def test_email_capitals(self, client, make_user):
        u = make_user()
        r = client.post("/api/auth/login", data={"username": u["email"].upper(), "password": "clientpass123"})
        assert r.status_code == 200


class TestOtherClientsIds:
    def test_foreign_ids_refused(self, client, tenant_headers, other):
        a = _asset(client, tenant_headers)
        for field, value in (("category_id", other["category"]), ("assigned_to_id", other["person"]), ("location_id", 999999)):
            body = {"asset_tag": f"RV-{next(_n)}", "name": "x", field: value}
            assert client.post("/api/assets", json=body, headers=tenant_headers).status_code == 400
            assert client.put(f"/api/assets/{a['id']}", json=body, headers=tenant_headers).status_code == 400
        assert client.post(f"/api/assets/{a['id']}/checkout", json={"employee_id": other["person"]},
                           headers=tenant_headers).status_code == 400
        assert client.post(f"/api/assets/{a['id']}/maintenance", json={"title": "t", "due_date": "2027-01-01",
                           "assigned_to_id": other["person"]}, headers=tenant_headers).status_code == 400


class TestStatus:
    def _history(self, client, h, a):
        return [(e["action"], e["employee_name"].split(" ")[0]) for e in client.get(f"/api/assets/{a}/history", headers=h).json()]

    def test_retired_asset_has_no_person(self, client, tenant_headers):
        h, p = tenant_headers, _person(client, tenant_headers)
        a = _asset(client, h, assigned_to_id=p)
        assert a["status"] == "deployed"
        client.post("/api/assets/bulk/status", json={"asset_ids": [a["id"]], "status": "retired"}, headers=h)
        now = client.get(f"/api/assets/{a['id']}", headers=h).json()
        assert (now["status"], now["assigned_to_id"]) == ("retired", None)
        assert sorted(self._history(client, h, a["id"])) == [("checkin", "Ann"), ("checkout", "Ann")]
        hist = client.get(f"/api/employees/{p}/history", headers=h).json()["history"]
        assert {e["action"] for e in hist} == {"checkin", "checkout"}
        r = client.post(f"/api/assets/{a['id']}/checkout", json={"employee_id": p}, headers=h)
        assert r.status_code == 400

    def test_edit_keeps_person_and_fields_that_are_not_sent(self, client, tenant_headers):
        h, p = tenant_headers, _person(client, tenant_headers)
        a = _asset(client, h, assigned_to_id=p, serial="S1")
        r = client.put(f"/api/assets/{a['id']}", json={"asset_tag": a["asset_tag"], "name": "New"}, headers=h).json()
        assert (r["assigned_to_id"], r["serial"], r["status"]) == (p, "S1", "deployed")

    def test_reassign_is_in_the_history(self, client, tenant_headers):
        h = tenant_headers
        p1, p2 = _person(client, h), _person(client, h, "Bob")
        a = _asset(client, h, assigned_to_id=p1)
        assert client.post(f"/api/employees/{p1}/reassign", json={"to_employee_id": p2}, headers=h).status_code == 200
        assert ("checkout", "Bob") in self._history(client, h, a["id"])
        assert client.delete(f"/api/employees/{p1}", headers=h).status_code == 200
        assert ("checkout", "Ann") in self._history(client, h, a["id"])     # the name stays

    def test_checkout_needs_a_person(self, client, tenant_headers):
        a = _asset(client, tenant_headers)
        assert client.post(f"/api/assets/{a['id']}/checkout", json={}, headers=tenant_headers).status_code == 400

    def test_old_return_link(self, client, tenant_headers):
        h = tenant_headers
        a = _asset(client, h, assigned_to_id=_person(client, h))
        link = client.post(f"/api/assets/{a['id']}/checkin-token", headers=h).json()["token"]
        client.post(f"/api/assets/{a['id']}/checkin", json={}, headers=h)
        client.post(f"/api/assets/{a['id']}/checkout", json={"employee_id": _person(client, h, "Bob")}, headers=h)
        assert client.post(f"/api/assets/public/checkin/{link}").status_code == 404
        link = client.post(f"/api/assets/{a['id']}/checkin-token", headers=h).json()["token"]
        assert client.post(f"/api/assets/public/checkin/{link}").status_code == 200
        assert client.post(f"/api/assets/public/checkin/{link}").status_code == 410
        assert client.get(f"/api/assets/{a['id']}", headers=h).json()["assigned_to_id"] is None


class TestDelete:
    """Records that were really used, not brand-new ones."""

    def _used(self, client, h, auth):
        p = _person(client, h)
        a = _asset(client, h, assigned_to_id=p)
        _import(client, h, f"asset_tag,Rack\n{a['asset_tag']},R1\n")
        client.post(f"/api/assets/{a['id']}/checkin-token", headers=h)
        client.post(f"/api/assets/{a['id']}/notes", json={"body": "hello"}, headers=h)
        client.post(f"/api/assets/{a['id']}/maintenance", json={"title": "t", "due_date": "2027-01-01", "assigned_to_id": p}, headers=h)
        lic = client.post("/api/licences", json={"name": "Office"}, headers=h).json()["id"]
        client.post(f"/api/licences/{lic}/assign", json={"employee_id": p, "asset_id": a["id"]}, headers=h)
        client.post(f"/api/licences/{lic}/assign", json={"asset_id": a["id"]}, headers=h)
        client.post("/api/saved-filters", json={"name": "f", "filters": {}}, headers=h)
        return a, p, lic

    def test_asset(self, client, tenant_headers, auth):
        a, p, lic = self._used(client, tenant_headers, auth)
        assert client.delete(f"/api/assets/{a['id']}", headers=tenant_headers).status_code == 200
        seats = client.get(f"/api/licences/{lic}", headers=tenant_headers).json()["assignments"]
        assert [(s["employee_id"], s["asset_id"]) for s in seats] == [(p, None)]

    def test_bulk(self, client, tenant_headers, auth):
        ids = [self._used(client, tenant_headers, auth)[0]["id"] for _ in range(2)]
        r = client.post("/api/assets/bulk/delete", json={"asset_ids": ids + ids[:1]}, headers=tenant_headers)
        assert r.json()["deleted"] == 2

    def test_person(self, client, tenant_headers, auth):
        a, p, _ = self._used(client, tenant_headers, auth)
        client.post(f"/api/assets/{a['id']}/checkin", json={}, headers=tenant_headers)
        assert client.delete(f"/api/employees/{p}", headers=tenant_headers).status_code == 200

    def test_user(self, client, make_user, auth, tenant_headers):
        u = make_user()
        a = _asset(client, u["h"])
        client.post(f"/api/assets/{a['id']}/notes", json={"body": "hello"}, headers=u["h"])
        client.post("/api/requests", json={"title": "r"}, headers=u["h"])
        client.post("/api/saved-filters", json={"name": "f", "filters": {}}, headers=u["h"])
        assert client.delete(f"/api/users/{u['id']}", headers=auth).status_code == 200
        assert client.get(f"/api/assets/{a['id']}/notes", headers=tenant_headers).json()[0]["author_name"] == "Rev User"

    def test_client(self, client, auth, other, make_user):
        self._used(client, other["h"], auth)
        u = make_user(tenant_id=other["id"])
        client.post("/api/requests", json={"title": "r"}, headers=u["h"])
        assert client.delete(f"/api/tenants/{other['id']}", headers=auth).status_code == 200
        assert client.get(f"/api/tenants/{other['id']}", headers=auth).status_code == 404

    def test_preview_clean_up(self, client, auth, other):
        from datetime import datetime
        from db.database import SessionLocal
        from models.models import User
        from scheduler import _cleanup_preview_users
        t = client.post(f"/api/admin/tenants/{other['id']}/preview-token", headers=auth).json()["token"]
        client.post("/api/requests", json={"title": "r"}, headers={"Authorization": f"Bearer {t}"})
        db = SessionLocal()
        db.query(User).filter(User.email.like("__preview@%")).update({User.created_at: datetime(2026, 1, 1)}, synchronize_session=False)
        db.commit()
        _cleanup_preview_users()
        assert db.query(User).filter(User.email.like("__preview@%")).count() == 0
        db.close()

    def test_request_of_somebody_else(self, client, make_user):
        a, b = make_user("client_viewer"), make_user("client_viewer")
        rid = client.post("/api/requests", json={"title": "r"}, headers=a["h"]).json()["id"]
        assert client.delete(f"/api/requests/{rid}", headers=b["h"]).status_code == 403
        assert client.delete(f"/api/requests/{rid}", headers=a["h"]).status_code == 200


class TestCsv:
    def test_import_changes_only_what_is_filled_in(self, client, tenant_headers):
        h = tenant_headers
        a = _asset(client, h, assigned_to_id=_person(client, h), serial="S9", purchase_cost=100, notes="old",
                   purchase_date="2026-01-02")
        text = f"asset_tag,notes,serial\n{a['asset_tag']},new,\n"
        prev = _import(client, h, text, "/api/assets/import/csv/preview").json()
        assert [c["field"] for c in prev["updates"][0]["changes"]] == ["notes"]
        assert _import(client, h, text).json()["updated"] == 1
        now = client.get(f"/api/assets/{a['id']}", headers=h).json()
        same = ("status", "assigned_to_id", "serial", "purchase_cost", "purchase_date", "name")
        assert {k: now[k] for k in same} == {k: a[k] for k in same} and now["notes"] == "new"

    def test_export_can_be_imported_without_changes(self, client, other):
        h = other["h"]
        a = _asset(client, h, assigned_to_id=other["person"], purchase_cost=1200.5, purchase_date="2026-03-04")
        text = client.get("/api/assets/export/csv", headers=h).content
        prev = _import(client, h, text, "/api/assets/import/csv/preview").json()
        assert prev["errors"] == [] and prev["creates"] == [] and prev["updates"][0]["change_count"] == 0

    def test_unclear_values_are_reported(self, client, other):
        text = ("asset_tag,purchase_cost,purchase_date,status\n"
                'C1,"1200,50",2026-01-31,\nC2,"1,200.50",,\nC3,1.200,,\nC4,,03/04/2026,\nC5,,,broken\nC1,,,\nC6,nan,31/31/2026,\n')
        r = _import(client, other["h"], text).json()
        assert r["created"] == 2 and len(r["errors"]) == 5
        got = {a["asset_tag"]: a for a in client.get("/api/assets", headers=other["h"]).json()["items"]}
        assert got["C1"]["purchase_cost"] == 1200.5 and got["C2"]["purchase_cost"] == 1200.5

    def test_day_or_month_first_follows_the_file(self, client, other):
        _import(client, other["h"], "asset_tag;purchase_date\nD1;31/12/2025\nD2;03/04/2026\n")
        _import(client, other["h"], "asset_tag,purchase_date\nM1,12/31/2025\nM2,03/04/2026\n")
        got = {a["asset_tag"]: a["purchase_date"] for a in client.get("/api/assets", headers=other["h"]).json()["items"]}
        assert got == {"D1": "2025-12-31", "D2": "2026-04-03", "M1": "2025-12-31", "M2": "2026-03-04"}

    def test_excel_file(self, client, other):
        r = _import(client, other["h"], "asset_tag,name\nX1,Écran\n".encode("cp1252"))
        assert r.status_code == 200
        assert client.get("/api/assets", headers=other["h"]).json()["items"][0]["name"] == "Écran"
        assert _import(client, other["h"], b"\x00\x01\x02\x9d").status_code == 400
        assert _import(client, other["h"], b"").status_code == 400


class TestSettings:
    def test_forms_do_not_erase_each_other(self, client, other):
        h = other["h"]
        client.put("/api/settings", json={"asset_tag_prefix": "ab", "webhook_url": "https://example.com/x", "webhook_secret": "s"}, headers=h)
        client.put("/api/settings", json={"email_from_name": "IT"}, headers=h)
        r = client.put("/api/settings", json={"name": "Renamed", "webhook_secret": ""}, headers=h)
        assert r.status_code == 200
        s = client.get("/api/settings", headers=h).json()
        assert (s["asset_tag_prefix"], s["webhook_url"], s["webhook_secret_set"], s["email_from_name"], s["name"]) == \
               ("AB", "https://example.com/x", True, "IT", "Renamed")

    def test_viewer_does_not_see_the_webhook(self, client, other, make_user):
        client.put("/api/settings", json={"webhook_url": "https://example.com/x", "webhook_secret": "s"}, headers=other["h"])
        s = client.get("/api/settings", headers=make_user("client_viewer", other["id"])["h"]).json()
        assert not s["webhook_url"] and not s["webhook_secret"]

    def test_internal_webhook_refused(self, client, other):
        for url in ("http://example.com/", "file:///etc/passwd", "https://127.0.0.1/", "https://10.0.0.1/x", "https://[::1]/"):
            assert client.put("/api/settings", json={"webhook_url": url}, headers=other["h"]).status_code == 400
        import webhook_service
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 443))]):
            with pytest.raises(ValueError):
                webhook_service._post("https://inside.example.com/", b"", {})


class TestPlainMistakes:
    def test_unknown_api_address(self, client):
        assert client.get("/api/does/not/exist").status_code == 404
        assert client.get("/some/page").status_code == 200

    def test_strange_names_in_downloads(self, client, tenant_headers):
        a = _asset(client, tenant_headers, asset_tag=f"Ж-{next(_n)}", name="<b>x</b>", purchase_date="2030-01-01",
                   purchase_cost=10, useful_life_years=2)
        assert client.get(f"/api/assets/{a['id']}/qr", headers=tenant_headers).status_code == 200
        assert client.get("/api/reports/age", headers=tenant_headers).status_code == 200
        assert client.get("/api/reports/age/export", headers=tenant_headers).status_code == 200
        assert "<b>x" not in client.post("/api/assets/labels", json={"asset_ids": [a["id"]]}, headers=tenant_headers).text

    def test_different_currencies_are_not_added(self, client, auth, tenant_headers, other):
        _asset(client, tenant_headers, purchase_cost=5)     # CAD
        _asset(client, other["h"], purchase_cost=7)         # USD
        s = client.get("/api/dashboard/stats", headers=auth).json()
        assert s["total_value"] is None and set(s["value_by_currency"]) >= {"CAD", "USD"}

    def test_photos_are_in_the_data_directory(self):
        from db.cleanup import UPLOADS_DIR
        assert UPLOADS_DIR.startswith(os.environ["TETHER_DATA"])


class TestStripeEvents:
    @pytest.fixture
    def billing(self, monkeypatch):
        import stripe
        from routers import stripe_router as sr
        from db.database import SessionLocal
        from models.models import MspBilling
        monkeypatch.setattr(sr, "STRIPE_WEBHOOK_SECRET", "whsec_test")
        monkeypatch.setitem(sr.PRICE_TO_TIER, "price_g", ("growth", "annual"))
        sub = {"id": "sub_1", "customer": "cus_us", "status": "active", "items": {"data": [{"price": {"id": "price_g"}}]}}
        monkeypatch.setattr(stripe.Subscription, "retrieve", lambda i: stripe.Subscription.construct_from(dict(sub), "k"))
        db = SessionLocal()
        row = db.query(MspBilling).first()
        before = {c.name: getattr(row, c.name) for c in MspBilling.__table__.columns}
        row.stripe_customer_id, row.tier = "cus_us", "trial"
        db.commit()

        def now():
            db.expire_all()
            return db.query(MspBilling).first()
        now.sub = sub
        yield now
        for k, v in before.items():
            setattr(now(), k, v) if k != "id" else None
        db.query(MspBilling).filter(MspBilling.id == before["id"]).update({k: v for k, v in before.items() if k != "id"})
        db.commit(); db.close()

    def _send(self, client, kind, obj):
        """A really signed event, as Stripe sends it."""
        import hashlib, hmac, time
        body = json.dumps({"id": "evt_1", "object": "event", "type": kind, "data": {"object": obj}})
        t = int(time.time())
        sig = hmac.new(b"whsec_test", f"{t}.{body}".encode(), hashlib.sha256).hexdigest()
        return client.post("/api/stripe/webhook", content=body, headers={"stripe-signature": f"t={t},v1={sig}"}).status_code

    def test_paid_plan_is_activated_and_cancelled(self, client, billing):
        assert self._send(client, "checkout.session.completed",
                          {"object": "checkout.session", "mode": "subscription", "subscription": "sub_1", "customer": "cus_us"}) == 200
        assert (billing().tier, billing().billing_interval, billing().stripe_subscription_id) == ("growth", "annual", "sub_1")
        # somebody else's subscription, and an old one of ours
        assert self._send(client, "customer.subscription.deleted", {**billing.sub, "customer": "cus_them"}) == 200
        assert self._send(client, "customer.subscription.deleted", {**billing.sub, "id": "sub_0"}) == 200
        assert billing().tier == "growth"
        assert self._send(client, "customer.subscription.deleted", billing.sub) == 200
        assert billing().tier == "trial" and billing().trial_ends_at is not None

    def test_unknown_price_is_reported_to_stripe(self, client, billing):
        sub = {**billing.sub, "items": {"data": [{"price": {"id": "price_x"}}]}}
        assert self._send(client, "customer.subscription.updated", sub) == 500
        assert billing().tier == "trial"

    def test_trial_ends(self, client, billing, tenant_headers, monkeypatch):
        import billing as b
        monkeypatch.setattr(b, "DEPLOYMENT_MODE", "saas")
        row = billing(); from datetime import datetime
        row.trial_ends_at = datetime(2026, 1, 1)
        from sqlalchemy.orm import object_session
        object_session(row).commit()
        r = client.post("/api/assets", json={"asset_tag": f"RV-{next(_n)}", "name": "x"}, headers=tenant_headers)
        assert r.status_code == 402


class TestUpgrade:
    def test_old_invites_table(self, tmp_path):
        """An invite table from before 1.1.1 with a required plain-text token."""
        import hashlib
        from sqlalchemy import create_engine, inspect, text
        from db.database import _run_migrations
        e = create_engine(f"sqlite:///{tmp_path}/old.db")
        with e.connect() as c:
            for t in ("tenants", "assets", "msp_billing"):
                c.execute(text(f"CREATE TABLE {t} (id INTEGER PRIMARY KEY)"))
            c.execute(text("CREATE TABLE invite_tokens (id INTEGER PRIMARY KEY, token VARCHAR(100) NOT NULL UNIQUE, tenant_id INT, "
                           "role_id INT, email VARCHAR(320), name VARCHAR(120), used BOOLEAN, created_at DATETIME, expires_at DATETIME)"))
            c.execute(text("INSERT INTO invite_tokens VALUES (1,'abc',1,1,'a@b.c','A',0,'2026-01-01 10:00:00.000000','2026-01-04 10:00:00.000000')"))
            c.commit()
            for _ in range(2):
                _run_migrations(c); c.commit()
            assert "token" not in {x["name"] for x in inspect(c).get_columns("invite_tokens")}
            assert "salvage_value" in {x["name"] for x in inspect(c).get_columns("assets")}
            row = c.execute(text("SELECT token_hash, email FROM invite_tokens")).one()
            assert row == (hashlib.sha256(b"abc").hexdigest(), "a@b.c")


# ── Reports: currencies, days left; opening the app by IP address ─────────────

def test_reports_name_the_currency_of_each_amount(client, auth):
    for slug, currency in (("cur-cad", "CAD"), ("cur-eur", "EUR")):
        r = client.post("/api/tenants", headers=auth, json={"name": slug, "slug": slug, "currency": currency})
        assert r.status_code in (200, 201), r.text
        r = client.post(f"/api/assets?tenant={slug}", headers=auth, json={
            "asset_tag": f"{slug}-1", "name": "Laptop", "status": "available", "purchase_cost": 987654,
            "purchase_date": "2026-01-01", "useful_life_years": 5, "warranty_expiry": None})
        assert r.status_code in (200, 201), r.text

    value = client.get("/api/reports/value", headers=auth).json()
    assert {"CAD", "EUR"} <= set(value["currencies"])
    assert {t["tenant_name"]: t["currency"] for t in value["by_tenant"]}["cur-eur"] == "EUR"
    assert all(a["currency"] for a in value["top_assets"])
    assert client.get("/api/reports/value?tenant=cur-eur", headers=auth).json()["currencies"] == ["EUR"]

    items = client.get("/api/reports/depreciation?tenant=cur-cad", headers=auth).json()["items"]
    assert items[0]["currency"] == "CAD" and items[0]["days_remaining"] > 365


def test_msp_can_open_the_app_by_ip_address(client, auth, tenant):
    for host in ("192.168.1.20:8000", "[::1]:8000"):
        r = client.get("/api/settings", headers={**auth, "host": host})
        assert r.json()["mode"] == "msp", host
        r = client.get(f"/api/settings?tenant={tenant['slug']}", headers={**auth, "host": host})
        assert r.json()["mode"] == "tenant", host

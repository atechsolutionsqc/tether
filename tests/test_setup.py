"""
test_setup.py — First administrator of a new installation.

Every test starts the app in its own process with an empty database, because the
mode and the database are read when the app is loaded.
"""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
OWNER = {"name": "Owner", "email": "Owner@Example.com", "password": "Own-pass-123"}

START = f"""
import json, sys
from concurrent.futures import ThreadPoolExecutor
from fastapi.testclient import TestClient
from main import app
from db.database import SessionLocal
from models.models import User
OWNER = {OWNER!r}
def users():
    db = SessionLocal()
    rows = [[u.email, u.is_msp_staff, u.role.name, u.tenant_id] for u in db.query(User).order_by(User.id)]
    db.close()
    return rows
def login(email, password):
    return c.post("/api/auth/login", data={{"username": email, "password": password}}).status_code
def setup(**change):
    return c.post("/api/setup/complete", json=dict(OWNER, **change)).status_code
def needs_setup():
    return c.get("/api/setup/status").json()["needs_setup"]
with TestClient(app) as c:
    out = {{}}
"""


def run(tmp_path, mode, code, **env):
    script = START + "".join(f"    {line}\n" for line in code.strip().splitlines()) + "print(json.dumps(out))\n"
    done = subprocess.run(
        [sys.executable, "-c", script], cwd=BACKEND, capture_output=True, text=True,
        env=dict(os.environ, DEPLOYMENT_MODE=mode, TETHER_DATA=str(tmp_path),
                 DATABASE_URL=f"sqlite:///{tmp_path}/setup.db", **env))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.splitlines()[-1])


@pytest.mark.parametrize("mode, msp, role", [
    ("selfhosted", True, "msp_admin"), ("saas", True, "msp_admin"), ("standalone", False, "client_admin")])
def test_first_visitor_becomes_administrator_once(tmp_path, mode, msp, role):
    out = run(tmp_path, mode, """
out["before"] = [users(), needs_setup(), c.get("/api/health").status_code]
out["first"] = setup()
out["after"] = needs_setup()
out["second"] = setup(email="stranger@example.com")
out["users"] = users()
out["login"] = login("owner@example.com", OWNER["password"])
""")
    assert out["before"] == [[], True, 200]
    assert (out["first"], out["after"], out["second"], out["login"]) == (201, False, 409, 200)
    [[email, is_msp, role_name, tenant_id]] = out["users"]
    assert (email, is_msp, role_name) == ("owner@example.com", msp, role)
    assert (tenant_id is None) == msp


def test_two_requests_at_the_same_time_make_one_account(tmp_path):
    out = run(tmp_path, "selfhosted", """
with ThreadPoolExecutor(8) as pool:
    out["codes"] = sorted(pool.map(lambda n: setup(email=f"u{n}@example.com"), range(8)))
out["users"] = len(users())
""")
    assert out == {"codes": [201] + [409] * 7, "users": 1}


def test_refuses_bad_input_and_too_many_attempts(tmp_path):
    out = run(tmp_path, "selfhosted", """
out["bad"] = [setup(password="short"), setup(name="  "), setup(email="nobody")]
out["codes"] = [setup(password="short") for _ in range(9)]
out["users"] = users()
""")
    assert out["bad"] == [400, 400, 422]
    assert out["codes"][-1] == 429 and out["users"] == []


def test_old_env_settings_are_ignored(tmp_path):
    out = run(tmp_path, "selfhosted", 'out["state"] = [users(), needs_setup()]',
              ADMIN_EMAIL="old@example.com", ADMIN_PASSWORD="admin", ADMIN_NAME="Old")
    assert out["state"] == [[], True]


def test_nobody_can_sign_up(tmp_path):
    """An old .env can still have ALLOW_SIGNUP. Administrators add people in Settings."""
    out = run(tmp_path, "saas", """
body = {"name": "A", "email": "a@example.com", "password": "Own-pass-1234", "msp_name": "A Inc"}
out["before"] = c.post("/api/auth/signup", json=body).status_code
setup()
out["after"] = c.post("/api/auth/signup", json=body).status_code
out["users"] = len(users())
""", ALLOW_SIGNUP="true")
    assert out["before"] >= 400 and out["after"] >= 400 and out["users"] == 1


def test_trial_starts_and_billing_mail_goes_to_the_administrator(tmp_path):
    out = run(tmp_path, "saas", """
setup()
token = c.post("/api/auth/login", data={"username": OWNER["email"], "password": OWNER["password"]}).json()["access_token"]
out["billing"] = c.get("/api/billing/status", headers={"Authorization": "Bearer " + token}).json()
""")
    assert out["billing"]["tier"] == "trial" and out["billing"]["trial_days_left"] >= 29
    assert out["billing"]["billing_email"] == "owner@example.com"


def test_demo_has_its_own_accounts(tmp_path):
    out = run(tmp_path, "demo", """
out["setup"] = [needs_setup(), setup()]
out["reset"] = c.post("/api/admin/demo-reset", headers={"X-Reset-Secret": "s3cret"}).status_code
demo = c.get("/api/public/demo").json()
out["login"] = [login(demo[k]["email"], demo[k]["password"]) for k in ("msp", "client")]
out["setup_again"] = setup()
""", RESET_SECRET="s3cret")
    assert out == {"setup": [False, 409], "reset": 200, "login": [200, 200], "setup_again": 409}


def test_not_offered_when_only_ordinary_accounts_are_left(tmp_path):
    out = run(tmp_path, "selfhosted", """
setup()
db = SessionLocal()
u = db.query(User).one()
u.is_msp_staff, u.active = False, False
db.commit(); db.close()
out["again"] = [needs_setup(), setup()]
""")
    assert out["again"] == [False, 409]


def test_early_database_without_the_billing_columns_is_updated(tmp_path):
    db = sqlite3.connect(tmp_path / "setup.db")
    db.execute("CREATE TABLE msp_billing (id INTEGER PRIMARY KEY, tier VARCHAR(32), trial_ends_at DATETIME, "
               "billing_email VARCHAR(320), notes VARCHAR(1000), updated_at DATETIME)")
    db.execute("INSERT INTO msp_billing (id, tier) VALUES (1, 'selfhosted')")
    db.commit()
    db.close()
    out = run(tmp_path, "selfhosted", 'out["codes"] = [setup(), login("owner@example.com", OWNER["password"])]')
    assert out["codes"] == [201, 200]

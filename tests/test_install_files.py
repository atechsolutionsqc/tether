"""Every setting the app reads must reach the container, and be explained in .env.example."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# Set by the image or by the web server, not by the person who installs Tether.
# DATABASE_URL: docker-compose brings its own database.
INTERNAL = {"TETHER_DATA", "GUNICORN_WORKERS", "WEB_CONCURRENCY", "DATABASE_URL"}


def _settings():
    names = set()
    for path in (ROOT / "backend").rglob("*.py"):
        names |= set(re.findall(r'(?:environ(?:\.get)?|getenv)[\[(]\s*"([A-Z][A-Z0-9_]+)"',
                                path.read_text(encoding="utf-8")))
    return names - INTERNAL


def test_docker_compose_passes_every_setting():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    passed = set(re.findall(r"^      - ([A-Z][A-Z0-9_]+)(?:=.*)?$", compose, re.M))
    assert len(_settings()) > 40
    assert _settings() - passed == set()


def test_env_example_explains_every_setting():
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    known = set(re.findall(r"^(?:# )?([A-Z][A-Z0-9_]+)=", example, re.M))
    assert _settings() - known == set()


def test_env_example_can_be_used_as_it_is():
    active = dict(re.findall(r"^([A-Z][A-Z0-9_]+)=(.*)$",
                             (ROOT / ".env.example").read_text(encoding="utf-8"), re.M))
    assert "DB_HOST" not in active                 # the installer says SQLite is used
    for name, value in active.items():
        assert " " not in value or value[0] in "\"'", name


def test_no_default_login():
    active = dict(re.findall(r"^([A-Z][A-Z0-9_]+)=(.*)$",
                             (ROOT / ".env.example").read_text(encoding="utf-8"), re.M))
    assert active["ADMIN_EMAIL"] == "" and active["ADMIN_PASSWORD"] == ""


@pytest.mark.parametrize("email, password", [
    ("", "a-good-password"), ("me@example.com", ""), ("me@example.com", "admin"), ("me@example.com", "changeme")])
def test_first_start_needs_an_own_login(monkeypatch, email, password):
    from db.database import _first_admin_login
    monkeypatch.setenv("ADMIN_EMAIL", email)
    monkeypatch.setenv("ADMIN_PASSWORD", password)
    with pytest.raises(RuntimeError, match="ADMIN_EMAIL"):
        _first_admin_login()


def test_example_secret_key_is_refused():
    active = dict(re.findall(r"^([A-Z][A-Z0-9_]+)=(.*)$",
                             (ROOT / ".env.example").read_text(encoding="utf-8"), re.M))
    env = dict(os.environ, SECRET_KEY=active["SECRET_KEY"])
    run = subprocess.run([sys.executable, "-c", "import security"], cwd=ROOT / "backend", env=env, capture_output=True, text=True)
    assert run.returncode != 0 and "public example value" in run.stderr


def test_no_mail_without_own_sender(monkeypatch):
    import email_service
    monkeypatch.setattr(email_service, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(email_service, "EMAIL_FROM", "")
    monkeypatch.setattr(email_service, "_send_smtp", lambda *a: pytest.fail("sent without a sender"))
    assert email_service.send_email("a@example.com", "s", "h") is False


def test_no_domain_we_do_not_own():
    for path in [*(ROOT / "backend").rglob("*.py"), *(ROOT / "frontend").rglob("*.js"), *(ROOT / "frontend").rglob("*.html"),
                 *ROOT.glob(".env.*"), *ROOT.glob("*.md"), *ROOT.glob("*.yml"), *ROOT.glob("*.sh")]:
        if path.name != "CHANGELOG.md":
            assert "usetether" not in path.read_text(encoding="utf-8"), path

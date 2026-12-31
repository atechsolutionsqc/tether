"""
The browser code has no build step and no browser tests here. These checks read the
JavaScript files and catch the mistakes that made whole screens do nothing before:
handlers the dispatcher in app.js cannot run, and calls that cannot work.
"""
import re
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parent.parent / "frontend" / "static" / "js"
FILES = ["app.js", "views.js", "views2.js"]
SOURCE = {name: (JS / name).read_text(encoding="utf-8") for name in FILES}
ALL = "\n".join(SOURCE.values())
FUNCTIONS = set(re.findall(r"^(?:async )?function (\w+)\(", ALL, re.M))
ROUTES = set(re.findall(r"^    '?([\w-]+)'?:\s*page\w+,", SOURCE["views.js"], re.M))

HANDLERS = [
    (name, code)
    for name, text in SOURCE.items()
    for code in re.findall(r'\son(?:\w+)="([^"]*)"', re.sub(r"^\s*//.*$", "", text, flags=re.M))
]


def test_handlers_were_found():
    assert len(HANDLERS) > 100
    assert {"assets", "asset", "billing"} <= ROUTES


@pytest.mark.parametrize("name,code", HANDLERS)
def test_handler_can_be_run_by_the_dispatcher(name, code):
    # Values filled in by the template do not matter here
    plain = re.sub(r"\$\{(?:[^{}]|\{[^{}]*\})*\}", "0", code)
    for step in filter(None, (s.strip() for s in plain.split(";"))):
        if step == "event.stopPropagation()":
            continue
        call = re.fullmatch(r"(\w+)\((.*)\)", step)
        assert call, f"{name}: not a plain call: {code}"
        assert call[1] in FUNCTIONS, f"{name}: unknown function in: {code}"
        for arg in filter(None, (a.strip() for a in re.split(r",(?![^\[]*\])", call[2]))):
            known = re.fullmatch(r"-?\d+|'[^']*'|\[[\d,]*\]|this|this\.value|event|true|false|null", arg)
            assert known or arg in FUNCTIONS, f"{name}: unknown argument {arg} in: {code}"


@pytest.mark.parametrize("name,code", HANDLERS)
def test_text_in_handlers_goes_through_js(name, code):
    # '${esc(name)}' breaks on a name with an apostrophe
    assert "esc(" not in code


def test_only_the_dispatched_events_are_used():
    used = set(re.findall(r'\s(on\w+)="', re.sub(r"^\s*//.*$", "", ALL, flags=re.M)))
    assert used <= {"onclick", "onchange", "oninput"}


def test_api_gets_an_object_as_second_argument():
    assert not re.findall(r"\bapi\([^()]*,\s*'(?:POST|PUT|PATCH|DELETE)'", ALL)


def test_navigate_uses_existing_pages():
    for route in re.findall(r"navigate\('([\w-]+)'", ALL):
        assert route in ROUTES, route


def test_api_is_only_called_directly_before_signing_in():
    """fetch() leaves out the sign-in and the chosen client. Only public addresses may use it."""
    for url in re.findall(r"fetch\([`'](/api/[^`'?$]*)", ALL):
        assert url.startswith(("/api/auth/", "/api/invites/", "/api/public/", "/api/setup/", "/api/stripe/config",
                               "/api/assets/public/")), url


def test_api_name_is_not_shadowed():
    assert ALL.count("localStorage.setItem('token'") == 0

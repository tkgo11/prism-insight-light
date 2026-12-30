"""Contracts for server-rendered HTML, browser sinks, and response headers."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jinja2 import nodes
from markupsafe import escape

from webui.app import WebUISettings, create_app, create_templates
from webui.routes import dashboard, logs, queue


ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "webui" / "templates"
SOURCES = sorted(TEMPLATES.glob("*.html")) + [ROOT / "webui" / "static" / "console.js"]

# textContent is intentionally allowed: it inserts text rather than HTML.
UNSAFE_SINKS = {
    "Jinja safe filter": r"\|\s*safe\b",
    "disabled autoescape": r"\bautoescape\s+(?:false|off|0)\b",
    "Markup constructor": r"\bMarkup\s*\(",
    "HTML DOM sink": r"\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b",
    "document.write": r"\bdocument\s*\.\s*write(?:ln)?\s*\(",
    "eval": r"\beval\s*\(",
    "Function constructor": r"\bnew\s+Function\s*\(",
    "javascript URL": r"javascript\s*:",
    "inline event handler": r"\bon[a-z]+\s*=",
}


@pytest.mark.parametrize("path", SOURCES, ids=lambda path: path.name)
def test_frontend_sources_have_no_unsafe_sinks(path):
    source = path.read_text(encoding="utf-8")
    for label, pattern in UNSAFE_SINKS.items():
        assert not re.search(pattern, source, re.IGNORECASE), f"{path}: {label}"


def test_page_templates_extend_base_and_autoescape():
    env = create_templates().env
    paths = sorted(TEMPLATES.glob("*.html"))
    assert paths and (TEMPLATES / "base.html") in paths
    for path in paths:
        assert env.autoescape(path.name), f"Autoescape disabled for {path.name}"
        tree = env.parse(path.read_text(encoding="utf-8"))
        for modifier in tree.find_all(nodes.EvalContextModifier):
            for option in modifier.options:
                if option.key == "autoescape":
                    assert isinstance(option.value, nodes.Const) and option.value.value is True
        if path.name != "base.html":
            parents = list(tree.find_all(nodes.Extends))
            assert len(parents) == 1 and isinstance(parents[0].template, nodes.Const)
            assert parents[0].template.value == "base.html", path.name


def test_security_headers_apply_to_responses():
    client = TestClient(create_app(WebUISettings()), base_url="http://127.0.0.1")
    for path in ("/queue", "/static/console.js", "/missing"):
        response = client.get(path)
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        directives = {}
        for part in response.headers["content-security-policy"].split(";"):
            words = part.split()
            if words:
                assert words[0] not in directives
                directives[words[0]] = words[1:]
        assert directives["default-src"] == ["'self'"]
        assert directives["script-src"] == ["'self'"]
        assert directives["object-src"] == ["'none'"]
        assert directives["frame-ancestors"] == ["'none'"]


PAYLOADS = [
    '<img src=x onerror=alert(1)>',
    '\" autofocus onfocus=alert(1) x=\'quoted',
    '<script>alert("xss")</script>',
]


@pytest.mark.parametrize("payload", PAYLOADS)
@pytest.mark.parametrize("path", ["/", "/queue", "/logs"])
def test_hostile_dtos_are_escaped_in_rendered_pages(monkeypatch, payload, path):
    item = {
        "execute_at": payload, "created_at": payload, "status": "pending",
        "signal_type": payload, "market": payload, "ticker": payload,
        "company_name": payload, "failure_message": payload,
    }
    summary = {
        "ok": True, "error": None, "count": 1, "pending_count": 1,
        "failed_count": 0, "displayed_count": 1, "truncated": False, "items": [item],
    }
    monkeypatch.setattr(dashboard, "summarize_queue", lambda *_: summary)
    monkeypatch.setattr(queue, "summarize_queue", lambda *_: summary)
    monkeypatch.setattr(logs, "tail_log", lambda *args, **kwargs: {
        "ok": True, "error": None, "name": payload, "lines": [payload],
    })
    monkeypatch.setattr(logs, "get_known_log_paths", lambda: [payload])
    client = TestClient(create_app(WebUISettings()), base_url="http://127.0.0.1")
    response = client.get(path, params={"q": payload} if path == "/logs" else None)
    assert response.status_code == 200
    assert payload not in response.text
    escaped = str(escape(payload))
    if path == "/":
        assert f"<strong>{escaped}</strong>" in response.text
    elif path == "/queue":
        assert f"<strong>{escaped}</strong>" in response.text
        assert f'data-due="{escaped}"' in response.text
    else:
        assert f'name="q" value="{escaped}"' in response.text
        assert re.search(r'<pre\b[^>]*>' + re.escape(escaped), response.text)

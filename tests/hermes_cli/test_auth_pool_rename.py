"""A custom endpoint rename moves its persisted pool without rotating credentials."""

from argparse import ArgumentParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

import hermes_yaml as yaml
import pytest

from hermes_cli.auth_commands import auth_command
from hermes_cli.subcommands.auth import build_auth_parser


OLD_NAME = "Local Endpoint 1.0"
NEW_NAME = "Local Endpoint 2.0"
OLD = "custom:local-endpoint-1.0"
NEW = "custom:local-endpoint-2.0"
TOKEN = "fixture-secret-for-pool-rename"
MODEL = "fixture-model"
MARKER = "EXACT_POOL_RENAME_OK"


def cli(*args):
    parser = ArgumentParser()
    build_auth_parser(parser.add_subparsers(), cmd_auth=auth_command)
    parsed = parser.parse_args(["auth", *args])
    parsed.func(parsed)


def rename(old=OLD, new=NEW):
    cli("rename", old, new, "--old-name", OLD_NAME, "--new-name", NEW_NAME)


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / ".hermes"
    path.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(path))
    return path


@pytest.fixture
def protected_completion_endpoint():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if (self.headers.get("Authorization") != f"Bearer {TOKEN}"
                or self.path != "/v1/chat/completions" or request["model"] != MODEL):
                self.send_error(401)
                return
            body = json.dumps({"id": "fixture-completion", "object": "chat.completion", "created": 0,
                               "model": MODEL, "choices": [{"index": 0, "finish_reason": "stop",
                               "message": {"role": "assistant", "content": MARKER}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join()


def complete(home, provider, name, base_url):
    from openai import OpenAI
    from hermes_cli.runtime_provider import resolve_runtime_provider

    config = {"model": {"default": MODEL, "provider": provider},
              "providers": {provider: {"name": name, "base_url": base_url, "api_key": "fixture-other-key"}}}
    (home / "config.yaml").write_text(yaml.safe_dump(config))
    resolved = resolve_runtime_provider(requested=provider)
    assert str(resolved.get("source", "")).startswith("pool:")
    assert resolved["base_url"] == base_url
    with OpenAI(base_url=resolved["base_url"], api_key=resolved["api_key"], timeout=3, max_retries=0) as client:
        result = client.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": MARKER}])
    assert result.choices[0].message.content == MARKER


def test_cli_renames_raw_rows_and_keeps_exact_completion(home, protected_completion_endpoint, capsys):
    url = protected_completion_endpoint
    path = home / "auth.json"
    manual = {"id": "manual-1", "label": "personal", "priority": 0, "source": "manual",
              "auth_type": "api_key", "access_token": TOKEN, "base_url": url,
              "future_field": {"null": None, "unicode": "é"}}
    seeded = {"id": "config-1", "label": OLD_NAME, "priority": 1, "source": f"config:{OLD_NAME}",
              "auth_type": "api_key", "base_url": url, "request_count": 9,
              "secret_fingerprint": "fixture-fingerprint", "last_error_code": None}
    original = {"version": 1, "providers": {}, "active_provider": "unrelated",
                "credential_pool": {OLD: [manual, seeded], "unrelated": [{"id": "other"}]}}
    path.write_text(json.dumps(original))
    complete(home, "old-proxy", OLD_NAME, url)
    before = json.loads(path.read_text())
    rename()
    after = json.loads(path.read_text())
    expected = before["credential_pool"].pop(OLD)
    expected[1].update(label=NEW_NAME, source=f"config:{NEW_NAME}")
    before["credential_pool"][NEW] = expected
    for bookkeeping in ("version", "updated_at"):
        after.pop(bookkeeping, None)
        before.pop(bookkeeping, None)
    assert after == before
    digest_input = path.read_bytes()
    rename()
    cli("list", NEW, "--stored")
    status = capsys.readouterr().out
    assert f"{NEW} (2 credentials):" in status
    assert NEW_NAME in status and f"config:{NEW_NAME}" in status and TOKEN not in status
    assert path.read_bytes() == digest_input
    complete(home, "new-proxy", NEW_NAME, url)


@pytest.mark.parametrize("existing", [None, [], [{"id": "existing"}]])
def test_cli_noop_idempotency_and_collision(home, existing, capsys):
    path = home / "auth.json"
    pools = {} if existing is None else {NEW: existing}
    path.write_text(json.dumps({"providers": {}, "credential_pool": pools}))
    before = path.read_bytes()
    rename()
    assert "not found" in capsys.readouterr().out
    assert path.read_bytes() == before
    payload = json.loads(before)
    payload["credential_pool"][OLD] = []
    path.write_text(json.dumps(payload))
    before = path.read_bytes()
    if existing is not None:
        with pytest.raises(SystemExit, match="already exists"):
            rename()
        assert path.read_bytes() == before
        return
    rename()
    assert json.loads(path.read_text())["credential_pool"] == {NEW: []}
    before = path.read_bytes()
    rename()
    cli("list", NEW, "--stored")
    assert f"{NEW} (0 credentials):" in capsys.readouterr().out
    assert path.read_bytes() == before


def test_cli_rejects_noncustom_and_mismatched_display_names(home):
    path = home / "auth.json"
    path.write_text(json.dumps({"providers": {}, "credential_pool": {OLD: []}}))
    before = path.read_bytes()
    with pytest.raises(SystemExit, match="custom:"):
        rename(new="openrouter")
    with pytest.raises(SystemExit, match="does not match"):
        rename(new="custom:different-endpoint")
    assert path.read_bytes() == before


def test_cli_refuses_to_orphan_suppressed_sources(home):
    path = home / "auth.json"
    path.write_text(json.dumps({"providers": {}, "credential_pool": {OLD: []},
                                "suppressed_sources": {OLD: [f"config:{OLD_NAME}"]}}))
    before = path.read_bytes()
    with pytest.raises(SystemExit, match="suppressed credential sources"):
        rename()
    assert path.read_bytes() == before

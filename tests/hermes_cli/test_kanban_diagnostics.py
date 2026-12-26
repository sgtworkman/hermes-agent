"""Tests for hermes_cli.kanban_diagnostics — rule-engine that produces
structured distress signals (diagnostics) for kanban tasks.

These tests exercise each rule in isolation using minimal in-memory
task/event/run fixtures (no DB) plus a few integration-style cases
that round-trip through the real kanban_db to make sure the rule
engine works on sqlite3.Row objects as well as dataclasses.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_diagnostics as kd
from hermes_cli.config import load_config, set_config_value


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _task(**overrides):
    base = {
        "id": "t_demo00",
        "title": "demo task",
        "assignee": "demo",
        "status": "ready",
        "consecutive_failures": 0,
        "last_failure_error": None,
    }
    base.update(overrides)
    return base


def _event(kind, ts=None, **payload):
    return {
        "kind": kind,
        "created_at": int(ts if ts is not None else time.time()),
        "payload": payload or None,
    }


def _run(outcome="completed", run_id=1, error=None):
    return {
        "id": run_id,
        "outcome": outcome,
        "error": error,
    }


# ---------------------------------------------------------------------------
# Each rule — positive + negative + clearing
# ---------------------------------------------------------------------------
















def test_running_with_open_parents_fires_only_while_running():
    """A running card whose parent is not terminal is flagged; the same graph
    on a ready/todo card (the gate is holding it) and a done parent are not."""
    graph = {"parents": [{"id": "t_parent", "title": "p", "status": "todo"}], "children": []}
    diags = kd.compute_task_diagnostics(_task(status="running", started_at=100), [], [], graph=graph)
    assert [d.kind for d in diags] == ["running_with_open_parents"]
    assert diags[0].data["open_parents"] == [{"id": "t_parent", "status": "todo"}]
    assert "hermes kanban unlink t_parent t_demo00" in diags[0].actions[0].payload["command"]
    assert kd.compute_task_diagnostics(_task(status="todo"), [], [], graph=graph) == []
    done_graph = {"parents": [{"id": "t_parent", "title": "p", "status": "done"}], "children": []}
    assert kd.compute_task_diagnostics(_task(status="running"), [], [], graph=done_graph) == []


def test_stuck_in_blocked_fires_past_threshold():
    now = int(time.time())
    task = _task(status="blocked")
    events = [
        _event("blocked", ts=now - 3600 * 48, reason="needs approval"),
    ]
    diags = kd.compute_task_diagnostics(
        task, events, [], now=now,
    )
    assert len(diags) == 1
    d = diags[0]
    assert d.kind == "stuck_in_blocked"
    assert d.severity == "warning"
    assert d.data["age_hours"] >= 48








# ---------------------------------------------------------------------------
# Severity sorting
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Integration — runs through real kanban_db so sqlite.Row fields work
# ---------------------------------------------------------------------------


def _diagnostics(conn, child, **kwargs):
    return kd.compute_task_diagnostics(
        kb.get_task(conn, child), kb.list_events(conn, child), [],
        graph=kb.task_graph_context(conn, child), **kwargs,
    )


def test_mixed_gates_report_all_open_parents_or_none():
    day = 86400
    parents = [
        {"id": "t_old", "status": "ready", "last_activity_at": day},
        {"id": "t_park", "status": "scheduled"},
        {"id": "t_archived", "status": "archived"},
    ]
    task = _task(status="todo")
    diag, = kd.compute_task_diagnostics(task, [], [], now=8 * day, graph={"parents": parents})
    assert diag.count == 2
    assert [p["reason"] for p in diag.data["open_parents"]] == ["stale", "scheduled"]
    parents.append({"id": "t_unknown_age", "status": "ready"})
    assert not kd.compute_task_diagnostics(task, [], [], now=8 * day, graph={"parents": parents})


def test_only_scheduled_gate_in_board_diagnostics(kanban_home, capsys):
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="supervisor")
        finite = kb.create_task(conn, title="finite")
        child = kb.create_task(conn, title="waiting", parents=[parent, finite])
        assert kb.schedule_task(conn, parent)
        assert not _diagnostics(conn, child)  # Still waiting on normal work too.
        assert kb.complete_task(conn, finite, result="finished")
        assert kb.get_task(conn, child).status == "todo"
        writes = conn.total_changes
        assert [d.kind for d in _diagnostics(conn, child)] == ["stalled_parent_gate"]
        assert conn.total_changes == writes
    assert kc._cmd_diagnostics(argparse.Namespace(json=True)) == 0
    rows = json.loads(capsys.readouterr().out)
    diag, = next(row["diagnostics"] for row in rows if row["task_id"] == child)
    assert f"gated on {parent} (scheduled" in diag["title"]
    assert diag["count"] == 1
    with kbc.connect_closing() as conn:
        assert kb.unblock_task(conn, parent)
        assert not _diagnostics(conn, child)
        assert kb.complete_task(conn, parent, result="finished")
        kb.recompute_ready(conn)
        assert kb.get_task(conn, child).status == "ready"


@pytest.mark.parametrize("until", [None, "2999-01-01T00:00:00Z"])
def test_refuse_scheduled_parent_before_writing_unless_allowed(kanban_home, until):
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="parked")
        assert kb.schedule_task(conn, parent, until=until)
        writes = conn.total_changes
        with pytest.raises(ValueError, match=parent):
            kb.create_task(conn, title="follow-up", parents=[parent])
        assert conn.total_changes == writes
        set_config_value("kanban.allow_scheduled_parents", "true")
        child = kb.create_task(conn, title="intentional", parents=[parent])
        assert kb.get_task(conn, child).status == "todo"
        assert kb.unsatisfied_parents(conn, child) == [(parent, "scheduled")]
        assert _diagnostics(conn, child)  # Opt-in doesn't hide existing gates.


def test_evergreen_parent_while_awake_and_idempotent_retry(kanban_home, capsys):
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="supervisor")
        child = kb.create_task(conn, title="existing", parents=[parent], idempotency_key="retry")
        set_config_value("kanban.evergreen_task_ids", json.dumps([parent]))
        assert kb.create_task(conn, title="existing", parents=[parent], idempotency_key="retry") == child
        with pytest.raises(ValueError, match="evergreen"):
            kb.create_task(conn, title="new", parents=[parent])
        independent = kb.create_task(conn, title="independent", creator_task_id=parent)
        assert kb.get_task(conn, independent).status == "ready"
    capsys.readouterr()
    assert kc._cmd_diagnostics(argparse.Namespace(task=child)) == 0
    assert f"stalled_parent_gate: Task gated on {parent} (ready, evergreen" in capsys.readouterr().out


def test_stale_parent_window_uses_activity_not_birth(kanban_home):
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="finite")
        child = kb.create_task(conn, title="child", parents=[parent])
        day = 86400
        set_config_value("kanban.diagnostics.parent_stale_days", "2")
        cfg = kd.config_from_runtime_config(load_config())
        latest = kb.list_events(conn, parent)[-1].created_at
        assert not _diagnostics(conn, child, now=latest + 2 * day - 1, config=cfg)
        diag, = _diagnostics(conn, child, now=latest + 2 * day, config=cfg)
        assert "unchanged 2 days" in diag.title
        conn.execute("UPDATE task_events SET created_at = ? WHERE task_id = ?", (latest + day, parent))
        assert not _diagnostics(conn, child, now=latest + 2 * day, config=cfg)
        conn.execute("UPDATE tasks SET last_heartbeat_at = ? WHERE id = ?", (latest + 2 * day, parent))
        assert not _diagnostics(conn, child, now=latest + 3 * day, config=cfg)


def test_engine_works_on_sqlite_row_objects(kanban_home):
    """Regression: the rule functions must handle sqlite3.Row (which
    supports mapping access but not attribute access and isn't a dict)
    as well as dataclass Task / plain dict. The API layer passes Row
    objects directly.
    """
    conn = kbc.connect()
    try:
        parent = kb.create_task(conn, title="p", assignee="w")
        real = kb.create_task(conn, title="r", assignee="x", created_by="w")
        with pytest.raises(kb.HallucinatedCardsError):
            kb.complete_task(
                conn, parent,
                summary="with phantom", created_cards=[real, "t_deadbeef1"],
            )
        # Pull Row objects the way the API helper does.
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (parent,),
        ).fetchone()
        events = list(conn.execute(
            "SELECT * FROM task_events WHERE task_id = ? ORDER BY id",
            (parent,),
        ).fetchall())
        runs = list(conn.execute(
            "SELECT * FROM task_runs WHERE task_id = ? ORDER BY id",
            (parent,),
        ).fetchall())
        diags = kd.compute_task_diagnostics(row, events, runs)
        assert len(diags) == 1
        assert diags[0].kind == "hallucinated_cards"
        assert "t_deadbeef1" in diags[0].data["phantom_ids"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Error-tolerance: a broken rule shouldn't 500 the whole compute call
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# stranded_in_ready
#
# Surfaces ready tasks that nobody has claimed within the threshold.
# Identity-agnostic by design: catches typo'd assignees, deleted profiles,
# down external worker pools, and misconfigured dispatchers in one rule.
# ---------------------------------------------------------------------------


def test_stranded_in_ready_fires_when_age_exceeds_threshold():
    """Default threshold = 30 min. A ready task promoted 45 min ago
    with no claim should fire as a warning."""
    now = 100_000
    task = _task(status="ready", assignee="demo", claim_lock=None)
    # 45 min = 2700s, threshold = 1800s.
    events = [_event("created", ts=now - 45 * 60)]
    diags = kd.compute_task_diagnostics(task, events, [], now=now)
    stranded = [d for d in diags if d.kind == "stranded_in_ready"]
    assert len(stranded) == 1
    assert stranded[0].severity == "warning"
    assert stranded[0].data["age_seconds"] == 45 * 60
    assert stranded[0].data["assignee"] == "demo"




# ---------------------------------------------------------------------------
# triage_aux_unavailable rule — auto-decompose aware
# ---------------------------------------------------------------------------


def _triage_task():
    return _task(id="t_triage1", status="triage")








def test_severity_at_or_above_uses_threshold_semantics():
    assert kd.severity_at_or_above("warning", "warning") is True
    assert kd.severity_at_or_above("error", "warning") is True
    assert kd.severity_at_or_above("critical", "warning") is True
    assert kd.severity_at_or_above("critical", "error") is True
    assert kd.severity_at_or_above("warning", "error") is False
    assert kd.severity_at_or_above("error", "critical") is False
    assert kd.severity_at_or_above("mystery", "warning") is False
    assert kd.severity_at_or_above("warning", None) is True

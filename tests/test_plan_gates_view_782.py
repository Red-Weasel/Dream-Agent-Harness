"""DREAM-782: the chat's plan strip shows a gated build's gates, and follows each verdict without waiting for the
model's next plan update. (The same work item's Sandman wording is pinned in tests/test_sandman_738.py.)

An isolated StudioServer, synthetic events and headless Chromium for the strip; scripted agents for the events.
No engine, provider or model."""
from __future__ import annotations

import json
import time

import pytest
from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_companion import studio  # noqa: F401
from test_plan_strip import CONNECTED, STRIP

pytestmark = pytest.mark.asyncio

PHASES = [
    {"name": "Parser", "status": "done", "summary": "parses", "gate": "passed",
     "steps": [{"name": "read rows", "status": "done"}], "acceptance": ["pytest passes"]},
    {"name": "Report", "status": "in_progress", "summary": "", "gate": "failed",
     "steps": [{"name": "table", "status": "done"}, {"name": "totals", "status": "in_progress"}], "acceptance": ["it renders"]},
    {"name": "Docs", "status": "in_progress", "summary": "", "gate": "checking", "steps": [], "acceptance": ["README says how"]},
    {"name": "Release", "status": "pending", "summary": "", "gate": "constructor", "steps": [], "acceptance": ["tagged"]},
    {"name": "Ship", "status": "pending", "summary": "", "gate": "blocked", "steps": [], "acceptance": ["shipped"]},
    {"name": "<b>Later</b>", "status": "pending", "summary": "", "gate": "open", "steps": [], "acceptance": ["x"]},
]


async def test_the_strip_says_gated_and_each_phase_shows_where_its_gate_stands(studio):
    srv, page, url, _, errors = studio
    await page.goto(url)
    await expect(page.locator("#stat")).to_have_text(CONNECTED)
    srv.bus.publish(Event("plan", {"title": "CSV tool", "phases": PHASES, "path": "/ws/PLAN.md",
                                   "updated_at": time.time(), "gated": True}))
    strip = page.locator(STRIP)
    await expect(strip.locator("> summary")).to_have_text("Plan · phase 2 of 6 · 2/3 steps · gated · updated just now")
    await strip.locator("> summary").click()
    gates = strip.locator(".plan-gate")
    # a word that is not a gate state shows nothing: not an inherited key of the map ("constructor"), and not
    # "blocked", which no gate is any more (fails never close a gate: the owner, 2026-11-28)
    assert await gates.all_text_contents() == ["gate: passed", "gate: failed, being fixed", "gate: being checked",
                                               "gate: not checked"]
    classes = await gates.evaluate_all("ns => ns.map(n => n.className)")
    assert classes == ["plan-gate passed", "plan-gate failed", "plan-gate checking", "plan-gate open"]
    colours = await gates.evaluate_all("ns => ns.map(n => getComputedStyle(n).color)")
    assert colours[0] != colours[1] and colours[2] == colours[3] and colours[1] != colours[2]     # passed, trouble, quiet
    assert "needs you" not in await strip.inner_text() and "native code" not in await strip.inner_text()
    # a phase name is text, never markup
    assert "<b>Later</b>" in await strip.locator(".plan-phase").nth(5).inner_text()
    assert await strip.locator(".plan-phase b").count() == 0
    # a plan that is not gated shows none of it, even if a phase carries a stray gate field
    srv.bus.publish(Event("plan", {"title": "Notes", "phases": [{**PHASES[1], "gate": "passed"}], "path": "/ws/PLAN.md",
                                   "updated_at": time.time()}))
    await expect(strip.locator("> summary")).to_have_text("Plan · phase 1 of 1 · 1/2 steps · updated just now")
    await expect(strip.locator(".plan-gate")).to_have_count(0)
    assert errors == []


async def test_the_plan_is_shown_again_at_each_step_of_a_gate(tmp_path, monkeypatch):
    from dream import config
    from dream.tools.agent_tools import plan_gate
    from dream.tools.context import ToolContext, bind_context
    from dream.tools.project import _LAST_PLAN, _LAST_PLAN_EVENT, update_plan
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "dream-data")
    monkeypatch.setenv("DREAM_AGENTS_PATH", str(tmp_path / "dream-data" / "agents.json"))
    _LAST_PLAN.clear()
    _LAST_PLAN_EVENT.clear()
    starts, reports = [], ["Finding: totals wrong.\nVERDICT: FAIL", "VERDICT: PASS"]

    async def agents(payload):
        action = payload["action"]
        if action == "session_agent_start":
            starts.append(payload)
            return {"run_id": payload["run_id"], "session_id": "owner", "state": "completed"}
        if action == "session_agent_status":
            return {"runs": [{"run_id": s["run_id"], "session_id": "owner", "name": s["name"], "state": "completed",
                              "result": "", "error": "", "events": []} for s in starts]}
        if action == "session_agent_result":
            return {"run_id": payload["run_id"], "state": "completed",
                    "result": reports[[s["run_id"] for s in starts].index(payload["run_id"])]}
        if action == "lead_model":
            return {"provider": "anthropic", "model": "claude-fable-5-2", "mode": "auto"}
        return {"waiting": False, "seen": 1, "ok": True, "why": ""}
    workspace = tmp_path / "project"
    workspace.mkdir()
    shown = []
    with bind_context(ToolContext(None, None, None, "owner", workspace=workspace, session_agents=agents,
                                  emit=shown.append)):
        await update_plan.handler({"gated": True, "title": "CSV tool", "phases": [
            {"name": "Totals", "status": "in_progress", "acceptance": ["the last row sums each column"]},
            {"name": "Docs", "status": "pending", "acceptance": ["README says how"]}]})
        first = json.loads((await plan_gate.handler({"phase": "Totals", "evidence": "report.py", "files": []}))["content"][0]["text"])
        second = json.loads((await plan_gate.handler({"phase": "Totals", "evidence": "fixed", "files": []}))["content"][0]["text"])
    assert (first["verdict"], second["verdict"]) == ("FAIL", "PASS")
    plans = [event.data for event in shown if event.kind == "plan"]
    # saved; first check starts; its FAIL; second check starts; its PASS -- and the other phase's gate is untouched
    assert [plan["phases"][0]["gate"] for plan in plans] == ["open", "checking", "failed", "checking", "passed"]
    assert all(plan["gated"] is True and plan["title"] == "CSV tool" and plan["phases"][1]["gate"] == "open"
               and plan["phases"][0]["status"] == "in_progress" for plan in plans)
    assert plans[-1]["updated_at"] >= plans[0]["updated_at"]
    # the owner's /build off: the strip stops saying gated, and no phase keeps a gate
    from dream.core import build_pipeline, gate_evidence
    from dream.tools import project
    from types import SimpleNamespace
    plan_file = workspace / "PLAN.md"
    build_pipeline.begin(plan_file, "Docs", "d" * 32, "Verifier", gate_evidence.capture(workspace, []))
    project.show_gates(SimpleNamespace(emit=shown.append), plan_file)
    assert shown[-1].data["gated"] is True and shown[-1].data["phases"][1]["gate"] == "checking"
    # a record that cannot be read (not even text) changes nothing on the strip and raises nothing
    kept = build_pipeline.gate_file(plan_file).read_bytes()
    for damage in (b"\xff\xfe\x00\x80", b"{", b""):
        build_pipeline.gate_file(plan_file).write_bytes(damage)
        before = len(shown)
        project.show_gates(SimpleNamespace(emit=shown.append), plan_file)
        assert len(shown) == before
    build_pipeline.gate_file(plan_file).write_bytes(kept)
    from dream.tui.app import App
    app, printed = App.__new__(App), []
    app.workspace, app.engine = workspace, SimpleNamespace(session_id="owner")
    app.bus = SimpleNamespace(publish=shown.append)
    app.renderer = SimpleNamespace(console=SimpleNamespace(print=lambda text, **kw: printed.append(text)),
                                   error=printed.append)
    await app._build_command("off")
    assert "Gating is off" in printed[-1]
    last = shown[-1].data
    assert "gated" not in last and all("gate" not in phase for phase in last["phases"]) and last["title"] == "CSV tool"
    files_before = sorted(p.name for p in workspace.iterdir())
    # nothing is shown where no plan was shown in this process (a display, never a write)
    _LAST_PLAN_EVENT.clear()
    before = len(shown)
    project.show_gates(ToolContext(None, None, None, "owner", workspace=workspace, emit=shown.append),
                       workspace / "PLAN.md")
    assert len(shown) == before and sorted(p.name for p in workspace.iterdir()) == files_before

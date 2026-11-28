"""DREAM-467: update_plan forgives a local model's near-miss plan shapes instead of failing the call.

A status like "todo"/"complete"/"doing"/"wip" is normalized, a phase (or step) given as a plain string becomes
{name, status: pending}, and an unknown status defaults to pending -- so the plan lands instead of erroring.
"""
from dream.tools.project import update_plan
from test_update_plan import ws  # noqa: F401  (fixture)


async def test_status_aliases_and_string_phases_are_normalized(ws):
    _, emitted = ws
    out = await update_plan.handler({"title": "T", "phases": [
        {"name": "A", "status": "todo"},
        {"name": "B", "status": "complete", "summary": "done it"},
        "C",                                               # a phase given as a plain string
        {"name": "D", "status": "doing", "steps": [{"name": "s1", "status": "wip"}, "s2"]},
        {"name": "E", "status": "bananas"},                # unknown -> pending
    ]})
    assert not out.get("is_error"), out
    by = {p["name"]: p for p in emitted[-1].data["phases"]}
    assert by["A"]["status"] == "pending"
    assert by["B"]["status"] == "done"
    assert by["C"]["status"] == "pending"                  # string phase
    assert by["D"]["status"] == "in_progress"
    assert by["D"]["steps"][0]["status"] == "in_progress"  # "wip"
    assert by["D"]["steps"][1]["name"] == "s2" and by["D"]["steps"][1]["status"] == "pending"  # string step
    assert by["E"]["status"] == "pending"


async def test_a_phase_without_a_name_is_still_a_clear_error(ws):
    out = await update_plan.handler({"phases": [{"status": "pending"}]})
    assert out.get("is_error") and "name" in str(out)

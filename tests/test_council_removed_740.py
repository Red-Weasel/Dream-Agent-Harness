"""DREAM-740: the switched-off Council screens, tools and controls are gone; what replaced them still works.

Before this, the two tools, the four controls and /council only answered "retired" (DREAM-340, DREAM-637), and the
dialog's files and the Settings section were kept but unreachable. Now they do not exist. The living code that still
carries the old name (one model asking another through core/moe, the lead-agent handoff, Bench and review results
reaching the main model) is checked here only for being present and answering; its own tests are elsewhere."""
import asyncio
import importlib.util
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from dream.core.providers import get_provider
from dream.gui.bus import EventBus

STATIC = Path(__file__).resolve().parents[1] / "dream/gui/static"
GONE = ("consult", "council")


def _session_tools():
    """Every list a session's tools are built from: the base set, what the Engine adds, a bot's, a terminal's."""
    from dream.tools import registry
    from dream.tools.bot_tools import BOT_TOOLS
    from dream.tools.capability_tools import CAPABILITY_TOOLS
    from dream.tools.demonstration_tools import DEMONSTRATION_TOOLS
    from dream.tools.native import NATIVE_TOOLS
    from dream.tools.session_tools import SESSION_TOOLS
    return [*registry._BASE_TOOLS, *NATIVE_TOOLS, *DEMONSTRATION_TOOLS, *CAPABILITY_TOOLS, *BOT_TOOLS, *SESSION_TOOLS]


def test_the_two_tools_are_not_registered_anywhere_a_session_builds_its_tools():
    from dream.core import policy
    from dream.core.tool_one_liners import ONE_LINERS
    from dream.tools import registry
    from dream.tools.capability_tools import CAPABILITY_TOOLS
    from dream.tools.demonstration_tools import DEMONSTRATION_TOOLS
    from dream.tools.native import NATIVE_TOOLS

    assert importlib.util.find_spec("dream.tools.moe_tools") is None
    assert not {tool.name for tool in _session_tools()} & set(GONE)
    built = registry.build(extra_tools=[*NATIVE_TOOLS, *DEMONSTRATION_TOOLS, *CAPABILITY_TOOLS])
    assert not {tool.name for tool in built["catalog"]} & set(GONE)
    assert not set(built["names"]) & set(GONE)
    assert not set(ONE_LINERS) & set(GONE)
    assert not policy.builtin_names() & set(GONE)


def test_the_tool_context_no_longer_carries_an_advisor_line_up():
    from dream.tools.context import ToolContext

    assert "moe_config" not in ToolContext.__dataclass_fields__


def test_the_dialog_files_are_gone_and_nothing_asks_for_them():
    from dream import diagnostics

    assert not (STATIC / "council.js").exists() and not (STATIC / "council.css").exists()
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "council.js" not in page and "council.css" not in page
    assert not {"council.js", "council.css"} & set(diagnostics._STATIC)
    assert all((STATIC / name).is_file() for name in diagnostics._STATIC)


async def test_council_is_not_a_command_and_sends_nothing(tmp_path):
    from dream.tui.app import App

    app = App(provider="machx", model="fixture", workspace=str(tmp_path), gui=False)
    app.engine = SimpleNamespace(_moe=None, store=object())
    output = StringIO()
    app.renderer.console = Console(file=output, width=180, color_system=None)

    def forbidden(*args, **kwargs):
        raise AssertionError("/council reached a model")

    app._run_turn = forbidden
    await app._command("/council ask the board")
    assert "unknown command: /council" in output.getvalue()
    assert "retired" not in output.getvalue()


@pytest.fixture
def app(tmp_path):
    from dream.tui.app import App

    obj = App.__new__(App)
    obj.workspace = tmp_path
    obj.provider = obj.provider_kind = "machx"
    obj.mode = "ask"
    obj.model = "local-model"
    obj.provider_label = "MachX"
    obj._gui_prompts = asyncio.Queue(maxsize=32)
    obj._deferred_gui_prompt = None
    obj._council_pending = None
    obj._accepting_input = True
    obj._active_loop = None
    obj.interrupted = False
    obj.bus = EventBus()
    obj.renderer = SimpleNamespace(system=lambda text: None)
    obj.engine = SimpleNamespace(_moe=None, model="local-model", provider=get_provider("machx"),
                                 provider_label="MachX", session_id="session-a", effort=None, shared_signin=False,
                                 _backend_available=True)
    obj._studio_session_info = lambda: {"session_id": obj.engine.session_id}
    return obj


@pytest.mark.parametrize("action", ["council_status", "council_configure", "council_ask", "council_work"])
async def test_the_old_controls_are_unknown_actions_and_queue_nothing(app, action):
    with pytest.raises(ValueError, match="Unknown runtime action"):
        await app._runtime_control({"action": action})
    assert app._gui_prompts.empty() and app._council_pending is None
    assert not hasattr(app, "_consult_council")


def test_the_lead_agent_status_still_answers(app, monkeypatch):
    monkeypatch.setattr("dream.core.bench_calls.agent_choices", lambda **kw: [])
    status = app._council_status()                      # the agent_status control
    assert status["config"]["orchestrator"] == "machx" and status["config"]["advisors"] == []
    assert status["main_available"] is True and status["busy"] is False


def test_settings_has_no_council_section_and_refuses_its_keys():
    from dream.core import moe
    from dream.gui import settings_panel

    view = settings_panel.view(provider="machx", model=None)
    assert view["ok"] and all(section["id"] != "council" for section in view["sections"])
    assert not any(row["key"].startswith("council.") for section in view["sections"] for row in section["rows"])
    assert "council" not in settings_panel._RELOCATED_SECTIONS and "council" not in settings_panel._PLACEMENT
    assert not hasattr(settings_panel, "_council_section") and not hasattr(settings_panel, "_save_council")
    for key, value in (("council.advisor.codex", {"model": "m", "effort": ""}), ("council.main", {"provider": "codex"})):
        with pytest.raises(ValueError, match=key.replace(".", r"\.")):
            settings_panel.save(key, value)
    assert not moe.CONFIG_PATH.exists()                 # nothing writes the old Council file any more


def test_the_terminal_picker_has_no_council_row_or_screen():
    from dream.tui import picker

    assert not hasattr(picker, "moe_role_screen")
    assert "moe" not in {row.key for row in picker.detect_providers()}


async def test_one_model_can_still_ask_another(monkeypatch, tmp_path):
    """core/moe is what Bench, /critique, the reviewer, Sleepwalk and the Frontier loop ask another model through."""
    from dream.core import bench_calls, council_config, moe
    from dream.tui import critique_cmd

    seen = {}

    async def answer(provider, prompt, **kwargs):
        seen.update(provider=provider.key, prompt=prompt, **kwargs)
        return "an independent view"

    monkeypatch.setattr(moe, "_consult_openai", answer)
    assert await moe.consult_advisor("machx", "Is this right?", "background", cwd=str(tmp_path)) == "an independent view"
    assert seen["provider"] == "machx" and seen["prompt"] == "background\n\nIs this right?"
    assert moe.can_isolate("codex") and not moe.can_isolate("grok")
    assert moe._consultation_timeout(None, "machx") == 90.0 and moe._consultation_timeout(None, "codex") is None
    assert bench_calls.moe is moe and critique_cmd.moe is moe
    cfg = council_config.parse_config({"orchestrator": "machx", "advisors": []})
    assert cfg == moe.MoeConfig("machx", [])
    assert council_config.validate_model("fixture-model") == "fixture-model"
    assert {row["key"] for row in council_config.provider_choices()} >= {"anthropic", "codex", "machx"}
    assert isinstance(bench_calls.agent_choices(), list)


def test_the_engine_keeps_the_lead_agent_handoff_and_review_results(tmp_path):
    from dream.core import review_usage
    from dream.core.engine import Engine
    from dream.core.moe import MoeConfig
    from dream.tui.council import CouncilControls

    engine = Engine(provider="codex", model="selected", workspace=tmp_path, moe=MoeConfig("codex", ["anthropic"]))
    assert engine._moe.orchestrator == "codex" and engine._moe.advisors == []
    assert not hasattr(engine, "_council_roster")
    for name in ("configure_council", "record_council_results", "council_context", "_council_transfer"):
        assert callable(getattr(engine, name)), name
    assert engine.council_context() == ""               # no store yet: nothing to hand over, and no error
    for name in ("_council_status", "_queue_council_control", "_execute_council_control", "_work_council",
                 "_direct_work_selection", "_stop_dream_agent_work"):
        assert callable(getattr(CouncilControls, name)), name
    meter = SimpleNamespace()
    assert review_usage.attributed_meter(get_provider("codex"), scope="council", meter=meter) is not None

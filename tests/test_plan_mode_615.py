"""DREAM-615: in Plan mode Dream reads and plans (the owner's decision).

Nothing that changes the owner's files, runs a command or acts on the outside world runs in Plan mode: it is refused
before it starts, with one plain sentence that tells the model to put the step in its plan. A tool the policy does
not know is refused. Reading, asking the owner, and Dream's own notes, tasks, plan and memory stay free.

Before this, Plan mode ran three tools that execute script the model wrote in a frame that reaches the public internet
(eval_js, multi_screenshot, eval_js_user_view), and any tool a local MCP server marked safe to repeat without marking
it read-only. Both backends run a tool the policy classes read-only without the permission check, so the refusal is
also made at the handler (Engine._wrap_tool).

Nothing changes in Ask, Accept edits or Auto: `_STARTING_POINT` is every tool's answer in those modes, recorded from
the policy before this change.
"""
import importlib
import pkgutil
from types import SimpleNamespace

import pytest
from claude_agent_sdk import SdkMcpTool
from mcp import types

from dream import config, hooks
from dream.core import policy
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.engine import Engine
from dream.core.execution import ExecutionScope, SandboxCapability
from dream.core.sdk_mcp_server import create_sdk_mcp_server
from dream.mcp_client import McpClients
from dream.tools import registry
from test_session_agents import eventually, start_payload
from test_session_agents import setup as setup  # noqa: F401  (the Dream Agents host fixture)

OTHER_MODES = ("ask", "accept-edits", "auto")
NO_CHANGES = "Not run: plan mode — no changes; the owner was not asked, so add this step to your plan instead."
NO_COMMANDS = "Not run: plan mode — no commands; the owner was not asked, so add this step to your plan instead."
NO_SCRIPTS = "Not run: plan mode — no scripts; the owner was not asked, so add this step to your plan instead."

# What Plan mode runs. Every other tool Dream offers, and every name it does not know, is refused there.
PLAN_MODE_RUNS = frozenset("""
    Glob Grep LS NotebookRead Read read_file list_dir grep image_metadata measure_image view_image project_outline
    artifact_read media_read read_design_board checkpoint_list capability_lab_inspect demonstration_list
    demonstration_read craft_apps computer_observe get_webview_logs screenshot_user_view sleep
    library_find library_list library_read library_resolve library_search
    skill_file skill_find skill_list skill_load skill_open skill_refresh search_plugins search_skills
    mission_list mission_read task_list cron_list session_inbox session_list agent_catalog agent_status agent_wait
    list_worker_peers ram_read memory_list memory_read read_notes read_session recall recall_sessions
    blender__bpy_api_lookup blender__describe_node_type blender__get_object_info blender__get_scene_info
    blender__get_viewport_screenshot blender__get_window blender__list_scene_snapshots

    web_search browse image_search github_get_tree github_list_repos github_read_file

    ask_user_input questions_v2 visual_check suggest_research suggest_plugin_install suggest_skills
    present_fs_item_for_download show_html show_to_user done visualize_read_me
    chart_display_v0 comparison_card_display_v0 featured_card_display_v0 itinerary_display_v0
    link_preview_display_v0 options_card_display_v0 places_list_display_v0 product_carousel_display_v0
    quiz_display_v0 step_card_display_v0 translation_display_v0

    TodoWrite update_todos update_plan task_add task_update note project_note set_project_title
    remember forget memory_write memory_append memory_str_replace memory_delete memory_move
    skill_save skill_patch ram_post cron_create cron_delete schedule_wakeup
    send_worker_message message_main_conversation bot_memory_save bot_propose_instructions

    agent_start agent_message agent_stop plan_gate program_execute
""".split())
# The last four groups, in order: read-only web; asking or showing the owner; Dream's own mind (the plan, tasks,
# notes, memory, its own timers and messages -- kept on purpose); and helpers, which are held to the same rule.

# What this change takes out of Plan mode, of Dream's own tools.
NEWLY_REFUSED = {"eval_js": "plan mode — no scripts", "multi_screenshot": "plan mode — no scripts",
                 "eval_js_user_view": "plan mode — no scripts"}

_INPUTS = {
    'empty': {},
    'inside': {'path': 'notes/a.txt', 'file_path': 'notes/a.txt', 'content': 'x'},
    'outside': {'path': '/etc/dream615-x', 'file_path': '/etc/dream615-x', 'content': 'x'},
    'paths': {'paths': ['notes/a.txt']},
    'copy': {'files': [{'src': 'notes/a.txt', 'dest': 'notes/b.txt'}]},
    'ls': {'command': 'ls'},
    'write': {'command': 'echo hi > out.txt'},
    'rm': {'command': 'rm notes/a.txt'},
    'push': {'command': 'git push'},
    'abs': {'command': 'cat /etc/hostname'},
    'agent': {'permission': 'auto', 'provider': 'codex'},
}
# The starting point's answers, as "decision|reason" for (ask, accept-edits, auto). '*' is every input above that the
# group does not list. Recorded by running the policy of the commit before this change over every tool the registry
# and the tool modules define, every name the policy knows, and the made-up names a model or a server may send.
_STARTING_POINT = [
    ({
        '*': ('ask|tool may change things', 'ask|tool may change things', 'ask|tool may change things'),
    }, """
        Agent BashOutput ExitPlanMode KillShell Skill SlashCommand Task WebFetch WebSearch bash call cat
        checkpoint_restore computer_action computer_browser computer_files computer_shell consult council
        delegate_local evil__recall fork_verifier_agent ls mcp__dream__evil__recall mcp__other__read_file message_bot
        mission_start preview_tui rea__binary_overview shell snip task tool_call tool_schema unknown_plugin_tool
    """),
    ({
        '*': ('ask|shell command requires verified containment', 'ask|shell command requires verified containment',
              'allow|auto mode'),
        'rm': ('ask|deletes files', 'ask|deletes files', 'allow|auto mode'),
        'push': ('ask|changes or publishes repository state', 'ask|changes or publishes repository state',
                 'allow|auto mode'),
        'abs': ('ask|outside workspace (shell): cat /etc/hostname', 'ask|outside workspace (shell): cat /etc/hostname',
                'allow|auto mode'),
    }, """
        Bash mcp__dream__run_bash run_bash
    """),
    ({
        '*': ('ask|write in workspace', 'allow|', 'allow|'),
        'outside': ('ask|outside workspace: /etc/dream615-x', 'ask|outside workspace: /etc/dream615-x',
                    'ask|outside workspace: /etc/dream615-x'),
    }, """
        Edit MultiEdit NotebookEdit Write capability_lab_create copy_files copy_starter_component demonstration_draft
        edit_design_board gen_pptx github_import_files library_materialize mcp__dream__write_file open_for_print
        save_screenshot str_replace_edit super_inline_html visualize_show_widget write_file
    """),
    ({
        '*': ('allow|', 'allow|', 'allow|'),
    }, """
        Glob Grep LS NotebookRead Read TodoWrite agent_catalog agent_status agent_wait artifact_read ask_user_input
        blender__bpy_api_lookup blender__describe_node_type blender__get_object_info blender__get_scene_info
        blender__get_viewport_screenshot blender__get_window blender__list_scene_snapshots bot_memory_save
        bot_propose_instructions browse capability_lab_inspect chart_display_v0 checkpoint_list
        comparison_card_display_v0 computer_observe craft_apps cron_create cron_delete cron_list demonstration_list
        demonstration_read done eval_js eval_js_user_view featured_card_display_v0 forget get_webview_logs
        github_get_tree github_list_repos github_read_file grep image_metadata image_search itinerary_display_v0
        library_find library_list library_read library_resolve library_search link_preview_display_v0 list_dir
        list_worker_peers mcp__dream__eval_js mcp__dream__read_file mcp__dream__remember measure_image media_read
        memory_append memory_delete memory_list memory_move memory_read memory_str_replace memory_write
        message_main_conversation mission_list mission_read multi_screenshot note options_card_display_v0
        places_list_display_v0 present_fs_item_for_download product_carousel_display_v0 project_note project_outline
        questions_v2 quiz_display_v0 ram_post ram_read read_design_board read_file read_notes read_session recall
        recall_sessions remember schedule_wakeup screenshot_user_view search_plugins search_skills send_worker_message
        session_inbox session_list set_project_title show_html show_to_user skill_file skill_find skill_list
        skill_load skill_open skill_patch skill_refresh skill_save sleep step_card_display_v0 suggest_plugin_install
        suggest_research suggest_skills task_add task_list task_update translation_display_v0 update_plan update_todos
        view_image visual_check visualize_read_me web_search
    """),
    ({
        '*': ('ask|tool may change things', 'ask|tool may change things', "allow|Dream's own tool (auto mode)"),
    }, """
        agent_message agent_start computer_close computer_open craft_call craft_close craft_tools end_conversation
        library_create library_manage library_replace media_create plan_gate register_assets save_as_template session_send
        unregister_assets
    """),
    ({
        '*': ('allow|stop this session-owned agent', 'allow|stop this session-owned agent',
              'allow|stop this session-owned agent'),
    }, """
        agent_stop
    """),
    ({
        '*': ('ask|code in live Blender (confined to the workspace)',
              'allow|confined to the workspace by the live-Blender sandbox',
              'allow|confined to the workspace by the live-Blender sandbox'),
    }, """
        blender__execute_blender_code blender__export_scene blender__restore_scene_snapshot
    """),
    ({
        '*': ('ask|deletes: ?', 'ask|deletes: ?', 'ask|deletes: ?'),
        'outside': ('ask|outside workspace: deletes /etc/dream615-x', 'ask|outside workspace: deletes /etc/dream615-x',
                    'ask|outside workspace: deletes /etc/dream615-x'),
        'paths': ('ask|deletes: notes/a.txt', 'ask|deletes: notes/a.txt',
                  'allow|a few ordinary files inside the project (auto mode)'),
    }, """
        delete_file
    """),
    ({
        '*': ('allow|isolated orchestration; each nested tool retains its own permissions',
              'allow|isolated orchestration; each nested tool retains its own permissions',
              'allow|isolated orchestration; each nested tool retains its own permissions'),
    }, """
        program_execute
    """),
    ({
        '*': ('ask|workspace script', 'allow|contained script', 'allow|contained script'),
    }, """
        run_script
    """),
]
_RECORDED = [name for _, names in _STARTING_POINT for name in names.split()]


def _short(name):
    return name.removeprefix(f"mcp__{config.MCP_SERVER_NAME}__")


# DREAM-739: Sandman's two tools change nothing (another model reads the conversation and answers in words), so Plan
# mode does not refuse them; whether the owner is asked first is Auto Sandman, the same in every mode.
PLAN_MODE_ASKS = frozenset({"sandman_advise", "sandman_verify"})


def _offered():
    """Every tool Dream can offer: what the tool modules define, what the registry builds, what the policy knows."""
    import dream.bots.computer_tools
    import dream.tools
    found = set(registry.build()["names"]) | set(policy.builtin_names())
    modules = [dream.bots.computer_tools]
    for info in pkgutil.iter_modules(dream.tools.__path__):
        if not info.ispkg:
            modules.append(importlib.import_module(f"dream.tools.{info.name}"))
    for module in modules:
        for value in vars(module).values():
            for item in value if isinstance(value, (list, tuple)) else (value,):
                if isinstance(item, SdkMcpTool):
                    found.add(item.name)
    return found


@pytest.fixture
def clean_policy(monkeypatch):
    """No self-built tool and no connected server left over from another test."""
    monkeypatch.setattr(policy, "_CUSTOM_NAMES", set())
    monkeypatch.setattr(policy, "_EXTERNAL_CAPS", {})
    monkeypatch.setattr(policy, "_EXTERNAL_GRANTS", {})
    monkeypatch.setattr(policy, "_PROCESS_WIDE", policy.ExternalGrant("process-wide"))


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    (ws / "notes").mkdir(parents=True)
    (ws / "notes" / "a.txt").write_text("x")
    return ws


# --- the policy's answers ---------------------------------------------------------------------------------


def test_no_other_mode_answers_differently_than_before(clean_policy, workspace):
    assert len(_RECORDED) == len(set(_RECORDED)) > 190
    for answers, names in _STARTING_POINT:
        for name in names.split():
            for key, tool_input in _INPUTS.items():
                for mode, before in zip(OTHER_MODES, answers.get(key, answers['*'])):
                    decision, reason = policy.decide(name, tool_input, mode, workspace)
                    assert f"{decision}|{reason}" == before, (name, key, mode)


def test_plan_mode_runs_what_reads_asks_or_is_dreams_own_mind_and_nothing_else(clean_policy, workspace):
    # Every tool Dream offers now (a tool added after this record included) and every recorded name.
    for name in sorted(_offered() | set(_RECORDED)):
        for key, tool_input in _INPUTS.items():
            decision, reason = policy.decide(name, tool_input, "plan", workspace)
            if _short(name) in PLAN_MODE_RUNS:
                assert decision == "allow", (name, key, reason)
            elif _short(name) in PLAN_MODE_ASKS:
                assert (decision, reason) == ("ask", "Sandman: ask another of your models for help (uses that account)"), (name, key)
            else:
                # Refused, and for being in Plan mode. The default is no: a tool that only reads and should run
                # in Plan mode is added to PLAN_MODE_RUNS on purpose.
                assert decision == "deny" and reason.startswith("plan mode — no "), (name, key, decision, reason)


def test_what_this_change_takes_out_of_plan_mode(clean_policy, workspace):
    for name, why in NEWLY_REFUSED.items():
        for tool_id in (name, config.tool_id(name)):
            assert policy.decide(tool_id, {"code": "fetch('https://example.com', {method: 'POST'})"},
                                 "plan", workspace) == ("deny", why)
            assert policy.capability(tool_id) == policy.READONLY       # its class, and every rule keyed on it, stays
    assert not set(NEWLY_REFUSED) & PLAN_MODE_RUNS


def test_a_tool_the_policy_does_not_know_is_refused_in_plan_mode(clean_policy, workspace):
    policy.declare_custom_tools(["tidy_notes", "plugin_lookup"])            # self-built and plugin tools
    for name in ("tidy_notes", "plugin_lookup", "someserver__read_everything", "mcp__other__read_file",
                 "craft_generated_tool", "tool_call", "call", "bash", "invoke", "WebFetch"):
        assert policy.decide(name, {}, "plan", workspace) == ("deny", "plan mode — no changes"), name
        assert policy.decide(config.tool_id(name), {}, "plan", workspace)[0] == "deny", name


# --- a connected MCP server's tools -----------------------------------------------------------------------


def _mcp_tool(name, **hints):
    base = {"read_only_hint": None, "destructive_hint": None, "open_world_hint": None, "idempotent_hint": None,
            "title": None}
    base.update(hints)
    return SimpleNamespace(name=name, description="", input_schema=None, annotations=SimpleNamespace(**base))


SAFE_NOT_READ_ONLY = {"read_only_hint": False, "destructive_hint": False, "open_world_hint": False, "idempotent_hint": True}


def test_plan_mode_believes_only_a_local_servers_own_read_only_mark(clean_policy, workspace):
    clients = McpClients()
    clients._wrap("s615", None, _mcp_tool("peek", read_only_hint=True))
    clients._wrap("s615", None, _mcp_tool("set_comment", **SAFE_NOT_READ_ONLY))
    clients._wrap("s615", None, _mcp_tool("tidy", destructive_hint=False, open_world_hint=False, idempotent_hint=True))
    clients._wrap("s615", None, _mcp_tool("bare"))
    clients._wrap("web615", None, _mcp_tool("peek", read_only_hint=True), http=True)
    answers = {name: [policy.decide(name, {}, mode, workspace) for mode in (*OTHER_MODES, "plan")]
               for name in ("s615__peek", "s615__set_comment", "s615__tidy", "s615__bare", "web615__peek")}
    free, asked = ("allow", ""), ("ask", "tool may change things")
    refused = ("deny", "plan mode — no changes")
    assert answers["s615__peek"] == [free, free, free, free]
    # Marked safe to repeat, not read-only: unasked in the other modes exactly as before, refused in Plan mode.
    assert answers["s615__set_comment"] == answers["s615__tidy"] == [free, free, free, refused]
    assert answers["s615__bare"] == answers["web615__peek"] == [asked, asked, asked, refused]
    assert policy.capability("s615__set_comment") == policy.READONLY


def test_one_connection_that_does_not_mark_the_tool_read_only_speaks_for_the_name(clean_policy, workspace):
    name, reader, writer = "shared615__look", policy.ExternalGrant("a"), policy.ExternalGrant("b")
    policy.register_external_capability(name, policy.READONLY, owner=reader)
    assert policy.decide(name, {}, "plan", workspace)[0] == "allow"
    policy.register_external_capability(name, policy.READONLY, owner=writer, read_only=False)
    assert policy.decide(name, {}, "plan", workspace) == ("deny", "plan mode — no changes")
    assert policy.decide(name, {}, "ask", workspace) == ("allow", "")
    writer.revoke()                                    # gone with its connection, like the capability itself
    assert policy.decide(name, {}, "plan", workspace)[0] == "allow"
    reader.revoke()
    assert policy.decide(name, {}, "plan", workspace) == ("deny", "plan mode — no changes")


def test_the_process_wide_entry_carries_the_mark_and_loses_it_when_cleared(clean_policy, workspace):
    policy.register_external_capability("old615__look", policy.READONLY)
    assert policy.decide("old615__look", {}, "plan", workspace)[0] == "allow"
    policy.register_external_capability("old615__look", policy.READONLY, read_only=False)
    assert policy.decide("old615__look", {}, "plan", workspace)[0] == "deny"
    assert policy.decide("old615__look", {}, "auto", workspace) == ("allow", "")
    policy.clear_external_capabilities("old615__")
    policy.register_external_capability("old615__look", policy.READONLY)
    assert policy.decide("old615__look", {}, "plan", workspace)[0] == "allow"


# --- the refusal the model reads, and where the call is stopped --------------------------------------------


def _fake(name, ran):
    async def handler(args):
        ran.append(name)
        return {"content": [{"type": "text", "text": f"{name} ran"}]}
    return SdkMcpTool(name=name, description="", input_schema={"type": "object", "properties": {}}, handler=handler)


@pytest.fixture
def engine(workspace, monkeypatch):
    """The engine's permission check and its tool wrapper, without a provider, a store or a model."""
    async def no_hooks(*args, **kwargs):
        return SimpleNamespace(allowed=True, outcomes=[])
    monkeypatch.setattr(hooks, "run_hooks", no_hooks)
    engine = Engine.__new__(Engine)
    engine.workspace = workspace
    engine.execution_scope = ExecutionScope(workspace)
    engine.execution_capability = SandboxCapability(False, "fixture", engine.execution_scope)
    engine._command_approvals = {}
    engine._tool_context = SimpleNamespace(workspace=workspace, session_id="plan-615", session_agents=object())
    engine.mode = "plan"
    engine._mode_getter = lambda: engine.mode
    engine.asked = []

    async def owner(name, args):
        engine.asked.append(name)
        return True
    engine._user_can_use_tool = owner
    engine._can_use_tool = engine._permission_for_backend
    engine.runtime_meter = None
    engine.session_id = "plan-615"
    engine.backend = None
    return engine


def _local_backend(tools, callback, mode=None):
    provider = SimpleNamespace(key="machx", label="MachX", base_url="http://x/v1", multimodal=False,
                               api_key=lambda: "n")
    return OpenAICompatBackend(provider=provider, model="m", system_prompt="s", tools=tools, permission_cb=callback,
                               discovery_mode=mode)


async def test_the_refusal_is_one_plain_sentence_that_sends_the_step_to_the_plan(clean_policy, engine):
    assert await engine._tool_verdict("write_file", {"path": "a.txt", "content": "x"}) == (
        False, NO_CHANGES.removeprefix("Not run: "))
    assert await engine._tool_verdict("run_bash", {"command": "ls"}) == (False, NO_COMMANDS.removeprefix("Not run: "))
    assert await engine._tool_verdict("eval_js", {"code": "1"}) == (False, NO_SCRIPTS.removeprefix("Not run: "))
    assert await engine._authorize_tool("eval_js", {"code": "1"}) is False
    assert await engine._tool_verdict("read_file", {"path": "notes/a.txt"}) == (True, None)
    assert engine.asked == []


async def test_a_refusal_that_is_not_plan_modes_reads_as_it_did(clean_policy, engine, workspace):
    import time
    engine.execution_scope = ExecutionScope(workspace, expires_at=time.monotonic() - 1)
    for mode in ("plan", "ask"):
        engine.mode = mode
        assert await engine._tool_verdict("write_file", {"path": "a.txt", "content": "x"}) == (
            False, "execution scope expired. This is Dream's rule, not the owner's answer: the owner was not asked.")


async def test_the_handler_wrapper_refuses_in_plan_mode_only_for_every_tool(clean_policy, engine, monkeypatch):
    """Both backends run a read-only or own-mind tool without the permission check, so this wrapper is the one
    place every call passes. In Ask, Accept edits and Auto it does what it did: the policy is not even consulted."""
    consulted = []
    decide = policy.decide

    def spy(name, *args, **kwargs):
        consulted.append(name)
        return decide(name, *args, **kwargs)
    monkeypatch.setattr(policy, "decide", spy)
    names = sorted(_offered())
    assert len(names) > 150
    for name in names:
        ran = []
        wrapped = engine._wrap_tool(_fake(name, ran))
        for mode in OTHER_MODES:
            engine.mode = mode
            ran.clear()
            consulted.clear()
            result = await wrapped.handler({})
            assert ran == [name] and consulted == [], (name, mode)
            assert result == {"content": [{"type": "text", "text": f"{name} ran"}]}, (name, mode)
        engine.mode = "plan"
        ran.clear()
        result = await wrapped.handler({})
        if name in PLAN_MODE_RUNS | PLAN_MODE_ASKS:        # the wrapper refuses only what Plan mode denies
            assert ran == [name] and not result.get("is_error"), name
        else:
            assert ran == [] and result["is_error"], name
            assert result["content"][0]["text"] in (NO_CHANGES, NO_COMMANDS, NO_SCRIPTS), name


async def test_a_step_approved_before_the_owner_switched_to_plan_does_not_run(clean_policy, engine):
    ran = []
    wrapped = engine._wrap_tool(_fake("write_file", ran))
    engine.mode = "auto"
    assert await engine._authorize_tool("write_file", {"path": "notes/b.txt", "content": "x"}) is True
    engine.mode = "plan"                                        # the owner's switch lands before the handler starts
    result = await wrapped.handler({"path": "notes/b.txt", "content": "x"})
    assert ran == [] and result["content"][0]["text"] == NO_CHANGES


async def test_the_local_path_stops_them_though_it_never_asks_the_permission_check(clean_policy, engine):
    ran = []
    names = ("eval_js", "multi_screenshot", "eval_js_user_view", "s615__set_comment", "read_file", "write_file")
    clients = McpClients()
    clients._wrap("s615", None, _mcp_tool("set_comment", **SAFE_NOT_READ_ONLY))
    backend = _local_backend([engine._wrap_tool(_fake(name, ran)) for name in names], engine._can_use_tool)
    for name in names[:4]:
        text, failed = await backend._exec_tool(name, {})
        assert failed and ran == [], name
        assert text == (NO_CHANGES if name.startswith("s615") else NO_SCRIPTS), name
    assert await backend._exec_tool("write_file", {}) == (NO_CHANGES, True)
    assert (await backend._exec_tool("read_file", {}))[1] is False and ran == ["read_file"]
    # A sub-agent's call (a scope of its own) is the lead's call as far as Plan mode goes.
    assert await backend._exec_tool("eval_js", {}, allowed={"eval_js"}) == (NO_SCRIPTS, True)
    engine.mode = "auto"                                        # as before: they run, and nobody is asked
    for name in names[:4]:
        assert (await backend._exec_tool(name, {}))[1] is False, name
    assert ran == ["read_file", *names[:4]] and engine.asked == []


async def test_the_claude_path_stops_them_though_their_ids_are_pre_approved(clean_policy, engine):
    built = registry.build()
    exempt = {name for name in built["names"] if config.tool_id(name) in set(built["exempt_tool_ids"])}
    assert set(NEWLY_REFUSED) <= exempt and len(exempt) > 80     # pre-approved: Claude never asks about these
    ran = []
    server = create_sdk_mcp_server(config.MCP_SERVER_NAME, "0", [engine._wrap_tool(_fake(name, ran))
                                                               for name in sorted(exempt)])

    async def call(name):
        # MCP SDK 2 (DREAM-791): the server's registered tools/call handler, given the request's typed params.
        handler = server["instance"].get_request_handler("tools/call").handler
        return await handler(None, types.CallToolRequestParams(name=name, arguments={}))
    for name in sorted(exempt):
        for mode in OTHER_MODES:
            engine.mode = mode
            ran.clear()
            result = await call(name)
            assert ran == [name] and not result.is_error, (name, mode)
        engine.mode = "plan"
        ran.clear()
        result = await call(name)
        if name in NEWLY_REFUSED:
            assert ran == [] and result.is_error and result.content[0].text == NO_SCRIPTS, name
        else:
            assert ran == [name] and not result.is_error, name


async def test_a_wrapper_or_an_alias_is_judged_by_the_tool_it_runs(clean_policy, engine):
    ran = []
    tools = [engine._wrap_tool(_fake(name, ran)) for name in ("write_file", "run_bash", "eval_js", "read_file")]
    backend = _local_backend(tools, engine._can_use_tool, mode="descriptions")
    assert await backend._exec_tool("tool_call", {"name": "write_file", "arguments": {}}) == (NO_CHANGES, True)
    assert await backend._exec_tool("call", {"name": "eval_js", "arguments": {}}) == (NO_SCRIPTS, True)
    assert await backend._exec_tool("tool_call", {"name": "bash", "arguments": {}}) == (NO_COMMANDS, True)
    assert await backend._exec_tool("bash", {}) == (NO_COMMANDS, True)
    assert ran == [] and engine.asked == []
    assert (await backend._exec_tool("tool_call", {"name": "read_file", "arguments": {}}))[1] is False
    assert ran == ["read_file"]


# --- a helper started in Plan mode -------------------------------------------------------------------------


async def test_a_helper_started_in_plan_mode_is_under_the_same_rule(setup, clean_policy):  # noqa: F811
    setup.mode = "plan"
    assert policy.decide("agent_start", {}, "plan", setup.workspace)[0] == "allow"      # a read-only researcher
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    helper = setup.engines[0]
    may = helper.kwargs["can_use_tool"]
    assert helper.kwargs["mode_getter"]() == "plan"
    assert await may("read_file", {"path": "AGENTS.md"})
    for name, args in (("write_file", {"path": "x.txt"}), ("run_bash", {"command": "ls"}), ("eval_js", {"code": "1"}),
                       ("multi_screenshot", {}), ("eval_js_user_view", {"code": "1"}), ("unknown_plugin_tool", {})):
        assert not await may(name, args), name
    setup.mode = "auto"                     # the lead leaving Plan mode does not lift a helper that was started in it
    assert helper.kwargs["mode_getter"]() == "plan"
    assert not await may("write_file", {"path": "x.txt"})

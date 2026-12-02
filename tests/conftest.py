"""Shared fixtures. The embedding model is loaded once per test session."""

import os as _os

# The source carries no Google client values (dream/core/signin/antigravity.py): the tests use stand-ins, set
# here before anything imports that module.
_os.environ.setdefault("DREAM_GEMINI_CLIENT_ID", "stand-in-client-id")
_os.environ.setdefault("DREAM_GEMINI_CLIENT_SECRET", "stand-in-client-value")

import pytest

import dream.config as config
from dream.memory.embeddings import Embedder, Reranker


def pytest_addoption(parser):
    parser.addoption("--with-models", action="store_true", default=False,
                     help="Allow tests to download/load embedding and reranking models")


@pytest.fixture(scope="session", autouse=True)
def _model_loading_opt_in(request):
    if request.config.getoption("--with-models"):
        yield
        return
    import sys
    original_embed = Embedder._ensure
    original_rerank = Reranker._ensure
    def guarded(original, module_name, class_name):
        def requires_model(self):
            runtime = "sentence_transformers" if getattr(self, "_gemma", False) else module_name
            factory_name = "SentenceTransformer" if runtime == "sentence_transformers" else class_name
            module = sys.modules.get(runtime)
            factory = getattr(module, factory_name, None)
            # Tests that provide a fake factory still exercise real locking and
            # recovery. Only loading the actual model requires the opt-in.
            if factory is not None and not getattr(factory, "__module__", "").startswith(("fastembed", "sentence_transformers")):
                return original(self)
            pytest.skip("model-loading check: opt in with --with-models after resource preflight")
        return requires_model
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Embedder, "_ensure", guarded(original_embed, "fastembed", "TextEmbedding"))
        patch.setattr(Reranker, "_ensure", guarded(original_rerank, "fastembed.rerank.cross_encoder", "TextCrossEncoder"))
        yield


@pytest.fixture
def _suite_patch():
    """DREAM-686: the patcher the suite's own isolation uses. It is not the `monkeypatch` a test holds, so a test's
    `monkeypatch.undo()` drops that test's stand-ins and nothing else: never the redirects below, which keep every
    test out of the owner's real memory, data, logs, Bots, sign-ins and keyring (a test's undo once did exactly
    that, and a sync then rewrote the real memory index). A test's own patch over one of these values still works,
    and undoing it returns to the redirect."""
    patch = pytest.MonkeyPatch()
    try:
        yield patch
    finally:
        patch.undo()


@pytest.fixture(autouse=True)
def _isolate_runtime_settings(tmp_path, _suite_patch, request):
    """Keep settings, the default database, and transcript files inside each test."""
    data = tmp_path / "data"
    # Ordinary Engines now look up approved guidance at startup; no test may
    # inherit the owner's private adoption/evaluation state.
    _suite_patch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    # Production enables local Gemma. Model-free tests keep their historical
    # no-model Engine path; embedding tests opt in explicitly or inject fakes.
    if not request.config.getoption("--with-models"):
        _suite_patch.setattr(config, "SEMANTIC_MEMORY", False)
    _suite_patch.setattr(config, "DATA_DIR", data)
    # These paths were derived at config import time; changing DATA_DIR alone
    # leaves WorkingMemory and default Engine stores pointing at live data.
    _suite_patch.setattr(config, "SESSIONS_DIR", data / "sessions")
    _suite_patch.setattr(config, "DB_PATH", data / "dream.db")
    _suite_patch.setenv("DREAM_EXTENSION_SETTINGS", str(tmp_path / "extensions.json"))
    # The project settings file is the registered workspace's (DREAM-146): no test inherits another's App.
    from dream.core import settings as runtime_settings
    _suite_patch.setattr(runtime_settings, "_WORKSPACE", None)
    # The saved Council file is read at every session start and by `dream settings check` (DREAM-148): never the
    # owner's var/moe.json from a test.
    from dream.core import moe
    _suite_patch.setattr(moe, "CONFIG_PATH", tmp_path / "var" / "moe.json")
    # Sleepwalk's store (DREAM-158): a test's Dream session never schedules or runs the owner's automations.
    from dream.sleepwalk import store as sleepwalk_store
    _suite_patch.setattr(sleepwalk_store, "ROOT", data / "sleepwalk")
    # Sleepwalk's run folders (DREAM-202): made under a private root of this test's own, never the owner's runtime
    # directory or cache directory (the trust rules on those have their own tests, which put the real selection back).
    from dream.sleepwalk import runner as sleepwalk_runner
    run_root = tmp_path / "private-run-root"
    run_root.mkdir(mode=0o700)
    _suite_patch.setattr(sleepwalk_runner, "_ROOTS", (lambda: (run_root, ""),))


@pytest.fixture(autouse=True)
def _discovery_mode_the_suite_was_written_for(_suite_patch):
    """Description discovery is Dream's default since 2026-10-13 (dream/core/discovery.py). Most of this suite was
    written for the full tool list and asserts its prompts, schema budgets and task skill injection, so it runs with
    DREAM_DISCOVERY_MODE=default (Dream processes the tests start inherit it). The description-mode tests set their
    own mode: test_description_discovery*.py, test_tool_one_liners.py, and the DeepSleep terminal of
    test_turn_prompt_box_page.py, which starts without the variable."""
    from dream.core import discovery
    _suite_patch.setenv(discovery.MODE_ENV, discovery.DEFAULT)
    _suite_patch.setattr(discovery, "_STARTUP", discovery.read_environment())


FEED_LAYOUT_TESTS = {"test_workers_feed_704", "test_quiz_model_choice_710", "test_agent_rows_707", "test_quiz_eval_697", "test_quiz_live_699", "test_outcome_at_a_glance_702", "test_deepswe_717"}


@pytest.fixture(autouse=True)
def _workers_layout_the_suite_was_written_for(_suite_patch, request):
    """The workers view is the feed since 2026-11-21 (DREAM-704: the orchestrator, one worker's tall feed, the All
    agents list always there). The tests of the view written before it describe two windows and a strip of cards,
    and they still check what both share (controls, requests, messages, states), so they run against that layout:
    the server serves it only under DREAM_NESTED_LAYOUT=cards. The feed's own tests are named above."""
    if request.module.__name__.rsplit(".", 1)[-1] not in FEED_LAYOUT_TESTS:
        _suite_patch.setenv("DREAM_NESTED_LAYOUT", "cards")


@pytest.fixture(autouse=True)
def _prompt_optimizer_off(_suite_patch):
    """The prompt optimizer reads every typed prompt with two extra model requests (2026-10-11): off in tests,
    Dream terminals they start included, so a test's model sees only the requests it scripts. Its own tests turn
    it on."""
    _suite_patch.setenv("DREAM_PROMPT_OPTIMIZER", "0")


@pytest.fixture(autouse=True)
def _isolate_logs(tmp_path, _suite_patch):
    """Tests build real Engines whose _log_stderr writes to config.LOG_DIR — send
    that at a temp dir so the suite never pollutes the live var/logs/cli.log (which
    once made fake test errors look like real consolidation 500s)."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    _suite_patch.setattr(config, "LOG_DIR", log_dir)


@pytest.fixture(autouse=True)
def _isolate_memory(tmp_path, _suite_patch):
    """Phase 9 made memory/ the source of truth, and every memory write goes
    straight to config.MEMORY_DIR — so a test that forgets to redirect it would
    file test facts into the user's real memory and migrate their real files early
    (it happened once). Every test gets its own tree; a test that wants a
    specific layout still monkeypatches over this."""
    root = tmp_path / "memory"
    root.mkdir()
    _suite_patch.setattr(config, "MEMORY_DIR", root)
    _suite_patch.setattr(config, "SEMANTIC_DIR", root / "semantic")
    _suite_patch.setattr(config, "PROCEDURAL_DIR", root / "procedural")
    _suite_patch.setattr(config, "EPISODIC_DIR", root / "episodic")
    _suite_patch.setattr(config, "MEMORY_INDEX_FILE", root / "MEMORY.md")
    _suite_patch.setattr(config, "IDENTITY_FILE", root / "IDENTITY.md")
    _suite_patch.setattr(config, "THREADS_FILE", root / "THREADS.md")
    _suite_patch.setattr(config, "INSTRUCTIONS_FILE", root / "INSTRUCTIONS.md")


@pytest.fixture(autouse=True)
def _isolate_plugins(_suite_patch):
    """plugins.load() -- an Engine boot, extensions reviewing a module -- fills a module-global
    roster from the checkout's plugins/ directory (understand-anything's ten agents today) and
    nothing unloads it, so those plugin agents followed the suite into tests/test_local_subagents.py
    (DREAM-099). Every test starts from the roster it inherited and hands it back afterwards; a
    test that loads plugins still sees them for its own duration."""
    from dream import plugins
    for name in ("_LOADED", "_WARNINGS", "_EXTRA_WARNINGS"):
        _suite_patch.setattr(plugins, name, list(getattr(plugins, name)))


@pytest.fixture(scope="session")
def session_embedder():
    e = Embedder()
    if not e.available():
        pytest.skip("embedder unavailable")
    return e


@pytest.fixture(autouse=True)
def _guard_hardware_telemetry(tmp_path):
    from telemetry_guard import guard_telemetry

    with guard_telemetry(tmp_path) as guard:
        yield guard


@pytest.fixture
def pre_dream176_line(monkeypatch):
    """The compaction line these landing tests were calibrated on before DREAM-176: 0.75 of the window, 0.85 from 64k
    up. DREAM-176 made it one line for every window (behaviour.context_trigger, 80 by default; test_context_management
    covers that). These tests measure how precisely a compaction fires before its line and lands on its target, which
    does not depend on where the line is, so they keep the line their fixtures' sizes were chosen for."""
    from dream.core.backends import openai_compat

    def line(window: int, trigger: int | None = None) -> float:
        if openai_compat._COMPACT_AT is not None:
            return openai_compat._COMPACT_AT
        return 0.85 if window >= 65536 else 0.75
    monkeypatch.setattr(openai_compat, "compact_at", line)


@pytest.fixture(autouse=True)
def _isolate_bots(tmp_path, _suite_patch):
    """Bots (DREAM-300): the bots root, the runner's discovery file and the locks move into this test's tmp_path. The paths are
    functions read at each call (dream/bots/paths.py), so setting the variable here is enough; nothing reads
    ~/.local/share/dream/bots from a test. The folder is not created: the store creates it on first use."""
    _suite_patch.setenv("DREAM_BOTS_ROOT", str(tmp_path / "bots"))


@pytest.fixture(autouse=True)
def _isolate_signin(tmp_path, _suite_patch):
    """Sign-in (the provider workstream): no test reaches the owner's keyring, a real provider, or another process's refresh lock.
    default_store() is an empty in-memory store; `import keyring` fails (a test that wants a fake module installs its own after this);
    the lock files live under tmp_path; the sign-in and transport HTTP clients refuse any host that is not loopback."""
    import sys
    from signin_fakes import loopback_only_transport
    from dream.core.signin import store as signin_store, credentials as signin_credentials, oauth as signin_oauth
    memory = signin_store.MemoryStore()
    _suite_patch.setattr(signin_store, "default_store", lambda: memory)
    _suite_patch.setitem(sys.modules, "keyring", None)
    _suite_patch.setattr(signin_credentials, "LOCK_DIR", tmp_path / "signin-locks")
    signin_credentials.reset()
    _suite_patch.setattr(signin_oauth, "TRANSPORT", loopback_only_transport())
    try:
        from dream.core.backends.transports import base as transports_base   # Q1's package; absent until Q1 lands
    except ImportError:
        pass
    else:
        _suite_patch.setattr(transports_base, "TRANSPORT", loopback_only_transport())


@pytest.fixture(autouse=True)
def _no_real_google_program(_suite_patch):
    """DREAM-833: no test starts Google's Antigravity program (`agy`). Gemini runs through that program now, so the
    loopback-only HTTP guard above no longer covers it: on 2026-12-02 test runs on a machine where the program
    is installed started it for real (model "test-model", and `agy models`).
    The program is "not installed" for every test, as it is on the machines that run the suite elsewhere; a test
    that needs it supplies its own stand-in (a backend factory, a patched lookup, a fake executable)."""
    from dream.core import cli_discovery
    from dream.core.backends import cli_agent
    from dream.core.backends.transports import antigravity_cli
    for module in (cli_discovery, cli_agent, antigravity_cli):
        found = module.locate_command
        _suite_patch.setattr(module, "locate_command",
                             lambda command, _found=found: None if command == "agy" else _found(command))

    async def not_listed(*, force=False):
        raise antigravity_cli.NotInstalled("tests do not start Google's Antigravity program")
    _suite_patch.setattr(antigravity_cli, "listed_models", not_listed)
    _suite_patch.setattr(antigravity_cli, "_listed", None)


@pytest.fixture(autouse=True)
def _fresh_tool_retrievers():
    """DREAM-668: the tool-search retriever is shared by the process; a test starts without another test's index."""
    from dream.core import tool_retrieval
    tool_retrieval._SHARED.clear()
    tool_retrieval._STOP.clear()
    yield
    # DREAM-676: no build of this test outlives it (it would run on under the next test's stand-ins)
    with tool_retrieval._LIVE_LOCK:
        workers = list(tool_retrieval._LIVE)
    if workers:
        tool_retrieval._STOP.set()
        for worker in workers:
            worker.join(10)
    tool_retrieval._STOP.clear()


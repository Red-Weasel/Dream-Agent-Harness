"""DREAM-524: the model sees how a long command ENDED, not only how it began.

A result over the history cap kept its first 24,000 characters. For a build or a test run that is the opening of the
log; the failure and the summary are at the end.
"""
from types import SimpleNamespace

from dream.core.backends import openai_compat
from dream.core.backends.openai_compat import OpenAICompatBackend, _clamp, _clamp_ends


def test_a_short_output_is_untouched():
    assert _clamp_ends("ok\n", 100) == "ok\n"


def test_a_long_output_keeps_both_ends_and_says_what_is_missing():
    log = "START of the build\n" + "compiling unit\n" * 5000 + "FAILED tests/test_x.py::test_y - AssertionError\n1 failed, 811 passed\n"
    cut = _clamp_ends(log, 3000)
    assert cut.startswith("START of the build") and cut.rstrip().endswith("1 failed, 811 passed")
    assert "FAILED tests/test_x.py::test_y" in cut
    assert f"{len(log) - 3000} chars of output elided here" in cut
    assert len(cut) < 3000 + 250
    assert "1 failed" not in _clamp(log, 3000)                 # what the model used to be left with


async def test_only_a_shell_result_is_cut_that_way():
    provider = SimpleNamespace(key="machx", label="MachX", base_url="http://x/v1", multimodal=False,
                               api_key=lambda: "n")
    backend = OpenAICompatBackend(provider=provider, model="m", system_prompt="s", tools=[], permission_cb=None)
    big = "first line\n" + "x" * (openai_compat._TOOL_RESULT_CAP * 2) + "\nlast line"
    shell = await backend._lead_observation(big, "c1", name="run_bash")
    read = await backend._lead_observation(big, "c2", name="read_file")
    assert shell.startswith("first line") and shell.endswith("last line")
    assert read.startswith("first line") and "last line" not in read and read.endswith("chars elided]")


# --- DREAM-536: the ending of a FLOODING command survives collection too ---------------------------------------

async def test_a_flooding_command_keeps_its_first_bytes_and_its_last(tmp_path):
    import sys
    from dream.core import execution as ex
    code = ("import sys\n"
            "sys.stdout.write('FIRST LINE\\n')\n"
            "for n in range(4000):\n"
            "    sys.stdout.write('filler line %06d ' % n + 'x' * 80 + '\\n')\n"
            "sys.stdout.write('FAILED tests/test_x.py::test_y\\n1 failed, 811 passed\\n')\n")
    result = await ex.run_owned([sys.executable, "-c", code], cwd=tmp_path, env=ex.minimal_environment(),
                                timeout=30, max_output=20_000, keep_tail=4_000)
    text = result.output.decode()
    assert result.returncode == 0 and result.truncated
    assert text.startswith("FIRST LINE") and text.rstrip().endswith("1 failed, 811 passed")
    assert "FAILED tests/test_x.py::test_y" in text
    assert "bytes of output omitted here; the start and the end are kept" in text
    assert len(result.output) <= 20_000 + 4_000 + 120
    plain = await ex.run_owned([sys.executable, "-c", code], cwd=tmp_path, env=ex.minimal_environment(),
                               timeout=30, max_output=20_000)
    assert plain.truncated and len(plain.output) == 20_000 and b"1 failed" not in plain.output   # as before


async def test_an_output_that_fits_in_both_parts_is_whole_and_not_called_truncated(tmp_path):
    import sys
    from dream.core import execution as ex
    code = "import sys\nsys.stdout.write('a' * 1000 + 'END')\n"
    result = await ex.run_owned([sys.executable, "-c", code], cwd=tmp_path, env=ex.minimal_environment(),
                                timeout=30, max_output=600, keep_tail=4_000)
    assert result.output == b"a" * 1000 + b"END" and not result.truncated


# --- DREAM-551: a looked-up tool definition enters the history whole ------------------------------------------

async def test_a_looked_up_definition_is_not_clipped_at_the_ordinary_cap():
    provider = SimpleNamespace(key="machx", label="MachX", base_url="http://x/v1", multimodal=False,
                               api_key=lambda: "n")
    backend = OpenAICompatBackend(provider=provider, model="m", system_prompt="s", tools=[], permission_cb=None)
    definition = '{"name": "srv__big", "parameters": {' + '"field": {"type": "string"}, ' * 1500 + '"last_field": {}}}'
    assert openai_compat._TOOL_RESULT_CAP < len(definition) < openai_compat._LOOKUP_RESULT_CAP
    kept = await backend._lead_observation(definition, "c1", name="tool_schema")
    assert kept == definition and kept.endswith('"last_field": {}}}')
    clipped = await backend._lead_observation(definition, "c2", name="read_file")
    assert clipped != definition                                   # any other result keeps the ordinary cap


# --- DREAM-552 (second review): the tool that RAN decides how its result is cut, not the name the model wrote ----

def test_an_alias_and_the_wrapper_resolve_to_the_tool_that_ran():
    provider = SimpleNamespace(key="machx", label="MachX", base_url="http://x/v1", multimodal=False,
                               api_key=lambda: "n")
    backend = OpenAICompatBackend(provider=provider, model="m", system_prompt="s", tools=[], permission_cb=None)
    assert backend._effective_name("bash", {"command": "ls"}) == "run_bash"
    assert backend._effective_name("run_bash", {"command": "ls"}) == "run_bash"
    assert backend._effective_name("read_file", {"path": "a"}) == "read_file"
    assert backend._effective_name("tool_call", {"name": "run_bash", "arguments": {"command": "ls"}}) == "run_bash"
    assert backend._effective_name("tool_call", None) == "tool_call"


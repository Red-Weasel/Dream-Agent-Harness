"""B133: literal punctuation must not erase write operands or invent shell commands."""

from types import SimpleNamespace

import pytest

from dream.core import policy
from dream.core.execution import ExecutionScope, SandboxCapability


@pytest.mark.parametrize("operand", ["';'", r"\;", "'&'", r"\&", "'|'", '"||"', "';'\"&\"", "''\\;"])
@pytest.mark.parametrize("prefix", ["uniq input", "git branch"])
def test_literal_operator_write_operands_are_not_dropped(prefix, operand):
    assert not policy.shell_read_only(f"{prefix} {operand}")


@pytest.mark.parametrize("operand", ["'>'", r"\>", "';'", r"\;", "'&'", "'|'", "'('", "')'", "'\n'", "''"])
def test_literal_operator_search_patterns_stay_reads(operand):
    assert policy.shell_read_only(f"grep {operand} input")


@pytest.mark.parametrize("mode,expected", [("ask", "ask"), ("accept-edits", "ask"), ("plan", "deny"), ("auto", "allow")])
@pytest.mark.parametrize("command", ["uniq input ';'", r"uniq input \;", "git branch '&'", "uniq input ';' && cat input"])
def test_write_policy_keeps_mode_and_containment_boundaries(tmp_path, mode, expected, command):
    scope = ExecutionScope(tmp_path)
    capability = SandboxCapability(True, "fixture", scope, "/fixture/bwrap")
    for contained in (False, True):
        decision, _ = policy.decide(
            "run_bash", {"command": command}, mode, tmp_path,
            execution_scope=scope,
            execution_capability=capability if contained else None,
        )
        assert decision == expected


@pytest.mark.parametrize("command", ["grep '>' input > out", "grep ';' input; rm out", r"grep \; input && uniq input '&'", "uniq input ''", "grep 'unterminated", "grep trailing\\"])
def test_real_operators_and_malformed_input_never_become_reads(command):
    assert not policy.shell_read_only(command)


def test_effect_checks_keep_literal_arguments_and_real_command_boundaries(tmp_path):
    assert policy._shell_parts("grep ';' input; uniq input '\n'") == [
        ["grep", ";", "input"], ["uniq", "input", "\n"],
    ]
    assert not policy._shell_effect("echo ';' rm important.py", tmp_path)[0]
    assert policy._shell_effect("echo ';'; rm important.py", tmp_path)[0] == "deletes files"
    assert not policy._sandbox_auto_reason("echo ';' rm important.py", tmp_path)
    assert policy._sandbox_auto_reason("echo ';'; rm important.py", tmp_path)


@pytest.mark.parametrize("command,words", [
    (r"grep 'a;b'\&\"x\" f", [["grep", 'a;b&"x"', "f"]]),
    (r'''grep "\;" f''', [["grep", r"\;", "f"]]),
    (r'''grep "a\\b\"c" f''', [["grep", 'a\\b"c', "f"]]),
    ("uniq in \\\n';'", [["uniq", "in", ";"]]),
    ("u\\\nniq in ';'", [["uniq", "in", ";"]]),
    ("grep \"a\\\nb\" f", [["grep", "ab", "f"]]),
    ("grep 'a\\\nb' f", [["grep", "a\\\nb", "f"]]),
    ("grep ';' f|wc -l", [["grep", ";", "f"], ["wc", "-l"]]),
    ("grep ';' f\ncat f", [["grep", ";", "f"], ["cat", "f"]]),
    ("echo a#b; rm out", [["echo", "a#b"], ["rm", "out"]]),
])
def test_quote_escape_concatenation_and_line_boundaries(command, words):
    assert policy._shell_parts(command) == words


def test_contained_literal_pattern_read_still_runs_without_approval(tmp_path):
    scope = ExecutionScope(tmp_path)
    capability = SandboxCapability(True, "fixture", scope, "/fixture/bwrap")
    for mode in ("ask", "accept-edits"):
        assert policy.decide(
            "run_bash", {"command": "grep '>' input | wc -l"}, mode, tmp_path,
            execution_scope=scope, execution_capability=capability,
        ) == ("allow", "read-only command inside workspace containment")


def test_nested_shell_and_command_wrappers_keep_literal_operands(tmp_path):
    for command in ("timeout 5 echo ';' rm important.py", '''sh -c "echo ';' rm important.py"'''):
        assert not policy._shell_effect(command, tmp_path)[0]
        assert not policy._sandbox_auto_reason(command, tmp_path)
    for command in ("timeout 5 rm important.py", '''sh -c "echo ';'; rm important.py"'''):
        assert policy._shell_effect(command, tmp_path)[0]
        assert policy._sandbox_auto_reason(command, tmp_path)


def test_cleanup_checks_share_lexer_without_erasing_real_operators(tmp_path):
    frames = tmp_path / "frames"
    frames.mkdir()
    (frames / "one.png").write_bytes(b"fixture")
    assert policy._bounded_output_cleanup("echo '&'; rm frames/*.png", tmp_path)
    assert not policy._bounded_output_cleanup("echo ready & rm frames/*.png", tmp_path)
    assert not policy._bounded_output_cleanup("echo ready || rm frames/*.png", tmp_path)
    assert not policy._bounded_output_cleanup("echo a#b; rm important.py; rm frames/*.png", tmp_path)


def test_bot_deny_list_still_inspects_decoded_string_tokens(tmp_path):
    from dream.bots.policy import mentions_denied

    work = tmp_path / "work"
    work.mkdir()
    bot = SimpleNamespace(deny=[tmp_path / "private"], work=lambda: work)
    assert mentions_denied(bot, "cat '../private/;' ") == "../private/;"
    assert mentions_denied(bot, r"cat ../private/\;") == "../private/;"
    assert mentions_denied(bot, "grep ';' .env") == ".env"
    assert mentions_denied(bot, "grep ';' input") is None


HIDDEN_SHELL_EFFECTS = [
    'echo # "\nrm out\n"',
    "echo # '\nuniq input output\n'",
    'echo;# "\nrm out\n"',
    'echo # \\\nrm out',
    'echo "$\\\n(touch out)"',
    'echo "$\\\n\\\n(touch out)"',
    'echo $\\\n(touch out)',
    'cat <\\\n(touch out)',
    'echo ">" # "\ncat .env # "',
]


@pytest.mark.parametrize("command", HIDDEN_SHELL_EFFECTS)
def test_comments_and_continuations_cannot_hide_effects(tmp_path, command):
    assert not policy.shell_read_only(command)
    scope = ExecutionScope(tmp_path)
    capability = SandboxCapability(True, "fixture", scope, "/fixture/bwrap")
    for mode, expected in (("ask", "ask"), ("accept-edits", "ask"), ("plan", "deny"), ("auto", "allow")):
        assert policy.decide(
            "run_bash", {"command": command}, mode, tmp_path,
            execution_scope=scope, execution_capability=capability,
        )[0] == expected


@pytest.mark.parametrize("command", ['echo "$\\\n(touch out)"', 'cat <\\\n(touch out)'])
def test_continued_substitution_is_unconfined(tmp_path, command):
    assert policy._shell_unconfined(command, tmp_path)


@pytest.mark.parametrize("command", ["echo '# literal'", r"echo \#literal", "echo a#b", "echo ''#literal"])
def test_quoted_escaped_and_midword_hash_remain_literal(command):
    assert policy.shell_read_only(command)


@pytest.mark.parametrize("command", [
    'env --split-string="touch output.txt" cat',
    'env --split-string "touch output.txt" cat',
    'env -S "touch output.txt" cat',
    'env -S"touch output.txt" cat',
    'env -iS"touch output.txt" cat',
    'env --chdir=/tmp --split-string="touch output.txt" cat',
    'env -- -i cat', 'env FOO=one -i cat',
    'uniq *.txt', 'uniq ?.txt', 'uniq [ab].txt', 'uniq {a,b}.txt',
    'uniq ${FILES}', 'uniq $FILES', 'uniq "$FILES"',
    'env FLAGS=$FLAGS cat',
])
def test_expansions_and_env_split_string_cannot_be_reads(tmp_path, command):
    assert not policy.shell_read_only(command)
    scope = ExecutionScope(tmp_path)
    capability = SandboxCapability(True, "fixture", scope, "/fixture/bwrap")
    for mode in ("ask", "accept-edits"):
        assert policy.decide(
            "run_bash", {"command": command}, mode, tmp_path,
            execution_scope=scope, execution_capability=capability,
        )[0] == "ask"


@pytest.mark.parametrize("command", [
    "uniq '*.txt'", r"uniq \*.txt", "uniq '[ab].txt'", "uniq '{a,b}.txt'",
    "uniq '$FILES'", r"uniq \$FILES", 'uniq "*.txt"', 'env -i FOO=one cat input',
    'env -i -- FOO=one cat input',
])
def test_literal_expansion_characters_remain_reads(command):
    assert policy.shell_read_only(command)


@pytest.mark.parametrize("command", [
    'echo # "\ncat .env # "',
    'echo ">" # "\ncat .env # "',
    'echo # "\ncat .en\\\nv # "',
    'echo # "\ncat ".env" # "',
])
def test_bot_comment_quotes_cannot_hide_deny_list_paths(tmp_path, command):
    from dream.bots.policy import mentions_denied

    bot = SimpleNamespace(deny=[], work=lambda: tmp_path)
    assert mentions_denied(bot, command) == ".env"


@pytest.mark.parametrize("command,denied", [
    ("cat harmless\r# .env", ".env"),
    ("cat harmless\r# ../.env", "../.env"),
    ("cat harmless\r# .en\\\nv", ".env"),
])
def test_carriage_return_is_not_a_comment_word_boundary(tmp_path, command, denied):
    from dream.bots.policy import mentions_denied

    bot = SimpleNamespace(deny=[], work=lambda: tmp_path)
    assert mentions_denied(bot, command) == denied
    assert policy._shell_parts(command)[0][1] == "harmless\r#"


def test_carriage_return_cannot_change_shell_command_identity():
    assert not policy.shell_read_only("cat\r input")
    assert policy._shell_parts("cat\r input") == [["cat\r", "input"]]


@pytest.mark.parametrize("prefix", ["command", "nice", "time", "env -i", "env --"])
@pytest.mark.parametrize("nested", ['env -S"touch out" cat', 'env --split-string="touch out" cat', "env -i cat input"])
def test_nested_env_cannot_bypass_wrapper_validation(tmp_path, prefix, nested):
    # Unsupported nesting requires review even for a benign nested environment;
    # env must never fall through the unconditional read-verb list.
    command = f"{prefix} {nested}"
    assert not policy.shell_read_only(command)
    scope = ExecutionScope(tmp_path)
    capability = SandboxCapability(True, "fixture", scope, "/fixture/bwrap")
    for mode in ("ask", "accept-edits"):
        assert policy.decide(
            "run_bash", {"command": command}, mode, tmp_path,
            execution_scope=scope, execution_capability=capability,
        )[0] == "ask"


@pytest.mark.parametrize("command", ["command cat input", "nice cat input", "time cat input", "env -i cat input", "env -- cat input"])
def test_supported_single_wrapper_reads_are_preserved(command):
    assert policy.shell_read_only(command)

"""DREAM-623: a filename pattern among a plain reader's operands is still a read; everywhere else it asks.

Fix #41 lets a contained read run without asking in Ask and Accept-edits. B133 made every word with an unquoted
`$ * ? [ {` "not a read", rightly for `uniq *.txt` (a second match is uniq's OUTPUT) and for `$VAR`; it also made
`wc -l src/*.js` ask. The two rules now hold together.
"""
import pytest

from dream.core import policy
from dream.core.execution import ExecutionScope, SandboxCapability

READS = ["wc -l falcon9/*.js && ls -la diag/ | head -30", "cat src/*.py | head -50", "ls *.md", "grep -n TODO src/*.js",
         "head -5 notes/chapter-?.md", "stat build/[ab].out", "du -sh data/*", "md5sum dist/*", "echo *.txt",
         "env LC_ALL=C grep -c x src/*", "nice -- cat src/*.py", "nice -n5 wc -l src/*", "env -i LC_ALL=C ls *.md"]
NOT_READS = ["uniq *.txt", "sort *", "sort -o out *", "sed -n 1p *.js", "find * -name x", "awk '{print}' *.csv", "jq . *.json",
             "less *.md", "tree src/*", "file *", "rg x src/*", "cat $FILES", 'cat "$HOME"/*', "cat ${DIR}/*.js", "cat {a,b}.txt",
             "cat src/{a,b}/*.js", "* src", "./* a b", "s?rt -o out in", "cat src/* > out", "cat src/* && rm out",
             "git log -- src/*",
             # DREAM-629 (Codex): the word after a wrapper's `--` is the command, and nothing the shell expands may
             # stand in front of the command.
             "nice -- -tools/run cat notes.txt", "nice -- -*/run cat notes.txt", "timeout -- -x/run cat a",
             "nice -* cat notes.txt", "timeout --signal=* cat a", "env X=* cat a", "env * cat a", "env -i X=?? ls",
             "command * a", "time ./* a"]


@pytest.mark.parametrize("command", READS)
def test_a_pattern_among_a_plain_readers_operands_is_a_read(command):
    assert policy.shell_read_only(command) is True


@pytest.mark.parametrize("command", NOT_READS)
def test_a_pattern_anywhere_else_is_not_a_read(command):
    assert policy.shell_read_only(command) is False


@pytest.mark.parametrize("mode,read,other", [("ask", "allow", "ask"), ("accept-edits", "allow", "ask"),
                                             ("plan", "deny", "deny")])
def test_the_decision_follows_in_each_mode_and_only_when_contained(tmp_path, mode, read, other):
    scope = ExecutionScope(tmp_path)
    capability = SandboxCapability(True, "fixture", scope, "/fixture/bwrap")

    def decide(command, contained=True):
        return policy.decide("run_bash", {"command": command}, mode, tmp_path, execution_scope=scope,
                             execution_capability=capability if contained else None)[0]

    assert decide("wc -l src/*.js") == read
    assert decide("uniq *.txt") == other
    assert decide("wc -l src/*.js", contained=False) == other        # the rule is never evidence of containment

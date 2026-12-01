"""The board tools reach every DeepSleep terminal (the owner, 2026-10-11).

Root cause of "@everyone post to the message board" going wrong: every shipped skill preset dropped ram_read and
ram_post, while Dream's instructions to a DeepSleep terminal tell it to post there. Each terminal tried, met "No such
tool available" and went looking for another way. Skill presets are gone (DREAM-818): a DeepSleep terminal has its
link tools and the board, and a session outside DeepSleep has the board without the link tools."""
from dream.tools import registry

BOARD = {'ram_read', 'ram_post'}
LINKS = {'session_list', 'session_send', 'session_inbox'}


def test_a_deepsleep_terminal_has_the_board_and_link_tools(monkeypatch):
    monkeypatch.setenv('DREAM_DEEPSLEEP_NODE_ID', 'node1')
    monkeypatch.setenv('DREAM_DEEPSLEEP_BRIDGE_URL', 'http://127.0.0.1:9999/api/deepsleep/bridge')
    monkeypatch.setenv('DREAM_DEEPSLEEP_BRIDGE_TOKEN', 'secret-token-123456789')
    assert BOARD | LINKS <= set(registry.build()['names'])


def test_outside_deepsleep_there_are_no_link_tools(monkeypatch):
    for key in ('DREAM_DEEPSLEEP_NODE_ID', 'DREAM_DEEPSLEEP_BRIDGE_URL', 'DREAM_DEEPSLEEP_BRIDGE_TOKEN'):
        monkeypatch.delenv(key, raising=False)
    built = set(registry.build()['names'])
    assert BOARD <= built and not LINKS & built

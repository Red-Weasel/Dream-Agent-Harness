"""`dream --serve`: Dream for a browser, started without a terminal (DREAM-798).

Owner, 2026-11-28: make sure it works when someone sends an agent to set Dream up. An agent, a service or
`nohup` starts a program from a shell with no terminal. Started that way, `dream --gui` printed its address,
read end-of-input at its prompt and closed at once, and the browser page went with it.

What must hold: with `--serve` the terminal is never read; a message from the page is the next prompt; a
request to stop (Ctrl-C with nothing running, or kill) ends the session the way Ctrl-D does; the address is
printed on a line of its own; and without `--serve` nothing about the terminal session changes.
The whole path (no terminal, a real browser, a real model answering a message typed in the page, a clean stop)
was run by hand on 2026-11-28 and is in the project record; a model is not started here."""
import asyncio
import signal
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from dream import config
from dream.__main__ import main


@pytest.fixture
def app_factory(tmp_path, monkeypatch):
    from dream.tui import app as app_mod

    monkeypatch.setattr(config, "ensure_dirs", lambda: None)
    monkeypatch.setattr(config, "VAR_DIR", tmp_path)
    monkeypatch.setattr(app_mod.checkpoints, "default_store", Mock(return_value=None))
    monkeypatch.setattr(app_mod, "PromptSession", MagicMock())
    monkeypatch.setattr(app_mod, "Renderer", Mock())
    return lambda **kw: app_mod.App(workspace=tmp_path, **kw)


def serving(app_factory):
    app = app_factory(gui=True)
    app.serve = True
    app.studio = SimpleNamespace(client_count=1)
    app._serve_stop, app._serve_loop = asyncio.Event(), asyncio.get_running_loop()
    app.session.prompt_async = AsyncMock(side_effect=AssertionError("the terminal must not be read"))
    return app


@pytest.mark.asyncio
async def test_a_message_from_the_page_is_the_next_prompt_and_the_terminal_is_never_read(app_factory):
    app = serving(app_factory)
    app._gui_prompts.put_nowait("hello from the browser")
    assert await app._typed_or_gui({}) == "hello from the browser"
    app.session.prompt_async.assert_not_called()


@pytest.mark.asyncio
async def test_a_request_to_stop_ends_the_session_the_way_ctrl_d_does(app_factory):
    app = serving(app_factory)
    waiting = asyncio.ensure_future(app._typed_or_gui({}))
    await asyncio.sleep(0.05)
    assert not waiting.done(), "with no message and no stop request, Dream stays up"
    app._on_sigint(signal.SIGINT, None)         # Ctrl-C, or kill -INT, with nothing running
    with pytest.raises(EOFError):
        await asyncio.wait_for(waiting, 2)
    app.session.prompt_async.assert_not_called()


@pytest.mark.asyncio
async def test_without_serve_the_terminal_session_is_as_it_was(app_factory):
    app = app_factory(gui=True)
    app.studio = SimpleNamespace(client_count=0)
    app.session.prompt_async = AsyncMock(return_value="typed in the terminal")
    typed = await app._typed_or_gui({})
    assert str(typed) == "typed in the terminal" and type(typed).__name__ == "_Typed"
    app._on_sigint(signal.SIGINT, None)         # Ctrl-C at an idle prompt still ends nothing
    assert getattr(app, "_serve_stop", None) is None


@pytest.mark.asyncio
async def test_the_address_is_printed_on_a_line_of_its_own(app_factory, monkeypatch, capsys):
    from dream.gui import server
    from dream.tools import context

    app = app_factory(gui=True)
    app.serve = True
    app.engine = SimpleNamespace(session_id="s", model="scripted", effort=None)
    url = "http://127.0.0.1:1234/#token=secret"
    monkeypatch.setattr(server, "StudioServer", Mock(return_value=SimpleNamespace(
        start=AsyncMock(return_value=url), stop=AsyncMock(), url=url)))
    monkeypatch.setattr(context, "_STUDIO", None)
    await app._start_studio()
    assert not any(url in str(call) for call in app.renderer.system.call_args_list), "once, not twice"
    assert app._announce_serving() is True
    lines = capsys.readouterr().out.splitlines()
    assert lines.count(url) == 1, "unwrapped and once, for whoever started Dream to pass on"
    assert any("Stop Dream with Ctrl-C or kill" in line for line in lines)


@pytest.mark.asyncio
async def test_a_port_that_is_taken_is_said_and_dream_does_not_close_as_if_all_were_well(app_factory, monkeypatch, capsys):
    """Found by an agent's trial setup: with its port in use, `--serve` printed an error among the rest, read
    end-of-input and closed with exit 0."""
    from dream.gui import server
    from dream.tools import context

    import socket

    app = app_factory(gui=True)
    app.serve = True
    app.engine = SimpleNamespace(session_id="s", model="scripted", effort=None)
    monkeypatch.setattr(server, "StudioServer", Mock(return_value=SimpleNamespace(
        start=AsyncMock(side_effect=RuntimeError("Studio server exited during startup (3)")), stop=AsyncMock())))
    monkeypatch.setattr(context, "_STUDIO", None)
    with socket.socket() as holder:                     # another program has the port Dream was told to use
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        monkeypatch.setattr(config, "GUI_PORT", holder.getsockname()[1])
        await app._start_studio()
        app.start, app._shutdown = AsyncMock(), AsyncMock()
        with pytest.raises(SystemExit) as stopped:
            await app.run()
    assert stopped.value.code == 1
    said = capsys.readouterr().out
    assert f"port {config.GUI_PORT} is already in use on this machine" in said and "DREAM_GUI_PORT" in said
    monkeypatch.setattr(config, "GUI_PORT", 0)          # some other reason: said as it is, with no guess
    assert app._announce_serving() is False
    assert "(RuntimeError: Studio server exited during startup (3)). Dream is closing." in capsys.readouterr().out


def test_serve_turns_the_browser_page_on_and_tells_the_app(monkeypatch):
    from dream.tui import app as app_mod

    made = {}

    class App:
        def __init__(self, **kw):
            made.update(kw)
            made["app"] = self

        async def run(self):
            made["serve"] = self.serve

    monkeypatch.setattr(app_mod, "App", App)
    monkeypatch.setattr(config, "GUI", False)
    monkeypatch.setattr(sys, "argv", ["dream", "--serve"])
    main()
    assert made["gui"] is True and made["serve"] is True
    made.clear()
    monkeypatch.setattr(sys, "argv", ["dream", "--gui"])
    main()
    assert made["gui"] is True and made["serve"] is False

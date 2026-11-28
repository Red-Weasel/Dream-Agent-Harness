"""A bare stand-in for the terminal app, for tests that call one App method on it (DREAM-622).

Every Studio control passes the app's own admission check first (App._factory_scoped_payload: a control sent for
another repository or session is refused). A stand-in gets the real check, so it cannot fall behind it."""
from types import SimpleNamespace

from dream.tui.app import App


def app_standin(**fields):
    app = SimpleNamespace(**fields)
    app._factory_scoped_payload = lambda payload: App._factory_scoped_payload(app, payload)
    return app

"""What a hand-built Deep Sleep test page needs for its model pickers (DREAM-620).

The page's script (deepsleep.js) builds every model picker through model-catalog.js and reads the lists from
/api/model-catalog. A test that loads the page's scripts by hand loads CATALOG_JS before deepsleep.js, as the real
page does, and answers that route from its own fixture's providers with `model_catalog(api)`."""
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import dream

CATALOG_JS = Path(dream.__file__).parent / "gui" / "static" / "model-catalog.js"


def model_catalog(api):
    """A route handler: the fixture's own providers as a ready catalog, for the provider and connection asked."""
    async def catalog(route):
        query = parse_qs(urlparse(route.request.url).query, keep_blank_values=True)
        payload = (route.request.post_data_json if route.request.method == "POST"
                   else {key: value[0] for key, value in query.items()})
        row = next((p for p in api.state.get("providers", []) if p["key"] == payload["provider"]), {})
        await route.fulfill(json={"ok": True, "result": {
            "provider": payload["provider"], "transport": payload["transport"], "state": "ready",
            "models": [{"id": m, "label": m, "efforts": [], "catalog_source": "fixture_provider",
                        "availability_checked": True} for m in row.get("models", [])]}})
    return catalog

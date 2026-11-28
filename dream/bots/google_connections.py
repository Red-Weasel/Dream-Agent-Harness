"""Google connection catalog and setup guidance, without account side effects.

These helpers prepare metadata/configuration only. The existing apps service owns
publication, credential storage, verification and per-bot enablement. A valid URL
does not establish server identity, advertised tools or access to a Google account.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from ..mcp_client import parse_config_document

GOOGLE_SETUP_URL = "https://developers.google.com/workspace/guides/configure-mcp-servers"
COMMUNITY_SETUP_URL = "https://github.com/taylorwilsdon/google_workspace_mcp"

_SERVICES = {
    "gmail": ("Gmail", "Search and read email; review draft capabilities after connecting.",
              "https://gmailmcp.googleapis.com/mcp/v1", "Gmail API and Gmail MCP API"),
    "google-calendar": ("Google Calendar", "Read events and check availability.",
                        "https://calendarmcp.googleapis.com/mcp/v1",
                        "Google Calendar API and Google Calendar MCP API"),
}

_OFFICIAL_AUTH_GAP = (
    "Direct Google sign-in is not available in Dream yet. Google's documented MCP "
    "setup needs Developer Preview access and a web OAuth client secret with offline "
    "refresh. Dream's current MCP sign-in supports public clients. Use a separately "
    "configured MCP provider, or finish Dream's Google OAuth integration first."
)


def _service(service):
    if not isinstance(service, str) or service not in _SERVICES:
        raise ValueError("Choose Gmail or Google Calendar.")
    return _SERVICES[service]


def catalog():
    """Return fresh public discovery cards; never infer an account's connection state."""
    return [
        {"id": key, "name": row[0], "description": row[1],
         "setup_state": "setup-required", "direct_signin_available": False,
         "action_label": "Set up connection"}
        for key, row in _SERVICES.items()
    ]


def setup_guide(service):
    name, description, endpoint, apis = _service(service)
    return {
        "id": service, "name": name, "description": description,
        "direct_signin_available": False,
        "official_endpoint": endpoint,
        "message": _OFFICIAL_AUTH_GAP,
        "requirements": [
            "Google Workspace Developer Preview membership and a Google Cloud project.",
            f"Enable {apis} in that project.",
            "Configure Google's consent screen and a web OAuth client for an AI-powered agent.",
            "Dream needs client-secret exchange and offline refresh support before direct sign-in.",
        ],
        "documentation_url": GOOGLE_SETUP_URL,
        "alternative": {
            "name": "Existing MCP provider",
            "message": "Use the MCP endpoint supplied by a provider you have configured. "
                       "A website address such as gmail.com is not an MCP endpoint. "
                       "Saving an endpoint does not verify its tools or authorize an account.",
            "community_project_url": COMMUNITY_SETUP_URL,
            "community_note": "Workspace MCP is a community bridge using ordinary Google APIs, "
                              "with its own Google credentials and token storage. It requires "
                              "a separate installation; opening this guide does not install it "
                              "or connect a Google account.",
        },
        "next_steps": [
            "Save the provider's MCP endpoint using Custom MCP.",
            "Use its required authentication, then verify the connection.",
            "Review available tools, enable the connection, and allow it for selected bots.",
        ],
    }


def reject_google_website(target):
    """Give a useful error for the mail/calendar websites, including bare domains."""
    if not isinstance(target, str):
        return
    try:
        value = target.strip()
        host = (urlsplit(value if '://' in value else 'https://' + value).hostname or '').lower().rstrip('.')
    except ValueError:
        return  # The ordinary configuration parser owns malformed URL errors.
    if host in {'gmail.com', 'www.gmail.com', 'mail.google.com', 'calendar.google.com',
                'www.google.com', 'google.com', 'accounts.google.com'}:
        raise ValueError("That is a Google website, not an MCP endpoint. Open the Gmail or Google Calendar setup guide, or use your provider's MCP URL.")


def prepare_custom_connection(service, endpoint):
    """Validate a provider URL for apps.add_connection; perform no I/O or sign-in.

    Deliberately excludes credentials, auth guesses and runtime status. The caller
    must use the existing owner-authorized apps mutation and verification path.
    """
    _service(service)
    if not isinstance(endpoint, str) or not endpoint.strip() or len(endpoint) > 4096:
        raise ValueError("Enter the MCP endpoint supplied by your connection provider.")
    endpoint = endpoint.strip()
    reject_google_website(endpoint)
    try:
        url = urlsplit(endpoint)
        host = (url.hostname or "").lower().rstrip(".")
    except ValueError:
        raise ValueError("Enter a valid MCP endpoint URL.") from None
    if host in {"gmailmcp.googleapis.com", "calendarmcp.googleapis.com"}:
        raise ValueError(_OFFICIAL_AUTH_GAP)
    if url.query or url.fragment:
        raise ValueError("Use an MCP URL without query credentials or fragments; enter authentication separately.")
    spec = {"name": service, "transport": "http", "url": endpoint}
    rows, warnings = parse_config_document({"servers": [spec]})
    if warnings or len(rows) != 1:
        raise ValueError("Use an HTTPS MCP endpoint, or HTTP on loopback, without embedded credentials.")
    return spec

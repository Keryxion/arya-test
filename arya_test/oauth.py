"""Validate dashboard links and the Arya Web callback."""
from yarl import URL


def dashboard_base(link: URL, origin: URL, *, web: bool = False) -> URL:
    """Accept the dashboard prefix from Hermes only on the configured HTTPS origin."""
    # Browsers omit explicit default ports, while yarl URL equality preserves them.
    if link.is_default_port():
        link = link.with_port(None)
    if origin.is_default_port():
        origin = origin.with_port(None)
    if (link.scheme != "https" or not link.host or link.user is not None
            or link.origin() != origin or link.raw_name != "link" or link.fragment):
        raise ValueError("Expected a dashboard /link URL on the configured HTTPS origin")
    if web:
        if len(link.query) != 1 or not link.query.get("login"):
            raise ValueError("Expected a single dashboard login handle")
    elif link.query:
        raise ValueError("Unexpected query in device verification URI")
    return link.parent


def callback_code(location: str, redirect: URL, state: str, issuer: str) -> str:
    url = URL(location)
    if (url.with_query(None) != redirect or url.query.getall("state", []) != [state]
            or url.query.getall("iss", []) != [issuer] or "error" in url.query
            or len(url.query.getall("code", [])) != 1 or not url.query["code"]):
        raise ValueError("Invalid OAuth callback destination, state, issuer or code")
    return url.query["code"]

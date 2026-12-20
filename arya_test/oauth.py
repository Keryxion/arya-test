"""Callback checks performed before the Arya Web token exchange."""
from yarl import URL


def callback_code(location: str, redirect: URL, state: str, issuer: str) -> str:
    url = URL(location)
    if (url.with_query(None) != redirect or url.query.getall("state", []) != [state]
            or url.query.getall("iss", []) != [issuer] or "error" in url.query
            or len(url.query.getall("code", [])) != 1 or not url.query["code"]):
        raise ValueError("Invalid OAuth callback destination, state, issuer or code")
    return url.query["code"]

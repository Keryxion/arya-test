import pytest
from yarl import URL

from arya_test.oauth import callback_code, dashboard_base

REDIRECT = URL("https://client.example/return")
ISSUER = "https://gateway.example"
CALLBACK = f"{REDIRECT}?code=example&state=request&iss={ISSUER}"


def test_callback_code():
    assert callback_code(CALLBACK, REDIRECT, "request", ISSUER) == "example"


@pytest.mark.parametrize("location", [
    CALLBACK.replace("client.example", "other.example"),
    CALLBACK.replace("/return", "/elsewhere"),
    CALLBACK.replace("request", "other"),
    CALLBACK.replace("gateway.example", "other.example"),
    CALLBACK.replace("example&state", "&state"),
    CALLBACK + "&error=access_denied",
    CALLBACK + "&code=another",
    CALLBACK + "&state=request",
    CALLBACK + f"&iss={ISSUER}",
    CALLBACK + "#fragment",
])
def test_reject_invalid_callback(location):
    with pytest.raises(ValueError, match="Invalid OAuth callback"):
        callback_code(location, REDIRECT, "request", ISSUER)


@pytest.mark.parametrize("prefix", ["", "/ui", "/nested/hermes"])
def test_discover_dashboard(prefix):
    base = URL(ISSUER + prefix)
    link = base / "link"
    assert dashboard_base(link, URL(ISSUER)) == base
    assert dashboard_base(link.with_query(login="handle"), URL(ISSUER), web=True) == base


@pytest.mark.parametrize("location", [
    "http://gateway.example/ui/link",
    "https://other.example/ui/link",
    "https://gateway.example:8443/ui/link",
    "https://user@gateway.example/ui/link",
    "/ui/link",
    ISSUER + "/ui/login",
    ISSUER + "/ui/link#fragment",
])
def test_reject_untrusted_dashboard(location):
    with pytest.raises(ValueError):
        dashboard_base(URL(location), URL(ISSUER))
    with pytest.raises(ValueError):
        dashboard_base(URL(location).with_query(login="handle"), URL(ISSUER), web=True)


@pytest.mark.parametrize("query", ["", "?login=", "?login=a&login=b", "?other=a"])
def test_require_web_login_handle(query):
    with pytest.raises(ValueError):
        dashboard_base(URL(ISSUER + "/link" + query), URL(ISSUER), web=True)


def test_reject_device_link_query():
    with pytest.raises(ValueError):
        dashboard_base(URL(ISSUER + "/link?login=handle"), URL(ISSUER))


@pytest.mark.parametrize("link_port,server_port,expected", [
    (":443", "", ""), ("", ":443", ""), (":8443", ":8443", ":8443"),
])
def test_dashboard_effective_port(link_port, server_port, expected):
    link = URL(ISSUER + link_port + "/ui/link")
    origin = URL(ISSUER + server_port)
    base = URL(ISSUER + expected + "/ui")
    assert dashboard_base(link, origin) == base
    assert dashboard_base(link.with_query(login="handle"), origin, web=True) == base

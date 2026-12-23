import pytest
from yarl import URL

from arya_test.oauth import callback_code, dashboard_base

DEVICE_PAGE = "dashboard-plugins/hermes-converse/dist/device.html"
WEB_PAGE = "dashboard-plugins/hermes-converse/dist/login.html"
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
    link = base / DEVICE_PAGE
    assert dashboard_base(link, URL(ISSUER)) == base
    assert dashboard_base((base / WEB_PAGE).with_query(login="handle"), URL(ISSUER), web=True) == base


@pytest.mark.parametrize("location", [
    "http://gateway.example/ui/" + DEVICE_PAGE,
    "https://other.example/ui/" + DEVICE_PAGE,
    "https://gateway.example:8443/ui/" + DEVICE_PAGE,
    "https://user@gateway.example/ui/" + DEVICE_PAGE,
    "/" + DEVICE_PAGE,
    ISSUER + "/ui/link",
    ISSUER + "/ui/" + DEVICE_PAGE + "#fragment",
])
def test_reject_untrusted_dashboard(location):
    with pytest.raises(ValueError):
        dashboard_base(URL(location), URL(ISSUER))
    with pytest.raises(ValueError):
        dashboard_base(URL(location.replace(DEVICE_PAGE, WEB_PAGE)).with_query(login="handle"), URL(ISSUER), web=True)


@pytest.mark.parametrize("query", ["", "?login=", "?login=a&login=b", "?other=a"])
def test_require_web_login_handle(query):
    with pytest.raises(ValueError):
        dashboard_base(URL(ISSUER + "/" + WEB_PAGE + query), URL(ISSUER), web=True)


def test_reject_device_link_query():
    with pytest.raises(ValueError):
        dashboard_base(URL(ISSUER + "/" + DEVICE_PAGE + "?login=handle"), URL(ISSUER))


@pytest.mark.parametrize("link_port,server_port,expected", [
    (":443", "", ""), ("", ":443", ""), (":8443", ":8443", ":8443"),
])
def test_dashboard_effective_port(link_port, server_port, expected):
    link = URL(ISSUER + link_port + "/ui/" + DEVICE_PAGE)
    origin = URL(ISSUER + server_port)
    base = URL(ISSUER + expected + "/ui")
    assert dashboard_base(link, origin) == base
    web = URL(ISSUER + link_port + "/ui/" + WEB_PAGE)
    assert dashboard_base(web.with_query(login="handle"), origin, web=True) == base


@pytest.mark.parametrize("path", [
    "https://other.example/ui/" + WEB_PAGE,
    ISSUER + "/ui/link",
    ISSUER + "/ui/dashboard-plugins/other/dist/login.html",
    ISSUER + "/ui/" + WEB_PAGE + "/extra",
])
def test_reject_wrong_web_consent_page(path):
    with pytest.raises(ValueError):
        dashboard_base(URL(path).with_query(login="handle"), URL(ISSUER), web=True)

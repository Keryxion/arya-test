import pytest
from yarl import URL

from arya_test.oauth import callback_code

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

"""Live Arya Web PKCE and device approval through the Hermes dashboard."""
import asyncio
import base64
import hashlib
import os
import re
import secrets
import uuid

import aiohttp
import pytest
from playwright.async_api import Error, async_playwright
from yarl import URL

from arya_test.client import Client
from arya_test.oauth import DEVICE_CONSENT, callback_code, dashboard_base

pytestmark = pytest.mark.live


@pytest.fixture
async def device_authorization(live_config):
    base = URL(live_config[0]).with_scheme("https").origin()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
        response = await http.post(base / "v1/audio/oauth/device_authorization",
                                   data={"client_id": "arya"}, allow_redirects=False)
        assert response.status == 200
        assert response.headers.get("Cache-Control") == "no-store"
        data = await response.json()
    return dashboard_base(URL(data["verification_uri"]), base), data


@pytest.fixture
async def page():
    async with async_playwright() as driver:
        browser = await driver.chromium.launch()
        try:
            tab = await browser.new_page(service_workers="block")
            tab.set_default_timeout(15000)
            yield tab
        finally:
            await browser.close()


async def sign_in(page, dashboard, link):
    username = os.getenv("ARYA_DASHBOARD_USERNAME")
    password = os.getenv("ARYA_DASHBOARD_PASSWORD")
    if not username or not password:
        pytest.fail("Set ARYA_DASHBOARD_USERNAME and ARYA_DASHBOARD_PASSWORD")
    try:
        response = await page.goto(str(link), wait_until="domcontentloaded")
        if response is None or not response.ok:
            pytest.fail(f"Dashboard link returned HTTP {response.status if response else 'unknown'}")
        await page.locator('input[name=password]').wait_for()
        if URL(page.url).with_query(None).with_fragment(None) != dashboard / "login":
            pytest.fail("Unexpected dashboard login destination")
        await page.locator('input[name=username]').fill(username)
        await page.locator('input[name=password]').fill(password)
        await page.get_by_role("button", name="Sign in", exact=True).click()
        await page.wait_for_url(lambda url: URL(url).path != (dashboard / "login").path,
                                wait_until="domcontentloaded")
        if URL(page.url).origin() != dashboard.origin():
            pytest.fail("Dashboard sign-in left the trusted origin")
    except Error:
        raise AssertionError("Dashboard sign-in failed") from None


async def require_device_form(page):
    try:
        await page.locator("#voice-code").wait_for()
    except Error:
        raise AssertionError("Dashboard sign-in completed but the approval page did not show the voice device code form") from None


@pytest.fixture
async def dashboard_home(page, live_config):
    """Discover Penny's Webapp independently of the OAuth endpoints."""
    origin = URL(live_config[0]).with_scheme("https").origin()
    await page.goto(str(origin), wait_until="domcontentloaded")
    webapp = page.get_by_role("link", name=re.compile(r"^Webapp\b", re.I))
    href = await webapp.evaluate("a => a.href")
    return dashboard_base(URL(href) / DEVICE_CONSENT.lstrip("/"), origin)


async def test_dashboard_device_link_page(page, dashboard_home):
    dashboard = dashboard_home
    await sign_in(page, dashboard, dashboard / DEVICE_CONSENT.lstrip("/"))
    await require_device_form(page)


async def test_dashboard_can_check_pending_device_code(device_authorization, page, dashboard_home):
    """Exercise the dashboard RPC independently of the rendered form."""
    _, data = device_authorization
    dashboard = dashboard_home
    await sign_in(page, dashboard, dashboard / DEVICE_CONSENT.lstrip("/"))
    user_code = data["user_code"]

    # Check without approving. The pending code expires without issuing a credential.
    api = dashboard / "api/plugins/hermes-converse/check"
    response = await page.request.post(str(api), headers={"Origin": str(dashboard.origin())},
                                       data={"user_code": user_code}, max_redirects=0)
    if response.status != 200:
        pytest.fail(f"Signed-in dashboard could not check a pending device code (HTTP {response.status})")
    assert (await response.json()).get("status") == "pending"


async def dashboard_session(page, dashboard, admin):
    # Keep signed-in dashboard cookies out of token exchanges and voice requests.
    cookies = await page.context.cookies(str(dashboard / "api/plugins/hermes-converse"))
    admin.cookie_jar.update_cookies({c["name"]: c["value"] for c in cookies}, dashboard)


async def test_live_web_oauth_pkce(live_config, page):
    voice_url, _ = live_config
    base = URL(voice_url).with_scheme("https").origin()
    redirect = URL(os.getenv("ARYA_WEB_REDIRECT_URI", "https://arya.keryxion.dev/"))
    assert redirect.scheme == "https" and redirect.host and not redirect.query and not redirect.fragment
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    client_params = {"client_id": "arya-web", "redirect_uri": str(redirect)}
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()) as http, \
            aiohttp.ClientSession(timeout=timeout, headers={"Origin": str(base)}) as admin:
        response = await http.get(base / "v1/audio/oauth/authorize", allow_redirects=False, params={
            **client_params, "response_type": "code", "state": state,
            "code_challenge_method": "S256", "code_challenge": challenge})
        if response.status != 302:
            pytest.fail(f"Web authorization returned HTTP {response.status}. Check the registered arya-web callback")
        link = URL(response.headers["Location"])
        dashboard = dashboard_base(link, base, web=True)
        api = dashboard / "api/plugins/hermes-converse/credentials"

        # Capture navigation before it can send the code to the hosted app.
        callback = asyncio.get_running_loop().create_future()

        async def intercept(route):
            if not callback.done():
                callback.set_result(route.request.url)
            await route.fulfill(status=200, body="")

        await page.route(lambda url: URL(url).with_query(None) == redirect, intercept)
        await sign_in(page, dashboard, link)
        await dashboard_session(page, dashboard, admin)
        response = await admin.get(api, allow_redirects=False)
        assert response.status == 200
        existing = {row["id"] for row in (await response.json())["credentials"]}
        # The dashboard knows the grant ID before exchange, even if the token response is lost.
        details = await admin.post(api.parent / "login/request", json={"handle": link.query["login"]},
                                   allow_redirects=False)
        assert details.status == 200
        identity = (await details.json()).get("credential_id")
        if not isinstance(identity, str) or not identity.isalnum() or identity in existing:
            pytest.fail("Dashboard must reserve a new credential ID before Web approval")
        try:
            try:
                await page.get_by_role("heading", name="Connect Arya Web?", exact=True).wait_for()
                await page.get_by_text(str(redirect), exact=False).wait_for()
                await page.get_by_role("button", name="Approve", exact=True).click()
                location = await asyncio.wait_for(callback, 15)
            except (Error, TimeoutError):
                raise AssertionError("Dashboard did not show Arya Web consent and return to the callback") from None

            exchange = {**client_params, "grant_type": "authorization_code", "code_verifier": verifier,
                        "code": callback_code(location, redirect, state, str(base))}
            origin = str(redirect.origin())

            async def redeem():
                return await http.post(base / "v1/audio/oauth/token", data=exchange,
                                       headers={"Origin": origin}, allow_redirects=False)

            response = await redeem()
            assert response.status == 200, "PKCE token exchange failed"
            grant = await response.json()
            token = grant["access_token"]
            assert isinstance(token, str) and bool(token)
            assert response.headers.get("Access-Control-Allow-Origin") == origin
            assert set(grant) == {"access_token", "token_type"} and grant["token_type"] == "Bearer"
            response = await redeem()
            assert response.status == 400
            assert (await response.json()).get("error") == "invalid_grant"
            client = Client(voice_url, token, models=True)
            try:
                await client.connect(browser=True)
                assert isinstance(client.ready.get("model_catalog", {}).get("providers"), list)
            finally:
                await client.close()
        finally:
            response = await admin.delete(api / identity, allow_redirects=False)
            assert response.status == 200, "Web credential cleanup failed"


async def test_live_device_credential_voice_and_revocation(live_config, device_authorization, page):
    dashboard, data = device_authorization
    voice_url, _ = live_config
    base = URL(voice_url).with_scheme("https").origin()
    label = "arya-test-oauth-" + uuid.uuid4().hex
    api = dashboard / "api/plugins/hermes-converse"
    headers = {"Origin": str(dashboard.origin())}
    credential_id, redemption_started, revoked = None, False, False
    clients = []
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()) as http, \
            aiohttp.ClientSession(timeout=timeout) as admin:
        async def poll(device_code):
            return await http.post(base / "v1/audio/oauth/token", data={
                "client_id": "arya", "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": device_code}, allow_redirects=False)

        try:
            assert data["expires_in"] == 900 and data["interval"] == 5
            await sign_in(page, dashboard, URL(data["verification_uri"]))
            await require_device_form(page)
            await dashboard_session(page, dashboard, admin)

            await asyncio.sleep(data["interval"])
            response = await poll(data["device_code"])
            assert response.status == 400
            assert (await response.json()).get("error") == "authorization_pending"
            try:
                await page.locator("#voice-code").fill(data["user_code"])
                await page.get_by_role("button", name="Continue", exact=True).click()
                await page.locator("#voice-label").fill(label)
                await page.get_by_role("button", name="Approve", exact=True).click()
                await page.get_by_text("Approved. Return to your voice client.", exact=True).wait_for()
            except Error:
                raise AssertionError("Dashboard device code approval failed") from None
            await asyncio.sleep(data["interval"])
            # Penny may persist a credential even if the token response never arrives.
            redemption_started = True
            response = await poll(data["device_code"])
            assert response.status == 200
            grant = await response.json()
            token_type, fields = grant.get("token_type"), set(grant)
            assert token_type == "Bearer"
            assert fields == {"access_token", "token_type"}
            token = grant["access_token"]
            assert isinstance(token, str) and bool(token)

            response = await admin.get(api / "credentials", headers=headers, allow_redirects=False)
            assert response.status == 200
            credential_id = next(row["id"] for row in (await response.json())["credentials"] if row["label"] == label)
            response = await poll(data["device_code"])
            assert response.status == 400
            assert (await response.json()).get("error") == "invalid_grant"

            # Each uses a different device name: this credential is not bound to a name.
            for browser in (False, True):
                client = Client(voice_url, token, models=True, transcripts=True)
                clients.append(client)
                await client.connect(browser=browser)
                assert isinstance(client.ready.get("model_catalog", {}).get("providers"), list)

            client = clients[0]
            offset = await client.utterance("Arya, what is two plus two? Answer briefly. Do not use tools.")
            await client.finish(offset, user=True)
            text = "".join(event["text"] for event in client.events[offset:]
                           if event["type"] == "transcript" and event.get("role") == "assistant")
            assert "four" in text.lower() or "4" in text, "Live model did not answer the arithmetic question"

            # Probe both APIs as a device. A browser Origin can trigger a CORS
            # rejection before either service checks the voice token.
            voice_headers = {"Authorization": "Bearer " + token}
            response = await http.get(api / "credentials", headers=voice_headers, allow_redirects=False)
            assert response.status == 401
            response = await http.get(base / "v1/capabilities", headers=voice_headers, allow_redirects=False)
            assert response.status == 401

            response = await admin.delete(api / "credentials" / credential_id, headers=headers, allow_redirects=False)
            assert response.status == 200
            revoked = True
            for client in clients:
                await asyncio.wait_for(client.reader, timeout=10)
                assert client.ws.close_code == 4401
                assert client.failure is None
            with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
                await http.ws_connect(voice_url, protocols=["hermes-voice-v1", "hermes-key." + token])
            assert refused.value.status == 401
        finally:
            closed = await asyncio.gather(*(client.close() for client in clients), return_exceptions=True)
            # Even a failed voice assertion must not leave a live test credential behind.
            if redemption_started and not revoked and credential_id is None:
                response = await admin.get(api / "credentials", headers=headers, allow_redirects=False)
                assert response.status == 200, "Could not locate the temporary OAuth credential for cleanup"
                credential_id = next((row["id"] for row in (await response.json())["credentials"]
                                      if row["label"] == label), None)
            if not revoked and credential_id is not None:
                response = await admin.delete(api / "credentials" / credential_id, headers=headers, allow_redirects=False)
                assert response.status == 200, "Test credential cleanup failed"
            assert not any(isinstance(result, BaseException) for result in closed), "Voice client cleanup failed"

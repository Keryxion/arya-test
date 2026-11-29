"""RFC 8628 onboarding and voice credentials (hermes-converse PR #251, client spec §1).

Exercise the browser page's approval API, then use the issued token as an opaque
credential through the independent client. Never log or persist either secret.
"""
import asyncio
import uuid

import aiohttp
import pytest
from yarl import URL

from arya_test.client import Client

pytestmark = pytest.mark.live


async def test_live_device_credential_voice_and_revocation(live_config):
    voice_url, admin_key = live_config
    base = URL(voice_url).with_scheme("https").with_path("")
    label = "arya-test-oauth-" + uuid.uuid4().hex
    headers = {"Authorization": "Bearer " + admin_key, "X-Converse-Device": "1"}
    credential_id, issued, revoked = None, False, False
    clients = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
        async def poll(device_code):
            return await http.post(base / "v1/audio/oauth/token", data={
                "client_id": "arya", "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": device_code})

        try:
            response = await http.post(base / "v1/audio/oauth/device_authorization", data={"client_id": "arya"})
            assert response.status == 200
            data = await response.json()
            expiry, interval, verification = data["expires_in"], data["interval"], data["verification_uri"]
            assert expiry == 900 and interval == 5
            assert verification == str(base / "v1/audio/device")
            assert response.headers.get("Cache-Control") == "no-store"
            page = await http.get(data["verification_uri"])
            assert page.status == 200
            assert "Authorize a voice client" in await page.text()

            await asyncio.sleep(data["interval"])
            response = await poll(data["device_code"])
            assert response.status == 400
            assert (await response.json()).get("error") == "authorization_pending"
            response = await http.post(base / "v1/audio/device", headers=headers, json={
                "user_code": data["user_code"], "label": label, "approved": True})
            assert response.status == 200
            await asyncio.sleep(data["interval"])
            response = await poll(data["device_code"])
            assert response.status == 200
            issued = True
            grant = await response.json()
            token_type, fields = grant.get("token_type"), set(grant)
            assert token_type == "Bearer"
            assert fields == {"access_token", "token_type"}
            token = grant["access_token"]
            assert isinstance(token, str) and bool(token)

            response = await http.get(base / "v1/audio/device/credentials", headers=headers)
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

            # Voice tokens do not authorize management or Hermes's general API.
            voice_headers = {**headers, "Authorization": "Bearer " + token}
            response = await http.get(base / "v1/audio/device/credentials", headers=voice_headers)
            assert response.status == 401
            response = await http.get(base / "v1/capabilities", headers=voice_headers)
            assert response.status == 401

            response = await http.delete(base / ("v1/audio/device/credentials/" + credential_id), headers=headers)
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
            if issued and not revoked and credential_id is None:
                response = await http.get(base / "v1/audio/device/credentials", headers=headers)
                assert response.status == 200, "Could not locate the temporary OAuth credential for cleanup"
                credential_id = next((row["id"] for row in (await response.json())["credentials"]
                                      if row["label"] == label), None)
            if issued and not revoked and credential_id is not None:
                response = await http.delete(base / ("v1/audio/device/credentials/" + credential_id), headers=headers)
                assert response.status == 200, "Test credential cleanup failed"
            assert not any(isinstance(result, BaseException) for result in closed), "Voice client cleanup failed"

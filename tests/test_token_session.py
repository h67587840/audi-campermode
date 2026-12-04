import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
from unittest.mock import patch

from audi_campermode.token_session import TokenSession, AuthError
from audi_campermode.market import ConnectionFailure, discover_market, official_url
from audi_campermode.token_store import TokenStore


def binding():
    return {"provider": "synthetic", "country": "TW", "client_id": "test-public-client",
            "vehicle_base_url": "https://example.invalid/vehicle",
            "token_endpoint": "https://example.invalid/token"}


class Clock:
    def __init__(self): self.now = 1000.; self.sleeps = []
    def __call__(self): return self.now
    def sleep(self, value): self.sleeps.append(value); self.now += value


class Transport:
    def __init__(self, responses): self.responses = list(responses); self.calls = []
    def request(self, refresh_token):
        self.calls.append(refresh_token)
        response = self.responses.pop(0)
        if isinstance(response, Exception): raise response
        return response


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TokenStore(Path(self.tmp.name) / "private" / "tokens.json")
        self.clock = Clock()
        # Credentials are synthesized at runtime; no account token is a fixture.
        self.access, self.refresh, self.rotated = [secrets.token_urlsafe(20) for _ in range(3)]

    def client(self, responses):
        self.transport = Transport(responses)
        return TokenSession(binding(), self.store, self.transport.request, self.clock)

    def token_response(self, **extra):
        return dict(access_token=self.access, refresh_token=self.refresh, expires_in=3600, **extra)

    def seed(self, expires=900):
        self.store.save({"tokens": {"access_token": self.access, "refresh_token": self.refresh, "expires_at": expires}})

    def test_refresh_assertion_block_preserves_credentials_and_stops_retries(self):
        self.seed()
        c = self.client([(400, {"error":"invalid assertion headers"})])
        with self.assertRaises(AuthError): c.get_access_token()
        with self.assertRaises(AuthError): c.refresh()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.store.load()["tokens"]["refresh_token"], self.refresh)
        self.assertEqual(c.status()["block"]["stage"], "refresh")

    def test_rotated_refresh_immediately_persisted_and_reused_after_restart(self):
        self.seed()
        response = self.token_response()
        response["refresh_token"] = self.rotated
        c = self.client([(200, response)])
        c.refresh()
        self.assertEqual(self.store.load()["tokens"]["refresh_token"], self.rotated)
        c2 = TokenSession(binding(), self.store, self.transport.request, self.clock)
        self.assertEqual(c2.get_access_token(), self.access)
        self.assertEqual(len(self.transport.calls), 1)

    def test_reauthorization_preserves_old_session_until_code_is_accepted(self):
        self.seed(expires=2000)
        previous = self.store.load()
        client = self.client([])
        with self.assertRaises(AuthError):
            client.exchange(lambda: (400, {"error": "invalid_grant"}), replace=True)
        self.assertEqual(self.store.load(), previous)
        self.assertEqual(client.get_access_token(), self.access)

        response = self.token_response()
        response["refresh_token"] = self.rotated
        client.exchange(lambda: (200, response), replace=True)
        state = self.store.load()
        self.assertEqual(state["tokens"]["refresh_token"], self.rotated)
        self.assertNotIn("exchange_in_progress", state)

    def test_missing_rotated_token_preserves_previous_refresh(self):
        self.seed()
        response = self.token_response(); response.pop("refresh_token")
        c = self.client([(200, response)]); c.refresh()
        self.assertEqual(self.store.load()["tokens"]["refresh_token"], self.refresh)

    def test_rotation_survives_malformed_expiry_but_session_fails_closed(self):
        self.seed()
        response = self.token_response(); response["refresh_token"] = self.rotated; response.pop("expires_in")
        c = self.client([(200, response)])
        with self.assertRaises(AuthError): c.refresh()
        self.assertEqual(self.store.load()["tokens"]["refresh_token"], self.rotated)
        with self.assertRaises(AuthError): c.get_access_token()
        self.assertEqual(len(self.transport.calls), 1)

    def test_network_failure_is_one_request_and_rotation_outcome_stays_unknown(self):
        self.seed()
        c = self.client([ConnectionFailure("transport", "network_error")])
        with self.assertRaises(AuthError): c.refresh()
        with self.assertRaises(AuthError) as error: c.refresh()
        self.assertEqual(error.exception.code, "refresh_outcome_unknown")
        self.assertEqual(len(self.transport.calls), 1)

    def test_storage_failure_prevents_network_refresh(self):
        self.seed()
        c = self.client([])
        with patch.object(self.store, "save_unlocked", side_effect=OSError("private detail")):
            with self.assertRaises(AuthError) as error: c.refresh()
        self.assertEqual(error.exception.code, "atomic_save_failed")
        self.assertNotIn("private detail", str(error.exception))
        self.assertEqual(self.transport.calls, [])

    def test_atomic_replace_failure_preserves_old_complete_json(self):
        self.seed()
        old = self.store.path.read_text()
        with patch("audi_campermode.private_storage.replace_private", side_effect=OSError):
            with self.assertRaises(OSError): self.store.save({"tokens": {"refresh_token":self.rotated}})
        self.assertEqual(self.store.path.read_text(), old)
        self.assertEqual(list(self.store.path.parent.glob(".tokens-*")), [])

    def test_concurrent_clients_refresh_only_once(self):
        self.seed()
        t = Transport([(200, self.token_response())])
        c1, c2 = [TokenSession(binding(), self.store, t.request, self.clock) for _ in range(2)]
        results=[]
        threads=[threading.Thread(target=lambda c=c: results.append(c.get_access_token())) for c in (c1,c2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(results, [self.access,self.access])
        self.assertEqual(len(t.calls), 1)

    def test_profile_change_does_not_send_old_token(self):
        self.seed()
        state=self.store.load(); state["binding"]="other-service"; self.store.save(state)
        c=self.client([])
        with self.assertRaises(AuthError) as error: c.refresh()
        self.assertEqual(error.exception.code,"service_profile_changed")
        self.assertEqual(self.transport.calls,[])


class MarketTransport(Transport):
    def request(self, method, url):
        self.calls.append((method, url))
        return self.responses.pop(0)


class MarketTests(unittest.TestCase):
    def test_tw_language_and_services_come_from_tw_configuration(self):
        transport=MarketTransport([(200,{"countries":{"countrySpecifications":{"TW":{"defaultLanguage":"zh"}}}}),
                             (200,{"connectedVehicleVehicleServiceBaseURLProduction":"https://emea.bff.cariad.digital",
                                   "idkLoginServiceConfigurationURLProduction":"https://emea.bff.cariad.digital/auth/discovery",
                                   "marketSupportsAppAttestation":True})])
        p=discover_market(transport)
        self.assertEqual((p.country,p.language),("TW","zh"))
        self.assertIn("/TW/zh?",transport.calls[1][1])
        self.assertEqual(len(transport.calls),2)
        self.assertNotIn("client_id", p.public())
        self.assertNotIn("token_endpoint", p.public())
        self.assertTrue(p.app_attestation)

    def test_missing_tw_fails_without_german_fallback(self):
        transport=MarketTransport([(200,{"countries":{"countrySpecifications":{"DE":{"defaultLanguage":"de"}}}})])
        with self.assertRaises(ConnectionFailure): discover_market(transport)
        self.assertEqual(len(transport.calls),1)

    def test_untrusted_endpoint_rejected(self):
        for url in ("http://identity.vwgroup.io/a","https://identity.vwgroup.io.evil.invalid/a", "https://attacker@identity.vwgroup.io/a"):
            with self.assertRaises(ConnectionFailure): official_url(url)


if __name__ == "__main__": unittest.main()

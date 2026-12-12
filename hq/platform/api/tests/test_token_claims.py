"""An access token is held to the algorithm, issuer, audience and claims it is pinned to, with HQ's leeway."""

from datetime import timedelta
from unittest.mock import patch

import jwt
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from hq.platform.application import tokens

from .tokens import _KEY, ISSUER, KID, RESOURCE, _serving, _token, verified


@override_settings(
    OIDC_ISSUER=ISSUER, SEVERINO_API_RESOURCE=RESOURCE, SEVERINO_API_LEEWAY_SECONDS=30, OIDC_RP_SIGN_ALGO="RS256"
)
class AccessTokenClaimTests(SimpleTestCase):
    def test_a_token_just_expired_within_the_leeway_verifies(self):
        with _serving():
            claims = verified(_token(exp=timezone.now() - timedelta(seconds=10)))

        self.assertEqual(claims["client_id"], "example-automation")

    def test_a_token_naming_only_its_client_is_that_client_as_itself(self):
        """A test's token is a person's delegated grant only where it names the person."""
        with _serving():
            own = verified(_token("example-agent"))
            delegated = verified(_token("example-agent", sub="example-person"))

        self.assertEqual((own["client_id"], own["sub"]), ("example-agent", "client-example-agent"))
        self.assertEqual((delegated["client_id"], delegated["sub"]), ("example-agent", "example-person"))
        with self.assertRaises(TypeError):
            _token(client_id="example-agent")

    def test_a_token_without_its_issuer_or_audience_is_refused(self):
        for claim in ("iss", "aud"):
            unsigned = jwt.decode(_token(), options={"verify_signature": False})
            del unsigned[claim]
            token = jwt.encode(unsigned, _KEY, algorithm="RS256", headers={"kid": KID, "typ": "at+jwt"})
            with self.subTest(claim), _serving(), self.assertRaises(tokens.TokenError):
                verified(token)

    def test_another_algorithm_is_refused(self):
        unsigned = jwt.decode(_token(), options={"verify_signature": False})
        token = jwt.encode(unsigned, _KEY, algorithm="RS512", headers={"kid": KID, "typ": "at+jwt"})

        with _serving(), self.assertRaises(tokens.TokenError):
            verified(token)

    @override_settings(OIDC_ISSUER="")
    def test_no_configured_issuer_refuses_every_token(self):
        with _serving(), self.assertRaises(tokens.TokenError):
            verified(_token(iss=""))

    def test_a_malformed_token_is_refused(self):
        with self.assertRaises(tokens.TokenError):
            verified("not-a-token")


class GrantClaimTests(SimpleTestCase):
    def test_a_claim_other_than_scope_grants_nothing(self):
        for name in ("scp", "permissions"):
            with self.subTest(name):
                self.assertEqual(tokens.granted({name: ["example.write"]}), frozenset())


@override_settings(OIDC_ISSUER=ISSUER, SEVERINO_API_RESOURCE=RESOURCE, SEVERINO_API_LEEWAY_SECONDS=30)
class SigningSwitchTests(SimpleTestCase):
    """A token is verified by the algorithm Pocket ID signed HQ's API's tokens
    with when it was issued: none is refused across a switch, and none signed
    otherwise is taken."""

    def test_each_token_is_held_to_the_algorithm_its_api_signed_with_when_it_was_issued(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from jwt.algorithms import ECAlgorithm

        from hq.platform.application.agent_access import DeclaredAPI

        switched = timezone.now() - timedelta(minutes=10)
        api = DeclaredAPI(status={"signing": "ES384", "signing_since": switched.isoformat()})
        curve = ec.generate_private_key(ec.SECP384R1())
        public = {**ECAlgorithm.to_jwk(curve.public_key(), as_dict=True), "kid": "example-ec", "alg": "ES384"}

        def ec_token(issued):
            now = timezone.now()
            claims = {
                "iss": ISSUER,
                "aud": RESOURCE,
                "sub": "client-example-automation",
                "client_id": "example-automation",
            }
            claims |= {"scope": "read", "iat": issued, "exp": now + timedelta(minutes=5)}
            return jwt.encode(claims, curve, algorithm="ES384", headers={"kid": "example-ec", "typ": "at+jwt"})

        before, after = switched - timedelta(minutes=5), switched + timedelta(minutes=5)
        with _serving(), patch.dict(tokens.KEYS.held, {"example-ec": jwt.PyJWK(public)}):
            self.assertEqual(tokens.verify(_token(iat=before), api.signed_with)["client_id"], "example-automation")
            self.assertEqual(tokens.verify(ec_token(after), api.signed_with)["client_id"], "example-automation")
            for refused in (_token(iat=after), ec_token(before)):
                with self.subTest(refused), self.assertRaises(tokens.TokenError):
                    tokens.verify(refused, api.signed_with)

"""Who is calling? Check a Knox token (JWT) and return the user it was issued to.

Used when the server impersonates (IMPERSONATE=true): it holds a service keytab and runs
each query as the caller, so it must be sure who the caller is. The token's signature is
checked against the public keys Knox publishes; a token that fails any check is refused.
"""

import ssl

import jwt


class TokenRejected(ValueError):
    """The token is missing, expired, or was not issued by this Knox."""


class KnoxVerifier:
    def __init__(self, jwks_url: str, issuer: str = "KNOXSSO", ca_cert: str = ""):
        # The keys decide who is who, so they are always fetched over verified HTTPS.
        context = ssl.create_default_context(cafile=ca_cert or None)
        # Keys are re-read from Knox every few minutes, so one that Knox withdraws stops working.
        self._keys = jwt.PyJWKClient(
            jwks_url, cache_keys=False, lifespan=300, timeout=10, ssl_context=context
        )
        self._issuer = issuer

    def _candidate_keys(self, token: str) -> list:
        """The key named in the token; or, for a token that names none, every key Knox has."""
        if jwt.get_unverified_header(token).get("kid"):
            return [self._keys.get_signing_key_from_jwt(token).key]
        return [key.key for key in self._keys.get_signing_keys()]

    def user(self, token: str) -> str:
        """The user this token belongs to. Raises TokenRejected unless every check passes."""
        problem: Exception = TokenRejected("no signing key")
        try:
            for key in self._candidate_keys(token):
                try:
                    claims = jwt.decode(
                        token,
                        key,
                        algorithms=["RS256"],
                        issuer=self._issuer,
                        options={"verify_aud": False, "require": ["exp", "sub"]},
                    )
                    return str(claims["sub"])
                except jwt.InvalidSignatureError as error:
                    problem = error  # try the next key
        except jwt.PyJWTError as error:
            problem = error
        raise TokenRejected(f"Knox token rejected: {problem}") from problem

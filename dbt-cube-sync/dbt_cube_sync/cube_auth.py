import base64
import hashlib
import hmac
import json
import os
import time


def cube_jwt(secret: str) -> str:
    """Generate a minimal HS256 JWT accepted by Cube.js in production mode.

    CUBE_API_GROUPS (comma-separated) puts groups into the token. Set it to a group
    that sees everything: Cube hides a cube with access policies from anyone without
    a matching group, and a full Superset sync deletes the datasets of cubes it cannot see.
    """
    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b'=').decode()

    header  = b64url(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())
    now     = int(time.time())
    claims  = {'iat': now, 'exp': now + 86400}
    groups  = [g.strip() for g in os.environ.get('CUBE_API_GROUPS', '').split(',') if g.strip()]
    if groups:
        claims['groups'] = groups
    payload = b64url(json.dumps(claims).encode())
    signing = f'{header}.{payload}'
    sig     = b64url(hmac.new(secret.encode(), signing.encode(), hashlib.sha256).digest())
    return f'{signing}.{sig}'


def cube_auth_headers(secret: str) -> dict:
    """Return Authorization headers for Cube.js API requests."""
    if not secret:
        return {}
    return {'Authorization': f'Bearer {cube_jwt(secret)}'}

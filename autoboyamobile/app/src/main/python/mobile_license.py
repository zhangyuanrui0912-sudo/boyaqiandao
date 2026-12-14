"""Hourly account-edit code, UTC based; no permission checks outside account edits."""
import hashlib
import hmac
import time

_SECRET = bytes.fromhex("b301a2b4172956d06cc00737e0c41a61e9262dbd72e26bb129ad2995fbee7fc6")
_ALPHABET = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz'


def current_code(timestamp=None):
    hour = int(time.time() if timestamp is None else timestamp) // 3600
    payload = b'AutoBoya/account-edit/v1:' + hour.to_bytes(8, 'big')
    digest = hmac.new(_SECRET, payload, hashlib.sha256).digest()
    value = int.from_bytes(digest, 'big') % (62 ** 8)
    chars = []
    for _ in range(8):
        value, digit = divmod(value, 62)
        chars.append(_ALPHABET[digit])
    return ''.join(reversed(chars))


def verify_code(code, timestamp=None):
    code = str(code).strip()
    return (len(code) == 8 and code.isascii() and code.isalnum()
            and hmac.compare_digest(code, current_code(timestamp)))

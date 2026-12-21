"""ICON 트랜잭션(v3) 직렬화·서명"""

import base64
import hashlib
import time
from typing import Any, Dict, Optional

from pawnstack.blockchain.wallet import IconWallet, get_address

TX_VERSION = "0x3"
TX_NONCE = "0x1"
TX_HASH_PREFIX = "icx_sendTransaction"
SIGNATURE_KEY = "signature"
LEGACY_V2_HASH_KEY = "tx_hash"
LEGACY_V2_VERSION = "0x2"
MICROSECONDS_PER_SECOND = 10 ** 6

# ICON 직렬화 규칙(JSON-RPC v3 스펙)에서 escape해야 하는 문자들.
_ESCAPE_TABLE = str.maketrans({
    "\\": "\\\\",
    "{": "\\{",
    "}": "\\}",
    "[": "\\[",
    "]": "\\]",
    ".": "\\.",
})
_NULL_TOKEN = "\\0"


def timestamp_us() -> str:
    return hex(int(time.time() * MICROSECONDS_PER_SECOND))


def _encode(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ".".join(_encode_dict_items(value)) + "}"
    if isinstance(value, list):
        return "[" + ".".join(_encode(item) for item in value) + "]"
    if value is None:
        return _NULL_TOKEN
    return str(value).translate(_ESCAPE_TABLE)


def _encode_dict_items(data: Dict[str, Any]):
    for key in sorted(data):
        yield key
        yield _encode(data[key])


def serialize(params: Dict[str, Any]) -> bytes:
    """서명 대상 문자열: icx_sendTransaction.<key>.<value>... (키 정렬, signature 제외)"""
    excluded = {SIGNATURE_KEY}
    if params.get("version", LEGACY_V2_VERSION) == LEGACY_V2_VERSION:
        excluded.add(LEGACY_V2_HASH_KEY)
    body = {key: value for key, value in params.items() if key not in excluded}
    return f"{TX_HASH_PREFIX}.{'.'.join(_encode_dict_items(body))}".encode()


def tx_hash(params: Dict[str, Any]) -> bytes:
    return hashlib.sha3_256(serialize(params)).digest()


def sign(params: Dict[str, Any], wallet: IconWallet) -> Dict[str, Any]:
    """params에 signature를 붙인 새 dict를 돌려준다. from이 지갑 주소와 다르면 거부한다."""
    from coincurve import PrivateKey

    if params.get("from") != wallet.address:
        raise ValueError(f"from({params.get('from')})이 서명 지갑 주소({wallet.address})와 다릅니다")
    key = PrivateKey(bytes.fromhex(wallet.private_key))
    # hasher=None: tx_hash가 이미 sha3_256 결과라 coincurve가 다시 해시하면 안 된다.
    signature = key.sign_recoverable(tx_hash(params), hasher=None)
    return {**params, SIGNATURE_KEY: base64.b64encode(signature).decode()}


def recover_address(signed_params: Dict[str, Any]) -> str:
    from coincurve import PublicKey

    signature = base64.b64decode(signed_params[SIGNATURE_KEY])
    public_key = PublicKey.from_signature_and_message(signature, tx_hash(signed_params), hasher=None)
    return get_address(public_key.format(compressed=False))


def build_call_tx(
    from_address: str,
    to: str,
    nid: str,
    method: str,
    params: Optional[Dict[str, Any]] = None,
    value: str = "0x0",
    step_limit: Optional[str] = None,
    timestamp: Optional[str] = None,
) -> Dict[str, Any]:
    data: Dict[str, Any] = {"method": method}
    if params:
        data["params"] = params
    tx: Dict[str, Any] = {
        "version": TX_VERSION,
        "from": from_address,
        "to": to,
        "value": value,
        "timestamp": timestamp or timestamp_us(),
        "nid": nid,
        "nonce": TX_NONCE,
        "dataType": "call",
        "data": data,
    }
    if step_limit:
        tx["stepLimit"] = step_limit
    return tx

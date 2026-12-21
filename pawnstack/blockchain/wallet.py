"""ICON 지갑 키 로딩 (키스토어 / private key)"""

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Union

PRIVATE_KEY_HEX_LENGTH = 64
ADDRESS_BYTE_LENGTH = 20
HEX_PREFIX = "0x"
ICON_ADDRESS_PREFIX = "hx"
ICON_COIN_TYPE = "icx"
# ICON 공식 지갑(ICONex, T-Bears)이 만드는 키스토어와 같은 KDF 설정이다.
KEYSTORE_KDF = "scrypt"
KEYSTORE_KDF_ITERATIONS = 16384
# 키스토어 파일은 소유자만 읽고 쓰게 만든다.
KEYSTORE_FILE_MODE = 0o600
KEYSTORE_REQUIRED_FIELDS = ("version", "crypto")

WalletSource = Union[str, Path, Dict[str, Any]]


class WalletError(ValueError):
    """지갑 로드·생성·저장 실패"""


@dataclass(frozen=True)
class IconWallet:
    address: str
    public_key: str
    public_key_long: str
    # repr=False: 로그·예외 메시지에 private key가 찍히지 않게 한다.
    private_key: str = field(repr=False)

    def to_dict(self) -> Dict[str, str]:
        return {
            "address": self.address,
            "public_key": self.public_key,
            "public_key_long": self.public_key_long,
            "private_key": self.private_key,
        }


def _strip_hex_prefix(value: str) -> str:
    return value[len(HEX_PREFIX):] if value.lower().startswith(HEX_PREFIX) else value


def is_private_key(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    hex_body = _strip_hex_prefix(value.strip())
    if len(hex_body) != PRIVATE_KEY_HEX_LENGTH:
        return False
    try:
        bytes.fromhex(hex_body)
    except ValueError:
        return False
    return True


def get_address(public_key_long: bytes) -> str:
    """비압축 공개키(65바이트, 0x04 시작)로 hx 주소를 만든다."""
    digest = hashlib.sha3_256(public_key_long[1:]).digest()
    return f"{ICON_ADDRESS_PREFIX}{digest[-ADDRESS_BYTE_LENGTH:].hex()}"


def wallet_from_private_key(private_key: Union[str, bytes]) -> IconWallet:
    from coincurve import PrivateKey

    if isinstance(private_key, str):
        if not is_private_key(private_key):
            raise WalletError("유효하지 않은 private key 형식")
        private_key = bytes.fromhex(_strip_hex_prefix(private_key.strip()))

    key = PrivateKey(private_key)
    public_key_long = key.public_key.format(compressed=False)
    return IconWallet(
        address=get_address(public_key_long),
        public_key=key.public_key.format(compressed=True).hex(),
        public_key_long=public_key_long.hex(),
        private_key=private_key.hex(),
    )


def decrypt_keystore(keystore: Dict[str, Any], password: Optional[str]) -> IconWallet:
    from eth_keyfile import decode_keyfile_json

    if not password:
        raise WalletError("키스토어 비밀번호가 필요합니다")
    try:
        private_key = decode_keyfile_json(keystore, password.encode("utf-8"))
    except ValueError as e:
        if "MAC mismatch" in str(e):
            raise WalletError("키스토어 비밀번호가 틀렸습니다") from e
        raise WalletError(f"키스토어 복호화 실패: {e}") from e
    except (KeyError, TypeError) as e:
        raise WalletError(f"유효하지 않은 키스토어 구조: {e}") from e
    return wallet_from_private_key(private_key)


def _read_keystore_file(path: Path) -> Dict[str, Any]:
    try:
        # utf-8-sig: 일부 지갑 툴이 BOM을 붙여 키스토어를 저장한다.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        raise WalletError(f"키스토어 파일이 유효한 JSON이 아닙니다: {path}") from e
    if not isinstance(data, dict):
        raise WalletError(f"키스토어 파일은 JSON 객체여야 합니다: {path}")
    return data


def _require_keystore_fields(keystore: Dict[str, Any]) -> Dict[str, Any]:
    missing = [name for name in KEYSTORE_REQUIRED_FIELDS if name not in keystore]
    if missing:
        raise WalletError(f"유효하지 않은 키스토어: {', '.join(missing)} 필드 누락")
    return keystore


def parse_keystore(source: WalletSource) -> Dict[str, Any]:
    """키스토어 dict / 파일 경로 / JSON 문자열을 복호화 전 dict로 읽는다."""
    if isinstance(source, dict):
        return _require_keystore_fields(source)

    if isinstance(source, Path):
        if not source.is_file():
            raise WalletError(f"키스토어 파일을 찾을 수 없습니다: {source}")
        return _require_keystore_fields(_read_keystore_file(source))

    if not isinstance(source, str) or not source.strip():
        raise WalletError(f"지원하지 않는 키스토어 입력: {type(source).__name__}")

    text = source.strip()
    if text.startswith("{"):
        try:
            keystore = json.loads(text)
        except json.JSONDecodeError as e:
            raise WalletError("키스토어 JSON 문자열을 해석할 수 없습니다") from e
        if not isinstance(keystore, dict):
            raise WalletError("키스토어 JSON은 객체여야 합니다")
        return _require_keystore_fields(keystore)

    return parse_keystore(Path(text).expanduser())


def load_wallet_key(source: WalletSource, password: Optional[str] = None) -> IconWallet:
    """키스토어(dict / 파일 경로 / JSON 문자열) 또는 private key hex로 지갑을 불러온다."""
    if isinstance(source, str) and is_private_key(source):
        return wallet_from_private_key(source)
    return decrypt_keystore(parse_keystore(source), password)

def generate_wallet() -> IconWallet:
    from coincurve import PrivateKey

    return wallet_from_private_key(PrivateKey().secret)


def create_keystore(
    wallet: IconWallet,
    password: str,
    kdf: str = KEYSTORE_KDF,
    iterations: int = KEYSTORE_KDF_ITERATIONS,
) -> Dict[str, Any]:
    from eth_keyfile import create_keyfile_json

    if not password:
        raise WalletError("키스토어 비밀번호가 필요합니다")
    keystore = create_keyfile_json(
        bytes.fromhex(wallet.private_key), password.encode("utf-8"), kdf=kdf, iterations=iterations
    )
    keystore["address"] = wallet.address
    keystore["coinType"] = ICON_COIN_TYPE
    return keystore


def save_keystore(keystore: Dict[str, Any], path: Union[str, Path], overwrite: bool = False) -> Path:
    target = Path(path).expanduser()
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if overwrite else os.O_EXCL)
    try:
        fd = os.open(target, flags, KEYSTORE_FILE_MODE)
    except FileExistsError as e:
        raise WalletError(f"이미 파일이 있습니다: {target}") from e
    except OSError as e:
        raise WalletError(f"키스토어 파일을 쓸 수 없습니다: {target} ({e.strerror})") from e
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(keystore, f)
    return target

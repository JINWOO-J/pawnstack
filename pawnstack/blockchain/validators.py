"""이름 붙은 밸리데이터 키 목록(YAML) 로더

파일 형식:

    validators:
      - name: validator1
        private_key: "0x..."
        address: hx...        # 선택: 적으면 키에서 나온 주소와 같은지 확인한다
        prep: ICON Foundation # 선택: 이 키가 소유자여야 하는 P-Rep 이름 (체인 정보와 비교)
"""

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from pawnstack.blockchain.wallet import IconWallet, WalletError, is_private_key, wallet_from_private_key

VALIDATORS_PATH_ENV = "PAWNSTACK_VALIDATORS"
DEFAULT_VALIDATORS_PATH = Path("~/.pawnstack/validators.yaml")
# 평문 private key 파일이라 그룹·다른 사용자 권한이 하나라도 있으면 거부한다 (ssh 키와 같은 규칙).
FORBIDDEN_PERMISSION_BITS = stat.S_IRWXG | stat.S_IRWXO


class ValidatorsFileError(ValueError):
    """밸리데이터 파일을 읽을 수 없거나 형식이 틀림. 메시지에 키 값은 절대 넣지 않는다."""


@dataclass(frozen=True)
class Validator:
    name: str
    wallet: IconWallet
    expected_prep: Optional[str] = None

    @property
    def address(self) -> str:
        return self.wallet.address


def resolve_validators_path(path: Optional[Union[str, Path]] = None) -> Path:
    chosen = path or os.environ.get(VALIDATORS_PATH_ENV) or DEFAULT_VALIDATORS_PATH
    return Path(chosen).expanduser()


def check_permissions(path: Path) -> None:
    mode = path.stat().st_mode
    if mode & FORBIDDEN_PERMISSION_BITS:
        raise ValidatorsFileError(
            f"{path} 권한이 너무 넓습니다 ({stat.filemode(mode)}). private key 파일이므로 `chmod 600 {path}` 후 다시 실행하세요"
        )


def _read_yaml_as_strings(path: Path) -> Any:
    import yaml

    # BaseLoader: 모든 값을 문자열로 읽는다. safe_load는 따옴표 없는 0x... 키를 정수로 바꿔 앞의 0을 잃는다.
    with open(path, encoding="utf-8") as f:
        return yaml.load(f, Loader=yaml.BaseLoader)


def _parse_entry(index: int, entry: Any) -> Validator:
    if not isinstance(entry, dict):
        raise ValidatorsFileError(f"validators[{index}]: name/private_key를 가진 항목이어야 합니다")
    name = (entry.get("name") or "").strip()
    if not name:
        raise ValidatorsFileError(f"validators[{index}]: name이 없습니다")
    private_key = (entry.get("private_key") or "").strip()
    if not is_private_key(private_key):
        raise ValidatorsFileError(f"{name}: private_key가 64자리 hex 형식이 아닙니다")
    try:
        wallet = wallet_from_private_key(private_key)
    except (WalletError, ValueError) as e:
        raise ValidatorsFileError(f"{name}: private_key로 지갑을 만들 수 없습니다") from e

    expected = (entry.get("address") or "").strip()
    if expected and expected != wallet.address:
        raise ValidatorsFileError(f"{name}: address({expected})가 private_key의 주소({wallet.address})와 다릅니다")
    expected_prep = (entry.get("prep") or "").strip() or None
    return Validator(name=name, wallet=wallet, expected_prep=expected_prep)


def load_validators(path: Optional[Union[str, Path]] = None) -> List[Validator]:
    target = resolve_validators_path(path)
    if not target.is_file():
        raise ValidatorsFileError(f"밸리데이터 파일이 없습니다: {target}")
    check_permissions(target)

    try:
        data = _read_yaml_as_strings(target)
    except Exception as e:
        raise ValidatorsFileError(f"{target}: YAML 형식 오류 ({type(e).__name__})") from None

    entries = data.get("validators") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValidatorsFileError(f"{target}: 'validators:' 아래에 항목 목록이 필요합니다")

    validators = [_parse_entry(index, entry) for index, entry in enumerate(entries)]
    _ensure_unique(validators)
    return validators


def _ensure_unique(validators: List[Validator]) -> None:
    seen: Dict[str, str] = {}
    for validator in validators:
        for key in (f"name:{validator.name}", f"address:{validator.address}"):
            if key in seen:
                raise ValidatorsFileError(f"중복된 항목: {validator.name} / {seen[key]} ({key.split(':')[0]})")
            seen[key] = validator.name

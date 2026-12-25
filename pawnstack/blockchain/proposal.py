"""registerProposal에 보낼 네트워크 proposal 초안: YAML 읽기·쓰기, value 인코딩, call 대상 점검"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Union

from pawnstack.blockchain.icon_rpc import IconRpcClient

PROPOSAL_REGISTRATION_FEE = 100 * 10 ** 18
CALL_TYPE = "call"
CALL_KEYS = {"to", "method", "params"}
ITEM_KEYS = {"name", "value"}


class ProposalFileError(ValueError):
    """proposal 초안의 형식이 틀렸거나 call 대상이 실제 SCORE API와 맞지 않음"""


@dataclass(frozen=True)
class ProposalDraft:
    title: str
    description: str
    items: List[Dict[str, Any]]

    def __post_init__(self):
        if not str(self.title).strip():
            raise ProposalFileError("title이 없습니다")
        if not str(self.description).strip():
            raise ProposalFileError("description이 없습니다")
        if not isinstance(self.items, list) or not self.items:
            raise ProposalFileError("value에는 항목이 하나 이상인 목록이 필요합니다")
        for index, item in enumerate(self.items):
            _check_item(index, item)

    @property
    def value_hex(self) -> str:
        return "0x" + json.dumps(self.items).encode().hex()

    @property
    def params(self) -> Dict[str, str]:
        return {"title": self.title, "description": self.description, "value": self.value_hex}


def _check_item(index: int, item: Any) -> None:
    if not isinstance(item, dict) or set(item) != ITEM_KEYS or not isinstance(item["value"], dict):
        raise ProposalFileError(f"value[{index}]: name과 value(객체)만 있어야 합니다")
    if item["name"] != CALL_TYPE:
        return
    call = item["value"]
    if set(call) != CALL_KEYS or not isinstance(call["params"], list):
        raise ProposalFileError(f"value[{index}]: call에는 to, method, params(목록)가 필요합니다")
    if not all(isinstance(param, dict) and {"type", "value"} <= set(param) for param in call["params"]):
        raise ProposalFileError(f"value[{index}]: params의 각 항목에는 type과 value가 필요합니다")


def load_draft(path: Union[str, Path], title: str = "", description: str = "") -> ProposalDraft:
    import yaml

    target = Path(path).expanduser()
    try:
        # BaseLoader: governance는 모든 값을 문자열로 요구한다. safe_load는 0x1을 정수로 바꾼다.
        data = yaml.load(target.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    except (OSError, yaml.YAMLError) as e:
        raise ProposalFileError(f"{target}: 읽을 수 없습니다 ({e})") from e
    if not isinstance(data, dict):
        raise ProposalFileError(f"{target}: title, description, value를 가진 객체여야 합니다")
    chosen_title = title or data.get("title", "")
    return ProposalDraft(chosen_title, description or data.get("description") or chosen_title, data.get("value"))


def save_draft(draft: ProposalDraft, path: Union[str, Path]) -> Path:
    import yaml

    target = Path(path).expanduser()
    content = {"title": draft.title, "description": draft.description, "value": draft.items}
    try:
        with open(target, "x", encoding="utf-8") as f:
            yaml.safe_dump(content, f, sort_keys=False, allow_unicode=True)
    except OSError as e:
        raise ProposalFileError(f"{target}: 저장할 수 없습니다 ({e.strerror})") from e
    return target


async def get_writable_methods(client: IconRpcClient, address: str) -> Dict[str, List[Dict[str, Any]]]:
    api = await client.request("icx_getScoreApi", {"address": address})
    return {entry["name"]: entry.get("inputs", []) for entry in api
            if entry.get("type") == "function" and entry.get("readonly") != "0x1"}


async def check_call_targets(client: IconRpcClient, draft: ProposalDraft) -> None:
    """governance는 등록할 때 params의 형 변환만 보고 메서드 존재는 적용할 때 안다. 100 ICX를 태우기 전에 대조한다."""
    for item in draft.items:
        if item["name"] != CALL_TYPE:
            continue
        call = item["value"]
        methods = await get_writable_methods(client, call["to"])
        if call["method"] not in methods:
            raise ProposalFileError(f"{call['to']}에 호출할 수 있는 메서드가 없습니다: {call['method']}")
        inputs = methods[call["method"]]
        required = sum(1 for spec in inputs if "default" not in spec)
        given = [param["type"] for param in call["params"]]
        expected = [spec["type"] for spec in inputs]
        if not required <= len(given) <= len(inputs) or given != expected[:len(given)]:
            raise ProposalFileError(f"{call['method']}의 params 타입이 다릅니다: 필요 {expected}, 입력 {given}")

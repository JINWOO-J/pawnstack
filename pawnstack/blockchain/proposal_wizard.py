"""--file 없이 gov register를 실행했을 때 proposal 초안을 물어서 만든다"""

import json
import re
from typing import Any, Callable, Dict, List, Optional

from pawnstack.blockchain.icon_rpc import CHAIN_SCORE_ADDRESS, IconRpcClient
from pawnstack.blockchain.proposal import CALL_TYPE, ProposalDraft, get_writable_methods
from pawnstack.input.prompt import PromptWithArgument

PROPOSAL_TYPES = ["text", "revision", "stepPrice", CALL_TYPE]
STEP_PRICE_MIN_PERCENT = 75
STEP_PRICE_MAX_PERCENT = 125
PERCENT = 100
ADDRESS_PATTERN = re.compile(r"^(hx|cx)[0-9a-f]{40}$")
CONTRACT_PATTERN = re.compile(r"^cx[0-9a-f]{40}$")
BYTES_PATTERN = re.compile(r"^0x([0-9a-fA-F]{2})*$")
ARRAY_PREFIX = "[]"
STRUCT_TYPES = ("struct", "[]struct")

Ask = Callable[..., PromptWithArgument]


def parse_int(text: str) -> Optional[int]:
    try:
        return int(str(text).strip(), 0)
    except ValueError:
        return None


def is_scalar(type_name: str, text: str) -> bool:
    if type_name == "int":
        return parse_int(text) is not None
    if type_name == "Address":
        return bool(ADDRESS_PATTERN.match(text))
    if type_name == "bytes":
        return bool(BYTES_PATTERN.match(text))
    return True


def to_scalar(type_name: str, text: str) -> str:
    return hex(parse_int(text)) if type_name == "int" else text


def split_items(text: str) -> List[str]:
    return [item.strip() for item in text.split(",") if item.strip()]


def is_struct_json(type_name: str, text: str) -> bool:
    try:
        parsed = json.loads(text)
    except ValueError:
        return False
    return isinstance(parsed, list if type_name.startswith(ARRAY_PREFIX) else dict)


class ProposalWizard:
    def __init__(self, ask: Ask, client: IconRpcClient):
        self.ask = ask
        self.client = client

    async def build(self) -> ProposalDraft:
        first_type = self.ask('type', "Proposal type").select(choices=PROPOSAL_TYPES)
        title = self.ask('title', "Title").text()
        description = self.ask('description', "Description", default=title).text()
        items = [await self.build_item(first_type, description)]
        while self.ask(None, "Add another action?", default=False).confirm():
            item_type = self.ask(None, "Proposal type").select(choices=PROPOSAL_TYPES)
            items.append(await self.build_item(item_type, description))
        return ProposalDraft(title, description, items)

    async def build_item(self, item_type: str, description: str) -> Dict[str, Any]:
        builders = {"text": self.build_text, "revision": self.build_revision,
                    "stepPrice": self.build_step_price, CALL_TYPE: self.build_call}
        if item_type not in builders:
            raise ValueError(f"지원하지 않는 type: {item_type} (다른 종류는 --file로 작성하세요)")
        value = self.build_text(description) if item_type == "text" else await builders[item_type]()
        return {"name": item_type, "value": value}

    def build_text(self, description: str) -> Dict[str, str]:
        return {"text": self.ask(None, "Text", default=description).text()}

    async def build_revision(self) -> Dict[str, str]:
        current = int(await self.client.call(CHAIN_SCORE_ADDRESS, "getRevision"), 16)
        answer = self.ask(
            None, f"New revision (current {current})",
            validate=lambda text: (parse_int(text) or 0) > current,
            invalid_message=f"{current}보다 커야 합니다",
        ).text()
        return {"revision": hex(parse_int(answer))}

    async def build_step_price(self) -> Dict[str, str]:
        current = await self.client.get_step_price()
        low = current * STEP_PRICE_MIN_PERCENT // PERCENT
        high = current * STEP_PRICE_MAX_PERCENT // PERCENT
        answer = self.ask(
            None, f"New step price in loop (current {current}, allowed {low}~{high})",
            validate=lambda text: low <= (parse_int(text) or 0) <= high,
            invalid_message=f"{low}~{high} 범위여야 합니다",
        ).text()
        return {"stepPrice": hex(parse_int(answer))}

    async def build_call(self) -> Dict[str, Any]:
        to = self.ask(None, "Contract address", default=CHAIN_SCORE_ADDRESS,
                      validate=lambda text: bool(CONTRACT_PATTERN.match(text)),
                      invalid_message="cx로 시작하는 42자 주소가 아닙니다").text()
        methods = await get_writable_methods(self.client, to)
        method = self.ask(None, "Method").fuzzy(choices=sorted(methods))
        params = []
        for spec in methods[method]:
            param = self.build_param(spec)
            # params는 위치 순서로 전달되므로 하나를 건너뛰면 뒤의 값이 밀린다.
            if param is None:
                break
            params.append(param)
        return {"to": to, "method": method, "params": params}

    def build_param(self, spec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        name, type_name = spec["name"], spec["type"]
        optional = "default" in spec
        label = f"{name} ({type_name}{', optional' if optional else ''})"

        if type_name == "bool":
            choices = [{"name": "true", "value": "0x1"}, {"name": "false", "value": "0x0"}]
            return {"type": type_name, "value": self.ask(None, label).select(choices=choices)}

        if type_name in STRUCT_TYPES:
            fields = {field["name"]: field["type"] for field in spec["fields"]}
            answer = self.ask(None, f"{label} as JSON, fields {fields}",
                              validate=lambda text: is_struct_json(type_name, text),
                              invalid_message="JSON 형식이 아닙니다").text()
            return {"type": type_name, "value": json.loads(answer), "fields": fields}

        is_array = type_name.startswith(ARRAY_PREFIX)
        item_type = type_name[len(ARRAY_PREFIX):] if is_array else type_name

        def valid(text: str) -> bool:
            if optional and not text:
                return True
            values = split_items(text) if is_array else [text]
            return bool(text) and all(is_scalar(item_type, value) for value in values)

        answer = self.ask(None, f"{label}{', comma separated' if is_array else ''}",
                          validate=valid, invalid_message=f"{type_name} 값이 아닙니다").text()
        if optional and not answer:
            return None
        value = [to_scalar(item_type, v) for v in split_items(answer)] if is_array else to_scalar(item_type, answer)
        return {"type": type_name, "value": value}

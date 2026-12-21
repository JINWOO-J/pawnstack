"""등록된 키가 기대한 P-Rep의 소유자 주소가 맞는지 체인 정보로 확인"""

import asyncio
from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional

from pawnstack.blockchain.icon_rpc import CHAIN_SCORE_ADDRESS, IconRpcClient


class IdentityStatus(str, Enum):
    MATCH = "match"
    MAIN_PREP = "main P-Rep"
    UNVERIFIED_OWNER = "unverified"
    OTHER_PREP = "other P-Rep"
    NODE_ADDRESS = "node address"
    NOT_PREP = "not a P-Rep"


IDENTITY_ICONS = {
    IdentityStatus.MATCH: "✅",
    IdentityStatus.MAIN_PREP: "✅",
    IdentityStatus.UNVERIFIED_OWNER: "ℹ️ ",
    IdentityStatus.OTHER_PREP: "⚠️ ",
    IdentityStatus.NODE_ADDRESS: "⚠️ ",
    IdentityStatus.NOT_PREP: "⚠️ ",
}


@dataclass(frozen=True)
class IdentityCheck:
    status: IdentityStatus
    detail: str

    @property
    def ok(self) -> bool:
        """투표해도 되는 상태: 기대 P-Rep와 일치, Main P-Rep 소유자, 또는 기대값 없이 P-Rep 소유자 주소."""
        return self.status in (IdentityStatus.MATCH, IdentityStatus.MAIN_PREP, IdentityStatus.UNVERIFIED_OWNER)

    @property
    def label(self) -> str:
        return f"{IDENTITY_ICONS[self.status]} {self.detail}"


@dataclass(frozen=True)
class PRepDirectory:
    """getPReps(활성 P-Rep 전체, nodeAddress 포함)와 getMainPReps(현재 Main P-Rep 소유자 주소·이름) 색인."""

    names_by_node: Dict[str, str]
    main_names_by_owner: Dict[str, str]

    @classmethod
    def from_results(cls, preps_result: Dict, main_preps_result: Dict) -> "PRepDirectory":
        return cls(
            names_by_node={
                prep["nodeAddress"]: prep["name"]
                for prep in preps_result.get("preps", [])
                if prep.get("nodeAddress") and prep.get("nodeAddress") != prep.get("address")
            },
            main_names_by_owner={prep["address"]: prep["name"] for prep in main_preps_result.get("preps", [])},
        )


async def load_prep_directory(client: IconRpcClient) -> PRepDirectory:
    preps, main_preps = await asyncio.gather(
        client.call(CHAIN_SCORE_ADDRESS, "getPReps"),
        client.call(CHAIN_SCORE_ADDRESS, "getMainPReps"),
    )
    return PRepDirectory.from_results(preps, main_preps)


def _same_name(left: str, right: str) -> bool:
    return left.strip().casefold() == right.strip().casefold()


def check_identity(
    address: str,
    owner_prep_name: Optional[str],
    expected_prep: Optional[str],
    directory: PRepDirectory,
) -> IdentityCheck:
    """owner_prep_name: getPRep(address)의 이름 (P-Rep 소유자가 아니면 None)."""
    main_name = directory.main_names_by_owner.get(address)
    if owner_prep_name is None and main_name is not None:
        owner_prep_name = main_name
    if owner_prep_name is not None:
        main_suffix = " · Main P-Rep" if main_name is not None else ""
        if expected_prep is not None:
            if _same_name(owner_prep_name, expected_prep):
                return IdentityCheck(IdentityStatus.MATCH, f"prep 일치{main_suffix}")
            return IdentityCheck(IdentityStatus.OTHER_PREP, f"기대 {expected_prep}, 실제 {owner_prep_name}")
        if main_name is not None:
            return IdentityCheck(IdentityStatus.MAIN_PREP, "Main P-Rep (getMainPReps 일치)")
        return IdentityCheck(IdentityStatus.UNVERIFIED_OWNER, "P-Rep, Main 아님 (prep 미지정)")

    node_of = directory.names_by_node.get(address)
    if node_of is not None:
        return IdentityCheck(IdentityStatus.NODE_ADDRESS, f"{node_of}의 노드 주소 (소유자 키가 필요)")
    return IdentityCheck(IdentityStatus.NOT_PREP, "P-Rep 소유자 주소가 아님")

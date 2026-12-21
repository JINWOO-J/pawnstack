"""ICON 계정 잔액·스테이킹·P-Rep 정보 조회"""

import asyncio
from dataclasses import dataclass
from typing import List, Optional

from pawnstack.blockchain.icon_rpc import CHAIN_SCORE_ADDRESS, IconRpcClient, IconRpcError

# getPRep은 P-Rep가 아닌 주소에 대해 SCOREError(-30007) "Failed to get PRep"를 돌려준다 (메인넷 확인).
NOT_A_PREP_ERROR_CODE = -30007
PREP_GRADE_LABELS = {0: "Main", 1: "Sub", 2: "Candidate"}


@dataclass(frozen=True)
class AccountBalance:
    address: str
    available: int
    staked: int
    unstaking: int
    prep_name: Optional[str] = None
    prep_grade: Optional[int] = None

    @property
    def total(self) -> int:
        return self.available + self.staked + self.unstaking

    @property
    def prep_label(self) -> str:
        if self.prep_name is None:
            return "-"
        grade = PREP_GRADE_LABELS.get(self.prep_grade, hex(self.prep_grade)) if self.prep_grade is not None else "?"
        return f"{self.prep_name} ({grade})"


async def get_prep(client: IconRpcClient, address: str) -> Optional[dict]:
    try:
        return await client.call(CHAIN_SCORE_ADDRESS, "getPRep", {"address": address})
    except IconRpcError as e:
        if e.code == NOT_A_PREP_ERROR_CODE:
            return None
        raise


async def get_account_balance(client: IconRpcClient, address: str) -> AccountBalance:
    available, stake, prep = await asyncio.gather(
        client.get_balance(address),
        client.call(CHAIN_SCORE_ADDRESS, "getStake", {"address": address}),
        get_prep(client, address),
    )
    unstaking = sum(int(item.get("unstake", "0x0"), 16) for item in stake.get("unstakes", []))
    return AccountBalance(
        address=address,
        available=available,
        staked=int(stake.get("stake", "0x0"), 16),
        unstaking=unstaking,
        prep_name=prep.get("name") if prep else None,
        prep_grade=int(prep["grade"], 16) if prep and "grade" in prep else None,
    )


async def get_account_balances(client: IconRpcClient, addresses: List[str]) -> List[AccountBalance]:
    return list(await asyncio.gather(*(get_account_balance(client, address) for address in addresses)))

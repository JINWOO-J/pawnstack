"""ICON 네트워크 proposal(거버넌스) 조회·투표 도우미"""

from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List

from pawnstack.blockchain.icon_rpc import IconRpcClient

GOVERNANCE_ADDRESS = "cx0000000000000000000000000000000000000001"
VOTE_VALUES = {"agree": "0x1", "disagree": "0x0"}
PROPOSAL_STATUS_VOTING = 0
PROPOSAL_STATUS_APPROVED = 4
# 메인넷 governance는 getProposals size가 10을 넘으면 "Invalid size parameter"로 거부한다.
MAX_PROPOSAL_PAGE_SIZE = 10
# 0x0(Voting)·0x1(Applied)·0x4(Approved)는 메인넷 응답으로 확인함. 나머지는 ICON governance 정의 기준.
PROPOSAL_STATUS_LABELS = {
    0: "Voting",
    1: "Applied",
    2: "Disapproved",
    3: "Canceled",
    4: "Approved",
    5: "Expired",
}


class VoterStatus(str, Enum):
    READY = "ready"
    AGREED = "agreed"
    DISAGREED = "disagreed"
    NOT_ELIGIBLE = "not eligible"


@dataclass(frozen=True)
class Proposal:
    id: str
    title: str
    description: str
    status: int
    proposer_name: str
    start_block: int
    end_block: int
    raw: Dict[str, Any]

    @classmethod
    def from_result(cls, result: Dict[str, Any]) -> "Proposal":
        contents = result.get("contents", {})
        return cls(
            id=result["id"],
            title=contents.get("title", ""),
            description=contents.get("description", ""),
            status=int(result.get("status", "0x0"), 16),
            proposer_name=result.get("proposerName", ""),
            start_block=int(result.get("startBlockHeight", "0x0"), 16),
            end_block=int(result.get("endBlockHeight", "0x0"), 16),
            raw=result,
        )

    @property
    def status_label(self) -> str:
        return PROPOSAL_STATUS_LABELS.get(self.status, hex(self.status))

    def accepts_votes(self, height: int) -> bool:
        # 가결 요건을 채우면 바로 Approved가 되지만, governance는 종료 블록까지 남은 표를 계속 받는다.
        return self.status in (PROPOSAL_STATUS_VOTING, PROPOSAL_STATUS_APPROVED) and height <= self.end_block

    @property
    def is_approved(self) -> bool:
        return self.status == PROPOSAL_STATUS_APPROVED

    def vote_count(self, kind: str) -> int:
        # getProposals 응답에는 count가, getProposal 응답에는 투표자 list만 있다.
        votes = self.raw.get("vote", {}).get(kind, {})
        if "count" in votes:
            return int(votes["count"], 16)
        return len(votes.get("list", []))

    def _voter_addresses(self, kind: str) -> List[str]:
        voters = self.raw.get("vote", {}).get(kind, {}).get("list", [])
        return [voter["address"] if isinstance(voter, dict) else voter for voter in voters]

    def voter_status(self, address: str) -> VoterStatus:
        """getProposal의 vote 목록 기준: noVote에 있으면 아직 투표 가능, agree/disagree면 이미 투표함."""
        if address in self._voter_addresses("noVote"):
            return VoterStatus.READY
        if address in self._voter_addresses("agree"):
            return VoterStatus.AGREED
        if address in self._voter_addresses("disagree"):
            return VoterStatus.DISAGREED
        return VoterStatus.NOT_ELIGIBLE


async def get_proposals(client: IconRpcClient, size: int) -> List[Proposal]:
    result = await client.call(GOVERNANCE_ADDRESS, "getProposals", {"size": hex(size)})
    return [Proposal.from_result(item) for item in result.get("proposals", [])]


async def get_voting_proposals(client: IconRpcClient, size: int, height: int) -> List[Proposal]:
    # getProposals의 status 파라미터는 메인넷에서 무시된다(모든 상태가 돌아옴). 그래서 직접 거른다.
    return [proposal for proposal in await get_proposals(client, size) if proposal.accepts_votes(height)]


async def get_approved_proposals(client: IconRpcClient, size: int) -> List[Proposal]:
    return [proposal for proposal in await get_proposals(client, size) if proposal.is_approved]


async def get_proposal(client: IconRpcClient, proposal_id: str) -> Proposal:
    return Proposal.from_result(await client.call(GOVERNANCE_ADDRESS, "getProposal", {"id": proposal_id}))

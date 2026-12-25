"""
PawnStack ICON 거버넌스 도구

네트워크 proposal 조회, 새 proposal 등록(registerProposal), 등록된 밸리데이터 키들로 voteProposal 일괄 투표, 가결된 proposal 적용(applyProposal)
"""

from argparse import ArgumentParser
import asyncio
import re
import json
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rich.table import Table

from pawnstack import __version__
from pawnstack.blockchain.account import AccountBalance, get_account_balances, get_prep
from pawnstack.blockchain.governance import (
    GOVERNANCE_ADDRESS,
    MAX_PROPOSAL_PAGE_SIZE,
    VOTE_VALUES,
    Proposal,
    VoterStatus,
    get_approved_proposals,
    get_proposal,
    get_proposals,
    get_voting_proposals,
)
from pawnstack.blockchain.icon_rpc import IconRpcClient, IconRpcError, TransactionWaitTimeout
from pawnstack.blockchain.identity import IdentityCheck, check_identity, load_prep_directory
from pawnstack.blockchain.proposal import (
    PROPOSAL_REGISTRATION_FEE,
    ProposalDraft,
    ProposalFileError,
    check_call_targets,
    load_draft,
    save_draft,
)
from pawnstack.blockchain.proposal_wizard import PROPOSAL_TYPES, ProposalWizard
from pawnstack.blockchain.transaction import build_call_tx, recover_address, sign
from pawnstack.blockchain.validators import (
    DEFAULT_VALIDATORS_PATH,
    VALIDATORS_PATH_ENV,
    Validator,
    ValidatorsFileError,
    load_validators,
)
from pawnstack.cli.banner import generate_banner
from pawnstack.cli.base import BlockchainBaseCLI
from pawnstack.config.global_config import pawn
from pawnstack.input import prompt
from pawnstack.input.prompt import PromptUnavailableError, PromptValidationError, PromptWithArgument

__description__ = 'ICON governance tool: list, register, vote on and apply network proposals with registered validator keys'

__epilog__ = (
    "List network proposals and cast voteProposal with several validator keys at once.\n\n"
    f"Validator keys are read from a YAML file (--validators, ${VALIDATORS_PATH_ENV}, default {DEFAULT_VALIDATORS_PATH}):\n\n"
    "    validators:\n"
    "      - name: validator1\n"
    "        private_key: \"0x...\"\n"
    "        address: hx...      # optional, checked against the key\n"
    "        prep: ICON Foundation  # optional, the P-Rep this key must own (checked on chain)\n\n"
    "The file must be readable only by you (chmod 600).\n\n"
    "Usage examples:\n"
    "  1. Choose what to do interactively:\n"
    "\tpawns gov\n\n"
    "  2. List recent proposals:\n"
    "\tpawns gov list\n\n"
    "  2-1. Show balances of registered validators (or any addresses):\n"
    "\tpawns gov balance\n"
    "\tpawns gov balance --address hx...,hx...\n\n"
    "  3. Show registered validators and whether they can vote on a proposal:\n"
    "\tpawns gov validators --id 0x...\n\n"
    "  4. Check everything without sending (sign only):\n"
    "\tpawns gov vote --id 0x... --vote agree --dry-run\n\n"
    "  5. Vote with selected validators:\n"
    "\tpawns gov vote --id 0x... --vote agree --names validator1,validator2\n\n"
    "  6. Apply an approved proposal (one validator that already voted sends applyProposal):\n"
    "\tpawns gov apply --id 0x... --names validator1 --dry-run\n"
    "\tpawns gov apply --id 0x... --names validator1\n\n"
    "  7. Register a new proposal (main P-Rep only, burns 100 ICX):\n"
    "\tpawns gov register\n"
    "\tpawns gov register --file proposal.yaml --names validator1 --dry-run\n"
    "\tpawns gov register --file proposal.yaml --print-value\n"
)

PROMPT_CATEGORY = 'gov'
SUB_COMMAND_CHOICES = [
    {"name": "Vote a proposal", "value": "vote"},
    {"name": "Apply an approved proposal", "value": "apply"},
    {"name": "Register a new proposal (burns 100 ICX)", "value": "register"},
    {"name": "List proposals", "value": "list"},
    {"name": "Show balances", "value": "balance"},
    {"name": "Show validators", "value": "validators"},
]
VOTE_CHOICES = [
    {"name": "agree", "value": "agree"},
    {"name": "disagree", "value": "disagree"},
]
VOTE_METHOD = "voteProposal"
APPLY_METHOD = "applyProposal"
REGISTER_METHOD = "registerProposal"
MAIN_PREP_GRADE = 0
VOTED_STATUSES = (VoterStatus.AGREED, VoterStatus.DISAGREED)
LOOP_PER_ICX = 10 ** 18
DEFAULT_LIST_SIZE = MAX_PROPOSAL_PAGE_SIZE
DEFAULT_STEP_MARGIN_PERCENT = 20
PERCENT = 100
SHORT_ID_LENGTH = 10
ICX_DISPLAY_DECIMALS = 4
ADDRESS_LENGTH = 42
EOA_ADDRESS_PATTERN = re.compile(r"^hx[0-9a-f]{40}$")


def format_icx(loop: Optional[int]) -> str:
    return "-" if loop is None else f"{loop / LOOP_PER_ICX:,.{ICX_DISPLAY_DECIMALS}f}"


def short_id(value: str) -> str:
    return f"{value[:SHORT_ID_LENGTH]}…{value[-4:]}" if len(value) > SHORT_ID_LENGTH + 4 else value


@dataclass(frozen=True)
class BalanceTarget:
    name: str
    address: str
    expected_prep: Optional[str] = None


@dataclass
class SendPlan:
    validator: Validator
    status: Optional[VoterStatus] = None
    value: int = 0
    identity: Optional[IdentityCheck] = None
    balance: Optional[int] = None
    estimated_steps: Optional[int] = None
    fee: Optional[int] = None
    problem: str = ""
    tx_hash: str = ""
    result: str = ""

    @property
    def sendable(self) -> bool:
        return self.fee is not None and not self.problem


class GovCLI(BlockchainBaseCLI):
    """ICON 거버넌스 CLI"""

    def get_arguments(self, parser: ArgumentParser):
        parser.add_argument('sub_command', nargs='?', choices=['vote', 'apply', 'register', 'list', 'balance', 'validators'],
                            help='"vote": 투표, "apply": 가결된 proposal 적용, "register": 새 proposal 등록, "list": proposal 목록, "balance": 잔액 조회, '
                                 '"validators": 등록된 키의 투표 자격 확인. 생략하면 메뉴에서 고른다.')
        parser.add_argument('--network', choices=list(self.network_configs), default='mainnet',
                            help='네트워크 (default: mainnet)')
        parser.add_argument('--rpc-url', type=str, help='RPC 엔드포인트 URL (네트워크 기본값 대신 사용)')
        parser.add_argument('--validators', type=str,
                            help=f'밸리데이터 키 YAML 경로 (default: ${VALIDATORS_PATH_ENV} 또는 {DEFAULT_VALIDATORS_PATH})')
        parser.add_argument('--address', type=str,
                            help='balance: 조회할 주소들, 쉼표 구분 (주면 밸리데이터 파일 대신 이 주소만 조회)')
        parser.add_argument('--id', type=str, help='proposal ID (생략하면 투표·적용할 수 있는 proposal 목록에서 고른다)')
        parser.add_argument('--vote', choices=list(VOTE_VALUES), help='찬성(agree) / 반대(disagree)')
        parser.add_argument('--names', type=str, help='vote: 투표할 밸리데이터 이름들, 쉼표 구분 (생략하면 체크박스로 고른다) / '
                                 'apply/register: 보낼 밸리데이터 이름 하나')
        parser.add_argument('--file', type=str, help='register: proposal YAML 파일 (생략하면 하나씩 물어본다)')
        parser.add_argument('--type', choices=PROPOSAL_TYPES, help='register: proposal 종류 (--file 없을 때)')
        parser.add_argument('--title', type=str, help='register: 제목')
        parser.add_argument('--description', type=str, help='register: 설명')
        parser.add_argument('--save', type=str, help='register: 만든 proposal을 저장할 YAML 경로')
        parser.add_argument('--print-value', action='store_true', help='register: value만 만들어 보여주고 끝낸다 (키 불필요)')
        # default=None: 옵션이 없을 때와 False를 구분해야 확인 질문을 띄울 수 있다.
        parser.add_argument('-y', '--yes', action='store_true', default=None, help='전송 확인 질문 없이 보내기')
        parser.add_argument('--dry-run', action='store_true', help='점검·서명까지만 하고 보내지 않기')
        parser.add_argument('--step-margin', type=int, default=DEFAULT_STEP_MARGIN_PERCENT,
                            help=f'추정 step에 더할 여유분 %% (default: {DEFAULT_STEP_MARGIN_PERCENT})')
        parser.add_argument('--wait-timeout', type=float, default=60.0, help='트랜잭션 결과 대기 시간(초, default: 60)')
        parser.add_argument('--size', type=int, default=DEFAULT_LIST_SIZE,
                            help=f'list: 가져올 최근 proposal 수 (최대·기본 {MAX_PROPOSAL_PAGE_SIZE})')
        parser.add_argument('-d', '--debug', action='store_true', help='디버그 출력')

    def ask(self, argument: Optional[str], message: str, **options: Any) -> PromptWithArgument:
        return PromptWithArgument(self.args, argument, message, category=PROMPT_CATEGORY, **options)

    def print_banner(self):
        print(generate_banner(app_name="GOV", author="PawnStack Team", version=__version__, font="graffiti"))

    @property
    def network_label(self) -> str:
        return f"{getattr(self.args, 'network', 'mainnet').upper()} (nid {self.get_network_id()})"

    def make_client(self) -> IconRpcClient:
        return IconRpcClient(self.get_rpc_url())

    def load_validators(self) -> List[Validator]:
        validators = load_validators(getattr(self.args, 'validators', None))
        pawn.console.log(f"Loaded {len(validators)} validators")
        return validators

    # ---- 조회 ----

    def print_proposals(self, proposals: List[Proposal], height: int):
        table = Table(title=f"Network proposals - {self.network_label}")
        for column in ("ID", "Title", "Status", "Proposer", "Agree", "Disagree", "No vote", "Ends in (blocks)"):
            table.add_column(column)
        for proposal in proposals:
            remaining = proposal.end_block - height if proposal.accepts_votes(height) else None
            table.add_row(short_id(proposal.id), proposal.title, proposal.status_label, proposal.proposer_name,
                          str(proposal.vote_count("agree")), str(proposal.vote_count("disagree")),
                          str(proposal.vote_count("noVote")), "-" if remaining is None else f"{remaining:,}")
        pawn.console.print(table)

    def print_proposal_detail(self, proposal: Proposal, height: int):
        remaining = proposal.end_block - height
        pawn.console.print(
            f"\n 📜 [bold]{proposal.title}[/bold]  ({proposal.status_label})\n"
            f"    id={proposal.id}\n"
            f"    proposer={proposal.proposer_name}, ends at block {proposal.end_block:,}"
            f" ({remaining:,} blocks left)\n"
            f"    votes: agree={proposal.vote_count('agree')}, disagree={proposal.vote_count('disagree')},"
            f" no vote={proposal.vote_count('noVote')}\n",
            soft_wrap=True,
        )

    async def run_list(self, client: IconRpcClient) -> int:
        size = getattr(self.args, 'size', DEFAULT_LIST_SIZE)
        if size > MAX_PROPOSAL_PAGE_SIZE:
            self.log_warning(f"--size는 최대 {MAX_PROPOSAL_PAGE_SIZE}입니다 (governance 제한). {MAX_PROPOSAL_PAGE_SIZE}로 조회합니다")
            size = MAX_PROPOSAL_PAGE_SIZE
        proposals = await get_proposals(client, size=size)
        self.print_proposals(proposals, await client.get_last_block_height())
        return 0

    def balance_targets(self) -> List[BalanceTarget]:
        raw = getattr(self.args, 'address', None)
        if not raw:
            return [BalanceTarget(v.name, v.address, v.expected_prep) for v in self.load_validators()]
        addresses = [item.strip() for item in raw.split(",") if item.strip()]
        invalid = [address for address in addresses if not EOA_ADDRESS_PATTERN.match(address)]
        if invalid:
            raise PromptValidationError(f"hx로 시작하는 42자 주소가 아닙니다: {', '.join(invalid)}")
        return [BalanceTarget("-", address) for address in addresses]

    async def check_identities(self, client: IconRpcClient, entries: List[tuple]) -> List[IdentityCheck]:
        """entries: (address, getPRep 이름 또는 None, 기대 P-Rep 이름 또는 None)"""
        directory = await load_prep_directory(client)
        return [check_identity(address, owner, expected, directory) for address, owner, expected in entries]

    def print_balances(self, targets: List[BalanceTarget], balances: List[AccountBalance],
                       checks: List[IdentityCheck]):
        table = Table(title=f"Balances (ICX) - {self.network_label}", show_footer=len(balances) > 1)
        totals = {key: sum(getattr(b, key) for b in balances) for key in ("available", "staked", "unstaking", "total")}
        table.add_column("Name", footer="Total")
        table.add_column("Address", no_wrap=True, min_width=ADDRESS_LENGTH)
        table.add_column("P-Rep")
        table.add_column("Check")
        for key, title in (("available", "Available"), ("staked", "Staked"), ("unstaking", "Unstaking"),
                           ("total", "Total")):
            table.add_column(title, justify="right", footer=format_icx(totals[key]))
        for target, balance, check in zip(targets, balances, checks):
            table.add_row(target.name, balance.address, balance.prep_label, check.label, format_icx(balance.available),
                          format_icx(balance.staked), format_icx(balance.unstaking), format_icx(balance.total))
        pawn.console.print(table)

    async def run_balance(self, client: IconRpcClient) -> int:
        targets = self.balance_targets()
        balances = await get_account_balances(client, [target.address for target in targets])
        checks = await self.check_identities(
            client, [(t.address, b.prep_name, t.expected_prep) for t, b in zip(targets, balances)])
        self.print_balances(targets, balances, checks)
        warned = sum(1 for check in checks if not check.ok)
        if warned and not getattr(self.args, 'address', None):
            self.log_warning(f"{warned}개 키가 기대한 P-Rep 소유자 주소가 아닙니다. gov vote에서 이 키들은 보내지 않습니다")
        return 0

    async def validator_identities(self, client: IconRpcClient, validators: List[Validator]) -> List[IdentityCheck]:
        preps = await asyncio.gather(*(get_prep(client, v.address) for v in validators))
        return await self.check_identities(
            client, [(v.address, prep.get("name") if prep else None, v.expected_prep) for v, prep in zip(validators, preps)])

    async def select_proposal(self, client: IconRpcClient) -> Proposal:
        if not getattr(self.args, 'id', None):
            height = await client.get_last_block_height()
            voting = await get_voting_proposals(client, size=MAX_PROPOSAL_PAGE_SIZE, height=height)
            if not voting:
                raise PromptValidationError("투표 중인 proposal이 없습니다")
            self.ask_proposal(voting, "Select the proposal to vote")
        return await get_proposal(client, self.args.id)

    async def select_approved_proposal(self, client: IconRpcClient) -> Proposal:
        if not getattr(self.args, 'id', None):
            approved = await get_approved_proposals(client, size=MAX_PROPOSAL_PAGE_SIZE)
            if not approved:
                raise PromptValidationError("적용할 수 있는(Approved) proposal이 없습니다")
            self.ask_proposal(approved, "Select the proposal to apply")
        return await get_proposal(client, self.args.id)

    def ask_proposal(self, proposals: List[Proposal], message: str) -> None:
        choices = [{"name": f"{p.title}  ({p.status_label}, {short_id(p.id)}, by {p.proposer_name})", "value": p.id}
                   for p in proposals]
        self.ask('id', message).fuzzy(choices=choices)

    async def run_validators(self, client: IconRpcClient) -> int:
        validators = self.load_validators()
        proposal = await get_proposal(client, self.args.id) if getattr(self.args, 'id', None) else None
        checks = await self.validator_identities(client, validators)
        table = Table(title=f"Validators - {self.network_label}")
        for column in ("Name", "Address", "Check", "Balance (ICX)") + (("Vote status",) if proposal else ()):
            table.add_column(column)
        for validator, check in zip(validators, checks):
            row = [validator.name, validator.address, check.label,
                   format_icx(await client.get_balance(validator.address))]
            if proposal:
                row.append(proposal.voter_status(validator.address).value)
            table.add_row(*row)
        if proposal:
            pawn.console.print(f"Proposal: {proposal.title} ({short_id(proposal.id)})")
        pawn.console.print(table)
        return 0

    # ---- 투표·적용 ----

    def select_validators(self, validators: List[Validator]) -> List[Validator]:
        choices = [{"name": f"{v.name}  ({v.address})", "value": v.name, "enabled": True} for v in validators]
        names = self.ask('names', "Select validators to vote with",
                         long_instruction="Space: toggle / Enter: confirm").checkbox(choices=choices)
        by_name = {v.name: v for v in validators}
        unknown = [name for name in names if name not in by_name]
        if unknown:
            raise PromptValidationError(f"등록되지 않은 밸리데이터: {', '.join(unknown)} (등록된 이름: {', '.join(by_name)})")
        return [by_name[name] for name in names]

    def select_applier(self, validators: List[Validator], proposal: Proposal) -> Validator:
        # governance는 투표한 P-Rep의 applyProposal만 받는다("only for voted preps").
        voted = {v.name: v for v in validators if proposal.voter_status(v.address) in VOTED_STATUSES}
        if not voted:
            raise PromptValidationError("이 proposal에 투표한 밸리데이터 키가 없어 적용할 수 없습니다")
        choices = [{"name": f"{v.name}  ({v.address})", "value": v.name} for v in voted.values()]
        name = self.ask('names', "Select the validator to send applyProposal").select(choices=choices)
        if name not in voted:
            raise PromptValidationError(f"투표한 밸리데이터 이름 하나를 지정하세요: {name} (가능한 이름: {', '.join(voted)})")
        return voted[name]

    def build_tx(self, validator: Validator, method: str, params: Dict[str, str], step_limit: Optional[int] = None,
                 value: int = 0):
        return build_call_tx(
            from_address=validator.address,
            to=GOVERNANCE_ADDRESS,
            nid=self.get_network_id(),
            method=method,
            params=params,
            value=hex(value),
            step_limit=hex(step_limit) if step_limit else None,
        )

    def step_limit_for(self, estimated_steps: int) -> int:
        return estimated_steps * (PERCENT + getattr(self.args, 'step_margin', DEFAULT_STEP_MARGIN_PERCENT)) // PERCENT

    async def preflight(self, client: IconRpcClient, proposal: Proposal, method: str, params: Dict[str, str],
                        validators: List[Validator], eligible: Tuple[VoterStatus, ...]) -> List[SendPlan]:
        step_price = await client.get_step_price()
        identities = await self.validator_identities(client, validators)
        plans = []
        for validator, identity in zip(validators, identities):
            plan = SendPlan(validator=validator, status=proposal.voter_status(validator.address), identity=identity)
            plan.balance = await client.get_balance(validator.address)
            if not identity.ok:
                plan.problem = f"지갑 확인 실패: {identity.detail}"
            elif plan.status in eligible:
                try:
                    plan.estimated_steps = await client.estimate_step(self.build_tx(validator, method, params))
                    plan.fee = self.step_limit_for(plan.estimated_steps) * step_price
                    if plan.balance < plan.fee:
                        plan.problem = f"잔액 부족 (필요 {format_icx(plan.fee)} ICX)"
                except IconRpcError as e:
                    plan.problem = f"estimate 실패: {e.message}"
            plans.append(plan)
        return plans

    def print_plans(self, plans: List[SendPlan], action: str, title: str, show_result: bool = False):
        table = Table(title=title)
        columns = ["Name", "Address", "Check", "Status", "Balance (ICX)", "Max fee (ICX)"]
        columns += ["Result", "TxHash"] if show_result else ["Action"]
        for column in columns:
            if column == "Address":
                table.add_column(column, no_wrap=True, min_width=ADDRESS_LENGTH)
            else:
                table.add_column(column, overflow="fold")
        for plan in plans:
            row = [plan.validator.name, plan.validator.address, plan.identity.label if plan.identity else "-",
                   plan.status.value if plan.status else "-", format_icx(plan.balance), format_icx(plan.fee)]
            if show_result:
                row += [plan.result or "-", plan.tx_hash or "-"]
            else:
                row.append(f"[green]{action}[/green]" if plan.sendable else f"[yellow]skip[/yellow] {plan.problem}".strip())
            table.add_row(*row)
        pawn.console.print(table)

    def confirm_send(self, count: int, call_label: str, detail: str) -> bool:
        message = f"Send {count} {call_label} transaction(s) to {self.network_label}?"
        return self.ask('yes', message, default=False, long_instruction=detail).confirm()

    async def send_plan(self, client: IconRpcClient, plan: SendPlan, method: str, params: Dict[str, str]):
        # 상태가 바뀌었을 수 있으니(앞선 표가 반영되면서) 보내기 직전에 다시 추정하고, 시각도 이때 찍는다.
        estimated = await client.estimate_step(self.build_tx(plan.validator, method, params, value=plan.value))
        tx = self.build_tx(plan.validator, method, params, step_limit=self.step_limit_for(estimated),
                           value=plan.value)
        signed = sign(tx, plan.validator.wallet)
        if recover_address(signed) != plan.validator.address:
            raise RuntimeError("서명 검증 실패: 복원한 주소가 from과 다릅니다")
        if getattr(self.args, 'dry_run', False):
            plan.result = "signed (dry-run, not sent)"
            return

        plan.tx_hash = await client.send_transaction(signed)
        pawn.console.log(f"{plan.validator.name}: sent {plan.tx_hash}")
        result = await client.wait_transaction_result(plan.tx_hash, timeout=getattr(self.args, 'wait_timeout', 60.0))
        if result.get("status") == "0x1":
            plan.result = "[green]success[/green]"
        else:
            failure = result.get("failure", {})
            plan.result = f"[red]failed[/red] {failure.get('message', result.get('status'))}"

    async def run_vote(self, client: IconRpcClient) -> int:
        validators = self.load_validators()
        proposal = await self.select_proposal(client)
        height = await client.get_last_block_height()
        self.print_proposal_detail(proposal, height)
        if not proposal.accepts_votes(height):
            raise PromptValidationError(f"투표할 수 있는 proposal이 아닙니다 (status={proposal.status_label}, "
                                        f"end block={proposal.end_block:,}, current={height:,})")

        vote = self.ask('vote', "Agree or disagree?").select(choices=VOTE_CHOICES)
        selected = self.select_validators(validators)

        params = {"id": proposal.id, "vote": VOTE_VALUES[vote]}
        plans = await self.preflight(client, proposal, VOTE_METHOD, params, selected, eligible=(VoterStatus.READY,))
        self.print_plans(plans, f"vote {vote}", title=f"Vote plan - {self.network_label}")
        if not any(plan.sendable for plan in plans):
            pawn.console.log("[yellow]보낼 투표가 없습니다 (모두 이미 투표했거나 지갑 확인·자격·잔액 문제)")
            return 0
        return await self.confirm_and_send(client, proposal.title, plans, VOTE_METHOD, params, action=f"vote {vote}",
                                           call_label=f"{VOTE_METHOD}({vote})", title="Vote result")

    async def run_apply(self, client: IconRpcClient) -> int:
        validators = self.load_validators()
        proposal = await self.select_approved_proposal(client)
        self.print_proposal_detail(proposal, await client.get_last_block_height())
        if not proposal.is_approved:
            raise PromptValidationError(f"적용할 수 있는(Approved) proposal이 아닙니다 (status={proposal.status_label})")

        applier = self.select_applier(validators, proposal)
        params = {"id": proposal.id}
        plans = await self.preflight(client, proposal, APPLY_METHOD, params, [applier], eligible=VOTED_STATUSES)
        self.print_plans(plans, "apply", title=f"Apply plan - {self.network_label}")
        if not plans[0].sendable:
            raise PromptValidationError(f"{applier.name}: 적용할 수 없습니다 - {plans[0].problem}")
        return await self.confirm_and_send(client, proposal.title, plans, APPLY_METHOD, params, action="apply",
                                           call_label=APPLY_METHOD, title="Apply result")

    # ---- 등록 ----

    async def build_draft(self, client: IconRpcClient) -> ProposalDraft:
        path = getattr(self.args, 'file', None)
        if path:
            if getattr(self.args, 'type', None):
                raise PromptValidationError("--type은 --file과 함께 쓸 수 없습니다")
            draft = load_draft(path, getattr(self.args, 'title', None), getattr(self.args, 'description', None))
        elif prompt.is_interactive():
            draft = await ProposalWizard(self.ask, client).build()
        else:
            raise PromptUnavailableError("--file 값이 필요합니다 (터미널이 아니라 물어볼 수 없음)")
        await check_call_targets(client, draft)
        return draft

    def print_draft(self, draft: ProposalDraft):
        options = {"markup": False, "highlight": False, "soft_wrap": True}
        pawn.console.print(f"\n title: {draft.title}\n description: {draft.description}\n", **options)
        pawn.console.print(json.dumps(draft.items, indent=2, ensure_ascii=False), **options)
        pawn.console.print("\nvalue:", **options)
        pawn.console.print(draft.value_hex, **options)

    def offer_save(self, draft: ProposalDraft):
        path = getattr(self.args, 'save', None)
        if not path and not getattr(self.args, 'file', None) and prompt.is_interactive():
            path = self.ask('save', "Save as YAML? (path, empty to skip)",
                            validate=lambda answer: not answer or not Path(answer).expanduser().exists(),
                            invalid_message="이미 있는 파일입니다").text()
        if path:
            pawn.console.log(f"Saved {save_draft(draft, path)}")

    async def select_proposer(self, client: IconRpcClient, validators: List[Validator]) -> Validator:
        # governance는 Main P-Rep의 registerProposal만 받는다.
        preps = await asyncio.gather(*(get_prep(client, v.address) for v in validators))
        mains = {v.name: v for v, prep in zip(validators, preps)
                 if prep and int(prep.get("grade", "-1"), 16) == MAIN_PREP_GRADE}
        if not mains:
            raise PromptValidationError("Main P-Rep 키가 없어 proposal을 등록할 수 없습니다")
        choices = [{"name": f"{v.name}  ({v.address})", "value": v.name} for v in mains.values()]
        name = self.ask('names', "Select the validator to register the proposal").select(choices=choices)
        if name not in mains:
            raise PromptValidationError(f"Main P-Rep 밸리데이터 이름 하나를 지정하세요: {name} (가능한 이름: {', '.join(mains)})")
        return mains[name]

    async def preflight_register(self, client: IconRpcClient, validator: Validator,
                                 params: Dict[str, str]) -> SendPlan:
        identity = (await self.validator_identities(client, [validator]))[0]
        plan = SendPlan(validator=validator, identity=identity, value=PROPOSAL_REGISTRATION_FEE)
        plan.balance = await client.get_balance(validator.address)
        if not identity.ok:
            plan.problem = f"지갑 확인 실패: {identity.detail}"
        elif plan.balance < plan.value:
            plan.problem = f"잔액 부족 (등록비 {format_icx(plan.value)} ICX)"
        else:
            try:
                tx = self.build_tx(validator, REGISTER_METHOD, params, value=plan.value)
                plan.estimated_steps = await client.estimate_step(tx)
                plan.fee = self.step_limit_for(plan.estimated_steps) * await client.get_step_price()
                if plan.balance < plan.value + plan.fee:
                    plan.problem = f"잔액 부족 (필요 {format_icx(plan.value + plan.fee)} ICX)"
            except IconRpcError as e:
                plan.problem = f"estimate 실패: {e.message}"
        return plan

    async def run_register(self, client: IconRpcClient) -> int:
        print_only = getattr(self.args, 'print_value', False)
        validators = [] if print_only else self.load_validators()
        draft = await self.build_draft(client)
        if print_only:
            self.print_draft(draft)
            self.offer_save(draft)
            return 0

        proposer = await self.select_proposer(client, validators)
        plan = await self.preflight_register(client, proposer, draft.params)
        self.print_plans([plan], "register", title=f"Register plan - {self.network_label}")
        self.print_draft(draft)
        self.offer_save(draft)
        max_fee = f", 수수료 최대 {format_icx(plan.fee)} ICX" if plan.fee is not None else ""
        pawn.console.print(f"\n[bold yellow]등록비 {format_icx(PROPOSAL_REGISTRATION_FEE)} ICX 소각 (환불 없음)"
                           f"{max_fee}[/bold yellow]")
        if not plan.sendable:
            raise PromptValidationError(f"{proposer.name}: 등록할 수 없습니다 - {plan.problem}")

        burn = f"{format_icx(PROPOSAL_REGISTRATION_FEE)} ICX will be burned (no refund)"
        code = await self.confirm_and_send(client, f"{draft.title} - {burn}", [plan], REGISTER_METHOD, draft.params,
                                           action="register", call_label=REGISTER_METHOD, title="Register result")
        if plan.tx_hash:
            network = getattr(self.args, 'network', 'mainnet')
            message = (f"Proposal ID: {plan.tx_hash}\nVote: pawns gov vote --network {network} --id {plan.tx_hash}"
                       if code == 0 else
                       f"txHash: {plan.tx_hash}\n다시 보내기 전에 결과를 확인하세요 (중복 전송 시 100 ICX가 또 소각될 수 있음)")
            pawn.console.print(message, markup=False, highlight=False, soft_wrap=True)
        return code

    async def confirm_and_send(self, client: IconRpcClient, detail: str, plans: List[SendPlan], method: str,
                               params: Dict[str, str], action: str, call_label: str, title: str) -> int:
        sendable = [plan for plan in plans if plan.sendable]
        dry_run = getattr(self.args, 'dry_run', False)
        if not dry_run and not self.confirm_send(len(sendable), call_label, detail):
            self.log_warning("전송을 취소했습니다. 아무것도 보내지 않았습니다.")
            return 1

        for plan in sendable:
            try:
                await self.send_plan(client, plan, method, params)
            except TransactionWaitTimeout as e:
                plan.result = f"[yellow]unknown[/yellow] {e} - 다시 보내기 전에 txHash로 결과를 확인하세요"
            except IconRpcError as e:
                if plan.tx_hash:
                    plan.result = f"[yellow]unknown[/yellow] 전송 후 조회 오류({e.message}) - txHash로 결과를 확인하세요"
                else:
                    plan.result = f"[red]failed[/red] {e.message}"
            except Exception as e:
                if plan.tx_hash:
                    plan.result = f"[yellow]unknown[/yellow] 전송 후 오류({type(e).__name__}: {e}) - txHash로 결과를 확인하세요"
                else:
                    plan.result = f"[red]failed[/red] 전송 전 오류 ({type(e).__name__}: {e})"

        self.print_plans(plans, action, title=f"{title} - {self.network_label}{' (dry-run)' if dry_run else ''}",
                         show_result=True)
        if dry_run:
            pawn.console.log("[yellow]dry-run: 서명까지만 했고 아무것도 보내지 않았습니다")
        succeeded = all("success" in plan.result or "dry-run" in plan.result for plan in sendable)
        return 0 if succeeded else 1

    async def run_async(self) -> int:
        if getattr(self.args, 'debug', False):
            pawn.set(PAWN_DEBUG=True)
        self.print_banner()
        if not self.check_dependencies():
            return 1

        client = self.make_client()
        try:
            sub_command = self.ask('sub_command', "What do you want to do?", show_argument=False,
                                   max_height="40%").fuzzy(choices=SUB_COMMAND_CHOICES)
            pawn.console.log(f"Governance {sub_command} - {self.network_label}, {client.url}")
            if sub_command == 'list':
                return await self.run_list(client)
            if sub_command == 'balance':
                return await self.run_balance(client)
            if sub_command == 'validators':
                return await self.run_validators(client)
            if sub_command == 'register':
                return await self.run_register(client)
            if sub_command == 'apply':
                return await self.run_apply(client)
            return await self.run_vote(client)
        except (ValidatorsFileError, ProposalFileError, PromptUnavailableError, PromptValidationError, IconRpcError) as e:
            # 키가 담긴 지역 변수가 디버그 traceback(show_locals)에 찍히지 않도록 여기서 끝낸다.
            self.log_error(str(e))
            return 1
        except Exception as e:
            self.log_error(f"{type(e).__name__}: {e}")
            if pawn.get('PAWN_DEBUG'):
                # show_locals 없이 출력: 지역 변수에 YAML 원문(평문 키)이 있을 수 있다.
                pawn.console.print(traceback.format_exc(), markup=False, highlight=False)
            return 1


def get_arguments(parser: ArgumentParser):
    GovCLI().get_arguments(parser)


def main():
    return GovCLI().main()

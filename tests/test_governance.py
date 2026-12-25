import os
import unittest
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, List
from unittest.mock import patch

from pawnstack.blockchain import load_wallet_key
from pawnstack.blockchain.governance import GOVERNANCE_ADDRESS, Proposal, VoterStatus
from pawnstack.blockchain.icon_rpc import IconRpcClient, IconRpcError, TransactionWaitTimeout, to_debug_url
from pawnstack.blockchain.proposal import (
    PROPOSAL_REGISTRATION_FEE,
    ProposalDraft,
    ProposalFileError,
    load_draft,
    save_draft,
)
from pawnstack.blockchain.transaction import build_call_tx, recover_address, serialize, sign, tx_hash
from pawnstack.blockchain.validators import ValidatorsFileError, load_validators
from pawnstack.cli.gov import GovCLI
from pawnstack.input.prompt import PromptWithArgument

# 일회용 테스트 키들. 실제 자산과 무관하다.
KEY_A = "a" * 64
KEY_B = "b" * 64
KEY_C = "c" * 64
PROPOSAL_ID = "0x05c2d10c6b24b259ab87b2f9cabcaaa08b30c430a7785d4ab195df5ff3565bf5"
FIXED_TIMESTAMP = "0x5f1d2b3c4d5e6"
# legacy pawnlib IcxSigner.sign_tx로 같은 키·같은 tx를 서명해 얻은 값 (바이트 단위 호환 확인용).
LEGACY_TX_HASH = "1be65d26809e9c43b7483f5c9d2ba7c8f8dabe983bc03cae5f3bf339ed7462d3"
LEGACY_SIGNATURE = "ofoS6m8ldMFbsYYlS3y//8mUcDMAXC92urCveAwZ9KBSILrGDTJaxFqxAO0rrz2n0hsWKx8FfNRJpyp0UdGd4QE="
STEP_PRICE = 12_500_000_000
ESTIMATED_STEPS = 638_000
ENOUGH_BALANCE = 10 ** 18
OWNER_ONLY = 0o600


def vote_tx(wallet):
    return build_call_tx(wallet.address, GOVERNANCE_ADDRESS, "0x1", "voteProposal",
                         {"id": PROPOSAL_ID, "vote": "0x1"}, step_limit="0xa0000", timestamp=FIXED_TIMESTAMP)


class TestTransactionSigning(unittest.TestCase):
    def setUp(self):
        self.wallet = load_wallet_key(KEY_A)

    def test_matches_legacy_vector(self):
        tx = vote_tx(self.wallet)
        self.assertEqual(tx_hash(tx).hex(), LEGACY_TX_HASH)
        self.assertEqual(sign(tx, self.wallet)["signature"], LEGACY_SIGNATURE)

    def test_matches_legacy_implementation_with_escapes(self):
        try:
            from pawnlib.utils import icx_signer as legacy
        except ImportError:
            self.skipTest("legacy pawnlib not installed")
        tx = vote_tx(self.wallet)
        tx["data"]["params"].update(memo="a.b{c}[d]\\e", empty=None, items=["x.y", {"k": "v"}])
        legacy_signed = legacy.IcxSigner(data=KEY_A).sign_tx({"params": dict(tx)})["params"]
        self.assertEqual(legacy.serialize(tx), serialize(tx))
        self.assertEqual(legacy_signed["signature"], sign(tx, self.wallet)["signature"])

    def test_recovered_address_is_sender(self):
        self.assertEqual(recover_address(sign(vote_tx(self.wallet), self.wallet)), self.wallet.address)

    def test_signature_excluded_from_hash(self):
        tx = vote_tx(self.wallet)
        self.assertEqual(tx_hash(sign(tx, self.wallet)), tx_hash(tx))

    def test_refuses_foreign_from(self):
        with self.assertRaises(ValueError):
            sign(vote_tx(load_wallet_key(KEY_B)), self.wallet)


class TestValidatorsFile(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = Path(self.tmp.name) / "validators.yaml"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text: str, mode: int = OWNER_ONLY) -> Path:
        self.path.write_text(text)
        os.chmod(self.path, mode)
        return self.path

    def test_loads_named_validators(self):
        address = load_wallet_key(KEY_A).address
        self.write(f'validators:\n  - name: v1\n    private_key: "0x{KEY_A}"\n    address: {address}\n'
                   f'  - name: v2\n    private_key: "{KEY_B}"\n')
        validators = load_validators(self.path)
        self.assertEqual([v.name for v in validators], ["v1", "v2"])
        self.assertEqual(validators[0].address, address)

    def test_prep_field_is_optional(self):
        self.write(f'validators:\n  - name: v1\n    private_key: "{KEY_A}"\n    prep: " ICON Foundation "\n'
                   f'  - name: v2\n    private_key: "{KEY_B}"\n')
        self.assertEqual([v.expected_prep for v in load_validators(self.path)], ["ICON Foundation", None])

    def test_unquoted_hex_key_keeps_leading_zeros(self):
        key = "00" + "1" * 62
        self.write(f"validators:\n  - name: v1\n    private_key: 0x{key}\n")
        self.assertEqual(load_validators(self.path)[0].wallet, load_wallet_key(key))

    def test_rejects_loose_permissions(self):
        self.write(f'validators:\n  - name: v1\n    private_key: "{KEY_A}"\n', mode=0o644)
        with self.assertRaisesRegex(ValidatorsFileError, "chmod 600"):
            load_validators(self.path)

    def test_address_mismatch(self):
        self.write(f'validators:\n  - name: v1\n    private_key: "{KEY_A}"\n    address: hx{"0" * 40}\n')
        with self.assertRaisesRegex(ValidatorsFileError, "v1: address"):
            load_validators(self.path)

    def test_duplicate_key_and_name(self):
        self.write(f'validators:\n  - name: v1\n    private_key: "{KEY_A}"\n  - name: v2\n    private_key: "{KEY_A}"\n')
        with self.assertRaisesRegex(ValidatorsFileError, "중복"):
            load_validators(self.path)
        self.write(f'validators:\n  - name: v1\n    private_key: "{KEY_A}"\n  - name: v1\n    private_key: "{KEY_B}"\n')
        with self.assertRaisesRegex(ValidatorsFileError, "중복"):
            load_validators(self.path)

    def test_error_never_contains_key(self):
        bad_key = "f" * 63
        self.write(f'validators:\n  - name: v1\n    private_key: "{bad_key}"\n')
        with self.assertRaises(ValidatorsFileError) as ctx:
            load_validators(self.path)
        self.assertNotIn(bad_key, str(ctx.exception))

    def test_missing_file(self):
        with self.assertRaisesRegex(ValidatorsFileError, "없습니다"):
            load_validators(Path(self.tmp.name) / "none.yaml")


def make_proposal(no_vote: List[str], agree: List[str] = (), status: str = "0x0",
                  end_block: str = "0x64") -> Proposal:
    return Proposal.from_result({
        "id": PROPOSAL_ID, "status": status, "proposerName": "P", "startBlockHeight": "0x1", "endBlockHeight": end_block,
        "contents": {"title": "Test proposal", "description": "d"},
        "vote": {
            "agree": {"count": hex(len(agree)), "list": [{"address": a} for a in agree]},
            "disagree": {"count": "0x0", "list": []},
            "noVote": {"count": hex(len(no_vote)), "list": list(no_vote)},
        },
    })


class TestProposal(unittest.TestCase):
    def test_voter_status(self):
        proposal = make_proposal(no_vote=["hxa"], agree=["hxb"])
        self.assertEqual(proposal.voter_status("hxa"), VoterStatus.READY)
        self.assertEqual(proposal.voter_status("hxb"), VoterStatus.AGREED)
        self.assertEqual(proposal.voter_status("hxc"), VoterStatus.NOT_ELIGIBLE)

    def test_vote_count_without_count_field(self):
        raw = make_proposal(no_vote=["hxa", "hxb"], agree=["hxc"]).raw
        for votes in raw["vote"].values():
            votes.pop("count")
        proposal = Proposal.from_result(raw)
        self.assertEqual((proposal.vote_count("agree"), proposal.vote_count("noVote")), (1, 2))


class FakeClient:
    """메인넷에 보내지 않고 RPC 응답을 흉내 낸다. 보낸 서명 tx는 sent에 쌓인다."""

    url = "https://example.invalid/api/v3"

    def __init__(self, proposal: Proposal, balances: Dict[str, int] = None, results: Dict[str, Any] = None,
                 preps: Dict[str, str] = None, nodes: Dict[str, str] = None, mains: Dict[str, str] = None):
        self.proposal = proposal
        self.balances = balances or {}
        self.results = results or {}
        # preps: 소유자 주소 -> P-Rep 이름. None이면 proposal의 투표 대상 전원을 P-Rep로 본다.
        if preps is None:
            voters = proposal.raw["vote"]["noVote"]["list"] + [v["address"] for v in proposal.raw["vote"]["agree"]["list"]]
            preps = {address: f"PRep-{address[2:8]}" for address in voters}
        self.preps = preps
        self.nodes = nodes or {}
        self.mains = mains or {}
        self.sent: List[Dict[str, Any]] = []

    async def get_step_price(self):
        return STEP_PRICE

    async def get_balance(self, address):
        return self.balances.get(address, ENOUGH_BALANCE)

    async def get_last_block_height(self):
        return 10

    async def estimate_step(self, tx):
        return ESTIMATED_STEPS

    async def call(self, to, method, params=None):
        if method == "getPRep":
            if params["address"] not in self.preps:
                raise IconRpcError(-30007, "SCOREError(-30007): E0007:Failed to get PRep", "icx_call")
            return {"name": self.preps[params["address"]], "grade": "0x0"}
        if method == "getMainPReps":
            return {"preps": [{"address": address, "name": name} for address, name in self.mains.items()]}
        if method == "getPReps":
            owners = {name: owner for owner, name in self.preps.items()}
            return {"preps": [{"name": name, "address": owners.get(name, "hx" + "e" * 40), "nodeAddress": node}
                              for node, name in self.nodes.items()]}
        if method == "getProposal":
            return self.proposal.raw
        if method == "getProposals":
            finished = make_proposal(no_vote=[], status="0x1").raw | {"id": "0x" + "f" * 64}
            return {"proposals": [finished, self.proposal.raw]}
        raise AssertionError(method)

    async def send_transaction(self, signed):
        self.sent.append(signed)
        return f"0x{len(self.sent):064x}"

    async def wait_transaction_result(self, tx_hash, timeout):
        outcome = self.results.get(tx_hash, {"status": "0x1"})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class TestGovVote(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = Path(self.tmp.name) / "validators.yaml"
        self.wallets = {name: load_wallet_key(key) for name, key in (("v1", KEY_A), ("v2", KEY_B), ("v3", KEY_C))}
        self.path.write_text("validators:\n" + "".join(
            f'  - name: {name}\n    private_key: "{key}"\n' for name, key in (("v1", KEY_A), ("v2", KEY_B), ("v3", KEY_C))
        ))
        os.chmod(self.path, OWNER_ONLY)
        self.banner = patch.object(GovCLI, "print_banner")
        self.banner.start()

    def tearDown(self):
        self.banner.stop()
        self.tmp.cleanup()

    def run_vote(self, client: FakeClient, interactive: bool = False, answers=(), **kwargs) -> GovCLI:
        args = dict(sub_command="vote", network="mainnet", rpc_url=None, validators=str(self.path), id=PROPOSAL_ID,
                    vote="agree", names=None, yes=None, dry_run=False, step_margin=20, wait_timeout=1.0,
                    size=10, debug=False)
        args.update(kwargs)
        cli = GovCLI(Namespace(**args))
        queue = list(answers)
        with patch.object(GovCLI, "make_client", return_value=client), \
                patch("pawnstack.input.prompt.is_interactive", return_value=interactive), \
                patch.object(PromptWithArgument, "_ask", lambda prompt, kind, **options: queue.pop(0)):
            cli.exit_code = cli.run()
        self.assertEqual(queue, [], "unanswered prompts")
        return cli

    def addresses(self, *names):
        return [self.wallets[name].address for name in names]

    def test_yes_sends_signed_votes_for_ready_validators_only(self):
        proposal = make_proposal(no_vote=self.addresses("v1", "v2"), agree=self.addresses("v3"))
        client = FakeClient(proposal)
        cli = self.run_vote(client, yes=True)
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual([tx["from"] for tx in client.sent], self.addresses("v1", "v2"))
        for tx in client.sent:
            self.assertEqual(recover_address(tx), tx["from"])
            self.assertEqual(tx["nid"], "0x1")
            self.assertEqual(tx["to"], GOVERNANCE_ADDRESS)
            self.assertEqual(tx["data"], {"method": "voteProposal", "params": {"id": PROPOSAL_ID, "vote": "0x1"}})
            self.assertEqual(int(tx["stepLimit"], 16), ESTIMATED_STEPS * 120 // 100)

    def test_non_interactive_without_yes_sends_nothing(self):
        client = FakeClient(make_proposal(no_vote=self.addresses("v1", "v2", "v3")))
        cli = self.run_vote(client)
        self.assertEqual(cli.exit_code, 1)
        self.assertEqual(client.sent, [])

    def test_interactive_decline_sends_nothing(self):
        client = FakeClient(make_proposal(no_vote=self.addresses("v1", "v2", "v3")))
        cli = self.run_vote(client, interactive=True, answers=[["v1", "v2", "v3"], False])
        self.assertEqual(cli.exit_code, 1)
        self.assertEqual(client.sent, [])

    def test_dry_run_signs_but_does_not_send(self):
        client = FakeClient(make_proposal(no_vote=self.addresses("v1", "v2", "v3")))
        cli = self.run_vote(client, dry_run=True)
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual(client.sent, [])

    def test_selected_names_only(self):
        client = FakeClient(make_proposal(no_vote=self.addresses("v1", "v2", "v3")))
        self.run_vote(client, yes=True, names="v2")
        self.assertEqual([tx["from"] for tx in client.sent], self.addresses("v2"))

    def test_unknown_name_fails_before_sending(self):
        client = FakeClient(make_proposal(no_vote=self.addresses("v1")))
        self.assertEqual(self.run_vote(client, yes=True, names="nope").exit_code, 1)
        self.assertEqual(client.sent, [])

    def test_insufficient_balance_is_skipped(self):
        client = FakeClient(make_proposal(no_vote=self.addresses("v1", "v2")), balances={self.wallets["v1"].address: 1})
        self.run_vote(client, yes=True)
        self.assertEqual([tx["from"] for tx in client.sent], self.addresses("v2"))

    def test_timeout_is_unknown_and_continues(self):
        first_hash = f"0x{1:064x}"
        client = FakeClient(make_proposal(no_vote=self.addresses("v1", "v2")),
                            results={first_hash: TransactionWaitTimeout(first_hash, 1)})
        cli = self.run_vote(client, yes=True)
        self.assertEqual(cli.exit_code, 1)
        self.assertEqual(len(client.sent), 2)

    def test_rpc_error_after_send_is_unknown_and_continues(self):
        first_hash = f"0x{1:064x}"
        client = FakeClient(make_proposal(no_vote=self.addresses("v1", "v2")),
                            results={first_hash: IconRpcError(None, "HTTP 502", "icx_getTransactionResult")})
        with patch.object(GovCLI, "print_plans") as print_plans:
            cli = self.run_vote(client, yes=True)
        plans = print_plans.call_args_list[-1].args[0]
        self.assertEqual(cli.exit_code, 1)
        self.assertEqual(len(client.sent), 2)
        self.assertIn("unknown", plans[0].result)
        self.assertIn("success", plans[1].result)

    def write_validators(self, entries):
        self.path.write_text("validators:\n" + "".join(
            f'  - name: {name}\n    private_key: "{key}"\n' + (f"    prep: {prep}\n" if prep else "")
            for name, key, prep in entries))
        os.chmod(self.path, OWNER_ONLY)

    def test_identity_problems_block_sending(self):
        v1, v2, v3 = self.addresses("v1", "v2", "v3")
        self.write_validators([("v1", KEY_A, "Alpha"), ("v2", KEY_B, "Beta"), ("v3", KEY_C, "Gamma")])
        client = FakeClient(make_proposal(no_vote=[v1, v2, v3]),
                            preps={v1: "Alpha", v2: "Wrong"}, nodes={v3: "Gamma"})
        with patch.object(GovCLI, "print_plans") as print_plans:
            cli = self.run_vote(client, yes=True)
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual([tx["from"] for tx in client.sent], [v1])
        plans = print_plans.call_args_list[0].args[0]
        self.assertEqual([plan.identity.status.value for plan in plans], ["match", "other P-Rep", "node address"])
        self.assertIn("기대 Beta, 실제 Wrong", plans[1].problem)

    def test_main_prep_without_prep_field_is_verified(self):
        v1, v2 = self.addresses("v1", "v2")
        self.write_validators([("v1", KEY_A, None), ("v2", KEY_B, None)])
        client = FakeClient(make_proposal(no_vote=[v1, v2]), preps={v1: "Alpha", v2: "Beta"}, mains={v1: "Alpha"})
        with patch.object(GovCLI, "print_plans") as print_plans:
            self.run_vote(client, yes=True)
        plans = print_plans.call_args_list[0].args[0]
        self.assertEqual([plan.identity.status.value for plan in plans], ["main P-Rep", "unverified"])
        self.assertEqual(len(client.sent), 2)

    def test_prep_name_compare_ignores_case_and_spaces(self):
        v1 = self.addresses("v1")[0]
        self.write_validators([("v1", KEY_A, "icon foundation ")])
        client = FakeClient(make_proposal(no_vote=[v1]), preps={v1: "ICON Foundation"})
        self.run_vote(client, yes=True)
        self.assertEqual(len(client.sent), 1)

    def test_not_voting_proposal_is_refused(self):
        client = FakeClient(make_proposal(no_vote=self.addresses("v1"), status="0x1"))
        self.assertEqual(self.run_vote(client, yes=True).exit_code, 1)
        self.assertEqual(client.sent, [])

    def test_approved_proposal_accepts_remaining_votes_until_end_block(self):
        proposal = make_proposal(no_vote=self.addresses("v1"), agree=self.addresses("v2", "v3"), status="0x4")
        client = FakeClient(proposal)
        cli = self.run_vote(client, interactive=True, id=None, vote=None,
                            answers=[PROPOSAL_ID, "agree", ["v1", "v2", "v3"], True])
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual([tx["from"] for tx in client.sent], self.addresses("v1"))

    def test_approved_proposal_after_end_block_is_refused(self):
        client = FakeClient(make_proposal(no_vote=self.addresses("v1"), status="0x4", end_block="0x9"))
        for proposal_id in (PROPOSAL_ID, None):
            self.assertEqual(self.run_vote(client, yes=True, id=proposal_id).exit_code, 1)
        self.assertEqual(client.sent, [])

    def test_picker_offers_only_voting_proposals(self):
        offered = []

        def answer(prompt, kind, **options):
            offered.extend(choice["value"] for choice in options["choices"])
            return PROPOSAL_ID

        cli = GovCLI(Namespace(id=None, network="mainnet", rpc_url=None))
        client = FakeClient(make_proposal(no_vote=[]))
        with patch("pawnstack.input.prompt.is_interactive", return_value=True), \
                patch.object(PromptWithArgument, "_ask", answer):
            import asyncio
            asyncio.run(cli.select_proposal(client))
        self.assertEqual(offered, [PROPOSAL_ID])

    def run_apply(self, client: FakeClient, **kwargs) -> GovCLI:
        return self.run_vote(client, **{"sub_command": "apply", "vote": None, **kwargs})

    def test_apply_sends_one_transaction_from_voted_validator(self):
        client = FakeClient(make_proposal(no_vote=self.addresses("v3"), agree=self.addresses("v1", "v2"), status="0x4"))
        cli = self.run_apply(client, interactive=True, id=None, answers=[PROPOSAL_ID, "v2", True])
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual([tx["from"] for tx in client.sent], self.addresses("v2"))
        self.assertEqual(client.sent[0]["data"], {"method": "applyProposal", "params": {"id": PROPOSAL_ID}})

    def test_apply_dry_run_and_decline_send_nothing(self):
        client = FakeClient(make_proposal(no_vote=[], agree=self.addresses("v1"), status="0x4"))
        self.assertEqual(self.run_apply(client, names="v1", dry_run=True).exit_code, 0)
        self.assertEqual(self.run_apply(client, names="v1", interactive=True, answers=[False]).exit_code, 1)
        self.assertEqual(client.sent, [])

    def test_apply_refuses_unapproved_proposal_and_unusable_validator(self):
        voted = self.addresses("v1", "v2")
        for status, names in (("0x0", "v1"), ("0x1", "v1"), ("0x4", "v3"), ("0x4", "v1,v2"), ("0x4", None)):
            with self.subTest(status=status, names=names):
                client = FakeClient(make_proposal(no_vote=self.addresses("v3"), agree=voted, status=status))
                self.assertEqual(self.run_apply(client, yes=True, names=names).exit_code, 1)
                self.assertEqual(client.sent, [])

    def test_apply_with_insufficient_balance_fails(self):
        client = FakeClient(make_proposal(no_vote=[], agree=self.addresses("v1"), status="0x4"),
                            balances={self.wallets["v1"].address: 1})
        self.assertEqual(self.run_apply(client, yes=True, names="v1").exit_code, 1)
        self.assertEqual(client.sent, [])

    def test_interactive_full_flow(self):
        client = FakeClient(make_proposal(no_vote=self.addresses("v1", "v2", "v3")))
        cli = self.run_vote(client, interactive=True, id=None, vote=None,
                            answers=[PROPOSAL_ID, "disagree", ["v1", "v3"], True])
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual([tx["from"] for tx in client.sent], self.addresses("v1", "v3"))
        self.assertTrue(all(tx["data"]["params"]["vote"] == "0x0" for tx in client.sent))


# 메인넷 tx 0x05c2d10c…의 registerProposal value (바이트 단위 일치 확인용).
UNBLOCK_VALUE = (
    "0x5b7b226e616d65223a202263616c6c222c202276616c7565223a207b22746f223a20226378303030303030303030303030303030"
    "30303030303030303030303030303030303030303030303030222c20226d6574686f64223a2022756e626c6f636b4163636f756e74"
    "222c2022706172616d73223a205b7b2274797065223a202241646472657373222c202276616c7565223a20226878383365303264"
    "33313334316336323539386230303165313937366633303730626631656534613766227d5d7d7d5d"
)
BLOCKED = "hx83e02d31341c62598b001e1976f3070bf1ee4a7f"
CHAIN = "cx" + "0" * 40


def unblock_item(method: str = "unblockAccount"):
    return {"name": "call", "value": {"to": CHAIN, "method": method,
                                      "params": [{"type": "Address", "value": BLOCKED}]}}


class TestProposalDraft(unittest.TestCase):
    def test_value_matches_mainnet_bytes(self):
        self.assertEqual(ProposalDraft("t", "d", [unblock_item()]).value_hex, UNBLOCK_VALUE)

    def test_save_and_load_keep_strings_and_never_overwrite(self):
        draft = ProposalDraft("제목", "d", [{"name": "revision", "value": {"revision": "0x1e"}}])
        with TemporaryDirectory() as tmp:
            path = save_draft(draft, Path(tmp) / "p.yaml")
            self.assertEqual(load_draft(path), draft)
            with self.assertRaises(ProposalFileError):
                save_draft(draft, path)

    def test_rejects_malformed_items(self):
        for items in ([], [{"name": "text"}], [{"name": "call", "value": {"to": CHAIN}}]):
            with self.subTest(items=items), self.assertRaises(ProposalFileError):
                ProposalDraft("t", "d", items)


class RegisterClient(FakeClient):
    grade = "0x0"

    async def request(self, method, params=None):
        return [{"type": "function", "name": "unblockAccount", "inputs": [{"name": "address", "type": "Address"}]}]

    async def call(self, to, method, params=None):
        if method == "getRevision":
            return "0x1d"
        result = await super().call(to, method, params)
        return {**result, "grade": self.grade} if method == "getPRep" else result


class TestGovRegister(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = Path(self.tmp.name) / "validators.yaml"
        self.path.write_text(f'validators:\n  - name: v1\n    private_key: "{KEY_A}"\n')
        os.chmod(self.path, OWNER_ONLY)
        self.wallet = load_wallet_key(KEY_A)
        self.file = save_draft(ProposalDraft("Unblock", "Unblock", [unblock_item()]), Path(self.tmp.name) / "p.yaml")
        self.banner = patch.object(GovCLI, "print_banner")
        self.banner.start()

    def tearDown(self):
        self.banner.stop()
        self.tmp.cleanup()

    def client(self, **kwargs) -> RegisterClient:
        kwargs.setdefault("balances", {self.wallet.address: 2 * PROPOSAL_REGISTRATION_FEE})
        return RegisterClient(make_proposal(no_vote=[self.wallet.address]), **kwargs)

    def run_register(self, client, interactive: bool = False, answers=(), **kwargs) -> int:
        args = dict(sub_command="register", network="mainnet", rpc_url=None, validators=str(self.path),
                    file=str(self.file), type=None, title=None, description=None, save=None, print_value=False,
                    names="v1", yes=None, dry_run=False, step_margin=20, wait_timeout=1.0, debug=False)
        args.update(kwargs)
        queue = list(answers)
        with patch.object(GovCLI, "make_client", return_value=client), \
                patch("pawnstack.input.prompt.is_interactive", return_value=interactive), \
                patch.object(PromptWithArgument, "_ask", lambda prompt, kind, **options: queue.pop(0)):
            code = GovCLI(Namespace(**args)).run()
        self.assertEqual(queue, [], "unanswered prompts")
        return code

    def test_sends_fee_and_value_from_file(self):
        client = self.client()
        self.assertEqual(self.run_register(client, yes=True), 0)
        tx = client.sent[0]
        self.assertEqual(int(tx["value"], 16), PROPOSAL_REGISTRATION_FEE)
        self.assertEqual(tx["data"], {"method": "registerProposal",
                                      "params": {"title": "Unblock", "description": "Unblock", "value": UNBLOCK_VALUE}})
        self.assertEqual(recover_address(tx), self.wallet.address)

    def test_sends_nothing_without_confirmation_or_on_dry_run(self):
        client = self.client()
        self.assertEqual(self.run_register(client), 1)
        self.assertEqual(self.run_register(client, interactive=True, answers=[False]), 1)
        self.assertEqual(self.run_register(client, dry_run=True), 0)
        self.assertEqual(client.sent, [])

    def test_refuses_unknown_method_low_balance_and_non_prep(self):
        bad = save_draft(ProposalDraft("t", "d", [unblock_item("nope")]), Path(self.tmp.name) / "bad.yaml")
        cases = (
            (self.client(), {"file": str(bad)}),
            (self.client(balances={self.wallet.address: PROPOSAL_REGISTRATION_FEE}), {}),
            (self.client(preps={}), {}),
        )
        for client, options in cases:
            with self.subTest(options=options):
                self.assertEqual(self.run_register(client, yes=True, **options), 1)
                self.assertEqual(client.sent, [])

    def test_refuses_wrong_params_and_sub_prep(self):
        address = {"type": "Address", "value": BLOCKED}
        for params in ([], [{"type": "str", "value": "x"}], [address, address]):
            item = unblock_item()
            item["value"]["params"] = params
            path = Path(self.tmp.name) / f"p{len(params)}{params[:1] and params[0]['type']}.yaml"
            client = self.client()
            with self.subTest(params=params):
                save_draft(ProposalDraft("t", "d", [item]), path)
                self.assertEqual(self.run_register(client, yes=True, file=str(path)), 1)
                self.assertEqual(client.sent, [])
        client = self.client()
        client.grade = "0x1"
        self.assertEqual(self.run_register(client, yes=True), 1)
        self.assertEqual(client.sent, [])

    def test_interactive_wizard_builds_call_and_saves(self):
        client = self.client()
        saved = Path(self.tmp.name) / "saved.yaml"
        answers = ["call", "Unblock", "Unblock", CHAIN, "unblockAccount", BLOCKED, False, "v1", str(saved), True]
        code = self.run_register(client, interactive=True, answers=answers, file=None, names=None)
        self.assertEqual(code, 0)
        self.assertEqual(client.sent[0]["data"]["params"]["value"], UNBLOCK_VALUE)
        self.assertEqual(load_draft(saved).value_hex, UNBLOCK_VALUE)

    def test_print_value_needs_no_keys(self):
        client = self.client()
        answers = ["revision", "R30", "R30", "30", False, ""]
        code = self.run_register(client, interactive=True, answers=answers, file=None, print_value=True,
                                 validators=str(Path(self.tmp.name) / "none.yaml"))
        self.assertEqual((code, client.sent), (0, []))

    def test_non_interactive_requires_file(self):
        self.assertEqual(self.run_register(self.client(), file=None), 1)


class TestProposalWizard(unittest.TestCase):
    def run_wizard(self, method: str, spec, answers):
        from pawnstack.blockchain.proposal_wizard import ProposalWizard

        def ask(argument, message, **options):
            return PromptWithArgument(Namespace(), argument, message, **options)

        def answer(prompt, kind, **options):
            value = queue.pop(0)
            validate = prompt.options.get("validate")
            if validate:
                self.assertTrue(validate(value), value)
            return value

        queue = list(answers)
        client = RegisterClient(make_proposal(no_vote=[]))

        async def get_api(method_name, params=None):
            return [{"type": "function", "name": method, "inputs": spec}]

        client.request = get_api
        with patch("pawnstack.input.prompt.is_interactive", return_value=True), \
                patch.object(PromptWithArgument, "_ask", answer):
            import asyncio
            wizard = ProposalWizard(ask, client)
            item_type = "call" if spec is not None else method
            item = asyncio.run(wizard.build_item(item_type, "d"))
        self.assertEqual(queue, [])
        return item["value"]

    def test_call_params_are_converted_by_type(self):
        fields = [{"name": "address", "type": "Address"}]
        spec = [{"name": "yn", "type": "bool"}, {"name": "ids", "type": "[]int"},
                {"name": "who", "type": "[]struct", "fields": fields},
                {"name": "n", "type": "int"}, {"name": "memo", "type": "str", "default": None}]
        value = self.run_wizard("m", spec, [CHAIN, "m", "0x1", "1, 2", f'[{{"address": "{BLOCKED}"}}]', "10", ""])
        self.assertEqual(value["params"], [
            {"type": "bool", "value": "0x1"},
            {"type": "[]int", "value": ["0x1", "0x2"]},
            {"type": "[]struct", "value": [{"address": BLOCKED}], "fields": {"address": "Address"}},
            {"type": "int", "value": "0xa"},
        ])

    def test_step_price_and_text(self):
        self.assertEqual(self.run_wizard("stepPrice", None, [str(STEP_PRICE)]), {"stepPrice": hex(STEP_PRICE)})
        self.assertEqual(self.run_wizard("text", None, ["hello"]), {"text": "hello"})

    def test_input_validators_reject_bad_values(self):
        from pawnstack.blockchain.proposal_wizard import is_scalar, is_struct_json

        for type_name, text in (("int", "x"), ("Address", "hx1"), ("bytes", "0x1")):
            self.assertFalse(is_scalar(type_name, text))
        self.assertFalse(is_struct_json("struct", "[]"))
        self.assertFalse(is_struct_json("[]struct", "{"))


class FakeHttp:
    def __init__(self, bodies):
        self.bodies = list(bodies)
        self.urls = []

    async def post(self, url, json=None, headers=None):
        self.urls.append(url)
        body = self.bodies.pop(0)
        return type("Response", (), {"status_code": 200, "json": lambda _self: body})()


class TestIconRpcClient(unittest.IsolatedAsyncioTestCase):
    async def test_wait_until_result(self):
        http = FakeHttp([{"error": {"code": -31002, "message": "Pending"}}, {"result": {"status": "0x1"}}])
        client = IconRpcClient("https://example.invalid/api/v3", http_client=http)
        result = await client.wait_transaction_result("0xabc", timeout=5, interval=0)
        self.assertEqual(result, {"status": "0x1"})

    async def test_wait_timeout(self):
        http = FakeHttp([{"error": {"code": -31004, "message": "NotFound"}}] * 3)
        client = IconRpcClient("https://example.invalid/api/v3", http_client=http)
        with self.assertRaises(TransactionWaitTimeout):
            await client.wait_transaction_result("0xabc", timeout=0, interval=0)

    async def test_other_error_raises(self):
        http = FakeHttp([{"error": {"code": -32600, "message": "bad"}}])
        client = IconRpcClient("https://example.invalid/api/v3", http_client=http)
        with self.assertRaises(IconRpcError):
            await client.wait_transaction_result("0xabc", timeout=5, interval=0)

    async def test_estimate_uses_debug_endpoint_without_step_limit(self):
        http = FakeHttp([{"result": "0x10"}])
        client = IconRpcClient("https://example.invalid/api/v3", http_client=http)
        self.assertEqual(await client.estimate_step({"stepLimit": "0x1", "from": "hx"}), 16)
        self.assertEqual(http.urls, ["https://example.invalid/api/v3d"])

    def test_debug_url(self):
        self.assertEqual(to_debug_url("https://ctz.solidwallet.io/api/v3"), "https://ctz.solidwallet.io/api/v3d")


if __name__ == "__main__":
    unittest.main()


class FakeAccountClient:
    """잔액 조회용 RPC 응답 흉내. P-Rep가 아닌 주소는 메인넷처럼 -30007 에러를 낸다."""

    url = "https://example.invalid/api/v3"

    def __init__(self, accounts):
        self.accounts = accounts

    async def get_balance(self, address):
        return self.accounts[address]["available"]

    node = "hx" + "9" * 40

    async def call(self, to, method, params=None):
        if method == "getPReps":
            return await self.call_chain(method)
        if method == "getMainPReps":
            return {"preps": [{"address": address, "name": account["prep"]}
                              for address, account in self.accounts.items() if "prep" in account]}
        account = self.accounts[params["address"]]
        if method == "getStake":
            return {"stake": hex(account["staked"]),
                    "unstakes": [{"unstake": hex(value)} for value in account.get("unstakes", [])]}
        if method == "getPRep":
            if "prep" not in account:
                raise IconRpcError(-30007, "SCOREError(-30007): E0007:Failed to get PRep", "icx_call")
            return {"name": account["prep"], "grade": "0x0"}
        raise AssertionError(method)

    async def call_chain(self, method):
        return {"preps": [{"name": "Node A", "address": "hx" + "1" * 40, "nodeAddress": self.node}]}


class TestAccountBalance(unittest.TestCase):
    ICX = 10 ** 18

    def setUp(self):
        self.prep = load_wallet_key(KEY_A).address
        self.plain = load_wallet_key(KEY_B).address
        self.client = FakeAccountClient({
            self.prep: {"available": 5 * self.ICX, "staked": 2 * self.ICX, "unstakes": [self.ICX, self.ICX], "prep": "Node A"},
            self.plain: {"available": self.ICX, "staked": 0},
        })

    def test_balances_and_prep(self):
        import asyncio
        from pawnstack.blockchain.account import get_account_balances

        prep, plain = asyncio.run(get_account_balances(self.client, [self.prep, self.plain]))
        self.assertEqual((prep.available, prep.staked, prep.unstaking, prep.total),
                         (5 * self.ICX, 2 * self.ICX, 2 * self.ICX, 9 * self.ICX))
        self.assertEqual(prep.prep_label, "Node A (Main)")
        self.assertEqual(plain.prep_label, "-")

    def test_other_prep_error_is_raised(self):
        import asyncio
        from pawnstack.blockchain.account import get_account_balance

        async def broken_call(to, method, params=None):
            raise IconRpcError(-32000, "server error", "icx_call")

        self.client.call = broken_call
        with self.assertRaises(IconRpcError):
            asyncio.run(get_account_balance(self.client, self.prep))

    def run_balance(self, **kwargs) -> GovCLI:
        args = dict(sub_command="balance", network="mainnet", rpc_url=None, validators=None, address=None, debug=False)
        args.update(kwargs)
        cli = GovCLI(Namespace(**args))
        with patch.object(GovCLI, "print_banner"), patch.object(GovCLI, "make_client", return_value=self.client), \
                patch.object(GovCLI, "print_balances") as printed:
            cli.exit_code = cli.run()
        cli.printed = printed
        return cli

    def test_cli_with_addresses(self):
        self.client.accounts[self.client.node] = {"available": 0, "staked": 0}
        cli = self.run_balance(address=f"{self.prep}, {self.plain}, {self.client.node}")
        self.assertEqual(cli.exit_code, 0)
        targets, balances, checks = cli.printed.call_args.args
        self.assertEqual([t.address for t in targets], [self.prep, self.plain, self.client.node])
        self.assertEqual(balances[0].prep_name, "Node A")
        self.assertEqual([c.status.value for c in checks], ["main P-Rep", "not a P-Rep", "node address"])
        self.assertEqual([c.ok for c in checks], [True, False, False])

    def test_cli_rejects_bad_address(self):
        self.assertEqual(self.run_balance(address="hx123").exit_code, 1)

    def test_cli_with_validators_file(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "validators.yaml"
            path.write_text(f'validators:\n  - name: v1\n    private_key: "{KEY_A}"\n    prep: Other\n'
                            f'  - name: v2\n    private_key: "{KEY_B}"\n')
            os.chmod(path, OWNER_ONLY)
            cli = self.run_balance(validators=str(path))
        self.assertEqual(cli.exit_code, 0)
        targets, _, checks = cli.printed.call_args.args
        self.assertEqual([(t.name, t.address, t.expected_prep) for t in targets],
                         [("v1", self.prep, "Other"), ("v2", self.plain, None)])
        self.assertEqual(checks[0].detail, "기대 Other, 실제 Node A")

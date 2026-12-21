import json
import os
import unittest
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from eth_keyfile import create_keyfile_json

from pawnstack.blockchain import (
    IconWallet,
    WalletError,
    create_keystore,
    generate_wallet,
    is_private_key,
    load_wallet_key,
    save_keystore,
)
from pawnstack.cli.base import BlockchainBaseCLI
from pawnstack.cli.wallet import WalletCLI as WalletCommand
from pawnstack.input.prompt import (
    DIRECTORY_PARENT,
    DIRECTORY_USE_CURRENT,
    PromptUnavailableError,
    PromptValidationError,
    PromptWithArgument,
)

PRIVATE_KEY = "a" * 64
PASSWORD = "test-password"
FAST_KDF_ITERATIONS = 2


def make_keystore(private_key: str = PRIVATE_KEY, password: str = PASSWORD) -> dict:
    return create_keyfile_json(
        bytes.fromhex(private_key), password.encode(), kdf="pbkdf2", iterations=FAST_KDF_ITERATIONS
    )


class WalletCLI(BlockchainBaseCLI):
    def get_arguments(self, parser):
        self.get_common_blockchain_arguments(parser)

    async def run_async(self) -> int:
        return 0


class TestLoadWalletKey(unittest.TestCase):
    def setUp(self):
        self.expected = load_wallet_key(PRIVATE_KEY)

    def test_private_key_hex(self):
        self.assertTrue(self.expected.address.startswith("hx"))
        self.assertEqual(len(self.expected.address), 42)
        self.assertEqual(self.expected.private_key, PRIVATE_KEY)

    def test_private_key_with_prefix(self):
        self.assertEqual(load_wallet_key("0x" + PRIVATE_KEY), self.expected)

    def test_keystore_dict(self):
        self.assertEqual(load_wallet_key(make_keystore(), PASSWORD), self.expected)

    def test_keystore_json_string(self):
        self.assertEqual(load_wallet_key(json.dumps(make_keystore()), PASSWORD), self.expected)

    def test_keystore_file_path(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "keystore.json"
            path.write_text(json.dumps(make_keystore()), encoding="utf-8-sig")
            self.assertEqual(load_wallet_key(path, PASSWORD), self.expected)
            self.assertEqual(load_wallet_key(str(path), PASSWORD), self.expected)

    def test_wrong_password(self):
        with self.assertRaisesRegex(WalletError, "비밀번호가 틀렸"):
            load_wallet_key(make_keystore(), "wrong")

    def test_missing_password(self):
        with self.assertRaisesRegex(WalletError, "비밀번호가 필요"):
            load_wallet_key(make_keystore(), None)

    def test_missing_file(self):
        with self.assertRaises(WalletError):
            load_wallet_key("/nonexistent/keystore.json", PASSWORD)

    def test_repr_hides_private_key(self):
        self.assertNotIn(PRIVATE_KEY, repr(self.expected))

    def test_is_private_key(self):
        self.assertTrue(is_private_key(PRIVATE_KEY))
        self.assertTrue(is_private_key("0x" + PRIVATE_KEY))
        self.assertFalse(is_private_key("zz" * 32))
        self.assertFalse(is_private_key("a" * 63))
        self.assertFalse(is_private_key(None))


class TestBlockchainBaseCLIWallet(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = Path(self.tmp.name) / "keystore.json"
        self.path.write_text(json.dumps(make_keystore()))

    def tearDown(self):
        self.tmp.cleanup()

    def make_cli(self, **kwargs) -> WalletCLI:
        return WalletCLI(Namespace(keystore=str(self.path), password=None, **kwargs))

    def test_load_with_password_arg(self):
        cli = WalletCLI(Namespace(keystore=str(self.path), password=PASSWORD))
        self.assertTrue(cli.load_wallet())
        self.assertIsInstance(cli.wallet, IconWallet)
        self.assertEqual(cli.wallet.address, load_wallet_key(PRIVATE_KEY).address)

    def test_load_with_env_password(self):
        cli = self.make_cli()
        with patch.dict("os.environ", {"KEYSTORE_PASSWORD": PASSWORD}):
            self.assertTrue(cli.load_wallet())
        self.assertIsNotNone(cli.wallet)

    def test_load_with_prompt(self):
        cli = self.make_cli()
        with patch.dict("os.environ", {}, clear=True), \
                patch("sys.stdin.isatty", return_value=True), \
                patch("getpass.getpass", return_value=PASSWORD):
            self.assertTrue(cli.load_wallet())

    def test_wrong_password_fails(self):
        cli = WalletCLI(Namespace(keystore=str(self.path), password="wrong"))
        self.assertFalse(cli.load_wallet())
        self.assertIsNone(cli.wallet)

    def test_no_keystore_is_noop(self):
        cli = WalletCLI(Namespace(keystore=None, password=None))
        self.assertTrue(cli.load_wallet())
        self.assertIsNone(cli.wallet)


class TestCreateKeystore(unittest.TestCase):
    def test_round_trip(self):
        wallet = generate_wallet()
        keystore = create_keystore(wallet, PASSWORD, kdf="pbkdf2", iterations=FAST_KDF_ITERATIONS)
        self.assertEqual(keystore["address"], wallet.address)
        self.assertEqual(keystore["coinType"], "icx")
        self.assertEqual(load_wallet_key(keystore, PASSWORD), wallet)

    def test_requires_password(self):
        with self.assertRaises(WalletError):
            create_keystore(generate_wallet(), "")

    def test_save_is_owner_only_and_no_overwrite(self):
        keystore = create_keystore(load_wallet_key(PRIVATE_KEY), PASSWORD, kdf="pbkdf2", iterations=FAST_KDF_ITERATIONS)
        with TemporaryDirectory() as tmp:
            path = save_keystore(keystore, Path(tmp) / "k.json")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaisesRegex(WalletError, "이미 파일"):
                save_keystore(keystore, path)
            save_keystore(keystore, path, overwrite=True)


class FakeInquirer:
    """InquirerPy 프롬프트 대신 정해진 답을 순서대로 돌려준다."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.asked = []

    def ask(self, prompt, kind, **options):
        message = prompt.options["message"]
        self.asked.append((kind, message))
        expected_kind, answer = self.answers.pop(0)
        assert kind == expected_kind, f"{kind} != {expected_kind}: {message}"
        return answer


def interactive(answers):
    fake = FakeInquirer(answers)
    return fake, (
        patch("pawnstack.input.prompt.is_interactive", return_value=True),
        patch.object(PromptWithArgument, "_ask", lambda prompt, kind, **options: fake.ask(prompt, kind, **options)),
    )


class TestPromptWithArgument(unittest.TestCase):
    def test_uses_argument_without_asking(self):
        args = Namespace(name="given")
        with patch("pawnstack.input.prompt.is_interactive", side_effect=AssertionError("asked")):
            self.assertEqual(PromptWithArgument(args, "name", "Name?").text(), "given")

    def test_rejects_invalid_argument(self):
        args = Namespace(key="zz")
        with self.assertRaises(PromptValidationError):
            PromptWithArgument(args, "key", "Key?", validate=is_private_key).text()

    def test_non_interactive_uses_default(self):
        args = Namespace(name=None)
        with patch("pawnstack.input.prompt.is_interactive", return_value=False):
            self.assertEqual(PromptWithArgument(args, "name", "Name?", default="dflt").text(), "dflt")
        self.assertEqual(args.name, "dflt")

    def test_non_interactive_without_default_fails(self):
        with patch("pawnstack.input.prompt.is_interactive", return_value=False):
            with self.assertRaisesRegex(PromptUnavailableError, "--my-name"):
                PromptWithArgument(Namespace(my_name=None), "my_name", "Name?").text()

    def test_interactive_answer_is_written_back(self):
        args = Namespace(name=None)
        fake, patches = interactive([("text", "typed")])
        with patches[0], patches[1]:
            self.assertEqual(PromptWithArgument(args, "name", "Name?", category="wallet").text(), "typed")
        self.assertEqual(args.name, "typed")
        self.assertEqual(fake.asked, [("text", "[WALLET] Name?")])


class TestDirectoryPrompt(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        (self.base / "keys").mkdir()
        (self.base / ".hidden").mkdir()
        (self.base / "keys" / "a.json").write_text("{}")

    def tearDown(self):
        self.tmp.cleanup()

    def test_argument_must_be_directory(self):
        with self.assertRaises(PromptValidationError):
            PromptWithArgument(Namespace(base_dir="/nonexistent"), "base_dir", "Dir?").directory()

    def test_non_interactive_uses_default(self):
        args = Namespace(base_dir=None)
        with patch("pawnstack.input.prompt.is_interactive", return_value=False):
            result = PromptWithArgument(args, "base_dir", "Dir?", default=str(self.base)).directory()
        self.assertEqual(result, str(self.base))
        self.assertEqual(args.base_dir, str(self.base))

    def test_browse_into_subfolder_and_back(self):
        seen = []

        def answer(prompt, kind, **options):
            seen.append([choice["name"] for choice in options["choices"]])
            return [str(self.base / "keys"), DIRECTORY_PARENT, str(self.base / "keys"), DIRECTORY_USE_CURRENT][len(seen) - 1]

        args = Namespace(base_dir=None)
        with patch("pawnstack.input.prompt.is_interactive", return_value=True), \
                patch.object(PromptWithArgument, "_ask", answer):
            result = PromptWithArgument(args, "base_dir", "Dir?", default=str(self.base)).directory("*.json")

        self.assertEqual(result, str(self.base / "keys"))
        first = seen[0]
        self.assertTrue(first[0].startswith("✅"))
        self.assertEqual(first[2:], ["📁 keys/  (1 *.json)", "📁 .hidden/  (0 *.json)"])


class TestWalletCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.patches = [
            patch("pawnstack.cli.wallet.create_keystore",
                  side_effect=lambda w, p: create_keystore(w, p, kdf="pbkdf2", iterations=FAST_KDF_ITERATIONS)),
            patch.object(WalletCommand, "print_banner"),
            patch.dict("os.environ", {}, clear=False),
        ]
        for p in self.patches:
            p.start()
        os.environ.pop("KEYSTORE_PASSWORD", None)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def make_args(self, **kwargs) -> Namespace:
        defaults = dict(sub_command=None, keystore=None, password=None, private_key=None, load_type=None,
                        store_type=None, no_store=False, save=None, overwrite=False, base_dir=None,
                        show_private_key=False, debug=False)
        defaults.update(kwargs)
        return Namespace(**defaults)

    def run_cli(self, answers=(), **kwargs) -> WalletCommand:
        cli = WalletCommand(self.make_args(**kwargs))
        fake, patches = interactive(answers)
        if answers:
            with patches[0], patches[1]:
                cli.exit_code = cli.run()
            self.assertEqual(fake.answers, [], "unanswered prompts")
        else:
            with patch("pawnstack.input.prompt.is_interactive", return_value=False):
                cli.exit_code = cli.run()
        return cli

    def write_keystore(self) -> Path:
        path = self.base / "keystore.json"
        path.write_text(json.dumps(make_keystore()))
        return path

    def browse_to_base(self):
        return [("fuzzy", str(self.base)), ("fuzzy", DIRECTORY_USE_CURRENT)]

    def test_interactive_create_then_file_load(self):
        created = self.run_cli(answers=[
            ("fuzzy", "create"),
            ("text", ""),
            ("secret", PASSWORD),
            ("secret", PASSWORD),
            ("select", "file"),
            *self.browse_to_base(),
            ("text", "new.json"),
        ])
        self.assertEqual(created.exit_code, 0)
        self.assertTrue((self.base / "new.json").is_file())

        loaded = self.run_cli(answers=[
            ("fuzzy", "load"),
            ("select", "file"),
            *self.browse_to_base(),
            ("fuzzy", str(self.base / "new.json")),
            ("secret", PASSWORD),
        ])
        self.assertEqual(loaded.exit_code, 0)
        self.assertEqual(loaded.wallet, created.wallet)

    def test_interactive_create_password_mismatch(self):
        cli = self.run_cli(answers=[("fuzzy", "create"), ("text", ""), ("secret", "a"), ("secret", "b")])
        self.assertEqual(cli.exit_code, 1)
        self.assertEqual(list(self.base.iterdir()), [])

    def test_interactive_create_declines_overwrite(self):
        existing = self.write_keystore()
        before = existing.read_text()
        cli = self.run_cli(answers=[
            ("fuzzy", "create"), ("text", PRIVATE_KEY), ("secret", PASSWORD), ("secret", PASSWORD),
            ("select", "file"), *self.browse_to_base(), ("text", existing.name), ("confirm", False),
        ])
        self.assertEqual(cli.exit_code, 1)
        self.assertEqual(existing.read_text(), before)

    def test_interactive_create_print_only(self):
        cli = self.run_cli(answers=[
            ("fuzzy", "create"), ("text", ""), ("secret", PASSWORD), ("secret", PASSWORD), ("select", "print"),
        ])
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual(list(self.base.iterdir()), [])

    def test_interactive_load_text_private_key(self):
        cli = self.run_cli(answers=[
            ("fuzzy", "load"), ("select", "text"), ("text", "0x" + PRIVATE_KEY), ("confirm", False),
        ])
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual(cli.wallet, load_wallet_key(PRIVATE_KEY))
        self.assertEqual(list(self.base.iterdir()), [])

    def test_interactive_load_private_key_then_save(self):
        cli = self.run_cli(answers=[
            ("fuzzy", "load"), ("select", "text"), ("text", PRIVATE_KEY), ("confirm", True),
            ("secret", PASSWORD), ("secret", PASSWORD), *self.browse_to_base(), ("text", "saved.json"),
        ])
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual(load_wallet_key(self.base / "saved.json", PASSWORD), load_wallet_key(PRIVATE_KEY))

    def test_load_from_file_does_not_offer_save(self):
        path = self.write_keystore()
        cli = self.run_cli(answers=[("secret", PASSWORD)], sub_command="load", keystore=str(path))
        self.assertEqual(cli.exit_code, 0)

    def test_save_flag_with_private_key_and_filename(self):
        target = self.base / "out.json"
        cli = self.run_cli(sub_command="load", private_key=PRIVATE_KEY, save=True, password=PASSWORD,
                           keystore=str(target))
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual(load_wallet_key(target, PASSWORD), load_wallet_key(PRIVATE_KEY))

    def test_arguments_skip_prompts(self):
        path = self.write_keystore()
        cli = self.run_cli(sub_command="load", keystore=str(path), password=PASSWORD)
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual(cli.wallet, load_wallet_key(PRIVATE_KEY))

    def test_env_password(self):
        path = self.write_keystore()
        os.environ["KEYSTORE_PASSWORD"] = PASSWORD
        self.assertEqual(self.run_cli(sub_command="load", keystore=str(path)).exit_code, 0)

    def test_non_interactive_create_uses_default_filename(self):
        cli = self.run_cli(sub_command="create", password=PASSWORD, base_dir=str(self.base))
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual(len(list(self.base.glob(f"{cli.wallet.address}_*.json"))), 1)

    def test_create_no_store(self):
        cli = self.run_cli(sub_command="create", private_key=PRIVATE_KEY, password=PASSWORD, no_store=True)
        self.assertEqual(cli.exit_code, 0)
        self.assertEqual(list(self.base.iterdir()), [])
        self.assertEqual(cli.wallet, load_wallet_key(PRIVATE_KEY))

    def test_non_interactive_missing_sub_command_fails(self):
        self.assertEqual(self.run_cli().exit_code, 1)

    def test_invalid_private_key_argument_fails(self):
        self.assertEqual(self.run_cli(sub_command="load", private_key="zz").exit_code, 1)


if __name__ == "__main__":
    unittest.main()

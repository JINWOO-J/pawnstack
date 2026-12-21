"""
PawnStack ICON 지갑 도구

ICON 지갑 생성 및 키스토어/private key 로드 (인자가 없으면 대화형으로 묻는다)
"""

import json
import os
from argparse import ArgumentParser
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from pawnstack import __version__
from pawnstack.blockchain.wallet import (
    IconWallet,
    WalletError,
    create_keystore,
    decrypt_keystore,
    generate_wallet,
    is_private_key,
    parse_keystore,
    save_keystore,
    wallet_from_private_key,
)
from pawnstack.cli.banner import generate_banner
from pawnstack.cli.base import BlockchainBaseCLI
from pawnstack.config.global_config import pawn
from pawnstack.input.prompt import (
    PromptUnavailableError,
    PromptValidationError,
    PromptWithArgument,
)

__description__ = 'A tool for managing ICON wallets. It supports creating new wallets and loading existing ones.'

__epilog__ = (
    "This command-line interface offers various options for interacting with ICON wallets. "
    "Run it without arguments to choose each step interactively; any option given skips that question.\n\n"
    "Usage examples:\n"
    "  1. Choose create/load interactively:\n"
    "\tpawns wallet\n\n"
    "  2. Create a new wallet:\n"
    "\tpawns wallet create\n\n"
    "  3. Create a wallet without saving the keystore file:\n"
    "\tpawns wallet create --no-store\n\n"
    "  4. Load an existing wallet using a private key:\n"
    "\tpawns wallet load --private-key YOUR_PRIVATE_KEY\n\n"
    "  5. Load an existing wallet from a keystore file:\n"
    "\tpawns wallet load --keystore /path/to/keystore --password YOUR_PASSWORD\n\n"
    "The keystore password is read from --password, then the KEYSTORE_PASSWORD environment variable,\n"
    "then asked interactively."
)

PROMPT_CATEGORY = 'wallet'
SUB_COMMAND_CHOICES = [
    {"name": "Load wallet", "value": "load"},
    {"name": "Create wallet", "value": "create"},
]
LOAD_TYPE_CHOICES = [
    {"name": "[file] From JSON file", "value": "file"},
    {"name": "[text] From text (Copy&Paste)", "value": "text"},
]
STORE_TYPE_CHOICES = [
    {"name": "[file] Save the keystore to a file", "value": "file"},
    {"name": "[print] Print the keystore only (no file)", "value": "print"},
]
KEYSTORE_FILE_PATTERN = '*.json'
KEYSTORE_TIMESTAMP_FORMAT = '%Y%m%d-%H%M%S%f'
MICROSECONDS_TO_MILLISECONDS_TRIM = 3


def is_private_key_or_empty(value: Any) -> bool:
    return not value or is_private_key(value)


class WalletCLI(BlockchainBaseCLI):
    """ICON 지갑 CLI"""

    def get_arguments(self, parser: ArgumentParser):
        parser.add_argument('sub_command', nargs='?', choices=['create', 'load'],
                            help='"create": 새 지갑 생성, "load": 기존 지갑 로드. 생략하면 메뉴에서 고른다.')
        parser.add_argument('-pk', '--private-key', metavar='PRIVATE_KEY',
                            help='private key (hex). load: 이 키로 로드 / create: 랜덤 키 대신 이 키 사용')
        parser.add_argument('-k', '--keystore', metavar='KEYSTORE',
                            help='load: 키스토어 파일 경로 또는 JSON 문자열 / create: 저장할 파일 이름')
        parser.add_argument('-p', '--password', metavar='PASSWORD',
                            help='키스토어 비밀번호 (환경변수 KEYSTORE_PASSWORD 사용 권장)')
        parser.add_argument('-l', '--load-type', metavar='LOAD_TYPE', choices=['file', 'text'],
                            help='load: "file"은 디렉터리에서 키스토어 파일 선택, "text"는 붙여넣기')
        parser.add_argument('-s', '--store-type', metavar='STORE_TYPE', choices=['file', 'print'],
                            help='create: "file"은 키스토어 파일로 저장, "print"는 화면에만 출력 (생략하면 물어본다)')
        parser.add_argument('-ns', '--no-store', action='store_true',
                            help='create: --store-type print 와 같음')
        # default=None: 옵션이 없을 때와 False를 구분해야 "저장할까?"를 물어볼 수 있다.
        parser.add_argument('--save', action='store_true', default=None,
                            help='load: private key/텍스트로 불러온 지갑을 묻지 않고 키스토어 파일로 저장')
        parser.add_argument('--base-dir', metavar='BASE_DIR',
                            help='키스토어 파일을 찾거나 저장할 디렉터리 (생략하면 디렉터리 목록에서 고른다)')
        parser.add_argument('--overwrite', action='store_true', help='create: 같은 이름의 파일이 있으면 묻지 않고 덮어쓰기')
        parser.add_argument('--show-private-key', action='store_true', help='private key도 출력')
        parser.add_argument('-d', '--debug', action='store_true', help='디버그 출력 (public_key_long, private_key 포함)')

    def ask(self, argument: Optional[str], message: str, **options: Any) -> PromptWithArgument:
        return PromptWithArgument(self.args, argument, message, category=PROMPT_CATEGORY, **options)

    def print_banner(self):
        print(generate_banner(app_name="WALLET", author="PawnStack Team",
                              version=__version__, font="graffiti"))

    def print_wallet(self, wallet: IconWallet):
        # soft_wrap: 좁은 터미널에서도 키가 줄바꿈되지 않아야 복사해 쓸 수 있다.
        pawn.console.print(f"\n 🔑 address={wallet.address}\n 🔑 public_key={wallet.public_key}", soft_wrap=True)
        if pawn.get('PAWN_DEBUG'):
            pawn.console.print(f" 🔑 public_key_long={wallet.public_key_long}", soft_wrap=True)
        if pawn.get('PAWN_DEBUG') or getattr(self.args, 'show_private_key', False):
            pawn.console.print(f" 🔑 private_key={wallet.private_key}", soft_wrap=True)
        pawn.console.print("")

    def get_keystore_password(self, confirm: bool = False) -> Optional[str]:
        if not getattr(self.args, 'password', None) and os.environ.get(self.KEYSTORE_PASSWORD_ENV):
            self.args.password = os.environ[self.KEYSTORE_PASSWORD_ENV]
        was_given = bool(getattr(self.args, 'password', None))

        password = self.ask('password', "Enter password for private key").secret()
        if confirm and not was_given:
            repeated = self.ask(None, "Confirm password").secret()
            if repeated != password:
                raise WalletError("비밀번호가 일치하지 않습니다")
        return password

    def select_sub_command(self) -> str:
        return self.ask('sub_command', "What do you want to do?", show_argument=False,
                        max_height="40%").fuzzy(choices=SUB_COMMAND_CHOICES)

    def select_directory(self, message: str) -> Path:
        return Path(self.ask('base_dir', message).directory(file_pattern=KEYSTORE_FILE_PATTERN))

    def select_keystore_file(self) -> str:
        base_dir = self.select_directory("Select the directory where the keystore file is located")
        json_files = sorted(base_dir.glob(KEYSTORE_FILE_PATTERN))
        if not json_files:
            raise WalletError(f"JSON 파일이 없습니다 - '{base_dir / KEYSTORE_FILE_PATTERN}'")
        choices = [{"name": path.name, "value": str(path)} for path in json_files]
        return self.ask('keystore', "Select the keystore file", instruction=f"(base_dir={base_dir})",
                        long_instruction="Use the up/down keys to select").fuzzy(choices=choices)

    def resolve_load_source(self) -> str:
        if getattr(self.args, 'private_key', None):
            return self.args.private_key
        if getattr(self.args, 'keystore', None):
            return self.args.keystore

        load_type = self.ask('load_type', "How to load the keystore ?",
                             long_instruction="\nUse the up/down keys to select",
                             max_height="60%").select(choices=LOAD_TYPE_CHOICES)
        if load_type == 'file':
            return self.select_keystore_file()
        return self.ask('keystore', "Input the keystore json or private key text").text()

    def load(self) -> int:
        from_file = getattr(self.args, 'load_type', None) == 'file'
        source = self.resolve_load_source().strip()
        if is_private_key(source):
            pawn.console.log("Found Private key")
            wallet = wallet_from_private_key(source)
        else:
            keystore = parse_keystore(source)
            from_file = from_file or Path(source).expanduser().is_file()
            pawn.console.log("[green][OK] Loaded keystore file - JSON object")
            wallet = decrypt_keystore(keystore, self.get_keystore_password())

        self.wallet = wallet
        self.print_wallet(wallet)
        if from_file:
            return 0
        if (getattr(self.args, 'keystore', None) or '').strip() == source:
            # 붙여넣은 키 텍스트가 --keystore에 들어 있으니, 저장 파일 이름으로 오인하지 않게 비운다.
            self.args.keystore = None
        return self.offer_save(wallet)

    def offer_save(self, wallet: IconWallet) -> int:
        """private key나 붙여넣은 텍스트로 불러온 지갑은 아직 파일이 없으니 저장할지 묻는다."""
        if not self.ask('save', "Save this wallet as a keystore file?", default=False).confirm():
            return 0
        keystore = create_keystore(wallet, self.get_keystore_password(confirm=True))
        return 0 if self.store_keystore(wallet, keystore) else 1

    def default_keystore_filename(self, wallet: IconWallet) -> str:
        timestamp = datetime.now().strftime(KEYSTORE_TIMESTAMP_FORMAT)[:-MICROSECONDS_TO_MILLISECONDS_TRIM]
        return f"{wallet.address}_{timestamp}.json"

    def confirm_overwrite(self, target: Path) -> bool:
        if not target.exists() or getattr(self.args, 'overwrite', False):
            return True
        pawn.console.log(f"[green]File already exists => {target}")
        return self.ask(None, f"Overwrite already existing '{target}' file?", default=False).confirm()

    def store_keystore(self, wallet: IconWallet, keystore: Dict[str, Any]) -> bool:
        given = getattr(self.args, 'keystore', None)
        if given and Path(given).expanduser().parent != Path('.'):
            target = Path(given).expanduser()
        else:
            directory = self.select_directory("Select the directory to save the keystore")
            filename = self.ask('keystore', "Enter the name of JSON file to be saved.",
                                default=self.default_keystore_filename(wallet),
                                instruction=f"(dir={directory})").text()
            target = directory / Path(filename).expanduser()

        if not self.confirm_overwrite(target):
            self.log_warning(f"키스토어를 저장하지 않았습니다: {target}")
            return False

        save_keystore(keystore, target, overwrite=target.exists())
        pawn.console.log(f"Generate Wallet - {wallet.address} to '{target}'")
        return True

    def create(self) -> int:
        password_given = bool(getattr(self.args, 'password', None) or os.environ.get(self.KEYSTORE_PASSWORD_ENV))
        if not password_given:
            self.ask('private_key', "Enter your private key (default: empty is random)",
                     validate=is_private_key_or_empty, invalid_message="Invalid private key").text()

        password = self.get_keystore_password(confirm=True)
        private_key = getattr(self.args, 'private_key', None)
        wallet = wallet_from_private_key(private_key) if private_key else generate_wallet()
        self.wallet = wallet
        self.print_wallet(wallet)

        keystore = create_keystore(wallet, password)
        if getattr(self.args, 'no_store', False):
            self.args.store_type = 'print'
        elif getattr(self.args, 'keystore', None) and not getattr(self.args, 'store_type', None):
            self.args.store_type = 'file'

        store_type = self.ask('store_type', "How do you want to keep the keystore?", default='file',
                              long_instruction="\nUse the up/down keys to select").select(choices=STORE_TYPE_CHOICES)
        if store_type == 'print':
            pawn.console.print(" 🔑 keystore content")
            pawn.console.print_json(json.dumps(keystore))
            return 0
        return 0 if self.store_keystore(wallet, keystore) else 1

    async def run_async(self) -> int:
        if getattr(self.args, 'debug', False):
            pawn.set(PAWN_DEBUG=True)
        self.print_banner()
        if not self.check_dependencies():
            return 1

        try:
            sub_command = self.select_sub_command()
            pawn.console.log(f"{sub_command} wallet".title())
            if sub_command == 'create':
                return self.create()
            return self.load()
        except (WalletError, PromptUnavailableError, PromptValidationError) as e:
            self.log_error(str(e))
            return 1


def get_arguments(parser: ArgumentParser):
    WalletCLI().get_arguments(parser)


def main():
    return WalletCLI().main()

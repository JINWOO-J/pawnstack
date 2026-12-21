"""
argparse 인자와 연동되는 대화형 프롬프트

인자로 값이 주어지면 묻지 않고 그 값을 검증해 쓰고, 없으면 InquirerPy 프롬프트로 묻고
답을 다시 인자(Namespace)에 넣는다. legacy pawnlib.input.PromptWithArgument와 같은 규칙이다.
"""

import asyncio
import os
import sys
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

QUESTION_MARK = "[❓]"
FUZZY_POINTER = "➤"
SELECT_POINTER = " 👉"
DEFAULT_INVALID_MESSAGE = "Requires at least one character."
CHECKBOX_ENABLED = "✅"
CHECKBOX_DISABLED = "◻️ "
DIRECTORY_USE_CURRENT = "__use_current_directory__"
DIRECTORY_PARENT = "__parent_directory__"

PROMPT_STYLE = {
    "input": "#98c379 bold",
    "answer": "#61afef bold",
    "long_instruction": "#96979A italic",
    "instruction": "italic bold #b6b8ba",
    "question": "italic bold #ffffff",
    "fuzzy_info": "#474747",
}

Choices = List[Union[str, Dict[str, Any]]]
ValidateFunc = Callable[[str], bool]


class PromptUnavailableError(RuntimeError):
    """입력이 필요한데 터미널이 아니라서 물어볼 수 없을 때 발생"""


class PromptValidationError(ValueError):
    """인자로 받은 값이 프롬프트의 검증 규칙을 통과하지 못했을 때 발생"""


def is_not_empty(value: Any) -> bool:
    return len(str(value or "").strip()) >= 1


def is_directory(value: Any) -> bool:
    return os.path.isdir(os.path.expanduser(str(value)))


def _count_matches(directory: Path, pattern: Optional[str]) -> str:
    if not pattern:
        return ""
    try:
        return f"  ({sum(1 for _ in directory.glob(pattern))} {pattern})"
    except OSError:
        return "  (?)"


def _display_path(path: Path) -> str:
    home = Path.home()
    try:
        return f"~/{path.relative_to(home)}" if path != home else "~"
    except ValueError:
        return str(path)


def _list_subdirectories(directory: Path) -> List[Path]:
    try:
        entries = [Path(entry.path) for entry in os.scandir(directory) if entry.is_dir()]
    except OSError:
        return []
    # 숨김 폴더는 뒤로 보낸다: 홈 디렉터리의 dot 폴더가 목록 앞을 채우지 않게.
    return sorted(entries, key=lambda path: (path.name.startswith("."), path.name.lower()))


def _has_running_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


class PromptWithArgument:
    def __init__(
        self,
        args: Optional[Namespace],
        argument: Optional[str],
        message: str,
        category: str = "",
        default: Any = "",
        instruction: str = "",
        long_instruction: str = "",
        validate: Optional[ValidateFunc] = is_not_empty,
        invalid_message: str = DEFAULT_INVALID_MESSAGE,
        show_argument: bool = True,
        **options: Any,
    ):
        self.args = args
        self.argument = argument
        self.validate = validate
        self.invalid_message = invalid_message

        category_label = f"[{category.upper()}] " if category else ""
        if argument and show_argument:
            instruction = f"{instruction}( --{argument.replace('_', '-')} )"

        self.options: Dict[str, Any] = dict(
            message=f"{category_label}{message}",
            default=default,
            instruction=instruction,
            long_instruction=long_instruction,
            qmark=QUESTION_MARK,
            amark=QUESTION_MARK,
            **options,
        )
        if validate:
            self.options.update(validate=validate, invalid_message=invalid_message)

    def _argument_value(self) -> Any:
        if not self.args or not self.argument:
            return None
        value = getattr(self.args, self.argument, None)
        return None if value in (None, "") else value

    def _execute(self, kind: str, **kind_options: Any) -> Any:
        value = self._argument_value()
        if value is not None:
            if self.validate and not self.validate(value):
                raise PromptValidationError(f"--{self.argument.replace('_', '-')}: {self.invalid_message}")
            return value

        if is_interactive():
            result = self._ask(kind, **kind_options)
        elif self.options.get("default") not in (None, ""):
            # 터미널이 아니면 프롬프트에서 Enter를 친 것처럼 기본값을 쓴다.
            result = self.options["default"]
        else:
            target = f"--{self.argument.replace('_', '-')}" if self.argument else "입력"
            raise PromptUnavailableError(f"{target} 값이 필요합니다 (터미널이 아니라 물어볼 수 없음)")

        if self.args is not None and self.argument:
            setattr(self.args, self.argument, result)
        return result

    def _ask(self, kind: str, **kind_options: Any) -> Any:
        from InquirerPy import get_style, inquirer

        options = {**self.options, **kind_options}
        options.setdefault("style", get_style(PROMPT_STYLE, style_override=False))
        prompt = getattr(inquirer, kind)(**options)
        if not _has_running_loop():
            return prompt.execute()
        # InquirerPy는 내부에서 asyncio.run()을 호출하므로, 이미 이벤트 루프가 도는 스레드
        # (AsyncBaseCLI.run_async 안)에서는 실행할 수 없다. 루프가 없는 스레드에서 띄운다.
        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(prompt.execute).result()

    def fuzzy(self, choices: Choices, **options: Any) -> Any:
        options.setdefault("pointer", FUZZY_POINTER)
        options.setdefault("match_exact", True)
        return self._execute("fuzzy", choices=choices, **options)

    def select(self, choices: Choices, **options: Any) -> Any:
        options.setdefault("pointer", SELECT_POINTER)
        return self._execute("select", choices=choices, **options)

    def text(self, **options: Any) -> str:
        return self._execute("text", **options)

    def secret(self, **options: Any) -> str:
        return self._execute("secret", **options)

    def filepath(self, **options: Any) -> str:
        return self._execute("filepath", **options)

    def checkbox(self, choices: Choices, **options: Any) -> List[Any]:
        """여러 개 선택. 인자로는 쉼표로 구분한 문자열(a,b,c)을 받는다."""
        value = self._argument_value()
        if isinstance(value, str):
            selected = [item.strip() for item in value.split(",") if item.strip()]
            setattr(self.args, self.argument, selected)
            return selected
        if value is not None:
            return list(value)
        if not is_interactive():
            # 터미널이 아니면 체크된 상태 그대로 Enter를 친 것처럼 처리한다.
            selected = [c["value"] for c in choices if isinstance(c, dict) and c.get("enabled")]
            if not selected:
                raise PromptUnavailableError(f"--{self.argument.replace('_', '-')} 값이 필요합니다 (터미널이 아니라 물어볼 수 없음)")
            if self.args is not None and self.argument:
                setattr(self.args, self.argument, selected)
            return selected

        self.options.update(validate=lambda result: len(result) >= 1, invalid_message="Select at least one")
        options.setdefault("enabled_symbol", CHECKBOX_ENABLED)
        options.setdefault("disabled_symbol", CHECKBOX_DISABLED)
        options.setdefault("pointer", FUZZY_POINTER)
        self.options["default"] = None
        return self._execute("checkbox", choices=choices, **options)

    def confirm(self, **options: Any) -> bool:
        self.options.pop("validate", None)
        self.options.pop("invalid_message", None)
        return self._execute("confirm", **options)

    def directory(self, file_pattern: Optional[str] = None) -> str:
        """디렉터리 목록을 오가며 하나를 고른다. 각 폴더 옆에 file_pattern에 맞는 파일 수를 보여준다."""
        value = self._argument_value()
        if value is not None:
            if not is_directory(value):
                raise PromptValidationError(f"--{self.argument.replace('_', '-')}: 디렉터리가 아닙니다 - {value}")
            return str(Path(value).expanduser())

        current = Path(self.options.get("default") or os.getcwd()).expanduser().resolve()
        if is_interactive():
            current = self._browse(current, file_pattern)

        result = str(current)
        if self.args is not None and self.argument:
            setattr(self.args, self.argument, result)
        return result

    def _browse(self, current: Path, file_pattern: Optional[str]) -> Path:
        while True:
            choices: Choices = [{
                "name": f"✅ Use this directory{_count_matches(current, file_pattern)}",
                "value": DIRECTORY_USE_CURRENT,
            }]
            if current.parent != current:
                choices.append({"name": "⬆️  ..", "value": DIRECTORY_PARENT})
            choices.extend(
                {"name": f"📁 {sub.name}/{_count_matches(sub, file_pattern)}", "value": str(sub)}
                for sub in _list_subdirectories(current)
            )

            answer = self._ask(
                "fuzzy",
                choices=choices,
                default="",
                instruction=f"{self.options.get('instruction', '')} ({_display_path(current)})",
                long_instruction="Enter: open the folder / ✅: choose this directory / type to filter",
                pointer=FUZZY_POINTER,
                match_exact=True,
            )
            if answer == DIRECTORY_USE_CURRENT:
                return current
            current = current.parent if answer == DIRECTORY_PARENT else Path(answer)

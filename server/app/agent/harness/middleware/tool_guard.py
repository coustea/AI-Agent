"""Shell 命令安全护栏：统一词法扫描拦截高危命令、根目录搜索、工作区外 rm 与敏感路径。"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

# 轻量 Shell 词法：识别注释、操作符与带引号/转义的词元，不执行也不展开变量。
_SHELL_TOKEN = re.compile(
    r'''\#[^\n]*|(?P<operator>[;&|<>\n]+)|(?:[^\s;&|<>\n'"\\]|\\.|'[^']*'|"(?:\\.|[^"\\])*")+'''
)
# 前置环境变量赋值（如 FOO=bar cmd）需要跳过，定位真实命令名。
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# 这些包装命令后仍可能跟着真正的危险命令，定位真实执行命令时统一剥离。
_WRAPPER_CMDS = frozenset({"command", "env", "nohup", "nice", "time"})
# 包装命令中会消费下一个独立词元作为参数值的选项（例如 nice -n 10 / env -u FOO）。
_WRAPPER_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "nice": frozenset({"-n", "--adjustment"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
}
_DANGEROUS_CMDS = frozenset({"sudo", "shutdown", "reboot", "dd"})
_GLOB_CHARS = frozenset({"*", "?", "["})


def _unquote(token: str) -> str:
    """剥离单个 Shell 词元的外层引号与转义。"""
    try:
        parts = shlex.split(token)
        return parts[0] if parts else ""
    except ValueError:
        return token.strip("'\"")


def _scan_command(command: str) -> tuple[list[list[str]], list[str], list[str]]:
    """单遍词法扫描命令，同时产出命令段列表、输出重定向目标与全部去引号词元。"""
    segments: list[list[str]] = []
    current: list[str] = []
    redirect_targets: list[str] = []
    all_tokens: list[str] = []
    pending_redirect: str | None = None

    for match in _SHELL_TOKEN.finditer(command):
        raw = match.group()
        if raw.startswith("#"):
            # 注释不参与执行，直接跳过。
            continue
        op = match.group("operator")
        if op is not None:
            # 分隔符结束当前命令段；重定向符保留给紧随其后的目标词元。
            if any(ch in op for ch in (";", "&", "|", "\n")):
                if current:
                    segments.append(current)
                    current = []
                pending_redirect = None
            else:
                pending_redirect = op
            continue

        word = _unquote(raw)
        if word:
            all_tokens.append(word)
        if pending_redirect is not None:
            # 重定向符后的第一个词元是目标路径；只记录输出重定向，输入重定向不参与写设备检查。
            if ">" in pending_redirect and word:
                redirect_targets.append(word)
            pending_redirect = None
            continue
        if word:
            current.append(word)

    if current:
        # 收尾最后一个命令段（命令末尾没有分隔符）。
        segments.append(current)
    return segments, redirect_targets, all_tokens


def _unwrap_segment(words: list[str]) -> tuple[str, list[str]] | None:
    """跳过前置环境变量赋值与 env/nohup 等包装命令，返回规范化命令基名与后续参数。"""
    index = 0
    while index < len(words):
        token = words[index]
        # 跳过前置环境变量赋值，避免把 FOO=bar 当作命令名。
        if _ENV_ASSIGN.match(token):
            index += 1
            continue
        base = Path(token).name.lower()
        if base in _WRAPPER_CMDS:
            index += 1
            value_flags = _WRAPPER_VALUE_FLAGS.get(base, frozenset())
            # 跳过包装命令自身选项及其随附参数值（如 nice -n 10 / env -u FOO），防止值被误判为命令名。
            while index < len(words) and words[index].startswith("-"):
                flag = words[index]
                index += 1
                if flag == "--":
                    break
                if flag in value_flags and index < len(words):
                    index += 1
            continue
        # 返回规范化命令基名与后续参数，调用方无需关心绝对路径或包装层。
        return base, words[index + 1 :]
    return None


def _resolve_candidate(raw: str, workspace_dir: Path | None) -> Path | None:
    """将命令参数中的路径词元解析为规范绝对路径，对含通配符路径回退到静态父目录。"""
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith("~"):
        # 展开家目录，防止 ~ 写法绕过绝对路径检查。
        cleaned = os.path.expanduser(cleaned)
    if any(ch in cleaned for ch in _GLOB_CHARS):
        # 含通配符的路径无法直接 resolve，截取到第一个通配符前的静态父目录做边界判断。
        parts = Path(cleaned).parts
        static_parts: list[str] = []
        for part in parts:
            if any(ch in part for ch in _GLOB_CHARS):
                break
            static_parts.append(part)
        if not static_parts:
            # 纯通配符（如 "*"）以当前工作区为基准。
            return workspace_dir if workspace_dir is not None else None
        cleaned = str(Path(*static_parts))
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        # 相对路径统一以当前会话工作区为基准，避免随服务进程 cwd 漂移。
        if workspace_dir is None:
            return None
        candidate = workspace_dir / candidate
    try:
        # resolve 会解析符号链接与 ..，后续越界判断必须基于真实路径。
        return candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _check_segment(words: list[str], ws_root: Path | None) -> str | None:
    """统一基于词法段检查高危命令、根目录 find 与工作区外 rm，阻断包装命令与绝对路径绕过。"""
    unwrapped = _unwrap_segment(words)
    if unwrapped is None:
        return None
    cmd_name, args = unwrapped

    # 1) 提权与破坏系统命令（含 mkfs.* 及 /usr/bin/sudo、env sudo 等形式）
    if cmd_name in _DANGEROUS_CMDS or cmd_name == "mkfs" or cmd_name.startswith("mkfs."):
        return "操作被拒绝：拒绝执行破坏系统或提升权限的命令"

    # 2) 宿主机根目录 find 遍历
    if cmd_name == "find":
        for arg in args:
            if arg.startswith("-") and set(arg[1:]) <= {"H", "L", "P"}:
                continue
            if arg == "/":
                return "操作被拒绝：禁止搜索宿主机根目录，请使用 find . 或文件检索工具定位工作区文件"
            break

    # 3) rm 目标边界校验：工作区内（不含根目录与只读附件）放行，工作区外拦截
    if cmd_name != "rm":
        return None

    operands: list[str] = []
    after_double_dash = False
    for value in args:
        if not after_double_dash and value == "--":
            # -- 之后所有词元都按路径处理，即使以 - 开头。
            after_double_dash = True
            continue
        if not after_double_dash and value.startswith("-") and value != "-":
            # 跳过 -r/-f 等选项；单独的 "-" 通常表示 stdin/stdout，保留为操作数。
            continue
        operands.append(value)
    if not operands:
        return None

    attachments_root = (ws_root / "attachments").resolve() if ws_root is not None else None
    for target in operands:
        # 显式拒绝根目录、家目录及变量展开形式，这些目标一定越界。
        if target in {"/", "/*", "~", "~/", "~/*"} or target.startswith(("$HOME", "${HOME}")):
            return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
        if ws_root is None:
            # 没有工作区上下文时只允许相对路径，绝对路径与 .. 一律拒绝。
            if target.startswith("/") or ".." in Path(target).parts:
                return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
            continue
        has_glob = any(ch in target for ch in _GLOB_CHARS)
        resolved = _resolve_candidate(target, ws_root)
        # 解析后的真实目标必须落在当前工作区内（通配符按其静态父目录判断）。
        if resolved is None or not resolved.is_relative_to(ws_root):
            return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
        # 非通配符精确指向工作区根目录时禁止整目录删除。
        if resolved == ws_root and not has_glob:
            return "操作被拒绝：禁止删除当前会话工作区根目录"
        # attachments 为只读附件挂载，即使位于工作区内也不允许删除。
        if attachments_root is not None and resolved.is_relative_to(attachments_root):
            return "操作被拒绝：禁止删除只读附件目录内容"
    return None


def _check_sensitive_paths(
    tokens: list[str],
    *,
    ws_root: Path | None,
    protected_files: tuple[Path, ...],
    isolated_roots: tuple[tuple[Path, str], ...],
) -> str | None:
    """拦截命令中显式访问后端凭据配置文件或跨用户隔离目录的路径词元。"""
    if not protected_files and not isolated_roots:
        return None

    for raw in tokens:
        # 先提取 --file=/path/config.yaml 或 CFG=/path/config.yaml 的等号右值，再跳过纯选项参数。
        token = raw.partition("=")[2] if ("=" in raw and not raw.startswith("/")) else raw
        if not token or token.startswith("-"):
            continue
        # 仅对形如路径或配置文件名的词元做解析，避免误伤普通代码片段与表达式。
        if "/" not in token and not token.startswith(("~", ".")) and not token.endswith((".yaml", ".yml", ".json")):
            continue
        resolved = _resolve_candidate(token, ws_root)
        if resolved is None:
            continue
        if resolved in protected_files:
            return "操作被拒绝：禁止读取或修改服务端凭据配置文件"
        for root, allowed_user in isolated_roots:
            if resolved == root:
                # 隔离根目录本身不可枚举，必须先进入具体用户子目录。
                return "操作被拒绝：禁止跨用户枚举隔离数据根目录"
            if resolved.is_relative_to(root):
                # 只允许访问当前用户自己的隔离子目录，其他用户路径一律拒绝。
                rel = resolved.relative_to(root)
                if rel.parts and rel.parts[0] != allowed_user:
                    return "操作被拒绝：禁止访问其他用户的隔离目录"
    return None


def check_command(
    command: str,
    *,
    workspace_dir: Path | None = None,
    protected_files: tuple[Path, ...] = (),
    isolated_roots: tuple[tuple[Path, str], ...] = (),
    _pre_resolved: bool = False,
) -> str | None:
    """按黑名单检查明确高危命令、工作区外 rm 与敏感路径，其余指令一律放行。"""
    # Fork 炸弹（:(){...}）直接拒绝。
    if ":(){" in command.replace(" ", ""):
        return "操作被拒绝：拒绝执行破坏系统或提升权限的命令"

    segments, redirect_targets, all_tokens = _scan_command(command)

    # 拦截直接重定向写入块设备或系统设备文件（放行 /dev/null）。
    for target in redirect_targets:
        if target.startswith("/dev/") and target != "/dev/null":
            return "操作被拒绝：拒绝直接写入设备文件"

    # _pre_resolved 表示调用方已在装配阶段解析过路径，避免每条命令重复 resolve。
    ws_root = workspace_dir if _pre_resolved or workspace_dir is None else workspace_dir.resolve()
    for segment in segments:
        # 逐段检查命令，支持 "cd x && rm y" 这类复合命令。
        if (reason := _check_segment(segment, ws_root)) is not None:
            return reason

    return _check_sensitive_paths(
        all_tokens,
        ws_root=ws_root,
        protected_files=protected_files if _pre_resolved else tuple(p.resolve() for p in protected_files),
        isolated_roots=isolated_roots if _pre_resolved else tuple((r.resolve(), u) for r, u in isolated_roots),
    )


class ShellGuardMiddleware(AgentMiddleware):
    """仅预检明确高危命令、工作区外 rm 与敏感路径，其余指令全部放行。"""

    def __init__(
        self,
        *,
        workspace_dir: Path | None = None,
        protected_files: tuple[Path, ...] = (),
        isolated_roots: tuple[tuple[Path, str], ...] = (),
    ) -> None:
        """在装配阶段预解析当前会话工作区与受保护边界，避免每次执行重复系统调用。"""
        self.workspace_dir = workspace_dir.resolve() if workspace_dir is not None else None
        self.protected_files = tuple(path.resolve() for path in protected_files)
        self.isolated_roots = tuple((root.resolve(), user_id) for root, user_id in isolated_roots)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """拦截黑名单高危命令与越界路径，其余命令交由原生 execute 工具执行。"""
        call = request.tool_call
        # 只做 Shell 命令预检，其他工具不经过黑名单。
        if call["name"] != "execute":
            return await handler(request)
        command = call["args"].get("command")
        # 参数类型异常交给原生工具自行校验并返回错误。
        if not isinstance(command, str):
            return await handler(request)
        if reason := check_command(
            command,
            workspace_dir=self.workspace_dir,
            protected_files=self.protected_files,
            isolated_roots=self.isolated_roots,
            _pre_resolved=True,
        ):
            # 返回配对的错误回执，模型可据此调整命令而不是让整轮运行失败。
            return ToolMessage(
                content=reason,
                tool_call_id=call["id"],
                name=call["name"],
                status="error",
            )
        return await handler(request)

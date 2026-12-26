"""业务与 Agent 共用的路径解析、原子写入、产物文件扫描、安全下载与面向用户的路径脱敏。"""

# 内部路径只在工具与持久化上下文中使用；PublicPathFilter/PublicPathStream 负责所有用户可见出口。

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
import stat
import weakref
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from uuid import uuid4

MAX_OUTPUT_BYTES = 128 * 1024 * 1024
# output 递归扫描只服务于交付目录：限制深度与文件数，避免异常目录树拖慢列表和终态校验。
_MAX_OUTPUT_DEPTH = 16
_MAX_OUTPUT_FILES = 1000
mimetypes.add_type("application/json", ".excalidraw")
_PATH_LOCKS: weakref.WeakValueDictionary[Path, asyncio.Lock] = weakref.WeakValueDictionary()


def path_lock(path: Path) -> asyncio.Lock:
    """按规范化物理路径返回进程内共享异步锁，空闲时自动回收。"""
    resolved = path.resolve()
    lock = _PATH_LOCKS.get(resolved)
    if lock is None:
        lock = asyncio.Lock()
        _PATH_LOCKS[resolved] = lock
    return lock


class UnsafePathError(ValueError):
    """请求的文件路径不合法。"""


@dataclass(frozen=True)
class OutputFileEntry:
    """可下载产物的相对路径与基础文件信息。"""

    name: str
    size: int
    modified_at: datetime


def safe_join(root: Path, *segments: str) -> Path:
    """解析业务文件路径，拒绝绝对路径、目录穿越及符号链接。"""
    base = root.resolve()
    relative = Path(*segments)
    if relative.is_absolute():
        raise UnsafePathError("非法文件路径")

    path = base / relative
    try:
        resolved = path.resolve()
    except (ValueError, RuntimeError, OSError) as exc:
        raise UnsafePathError("非法文件路径") from exc

    if resolved != path:
        raise UnsafePathError("禁止符号链接或目录穿越")

    return resolved


def real_path(path: Path) -> Path:
    """返回跟随符号链接后的真实绝对路径。"""
    try:
        return path.resolve()
    except (ValueError, RuntimeError, OSError) as exc:
        raise UnsafePathError("非法文件路径") from exc


def ensure_within(path: Path, roots: Sequence[Path], *, follow: bool = True) -> Path:
    """校验目标真实路径位于任一授权根目录内；删除符号链接本身时只校验父目录归属。"""
    if follow:
        resolved = real_path(path)
        if not any(resolved.is_relative_to(real_path(root)) for root in roots):
            raise UnsafePathError("禁止访问当前会话工作区之外的文件")
        return resolved
    parent = real_path(path.parent)
    if not any(parent.is_relative_to(real_path(root)) for root in roots):
        raise UnsafePathError("禁止访问当前会话工作区之外的文件")
    return path.parent / path.name


def ensure_single_link(path: Path) -> None:
    """拒绝不可信的多链接普通文件，避免经由硬链接越权访问其他数据。"""
    try:
        info = path.lstat()
    except OSError:
        return
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        raise UnsafePathError("禁止访问不可信的多链接普通文件")


@contextmanager
def open_verified_regular(path: Path) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    """不跟随符号链接打开普通文件，并对同一文件描述符校验单硬链接。

    校验与读取共享同一个已打开的文件描述符，避免路径校验后再次按路径打开时，
    文件被并发替换为符号链接或硬链接而绕过访问边界。调用方负责按需捕获
    ``UnsafePathError`` 与 ``OSError``。
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise UnsafePathError("仅允许读取工作区普通文件")
        if info.st_nlink != 1:
            raise UnsafePathError("禁止访问不可信的多链接普通文件")
        source = os.fdopen(fd, "rb")
        fd = -1  # 所有权移交文件对象，后续由 with 关闭
        with source:
            yield source, info
    finally:
        if fd >= 0:
            os.close(fd)


def read_verified_bytes(path: Path) -> bytes:
    """通过受验证的普通文件描述符读取完整字节内容。"""
    with open_verified_regular(path) as (source, _info):
        return source.read()


def guess_mime(filename: str) -> str:
    """根据产物扩展名返回下载 MIME 类型。"""
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def _is_valid_output(info: os.stat_result) -> bool:
    """判断产物是否为非空、非硬链接且未超限的文件。"""
    return info.st_nlink == 1 and 0 < info.st_size <= MAX_OUTPUT_BYTES


def scan_output_files(output_dir: Path) -> list[OutputFileEntry]:
    """递归扫描受管 output 下的可交付普通文件，跳过隐藏项、链接与无效文件。

    目录遍历只发生在 output 内并受深度、文件数约束，不触碰用户附件或 .temp 中间文件。
    """
    if not output_dir.is_dir():
        return []
    entries: list[OutputFileEntry] = []
    stack: list[tuple[Path, int]] = [(output_dir, 0)]
    while stack and len(entries) < _MAX_OUTPUT_FILES:
        directory, depth = stack.pop()
        try:
            with os.scandir(directory) as iterator:
                children = sorted(iterator, key=lambda item: item.name)
        except OSError:
            continue
        subdirectories: list[Path] = []
        for child in children:
            if child.name.startswith("."):
                continue
            try:
                # 不跟随符号链接，避免嵌套链接目录把扫描带到工作区之外。
                info = child.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                if depth < _MAX_OUTPUT_DEPTH:
                    subdirectories.append(Path(child.path))
                continue
            if not stat.S_ISREG(info.st_mode) or not _is_valid_output(info):
                continue
            entries.append(OutputFileEntry(
                name=Path(child.path).relative_to(output_dir).as_posix(),
                size=info.st_size,
                modified_at=datetime.fromtimestamp(info.st_mtime, tz=timezone.utc),
            ))
            if len(entries) >= _MAX_OUTPUT_FILES:
                break
        # 反转压栈顺序，保持按文件名深度优先的可预测遍历顺序。
        stack.extend((path, depth + 1) for path in reversed(subdirectories))
    return entries


def list_output_files(
    workspace_root: Path,
    user_id: str,
    conversation_id: str,
) -> list[OutputFileEntry]:
    """列出 output 内（含语义子目录）可下载的普通文件，按修改时间倒序返回。"""
    try:
        output = safe_join(workspace_root, user_id, conversation_id, "output")
    except UnsafePathError:
        return []

    entries = scan_output_files(output)
    return sorted(entries, key=lambda entry: entry.modified_at, reverse=True)


def resolve_output_file(
    workspace_root: Path,
    user_id: str,
    conversation_id: str,
    file_path: str,
) -> Path:
    """解析 output 下载路径，仅允许非隐藏相对路径与受验证的普通文件。"""
    output = safe_join(workspace_root, user_id, conversation_id, "output")
    normalized = file_path.strip()
    relative = Path(normalized)
    parts = relative.parts
    if (
        not normalized
        or "\\" in normalized
        or "\x00" in normalized
        or relative.is_absolute()
        or not parts
        or len(parts) > _MAX_OUTPUT_DEPTH
        or any(
            part in {"", ".", ".."} or part.startswith(".")
            for part in parts
        )
    ):
        raise UnsafePathError("仅允许访问 output 内的非隐藏相对文件路径")

    path = safe_join(output, *parts)
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise FileNotFoundError("产物不存在") from exc
    if not stat.S_ISREG(info.st_mode):
        raise UnsafePathError("仅允许访问 output 内的普通文件")
    if not _is_valid_output(info):
        raise UnsafePathError("产物不可下载")
    return path


def write_atomic(path: Path, data: bytes, *, private: bool = False) -> None:
    """以随机独占临时文件原子发布内容：普通文件遵循 umask 并保留既有 rwx 权限，私有文件保持私有。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    if not private:
        try:
            info = path.lstat()
        except OSError:
            info = None
        if info is not None and stat.S_ISREG(info.st_mode):
            existing_mode = stat.S_IMODE(info.st_mode) & 0o777
    temporary: Path | None = None
    try:
        for _ in range(32):
            candidate = path.parent / f".upload-{uuid4().hex}"
            try:
                fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o666)
            except FileExistsError:
                continue
            temporary = candidate
            break
        else:
            raise OSError("无法创建临时写入文件")
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            if existing_mode is not None:
                os.fchmod(file.fileno(), existing_mode)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


# 用户侧只能看到交付文件名或内部资源类别，不能看到工作区、挂载或宿主目录。
_PUBLIC_MOUNT_LABELS = {
    "output": "交付文件",
    "attachments": "附件",
    "skills": "技能资料",
    "memory": "学习画像",
    ".temp": "临时文件",
}
_PUBLIC_MOUNT_NAMES = tuple(_PUBLIC_MOUNT_LABELS)
_PUBLIC_PATH_STOP = r"\s`\"'<>()\[\]{}（），。；：、！？【】《》「」『』,;"
_PUBLIC_DELIMITERS = frozenset(" \t\r\n`\"'<>()[]{}（），。；：、！？【】《》「」『』,;")
# 路径起始边界排除英文单词、URL 和相对前缀，中文与 Markdown 分隔符允许直接相连。
_PUBLIC_BOUNDARY_BLOCKED = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_/:-."
)
_PUBLIC_AFTER_BLOCKED = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
)
_PUBLIC_TRAILING_PUNCTUATION = ".,;:!?"
_PUBLIC_VARIABLE_KINDS = {
    "SKILLS_DIR": "skills",
    "WORKSPACE": "workspace",
    "HOME": "workspace",
    "TMPDIR": ".temp",
}
_PUBLIC_VARIABLE_RE = re.compile(
    r"^\$(?:\{(?P<braced>[A-Z_]+)\}|(?P<plain>[A-Z_]+))(?:/(?P<rest>.*))?$",
    re.DOTALL,
)


def _public_label(kind: str, rest: str) -> str:
    """把内部挂载类别和剩余相对路径压缩成用户可见标签。"""
    if kind == "output":
        name = PurePosixPath(rest.strip("/")).name if rest.strip("/") else ""
        return name or _PUBLIC_MOUNT_LABELS["output"]
    if kind == "workspace":
        # 非挂载目录的工作区文件也是执行过程资料，只显示类别，不泄露顶层文件名。
        parts = [part for part in rest.split("/") if part]
        if parts and parts[0] in _PUBLIC_MOUNT_LABELS:
            return _public_label(parts[0], "/".join(parts[1:]))
        return "文件"
    return _PUBLIC_MOUNT_LABELS[kind]


class PublicPathFilter:
    """把用户可见文本中的内部路径改写为交付文件名或资源类别，外部/用户路径保持原样。"""

    def __init__(
        self,
        *,
        workspace_dir: Path | None = None,
        memory_dir: Path | None = None,
        skills_dir: Path | None = None,
    ) -> None:
        """绑定当前会话授权根目录；未传入的根只匹配固定虚拟挂载。"""
        root_specs: list[tuple[str, str]] = []
        for path, kind in (
            (workspace_dir, "workspace"),
            (memory_dir, "memory"),
            (skills_dir, "skills"),
        ):
            if path is None:
                continue
            raw = str(path).rstrip("/")
            resolved = str(path.resolve()).rstrip("/")
            if raw:
                root_specs.append((raw, kind))
            if resolved and resolved != raw:
                root_specs.append((resolved, kind))
        # 长根优先，避免子目录根被更短的父级根抢先匹配。
        root_specs.sort(key=lambda item: len(item[0]), reverse=True)
        roots: list[tuple[str, str]] = []
        seen_roots: set[str] = set()
        for text, kind in root_specs:
            if text in seen_roots:
                continue
            seen_roots.add(text)
            roots.append((text, kind))
        self._roots: tuple[tuple[str, str], ...] = tuple(roots)
        self._pattern = self._build_pattern()
        self._starters = self._build_starters()

    def _build_pattern(self) -> re.Pattern[str]:
        """编译匹配真实授权根、虚拟挂载和 shell 变量路径的表达式。"""
        stop = _PUBLIC_PATH_STOP
        mount_alt = "|".join(re.escape(name) for name in _PUBLIC_MOUNT_NAMES)
        parts = [
            rf"{re.escape(root)}(?![A-Za-z0-9_-])(?:/[^{stop}]*)?"
            for root, _kind in self._roots
        ]
        parts.extend((
            rf"/(?:{mount_alt})(?![A-Za-z0-9_-])(?:/[^{stop}]*)?",
            rf"(?:\./)?(?:{mount_alt})/[^{stop}]*",
            r"\.temp(?![A-Za-z0-9_-])",
            rf"\$(?:\{{(?:{'|'.join(_PUBLIC_VARIABLE_KINDS)})\}}|"
            rf"(?:{'|'.join(_PUBLIC_VARIABLE_KINDS)}))(?![A-Za-z0-9_])(?:/[^{stop}]*)?",
        ))
        return re.compile(r"(?<![A-Za-z0-9_./:-])(?:" + "|".join(parts) + ")")

    def _build_starters(self) -> tuple[tuple[str, bool], ...]:
        """构造流式识别用的内部路径起始词及是否要求右侧边界。"""
        starters: set[tuple[str, bool]] = set()
        for root, _kind in self._roots:
            starters.add((root, True))
        for name in _PUBLIC_MOUNT_NAMES:
            starters.add((f"/{name}", True))
            starters.add((f"{name}/", False))
            starters.add((f"./{name}/", False))
        starters.add((".temp", True))
        starters.add(("./.temp", True))
        for name in _PUBLIC_VARIABLE_KINDS:
            starters.add((f"${name}", True))
            starters.add((f"${{{name}}}", True))
        return tuple(sorted(starters, key=lambda item: len(item[0]), reverse=True))

    def _label_reference(self, raw: str) -> str:
        """识别单个内部路径引用并返回类别/交付文件名，保留句末标点。"""
        suffix = ""
        while raw and raw[-1] in _PUBLIC_TRAILING_PUNCTUATION:
            suffix = raw[-1] + suffix
            raw = raw[:-1]
        if not raw:
            return suffix
        for root, kind in self._roots:
            if raw == root or raw.startswith(f"{root}/"):
                return _public_label(kind, raw[len(root):].lstrip("/")) + suffix
        variable = _PUBLIC_VARIABLE_RE.fullmatch(raw)
        if variable is not None:
            name = variable.group("braced") or variable.group("plain")
            kind = _PUBLIC_VARIABLE_KINDS.get(name or "")
            if kind is not None:
                return _public_label(kind, variable.group("rest") or "") + suffix
        normalized = raw[2:] if raw.startswith("./") else raw
        absolute = normalized.startswith("/")
        body = normalized.lstrip("/")
        first, _, rest = body.partition("/")
        if first in _PUBLIC_MOUNT_LABELS:
            return _public_label(first, rest) + suffix
        # 无法归类的内部绝对路径只显示类别；普通外部相对路径不在匹配分支内。
        return ("文件" if absolute else normalized) + suffix

    def _text_inline(self, value: str) -> str:
        """替换单行文本中的内部路径引用。"""
        return self._pattern.sub(lambda match: self._label_reference(match.group(0)), value)

    def text(self, value: str) -> str:
        """改写文本中出现的内部路径；围栏代码块、外部 URL 与普通相对路径保持原样。"""
        if not value:
            return value
        if "```" not in value and "~~~" not in value:
            return self._text_inline(value)
        # 围栏代码块可能是用户要求的代码内容，只过滤块外的说明文字。
        lines = value.splitlines(keepends=True)
        in_fence = False
        out: list[str] = []
        for line in lines:
            if line.lstrip().startswith(("```", "~~~")):
                in_fence = not in_fence
                out.append(line)
            elif in_fence:
                out.append(line)
            else:
                out.append(self._text_inline(line))
        return "".join(out)

    def path_label(self, value: str) -> str:
        """把单个文件/目录路径参数压缩为用户可见标签，保证不包含目录。"""
        normalized = value.strip()
        if not normalized or normalized in {"/", ".", "./"}:
            return "当前会话"
        # 路径参数直接按完整值识别，不受自然语言空格分词限制。
        replaced = self._label_reference(normalized)
        if replaced != normalized:
            return replaced
        if normalized.startswith("/"):
            return "文件"
        name = PurePosixPath(normalized.replace("\\", "/")).name
        return name if name not in {"", ".", ".."} else "文件"

    def tool_args(self, tool_name: str, value: Any) -> Any:
        """递归清理写入进度/历史页的工具参数；文件内容本身保持原样不被改写。"""
        if isinstance(value, dict):
            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                if key in {"file_path", "path"} and isinstance(item, str):
                    cleaned[key] = self.path_label(item)
                elif (
                    tool_name in {"write_file", "edit_file"}
                    and key in {"content", "old_string", "new_string"}
                ):
                    cleaned[key] = item
                elif isinstance(item, str):
                    cleaned[key] = self.text(item)
                elif isinstance(item, (dict, list)):
                    cleaned[key] = self.tool_args(tool_name, item)
                else:
                    cleaned[key] = item
            return cleaned
        if isinstance(value, list):
            return [self.tool_args(tool_name, item) for item in value]
        return self.text(value) if isinstance(value, str) else value

    def _is_boundary(self, previous: str | None) -> bool:
        """判断起始词左侧是否为允许的文本边界。"""
        return not previous or previous not in _PUBLIC_BOUNDARY_BLOCKED

    def _find_starter(self, text: str, previous: str | None) -> tuple[int, str] | None:
        """查找文本中最早的合法内部路径起始词，同位置优先最长匹配。"""
        best: tuple[int, int, str] | None = None
        for starter, needs_after in self._starters:
            search_from = 0
            while True:
                index = text.find(starter, search_from)
                if index < 0:
                    break
                before = previous if index == 0 else text[index - 1]
                after_index = index + len(starter)
                after = text[after_index] if after_index < len(text) else None
                valid = self._is_boundary(before) and not (
                    needs_after and after is not None and after in _PUBLIC_AFTER_BLOCKED
                )
                if valid:
                    rank = (index, -len(starter), starter)
                    if best is None or rank[:2] < best[:2]:
                        best = rank
                    break
                search_from = index + 1
        return (best[0], best[2]) if best is not None else None

    def _partial_starter_len(self, text: str, previous: str | None) -> int:
        """返回文本末尾可能尚未收齐的起始词前缀长度，用于流式暂停输出。"""
        max_len = max(len(starter) for starter, _ in self._starters) - 1
        limit = min(len(text), max_len)
        for size in range(limit, 0, -1):
            suffix = text[-size:]
            before = text[-size - 1] if len(text) > size else previous
            if before is not None and not self._is_boundary(before):
                continue
            if any(starter.startswith(suffix) and len(starter) > size for starter, _ in self._starters):
                return size
        return 0


class PublicPathStream:
    """对增量助手文本应用 PublicPathFilter；围栏代码块原样输出，路径 token 跨分片收敛后替换。"""

    def __init__(self, paths: PublicPathFilter) -> None:
        """绑定共享过滤器并初始化围栏和路径尾缓冲。"""
        self._paths = paths
        self._raw_buffer = ""
        self._in_fence = False
        self._buffer = ""
        self._prev = ""

    def feed(self, chunk: str) -> str:
        """追加模型分片并返回当前可安全输出的文本。"""
        if not chunk:
            return ""
        self._raw_buffer += chunk
        out: list[str] = []
        while self._raw_buffer:
            fence = self._find_fence(self._raw_buffer)
            if fence is None:
                hold = self._partial_fence_len(self._raw_buffer)
                emit = self._raw_buffer[:-hold] if hold else self._raw_buffer
                self._raw_buffer = self._raw_buffer[-hold:] if hold else ""
                out.append(self._emit_raw(emit))
                break
            index, marker = fence
            before = self._raw_buffer[:index]
            self._raw_buffer = self._raw_buffer[index + len(marker):]
            out.append(self._emit_raw(before))
            if not self._in_fence:
                # 进入围栏前先结束块外路径 token，避免把代码围栏吞进未闭合路径。
                out.append(self._finish_filtered())
            out.append(marker)
            self._in_fence = not self._in_fence
        return "".join(out)

    def finish(self) -> str:
        """消息结束时输出缓冲与路径流中的剩余文本，确保末尾路径也被替换。"""
        out: list[str] = []
        if self._raw_buffer:
            out.append(self._emit_raw(self._raw_buffer))
            self._raw_buffer = ""
        out.append(self._finish_filtered())
        return "".join(out)

    def _emit_raw(self, text: str) -> str:
        """围栏内原样输出，围栏外送入路径过滤器。"""
        if not text:
            return ""
        return text if self._in_fence else self._feed_filtered(text)

    @staticmethod
    def _find_fence(text: str) -> tuple[int, str] | None:
        """查找当前缓冲区中最早的 Markdown 代码围栏标记。"""
        candidates = [
            (index, marker)
            for marker in ("```", "~~~")
            if (index := text.find(marker)) >= 0
        ]
        return min(candidates, key=lambda item: item[0]) if candidates else None

    @staticmethod
    def _partial_fence_len(text: str) -> int:
        """保留末尾可能是围栏标记前缀的反引号/波浪号。"""
        for size in (2, 1):
            if text.endswith("`" * size) or text.endswith("~" * size):
                return size
        return 0

    def _feed_filtered(self, chunk: str) -> str:
        """路径过滤核心的增量入口。"""
        self._buffer += chunk
        return self._drain(final=False)

    def _finish_filtered(self) -> str:
        """路径过滤核心的结束冲刷。"""
        return self._drain(final=True)

    def _drain(self, *, final: bool) -> str:
        """从缓冲区提取安全文本和完整内部路径；未闭合的路径留待下一分片。"""
        out: list[str] = []
        paths = self._paths
        while self._buffer:
            found = paths._find_starter(self._buffer, self._prev or None)
            if found is None:
                if final:
                    text = self._buffer
                    self._buffer = ""
                    out.append(text)
                    self._prev = text[-1] if text else self._prev
                    break
                keep = paths._partial_starter_len(self._buffer, self._prev or None)
                if keep:
                    cut = len(self._buffer) - keep
                    if cut == 0:
                        break
                    text = self._buffer[:cut]
                    self._buffer = self._buffer[cut:]
                else:
                    text = self._buffer
                    self._buffer = ""
                out.append(text)
                self._prev = text[-1] if text else self._prev
                continue
            index, _starter = found
            if index:
                text = self._buffer[:index]
                self._buffer = self._buffer[index:]
                out.append(text)
                self._prev = text[-1] if text else self._prev
            delimiter = next(
                (idx for idx, char in enumerate(self._buffer) if char in _PUBLIC_DELIMITERS),
                None,
            )
            if delimiter is None:
                if not final:
                    break
                token = self._buffer
                self._buffer = ""
            else:
                token = self._buffer[:delimiter]
                self._buffer = self._buffer[delimiter:]
            replacement = paths._label_reference(token)
            out.append(replacement)
            self._prev = replacement[-1] if replacement else self._prev
        return "".join(out)

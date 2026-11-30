"""Workspace mutations and bounded local code search, shared by the tool gateway."""

import difflib
import fnmatch
import os
import tempfile
import time
import asyncio
from contextlib import AsyncExitStack

import regex


SKIP = {".git", "node_modules", ".venv", "__pycache__"}


def normalized(path):
    return os.path.normcase(str(path.resolve()))


class FileOperations:
    async def apply_patch(self, args, context):
        from app.tools.patches import parse_patch, apply_to_text, diff_text

        changes = parse_patch(args["patch"])
        paths = [self.path(item["path"]) for item in changes]
        if len({normalized(path) for path in paths}) != len(paths):
            raise ValueError("一个补丁中同一文件只能声明一次")
        async with AsyncExitStack() as stack:
            for path in sorted(paths, key=normalized):
                await stack.enter_async_context(self.file_lock(path))

            def transaction():
                prepared, written = [], []
                for path, item in zip(paths, changes):
                    self.path(str(path))
                    exists = path.exists()
                    if (item["action"] == "added") == exists:
                        raise ValueError("新增文件已存在，或修改/删除文件不存在")
                    if exists:
                        self.require_read(path, context)
                        if path.stat().st_size > 1_000_000:
                            raise ValueError("补丁文件超过 1MB")
                    old = path.read_text(encoding="utf-8") if exists else ""
                    new = apply_to_text(old, item)
                    if new is not None and len(new.encode("utf-8")) > 1_000_000:
                        raise ValueError("补丁结果超过 1MB")
                    prepared.append((path, item, old, new))
                try:
                    for path, item, old, new in prepared:
                        written.append((path, item, old))
                        if new is None:
                            self.path(str(path))
                            path.unlink()
                        else:
                            self.atomic_text(path, new)
                except BaseException:
                    for path, item, old in reversed(written):
                        if item["action"] == "added":
                            path.unlink(missing_ok=True)
                        else:
                            self.atomic_text(path, old)
                    raise
                return {
                    "files": [
                        {
                            "path": str(path.relative_to(self.root)),
                            "action": item["action"],
                            "diff": diff_text(str(path.relative_to(self.root)), old, new),
                        }
                        for path, item, old, new in prepared
                    ]
                }

            worker = asyncio.create_task(asyncio.to_thread(transaction))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker
                raise

    def require_read(self, path, context):
        if path.exists() and normalized(path) not in context.get("read_paths", []):
            raise PermissionError("覆盖或修改已有文件前，请先调用 read_file 读取该文件当前内容")

    def atomic_text(self, path, content):
        # Re-resolve under the lock; reject a directory symlink changed after initial validation.
        self.path(str(path))
        if len(content.encode("utf-8")) > 1_000_000:
            raise ValueError("写入后文件超过 1MB")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False
            ) as output:
                from pathlib import Path

                temporary = Path(output.name)
                output.write(content)
            self.path(str(path))
            os.replace(temporary, path)
        finally:
            if temporary and temporary.exists():
                temporary.unlink()

    async def str_replace(self, args, context):
        path = self.path(args["path"])

        def replace():
            self.require_read(path, context)
            if path.stat().st_size > 1_000_000:
                raise ValueError("文件超过 1MB，请分段处理")
            old = path.read_text(encoding="utf-8")
            needle = args["old_str"]
            if not needle:
                raise ValueError("old_str 不能为空")
            count = old.count(needle)
            if not count:
                raise ValueError("未找到要替换的精确文本")
            if count > 1 and not args.get("replace_all", False):
                raise ValueError("目标文本出现多次，请提供更多上下文或设置 replace_all=true")
            new = old.replace(needle, args["new_str"], -1 if args.get("replace_all", False) else 1)
            self.atomic_text(path, new)
            diff = "".join(
                difflib.unified_diff(
                    old.splitlines(True), new.splitlines(True), fromfile=str(path.name), tofile=str(path.name)
                )
            )[:12000]
            return {
                "path": str(path.relative_to(self.root)),
                "replacements": count if args.get("replace_all", False) else 1,
                "diff": diff,
            }

        return await self.file_io(path, replace)

    def walk_files(self, root):
        started, count = time.monotonic(), 0
        if root.is_file():
            yield root
            return
        for directory, dirs, files in os.walk(root, followlinks=False):
            from pathlib import Path

            base = Path(directory)
            count += 1
            if count > 20000 or time.monotonic() - started > 3:
                raise TimeoutError("检索已达到扫描预算，请缩小目录范围")
            dirs[:] = [d for d in dirs if d not in SKIP and not (base / d).is_symlink()]
            for name in files:
                path = base / name
                count += 1
                if count > 20000 or time.monotonic() - started > 3:
                    raise TimeoutError("检索已达到扫描预算，请缩小目录范围")
                if not path.is_symlink() and path.resolve().is_relative_to(root):
                    yield path

    @staticmethod
    def matches_glob(relative, pattern):
        return fnmatch.fnmatch(relative, pattern) or (
            pattern.startswith("**/") and fnmatch.fnmatch(relative, pattern[3:])
        )

    async def glob(self, args, _):
        root = self.local_path(args.get("path", "."))

        def find():
            matches, truncated = [], False
            try:
                for path in self.walk_files(root):
                    relative = path.relative_to(root).as_posix() if root.is_dir() else path.name
                    if self.matches_glob(relative, args["pattern"]):
                        if len(matches) >= args.get("max_results", 200):
                            truncated = True
                            break
                        matches.append(str(path))
            except TimeoutError:
                truncated = True
            return {"root": str(root), "matches": matches, "truncated": truncated}

        return await self.file_io(root, find)

    async def grep(self, args, _):
        root = self.local_path(args.get("path", "."))
        if len(args["pattern"]) > 2000:
            raise ValueError("正则表达式过长，请缩小匹配条件")
        try:
            pattern = regex.compile(args["pattern"])
        except regex.error as exc:
            raise ValueError("正则表达式无效") from exc

        def find():
            matches, truncated = [], False
            started = time.monotonic()
            try:
                for path in self.walk_files(root):
                    relative = path.relative_to(root).as_posix() if root.is_dir() else path.name
                    if (
                        not self.matches_glob(relative, args.get("glob_filter", "*"))
                        or path.stat().st_size > 2_000_000
                    ):
                        continue
                    try:
                        text = path.read_text(encoding="utf-8")
                    except (UnicodeError, OSError):
                        continue
                    if "\x00" in text:
                        continue
                    for number, line in enumerate(text.splitlines(), 1):
                        if time.monotonic() - started > 3:
                            raise TimeoutError()
                        if pattern.search(line, timeout=0.02):
                            if len(matches) >= args.get("max_results", 100):
                                raise TimeoutError()
                            matches.append({"path": str(path), "line": number, "text": line[:300]})
            except TimeoutError:
                truncated = True
            return {"root": str(root), "matches": matches, "truncated": truncated}

        return await self.file_io(root, find)

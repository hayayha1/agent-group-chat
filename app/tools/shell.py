import asyncio
import os
import signal
from pathlib import Path
from uuid import uuid4


class ShellRunner:
    def __init__(self, settings, root):
        self.settings, self.root = settings, root

    def readonly_argv(self, command):
        parts = command.strip().split()
        if os.name == "nt" and parts[0].lower() in {"dir", "ver"}:
            shell = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/cmd.exe"
            return [str(shell), "/D", "/C", parts[0]]
        # Resolve native programs without cwd lookup or scripts placed by an Agent in the workspace.
        directories = (
            [str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32")]
            if os.name == "nt"
            else ["/usr/bin", "/bin"]
        )
        directories.extend(part for part in os.environ.get("PATH", "").split(os.pathsep) if part)
        for directory in directories:
            candidate = (Path(directory) / (parts[0] + (".exe" if os.name == "nt" else ""))).resolve()
            if candidate.is_relative_to(self.root) or not candidate.is_file():
                continue
            if os.name == "nt" or os.access(candidate, os.X_OK):
                return [str(candidate), *parts[1:]]
        raise RuntimeError("找不到可信位置的只读程序；请使用完整命令并手动审批")

    async def remove_container(self, name):
        try:
            process = await asyncio.create_subprocess_exec(
                "docker",
                "rm",
                "-f",
                name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(process.wait(), 8)
            except TimeoutError:
                process.kill()
                await process.wait()
        except OSError:
            pass

    async def kill(self, process):
        if process.returncode is not None:
            return
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(process.pid),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await process.wait()

    async def run(self, command, reviewed_readonly=False):
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC", "PATHEXT", "LANG"}
        }
        options = dict(
            cwd=self.root, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        if os.name != "nt":
            options["start_new_session"] = True
        container = None
        if self.settings.shell_sandbox_mode == "docker":
            image = self.settings.shell_docker_image
            if not image or image.startswith("-") or any(c.isspace() for c in image):
                raise ValueError("Docker 镜像名称无效")
            container = "workbench-" + uuid4().hex
            argv = [
                "docker",
                "run",
                "--rm",
                "--name",
                container,
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--memory",
                "1g",
                "--cpus",
                "1",
                "--pids-limit",
                "128",
                "--network",
                "none",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=128m",
                "-v",
                f"{self.root}:/workspace",
                "-w",
                "/workspace",
                image,
                "sh",
                "-c",
                command,
            ]
            try:
                process = await asyncio.create_subprocess_exec(*argv, **options)
            except FileNotFoundError as exc:
                raise RuntimeError(
                    "未找到 Docker，请安装并启动 Docker，或将 SHELL_SANDBOX_MODE 改为 host"
                ) from exc
        elif reviewed_readonly:
            process = await asyncio.create_subprocess_exec(*self.readonly_argv(command), **options)
        else:
            process = await asyncio.create_subprocess_shell(command, **options)
        output = bytearray()

        async def read():
            while part := await process.stdout.read(8192):
                output.extend(part[: max(0, 100_000 - len(output))])
            await process.wait()

        try:
            await asyncio.wait_for(read(), self.settings.shell_timeout)
        except (TimeoutError, asyncio.CancelledError) as exc:
            await self.kill(process)
            if isinstance(exc, TimeoutError):
                raise RuntimeError(f"命令执行超过 {self.settings.shell_timeout:g} 秒，已终止") from exc
            raise
        finally:
            if container:
                await self.remove_container(container)
        text = output.decode(errors="replace")
        if (
            container
            and process.returncode != 0
            and any(
                x in text.lower()
                for x in (
                    "cannot connect",
                    "daemon is not running",
                    "error during connect",
                    "failed to connect",
                )
            )
        ):
            raise RuntimeError("Docker 服务未启动或无法连接，请先启动 Docker")
        return {"exit_code": process.returncode, "output": text}

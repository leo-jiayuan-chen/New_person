"""更新脚本。真的跑 update.sh，git 是真的，python / systemctl / journalctl 是假的。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.run(
        ["git", *who, *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _fake(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def test_a_version_that_fails_the_check_is_not_left_on_disk(tmp_path: Path) -> None:
    """check 没过：不重启，**盘上的代码也退回去**。修好之后再跑一次照常更新。

    原来只是不重启。可新代码已经在盘上了，她下一次崩溃、或者机器重启一次，
    起来的就是那个没过检查的版本，然后在崩溃循环里耗到熔断。
    """
    source, server = tmp_path / "source", tmp_path / "server"
    (source / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "update.sh", source / "scripts" / "update.sh")
    _git(source, "init", "-q", "-b", "main")
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "good")
    _git(tmp_path, "clone", "-q", str(source), str(server))
    good = _git(server, "rev-parse", "HEAD")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "systemctl.log"
    # check 过不过，只看盘上有没有 broken 这个文件
    _fake(bin_dir, "python", 'if [ "$3" = check ] && [ -e broken ]; then exit 1; fi')
    _fake(bin_dir, "systemctl", f'echo "$1" >> "{calls}"')
    _fake(bin_dir, "journalctl", "echo 记忆在 data/newperson.db")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PYTHON_BIN": str(bin_dir / "python"),
    }

    def update() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(server / "scripts" / "update.sh")],
            capture_output=True, text=True, env=env, check=False,
        )

    (source / "broken").write_text("x", encoding="utf-8")
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "bad")
    result = update()
    assert result.returncode == 1, result.stdout + result.stderr
    assert "没有重启" in result.stderr
    assert not calls.exists(), "没过检查还是动了服务"
    assert _git(server, "rev-parse", "HEAD") == good, "没过检查的代码留在了盘上"

    _git(source, "rm", "-q", "broken")
    _git(source, "commit", "-q", "-m", "fixed")
    result = update()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "restart" in calls.read_text(encoding="utf-8")
    assert _git(server, "rev-parse", "HEAD") == _git(source, "rev-parse", "HEAD")

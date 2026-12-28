"""仓库级规则守卫（2026-12-25）。

把原先只写在 `AGENTS.md`、且能由机器判定的约束固定下来：

1. `.env` 与本地 `scanner.db` 必须被 `.gitignore` 覆盖，且不得被 git 跟踪；
2. WAL 库备份必须走 `sqlite3` Online Backup API——直接复制主库文件只会拿到
   checkpoint 前的旧页，丢掉尚未落盘的 WAL 行。

生产代码的时间时区约束由 `pyproject.toml` 启用的 ruff `DTZ` 规则负责。
"""

from __future__ import annotations

import importlib.util
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GITIGNORE = ROOT / ".gitignore"
REPLAY_SCRIPT = ROOT / "scripts" / "replay_source_swap.py"


def test_gitignore_protects_env_and_local_db() -> None:
    entries = {
        line.strip()
        for line in GITIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert ".env" in entries
    for pattern in ("/*.db", "*.db-wal", "*.db-shm"):
        assert pattern in entries, f".gitignore 缺少本地数据库保护规则：{pattern}"


def test_env_and_db_files_are_not_tracked() -> None:
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    result = subprocess.run(  # noqa: S603 - 固定 git 子命令，无外部输入
        [git, "ls-files", "-z"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    )
    offenders: list[str] = []
    for path in result.stdout.decode("utf-8").split("\0"):
        if not path:
            continue
        name = Path(path).name
        if name == ".env" or (name.startswith(".env.") and not name.endswith((".example", ".sample", ".template"))):
            offenders.append(path)
        if path.endswith((".db", ".db-wal", ".db-shm")):
            offenders.append(path)
    assert not offenders, f"敏感文件或本地数据库不得入库：{offenders}"


def _load_replay_script():
    spec = importlib.util.spec_from_file_location("replay_source_swap_rules", REPLAY_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_wal_backup_preserves_uncheckpointed_rows(tmp_path: Path) -> None:
    """备份必须走 Online Backup API；把 `_backup_db` 换成文件 copy 时本测试会红。"""
    src = tmp_path / "src.db"
    dst = tmp_path / "dst.db"
    conn = sqlite3.connect(src)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE t (x TEXT)")
        conn.execute("INSERT INTO t VALUES ('wal-only')")
        conn.commit()
        assert (tmp_path / "src.db-wal").exists(), "测试前提失败：WAL 文件未生成"

        _load_replay_script()._backup_db(src, dst)

        backed = sqlite3.connect(dst)
        try:
            rows = backed.execute("SELECT x FROM t").fetchall()
        finally:
            backed.close()
        assert rows == [("wal-only",)], "备份丢掉了仅存在 WAL 中的行（疑似退化为文件复制）"
    finally:
        conn.close()

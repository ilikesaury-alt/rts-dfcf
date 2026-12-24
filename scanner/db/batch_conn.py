"""单轮写事务合并：把主循环内多次 `conn.commit()` 合并为一次物理 WAL 提交。

主连接在 `get_conn()` 创建为 `BatchConnection`；未开启批处理时行为与
`sqlite3.Connection` 完全一致。主循环调用 `begin_round_batch(conn)` 后：

- 模块内 `conn.commit()` 只把当前已写状态设为保存点（`SAVEPOINT`），不落盘；
- 模块内 `conn.rollback()` 只回滚到上一个模块边界，保留此前已提交模块的写入，
  保持各模块原有 fail-open 隔离语义；
- `end_round_batch(conn, commit=True)` 释放保存点后执行一次真实 `COMMIT`；
- `end_round_batch(conn, commit=False)` 回滚整轮未提交写入。

后台独立连接（如 local_view_cache 的 view_snapshot）不受影响，仍自行提交。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

_SP = "_rts_round_sp"


class BatchConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._batch_active = False
        self._batch_boundary = False

    def begin_round_batch(self) -> None:
        self._batch_active = True
        self._batch_boundary = False

    def commit(self) -> None:
        if not self._batch_active:
            super().commit()
        elif self.in_transaction:
            if self._batch_boundary:
                self.execute(f"RELEASE SAVEPOINT {_SP}")
            self.execute(f"SAVEPOINT {_SP}")
            self._batch_boundary = True

    def rollback(self) -> None:
        if not self._batch_active:
            super().rollback()
        elif not self.in_transaction:
            self._batch_boundary = False
        elif self._batch_boundary:
            self.execute(f"ROLLBACK TO SAVEPOINT {_SP}")
            self.execute(f"RELEASE SAVEPOINT {_SP}")
            self._batch_boundary = False
            if self.in_transaction:
                self.execute(f"SAVEPOINT {_SP}")
                self._batch_boundary = True
        else:
            super().rollback()

    def end_round_batch(self, *, commit: bool = True) -> None:
        if not self._batch_active:
            if not commit and self.in_transaction:
                super().rollback()
            return
        self._batch_active = False
        try:
            if self.in_transaction:
                if self._batch_boundary:
                    self.execute(f"RELEASE SAVEPOINT {_SP}")
                    self._batch_boundary = False
                if commit:
                    super().commit()
                else:
                    super().rollback()
            elif not commit:
                super().rollback()
        finally:
            self._batch_boundary = False


def begin_round_batch(conn: object) -> None:
    fn = getattr(conn, "begin_round_batch", None)
    if callable(fn):
        fn()


def end_round_batch(conn: object, *, commit: bool = True) -> None:
    fn = getattr(conn, "end_round_batch", None)
    if callable(fn):
        fn(commit=commit)


@contextmanager
def round_batch(conn: object) -> Iterator[None]:
    begin_round_batch(conn)
    try:
        yield
    except BaseException:
        try:
            end_round_batch(conn, commit=False)
        except sqlite3.Error:
            pass
        raise
    else:
        end_round_batch(conn, commit=True)

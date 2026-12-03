#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""[jonex] PG 批量写入的子批切分回归。

asyncpg 0.31 在**客户端侧**对单条语句的绑定参数设了硬上限（32767，prepared_stmt），
超过直接 `InterfaceError` —— 不是变慢，是报错，调大超时也绕不过去。

两条写入路径此前都把全部行塞进一次调用：

- ``PGDocStatusStorage.insert_if_absent``：一条多行 ``INSERT``，13 列/行
  ⇒ 最多 2520 行；超过即客户端硬错。
- ``PGVectorStorage.upsert``：单次 ``executemany`` 提交全部行。``executemany``
  不受绑定参数上限约束，但整笔调用会撞客户端 ``POSTGRES_COMMAND_TIMEOUT``
  （部署值 30s），一个大文档的 chunks 一次写不完就整批失败。

本文件用假连接锁住「按上限切批」这一契约，不连数据库。
"""

import asyncio
import re

import numpy as np

from lightrag.kg.postgres_impl import PGDocStatusStorage, PGVectorStorage
from lightrag.namespace import NameSpace


class _FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _FakeConnection:
    """记录调用并按 13 列/行回吐 id；绑参超上限立即失败（复现 asyncpg 行为）。"""

    def __init__(self, max_bind_params=32767, doc_status_columns=13):
        self.max_bind_params = max_bind_params
        self.doc_status_columns = doc_status_columns
        self.fetches = []
        self.executemany_calls = []
        self.transactions = 0

    def transaction(self):
        self.transactions += 1
        return _FakeTransaction()

    async def fetch(self, sql, *params):
        assert len(params) <= self.max_bind_params, (
            f"单条语句绑了 {len(params)} 个参数，超过 asyncpg 上限 "
            f"{self.max_bind_params} —— 客户端会直接 InterfaceError"
        )
        self.fetches.append((sql, params))
        # 索引 1 是 id（第 2 列）
        return [
            {"id": params[i + 1]}
            for i in range(0, len(params), self.doc_status_columns)
        ]

    async def executemany(self, sql, data):
        self.executemany_calls.append((sql, list(data)))


class _FakeDB:
    def __init__(self, conn):
        self.conn = conn

    async def _run_with_retry(self, fn, timing_label=None):
        return await fn(self.conn)


class _FakeEmbedding:
    def __init__(self, dim=3):
        self.dim = dim

    async def __call__(self, texts, context=None):
        return np.array([[0.1] * self.dim for _ in texts], dtype=np.float32)


def _doc_payload(n):
    return {
        f"doc-{i}": {
            "content_summary": "summary",
            "content_length": 1,
            "chunks_count": 1,
            "status": "pending",
            "file_path": f"/docs/{i}.md",
        }
        for i in range(n)
    }


def _placeholder_max(sql):
    return max(int(m) for m in re.findall(r"\$(\d+)", sql))


async def _insert_if_absent(total):
    storage = object.__new__(PGDocStatusStorage)
    storage.workspace = "ws"
    conn = _FakeConnection(PGDocStatusStorage._PG_MAX_BIND_PARAMS)
    storage.db = _FakeDB(conn)
    inserted = await storage.insert_if_absent(_doc_payload(total))
    return conn, inserted


def test_insert_if_absent_splits_at_bind_param_ceiling():
    per_stmt = PGDocStatusStorage._INSERT_BATCH_ROWS
    assert per_stmt == 2520, "13 列 × 2520 行 = 32760，再大就超 asyncpg 32767 上限"

    total = per_stmt * 2 + 5
    conn, inserted = asyncio.run(_insert_if_absent(total))

    assert len(conn.fetches) == 3, f"应切成 3 条语句，实际 {len(conn.fetches)}"
    assert [len(p) // 13 for _, p in conn.fetches] == [per_stmt, per_stmt, 5]
    for sql, params in conn.fetches:
        assert _placeholder_max(sql) == len(params), "占位符编号必须与参数个数一致"
    assert inserted == {f"doc-{i}" for i in range(total)}, "分批不能漏行"
    assert conn.transactions == 1, (
        "多条子批必须共享一个事务 —— 否则中途失败会留下部分 doc_status 行，"
        "调用方重试时这些文档会被判成「已存在」而永不进流水线"
    )


def test_insert_if_absent_single_batch_unchanged():
    conn, inserted = asyncio.run(_insert_if_absent(3))
    assert len(conn.fetches) == 1
    assert inserted == {"doc-0", "doc-1", "doc-2"}
    assert conn.transactions == 1


async def _vector_upsert(total):
    storage = object.__new__(PGVectorStorage)
    storage.workspace = "ws"
    storage.namespace = NameSpace.VECTOR_STORE_CHUNKS
    storage.table_name = "lightrag_vdb_chunks_verify"
    storage._max_batch_size = 4  # embedding 批次与写入批次相互独立
    storage._db_write_batch_size = 200
    storage.embedding_func = _FakeEmbedding()
    conn = _FakeConnection()
    storage.db = _FakeDB(conn)
    data = {
        f"chunk-{i}": {
            "tokens": 1,
            "chunk_order_index": i,
            "full_doc_id": "doc-1",
            "content": f"content-{i}",
            "file_path": "/docs/1.md",
        }
        for i in range(total)
    }
    await storage.upsert(data)
    return conn


def test_vector_upsert_splits_executemany_into_sub_batches():
    total = 501
    conn = asyncio.run(_vector_upsert(total))

    assert (
        len(conn.executemany_calls) == 3
    ), f"501 行、写入批次 200 ⇒ 3 次 executemany，实际 {len(conn.executemany_calls)}"
    sizes = [len(rows) for _, rows in conn.executemany_calls]
    assert sizes == [200, 200, 101]
    assert sum(sizes) == total
    assert conn.transactions == 1, "子批必须共享一个事务，保持整批要么全写要么全不写"


async def _doc_status_upsert(total):
    storage = object.__new__(PGDocStatusStorage)
    storage.workspace = "ws"
    storage.namespace = NameSpace.DOC_STATUS
    conn = _FakeConnection()
    storage.db = _FakeDB(conn)
    await storage.upsert(_doc_payload(total))
    return conn


def test_doc_status_upsert_sub_batches_inside_one_transaction():
    total = 501
    conn = asyncio.run(_doc_status_upsert(total))

    sizes = [len(rows) for _, rows in conn.executemany_calls]
    assert sizes == [200, 200, 101]
    assert conn.transactions == 1


if __name__ == "__main__":
    test_insert_if_absent_splits_at_bind_param_ceiling()
    test_insert_if_absent_single_batch_unchanged()
    test_vector_upsert_splits_executemany_into_sub_batches()
    test_doc_status_upsert_sub_batches_inside_one_transaction()
    print("ALL PASSED")

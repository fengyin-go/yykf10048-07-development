"""测试环境隔离：所有用例使用独立的临时 sqlite 库，且每个用例前重置为种子数据。"""
import json
import os
import tempfile

import pytest

_tmp = tempfile.mkdtemp(prefix="workbench-test-")
os.environ.setdefault("WORKBENCH_DB", os.path.join(_tmp, "test.sqlite3"))

from app.seed import SEED_ROWS  # noqa: E402
from app.store import store  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_seed_rows():
    """每个用例前把各模块记录重置为种子，避免跨用例的领域状态串扰。"""
    with store.connect() as db:
        for name, rows in SEED_ROWS.items():
            db.execute(
                "INSERT OR REPLACE INTO modules(name, records) VALUES (?,?)",
                (name, json.dumps(rows, ensure_ascii=False)),
            )
        db.commit()
    yield

"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from app.seed import SEED_ROWS


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            # 导出受理台账：每次清单导出的“受理材料”（条件、列、冻结行、交付进度）
            # 回写到这里，供中断重试与按受理回查。
            db.execute(
                "CREATE TABLE IF NOT EXISTS export_acceptances ("
                "id TEXT PRIMARY KEY, module TEXT NOT NULL, "
                "created_at TEXT NOT NULL, payload TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            # 同一笔业务办理可能回写关联模块（如结论审核锁定方案、
            # 登记异常自动生成偏差/安全记录）。这些关联模块的行在本事务内
            # 缓存并随主模块一起原子提交，避免跨模块改动被丢弃。
            transaction = {
                "db": db,
                "module": module,
                "records": records,
                "extra": {},
            }
            token = self.active.set(transaction)
            try:
                yield
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), module),
                )
                for extra_module, extra_rows in transaction["extra"].items():
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(extra_rows, ensure_ascii=False), extra_module),
                    )
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records = active["db"], active["module"], active["records"]
            if module == current:
                return records
            extra = active["extra"]
            if module in extra:
                return extra[module]
            extra_rows = self.read(db, module)
            extra[module] = extra_rows
            return extra_rows
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    # ---- 导出受理台账（交付结果回写各业务清单的受理记录） ----

    def save_export_acceptance(self, payload: dict[str, Any]) -> None:
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO export_acceptances "
                "(id, module, created_at, payload) VALUES (?, ?, ?, ?)",
                (
                    payload["ticket_id"],
                    payload["module"],
                    payload.get("created_at", ""),
                    json.dumps(payload, ensure_ascii=False),
                ),
            )

    def get_export_acceptance(self, ticket_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT payload FROM export_acceptances WHERE id=?", (ticket_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def list_export_acceptances(self, module: str | None = None) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            if module is None:
                rows = db.execute(
                    "SELECT payload FROM export_acceptances ORDER BY rowid DESC"
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT payload FROM export_acceptances WHERE module=? "
                    "ORDER BY rowid DESC",
                    (module,),
                ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()

"""扩展命令索引与命令行。所有写入共用索引锁，防止已删除的配置被旧窗口写回。"""
from __future__ import annotations

import json
from pathlib import Path

from config.runtime import EXT_CMD_MAX_CONFIGS, EXT_CMD_MAX_ROWS
from config.shared_data import atomic_write_json, json_lock


class CommandProfilesFullError(Exception):
    """其他窗口已创建最后一份可用配置。"""


class CommandRowsFullError(Exception):
    """其他窗口同时新增命令，合并后的数量超出上限。"""

    def __init__(self, latest: list[dict]) -> None:
        super().__init__("扩展命令行数超出上限")
        self.latest = latest


def _merge_rows(base: list[dict], edited: list[dict], latest: list[dict]) -> list[dict]:
    """按稳定行 ID 合并本次修改。删除优先，HEX 与其转换后的文本一起保存。"""
    original = {item["id"]: item for item in base}
    local = {item["id"]: item for item in edited}
    merged = {}
    for item in latest:
        key = item["id"]
        if key not in original:
            merged[key] = item
        elif key in local:
            before, after = original[key], local[key]
            row = dict(item)
            if before["text"] != after["text"] or before["hex"] != after["hex"]:
                row.update(text=after["text"], hex=after["hex"])
            if before["crlf"] != after["crlf"]:
                row["crlf"] = after["crlf"]
            if before.get("note", "") != after.get("note", ""):
                row["note"] = after.get("note", "")
            merged[key] = row
    for key, item in local.items():
        if key not in original and key not in merged:
            if len(merged) >= EXT_CMD_MAX_ROWS:
                raise CommandRowsFullError(latest)
            merged[key] = item

    # 仅在本窗口拖动排序时采用本地顺序，保留另一窗口新增的命令。
    if [k for k in original if k in local] != [k for k in local if k in original]:
        ordered = [merged[k] for k in local if k in merged]
        return ordered + [row for k, row in merged.items() if k not in local]
    return list(merged.values())


class CommandStore:
    def __init__(self, directory: Path) -> None:
        self._dir = directory
        self._dir.mkdir(parents=True, exist_ok=True)
        self._index = directory / "index.json"

    def read_index(self) -> dict:
        try:
            data = json.loads(self._index.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, list) or not files:
            return {"current": 1, "files": [{"id": 1, "note": ""}]}
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get("id", 1), int):
                raise ValueError("invalid command config")
            item.setdefault("id", 1)
            item.setdefault("note", "")
            if not isinstance(item["note"], str):
                raise ValueError("invalid command note")
        if not isinstance(data.get("next_id", 1), int):
            raise ValueError("invalid next command id")
        if not any(item["id"] == data.get("current") for item in files):
            data["current"] = files[0]["id"]
        return data

    def update_index(self, *, select: int | None = None, rename: tuple[int, str] | None = None,
                     add: bool = False, remove: int | None = None) -> dict:
        """仅修改指定项目。current 是下次启动的默认值，不控制已打开的窗口。"""
        # 首次展开只需要读取现有索引，不与正在保存命令的窗口争锁。
        if not add and select is None and remove is None and rename is None and self._index.exists():
            return self.read_index()
        with json_lock(self._index):
            index = self.read_index()
            files = index["files"]
            ids = [item["id"] for item in files]
            # 不复用删除的编号，避免迟到的写入改到新建配置。
            next_id = max(max(ids) + 1, index.get("next_id", 1))
            if add:
                if len(files) >= EXT_CMD_MAX_CONFIGS:
                    raise CommandProfilesFullError
                atomic_write_json(self._dir / f"cmd_{next_id}.json", [])
                files.append({"id": next_id, "note": ""})
                index["current"] = next_id
            elif remove in ids:
                pos = ids.index(remove)
                del files[pos]
                if not files:
                    # 重置也换用新编号，旧窗口未提交的名称和命令不能写到新配置。
                    files.append({"id": next_id, "note": ""})
                    atomic_write_json(self._dir / f"cmd_{next_id}.json", [])
                    next_id += 1
                index["current"] = files[min(pos, len(files) - 1)]["id"]
                index["next_id"] = next_id
            elif rename and rename[0] in ids:
                files[ids.index(rename[0])]["note"] = rename[1]
            elif select in ids:
                index["current"] = select
            elif self._index.exists():
                return index
            elif not (self._dir / "cmd_1.json").exists():
                atomic_write_json(self._dir / "cmd_1.json", [])
            atomic_write_json(self._index, index)
            if remove in ids and not any(item["id"] == remove for item in files):
                (self._dir / f"cmd_{remove}.json").unlink(missing_ok=True)
            return index

    def read_rows(self, cid: int) -> list[dict]:
        try:
            rows = json.loads((self._dir / f"cmd_{cid}.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        if not isinstance(rows, list):
            raise ValueError("invalid command list")
        # 旧文件没有行 ID。各窗口在首次保存前也必须为同一行得到相同的标识。
        items = [
            {"id": item.get("id") or f"legacy-{i}", "text": item.get("text", ""),
             "hex": bool(item.get("hex", False)), "crlf": bool(item.get("crlf", True)),
             "note": item.get("note", "")}
            for i, item in enumerate(rows) if isinstance(item, dict)
        ]
        if any(not isinstance(row[key], str) for row in items for key in ("id", "text", "note")):
            raise ValueError("invalid command row")
        if len({row["id"] for row in items}) != len(items):
            raise ValueError("duplicate command row id")
        return items

    def save_rows(self, cid: int, base: list[dict], edited: list[dict]) -> list[dict] | None:
        with json_lock(self._index):
            if not any(item["id"] == cid for item in self.read_index()["files"]):
                return None
            latest = self.read_rows(cid)
            merged = _merge_rows(base, edited, latest)
            if merged != latest:
                atomic_write_json(self._dir / f"cmd_{cid}.json", merged)
            return merged

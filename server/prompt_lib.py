"""我的提示词库：用户自己存下来的「标题 + 一串提示词」。

和 prompt_studio 的系列模板是两条平行通道：那边是模板加主题、靠 build() 拼装，
这边只存成品句子，不拼装、不校验占位符、不碰内置系列。用户把成品改坏了，
最多坏这一条，内置四个系列一点不受影响。

数据落在 <DSH_HOME>/image-workbench/prompt-studio/library.json：
放运行时数据目录，不放 package 的 server/ 下，重装或升级插件都不会被覆盖。
写入一律「临时文件 + os.replace」，并按天留一份 library-YYYYMMDD.json。
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path

MAX_GROUPS = 60          # 分组上限，防手滑建上千个
MAX_ITEMS = 400          # 单个分组的条目上限
MAX_TITLE = 80
MAX_PROMPT = 12000       # 单条提示词上限，超出基本是被贴了整篇文章
DEFAULT_GROUP = "g-default"
DEFAULT_GROUP_NAME = "未分组"

_LOCK = threading.RLock()


def _root() -> Path:
    home = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
    return home / "image-workbench" / "prompt-studio"


def store_path() -> Path:
    return _root() / "library.json"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:10]


def _blank() -> dict:
    return {
        "rev": 0,
        "updated": _now(),
        "groups": [
            {"id": DEFAULT_GROUP, "name": DEFAULT_GROUP_NAME, "builtin": False,
             "created": _now(), "items": []},
        ],
    }


def _clean_title(raw, fallback: str = "未命名提示词") -> str:
    t = " ".join(str(raw or "").split())
    if not t:
        t = fallback
    return t[:MAX_TITLE]


def _clean_prompt(raw) -> str:
    """统一换行、去掉首尾空白。超长直接截断，不静默丢整条。"""
    p = str(raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return p[:MAX_PROMPT]


# ---------- 读写 ----------

def load() -> dict:
    """读库。文件坏了先退回当天备份，再不行给一份空库，绝不抛异常。"""
    path = store_path()
    for cand in (path, _latest_backup()):
        if not cand or not cand.exists():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("groups"), list):
                return _normalize(data)
        except Exception:
            continue
    return _blank()


def _latest_backup() -> Path | None:
    root = _root()
    if not root.exists():
        return None
    files = sorted(root.glob("library-*.json"))
    return files[-1] if files else None


def _normalize(data: dict) -> dict:
    """兜住手改 JSON 的情况：缺字段补上，类型不对就丢掉那条，不整库报废。"""
    groups = []
    seen_gid = set()
    for g in (data.get("groups") or []):
        if not isinstance(g, dict):
            continue
        gid = str(g.get("id") or "").strip() or _new_id("g-")
        if gid in seen_gid:
            continue
        seen_gid.add(gid)
        items = []
        for it in (g.get("items") or []):
            if not isinstance(it, dict):
                continue
            prompt = _clean_prompt(it.get("prompt"))
            if not prompt:
                continue          # 空条目不占位
            items.append({
                "id": str(it.get("id") or "").strip() or _new_id("i-"),
                "title": _clean_title(it.get("title")),
                "prompt": prompt,
                # 中文骨架：同一句的中文版，给用户改中文时对照用。允许为空——
                # 手写条目不一定有，旧库里的条目也没有，不能因此判脏丢掉整条
                "prompt_zh": _clean_prompt(it.get("prompt_zh")),
                "from": str(it.get("from") or "")[:120],
                "created": str(it.get("created") or _now()),
            })
        groups.append({
            "id": gid,
            "name": _clean_title(g.get("name"), DEFAULT_GROUP_NAME),
            "builtin": bool(g.get("builtin")),
            "created": str(g.get("created") or _now()),
            "items": items[:MAX_ITEMS],
        })
    if not any(g["id"] == DEFAULT_GROUP for g in groups):
        groups.insert(0, {"id": DEFAULT_GROUP, "name": DEFAULT_GROUP_NAME,
                          "builtin": False, "created": _now(), "items": []})
    data["groups"] = groups
    data["rev"] = int(data.get("rev") or 0)
    return data


def _save(data: dict, backup: bool = True) -> dict:
    """原子写 + 每天留一份备份。备份只在当天第一次写时做，避免文件堆积。"""
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        bak = path.parent / f"library-{datetime.now().strftime('%Y%m%d')}.json"
        if not bak.exists():
            try:
                bak.write_bytes(path.read_bytes())
            except Exception:
                pass
    data["rev"] = int(data.get("rev") or 0) + 1
    data["updated"] = _now()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)          # 同盘原子替换，断电不会留半截文件
    return data


# ---------- 查询 ----------

def _find_group(data: dict, key: str) -> dict | None:
    k = (key or "").strip()
    if not k:
        return None
    for g in data["groups"]:
        if g["id"] == k or g["name"] == k:
            return g
    return None


def _group_or_default(data: dict, key: str) -> dict:
    g = _find_group(data, key)
    if g:
        return g
    for x in data["groups"]:
        if x["id"] == DEFAULT_GROUP:
            return x
    g = {"id": DEFAULT_GROUP, "name": DEFAULT_GROUP_NAME, "builtin": False,
         "created": _now(), "items": []}
    data["groups"].insert(0, g)
    return g


def overview() -> dict:
    """给前端一次性拿走：分组 + 条目 + 计数。条目总量不大，不用分页。"""
    data = load()
    groups = []
    total = 0
    for g in data["groups"]:
        n = len(g["items"])
        total += n
        groups.append({
            "id": g["id"], "name": g["name"], "builtin": g["builtin"],
            "count": n, "items": g["items"],
        })
    return {"ok": True, "groups": groups, "total": total,
            "rev": data.get("rev", 0), "updated": data.get("updated", ""),
            "path": str(store_path())}


# ---------- 写入 ----------

def save_items(group: str, items: list[dict]) -> dict:
    """追加保存。永远新增，不覆盖任何旧条目——「另存」就该是存档。"""
    clean = []
    for it in (items or [])[:MAX_ITEMS]:
        prompt = _clean_prompt((it or {}).get("prompt"))
        if not prompt:
            continue
        clean.append({
            "id": _new_id("i-"),
            "title": _clean_title((it or {}).get("title")),
            "prompt": prompt,
            "prompt_zh": _clean_prompt((it or {}).get("prompt_zh")),
            "from": str((it or {}).get("from") or "")[:120],
            "created": _now(),
        })
    if not clean:
        return {"ok": False, "error": "没有可存的内容：提示词是空的"}
    with _LOCK:
        data = load()
        g = _group_or_default(data, group)
        if g.get("builtin"):
            return {"ok": False, "error": "内置分组是只读的，请另选或新建一个分组"}
        room = MAX_ITEMS - len(g["items"])
        if room <= 0:
            return {"ok": False, "error": f"「{g['name']}」已经存满 {MAX_ITEMS} 条了"}
        if len(clean) > room:
            clean = clean[:room]
        g["items"] = clean + g["items"]      # 新存的排最前，刚存完就能看见
        _save(data)
        return {"ok": True, "group": g["id"], "group_name": g["name"],
                "saved": len(clean), "count": len(g["items"]),
                # 带回转回来的 id/title：工坊刚存完的几条就地记住落点，
                # 再点「存起来」就更新这几条，不会同一批越存越多
                "items": [{"id": x["id"], "title": x["title"]} for x in clean]}


def update_item(group: str, item_id: str, title=None, prompt=None,
                to_group=None, prompt_zh=None) -> dict:
    """改标题 / 改正文 / 改中文骨架 / 挪分组。都能单独用。

    group 传的是「载入时所在的分组」，用户完全可能已经把它挪到别处了。
    当前组找不到就全局再找一次，别让「更新」因为挪过组而莫名失败。
    """
    with _LOCK:
        data = load()
        g = _find_group(data, group)
        target = None
        if g:
            if g.get("builtin"):
                return {"ok": False, "error": "内置分组是只读的"}
            for it in g["items"]:
                if it["id"] == item_id:
                    target = it
                    break
        if not target:
            for gg in data["groups"]:
                if gg.get("builtin"):
                    continue
                for it in gg["items"]:
                    if it["id"] == item_id:
                        g, target = gg, it
                        break
                if target:
                    break
        if not target:
            return {"ok": False, "error": "没这条，可能已经被删掉了"}
        if title is not None:
            target["title"] = _clean_title(title)
        if prompt is not None:
            p = _clean_prompt(prompt)
            if not p:
                return {"ok": False, "error": "提示词不能存成空的"}
            target["prompt"] = p
        # 中文骨架可以留空（手写条目常常只写一段），传空串就是清掉
        if prompt_zh is not None:
            target["prompt_zh"] = _clean_prompt(prompt_zh)
        moved = None
        final_g = g
        if to_group and to_group not in (g["id"], g["name"]):
            dst = _group_or_default(data, to_group)
            if dst.get("builtin"):
                return {"ok": False, "error": "不能挪进内置分组"}
            g["items"] = [x for x in g["items"] if x["id"] != item_id]
            dst["items"] = [target] + dst["items"]
            moved = dst["id"]
            final_g = dst
        _save(data)
        return {"ok": True, "moved_to": moved,
                "group": final_g["id"], "group_name": final_g.get("name", ""),
                "item": target}


def delete_item(group: str, item_id: str) -> dict:
    with _LOCK:
        data = load()
        g = _find_group(data, group)
        if not g:
            return {"ok": False, "error": "没这个分组"}
        if g.get("builtin"):
            return {"ok": False, "error": "内置分组是只读的"}
        before = len(g["items"])
        g["items"] = [x for x in g["items"] if x["id"] != item_id]
        if len(g["items"]) == before:
            return {"ok": False, "error": "没这条"}
        _save(data)
        return {"ok": True, "count": len(g["items"])}


def new_group(name: str) -> dict:
    with _LOCK:
        data = load()
        label = _clean_title(name, "新分组")
        if any(g["name"] == label for g in data["groups"]):
            return {"ok": False, "error": f"已经有叫「{label}」的分组了"}
        if len(data["groups"]) >= MAX_GROUPS:
            return {"ok": False, "error": f"最多 {MAX_GROUPS} 个分组"}
        g = {"id": _new_id("g-"), "name": label, "builtin": False,
             "created": _now(), "items": []}
        data["groups"].append(g)
        _save(data)
        return {"ok": True, "group": g["id"], "name": g["name"]}


def rename_group(group: str, name: str) -> dict:
    with _LOCK:
        data = load()
        g = _find_group(data, group)
        if not g:
            return {"ok": False, "error": "没这个分组"}
        if g.get("builtin"):
            return {"ok": False, "error": "内置分组不能改名"}
        label = _clean_title(name, g["name"])
        if any(x["name"] == label and x["id"] != g["id"] for x in data["groups"]):
            return {"ok": False, "error": f"已经有叫「{label}」的分组了"}
        g["name"] = label
        _save(data)
        return {"ok": True, "name": g["name"]}


def delete_group(group: str) -> dict:
    with _LOCK:
        data = load()
        g = _find_group(data, group)
        if not g:
            return {"ok": False, "error": "没这个分组"}
        if g.get("builtin"):
            return {"ok": False, "error": "内置分组不能删"}
        if g["id"] == DEFAULT_GROUP:
            return {"ok": False, "error": "「未分组」不能删，它是默认落点"}
        n = len(g["items"])
        data["groups"] = [x for x in data["groups"] if x["id"] != g["id"]]
        _save(data)
        return {"ok": True, "dropped": n}


def add_builtin_group(name: str, items: list[dict]) -> dict:
    """把内置系列抄成我的分组（只读来源已经在外面拼好了成品句）。"""
    with _LOCK:
        data = load()
        label = _clean_title(name, "内置副本")
        exist = sum(1 for g in data["groups"] if g["name"].startswith(label))
        if exist:
            label = f"{label} {exist + 1}"
        g = {"id": _new_id("g-"), "name": label, "builtin": False,
             "created": _now(), "items": []}
        for it in (items or [])[:MAX_ITEMS]:
            p = _clean_prompt((it or {}).get("prompt"))
            if not p:
                continue
            g["items"].append({
                "id": _new_id("i-"),
                "title": _clean_title((it or {}).get("title")),
                "prompt": p,
                "prompt_zh": _clean_prompt((it or {}).get("prompt_zh")),
                "from": str((it or {}).get("from") or "")[:120],
                "created": _now(),
            })
        data["groups"].append(g)
        _save(data)
        return {"ok": True, "group": g["id"], "name": g["name"],
                "saved": len(g["items"])}

"""场景配方：按「发布场景」交付一整套出图参数。

和 recommend.py 是两条平行通道：那边读用户写的内容，按题材给一组图型 + 风格 + 配色；
这边按发布场景给完整一套（图型 + 风格 + 配色 + 画幅 + 情绪 + 画面关键词 + 标题字位），
点一下就填进出图表单，不用自己逐项挑。免费推荐链一行不动。

数据落在 <DSH_HOME>/image-workbench/recipes.json，不进 package 的 files 白名单：
以后加新配方只改这个文件，不用发版。首次启动用下面的 SEED 写一份；
文件已存在则原样使用，升级不会覆盖用户自己导入的内容。
写入一律「临时文件 + os.replace」，并按天留备份。
"""

from __future__ import annotations

import io
import json
import os
import threading
from datetime import datetime
from pathlib import Path

import catalog

SEED_VERSION = 1

# 每个配方交付的是「一整套能直接用的参数」，不是一串 ID。
# keyword 进单图关键字框（画面描述），note 进备注框（标题字位与裁切提醒），
# why 是用户买判断依据的卖点：说明为什么这组卡适合这个场景。
SEED = {
    "version": SEED_VERSION,
    "scenes": [
        {
            "id": "wx-cover",
            "name": "公众号封面",
            "sub": "2.35:1 横幅 · 缩略图下也要看得清",
            "recipes": [
                {
                    "id": "wx-knowledge",
                    "name": "干货知识",
                    "tag": "专业克制",
                    "layout_id": "IG-001",
                    "style_id": "FC-004",
                    "color_id": "C-01",
                    "ratio": "2.35:1",
                    "mood": "克制、专业、清晰",
                    "keyword": "知识干货主题，金字塔层级结构，简洁图标，克莱因蓝主色，极简扁平矢量，大量留白，画面干净",
                    "note": "标题压在画面上方三分之一，下方留给正文。2.35:1 按 3:2 出图后本地居中裁切，主体别贴边",
                    "why": "干货长文扫图只看标题和层级。金字塔版式把信息分成三层，配极简粗体和克莱因蓝，缩到封面小图还认得出字，不会糊成一团。",
                },
                {
                    "id": "wx-opinion",
                    "name": "观点吐槽",
                    "tag": "抓点击",
                    "layout_id": "SC-001",
                    "style_id": "FA-001",
                    "color_id": "C-26",
                    "ratio": "2.35:1",
                    "mood": "幽默、直接、有点荒诞",
                    "keyword": "观点表达主题，上文下图社媒卡，冷幽默简笔，柿子橙撞色，平涂色块，画面干净",
                    "note": "标题占上半张，下半张放一个夸张主体。橙色在信息流里抓眼，但只做点缀别铺满",
                    "why": "观点文的封面要在一秒内让人停手。上文下图把标题顶到最显眼处，冷幽默简笔配柿子橙，比写实照片更容易在信息流里跳出来。",
                },
                {
                    "id": "wx-life",
                    "name": "生活方式",
                    "tag": "温柔留白",
                    "layout_id": "SC-008",
                    "style_id": "FB-002",
                    "color_id": "C-33",
                    "ratio": "2.35:1",
                    "mood": "松弛、温柔、安静",
                    "keyword": "生活方式主题，极简留白社媒卡，北欧细线插画，暖灰与奶油白，低饱和，画面干净",
                    "note": "主体放在画面左三分之一，右侧大块留白放标题。暖灰底别用纯白，纯白在深色模式阅读器里会刺眼",
                    "why": "生活类内容卖的是氛围不是信息密度。留白版式配北欧细线和暖灰，让封面在满屏高饱和里显得安静，反而更抓同类读者。",
                },
            ],
        },
        {
            "id": "xhs",
            "name": "小红书图文",
            "sub": "3:4 竖版 · 首图决定划不划走",
            "recipes": [
                {
                    "id": "xhs-product",
                    "name": "好物种草",
                    "tag": "主体突出",
                    "layout_id": "EC-001",
                    "style_id": "FD-002",
                    "color_id": "C-21",
                    "ratio": "3:4",
                    "mood": "干净、生活感、柔和",
                    "keyword": "单品种草，产品居中，柔和自然光，珊瑚粉与奶油白配色，低饱和日系插画，干净背景",
                    "note": "首图主体占画面七成，标题压在上方留白处。竖图在信息流里只露一半，主体别做小",
                    "why": "种草首图决定划不划走。单品主图把产品顶到中心，低饱和日系画风在满屏高对比里反而显眼，珊瑚粉带生活感又不甜腻。",
                },
                {
                    "id": "xhs-tutorial",
                    "name": "教程步骤",
                    "tag": "一眼看懂",
                    "layout_id": "IG-004",
                    "style_id": "FC-003",
                    "color_id": "C-09",
                    "ratio": "3:4",
                    "mood": "清爽、有条理、轻快",
                    "keyword": "步骤教程主题，双列对比信息图，复古几何平涂，薄荷绿主色，图标清晰，大量留白，画面干净",
                    "note": "两组对比并排，标题横压顶部。步骤别超过三步，多了在竖图里读不清",
                    "why": "教程类要让人一眼看懂在讲什么。双列对比天然适合前后或正反，薄荷绿配复古几何清爽不吵，三步以内读者不用放大就能扫完。",
                },
                {
                    "id": "xhs-diary",
                    "name": "情绪日记",
                    "tag": "有温度",
                    "layout_id": "SC-003",
                    "style_id": "FB-001",
                    "color_id": "C-22",
                    "ratio": "3:4",
                    "mood": "柔软、慢、带一点心事",
                    "keyword": "生活记录主题，上下双格图文卡，松散水墨线条，灰粉低饱和，手绘质感，留白，画面干净",
                    "note": "上格放场景，下格放一句话。灰粉别配纯黑字，用深棕更易读也更暖",
                    "why": "日记类读者要的是情绪共鸣。双格把场景和一句话分开，水墨线条带手作痕迹，灰粉比亮粉克制，不会被当成广告划走。",
                },
            ],
        },
        {
            "id": "video-cover",
            "name": "视频号封面",
            "sub": "9:16 全屏 · 避开右下角时长遮罩",
            "recipes": [
                {
                    "id": "vc-talk",
                    "name": "知识口播",
                    "tag": "字要认得出",
                    "layout_id": "SC-002",
                    "style_id": "FC-001",
                    "color_id": "C-04",
                    "ratio": "9:16",
                    "mood": "直接、有能量、清楚",
                    "keyword": "知识口播封面，文案主导底部辅助图，粗体几何平涂，钴蓝主色，高对比，画面干净",
                    "note": "主体偏左，右下角避开视频时长遮罩，标题放右上。上下各留百分之十安全区",
                    "why": "视频号封面在信息流里只有一秒。文案主导的版式把标题顶到显眼处，钴蓝配粗体几何，缩略图下字还认得出来，不会被时长遮罩盖掉。",
                },
                {
                    "id": "vc-story",
                    "name": "故事叙事",
                    "tag": "有画面感",
                    "layout_id": "SB-004",
                    "style_id": "FD-001",
                    "color_id": "C-27",
                    "ratio": "9:16",
                    "mood": "有张力、叙事感、东方",
                    "keyword": "故事叙事封面，顶部大格开场分镜，东亚水墨动势，那不勒斯黄点缀，墨线有力，画面干净",
                    "note": "顶部大格放冲突场面，标题压在下方。黄色只做点睛，别盖过墨线主体",
                    "why": "故事类封面要让人想点开看后续。大格开场自带叙事张力，水墨动势配一点亮黄，在竖屏里比纯文字封面更有停顿感。",
                },
                {
                    "id": "vc-opinion",
                    "name": "观点输出",
                    "tag": "立场鲜明",
                    "layout_id": "IP-001",
                    "style_id": "FA-003",
                    "color_id": "C-32",
                    "ratio": "9:16",
                    "mood": "冷峻、锋利、克制",
                    "keyword": "观点输出封面，角色定位卡版式，细线都市速写，炭黑主色，留白，高对比，画面干净",
                    "note": "角色或符号放中间偏上，标题压底部。炭黑底配白字，避开右下角时长位",
                    "why": "观点号要有辨识度。定位卡把一个符号反复用，细线速写配炭黑显得克制有立场，看久了能形成账号记忆点。",
                },
            ],
        },
    ],
}

_ALLOWED_RATIO = {"3:4", "1:1", "4:3", "16:9", "2.35:1", "9:16"}
_lock = threading.Lock()
_cache: tuple[tuple, dict] | None = None


def _path() -> Path:
    home = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
    return home / "image-workbench" / "recipes.json"


def _write(data: dict) -> dict:
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        try:
            backup = p.with_name("recipes-" + datetime.now().strftime("%Y%m%d") + ".json")
            if not backup.exists():
                backup.write_bytes(p.read_bytes())
        except OSError:
            pass
    tmp = p.with_suffix(".json.tmp")
    tmp.write_bytes(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
    os.replace(tmp, p)
    global _cache
    _cache = None
    return data


def ensure() -> dict:
    """首次启动写种子；已有文件原样返回，升级不会覆盖用户导入的内容。"""
    p = _path()
    if not p.exists():
        with _lock:
            if not p.exists():
                _write(SEED)
    return _read()


def _read() -> dict:
    global _cache
    p = _path()
    try:
        st = p.stat()
        key = (st.st_mtime_ns, st.st_size)
        if _cache and _cache[0] == key:
            return _cache[1]
        data = json.loads(io.open(p, encoding="utf-8").read())
        if not isinstance(data, dict):
            raise ValueError("配方文件根节点不是对象")
    except (OSError, ValueError) as e:
        data = {"version": 0, "scenes": [], "error": str(e)}
        key = ("error", 0)
    _cache = (key, data)
    return data


def load() -> dict:
    """返回配方目录，同时校验卡号：库里没有的标记出来，不让用户点出无效组合。"""
    data = ensure()
    cat = catalog.build()
    ids = {
        "layouts": {x.get("id") for x in cat.get("layouts") or []},
        "styles": {x.get("id") for x in cat.get("styles") or []},
        "colors": {x.get("id") for x in cat.get("colors") or []},
    }
    scenes = []
    bad = []
    for sc in data.get("scenes") or []:
        recipes = []
        for r in sc.get("recipes") or []:
            miss = [k for k, rid in (("layouts", r.get("layout_id")),
                                     ("styles", r.get("style_id")),
                                     ("colors", r.get("color_id")))
                    if rid not in ids[k]]
            item = dict(r)
            item["valid"] = not miss and str(r.get("ratio") or "") in _ALLOWED_RATIO
            if miss:
                bad.append({"id": r.get("id"), "missing": miss})
            recipes.append(item)
        scenes.append({**sc, "recipes": recipes})
    return {"version": data.get("version", 0), "scenes": scenes,
            "count": sum(len(s.get("recipes") or []) for s in scenes), "invalid": bad}


def import_data(payload: dict) -> dict:
    """导入新内容包。校验结构后再写盘，坏包不碰现有文件。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("scenes"), list):
        return {"ok": False, "error": "内容包格式不对：需要 scenes 数组"}
    for sc in payload["scenes"]:
        if not isinstance(sc, dict) or not sc.get("id") or not isinstance(sc.get("recipes"), list):
            return {"ok": False, "error": "场景缺 id 或 recipes 数组"}
        for r in sc["recipes"]:
            if not isinstance(r, dict) or not r.get("id"):
                return {"ok": False, "error": "配方缺 id"}
            if str(r.get("ratio") or "") not in _ALLOWED_RATIO:
                return {"ok": False, "error": "配方 " + r["id"] + " 的画幅不支持"}
    out = {"version": payload.get("version") or SEED_VERSION, "scenes": payload["scenes"]}
    _write(out)
    return {"ok": True, "count": sum(len(s.get("recipes") or []) for s in out["scenes"])}


def reload() -> dict:
    global _cache
    with _lock:
        _cache = None
    return load()


def reset_seed() -> dict:
    """恢复内置配方，用于内容包写坏后的自救。"""
    with _lock:
        _write(SEED)
    return load()

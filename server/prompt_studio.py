"""提示词工坊：多系列海报风提示词拼装。

独立模块，只被 app.py 里 /api/prompt/* 路由调用，不参与出图链路。
数据自包含（PRESETS_DATA 内嵌），不依赖任何外部 JSON，避免升级清单漏文件。

加新系列只要做三件事：写一份同结构的预设数据、在 _SERIES_META 里补一条、
把 data 指过去。其余（下拉、口味、构图/色调/人物、批量）自动跟着走。
"""

from __future__ import annotations

import json
import re

RATIO = "vertical 2:3"
SIZE = "1024x1536"
MAX_COLORS = 3
MAX_BATCH = 8
DEFAULT_SERIES = "pop-food-girl"

# 兼容旧名字（早期调用方/断言用的是带下划线的私有名）
_RATIO = RATIO
_SIZE = SIZE
_MAX_COLORS = MAX_COLORS

# 构图：模板默认就是标准全身（低机位大透视 + 前景大鞋）
_SHOT_FULL = ("extreme low-angle foreshortening, one huge chunky sneaker in the "
              "immediate foreground")
_SHOT_CLOSE = ("tight medium close-up crop with the face and torso filling the frame "
               "and one huge sneaker along the bottom edge")

# 色调：高饱和是原味，柔光淡彩是奶油低饱和变体
_TONE_POP_HEAD = "Bold black outlines, flat coloring with manga halftone dots, ultra saturated "
_TONE_PASTEL_HEAD = ("Soft pastel line work with clean bold outer contours, flat coloring "
                     "with fine manga halftone dots, pastel ")

_GENDER = {
    "girl": ("one cute anime girl", "girl sitting"),
    "boy": ("one cute anime boy", "boy sitting"),
}

# 预设表与 skill（~/.workbuddy/skills/pop-food-girl-gen）同源，改这里等于改工作台。
PRESETS_DATA = r"""{
 "prompt_en": "Japanese pop-art anime poster illustration, vertical 2:3 poster, one cute anime girl personifying [FOOD], [HAIR] and [HAIRPINS], big sparkling eyes, wearing [food]-colored Harajuku streetwear, loose jacket, chunky sneakers, [HEADPHONES]. Bold black outlines, flat coloring with manga halftone dots, ultra saturated [COLOR 1] and [COLOR 2] palette, extreme low-angle foreshortening, one huge chunky sneaker in the immediate foreground, girl sitting and hugging a big [FOOD], looking at viewer with a playful smile. Giant bubbly melting typography \"[TITLE]\" filling the background, [food] pieces and splashes everywhere, full-bleed poster composition with no empty space, high-end illustration quality, crisp clean text",
 "prompt_zh": "日系波普动漫海报，竖版 2:3，一个可爱少女拟人化成[FOOD_ZH]，[HAIR]，[HAIRPINS]，大眼睛，穿[COLOR_ZH]配色的原宿街头装，宽松外套、厚底鞋，[HEADPHONES]；粗黑描边、平涂、漫画网点，高饱和撞色，低机位大透视、一只厚底鞋怼到前景占半张，腿伸向镜头，少女坐着抱着[FOOD_ZH]看镜头；背景是超大融化滴落感泡泡字「[TITLE]」，满版不留白。",
 "flavors": [
  {
   "id": "strawberry-cake",
   "zh": "草莓蛋糕",
   "en": "Strawberry Cake",
   "colors": [
    {
     "en": "Pink",
     "zh": "粉红"
    },
    {
     "en": "Red",
     "zh": "红"
    },
    {
     "en": "Cream White",
     "zh": "奶油白"
    }
   ],
   "hair": "pink twin-tails with soft bangs",
   "hairpins": "strawberry-shaped hairpins",
   "headphones": "strawberry headphones",
   "hair_zh": "粉色双马尾",
   "hairpins_zh": "草莓发卡",
   "headphones_zh": "草莓耳机",
   "gender": "girl"
  },
  {
   "id": "grape-soda",
   "zh": "葡萄汽水",
   "en": "Grape Soda",
   "colors": [
    {
     "en": "Purple",
     "zh": "紫"
    },
    {
     "en": "Teal",
     "zh": "青绿"
    }
   ],
   "hair": "purple twin-tails",
   "hairpins": "grape-shaped hairpins",
   "headphones": "soda-bottle headphones",
   "hair_zh": "紫色双马尾",
   "hairpins_zh": "葡萄发卡",
   "headphones_zh": "汽水瓶耳机",
   "gender": "girl"
  },
  {
   "id": "matcha-ice-cream",
   "zh": "抹茶冰淇淋",
   "en": "Matcha Ice Cream",
   "colors": [
    {
     "en": "Matcha Green",
     "zh": "抹茶绿"
    },
    {
     "en": "Cream Beige",
     "zh": "米白"
    }
   ],
   "hair": "matcha-green bob with blunt bangs",
   "hairpins": "matcha-powder hairpins",
   "headphones": "bamboo-leaf headphones",
   "hair_zh": "抹茶绿波波头",
   "hairpins_zh": "抹茶粉发卡",
   "headphones_zh": "竹叶耳机",
   "title": "MATCHA",
   "gender": "girl"
  },
  {
   "id": "blueberry-tart",
   "zh": "蓝莓挞",
   "en": "Blueberry Tart",
   "colors": [
    {
     "en": "Blue-Purple",
     "zh": "蓝紫"
    },
    {
     "en": "Cream White",
     "zh": "奶油白"
    }
   ],
   "hair": "blue-purple long hair",
   "hairpins": "blueberry cluster hairpins",
   "headphones": "blueberry headphones",
   "hair_zh": "蓝紫色长发",
   "hairpins_zh": "蓝莓发卡",
   "headphones_zh": "蓝莓耳机",
   "gender": "girl"
  },
  {
   "id": "honey-lemon",
   "zh": "蜂蜜柠檬",
   "en": "Honey Lemon",
   "colors": [
    {
     "en": "Honey Yellow",
     "zh": "蜜黄"
    },
    {
     "en": "Light Green",
     "zh": "浅绿"
    }
   ],
   "hair": "honey-yellow braids",
   "hairpins": "honey-jar hairpins",
   "headphones": "lemon-slice headphones",
   "hair_zh": "蜜黄色麻花辫",
   "hairpins_zh": "蜂蜜罐发卡",
   "headphones_zh": "柠檬片耳机",
   "gender": "girl"
  },
  {
   "id": "strawberry-milk",
   "zh": "草莓牛奶",
   "en": "Strawberry Milk",
   "colors": [
    {
     "en": "Pink",
     "zh": "粉"
    },
    {
     "en": "White",
     "zh": "白"
    }
   ],
   "hair": "milky-pink braids",
   "hairpins": "milk-carton hairpins",
   "headphones": "strawberry milk headphones",
   "hair_zh": "奶粉色麻花辫",
   "hairpins_zh": "牛奶盒发卡",
   "headphones_zh": "草莓牛奶耳机",
   "gender": "girl"
  },
  {
   "id": "lemon-tart",
   "zh": "柠檬挞",
   "en": "Lemon Tart",
   "colors": [
    {
     "en": "Lemon Yellow",
     "zh": "柠檬黄"
    },
    {
     "en": "Leaf Green",
     "zh": "叶绿"
    }
   ],
   "hair": "lemon-yellow short hair",
   "hairpins": "lemon-slice hairpins",
   "headphones": "lemon headphones",
   "hair_zh": "柠檬黄短发",
   "hairpins_zh": "柠檬片发卡",
   "headphones_zh": "柠檬耳机",
   "gender": "girl"
  },
  {
   "id": "burger",
   "zh": "汉堡",
   "en": "Burger",
   "colors": [
    {
     "en": "Ketchup Red",
     "zh": "番茄红"
    },
    {
     "en": "Cheese Yellow",
     "zh": "芝士黄"
    }
   ],
   "hair": "red-orange high ponytail",
   "hairpins": "sesame-bun hairpins",
   "headphones": "burger headphones",
   "hair_zh": "橘红色高马尾",
   "hairpins_zh": "芝麻面包发卡",
   "headphones_zh": "汉堡耳机",
   "gender": "girl"
  },
  {
   "id": "mint-chocolate",
   "zh": "薄荷巧克力",
   "en": "Mint Chocolate",
   "colors": [
    {
     "en": "Mint Green",
     "zh": "薄荷绿"
    },
    {
     "en": "Chocolate Brown",
     "zh": "巧克力棕"
    }
   ],
   "hair": "mint-green hair with brown streaks",
   "hairpins": "chocolate-chip hairpins",
   "headphones": "mint chocolate headphones",
   "hair_zh": "薄荷绿挑染棕发",
   "hairpins_zh": "巧克力碎发卡",
   "headphones_zh": "薄荷巧克力耳机",
   "gender": "girl"
  },
  {
   "id": "caramel-pudding",
   "zh": "焦糖布丁",
   "en": "Caramel Pudding",
   "colors": [
    {
     "en": "Caramel Yellow",
     "zh": "焦糖黄"
    },
    {
     "en": "Caramel Brown",
     "zh": "棕"
    }
   ],
   "hair": "caramel-brown fluffy hair",
   "hairpins": "pudding-cup hairpins",
   "headphones": "caramel pudding headphones",
   "hair_zh": "焦糖棕蓬松发",
   "hairpins_zh": "布丁杯发卡",
   "headphones_zh": "焦糖布丁耳机",
   "gender": "girl"
  },
  {
   "id": "blackberry-nyx",
   "zh": "黑莓夜宵（NYX）",
   "en": "Blackberry",
   "title": "NYX",
   "colors": [
    {
     "en": "Deep Violet",
     "zh": "深紫"
    },
    {
     "en": "Lavender",
     "zh": "淡紫"
    },
    {
     "en": "White",
     "zh": "白"
    }
   ],
   "hair": "long wavy dark-purple hair",
   "hair_zh": "深紫长卷发",
   "hairpins": "blackberry-cluster hair ornaments",
   "hairpins_zh": "黑莓串珠发饰",
   "headphones": "crescent-moon earrings",
   "headphones_zh": "新月耳坠",
   "gender": "girl"
  },
  {
   "id": "matcha-pudding",
   "zh": "抹茶布丁",
   "en": "Matcha Pudding",
   "title": "MATCHA PUDDING",
   "colors": [
    {
     "en": "Matcha Green",
     "zh": "抹茶绿"
    },
    {
     "en": "Cream",
     "zh": "奶油白"
    },
    {
     "en": "Chocolate Brown",
     "zh": "巧克力棕"
    }
   ],
   "hair": "messy matcha-green hair",
   "hair_zh": "抹茶绿乱短发",
   "hairpins": "an upside-down pudding cup on the head",
   "hairpins_zh": "头上倒扣布丁杯",
   "headphones": "a matcha-powder scarf",
   "headphones_zh": "抹茶粉围巾",
   "gender": "boy"
  },
  {
   "id": "cat",
   "zh": "猫咪套餐",
   "en": "Cat",
   "title": "CAT",
   "colors": [
    {
     "en": "Orange",
     "zh": "橘"
    },
    {
     "en": "Cream",
     "zh": "奶油白"
    }
   ],
   "hair": "cream-blonde bob with cat ears",
   "hair_zh": "奶油金短发＋猫耳",
   "hairpins": "paw-print hair clip",
   "hairpins_zh": "肉球发夹",
   "headphones": "paw-print headphones",
   "headphones_zh": "肉球耳机",
   "gender": "girl"
  },
  {
   "id": "peach-oolong",
   "zh": "白桃乌龙",
   "en": "Peach Oolong",
   "title": "PEACH OOLONG",
   "colors": [
    {
     "en": "Peach Pink",
     "zh": "桃粉"
    },
    {
     "en": "Sage Green",
     "zh": "鼠尾草绿"
    },
    {
     "en": "Cream",
     "zh": "奶油白"
    }
   ],
   "hair": "long straight pastel-pink hair",
   "hair_zh": "粉色长直发",
   "hairpins": "peach-shaped hairpins",
   "hairpins_zh": "白桃发卡",
   "headphones": "peach headphones with a leaf",
   "headphones_zh": "带叶白桃耳机",
   "gender": "girl"
  }
 ]
}"""

# 系列表：每个系列自带预设数据 + 自己的构图/色调/人物选项。
# 新系列按同一份 key 结构写就行，前端下拉会自动多一项。
_SERIES_META = [
    {
        "id": "pop-food-girl",
        "name": "日系波普美食少女",
        "sub": "Niji 系",
        "label": "日系波普美食少女 · Niji 系",
        "data": PRESETS_DATA,
        "max_colors": 3,
        "shots": [
            {"id": "full", "name": "标准全身", "hint": "低机位大透视，一只厚底鞋占半张"},
            {"id": "close", "name": "特写近景", "hint": "脸和上半身填满画面，鞋压在底边"},
        ],
        "tones": [
            {"id": "pop", "name": "高饱和", "hint": "原味，撞色越狠越像"},
            {"id": "pastel", "name": "柔光淡彩", "hint": "低饱和奶油色，线条更软"},
        ],
        "genders": [
            {"id": "girl", "name": "少女"},
            {"id": "boy", "name": "少年"},
        ],
    },
]


def _series(sid: str | None = None) -> dict | None:
    """按 id / 中文名 / 全称找系列，找不到返回 None。空值走默认系列。"""
    key = (sid or DEFAULT_SERIES).strip()
    for s in _SERIES_META:
        if key in (s["id"], s["name"], s["label"]):
            return s
    return None


def _raw(sid: str | None = None) -> dict:
    s = _series(sid) or _SERIES_META[0]
    try:
        return json.loads(s.get("data") or PRESETS_DATA)
    except Exception:
        return {"flavors": [], "prompt_en": "", "prompt_zh": ""}


def _data() -> dict:
    try:
        return json.loads(PRESETS_DATA)
    except Exception:
        return {"flavors": [], "prompt_en": "", "prompt_zh": ""}


def _flavors(sid: str | None = None) -> list[dict]:
    return _raw(sid).get("flavors") or []


def _flavor_view(f: dict) -> dict:
    return {
        "id": f.get("id", ""),
        "zh": f.get("zh", ""),
        "en": f.get("en", ""),
        "title": f.get("title") or (f.get("en", "") or "").upper(),
        "colors": [{"en": c.get("en", ""), "zh": c.get("zh", "")}
                   for c in (f.get("colors") or [])],
        "hair": f.get("hair", ""),
        "hairpins": f.get("hairpins", ""),
        "headphones": f.get("headphones", ""),
        "gender": f.get("gender", "girl"),
    }


def catalog() -> dict:
    """面板要用的静态选项：系列 → 口味 / 构图 / 色调 / 人物。

    series 是全量列表（后续加系列只在这份里多一条）；顶层字段是默认系列的平铺，
    老调用方读 catalog()["flavors"] 依然能拿到东西。
    """
    series = []
    for s in _SERIES_META:
        series.append({
            "id": s["id"],
            "name": s["name"],
            "sub": s.get("sub", ""),
            "label": s.get("label") or s["name"],
            "ratio": RATIO,
            "size": SIZE,
            "max_colors": s.get("max_colors", MAX_COLORS),
            "flavors": [_flavor_view(f) for f in _flavors(s["id"])],
            "shots": s.get("shots") or [],
            "tones": s.get("tones") or [],
            "genders": s.get("genders") or [],
        })
    base = series[0] if series else {}
    return {
        "default_series": DEFAULT_SERIES,
        "max_batch": MAX_BATCH,
        "counts": list(range(1, MAX_BATCH + 1)),
        "series": series,
        # ---- 兼容层：默认系列平铺 ----
        "style": base.get("label", ""),
        "ratio": base.get("ratio", RATIO),
        "size": base.get("size", SIZE),
        "max_colors": base.get("max_colors", MAX_COLORS),
        "flavors": base.get("flavors", []),
        "shots": base.get("shots", []),
        "tones": base.get("tones", []),
        "genders": base.get("genders", []),
    }


def _split_colors(raw) -> list[str]:
    if isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        parts = str(raw or "").replace("，", ",").split(",")
    return [p.strip() for p in parts if p.strip()]


def _find(flavor_id: str, sid: str | None = None) -> dict | None:
    fid = (flavor_id or "").strip()
    if not fid:
        return None
    for f in _flavors(sid):
        if fid in (f.get("id"), f.get("zh"), f.get("en")):
            return f
    low = fid.lower()
    for f in _flavors(sid):
        hay = " ".join([f.get("id", ""), f.get("zh", ""), f.get("en", "")]).lower()
        if low in hay:
            return f
    return None


def build(req: dict) -> dict:
    """按请求拼出中英提示词。

    req 可用字段：series / flavor / food / food_zh / title / colors / hair /
    hairpins / headphones / shot / tone / gender
    """
    meta = _series(req.get("series"))
    if not meta:
        return {"ok": False, "error": f"没有这个系列：{req.get('series')}", "warnings": []}
    sid = meta["id"]
    data = _raw(sid)
    warnings: list[str] = []
    preset = None if (req.get("food") or "").strip() else _find(req.get("flavor") or "", sid)

    if preset:
        food_en = preset.get("en", "")
        food_zh = preset.get("zh", "")
        colors = _split_colors(req.get("colors")) or [c.get("en", "") for c in (preset.get("colors") or [])]
        colors_zh = [c.get("zh", "") for c in (preset.get("colors") or [])]
        hair = (req.get("hair") or "").strip() or preset.get("hair", "")
        hairpins = (req.get("hairpins") or "").strip() or preset.get("hairpins", "")
        phones = (req.get("headphones") or "").strip() or preset.get("headphones", "")
        gender = req.get("gender") or preset.get("gender") or "girl"
    else:
        food_en = (req.get("food") or "").strip()
        if not food_en:
            return {"ok": False, "error": "没选口味，也没填自定义食物名", "warnings": []}
        food_zh = (req.get("food_zh") or "").strip() or food_en
        colors = _split_colors(req.get("colors")) or ["Pink", "Red"]
        colors_zh = colors
        hair = (req.get("hair") or "").strip() or "twin-tails"
        hairpins = (req.get("hairpins") or "").strip()
        phones = (req.get("headphones") or "").strip()
        gender = req.get("gender") or "girl"

    if len(colors) < 2:
        warnings.append("主色不足 2 个：整张会单薄，建议补齐第二主色")
    if len(colors) > _MAX_COLORS:
        warnings.append(f"主色 {len(colors)} 个，超过 {_MAX_COLORS} 个就不是这个味了，砍到 2–3 个")

    food_low = food_en.lower()
    title = (req.get("title") or "").strip() or (preset or {}).get("title") or food_en.upper()
    if title != title.upper():
        title = title.upper()
        warnings.append("背景字已自动转成全大写（泡泡字更好认）")
    if len(title.split()) > 3:
        warnings.append("背景字超过 3 个单词，拼错率明显上升，建议缩写")

    shot = req.get("shot") or "full"
    tone = req.get("tone") or "pop"

    out = (data.get("prompt_en") or "")
    out = out.replace("[FOOD]", food_en)
    out = out.replace("[HAIR]", hair or "twin-tails")
    out = out.replace("[HAIRPINS]", hairpins or f"{food_low}-shaped hairpins")
    out = out.replace("[HEADPHONES]", phones or f"{food_low}-shaped headphones")
    out = out.replace("[food]", food_low)
    out = out.replace("[COLOR 1]", colors[0])
    out = out.replace("[COLOR 2]", colors[1] if len(colors) > 1 else colors[0])
    out = out.replace("[TITLE]", title)

    # 主色增减必须先做：后面柔光档会把 "ultra saturated" 整段换掉，
    # 顺序反了三色 accent 句就匹配不到，静默丢掉第三个颜色。
    if len(colors) > 2:
        out = out.replace(
            f"ultra saturated {colors[0]} and {colors[1]} palette",
            f"ultra saturated {colors[0]} and {colors[1]} palette, accented with {colors[2]}")
    if len(colors) == 1:
        out = out.replace(f"ultra saturated {colors[0]} and {colors[0]} palette",
                          f"ultra saturated {colors[0]} palette")

    if gender in _GENDER and gender != "girl":
        a, b = _GENDER[gender]
        out = out.replace("one cute anime girl", a).replace("girl sitting", b)

    if shot == "close":
        out = out.replace(_SHOT_FULL, _SHOT_CLOSE)

    if tone == "pastel":
        out = out.replace(_TONE_POP_HEAD, _TONE_PASTEL_HEAD)
        # accent 句里还带着 ultra saturated，柔光档统一换掉
        out = out.replace("ultra saturated ", "pastel ")

    zh = (data.get("prompt_zh") or "")
    zh = zh.replace("[FOOD_ZH]", food_zh)
    zh = zh.replace("[HAIR]", (preset or {}).get("hair_zh") or hair)
    zh = zh.replace("[HAIRPINS]", (preset or {}).get("hairpins_zh") or hairpins
                    or f"{food_zh}造型发卡")
    zh = zh.replace("[HEADPHONES]", (preset or {}).get("headphones_zh") or phones
                    or f"{food_zh}造型耳机")
    zh = zh.replace("[COLOR_ZH]", "＋".join(colors_zh if preset and not req.get("colors") else colors))
    zh = zh.replace("[TITLE]", title)
    if gender == "boy":
        zh = zh.replace("一个可爱少女", "一个可爱少年")

    if "[" in out or "[" in zh:
        warnings.append("还有未填的占位符，检查传入参数")

    return {
        "ok": True,
        "series": sid,
        "series_label": meta.get("label") or meta["name"],
        "name": f"{food_zh} · {title}",
        "prompt": out,
        "prompt_zh": zh,
        "title": title,
        "food": food_en,
        "food_zh": food_zh,
        "colors": colors,
        "shot": shot,
        "tone": tone,
        "gender": gender,
        "size": _SIZE,
        "ratio": _RATIO,
        "warnings": warnings,
    }


def build_batch(req: dict) -> dict:
    """一次出 N 条，按口味列表从当前选中那个开始往后取（不够就循环）。

    批量走纯预设：用户手改的食物名/发色只在单条时生效，批量时按每个口味
    自己的参数走，否则 N 条会变成同一套发饰配 N 个食物，等于白出。
    """
    meta = _series(req.get("series"))
    if not meta:
        return {"ok": False, "error": f"没有这个系列：{req.get('series')}", "warnings": []}
    sid = meta["id"]
    flavors = _flavors(sid)
    if not flavors:
        return {"ok": False, "error": "这个系列还没有口味数据", "warnings": []}

    try:
        count = int(req.get("count") or 1)
    except (TypeError, ValueError):
        count = 1
    count = max(1, min(MAX_BATCH, count))

    custom = not (req.get("flavor") or "").strip() and (req.get("food") or "").strip()
    if custom:
        one = build(req)
        if not one.get("ok"):
            return one
        one["seq"] = 1
        return {"ok": True, "series": sid, "count": 1, "items": [one],
                "note": "自定义食物只出 1 条，批量要选具体口味"}

    start = 0
    cur = _find(req.get("flavor") or "", sid)
    if cur:
        start = flavors.index(cur)

    items = []
    for i in range(count):
        f = flavors[(start + i) % len(flavors)]
        one = build({
            "series": sid,
            "flavor": f.get("id"),
            "shot": req.get("shot"),
            "tone": req.get("tone"),
            # 用户显式点过性别才统一套用，否则每条按自己预设的性别
            "gender": req.get("gender") if req.get("gender_touched") else "",
        })
        if not one.get("ok"):
            return one
        one["seq"] = i + 1
        items.append(one)

    return {"ok": True, "series": sid, "count": len(items), "items": items,
            "note": _tweak_note(req)}


def _tweak_note(req: dict) -> str:
    """批量忽略手改字段这件事必须说出来。

    前端只把「跟预设不一样」的字段发过来，所以这里收到什么就说明用户改了什么；
    沉默地忽略，用户会以为改的发色生效了，实际 N 条全是各自预设。
    """
    tweaked = [k for k in ("title", "colors", "hair", "hairpins", "headphones")
               if str(req.get(k) or "").strip()]
    if not tweaked:
        return ""
    label = {"title": "标题", "colors": "配色", "hair": "发型",
             "hairpins": "发饰", "headphones": "配饰"}
    return ("批量按每个口味自己的预设走，手改的"
            + " / ".join(label[k] for k in tweaked) + "只对单条生效")

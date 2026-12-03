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

# 复古旅行海报：丝网印刷 / 石版画，字少、平涂、留白，出图最稳的一类。
TRAVEL_DATA = r"""{
 "prompt_en": "Vintage travel poster, vertical 2:3, 1950s silkscreen lithograph style, flat color blocks with slight ink misregistration and paper grain, simplified geometric shapes, strong clean silhouettes, [PALETTE] palette. The scene is [SUBJ]: [D1], with [D2] in the foreground, [D3]. A bold flat sans-serif headline \"[TITLE]\" sits in the upper third, a thin caption band with small lettering runs along the bottom edge, wide even margins, classic print poster composition. No photograph, no gradient mesh, no 3D render, no extra text.",
 "prompt_zh": "复古旅行海报，竖版 2:3，1950 年代丝网石版风格，平涂色块、轻微套色错位与纸纹，几何简化造型，轮廓干净利落，[PALETTE_ZH]配色；画面是[SUBJ_ZH]：[D1_ZH]，前景[D2_ZH]，[D3_ZH]；上部三分之一放粗体无衬线大标题「[TITLE]」，底边一条小字地名条，四周留白均匀，标准印刷海报版式。不要照片、不要渐变网格、不要 3D 渲染、不要多写一个字。",
 "flavors": [
  {
   "id": "kyoto",
   "zh": "京都",
   "en": "Kyoto",
   "title": "KYOTO",
   "colors": [
    {"en": "Vermilion", "zh": "朱红"},
    {"en": "Cream", "zh": "米白"},
    {"en": "Ink Black", "zh": "墨黑"}
   ],
   "d1": "a five-story pagoda rising above tiled rooftops",
   "d2": "a leaning pine branch",
   "d3": "soft morning mist between the roofs",
   "d1_zh": "层叠瓦顶之上的五重塔",
   "d2_zh": "一枝斜出的松枝",
   "d3_zh": "屋顶之间一层薄晨雾"
  },
  {
   "id": "lisbon",
   "zh": "里斯本",
   "en": "Lisbon",
   "title": "LISBON",
   "colors": [
    {"en": "Mustard Yellow", "zh": "芥末黄"},
    {"en": "Cobalt Blue", "zh": "钴蓝"},
    {"en": "Chalk White", "zh": "粉白"}
   ],
   "d1": "a yellow tram climbing a steep cobbled street",
   "d2": "blue azulejo tiled facades",
   "d3": "laundry lines strung between windows",
   "d1_zh": "爬坡的黄色电车",
   "d2_zh": "蓝白瓷砖立面",
   "d3_zh": "窗与窗之间晾着的衣服"
  },
  {
   "id": "santorini",
   "zh": "圣托里尼",
   "en": "Santorini",
   "title": "SANTORINI",
   "colors": [
    {"en": "Aegean Blue", "zh": "爱琴海蓝"},
    {"en": "Whitewash", "zh": "白墙白"},
    {"en": "Terracotta", "zh": "陶土橙"}
   ],
   "d1": "whitewashed cubic houses with blue domes",
   "d2": "a bougainvillea branch",
   "d3": "a calm sea horizon behind the village",
   "d1_zh": "白墙蓝顶的方盒子房子",
   "d2_zh": "一枝三角梅",
   "d3_zh": "村后平静的海平线"
  },
  {
   "id": "havana",
   "zh": "哈瓦那",
   "en": "Havana",
   "title": "HAVANA",
   "colors": [
    {"en": "Faded Pink", "zh": "褪色粉"},
    {"en": "Turquoise", "zh": "松石绿"},
    {"en": "Sand", "zh": "沙黄"}
   ],
   "d1": "a 1950s pink convertible parked on a colonial street",
   "d2": "palm fronds cutting into the frame",
   "d3": "peeling paint and rust on the walls",
   "d1_zh": "停在殖民风街道上的粉色老爷车",
   "d2_zh": "探进画面的棕榈叶",
   "d3_zh": "墙皮剥落与锈迹"
  },
  {
   "id": "iceland",
   "zh": "冰岛黑沙滩",
   "en": "Iceland",
   "title": "ICELAND",
   "colors": [
    {"en": "Slate Grey", "zh": "岩灰"},
    {"en": "Ice Blue", "zh": "冰蓝"},
    {"en": "Moss Green", "zh": "苔绿"}
   ],
   "d1": "basalt sea stacks standing in black sand",
   "d2": "a lone turf-roof cabin",
   "d3": "low arctic light across wet flats",
   "d1_zh": "黑沙滩上立的玄武岩石柱",
   "d2_zh": "一栋独自的草皮屋顶小屋",
   "d3_zh": "湿地上低斜的极地光"
  },
  {
   "id": "sahara",
   "zh": "撒哈拉",
   "en": "Sahara",
   "title": "SAHARA",
   "colors": [
    {"en": "Sand Ochre", "zh": "沙赭"},
    {"en": "Burnt Orange", "zh": "焦橙"},
    {"en": "Deep Plum", "zh": "深紫"}
   ],
   "d1": "a camel caravan crossing the dunes",
   "d2": "wind ripples on the sand",
   "d3": "a huge low sun near the horizon",
   "d1_zh": "穿越沙丘的驼队",
   "d2_zh": "风在沙面压出的波纹",
   "d3_zh": "贴近地平线的一轮大太阳"
  },
  {
   "id": "hongkong",
   "zh": "香港天星小轮",
   "en": "Hong Kong",
   "title": "HONG KONG",
   "colors": [
    {"en": "Ferry Green", "zh": "渡轮绿"},
    {"en": "Cream", "zh": "奶白"},
    {"en": "Harbour Navy", "zh": "维港深蓝"}
   ],
   "d1": "a green and white Star Ferry crossing Victoria Harbour",
   "d2": "a wall of dense towers behind it",
   "d3": "harbour haze at dusk",
   "d1_zh": "绿白配色的天星小轮横过维港",
   "d2_zh": "身后密不透风的楼群",
   "d3_zh": "傍晚的海面薄雾"
  },
  {
   "id": "alps",
   "zh": "瑞士少女峰",
   "en": "Swiss Alps",
   "title": "SWISS ALPS",
   "colors": [
    {"en": "Signal Red", "zh": "信号红"},
    {"en": "Snow White", "zh": "雪白"},
    {"en": "Glacier Blue", "zh": "冰川蓝"}
   ],
   "d1": "a red cogwheel train on a mountain ledge",
   "d2": "snow-covered pine forest",
   "d3": "glacier peaks in clear thin air",
   "d1_zh": "山腰栈道上的红色齿轨列车",
   "d2_zh": "积雪的松林",
   "d3_zh": "清透空气里的冰川峰"
  }
 ]
}"""

# 等距微缩：方形切面底座 + 45 度视角，适合封面和生活场景。
ISO_DATA = r"""{
 "prompt_en": "Isometric miniature diorama, vertical 2:3, one square cut-away base floating on a plain seamless background, 45-degree isometric view, tilt-shift miniature look, soft studio lighting with clean shadows, [PALETTE] palette, tiny handcrafted props with crisp detail. Scene: [SUBJ], with [D1], [D2], [D3]. Everything sits inside the base with a clean cut edge, no walls beyond the diorama, generous empty background, product-photography finish. No text, no watermark, no human-scale realism.",
 "prompt_zh": "等距微缩场景，竖版 2:3，一块方形切面底座悬浮在纯净无缝背景上，45 度等距视角，移轴微缩质感，柔和影棚布光与干净投影，[PALETTE_ZH]配色，小巧手作道具、细节锐利；场景是[SUBJ_ZH]：[D1_ZH]，[D2_ZH]，[D3_ZH]；所有元素都在底座内，切边干净，底座之外没有墙，背景大面积留空，产品摄影级收尾。不要文字、不要水印、不要真人比例。",
 "flavors": [
  {
   "id": "konbini",
   "zh": "深夜便利店",
   "en": "Late-night Convenience Store",
   "title": "KONBINI",
   "colors": [
    {"en": "Fluorescent White", "zh": "日光白"},
    {"en": "Bottle Green", "zh": "瓶绿"},
    {"en": "Asphalt Grey", "zh": "沥青灰"}
   ],
   "d1": "a glowing counter with drink fridges along the back wall",
   "d2": "a tiny clerk restocking a shelf",
   "d3": "cold light spilling onto wet asphalt outside",
   "d1_zh": "背墙一排饮料冷柜、发着光的收银台",
   "d2_zh": "一个正在补货的小店员",
   "d3_zh": "冷光洒到门外湿漉漉的柏油路上"
  },
  {
   "id": "bookstore",
   "zh": "旧书店阁楼",
   "en": "Second-hand Bookshop Loft",
   "title": "BOOKS",
   "colors": [
    {"en": "Amber", "zh": "琥珀"},
    {"en": "Walnut Brown", "zh": "胡桃棕"},
    {"en": "Dust Grey", "zh": "尘灰"}
   ],
   "d1": "floor-to-ceiling shelves with a rolling ladder",
   "d2": "a cat asleep on a stack of books",
   "d3": "warm amber light from one desk lamp",
   "d1_zh": "顶到天花板的书架和滑动梯",
   "d2_zh": "睡在书堆上的猫",
   "d3_zh": "一盏台灯打出的暖琥珀光"
  },
  {
   "id": "laundry",
   "zh": "天台洗衣房",
   "en": "Rooftop Laundry",
   "title": "LAUNDRY",
   "colors": [
    {"en": "Sky Blue", "zh": "天蓝"},
    {"en": "Off White", "zh": "米白"},
    {"en": "Terracotta", "zh": "陶土橙"}
   ],
   "d1": "a row of front-loading washing machines",
   "d2": "bedsheets hanging on a line",
   "d3": "late afternoon sun and long shadows",
   "d1_zh": "一排滚筒洗衣机",
   "d2_zh": "晾衣绳上挂着的床单",
   "d3_zh": "午后斜阳和拉长的影子"
  },
  {
   "id": "bakery",
   "zh": "面包店后厨",
   "en": "Bakery Kitchen",
   "title": "BAKERY",
   "colors": [
    {"en": "Golden Crust", "zh": "面包金"},
    {"en": "Flour White", "zh": "面粉白"},
    {"en": "Copper", "zh": "铜色"}
   ],
   "d1": "a marble counter of proofing dough beside a deck oven",
   "d2": "a baker dusted with flour",
   "d3": "golden light from the open oven door",
   "d1_zh": "大理石台面上醒发的面团和一座炉",
   "d2_zh": "沾满面粉的面包师",
   "d3_zh": "烤箱门里透出的金光"
  },
  {
   "id": "flower",
   "zh": "花店清晨",
   "en": "Flower Shop Morning",
   "title": "FLOWERS",
   "colors": [
    {"en": "Blush Pink", "zh": "胭脂粉"},
    {"en": "Eucalyptus Green", "zh": "尤加利绿"},
    {"en": "Morning Blue", "zh": "晨蓝"}
   ],
   "d1": "buckets of tulips and eucalyptus at the doorway",
   "d2": "a shopkeeper unwrapping kraft paper",
   "d3": "cool blue morning light on the floor",
   "d1_zh": "门口一桶桶郁金香和尤加利",
   "d2_zh": "正在拆牛皮纸的店主",
   "d3_zh": "地上落着的清冷晨光"
  },
  {
   "id": "record",
   "zh": "唱片行",
   "en": "Record Store",
   "title": "VINYL",
   "colors": [
    {"en": "Neon Magenta", "zh": "霓虹品红"},
    {"en": "Midnight Blue", "zh": "午夜蓝"},
    {"en": "Chrome", "zh": "铬银"}
   ],
   "d1": "crates of vinyl beside a listening booth",
   "d2": "a customer flipping through records",
   "d3": "neon sign glow through the window",
   "d1_zh": "试听间旁一箱箱黑胶",
   "d2_zh": "正在翻唱片的客人",
   "d3_zh": "窗外透进来的霓虹光"
  },
  {
   "id": "ramen",
   "zh": "街边拉面摊",
   "en": "Street Ramen Stall",
   "title": "RAMEN",
   "colors": [
    {"en": "Lantern Red", "zh": "灯笼红"},
    {"en": "Bone Broth Cream", "zh": "骨汤米"},
    {"en": "Night Indigo", "zh": "夜靛"}
   ],
   "d1": "a steaming pot with rows of toppings",
   "d2": "two customers on stools",
   "d3": "a red paper lantern hanging above",
   "d1_zh": "冒着热气的汤锅和一排配料",
   "d2_zh": "坐在凳上的两个客人",
   "d3_zh": "头顶一盏红纸灯笼"
  },
  {
   "id": "platform",
   "zh": "小站台",
   "en": "Country Station Platform",
   "title": "PLATFORM",
   "colors": [
    {"en": "Signal Green", "zh": "信号绿"},
    {"en": "Fog Grey", "zh": "雾灰"},
    {"en": "Rust", "zh": "铁锈红"}
   ],
   "d1": "a small platform with a timetable board",
   "d2": "a commuter holding an umbrella",
   "d3": "a train arriving in soft fog",
   "d1_zh": "立着时刻表的小站台",
   "d2_zh": "撑伞等车的乘客",
   "d3_zh": "雾里进站的一列车"
  }
 ]
}"""

# 新中式水墨：宣纸、留白、单色墨阶，一枚朱印收尾。
INK_DATA = r"""{
 "prompt_en": "Traditional Chinese ink wash painting on textured xuan paper, vertical 2:3, single ink tone with dry-brush texture and wet bleeding edges, [PALETTE] palette, at least seventy percent of the paper left empty, one small vermilion seal in a lower corner, extremely restrained composition, hand-painted with a brush. Subject: [SUBJ], with [D1], [D2], [D3]. Flat ink only, visible paper fibers. No photograph, no 3D render, no gradient glow, no western perspective, no extra calligraphy.",
 "prompt_zh": "中国传统水墨，竖版 2:3，宣纸质感，单色墨阶、枯笔飞白与湿墨渗边，[PALETTE_ZH]配色，至少七成留白，下方一角一枚小朱印，构图极简，毛笔手绘；画的是[SUBJ_ZH]：[D1_ZH]，[D2_ZH]，[D3_ZH]；只要平涂墨色，纸纤维可见；不要照片、不要 3D、不要发光渐变、不要西式透视、不要多余题字。",
 "flavors": [
  {
   "id": "lichun",
   "zh": "立春柳岸",
   "en": "Willow Bank in Early Spring",
   "title": "LICHUN",
   "colors": [
    {"en": "Light Ink", "zh": "淡墨"},
    {"en": "Vermilion", "zh": "朱红"}
   ],
   "d1": "a few sweeping willow branches",
   "d2": "a tiny empty skiff",
   "d3": "vast untouched paper as water",
   "d1_zh": "几笔横扫的柳枝",
   "d2_zh": "一叶空着的小舟",
   "d3_zh": "大片留白当作水面"
  },
  {
   "id": "yushui",
   "zh": "雨水石阶",
   "en": "Rain on Stone Steps",
   "title": "YUSHUI",
   "colors": [
    {"en": "Wet Ink", "zh": "湿墨"},
    {"en": "Moss Green", "zh": "苔绿"}
   ],
   "d1": "mossy stone steps going up",
   "d2": "rain rings spreading in a puddle",
   "d3": "ink bleeding softly into the paper",
   "d1_zh": "长着青苔的石阶向上",
   "d2_zh": "水洼里荡开的雨圈",
   "d3_zh": "墨在纸上慢慢洇开"
  },
  {
   "id": "celadon",
   "zh": "青瓷山茶",
   "en": "Celadon Vase with Camellia",
   "title": "CELADON",
   "colors": [
    {"en": "Ink Grey", "zh": "墨灰"},
    {"en": "Celadon", "zh": "青瓷"},
    {"en": "Vermilion", "zh": "朱红"}
   ],
   "d1": "a single celadon vase",
   "d2": "one drooping camellia branch",
   "d3": "deep empty space around it",
   "d1_zh": "一只孤零零的青瓷瓶",
   "d2_zh": "一枝低垂的山茶",
   "d3_zh": "四周大片的空"
  },
  {
   "id": "lotus",
   "zh": "枯荷听雨",
   "en": "Withered Lotus",
   "title": "LOTUS",
   "colors": [
    {"en": "Charcoal Ink", "zh": "焦墨"},
    {"en": "Rust Brown", "zh": "赭褐"}
   ],
   "d1": "a withered lotus stalk bent over a pond",
   "d2": "one dry seed pod",
   "d3": "a faint water line across the paper",
   "d1_zh": "折向水面的枯荷梗",
   "d2_zh": "一只干透的莲蓬",
   "d3_zh": "纸上一条极淡的水痕"
  },
  {
   "id": "mountain",
   "zh": "远山",
   "en": "Distant Mountains",
   "title": "MOUNTAINS",
   "colors": [
    {"en": "Diluted Ink", "zh": "淡墨"},
    {"en": "Mist Grey", "zh": "雾灰"}
   ],
   "d1": "layered ridges fading into mist",
   "d2": "a small pavilion on a rock",
   "d3": "unpainted paper reading as cloud",
   "d1_zh": "一层层淡进雾里的山脊",
   "d2_zh": "崖石上一座小亭",
   "d3_zh": "未落笔的白当作云"
  },
  {
   "id": "bamboo",
   "zh": "竹影",
   "en": "Bamboo Shadow",
   "title": "BAMBOO",
   "colors": [
    {"en": "Deep Ink", "zh": "浓墨"},
    {"en": "Paper White", "zh": "纸白"}
   ],
   "d1": "three bamboo stalks",
   "d2": "their shadow cast on a white wall",
   "d3": "one leaf falling",
   "d1_zh": "三竿竹子",
   "d2_zh": "投在白墙上的竹影",
   "d3_zh": "一片正在落的叶子"
  },
  {
   "id": "boat",
   "zh": "寒江孤舟",
   "en": "Lone Boat on a Cold River",
   "title": "BOAT",
   "colors": [
    {"en": "Wash Ink", "zh": "水洗墨"},
    {"en": "Straw Yellow", "zh": "枯黄"}
   ],
   "d1": "a lone fishing boat",
   "d2": "an old fisherman in a straw hat",
   "d3": "still water and empty sky",
   "d1_zh": "一条独自的渔船",
   "d2_zh": "戴斗笠的老渔翁",
   "d3_zh": "静水与空天"
  },
  {
   "id": "pine-snow",
   "zh": "松雪",
   "en": "Pine in Snow",
   "title": "PINE",
   "colors": [
    {"en": "Ash Ink", "zh": "灰墨"},
    {"en": "Snow White", "zh": "雪白"}
   ],
   "d1": "a bent pine under heavy snow",
   "d2": "a small stone lantern",
   "d3": "grey-white silence all around",
   "d1_zh": "压着厚雪的一棵弯松",
   "d2_zh": "一座小石灯笼",
   "d3_zh": "四周灰白的静"
  }
 ]
}"""

# 彩铅折纸绘本：哑光彩纸裁折塑形，主折面+折脊+搭接投影。
# 两档色调对应悠悠漫的「折纸艺术」（全彩本色，冷白肤）与「折纸立体」（薄挺纸片建纵深，浅桃粉肤）。
ORIGAMI_DATA = r"""{
 "prompt_en": "Paper craft illustration, vertical 2:3, characters clothing props and environment sculpted from matte colored paper, big main fold planes with clear fold ridges, turned edges and overlapping paper layers leaving narrow cast shadows at the joints, [PALETTE] palette, soft directional daylight keeping neutral local colors, clean comic facial features drawn with fine lines and simple color planes on the paper surface. Subject: [SUBJ], with [D1], [D2], [D3]. Paper fibers visible, hand-crafted feel. No photograph, no glossy 3D render, no painterly blur, no typography on the image.",
 "prompt_zh": "折纸纸艺插画，竖版 2:3，人物、衣物、道具和环境都用哑光彩纸裁折塑形，大块主折面配清楚折脊，翻边与搭接处留窄窄的遮挡投影，[PALETTE_ZH]配色，柔和有方向的光、物件保持本色，五官用细线和简洁色面画在纸面上；画的是[SUBJ_ZH]：[D1_ZH]，[D2_ZH]，[D3_ZH]；纸纤维可见，手工质感；不要照片、不要亮面 3D 渲染、不要油画糊、不要画面文字。",
 "flavors": [
  {
   "id": "hospital-corridor",
   "zh": "医院走廊",
   "en": "Hospital Corridor",
   "title": "HOSPITAL",
   "colors": [
    {"en": "Mint Blue", "zh": "薄荷蓝"},
    {"en": "Cream White", "zh": "奶油白"}
   ],
   "d1": "a young woman in a hospital gown walking down the corridor",
   "d2": "an IV stand rolling along beside her",
   "d3": "morning light falling through the corridor windows",
   "d1_zh": "穿病号服沿走廊走的年轻女人",
   "d2_zh": "身侧一路跟着的输液架",
   "d3_zh": "落进走廊的晨光"
  },
  {
   "id": "office-showdown",
   "zh": "办公室摊牌",
   "en": "Office Showdown",
   "title": "OFFICE",
   "colors": [
    {"en": "Ink Blue", "zh": "藏蓝"},
    {"en": "Warm Grey", "zh": "暖灰"},
    {"en": "Paper White", "zh": "纸白"}
   ],
   "d1": "a man in a suit standing behind a desk",
   "d2": "a resignation letter lying open on the desk",
   "d3": "window light cut into strips by the blinds",
   "d1_zh": "西装男人站在办公桌后",
   "d2_zh": "桌上摊开的一封辞职信",
   "d3_zh": "被百叶窗切成一条条的窗光"
  },
  {
   "id": "rainy-station",
   "zh": "雨后车站",
   "en": "Station After Rain",
   "title": "STATION",
   "colors": [
    {"en": "Slate Blue", "zh": "青灰蓝"},
    {"en": "Amber", "zh": "琥珀黄"}
   ],
   "d1": "a woman in a trench coat folding her umbrella",
   "d2": "the wet platform reflecting the station lights",
   "d3": "a distant train pulling in",
   "d1_zh": "穿风衣正在收伞的女人",
   "d2_zh": "倒映着站灯的湿漉漉站台",
   "d3_zh": "远处正在进站的列车"
  },
  {
   "id": "midnight-kitchen",
   "zh": "深夜厨房",
   "en": "Midnight Kitchen",
   "title": "MIDNIGHT",
   "colors": [
    {"en": "Cream White", "zh": "奶油白"},
    {"en": "Warm Yellow", "zh": "暖黄"}
   ],
   "d1": "a woman in an apron standing by the stove",
   "d2": "one pot of noodles steaming",
   "d3": "only the range hood light left on",
   "d1_zh": "系着围裙站在灶台前的女人",
   "d2_zh": "冒着热气的一锅面",
   "d3_zh": "只亮着的一盏抽油烟机灯"
  },
  {
   "id": "classroom-dusk",
   "zh": "黄昏教室",
   "en": "Classroom at Dusk",
   "title": "CLASSROOM",
   "colors": [
    {"en": "Sunset Orange", "zh": "夕阳橙"},
    {"en": "Dust Blue", "zh": "灰蓝"}
   ],
   "d1": "the one student left behind cleaning the blackboard",
   "d2": "long shadows stretching across the desks",
   "d3": "chalk dust floating in the slanted light",
   "d1_zh": "留下擦黑板的一个学生",
   "d2_zh": "拉长在课桌上的影子",
   "d3_zh": "斜光里浮着的粉笔灰"
  },
  {
   "id": "rooftop-wind",
   "zh": "天台的风",
   "en": "Rooftop Wind",
   "title": "ROOFTOP",
   "colors": [
    {"en": "Sky Blue", "zh": "天蓝"},
    {"en": "Uniform Grey", "zh": "制服灰"}
   ],
   "d1": "a schoolgirl pressing down her skirt in the wind",
   "d2": "loose papers fluttering out of her bag",
   "d3": "city rooftops stretching out below",
   "d1_zh": "在天台上按住裙摆的女高中生",
   "d2_zh": "从书包里翻飞出来的试卷",
   "d3_zh": "脚下铺开的城市屋顶"
  },
  {
   "id": "convenience-night",
   "zh": "便利店夜灯",
   "en": "Night at the Corner Store",
   "title": "CORNER",
   "colors": [
    {"en": "Cold White", "zh": "冷白"},
    {"en": "Store Green", "zh": "店招绿"}
   ],
   "d1": "a clerk restocking the shelves",
   "d2": "steam rising from the hot food counter",
   "d3": "cold white glow against the dark street outside",
   "d1_zh": "正在补货的店员",
   "d2_zh": "热食柜冒上来的白汽",
   "d3_zh": "顶住门外黑夜的冷白光"
  },
  {
   "id": "umbrella-street",
   "zh": "伞下同行",
   "en": "Under One Umbrella",
   "title": "UMBRELLA",
   "colors": [
    {"en": "Umbrella Red", "zh": "伞红"},
    {"en": "Ink Grey", "zh": "墨灰"}
   ],
   "d1": "two people sharing one red umbrella",
   "d2": "puddles mirroring the shop signs",
   "d3": "rain streaks lit by the streetlamp",
   "d1_zh": "共撑一把红伞的两个人",
   "d2_zh": "倒映着招牌的水洼",
   "d3_zh": "路灯里拉出来的雨丝"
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
        "wx_tags": ["#美食插画", "#波普风", "#二次元"],
        "wx_feature": "粗黑描边、平涂撞色和超大泡泡字是这套图的招牌，食物被拟人成少女，主题一眼就能认出来，做美食探店和好物种草，首图不用再补说明。",
        "data": PRESETS_DATA,
        "max_colors": 3,
        "fields": [
            {"label": "主题英文名", "ph": "Strawberry Cake"},
            {"label": "背景泡泡字", "ph": "STRAWBERRY CAKE"},
            {"label": "主色 2–3 个", "ph": "Pink,Red"},
            {"label": "发色发型", "ph": "pink twin-tails"},
            {"label": "发饰", "ph": "strawberry-shaped hairpins"},
            {"label": "耳机 / 配饰", "ph": "strawberry headphones"},
        ],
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
    {
        "id": "vintage-travel",
        "name": "复古旅行海报",
        "sub": "丝网印刷",
        "label": "复古旅行海报 · 丝网印刷",
        "wx_tags": ["#旅行海报", "#复古设计", "#丝网印刷"],
        "wx_feature": "1950 年代丝网石版的味道全在平涂色块、套色错位和纸纹里，地标被简化成几何形状，顶部大标题压底部地名条，城市选题拿来就能当封面。",
        "data": TRAVEL_DATA,
        "max_colors": 3,
        "fields": [
            {"label": "地名英文名", "ph": "Kyoto"},
            {"label": "海报标题", "ph": "KYOTO"},
            {"label": "主色 2–3 个", "ph": "Vermilion,Cream"},
            {"label": "主体地标", "ph": "five-story pagoda"},
            {"label": "前景", "ph": "leaning pine branch"},
            {"label": "氛围", "ph": "morning mist"},
        ],
        "shots": [
            {"id": "full", "name": "满版海报", "hint": "色块铺满，标准印刷海报"},
            {"id": "frame", "name": "留白画框", "hint": "外面套一圈米白纸边，像装裱"},
        ],
        "shot_suffix": {
            "frame": {
                "en": "The whole poster is inset inside a wide cream paper border, like a framed vintage print.",
                "zh": "整张海报嵌在一圈宽米白纸边里，像装裱好的老版画。",
            },
        },
        "tones": [
            {"id": "warm", "name": "暖旧纸", "hint": "泛黄纸色、褪色油墨"},
            {"id": "cool", "name": "冷调夜蓝", "hint": "双色夜蓝，深影子"},
        ],
        "tone_suffix": {
            "warm": {
                "en": "Warm aged paper tone, sun-faded inks, yellowed highlights.",
                "zh": "暖旧纸调，油墨被晒淡，高光偏黄。",
            },
            "cool": {
                "en": "Cool night-blue duotone, deep shadows, cold moonlight.",
                "zh": "冷调夜蓝双色，影子更重，月光偏冷。",
            },
        },
        "genders": [],
    },
    {
        "id": "iso-diorama",
        "name": "等距微缩场景",
        "sub": "Miniature",
        "label": "等距微缩场景 · Miniature",
        "wx_tags": ["#微缩场景", "#等距视角", "#手作感"],
        "wx_feature": "45 度俯视、方形切面底座和移轴浅景深，把一条街、一间店缩成手边的玩具模型，生活流和职场故事放进去，细节越看越多。",
        "data": ISO_DATA,
        "max_colors": 3,
        "fields": [
            {"label": "场景英文名", "ph": "Late-night Convenience Store"},
            {"label": "招牌字（可空）", "ph": "KONBINI"},
            {"label": "主色 2–3 个", "ph": "White,Green"},
            {"label": "核心道具", "ph": "drink fridges"},
            {"label": "小人物", "ph": "clerk restocking"},
            {"label": "光与氛围", "ph": "cold fluorescent glow"},
        ],
        "shots": [
            {"id": "full", "name": "底座全貌", "hint": "整块方形底座，45 度看全"},
            {"id": "macro", "name": "俯视微距", "hint": "推近俯拍，浅景深"},
        ],
        "shot_suffix": {
            "macro": {
                "en": "Camera pushed closer for a tighter top-down macro crop of the diorama, shallow depth of field.",
                "zh": "镜头推近做俯拍微距裁切，浅景深。",
            },
        },
        "tones": [
            {"id": "day", "name": "日间柔光", "hint": "白天影棚，影子软"},
            {"id": "night", "name": "夜灯", "hint": "只留场景内光源，暗场"},
        ],
        "tone_suffix": {
            "day": {
                "en": "Bright soft daylight, gentle shadow falloff, airy mood.",
                "zh": "明亮柔和的日光，影子过渡很软，整体通透。",
            },
            "night": {
                "en": "Night mood, only the in-scene lights glowing, dark surround, warm pools of light.",
                "zh": "夜景，只有场景内的灯在亮，四周压暗，一团团暖光。",
            },
        },
        "genders": [],
    },
    {
        "id": "ink-wash",
        "name": "新中式水墨",
        "sub": "Ink",
        "label": "新中式水墨 · Ink",
        "wx_tags": ["#水墨画", "#新中式", "#国风插画"],
        "wx_feature": "宣纸质感、墨分浓淡、枯笔飞白，七成留白配一角朱印，画面越简越有分量，节气和文化选题用它，不用再靠堆元素撑场面。",
        "data": INK_DATA,
        "max_colors": 3,
        "fields": [
            {"label": "意象英文名", "ph": "Distant Mountains"},
            {"label": "作品名（不出字）", "ph": "MOUNTAINS"},
            {"label": "墨色 2–3 个", "ph": "Diluted Ink,Mist Grey"},
            {"label": "主体", "ph": "layered ridges in mist"},
            {"label": "点景", "ph": "small pavilion"},
            {"label": "留白", "ph": "unpainted paper as cloud"},
        ],
        "shots": [
            {"id": "scroll", "name": "竖幅挂轴", "hint": "细长构图，上下留白"},
            {"id": "album", "name": "册页小景", "hint": "小品，元素更少"},
        ],
        "shot_suffix": {
            "album": {
                "en": "Reads as a small album leaf: more margins, fewer elements, quieter composition.",
                "zh": "像一开册页小品：边距更大，元素更少，更静。",
            },
        },
        "tones": [
            {"id": "light", "name": "淡墨", "hint": "墨色轻，湿笔多"},
            {"id": "dense", "name": "浓墨", "hint": "焦墨压阵，骨架硬"},
        ],
        "tone_suffix": {
            "light": {
                "en": "Light diluted ink washes, plenty of wet bleeding, airy and soft.",
                "zh": "淡墨多水，湿笔洇开，轻而透。",
            },
            "dense": {
                "en": "Dense dark ink with dry-brush edges, strong bone structure, higher contrast.",
                "zh": "浓墨压阵，枯笔见骨，对比更硬。",
            },
        },
        "genders": [],
    },
    {
        "id": "origami-paper",
        "name": "彩铅折纸绘本",
        "sub": "Paper Craft",
        "label": "彩铅折纸绘本 · Paper Craft",
        "wx_tags": ["#折纸绘本", "#纸艺", "#彩铅插画"],
        "wx_feature": "彩铅叠色配折纸切面，人物和场景都留着手工的毛边，叙事感比平涂插画强，流程说明和职场故事画成一组，连贯又不容易撞图。",
        "data": ORIGAMI_DATA,
        "max_colors": 3,
        "fields": [
            {"label": "场景英文名", "ph": "Hospital Corridor"},
            {"label": "画名（不出字）", "ph": "HOSPITAL"},
            {"label": "主色 2–3 个", "ph": "Mint Blue,Cream"},
            {"label": "主体 / 人物", "ph": "a nurse walking the hall"},
            {"label": "动作与道具", "ph": "holding a patient chart"},
            {"label": "空间与氛围", "ph": "morning light in the corridor"},
        ],
        "shots": [
            {"id": "full", "name": "中景叙事", "hint": "默认，人物和环境都进画"},
            {"id": "close", "name": "特写近景", "hint": "脸和手占满画面，背景折面简化"},
        ],
        "shot_suffix": {
            "close": {
                "en": "Tight medium close-up: the face and hands fill the frame, the paper turns on cheeks nose and fingers clearly readable, background folds simplified.",
                "zh": "特写近景：脸和手占满画面，脸颊、鼻侧和手指的纸面转折清楚可辨，背景折面简化。",
            },
        },
        "tones": [
            {"id": "art", "name": "折纸艺术", "hint": "全彩纸雕，冷白肤带血色"},
            {"id": "deep", "name": "折纸立体", "hint": "薄纸片建纵深，浅桃粉肤"},
        ],
        "tone_suffix": {
            "art": {
                "en": "Full-color paper sculpture mode: every object keeps its natural local color, shadows deepen along the local hue yet stay colored, main fold planes hold stable color; faces keep readable paper turns, natural cool-fair skin with restrained pink flush, face neck and hands consistent.",
                "zh": "全彩纸雕：物件按本色设色，暗部沿本色加深仍有颜色，主折面色彩稳定；脸部纸面转折可辨，自然冷白肤色带克制的血色，脸颈手一致。",
            },
            "deep": {
                "en": "Three-dimensional paper diorama mode: thin stiff paper holds sharp folded edges, visible faces meet in perspective, depth built by scale, overlap, spacing and supporting shadows; natural light peachy-pink skin, warm neutral with a soft pink life.",
                "zh": "立体纸景：薄而挺的纸片折后保持形状，可见面依透视相接，靠尺度、遮挡、间距和承托阴影建纵深；自然浅桃粉肤色，中性偏暖带柔和血色。",
            },
        },
        "genders": [],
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
    """统一成前端认识的 hair/hairpins/headphones 三个细节槽。

    老系列用 hair/hairpins/headphones 命名，新系列（旅行/微缩/水墨）用
    d1/d2/d3 存「地标/前景/氛围」这类细节，这里映射到同一组槽位，
    前端只改 label 不改取值逻辑。
    """
    return {
        "id": f.get("id", ""),
        "zh": f.get("zh", ""),
        "en": f.get("en", ""),
        "title": f.get("title") or (f.get("en", "") or "").upper(),
        "colors": [{"en": c.get("en", ""), "zh": c.get("zh", "")}
                   for c in (f.get("colors") or [])],
        "hair": f.get("hair") or f.get("d1", ""),
        "hairpins": f.get("hairpins") or f.get("d2", ""),
        "headphones": f.get("headphones") or f.get("d3", ""),
        "gender": f.get("gender", "girl"),
    }


def _palette(colors: list[str], zh: bool = False) -> str:
    """把 1–3 个主色说成一句人话，避免 [COLOR 3] 空占位留下的语法残渣。"""
    cols = [c for c in colors if c]
    if zh:
        return "＋".join(cols)
    if not cols:
        return ""
    if len(cols) == 1:
        return cols[0]
    if len(cols) == 2:
        return f"{cols[0]} and {cols[1]}"
    return ", ".join(cols[:-1]) + f" and {cols[-1]}"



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
            "wx_feature": s.get("wx_feature", ""),
            "wx_tags": s.get("wx_tags") or [],
            "ratio": RATIO,
            "size": SIZE,
            "max_colors": s.get("max_colors", MAX_COLORS),
            "fields": s.get("fields") or [],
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
        "fields": base.get("fields", []),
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
        # 老系列用 hair/hairpins/headphones，新系列把细节存成 d1/d2/d3
        hair = (req.get("hair") or "").strip() or preset.get("hair") or preset.get("d1", "")
        hairpins = ((req.get("hairpins") or "").strip() or preset.get("hairpins")
                    or preset.get("d2", ""))
        phones = ((req.get("headphones") or "").strip() or preset.get("headphones")
                  or preset.get("d3", ""))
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
    # 通用占位符：新系列用 [SUBJ]/[D1..D3]/[PALETTE]，一句一槽，不绑具体题材
    out = out.replace("[SUBJ]", food_en)
    out = out.replace("[D1]", hair or "one small detail")
    out = out.replace("[D2]", hairpins or "a secondary detail")
    out = out.replace("[D3]", phones or "soft ambient detail")
    out = out.replace("[PALETTE]", _palette(colors))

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
    # 长占位符先换：先换 [SUBJ] 会把 [SUBJ_ZH] 拆成 "Kyoto_ZH"
    zh = zh.replace("[SUBJ_ZH]", food_zh)
    zh = zh.replace("[D1_ZH]", (preset or {}).get("d1_zh") or (preset or {}).get("hair_zh") or hair)
    zh = zh.replace("[D2_ZH]", (preset or {}).get("d2_zh") or (preset or {}).get("hairpins_zh")
                    or hairpins)
    zh = zh.replace("[D3_ZH]", (preset or {}).get("d3_zh") or (preset or {}).get("headphones_zh")
                    or phones)
    zh = zh.replace("[PALETTE_ZH]", _palette(colors_zh if preset else colors, zh=True))
    if gender == "boy":
        zh = zh.replace("一个可爱少女", "一个可爱少年")

    # 构图/色调不再靠字符串对撞：每个选项自带一段后缀，加几个选项就生效几个
    for kind, pick in (("shot", shot), ("tone", tone)):
        suf = ((meta.get(f"{kind}_suffix") or {}).get(pick) or {})
        if suf.get("en"):
            out = out.rstrip() + " " + suf["en"]
        if suf.get("zh"):
            zh = zh.rstrip() + suf["zh"]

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
            "note": _tweak_note(req, meta)}


def _tweak_note(req: dict, meta: dict | None = None) -> str:
    """批量忽略手改字段这件事必须说出来。

    前端只把「跟预设不一样」的字段发过来，所以这里收到什么就说明用户改了什么；
    沉默地忽略，用户会以为改的发色生效了，实际 N 条全是各自预设。
    字段名跟着系列走：旅行海报没有「发色发型」，不能说成发色。
    """
    tweaked = [k for k in ("title", "colors", "hair", "hairpins", "headphones")
               if str(req.get(k) or "").strip()]
    if not tweaked:
        return ""
    fs = (meta or {}).get("fields") or []

    def lab(i: int, dflt: str) -> str:
        return (fs[i].get("label") or dflt) if len(fs) > i else dflt

    label = {"title": lab(1, "标题"), "colors": "配色",
             "hair": lab(3, "细节"), "hairpins": lab(4, "细节"),
             "headphones": lab(5, "细节")}
    return ("批量按每个主题自己的预设走，手改的"
            + " / ".join(label[k] for k in tweaked) + "只对单条生效")

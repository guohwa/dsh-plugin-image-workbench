"""Workbench backend: handraw-style catalogs + ChatGPT account pool as token source."""

from __future__ import annotations

import asyncio
import base64
import html
import io
import json
import hashlib
import os
import re
import secrets
import socket
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import zipfile
from datetime import datetime
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import access
import catalog
import composer
import hot_facts
import imaging
import pool as pool_mod
import pool_admin
import pool_service
import prompt_lib
import prompt_studio
import recipes as recipes_mod
import recommend as recommend_mod
from starlette.concurrency import run_in_threadpool
from drafts import Drafts
from history import History
from pool import (PoolManager, load_config, provider_cfg, test_connection,
                  out_dir, image_path, norm_base_url,
                  CONFIG_FILE as POOL_CONFIG_FILE)
# 升级白名单与内容指纹只有一份（upgrade_files），发版清单生成也读它
from upgrade_files import (TEXT_EXT, manifest_diff, sha_norm,
                           upgrade_rel as _upgrade_rel)

# 本地版：所有数据目录都在本文件所在目录，不再指向 VPS 的 /root/ai-pool-lab
LAB = Path(__file__).resolve().parent
REPO_IMAGES = LAB / "repo_images"
STATIC = LAB / "static"
OUT_DIR = LAB / "images"          # 默认保存目录；实际目录由 config 的 output_dir 决定
DEFAULT_APP_NAME = "Bluxe手绘工坊 · 生图工作台"   # 页头标题默认名，可被 config 的 app_name 覆盖
THUMB_DIR = LAB / "thumbs"
REFS_DIR = LAB / "refs"
# 出图完成后在后台生成压缩派生图，别堵住出图线程
VARIANT_EXEC = ThreadPoolExecutor(max_workers=2, thread_name_prefix="wb-variant")
AUTH_FILE = LAB / ".auth"
for _d in (REPO_IMAGES, OUT_DIR, THUMB_DIR, REFS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

CATALOG = catalog.build()


def _read_pkg_version(path: Path) -> str:
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("version") or "").strip()
    except Exception:
        return ""


def _ver_digits(v: str) -> tuple:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", str(v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def _plugin_pkg_dirs() -> list[Path]:
    """按包名全新安装时，真实插件包在 node_modules 里，运行时目录只有 server/。

    这里只读 package.json 的版本，不复用后面的 _pkg_dirs()：那个函数依赖运行期
    才定义的 PLUGIN_ROOT，而 VERSION 在模块导入时就要算出来。
    """
    cand: list[Path] = []
    env = (os.environ.get("DSH_IMAGE_PLUGIN_DIR") or "").strip()
    if env:
        cand.append(Path(env))
    home = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
    prof = home / "profiles"
    if prof.is_dir():
        for pat in ("*/node_modules/dsh-plugin-image-workbench",
                    "*/.dsh-market/*/node_modules/dsh-plugin-image-workbench",
                    "*/node_modules/.pnpm/dsh-plugin-image-workbench@*/node_modules/dsh-plugin-image-workbench"):
            try:
                cand.extend(sorted(prof.glob(pat)))
            except OSError:
                pass
    return cand


def _plugin_version(runtime_dir: Path | None = None, package_dirs: list | None = None) -> str:
    """当前版本号：运行时副本优先，缺文件时从真实插件包兜底。

    DSH 市场按包名安装时，host.js 只把包里的 server/ 拷进 ~/.dsh/image-workbench/，
    根目录没有 package.json，旧版读到的是 unknown，而 unknown 会让「检查更新」
    直接判成没有新版本，用户永远看不到升级入口。这里按版本大小挑最高的已安装包，
    避免多个 profile 残留时挑到旧的那份。
    """
    lab = Path(runtime_dir) if runtime_dir is not None else LAB
    best = ""

    def take(v: str) -> None:
        nonlocal best
        v = str(v or "").strip()
        if v and (not best or _ver_digits(v) > _ver_digits(best)):
            best = v

    for cand in (lab.parent / "package.json", lab / "package.json"):
        take(_read_pkg_version(cand))
    # 运行时残留旧版本时也要比包版本低，不能一读到旧值就 return；
    # 反过来运行时高版本（工作台内刚升级过、包被故意留旧）要保住高值。
    for d in (package_dirs if package_dirs is not None else _plugin_pkg_dirs()):
        take(_read_pkg_version(Path(d) / "package.json"))
    return best or "unknown"


VERSION = _plugin_version()
POOL = PoolManager()
# 本进程是否持有执行层（起 worker、接任务）。多开会话时只有一个能拿到，
# 其余的只提供页面，提交任务会明确报错而不是静默排队。
EXEC_LAYER_OWNER = False
# 是否已经尝试过抢锁：没跑过 lifespan 的场景（单测、脚本调用）不该被挡
EXEC_LAYER_TRIED = False
# 图片目录传函数：用户改「保存目录」后历史立刻按新目录找图，不用重启
HISTORY = History(LAB / "workbench" / "history.jsonl", out_dir, THUMB_DIR,
                  finder=image_path)
DRAFTS = Drafts(LAB / "workbench" / "drafts.json")
def _finish_with_replace(job: dict) -> None:
    """单张重做：新图成功后先删掉原任务里那一张旧记录，再写新记录。

    失败、没有图片、任务号对不上、id 格式不对，都保留旧图，避免把用户原来的图弄丢。
    """
    rid = str(job.get("replace_id") or "").strip()
    if (rid and re.fullmatch(r"[0-9a-z]{6,32}", rid)
            and job.get("status") == "done"
            and (job.get("result") or {}).get("image")):
        HISTORY.drop_record(rid, task_id=job.get("task_id"))
    HISTORY.record(job)
    # 图一落地就把 card/preview 两档备好，点开历史时零等待。
    # 派生图生成失败只影响预览速度，原图和历史记录不受影响。
    try:
        img = str((job.get("result") or {}).get("image") or "")
        jid = str(job.get("id") or "")
        src = image_path(img)
        if jid and img == f"{jid}.png" and src and src.is_file():
            VARIANT_EXEC.submit(imaging.ensure_all, THUMB_DIR, jid, src, job.get("ratio"))
    except Exception:
        pass


POOL.on_finish = _finish_with_replace
AUTH: tuple[str, str] | None = None
if AUTH_FILE.exists():
    u, _, p = AUTH_FILE.read_text(encoding="utf-8").strip().partition(":")
    if u and p:
        AUTH = (u, p)


# --------------------------------------------------------------- 单实例互斥
# 同一个状态目录只能有一个进程跑执行层。两个进程同时 _restore() 会把同一批
# 未完成任务各跑一遍，_persist() 又会互相覆盖，表现就是「日志里两个执行层交错、
# 任务重复出图、提交了没反应」。锁是进程级的，进程一死系统自动释放，不会留死锁。
_INSTANCE_LOCK_PORT = 38997     # 专用占位端口，不对任何请求提供服务
_INSTANCE_LOCK_SOCK = None


def _acquire_instance_lock() -> bool:
    """抢占执行层单实例锁；抢不到返回 False。

    用端口占位而不是文件锁：文件锁在 Windows 上受缓冲模式、追加打开、杀软/回收站
    策略影响，实测会出现两个进程同时「加锁成功」。端口 bind 是操作系统级独占，
    Windows 上不加 SO_REUSEADDR 就绝不会重复绑定，进程一死端口立刻释放。
    """
    global _INSTANCE_LOCK_SOCK
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", _INSTANCE_LOCK_PORT))
        s.listen(1)
    except OSError:
        try:
            s.close()
        except Exception:
            pass
        return False
    _INSTANCE_LOCK_SOCK = s
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_dir().mkdir(parents=True, exist_ok=True)
    # 号池由工作台自己拉起与守护，不依赖任何外部插件。
    # 它比后端晚几秒就绪，起来那一刻主动对一次账，页头/监控不会先显示「1 号」。
    loop = asyncio.get_running_loop()

    async def _sync_after_pool_start():
        # 全新机器首次启动时号池还没有任何用户 Key，工作台会 401。
        # 号池一起来就自动签发一把（幂等：已有可用 Key 时什么都不会新建）。
        try:
            await asyncio.sleep(1.0)
            k = await pool_admin.ensure_key()
            if k.get("ok") and k.get("created"):
                pool_mod.log("号池首次启动已自动签发用户 Key，工作台可直接出图")
        except Exception as e:
            pool_mod.log("自动签发号池用户 Key 失败：" + str(e)[:110])
        await POOL.refresh_env_ids()
        await POOL.refresh_accounts(force=True)

    def _on_pool_started():
        try:
            asyncio.run_coroutine_threadsafe(_sync_after_pool_start(), loop)
        except Exception:
            pass

    pool_service.ON_STARTED = _on_pool_started

    async def _patch_running_pool():
        """号池可能在上次会话里就活着（插件升级后很常见），此时 watchdog 不会碰它，
        源码补丁也就永远落不了地。这里主动走一次 start()：它会补打补丁，
        并在补丁刚应用时重启号池，让新代码真正加载。"""
        try:
            await asyncio.sleep(3)          # 先让 watchdog 的首次巡检跑完
            v = pool_service.view()
            if not v.get("manageable") or not pool_service.probe(v["port"], 0.5):
                return                      # 没在跑就交给 watchdog，那条路径同样会打补丁
            r = await run_in_threadpool(pool_service.start)
            pool_mod.log("号池启动自检：" + str(r.get("message") or ""))
        except Exception as e:
            pool_mod.log("号池启动自检异常：" + str(e)[:110])

    pool_service.start_watchdog()
    asyncio.create_task(_patch_running_pool())
    # 启动时把公众号网关/Token 从本机备份回填一次（只在缺失时写）
    try:
        _wx_cfg()
    except Exception:
        pass
    # 抢不到锁说明另一个实例已经在跑执行层：这里只提供页面，不再起 worker，
    # 否则两个执行层会把同一批任务各跑一遍、进度文件互相覆盖。
    global EXEC_LAYER_OWNER, EXEC_LAYER_TRIED
    EXEC_LAYER_OWNER = _acquire_instance_lock()
    EXEC_LAYER_TRIED = True
    if EXEC_LAYER_OWNER:
        await POOL.start()
    else:
        pool_mod.log("检测到另一个实例已在运行，本进程不启动执行层（避免任务重复执行、进度互相覆盖）")
    yield
    if EXEC_LAYER_OWNER:
        await POOL.stop()


app = FastAPI(title="Handraw Workbench", lifespan=lifespan)


@app.get("/img/{full_path:path}")
async def img_with_fallback(full_path: str):
    """风格/版式预览图路由（带兜底占位）。

    repo_images/ 里的样例图不进 git（避免仓库膨胀），新安装时目录为空会全部 404、
    画廊破图。这里做兜底：文件存在原样返回；不存在则现场生成一张 SVG 占位图
    （渐变 + 风格编号），保证任何安装都显示整齐、可用，且不引入任何二进制资源。
    真要放高清样例图时，直接丢进 repo_images/ 即自动生效，无需改代码。
    """
    target = (REPO_IMAGES / full_path).resolve()
    root = str(REPO_IMAGES.resolve())
    # 目录穿越防护：只允许访问 repo_images 之内
    if str(target).startswith(root + os.sep) and target.is_file():
        # .webp 在部分系统（如 Windows）的 MIME 注册表里缺失，会被猜成
        # application/octet-stream；显式声明，保证浏览器 <img> 正确识别。
        mt = "image/webp" if target.suffix.lower() == ".webp" else None
        return FileResponse(str(target), media_type=mt,
                            headers={"Cache-Control": "public, max-age=604800"})
    # 文件缺失 → 生成 SVG 占位图
    label = Path(full_path).stem
    h = hashlib.md5(full_path.encode("utf-8")).hexdigest()
    c1, c2 = h[:6], h[6:12]
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="160" viewBox="0 0 240 160">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0" stop-color="#{c1}"/><stop offset="1" stop-color="#{c2}"/>'
        "</linearGradient></defs>"
        f'<rect width="240" height="160" fill="url(#g)"/>'
        f'<text x="120" y="88" font-family="-apple-system,Segoe UI,sans-serif" font-size="22" '
        f'fill="#ffffff" text-anchor="middle" opacity="0.95">{label}</text>'
        "</svg>"
    )
    # 占位图必须 no-store：它只是「文件还没下载」的瞬态提示，绝不能进浏览器缓存。
    # 否则真图补上后，浏览器仍按旧 URL 命中缓存里的渐变占位，画廊就一直显示渐变。
    return Response(content=svg.encode("utf-8"), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


app.mount("/refs", StaticFiles(directory=str(REFS_DIR)), name="refs")


@app.get("/files/{name}")
async def files(name: str):
    """原图路由：按当前「保存目录」实时取文件。

    以前是 StaticFiles 固定挂到 images/，用户一改保存目录，改完得重启才生效，
    而且老图留在原目录就 404。现在每次请求现查，当前目录优先、默认目录兜底。
    """
    p = image_path(name)
    if not p:
        raise HTTPException(404, "image not found")
    return FileResponse(p, headers={"Cache-Control": "public, max-age=604800"})

PUBLIC_ACCESS_PATHS = {
    "/access", "/api/access/request", "/api/access/verify", "/api/access/master",
}


def _client_ip(request: Request) -> str:
    cf = request.headers.get("cf-connecting-ip", "").strip()
    if cf:
        return cf[:64]
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()[:64]
    return request.client.host if request.client else "unknown"


def _set_session_cookie(resp: Response, token: str) -> None:
    resp.set_cookie("wb_sid", token, httponly=True, samesite="lax", secure=True,
                    max_age=access.SESSION_TTL, path="/")


class AccessRequest(BaseModel):
    email: str = ""
    user: str = ""          # 兼容浏览器缓存的旧页面


class AccessVerify(BaseModel):
    email: str = ""
    user: str = ""          # 兼容浏览器缓存的旧页面
    code: str = ""


class MasterRequest(BaseModel):
    password: str = ""


@app.middleware("http")
async def access_guard(request: Request, call_next):
    """旧的 ?k= 免密链接与 HTTP Basic 全部作废，只认服务端签发的随机 session token。

    页面路径 302 到申请页；/api/* 返回 401 JSON，避免前端 fetch 拿到一坨 HTML。
    /files /img /refs 三个图片挂载同样受保护，不对外裸奔。
    """
    path = request.url.path.rstrip("/") or "/"
    if not AUTH or path == "/health" or path in PUBLIC_ACCESS_PATHS:
        return await call_next(request)
    if access.check_session(request.cookies.get("wb_sid", "")):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "auth required", "redirect": "/access"}, status_code=401)
    return RedirectResponse("/access", status_code=302)


class GenRequest(BaseModel):
    mode: str = Field(default="image")
    topic: str = Field(min_length=1, max_length=2000)
    title: str | None = None
    body: str | None = None
    # 整篇正文（左侧「正文」框），只为历史「载入」还原，不参与拼提示词
    doc_body: str | None = Field(default=None, max_length=20000)
    # 这一批里的提交序号，0 起；并行出图完成顺序会乱，靠它还原清单顺序
    seq: int | None = None
    style_id: str | None = None
    layout_id: str | None = None
    color_id: str | None = None
    ratio: str = "3:4"
    note: str | None = None
    # 整组主题（左侧「标题」），落进历史方便回看
    group: str | None = None
    # 一次批量出图共用一个 task_id，历史按它分组
    task_id: str | None = None
    # 前端拼装器生成好的完整提示词；给了就直接用，不再走 build_image_prompt
    prompt: str | None = Field(default=None, max_length=8000)
    # 参考图（/api/ref 上传拿到的 id），给了就随提示词一起传给 ChatGPT
    ref_id: str | None = Field(default=None, max_length=32)
    # 参考图用法：style=只借画风/光影（默认，严禁 1:1 复刻）| full=尽量一比一还原参考图
    ref_mode: str = "style"
    # 出图模式与拍摄类型，只用于历史回看/载入还原，不参与拼提示词（提示词前端已拼好）
    # 模式取值：pure-image 纯图 | graphic-text 图文 | photo 摄影
    image_mode: str | None = Field(default=None, max_length=16)
    shoot_type: str | None = Field(default=None, max_length=40)
    # 单张重做：新图成功后删掉这条旧记录，实现同一任务内原位替换
    replace_id: str | None = Field(default=None, max_length=32)
    # 「AI 生成文章」时正文要拆成多少条贴图条目（数字框控制，默认 7）；不传则按选题识别或走单篇
    num_items: int | None = Field(default=None, ge=1, le=20)
    # 从「AI 热点选题」点「用作选题」带来的事件 id：有它就取事件综述当唯一事实来源，
    # 不让模型只凭一句标题脑补日期、名单和数字。前端只在选题文字没被改动时才传。
    story_id: str | None = Field(default=None, max_length=64)
    # 「每日热榜」条目点「用作选题」带来的资料 id + 原始链接。热榜没有 AIHOT 那种综述，
    # 由 /api/hot/facts 抓原文或检索新闻，写稿时按 id 取回事实块，避免模型只凭标题脑补。
    hot_id: str | None = Field(default=None, max_length=32)
    hot_title: str | None = Field(default=None, max_length=200)
    # 今日头条的榜单链接带一串埋点参数，实测能到 850 字，别按普通链接长度限制
    hot_url: str | None = Field(default=None, max_length=2000)
    hot_platform: str | None = Field(default=None, max_length=40)
    # 「做成漫画」的连续设定：全组每格原样带同一份角色外貌锚点与场景锚点，
    # 否则逐张出图时人物脸型、衣服、标志物会一格一变，读起来不像同一个故事。
    comic_bible: str | None = Field(default=None, max_length=3000)
    # 本格与上一格的衔接（"上一格停在…这一格接…"），只作用于当前这一格
    comic_link: str | None = Field(default=None, max_length=300)
    # 小说推文漫画：出图后用 Pillow 把旁白叠到画面顶部，引号里的对话标红。
    # 文字不交给生图模型画，避免中文字形和位置不可控。
    novel_overlay: bool = False
    overlay_text: str | None = Field(default=None, max_length=1200)
    # 中文骨架：提示词页出图时顺带存进历史，供公众号草稿在每张图下写一句说明。
    # 只用于展示，不参与出图提示词；其他入口不传就是空串。
    prompt_zh: str | None = Field(default=None, max_length=4000)
    # 来源标记：历史页推送时只给「提示词页」出的图配开场白和完整提示词，
    # 单图 / 多图 / 文案的图一律走原来的正文逻辑，不受影响。
    source: str | None = Field(default=None, max_length=24)


class ZipRequest(BaseModel):
    # 当前批次的 job id（展示顺序），服务端按这个顺序命名 01 02 03…
    ids: list[str] = Field(default_factory=list, max_length=100)


class RefRequest(BaseModel):
    # 前端已经压到 1400px 内，这里只做落盘；dataURL 或裸 base64 都收
    data: str = Field(max_length=24_000_000)
    name: str | None = Field(default=None, max_length=120)


class ComposeItem(BaseModel):
    title: str = ""
    body: str = ""
    scene: str = ""
    # 小说拆分给出的「画面表演要点」；老链路不带这个字段，行为完全不变
    visual: str = ""


class ComposeRequest(BaseModel):
    style_id: str | None = None
    layout_id: str | None = None
    color_id: str | None = None
    ratio: str = "3:4"
    mood: str | None = None
    fusion: bool = False
    whitespace: str = "normal"
    note: str | None = None
    topic: str | None = None
    ref: bool = False
    # 参考图用法：style=只借画风（默认）| full=完整复刻
    ref_mode: str = "style"
    # 出图模式：pure-image（纯图，不出字）| graphic-text（默认，图文）| photo（摄影）；摄影可带拍摄类型
    image_mode: str | None = None
    shoot_type: str | None = None
    # 手改过的出图指令：给了就用它，不再自动拼；allow_blank：允许空标题/正文纯指令出图
    instruction: str | None = None
    allow_blank: bool = False
    items: list[ComposeItem] = Field(default_factory=list)


class RandomComboRequest(BaseModel):
    # 单图「随机一套」：不读用户内容，随机挑一个主题方向再成套配三张卡。
    # mode 跟单图当前模式走；纯图模式不套图型（图型是排版，纯图用不上）。
    mode: str = "graphic-text"
    # 上一套的 id：换一套时压下去，避免连点两次抽到同一组
    avoid_layout: str = ""
    avoid_style: str = ""
    avoid_color: str = ""
    # 上一个主题 key：换套时尽量换一个主题，这才是「随机一整套」的惊喜来源
    avoid_theme: str = ""


class RecommendRequest(BaseModel):
    # 内容可以是一句话（单图），也可以是选题 / 标题 / 正文 / 分镜拼起来的长文本（多图）
    text: str = ""
    mode: str = "graphic-text"
    # 同 seed 结果固定；前端每次「换一组」换一个 seed，并把上一组放进 avoid
    seed: int | None = None
    avoid_layout: list[str] = Field(default_factory=list)
    avoid_style: list[str] = Field(default_factory=list)
    avoid_color: list[str] = Field(default_factory=list)


class RecipeImportBody(BaseModel):
    # 导入外部内容包：以后加配方只换这个文件，不用发版
    version: int | None = None
    scenes: list[dict] = Field(default_factory=list)


class ComicStoryboardRequest(BaseModel):
    topic: str = ""
    story_id: str | None = None
    # 没有 storyId 的频道（精选 / 全部动态 / 日报明细）把条目的摘要直接带过来
    digest: str | None = None
    n: int | None = Field(default=None, ge=3, le=20)


def _find(items: list[dict], item_id: str | None) -> dict | None:
    if not item_id:
        return None
    return next((x for x in items if x["id"] == item_id), None)


def _comic_block(req: "GenRequest") -> str:
    """连续漫画的锚点块：全组固定设定 + 本格承接，原样拼到每张图的提示词最前。

    用户手改提示词也照加，因为这是「同一组图」的硬约束，不是可改的文案。
    """
    bible = "\n".join(
        re.sub(r"[ \t]+", " ", x).strip()
        for x in str(req.comic_bible or "").splitlines() if x.strip())
    link = re.sub(r"\s+", " ", str(req.comic_link or "")).strip()
    parts = []
    if bible:
        parts.append("【这组连续漫画的固定设定，每格都必须照此保持一致，不要重新设计人物】\n" + bible)
    if link:
        parts.append("【与上一格的衔接，画面要接得上】\n" + link)
    return ("\n".join(parts) + "\n") if parts else ""


def _novel_no_text(prompt: str) -> str:
    """叠字模式下把提示词里的「气泡文字」剥掉，并明令画面里不要出现文字。"""
    p = re.sub(r"\s*气泡文字：[^\n]{1,120}", "", str(prompt or ""))
    return (p.strip() + "\n"
            "画面里不要出现任何文字、字幕、标语或对白气泡，顶部留出干净的画面；"
            "旁白会在出图后另行叠加。").strip()


def build_image_prompt(req: GenRequest) -> str:
    # 参考图约束是「内部指令」：只喂给模型，不进用户可编辑的提示词正文。
    # compose 返回的 prompt 已是干净版，这里在真正出图时才把约束拼到文本最前面。
    ref_instr = ""
    if req.ref_id:
        # style=只借画风（默认，严禁 1:1 复刻）；full=尽量一比一还原参考图
        ref_instr = composer.REF_FUSION if (req.ref_mode or "style") != "full" else composer.REF_FUSION_FULL
    comic = _comic_block(req)
    if req.prompt and req.prompt.strip():
        # 已有文案（来自「生成提示词」或手改）：把参考约束和连续设定拼在最前，绝不丢掉
        body = req.prompt.strip()
        if req.novel_overlay:
            body = _novel_no_text(body)
        return ref_instr + comic + body
    style = _find(CATALOG["styles"], req.style_id)
    layout = _find(CATALOG["layouts"], req.layout_id)
    color = _find(CATALOG["colors"], req.color_id)
    mode = req.image_mode or "graphic-text"
    # 没选主题色时，白底线稿 + 纯色留白卡补纸白（和 composer.compose 同一条规则）
    if not color:
        color = composer.default_color(style, layout, CATALOG["colors"], mode)
    parts: list[str] = []
    if ref_instr:
        parts.append(ref_instr)
    if mode == "pure-image":
        # 纯图：只交代画风和画面，不套图型版式，也不让模型画字
        if style:
            parts.append(composer.style_line(style))
        if color:
            parts.append(color["prompt"])
        parts.append(f"主题：{req.topic.strip()}")
    elif mode == "photo":
        # 摄影：不套图型版式（图型写的是标题与标签的位置，会逼模型出字）
        if style:
            parts.append(composer.style_line(style))
        if color:
            parts.append(color["prompt"])
        parts.append(composer.PHOTO_LEAD)
        if (req.shoot_type or "").strip():
            parts.append(f"拍摄类型：{req.shoot_type.strip()}。")
        parts.append(composer.PHOTO_KEYWORDS)
        parts.append(f"主题：{req.topic.strip()}")
    else:
        # 图文：字段顺序与官方技能包一致（风格名称 / 参考作者 / 主题色 / 画幅 / 排版 / 核心特征）
        parts += composer.graphic_head(style, color, req.ratio, layout, None)
        parts.append(f"主题：{req.topic.strip().rstrip('。')}。")
    # 2.35:1 是微信公众号首图（900×383），不是小红书图文的口径，单独说清楚
    if (req.ratio or "").strip() == "2.35:1":
        parts.append(composer.WIDE_CROP_HINT)
    if req.note:
        parts.append(f"补充要求：{req.note.strip()}")
    if mode == "pure-image":
        parts.append(composer.PURE_NO_TEXT)
    elif mode == "photo":
        parts.append(composer.NO_CUP_RULE)
    else:
        parts.append(composer.GRAPHIC_SUFFIX)
    if req.novel_overlay:
        parts.append("画面里不要出现任何文字、字幕、标语或对白气泡，顶部留出干净的画面；"
                     "旁白会在出图后另行叠加。")
    parts.append("请立即生成图片，不要反问，不要输出任何解释文字。")
    return comic + "\n".join(parts)


_LIST_INTENT_RE = re.compile(
    r"(?:\d+\s*(?:条|张|个|则)\s*(?:适合)?(?:生成)?(?:贴图|分镜|卡片|清单|文案))"
    r"|(?:贴图|分镜|卡片|清单|文案)[^\n]{0,12}\d+\s*条"
    r"|01\s*[｜|]"
)


def _story_fact_block(story: dict | None) -> str:
    """热点事件的资料块：先划清事实边界，再让模型按格式写。

    不要求「全文照抄资料」——综述常常只有四五百字，硬锁死会让 7 条文案变成复读；
    只锁住会翻车的部分：时间、人名、公司名、产品名、数字、名单。

    story 有三个来源，措辞跟着变：AIHOT 事件综述（默认）、热榜条目抓到的原文
    （kind=article）、热榜条目检索到的新闻摘要（kind=search）。三级都没抓到时
    走 degraded，直接把「只写框架、不许编数字」写进提示词。
    """
    if not story:
        return ""
    digest = str(story.get("digest") or "").strip()[:3000]
    if not digest:
        if story.get("degraded"):
            return ("这条选题没有检索到可用的公开资料。\n"
                    "事实红线：不写具体日期、金额、数字、名单和人名，不写直接引语，"
                    "也不把推测写成事实；只写能由标题直接推出的框架、观点和做法。"
                    "需要举例时用「有公司」「有报道提到」这种不指名的写法。\n\n")
        return ""
    kind = str(story.get("kind") or "")
    if kind == "article":
        head = "下面是这条热点的原文正文，是本次写作唯一的事实来源。"
    elif kind == "search":
        head = ("下面是这条热点的公开新闻报道摘要，来自多个站点，是本次写作唯一的事实来源。"
                "几家说法不一致时用最早报道的口径，不要挑其中最大的数字。")
    else:
        head = "下面是这条热点事件的资料，来自第三方热点聚合站，是本次写作唯一的事实来源。"
    parts = [head]
    title = str(story.get("title") or "").strip()[:200]
    if title:
        parts.append("事件：" + title)
    parts.append("综述：" + digest)
    latest = str(story.get("latest") or "").strip()[:600]
    if latest and latest not in digest:
        parts.append("最新进展：" + latest)
    meta = []
    if story.get("sourceCount"):
        meta.append(f"{story['sourceCount']} 个信源")
    for key, label in (("firstReportAt", "首次报道"), ("latestAt", "最近更新")):
        val = str(story.get(key) or "").strip()[:19]
        if val:
            meta.append(label + " " + val.replace("T", " "))
    if meta:
        parts.append("资料元信息：" + "，".join(meta))
    srcs = story.get("sources") or []
    if srcs:
        parts.append("资料来源：")
        for s in srcs[:5]:
            if not isinstance(s, dict):
                continue
            when = " · ".join(x for x in (str(s.get("site") or "").strip(),
                                          str(s.get("date") or "").strip()) if x)
            line = f"{s.get('n') or ''}. {str(s.get('title') or '').strip()[:80]}"
            if when:
                line += f"（{when}）"
            parts.append(line.strip())
    parts.append(
        "事实红线：时间、人名、公司名、产品名、数字和名单只能取自上面的资料；"
        "资料里没写的不要补，也不要把「据报道」「据称」改写成确定事实。"
        "观点、场景、口语化表达和情绪可以自由发挥，但不能编造新的事件细节。")
    return "\n".join(parts) + "\n\n"


def build_text_prompt(req: GenRequest, story: dict | None = None) -> str:
    """普通选题走小红书笔记模板；选题明确要「N 条贴图/分镜文案」、给了 01｜ 示例、
    或前端「条数」框填了数字时，改走编号清单模板，避免 AI 输出
    「开场导语 + 编号条目 + 结尾标签」的混合格式（那种格式前端拆分只能识别成 1 条）。
    编号清单模板末尾带 3-5 个 #话题标签，方便直接贴图与回看。

    story 由 /api/preview、/api/generate 从 AIHOT 事件综述取来；为空时提示词逐字不变。
    """
    topic = req.topic.strip()
    head = _story_fact_block(story)
    # 条数框优先；其次从选题里识别「N 条」意图；都没有就走单篇笔记模板
    n = None
    if req.num_items and req.num_items >= 1:
        n = min(max(req.num_items, 1), 20)
    elif _LIST_INTENT_RE.search(topic):
        m = re.search(r"(\d+)\s*条", topic)
        n = min(max(int(m.group(1)) if m else 8, 2), 20)
    if n:
        return head + (
            f"你是贴图分镜文案写手。围绕选题「{topic}」，直接输出成品，不要任何解释。\n"
            f"第一行：整组标题（20字以内，带情绪钩子，可用一个emoji）。\n"
            "第二行：空一行后，先写一段 2-4 句的概述段落，用自然流畅的简体中文把这件事的来龙去脉"
            "和为什么值得聊一句话点透，作为整组内容的总起；不要加「概述」「导语」之类的标题标记，"
            "直接写正文段落，也不要写成客套话。\n"
            f"概述之后空一行，严格输出 {n} 条贴图文案，编号从 01 连续到 {n:02d}。\n"
            "每一条占两行：第一行是两位编号、一个竖线、再加小标题（小标题 8 字以内），"
            "第二行紧挨着写这一条的正文（60到100字，口语化，写具体场景和细节，不要空话），"
            "编号行和正文之间不要有空行。\n"
            f"条与条之间用一个空行隔开，全文一共 {n} 个编号行。\n"
            "硬性要求：编号条目里不要出现 markdown 标记（不要 ** 加粗、不要以 # 开头的标题行），"
            "不要写「以下是」「最后想告诉你」这类客套话；正文里不要出现新的编号行，"
            "也不要把上面这些格式说明当成内容输出。\n"
            "最后单独一行：3-5 个 #话题标签（每个标签 2-6 字，覆盖选题核心词与人群/场景，"
            "格式如「#AI看病 #健康科普 #避坑」），标签之间用空格隔开，这一行不要再写别的字。\n"
            "全程使用流畅的简体中文写作，不要输出英文碎片、URL、链接、乱码或无意义的字母数字"
            "组合（例如 turn/5u8495ea07e7 这类字符串），也不要输出代码块或任何非正文内容。"
        )
    return head + (
        f"你是小红书爆款笔记写手。围绕选题「{topic}」，直接输出成品，不要任何解释：\n"
        "第一行：标题（20字以内，带情绪钩子，可用一个emoji）\n"
        "空行后：正文 300-500 字，口语化、分段、适量emoji，有具体细节不要空话\n"
        "空行后：5 个 #话题标签\n"
        "不要写“以下是”“希望对你有帮助”这类客套话。\n"
        "全程使用流畅的简体中文写作，不要输出英文碎片、URL、链接、乱码或无意义的字母数字组合。"
    )


def build_polish_prompt(req: GenRequest) -> str:
    """Polish the user's edited title/body in place (no new facts)."""
    title = (req.title or "").strip()
    body = (req.body or "").strip()[:4000]
    return (
        "你是小红书文案编辑。请润色下面这篇笔记：保持原意和事实，不换主题，"
        "提升口语感、细节密度和情绪钩子，删掉空话。直接输出成品，不要任何解释：\n"
        "第一行：润色后的标题（20字以内，可用一个emoji）\n"
        "空行后：润色后的正文（保留分段，300-500字，适量emoji）\n"
        "空行后：5 个 #话题标签\n"
        f"原标题：{title or '（无）'}\n"
        f"原正文：\n{body or '（空，请围绕标题补写一篇完整笔记）'}"
    )


# 进程启动标识：升级等待时用它确认「进程真的换过了」，不能只看版本号——
# package.json 在升级写盘时就变成新版本了，旧进程没退之前版本号已经是新的，
# 前端若只等版本号会提前刷新，看到旧代码还以为升级成功。
BOOT_ID = str(int(time.time() * 1000)) + "-" + secrets.token_hex(4)


@app.get("/health")
async def health():
    return {"ok": True, "version": VERSION, "boot": BOOT_ID}


def _ver_key(v: str) -> tuple:
    """把 x.y.z 解析成可比较的键。

    数字段按整数比（所以 1.1.9 < 1.1.10，字符串比会错）；缺的段补 0，
    1.1 与 1.1.0 视为同版本；带 -beta / -rc 后缀的排在同号正式版之前。
    """
    core = (v or "").strip().split("+")[0]
    head, sep, _pre = core.partition("-")
    parts = []
    for seg in head.split("."):
        m = re.match(r"\d+", seg)
        parts.append(int(m.group()) if m else 0)
    while len(parts) < 3:
        parts.append(0)
    return (tuple(parts), 0 if sep else 1)


_UPGRADE_CACHE: dict = {"at": 0.0, "data": None, "ttl": 0.0}
# 缓存时长分三档：确实有新版本才敢锁久（10 分钟），
# 没查到新版本只锁 90 秒——镜像同步慢的时候，锁 10 分钟会让用户晚十分钟才看见提示；
# 查询失败锁 60 秒，网络恢复能尽快重试。
_UPGRADE_TTL_NEW = 600
_UPGRADE_TTL_SAME = 90
_UPGRADE_TTL_FAIL = 60
_REGISTRIES = (
    "https://registry.npmmirror.com/dsh-plugin-image-workbench/latest",
    "https://registry.npmjs.org/dsh-plugin-image-workbench/latest",
)
# 更新说明随包一起发（server/changelog.json）。旧版本自己的这份文件里没有新版本的条目，
# 所以只能去 CDN 上读新包里的那份；npmmirror 的 files 接口要白名单，用不了。
_CHANGELOG_BASES = (
    "https://cdn.jsdelivr.net/npm/dsh-plugin-image-workbench@{}/server/changelog.json",
    "https://unpkg.com/dsh-plugin-image-workbench@{}/server/changelog.json",
)
_NOTES_MAX_VERSIONS = 3      # 落后很多版本时只列最近三个，别把面板撑爆
_NOTES_MAX_ITEMS = 8


async def _fetch_changelog(ver: str) -> list:
    """取指定版本随包发布的更新说明，两个 CDN 依次兜底，都失败返回空。"""
    import httpx

    async with httpx.AsyncClient(trust_env=False, timeout=6, follow_redirects=True) as c:
        for tpl in _CHANGELOG_BASES:
            try:
                r = await c.get(tpl.format(ver))
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, list):
                        return data
            except Exception:
                continue
    return []


def _notes_between(current: str, latest: str, log: list) -> list:
    """从完整 changelog 里挑出「当前版本之后」的条目，最新排前面。"""
    rows = []
    for it in log:
        if not isinstance(it, dict):
            continue
        v = str(it.get("version") or "").strip()
        if not v:
            continue
        # 只要 current < v <= latest：跨版本升级时一次把漏掉的说明都补上
        if _ver_key(v) > _ver_key(current) and _ver_key(v) <= _ver_key(latest):
            items = [str(t) for t in (it.get("items") or []) if str(t).strip()]
            rows.append({"version": v, "date": str(it.get("date") or ""),
                         "items": items[:_NOTES_MAX_ITEMS]})
    rows.sort(key=lambda x: _ver_key(x["version"]), reverse=True)
    return rows[:_NOTES_MAX_VERSIONS]


_RECENT_MAX_VERSIONS = 6      # 「已是最新」时用最近几个版本填满面板，别让下半截空着；画不下时前端自己往下减
_RECENT_MAX_ITEMS = 3


def _recent_log(upto: str, limit: int = _RECENT_MAX_VERSIONS) -> list:
    """读本机这份 changelog.json，取不高于当前版本的最近几条。

    「已是最新版本」的时候面板不能空着：把已经装上的这几个版本改了什么列出来，
    比空白区块有用。只读本地文件，不联网，读不到就返回空列表（前端会退回收起）。
    """
    try:
        log = json.loads((LAB / "changelog.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(log, list):
        return []
    rows = []
    for it in log:
        if not isinstance(it, dict):
            continue
        v = str(it.get("version") or "").strip()
        if not v:
            continue
        # 只列已经装上的版本：比当前版本新的一律不显示，免得把「还没升级」的内容当成已有功能
        if upto and upto != "unknown" and _ver_key(v) > _ver_key(upto):
            continue
        items = [str(t) for t in (it.get("items") or []) if str(t).strip()]
        if not items:
            continue
        rows.append({"version": v, "date": str(it.get("date") or ""),
                     "items": items[:_RECENT_MAX_ITEMS]})
    rows.sort(key=lambda x: _ver_key(x["version"]), reverse=True)
    return rows[:limit]


async def _latest_version() -> str:
    """问所有源，取最高的版本号。

    镜像同步比官方源慢几分钟，只看镜像会在发版后漏报；而「镜像有响应」不等于
    「镜像已同步」，所以要两边都问再比大小，不能谁先答就用谁。
    """
    import httpx

    async def one(c, url: str) -> str:
        try:
            r = await c.get(url)
            if r.status_code == 200:
                return str(r.json().get("version") or "").strip()
        except Exception:
            pass
        return ""

    async with httpx.AsyncClient(trust_env=False, timeout=6, follow_redirects=True) as c:
        got = await asyncio.gather(*[one(c, u) for u in _REGISTRIES])
    best = ""
    for v in got:
        if v and (not best or _ver_key(v) > _ver_key(best)):
            best = v
    return best


@app.get("/api/upgrade")
async def api_upgrade():
    """对比 npm 上的最新版本，供左下角出「有新版本」提示。

    直连 registry（不吃代理环境变量，避免被带偏），结果按是否有新版本分档缓存；
    网络不通就当没有新版本，绝不因为查版本失败打扰使用。
    """
    now = time.time()
    cached = _UPGRADE_CACHE["data"]
    if cached is not None and now - _UPGRADE_CACHE["at"] < _UPGRADE_CACHE["ttl"]:
        return JSONResponse(cached)
    if VERSION == "unknown":
        # 独立运行读不到 package.json：没有可比基准，不做升级判定，免得永远提示有新版本
        data, ttl = {"current": VERSION, "latest": "", "has_new": False,
                     "notes": [], "recent": _recent_log(VERSION)}, _UPGRADE_TTL_SAME
    else:
        lat = await _latest_version()
        has_new = bool(lat) and _ver_key(lat) > _ver_key(VERSION)
        data = {"current": VERSION, "latest": lat, "has_new": has_new, "notes": [],
                "delta": None, "recent": _recent_log(VERSION)}
        if has_new:
            # 只说清了「有新版本」还不够，得让人知道新在哪：随包发的 changelog 里捞
            data["notes"] = _notes_between(VERSION, lat, await _fetch_changelog(lat))
            # 顺手算一下增量规模，面板一打开就能说「只换几个文件」，不用等点了升级才知道
            plan = await _delta_plan(lat)
            if plan:
                data["delta"] = {"ok": _delta_worth(plan), "changed": len(plan["changes"]),
                                 "total": plan["total"], "bytes": plan["bytes"]}
        ttl = _UPGRADE_TTL_NEW if has_new else (_UPGRADE_TTL_SAME if lat else _UPGRADE_TTL_FAIL)
    _UPGRADE_CACHE.update({"at": now, "data": data, "ttl": ttl})
    return JSONResponse(data)


# ---------- 升级：先增量，失败回退整包 ----------
#
# 运行目录就是源码目录（DSH 用目录联接指过来），草稿、历史、图片、配置、虚拟环境
# 都躺在同一个目录里。所以「升级」= 只替换代码文件，白名单见 upgrade_files。
#
# 增量靠包里那份 server/update-manifest.json（发版时由 scripts/make_manifest.py 生成）：
# 里面是每个可升级文件的 sha1，跟本地一比就知道哪几个真变了，只从 CDN 取那几个文件。
# 一轮改动通常就一两个文件、几十 KB，不用再拉整包、也不用重装。

PLUGIN_ROOT = LAB.parent
_MAX_TARBALL = 120 * 1024 * 1024
_TARBALL_BASES = (
    "https://registry.npmmirror.com/dsh-plugin-image-workbench/-/dsh-plugin-image-workbench-{}.tgz",
    "https://registry.npmjs.org/dsh-plugin-image-workbench/-/dsh-plugin-image-workbench-{}.tgz",
)
# 升级包里缺了这些就不许写盘：镜像 CDN 偶发返回残缺包（2026-11-29 实际踩到 25/37 文件），
# 少了 host.js/client.js，重启后旧宿主把代码盖回去，用户要反复重试才升得上去。
# 这些是「缺一不可」的外壳和入口；少 scripts/ 不至于让插件起不来，但一起校验上更保险。
_UPGRADE_REQUIRED = (
    "host.js", "client.js", "package.json",
    "server/app.py", "server/static/index.html", "server/changelog.json",
    "server/update-manifest.json", "scripts/release-check.py",
)
_MANIFEST_BASES = (
    "https://cdn.jsdelivr.net/npm/dsh-plugin-image-workbench@{}/server/update-manifest.json",
    "https://unpkg.com/dsh-plugin-image-workbench@{}/server/update-manifest.json",
)
# 单文件也走 CDN：jsdelivr 能裸取包内任意文件，比整包小两三个数量级
_FILE_BASES = (
    "https://cdn.jsdelivr.net/npm/dsh-plugin-image-workbench@{}/{}",
    "https://unpkg.com/dsh-plugin-image-workbench@{}/{}",
)
_DELTA_WORKERS = 6          # 并发下载数：文件小、数量多，6 个够快也不至于被 CDN 限流
# 变化太大就别走增量了：几十个文件裸下载可能比一个压缩包还慢，整包反而干脆。
# 参照系：可升级代码一共约 1.6MB，而整包 15MB（大头是号池内核 vendor，永远不增量），
# 所以只有「清单异常/文件数爆掉」才会真的退回整包。
_DELTA_MAX_BYTES = 1800 * 1024
_DELTA_MAX_FILES = 40


async def _fetch_manifest(ver: str) -> dict:
    """取指定版本随包发布的文件清单，两个 CDN 依次兜底，拿不到返回空。"""
    import httpx

    async with httpx.AsyncClient(trust_env=False, timeout=8, follow_redirects=True) as c:
        for tpl in _MANIFEST_BASES:
            try:
                r = await c.get(tpl.format(ver))
                if r.status_code != 200:
                    continue
                data = r.json()
                # 版本号必须对得上：CDN 缓存串版本时宁可退回整包，也别拿旧清单去比
                if (isinstance(data, dict) and isinstance(data.get("files"), dict)
                        and str(data.get("version") or "").strip() == ver):
                    return data
            except Exception:
                continue
    return {}


async def _delta_plan(ver: str) -> dict | None:
    """对比远端清单与本地磁盘，得到「这次到底要换哪几个文件」。"""
    man = await _fetch_manifest(ver)
    if not man:
        return None
    files = man.get("files") or {}
    changes = await run_in_threadpool(manifest_diff, files, PLUGIN_ROOT)
    return {"total": len(files), "changes": changes,
            "bytes": sum(int(c.get("size") or 0) for c in changes)}


async def _fetch_one_file(c, ver: str, rel: str, sem) -> bytes:
    async with sem:
        for tpl in _FILE_BASES:
            try:
                r = await c.get(tpl.format(ver, quote(rel)))
                if r.status_code == 200 and r.content:
                    return r.content
            except Exception:
                continue
    return b""


async def _download_delta(ver: str, changes: list[dict]) -> dict | None:
    """并发取变化的文件；任何一个内容对不上清单就整体放弃，交给整包兜底。"""
    import httpx

    sem = asyncio.Semaphore(_DELTA_WORKERS)
    async with httpx.AsyncClient(trust_env=False, timeout=25, follow_redirects=True) as c:
        blobs = await asyncio.gather(*[_fetch_one_file(c, ver, ch["rel"], sem) for ch in changes])
    out: dict = {}
    for ch, blob in zip(changes, blobs):
        if not blob:
            return None
        # CDN 可能回一份 200 的错误页，指纹是唯一能信的东西
        if sha_norm(blob, ch["rel"]) != ch["sha1"]:
            return None
        out[ch["rel"]] = blob
    return out


def _pkg_dirs() -> list[Path]:
    """真实插件包目录 —— DSH 是从这里加载 host.js / client.js 的。

    插件装进 node_modules 时，host.js 会把 server/ 拷到 ~/.dsh/image-workbench/
    再跑（避免把 venv、图片、账号数据塞进包目录）。于是同一份代码有两处：运行时
    副本和插件包。升级只写副本的话，重启 DSH 时 host.js 会拿包里的旧文件把它盖
    回去——版本号是新的、界面却是旧的（1.1.121 就是这个现象）。

    路径来源：新 host.js 会通过 DSH_IMAGE_PLUGIN_DIR 传；老 host.js 不传，就按
    DSH 的安装约定扫 profiles/*/node_modules（含 pnpm 与市场安装的布局）。
    """
    cand: list[Path] = []
    env = (os.environ.get("DSH_IMAGE_PLUGIN_DIR") or "").strip()
    if env:
        cand.append(Path(env))
    home = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
    prof = home / "profiles"
    if prof.is_dir():
        for pat in ("*/node_modules/dsh-plugin-image-workbench",
                    "*/.dsh-market/*/node_modules/dsh-plugin-image-workbench",
                    "*/node_modules/.pnpm/dsh-plugin-image-workbench@*/node_modules/dsh-plugin-image-workbench"):
            try:
                cand.extend(sorted(prof.glob(pat)))
            except OSError:
                pass
    out: list[Path] = []
    try:
        me = PLUGIN_ROOT.resolve()
    except OSError:
        me = PLUGIN_ROOT
    seen = set()
    for p in cand:
        try:
            r = p.resolve()
        except OSError:
            continue
        if r == me or r in seen or not (r / "package.json").is_file():
            continue
        seen.add(r)
        out.append(r)
    return out


def _write_plans(plans: list[tuple[str, Path, bytes]]) -> int:
    """逐个原子替换。行尾跟着原文件走：Windows 上是 CRLF 检出、包里是 LF，
    直接盖过去会让 git status 一片 M（内容其实没变）。"""
    n = 0
    for _rel, dest, raw in plans:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.suffix.lower() in TEXT_EXT and dest.exists():
            try:
                old = dest.read_bytes()
            except OSError:
                old = b""
            if b"\r\n" in old and b"\r\n" not in raw:
                raw = raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        staging = dest.with_name(dest.name + ".upnew")
        staging.write_bytes(raw)
        os.replace(staging, dest)
        n += 1
    return n


def _write_code_files(files: dict, bdir: Path) -> tuple[int, str]:
    """先备份再逐个原子替换，返回 (写入文件数, 备份名)。越界路径一律跳过。

    写两处：运行时副本（PLUGIN_ROOT）+ 真实插件包目录（node_modules 里那份）。
    只写副本，重启就会被旧包盖回去，升级等于没升。
    """
    plans = []
    for rel, raw in files.items():
        dest = (PLUGIN_ROOT / rel).resolve()
        if PLUGIN_ROOT not in dest.parents:
            continue
        plans.append((rel, dest, raw))
    if not plans:
        return 0, ""

    bdir.mkdir(parents=True, exist_ok=True)
    zpath = bdir / ("v" + VERSION + "-" + time.strftime("%Y%m%d-%H%M%S") + ".zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for _rel, dest, _raw in plans:
            if dest.exists():
                z.write(dest, _rel)

    _write_plans(plans)

    # 回读校验：写盘接口返回成功但内容没落全（磁盘满 / 杀软拦截 / 进程被提前
    # 结束）时，绝不能让前端拿着「成功」去重启。任何一个文件内容对不上就报错，
    # 让 apply 整步失败、不重启，用户看到的才是真的失败而不是「重启完还是旧版」。
    bad = []
    for rel, dest, raw in plans:
        try:
            got = dest.read_bytes()
        except OSError:
            bad.append(rel)
            continue
        if sha_norm(got, rel) != sha_norm(raw, rel):
            bad.append(rel)
    if bad:
        raise RuntimeError("代码写入后核对不通过（" + ", ".join(bad[:5]) + "），未重启，请重试")

    # 插件包目录也写一遍。写不进去不算失败：副本已经是新的，用户在 DSH 插件页
    # 重装一次同样能对齐，别因为 node_modules 只读就拦着人升级。
    #
    # 关键：package.json 绝不写进插件包。host.js 的版本守卫靠「运行时版本 > 包版本」
    # 决定要不要跳过反向同步；一旦把新版本写进插件包，而 host.js/app.py 因为文件
    # 被 DSH 占用而没写全，两边版本号就都是新的，守卫误判为一致，重启时用旧包
    # 盖回新副本——表现就是「升级成功、界面代码还是旧的，要反复装好几次」。
    # 让包版本停在旧值，守卫就永远跳过反向同步，运行时副本稳稳是最新那份。
    for pkg in _pkg_dirs():
        try:
            sub = [(rel, (pkg / rel).resolve(), raw) for rel, _d, raw in plans
                   if rel != "package.json"]
            sub = [(rel, d, raw) for rel, d, raw in sub if pkg in d.parents]
            if sub:
                _write_plans(sub)
                print(f"[升级] 已同步到插件包目录：{pkg}（{len(sub)} 个文件，package.json 保留旧版用于同步守卫）")
        except OSError as e:
            print(f"[升级] 写插件包目录失败（{pkg}）：{e}")

    # 备份只留最近 5 份：每次 200K 出头，攒一年也占不了多少，但没必要无限堆
    try:
        olds = sorted(bdir.glob("v*.zip"), key=lambda p: p.stat().st_mtime)
        for p in olds[:-5]:
            p.unlink()
    except OSError:
        pass
    return len(plans), zpath.name


def _delta_worth(plan: dict | None) -> bool:
    """值不值得走增量：有变化、且规模没到「不如整包」的地步。"""
    if not plan or not plan["changes"]:
        return False
    return plan["bytes"] <= _DELTA_MAX_BYTES and len(plan["changes"]) <= _DELTA_MAX_FILES


async def _apply_delta(latest: str) -> JSONResponse | None:
    """增量升级。返回 None 表示增量这条路走不通（没清单 / 太大 / 校验失败），交给整包。

    **当前未启用**：/api/upgrade/apply 走整包（见那只函数的注释）。代码留着是为了
    将来包体变大时能一键切回来，别当死代码删掉——_delta_plan / 清单 / 指纹都在用。
    """
    plan = await _delta_plan(latest)
    if not _delta_worth(plan):
        return None
    blobs = await _download_delta(latest, plan["changes"])
    if blobs is None:
        return None
    n, backup = _write_code_files(blobs, LAB / "workbench" / "backup")
    if not n:
        return None
    return JSONResponse({"ok": True, "from": VERSION, "to": latest, "delta": True,
                         "files": n, "bytes": sum(len(v) for v in blobs.values()),
                         "backup": backup, "note": "增量更新：只替换有变化的文件"})


async def _fetch_tarball(ver: str) -> bytes:
    """取 npm 整包。镜像优先、官方源兜底。

    镜像 CDN 偶发返回「状态码 200 但内容残缺」的包（2026-11-29 实际踩到：
    npmmirror 只回了 25/37 个文件，缺 host.js/client.js）。所以这里不能只看
    200 就用：解不开、或缺关键文件的包一律当失败，自动换下一个源重试。
    """
    import httpx
    async with httpx.AsyncClient(trust_env=False, timeout=90, follow_redirects=True) as c:
        for tpl in _TARBALL_BASES:
            try:
                r = await c.get(tpl.format(ver))
                if r.status_code != 200 or not r.content or len(r.content) > _MAX_TARBALL:
                    continue
                # 当场验完整：能解开且关键文件齐全才收，残缺则换个源
                with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz") as tf:
                    names = {n.split("/", 1)[1] for n in tf.getnames() if "/" in n}
                if all(k in names for k in _UPGRADE_REQUIRED):
                    return r.content
                print(f"[升级] {tpl.format(ver)} 返回的包不完整"
                      f"（{len(names)} 个文件，缺 {[k for k in _UPGRADE_REQUIRED if k not in names][:3]}），换下一个源")
            except Exception as e:
                print(f"[升级] 下载源失败 {tpl.split('/')[2]}：{type(e).__name__}")
                continue
    return b""


def _extract_tarball(blob: bytes, dest: Path) -> Path | None:
    """解开 npm 包，返回 package/ 目录；版本号对不上就当失败。"""
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        try:
            tf.extractall(dest, filter="data")   # 3.12+ 默认要 filter，挡路径穿越
        except TypeError:
            tf.extractall(dest)
    pkg = dest / "package"
    return pkg if pkg.is_dir() else None


@app.post("/api/upgrade/apply")
async def api_upgrade_apply():
    """升级一律走整包：下 npm tarball，核对版本后只覆盖白名单里的代码文件。

    为什么不再先试增量：增量要「清单 + 每个文件从 CDN 单独拉 + 指纹逐一对上」，
    任何一环出问题（清单混进包外文件、CDN 缓存了旧内容、镜像滞后）都会静默退回
    整包，而用户看到的仍是「升级失败 / 卡住」。包总共才 16 MB，十来秒的事，
    稳妥优先。增量实现保留在下面，需要时能改回来。

    出图进行中直接拒绝：重启会把在途请求掐断，宁可让用户等几十秒。
    """
    snap = POOL.snapshot()
    if snap.get("running_now") or int(snap.get("queued") or 0) > 0 or int(snap.get("busy") or 0) > 0:
        return JSONResponse({"ok": False, "error": "正在出图，等这批跑完再升级（升级会重启服务）"},
                            status_code=409)
    latest = await _latest_version()
    if not latest:
        return JSONResponse({"ok": False, "error": "取不到最新版本号，检查网络后重试"}, status_code=502)
    if _ver_key(latest) <= _ver_key(VERSION):
        return JSONResponse({"ok": False, "error": "已经是最新版本 v" + VERSION}, status_code=400)

    try:
        resp = await _apply_full(latest)
    except Exception as e:
        return JSONResponse({"ok": False, "error": "升级中断：" + type(e).__name__ + " " + str(e)[:120]},
                            status_code=500)
    if resp.status_code == 200:
        _UPGRADE_CACHE.update({"at": 0.0, "data": None, "ttl": 0.0})
        # 写盘成功就自己安排重启，不再等页面回头调 /api/upgrade/restart：
        # 下载要十几秒，用户等不及刷新了页面或关了弹窗，那次请求就永远发不出来，
        # 结果是代码写进去了、进程还是旧的，版本号不动，看着像「升了很多次都升不上去」
        # （2026-11-30 实际踩到）。延迟 1.5 秒，让这次响应先发到浏览器。
        async def _bye():
            await asyncio.sleep(1.5)
            os._exit(0)
        asyncio.create_task(_bye())
    return resp


async def _apply_full(latest: str) -> JSONResponse:
    """整包兜底：拉 npm tarball，只覆盖白名单里的代码文件。"""
    blob = await _fetch_tarball(latest)
    if not blob:
        return JSONResponse({"ok": False, "error": "安装包下载失败，可点「复制命令」手工升级"}, status_code=502)

    tmp = Path(tempfile.mkdtemp(prefix="iw-upgrade-"))
    try:
        pkg = _extract_tarball(blob, tmp)
        if pkg is None:
            return JSONResponse({"ok": False, "error": "安装包结构不对，已放弃（未改动任何文件）"},
                                status_code=502)
        try:
            got = str(json.loads((pkg / "package.json").read_text(encoding="utf-8")).get("version") or "")
        except Exception:
            got = ""
        if got.strip() != latest:
            return JSONResponse({"ok": False, "error": "安装包版本核对不上（拿到 " + (got or "空") + "），已放弃"},
                                status_code=502)

        # 先把「要写哪些文件」算清楚，再动手，避免中途才发现路径不对
        files: dict = {}
        for f in sorted(pkg.rglob("*")):
            if not f.is_file():
                continue
            rel = _upgrade_rel(f.relative_to(pkg).as_posix())
            if not rel:
                continue
            files[rel] = f.read_bytes()
        if not files:
            return JSONResponse({"ok": False, "error": "包里没有可覆盖的代码文件，已放弃"}, status_code=502)

        # 关键文件必须齐全才允许写盘。镜像 CDN 偶发返回「状态码 200 但内容残缺」的包
        # （2026-11-29 实际踩到：只有 25 个可升级文件，缺 host.js / client.js / scripts），
        # 光核对版本号会漏掉——写一半就重启，host.js 还是旧的，重启后旧宿主把代码盖回去，
        # 用户看到的就是「重启了但没升级」，要重试几次才成功。缺关键文件一律不写盘不重启，
        # 明确报错让用户重试，下次会换另一个源。
        missing = [k for k in _UPGRADE_REQUIRED if k not in files]
        if missing:
            return JSONResponse(
                {"ok": False,
                 "error": "安装包不完整（缺 " + "、".join(missing[:4]) +
                          ("等 %d 个文件" % len(missing) if len(missing) > 4 else "") +
                          "），未改动任何文件，请稍后重试换个下载源"},
                status_code=502)

        n, backup = _write_code_files(files, LAB / "workbench" / "backup")
        return JSONResponse({"ok": True, "from": VERSION, "to": latest, "delta": False,
                             "files": n, "bytes": sum(len(v) for v in files.values()),
                             "backup": backup, "note": "整包更新；号池内核 vendor/ 未替换"})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@app.post("/api/upgrade/restart")
async def api_upgrade_restart():
    """升级后自重启：进程退出，DSH 宿主的守护会拉起新代码。"""
    async def _bye():
        await asyncio.sleep(0.8)   # 先让这次响应发出去
        os._exit(0)
    asyncio.create_task(_bye())
    return JSONResponse({"ok": True})


class PromptBuildBody(BaseModel):
    """提示词工坊的请求体：全部可选，缺省走预设。"""
    series: str = ""
    flavor: str = ""
    food: str = ""
    food_zh: str = ""
    title: str = ""
    colors: str = ""
    hair: str = ""
    hairpins: str = ""
    headphones: str = ""
    shot: str = "full"
    tone: str = "pop"
    gender: str = ""
    gender_touched: bool = False
    count: int = 1


@app.get("/api/prompt/catalog")
async def api_prompt_catalog():
    """提示词工坊的口味与选项。独立分组用，不参与出图链路。"""
    return JSONResponse(prompt_studio.catalog())


@app.get("/api/recipes")
async def api_recipes():
    """场景配方目录：按发布场景给成套参数，卡号不在库里的会标出来。"""
    try:
        return JSONResponse(recipes_mod.load())
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/recipes/reload")
async def api_recipes_reload():
    """内容包被外部更新后热加载，不用重启后端。"""
    try:
        return JSONResponse({"ok": True, **recipes_mod.reload()})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/recipes/import")
async def api_recipes_import(body: RecipeImportBody):
    """导入新配方包。校验不过不写盘，现有内容不动。"""
    res = recipes_mod.import_data(body.model_dump())
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


@app.post("/api/recipes/reset")
async def api_recipes_reset():
    """内容包写坏时恢复内置配方。"""
    try:
        return JSONResponse({"ok": True, **recipes_mod.reset_seed()})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/prompt/build")
async def api_prompt_build(body: PromptBuildBody):
    """按口味拼中英提示词。纯字符串组装，不联网、不占用号池。"""
    try:
        res = prompt_studio.build(body.model_dump())
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)
    return JSONResponse(res)


@app.post("/api/prompt/batch")
async def api_prompt_batch(body: PromptBuildBody):
    """一次拼 N 条（按口味顺序往后取），给多图批量出图用。"""
    try:
        res = prompt_studio.build_batch(body.model_dump())
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)
    return JSONResponse(res)


# ---------- 我的提示词库 ----------
# 与上面三个接口是两条通道：那边按模板拼装，这边只存成品句子。
# 数据在 <DSH_HOME>/image-workbench/prompt-studio/library.json，不进安装包。

class LibItemBody(BaseModel):
    title: str = ""
    prompt: str = ""
    prompt_zh: str = ""     # 中文骨架，同一句的中文版，允许空
    src: str = ""          # 来源说明：系列 · 主题，纯展示


class LibSaveBody(BaseModel):
    group: str = ""
    items: list[LibItemBody] = Field(default_factory=list)


class LibItemOpBody(BaseModel):
    group: str = ""
    id: str = ""
    title: str | None = None
    prompt: str | None = None
    prompt_zh: str | None = None   # 传空串是清空，传 null 是不改
    to_group: str = ""


class LibDropBody(BaseModel):
    group: str = ""
    id: str = ""           # 带 id 删条目，不带 id 删整个分组


class LibGroupBody(BaseModel):
    op: str = "new"        # new / rename / delete
    group: str = ""
    name: str = ""


class LibCopyBody(BaseModel):
    series: str = ""


# ---------- 灵感组合 · 参考图自动匹配 ----------
# 截图里「参考图控制」四个维度各自约束一类视觉要素：脸五官管主体、姿势管动作、
# 风格光影管色彩+光线、环境空间管场景+机位。权重由前端传来，AI 只负责在候选里挑编号。
class IcRefMatchBody(BaseModel):
    dims: list[dict] = Field(default_factory=list)      # [{key,label,enabled,weight,feature}]
    options: dict = Field(default_factory=dict)        # {六维key: [[zh,en], ...]}
    current: dict = Field(default_factory=dict)        # {六维key: 当前index}
    scope: str = "all"                                 # all=全局综合约束（默认，一张图影响六维）/ split=多维分割约束


class IcVisionBody(BaseModel):
    image: str = Field(min_length=1)                   # 参考图 data URI 或纯 base64
    gender_image: str = ''                             # 人脸特写 data URI，专门判性别（避免花海氛围带偏）
    options: dict = Field(default_factory=dict)        # {六维key: [[zh,en], ...]}
    current: dict = Field(default_factory=dict)        # {六维key: 当前index}


_IC_REF_MAP = {
    "face":  ["subject"],
    "pose":  ["action"],
    "style": ["visual", "light"],
    "env":   ["environment", "camera"],
}
_IC_DIM_LABEL = {
    "subject": "画面主体", "action": "动作与关系", "environment": "空间与环境",
    "camera": "机位与构图", "light": "光线与质感", "visual": "风格与色彩",
}


def _ic_match_prompt(active, targets, options, current, scope="split"):
    """把参考特征 + 候选拼成给文本 AI 的挑选题，要求只回 JSON 编号。

    scope=split 时每维只喂映射到它的特征；scope=all 时把全部特征喂给每一维，
    让参考图整体气质综合影响六维（对应弹窗「作用范围」下拉）。
    """
    L = [
        "你在帮用户把参考图里看到的视觉特征，翻译成一组图片提示词选择。",
        "每个维度有若干候选，请挑一个最匹配参考特征的候选编号。",
        "",
        "硬性要求：",
        "- 只输出一个 JSON 对象，例如 " + '{"subject": 3, "light": 0}' + "，不要解释，不要代码块，不要任何多余文字。",
        "- key 只能从下面「要挑选的维度」里取，value 是从 0 开始的候选编号。",
        "- 列出的维度一个都不能少，也不要输出没列出的维度。",
        "- 参考特征带权重（0-100），权重越高越要优先满足；每条特征都要尽量体现到相关维度。",
        "- 挑语义最贴近的候选，不要随机挑；特征没提到的维度按当前选择保留。",
        "",
        "要挑选的维度：",
    ]
    for k in targets:
        L.append("")
        L.append("[%s] %s（当前第 %s 项）" % (k, _IC_DIM_LABEL.get(k, k), current.get(k, 0)))
        feels = []
        for d in active:
            mapped = _IC_REF_MAP.get(str(d.get("key")), [])
            if scope == "all" or k in mapped:
                feat = str(d.get("feature") or "").strip()
                if feat:
                    feels.append("%s，权重%s：%s" % (
                        str(d.get("label") or d.get("key")), d.get("weight"), feat))
        if feels:
            L.append("参考特征：")
            for f in feels:
                L.append("  - " + f)
        L.append("候选：")
        for i, it in enumerate(options.get(k) or []):
            zh = it[0] if isinstance(it, (list, tuple)) and it else str(it)
            L.append("  %d %s" % (i, zh))
    return "\n".join(L)


_IC_GENDER_FEM = ('仙女', '女孩', '少女', '女性', '女', 'woman', 'girl', 'maiden', 'female')
_IC_GENDER_MAL = ('男性', '男生', '少年', '男', 'boy', 'man', 'male', 'gentleman')


def _ic_cand_gender(text):
    """从候选中文名判断主体性别：female / male / neutral。女词先判，避免 woman 里的 man 误伤。"""
    s = str(text or '').lower()
    if any(w in s for w in _IC_GENDER_FEM):
        return 'female'
    if any(w in s for w in _IC_GENDER_MAL):
        return 'male'
    return 'neutral'


def _ic_strip_gender(text):
    """去掉性别词，用来在异性候选里找语义最贴近的一项。"""
    s = str(text or '')
    for w in ('仙女', '女孩', '少女', '女性', '男性', '男生', '少年',
              '女', '男', 'woman', 'girl', 'maiden', 'female',
              'boy', 'man', 'male', 'gentleman'):
        s = s.replace(w, '')
    return s.strip()


def _ic_enforce_gender(matches, options, gender):
    """AI 判了性别却把 subject 挑成相反性别时，硬纠正到同性别里语义最贴近的一项。

    「相对匹配就行，但男性绝不能匹配成女性」——所以只保证性别对，具体挑哪个同性项用
    去掉性别词后的字符串相似度来选，挑不出就退回该性别第一个候选。gender 为空/无人物不干预。
    """
    if gender not in ('male', 'female') or not matches:
        return matches, None
    opts = options.get('subject') or []
    idx = matches.get('subject')
    if idx is None or not (0 <= idx < len(opts)):
        return matches, None
    cur = opts[idx]
    cur_zh = cur[0] if isinstance(cur, (list, tuple)) and cur else str(cur)
    if _ic_cand_gender(cur_zh) == gender:
        return matches, None
    import difflib
    same = []
    for i, it in enumerate(opts):
        zh = it[0] if isinstance(it, (list, tuple)) and it else str(it)
        if _ic_cand_gender(zh) == gender:
            same.append(i)
    if not same:
        return matches, None
    base = _ic_strip_gender(cur_zh)
    best = max(same, key=lambda i: difflib.SequenceMatcher(
        None, base,
        _ic_strip_gender(opts[i][0] if isinstance(opts[i], (list, tuple)) and opts[i] else str(opts[i]))
    ).ratio())
    out = dict(matches)
    out['subject'] = best
    to_zh = opts[best][0] if isinstance(opts[best], (list, tuple)) and opts[best] else str(opts[best])
    return out, {'from': cur_zh, 'to': to_zh, 'gender': gender}


def _ic_gender_of(raw):
    """从 AI 回文里单独抠 gender（male/female/none），坏了就返回空串。"""
    s = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", str(raw or "").strip())
    m = re.search(r"\{[\s\S]*\}", s)
    g = ''
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                g = str(obj.get('gender') or '').strip().lower()
        except Exception:
            pass
    if g not in ('male', 'female', 'none'):
        mm = re.search(r'["\']?gender["\']?\s*[:：]\s*["\']?(male|female|none)["\']?', s, re.I)
        g = mm.group(1).lower() if mm else ''
    return g if g in ('male', 'female', 'none') else ''


def _ic_parse_matches(raw, allowed, sizes):
    """从 AI 回文里抠 JSON 对象，只收合法 key / 范围内编号，脏输出一律丢掉。"""
    s = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", str(raw or "").strip())
    m = re.search(r"\{[\s\S]*\}", s)
    if not m:
        return {}
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return {}
    if not isinstance(obj, dict):
        return {}
    out = {}
    for k, v in obj.items():
        k = str(k).strip()
        if k not in allowed:
            continue
        try:
            idx = int(v)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < sizes.get(k, 0):
            out[k] = idx
    return out


@app.post("/api/ic/match")
async def api_ic_match(body: IcRefMatchBody):
    """参考图四维特征 → 文本 AI 在灵感组合六维候选里挑最匹配项。

    图片不上传：前端本地 canvas 提取颜色/明暗/构图等文字特征，这里只收文字。
    号池没配 Key 或 AI 返回不可解析时回 ok:false，前端用本地规则兜底。
    """
    dims = [d for d in (body.dims or []) if isinstance(d, dict)]
    active = [d for d in dims
              if d.get("enabled") and float(d.get("weight") or 0) > 0]
    if not active:
        return JSONResponse({"ok": True, "matches": {}, "skipped": True})
    scope = body.scope if body.scope in ("split", "all") else "all"
    targets = []
    if scope == "all":
        targets = list(_IC_DIM_LABEL.keys())
    else:
        for d in active:
            for k in _IC_REF_MAP.get(str(d.get("key")), []):
                if k not in targets:
                    targets.append(k)
    options, current = body.options or {}, body.current or {}
    sizes = {k: len(options.get(k) or []) for k in targets}
    if not any(sizes.values()):
        return JSONResponse({"ok": False, "error": "没有可用的候选选项"})
    prompt = _ic_match_prompt(active, targets, options, current, scope)
    try:
        raw = await asyncio.wait_for(
            pool_mod.chat_once(prompt, max_tokens=240, temperature=0.2, timeout=12),
            timeout=13)
        matches = _ic_parse_matches(raw, set(targets), sizes)
        if not matches:
            return JSONResponse({"ok": False, "error": "AI 返回无法解析",
                                 "raw": str(raw)[:200]})
        return JSONResponse({"ok": True, "matches": matches})
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"})


async def _ic_detect_gender(image_data_uri, options=None):
    """用人脸特写单独判性别。两个坑都要避：
    ① 整图有花海/古风氛围会把男性带偏成女性 → 用裁出来的特写图；
    ② 极简『只判性别』提示词会被模型安全策略拒答（『无法仅凭面部判断生理性别』）
       → 套用带 subject 候选的完整拆解提示词，让模型在『挑候选』语境下顺带给出 gender。
    失败返回空串，不干预主结果。
    """
    raw = (image_data_uri or '').strip()
    if not raw:
        return ''
    mime, b64 = 'image/jpeg', raw
    if raw.startswith('data:'):
        head, _, rest = raw.partition(',')
        mime = (head[5:] or 'image/jpeg').split(';')[0]
        b64 = rest
    prompt = _ic_vision_prompt(options or {}, {}, gender_hint='')
    try:
        r = await asyncio.wait_for(
            pool_mod.chat_vision(prompt, b64, mime=mime, max_tokens=120, timeout=30),
            timeout=33)
        return _ic_gender_of(r)
    except Exception:
        return ''


def _ic_vision_prompt(options, current, gender_hint=''):
    """构造看图拆解提示词：让模型真的看图，从六维候选里各挑一个最贴合的编号。
    gender_hint 是人脸特写单独判出的可信性别，作为硬性前置写进提示词防带偏。"""
    L = [
        "你在帮用户把一张参考图翻译成一组图片提示词选择。",
    ]
    if gender_hint in ('male', 'female'):
        L.append("已确认：图中人物是" + ('男性' if gender_hint == 'male' else '女性')
                 + "。gender 字段必须填 " + ('male' if gender_hint == 'male' else 'female')
                 + "，subject 只能从对应性别的候选里挑，绝不能挑反。")
    L += [
        "请仔细看这张图：人物性别年龄与五官妆容、穿着、姿势动作、所处环境场景、光线色调、整体风格。",
        "先判断人物性别：男性照片必须在候选里挑男性项，女性照片挑女性项，性别绝对不能挑反。",
        "每个维度从候选里挑一个最贴合这张图的编号（从 0 开始）。",
        "",
        "硬性要求：",
        "- 只输出一个 JSON 对象，例如 " + '{"gender": "male", "subject": 11, "action": 1}' + "，不要解释，不要代码块，不要任何多余文字。",
        "- 必须额外输出一个 gender 字段：图中主要人物是男性就填 male，女性就填 female，没有清晰人物填 none。",
        "- 六个维度一个都不能少，key 只能用下面列出的六个，再加一个 gender。",
        "- 人物性别优先于画面氛围，不要把男性识别成女性。",
        "- 人物可能是长发、花丛、柔光、古风打扮，看着纤细也可能是男性；只看真实性别，别被氛围带偏。",
        "- 挑语义最贴近的候选，不要随机挑。",
        "",
    ]
    for k in _IC_DIM_LABEL:
        L.append("[%s] %s（当前第 %s 项）" % (k, _IC_DIM_LABEL[k], current.get(k, 0)))
        for i, it in enumerate(options.get(k) or []):
            zh = it[0] if isinstance(it, (list, tuple)) and it else str(it)
            tag = ''
            if k == 'subject':
                g = _ic_cand_gender(zh)
                tag = ' [男]' if g == 'male' else (' [女]' if g == 'female' else ' [中性]')
            L.append("  %d%s %s" % (i, tag, zh))
        L.append("")
    return "\n".join(L)


@app.post("/api/ic/vision-decompose")
async def api_ic_vision(body: IcVisionBody):
    """上传一张参考图 → 能看图的号池模型识别五官/动作/光影/环境 → 拆成六维编号。

    图片像素这一步确实发给模型（data URI），这是「看懂图」的前提，与旧的表征文字匹配不同。
    号池没配 Key / AI 返回不可解析 / 超时都回 ok:false，前端回退到本地规则，不会卡死。
    """
    raw_img = (body.image or "").strip()
    if not raw_img:
        return JSONResponse({"ok": False, "error": "没有收到参考图"})
    mime, b64 = "image/png", raw_img
    if raw_img.startswith("data:"):
        head, _, rest = raw_img.partition(",")
        mime = (head[5:] or "image/png").split(";")[0]
        b64 = rest
    options, current = body.options or {}, body.current or {}
    sizes = {k: len(options.get(k) or []) for k in _IC_DIM_LABEL}
    if not any(sizes.values()):
        return JSONResponse({"ok": False, "error": "没有可用的候选选项"})
    # 第一步：人脸特写单独判性别（串行，不并发——并发两次号池请求会串扰，特写被整图氛围带偏）。
    # 特写只留中间人脸区，去掉花海/古风氛围，判性别稳定得多。失败就退回整图自带的 gender。
    gender_hint = ''
    if (body.gender_image or '').strip():
        gender_hint = await _ic_detect_gender(body.gender_image, options)
    # 第二步：主拆解。把可信性别写进提示词开头，让模型从一开始就往对的方向挑。
    prompt = _ic_vision_prompt(options, current, gender_hint=gender_hint)
    try:
        raw = await asyncio.wait_for(
            pool_mod.chat_vision(prompt, b64, mime=mime, max_tokens=200, timeout=38),
            timeout=42)
        matches = _ic_parse_matches(str(raw), set(_IC_DIM_LABEL.keys()), sizes)
        if not matches:
            return JSONResponse({"ok": False, "error": "AI 看图返回无法解析",
                                 "raw": str(raw)[:200]})
        gender = gender_hint or _ic_gender_of(str(raw))        # 特写判定优先，退回整图自带
        matches, fixed = _ic_enforce_gender(matches, options, gender)
        return JSONResponse({"ok": True, "matches": matches,
                             "gender": gender, "gender_fixed": fixed})
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"})


def _lib(fn, *a, **kw):
    """库操作统一兜异常：磁盘只读、JSON 手改坏了都不该让接口 500。"""
    try:
        return JSONResponse(fn(*a, **kw))
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"},
                            status_code=200)


@app.get("/api/prompt/lib")
async def api_prompt_lib():
    return _lib(prompt_lib.overview)


@app.post("/api/prompt/lib/save")
async def api_prompt_lib_save(body: LibSaveBody):
    items = [{"title": it.title, "prompt": it.prompt, "prompt_zh": it.prompt_zh,
              "from": it.src}
             for it in body.items]
    return _lib(prompt_lib.save_items, body.group, items)


@app.post("/api/prompt/lib/item")
async def api_prompt_lib_item(body: LibItemOpBody):
    return _lib(prompt_lib.update_item, body.group, body.id,
                body.title, body.prompt, body.to_group, body.prompt_zh)


@app.post("/api/prompt/lib/drop")
async def api_prompt_lib_drop(body: LibDropBody):
    if body.id:
        return _lib(prompt_lib.delete_item, body.group, body.id)
    return _lib(prompt_lib.delete_group, body.group)


@app.post("/api/prompt/lib/group")
async def api_prompt_lib_group(body: LibGroupBody):
    op = (body.op or "new").strip()
    if op == "new":
        return _lib(prompt_lib.new_group, body.name)
    if op == "rename":
        return _lib(prompt_lib.rename_group, body.group, body.name)
    if op == "delete":
        return _lib(prompt_lib.delete_group, body.group)
    return JSONResponse({"ok": False, "error": f"不认识的操作：{op}"}, status_code=200)


@app.get("/api/prompt/lib/builtin")
async def api_prompt_lib_builtin(series: str = ""):
    """内置系列的成品提示词：现拼现给，前端点开哪条看哪条，不预生成一堆。

    只读浏览，不落库、不改库。用户看上哪条，再走 /save 存进自己的分组。
    """
    def _one(sid):
        cat = prompt_studio.catalog()
        s = None
        for x in (cat.get("series") or []):
            if sid in (x.get("id"), x.get("name"), x.get("label")):
                s = x
                break
        if not s:
            return {"ok": False, "error": f"没有这个系列：{sid}"}
        items = []
        for f in (s.get("flavors") or []):
            try:
                r = prompt_studio.build({"series": s["id"], "flavor": f["id"], "count": 1})
            except Exception:
                continue
            if not r.get("ok") or not r.get("prompt"):
                continue
            items.append({
                "flavor": f["id"],
                "title": f.get("zh") or f.get("en") or "",
                "en": f.get("en") or "",
                "name": r.get("name") or "",
                "prompt": r["prompt"],
                "prompt_zh": r.get("prompt_zh") or "",
            })
        if not items:
            return {"ok": False, "error": "这个系列没拼出东西"}
        return {"ok": True, "series": s["id"], "series_name": s.get("name") or "",
                "items": items}
    return _lib(_one, series)


@app.post("/api/prompt/lib/copy")
async def api_prompt_lib_copy(body: LibCopyBody):
    """把内置系列抄成我的分组：逐条真拼一次，抄的是成品句，不是模板。"""
    cat = prompt_studio.catalog()
    series = None
    for s in (cat.get("series") or []):
        if body.series in (s.get("id"), s.get("name"), s.get("label")):
            series = s
            break
    if not series:
        return JSONResponse({"ok": False, "error": "没有这个系列"}, status_code=200)
    items = []
    for f in (series.get("flavors") or []):
        try:
            r = prompt_studio.build({"series": series["id"], "flavor": f["id"], "count": 1})
        except Exception:
            continue
        if not r.get("ok") or not r.get("prompt"):
            continue
        items.append({"title": f"{f.get('zh', '')} · {r.get('title', '')}".strip(" ·"),
                      "prompt": r["prompt"],
                      "prompt_zh": r.get("prompt_zh") or "",
                      "from": f"{series.get('name', '')} · {f.get('zh', '')}"})
    if not items:
        return JSONResponse({"ok": False, "error": "这个系列没拼出东西"}, status_code=200)
    name = (series.get("name") or "内置系列") + " 副本"
    return _lib(prompt_lib.add_builtin_group, name, items)


@app.get("/api/catalog")
async def api_catalog():
    return JSONResponse(CATALOG)


@app.post("/api/catalog/reload")
async def api_catalog_reload():
    """上游风格库自动同步后热更新内存目录，免重启 8092。

    scripts/sync-handraw-style.mjs 只负责写 catalog.json；这里重读文件并原地
    clear+update，保持 CATALOG 的对象引用不变，其它模块持有的引用也能看到新数据。
    """
    try:
        data = json.loads((LAB / "catalog.json").read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(isinstance(data.get(k), list)
                                                 for k in ("styles", "layouts", "colors")):
            raise ValueError("catalog.json 结构不完整")
        CATALOG.clear()
        CATALOG.update(data)
        return JSONResponse({"ok": True, "styles": len(CATALOG["styles"]),
                            "layouts": len(CATALOG["layouts"]),
                            "colors": len(CATALOG["colors"])})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)})


# ---------------- AIHOT 热点选题 ----------------
# 外部内容源：AIHOT（aihot.news）的公开只读接口，匿名可读、无需 key。
# 前端直连会被跨域挡住，所以由后端代取；顺便当缓存层——官方建议最快 60 秒一次，
# 这里 10 分钟一取，手动刷新只是把这个间隔提前，不至于把人家的接口打爆。
# 自己按 AIHOT 仓库搭了站，把 AIHOT_API_BASE 指过去就换成自家的信源和精选标准。
_AIHOT_API = os.environ.get("AIHOT_API_BASE", "https://aihot.news/api/v1").rstrip("/")
_AIHOT_TTL = 600              # 热点榜缓存 10 分钟
_AIHOT_STORY_TTL = 1800       # 事件综述缓存 30 分钟，综述是按天演化的，不用勤取
_AIHOT_HOT: dict = {"at": 0.0, "items": [], "err": ""}
_AIHOT_STORY: dict = {}
# 各事件的热度基线，用来算真实涨跌%：storyId -> {"basis": int, "at": float}
_AIHOT_HISTORY: dict = {}
# 真实「热度指数 / 涨跌% / 发酵中」只能从 aihot.news/hot 的 SSR HTML 里抠（公开 JSON 接口
# 没有热度值，无头浏览器又被 Cloudflare 拦，但普通 HTTP 请求能拿到完整 SSR）；按 storyId 缓存。
_AIHOT_SCRAPE: dict = {"at": 0.0, "data": None, "err": ""}
_AIHOT_PREV_IDS: set = set()

# 除「热点榜」外的三个内容频道：精选 / 全部 AI 动态 / AI 日报。
# 热点榜走 /topics（有热度、事件综述那套），这三个走 /feed（item 级、无 storyId）。
# 分类只对 items 类频道有意义，和 aihot.news 站内 category 一一对应。
_AIHOT_FEED_CATS = [
    ("", "全部"),
    ("ai-models", "AI 模型"),
    ("ai-products", "AI 产品"),
    ("industry", "行业"),
    ("paper", "论文"),
    ("tip", "教程"),
    ("opinion", "观点"),
]
_AIHOT_CAT_KEYS = {k for k, _ in _AIHOT_FEED_CATS}
AIHOT_CHANNELS = [
    {"key": "hot", "name": "热点榜", "cats": []},
    {"key": "selected", "name": "精选", "cats": [{"key": k, "name": n} for k, n in _AIHOT_FEED_CATS]},
    {"key": "all", "name": "全部动态", "cats": [{"key": k, "name": n} for k, n in _AIHOT_FEED_CATS]},
    {"key": "daily", "name": "AI 日报", "cats": []},
]
_AIHOT_FEED_TTL = 600            # 三个 feed 频道各缓存 10 分钟
_AIHOT_FEED: dict = {}           # "channel|category" -> {"at": float, "items": list, "err": str}


async def _aihot_json(path: str) -> dict:
    """取 AIHOT 的一个 JSON 接口。

    trust_env=False：不吃系统代理变量。这个域名国内直连能通，反而是走代理更容易被拦；
    和上面取版本号的做法保持一致。
    """
    import httpx

    async with httpx.AsyncClient(
        trust_env=False, timeout=12, follow_redirects=True,
        headers={"User-Agent": "BluxeImageWorkbench (local workbench)"},
    ) as c:
        r = await c.get(_AIHOT_API + path)
        if r.status_code == 429:
            raise RuntimeError("请求太频繁，等一分钟再试")
        r.raise_for_status()
        return r.json()


def _aihot_story_id(link: str) -> str:
    """事件页地址 https://aihot.news/story/<uuid> → uuid。"""
    s = str(link or "").rstrip("/")
    if "/story/" not in s:
        return ""
    return s.rsplit("/", 1)[-1]


def _aihot_slim(raw: dict) -> list:
    """热点榜原样字段太多（信源名一长串、各种计数），只留前端要用的。"""
    out = []
    for it in raw.get("items") or []:
        if not isinstance(it, dict):
            continue
        links = it.get("links") or {}
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        out.append({
            "rank": int(it.get("rank") or 0),
            "title": title,
            "sourceCount": int(it.get("sourceCount") or 0),
            "signalCount": int(it.get("signalCount") or 0),
            "participantCount": int(it.get("participantCount") or 0),
            "latestAt": str(it.get("latestAt") or ""),
            "storyId": _aihot_story_id(links.get("story")),
            "aihot": str(links.get("aihot") or ""),
            "original": str(links.get("original") or ""),
            "sources": [str(x) for x in (it.get("sourceNames") or [])][:8],
        })
    return out


async def _aihot_attach_digests(items: list):
    """尽力给每条热点挂上事件综述（AI 已提炼的内容）；取不到不影响列表，留空即可。

    走 /stories/<id> 现拉，带 30 分钟缓存；并发取，整体不超过一次列表的成本。
    """
    async def one(it):
        sid = it.get("storyId")
        if not sid:
            it["digest"] = ""
            return
        try:
            data = await _aihot_story_data(sid)
            it["digest"] = str((data or {}).get("digest") or "")
        except Exception:
            it["digest"] = ""
    await asyncio.gather(*[one(it) for it in (items or [])])


def _aihot_enrich_trends(items: list):
    """给每条热点算一个「热度指数」和真实的涨跌百分比。

    aihot.news 的「热度指数 / 上升下降%」是站内的专有计算值，没有任何公开接口能拿到
    （/hot-topics 只有 sourceCount/signalCount/participantCount，OpenAPI 里也没有 heat 字段），
    所以这里用我们本来就抓得到的真实指标派生态一样的展示：
      - 热度 = signalCount + participantCount（讨论信号量 + 参与者，aihot 自己的原始数据）
      - 涨跌% = 与上一次抓取（缓存 10 分钟刷新一次）相比的变化，正升负降，无历史标「新」
    基线每分钟最多刷新一次，避免同一次刷新里重复抓取把涨跌冲成 0。
    """
    now = time.time()
    for it in (items or []):
        sid = it.get("storyId") or it.get("title") or ""
        basis = int(it.get("signalCount") or 0) + int(it.get("participantCount") or 0)
        it["heat"] = basis
        prev = _AIHOT_HISTORY.get(sid)
        if prev and prev.get("basis"):
            it["deltaPct"] = round((basis - prev["basis"]) / prev["basis"] * 100)
            it["isNew"] = False
        else:
            it["deltaPct"] = None
            it["isNew"] = True
        if not prev or now - prev.get("at", 0) > 60:
            _AIHOT_HISTORY[sid] = {"basis": basis, "at": now}


def _aihot_scrape_real() -> dict | None:
    """抓 aihot.news/hot 的 SSR HTML，按卡片解析出真实 热度/涨跌%/发酵中，用 storyId 归位。

    aihot.news 的「热度指数」是服务端专有计算值，公开 JSON 接口（/hot-topics）只给
    signalCount/participantCount/sourceCount，没有任何 heat 字段；无头浏览器抓又被 Cloudflare
    的 JS 校验拦（code 567）。但普通 HTTP 请求能拿到完整服务端渲染 HTML，热度数字、涨跌%
    （带「较 X 小时前」）、发酵中徽章（title="讨论仍在增加"）全在里面——普通 GET 反而放行。
    失败（被拦 / 解析不出卡）返回 None，由上层回退到派生逻辑。
    """
    import httpx as _hx
    import re as _re
    try:
        with _hx.Client(trust_env=False, timeout=15, follow_redirects=True,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                 "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
                                 "Accept-Language": "zh-CN,zh;q=0.9"}) as c:
            r = c.get("https://aihot.news/hot")
        if r.status_code != 200 or "热度" not in r.text:
            return None
        html = r.text
    except Exception:
        return None
    uuid_re = _re.compile(
        r'href="/story/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"')
    # 热度数字：mono + font-semibold + leading-none 的 span。
    # 2026-11-22 起 class 从 text-[16px] 改成 text-ui-subheading-sm，写死像素会整页失配，
    # 导致抓取全空、一路回退到派生 0（表现就是「全部持平」）。放宽为任意 class token。
    # 排名数字 class 是 leading-[24px] 且无 font-semibold，仍会被排除。
    heat_re = _re.compile(
        r'class="mono [^"]*font-semibold[^"]*leading-none[^"]*">(\d+)</(?:span|div)>')
    # 涨跌徽章：title="较 X 小时前" 的 span，内容是「持平」或「↑ 47%」/「↓ 16%」。
    # 新版把箭头和数字用 HTML 注释 + 空格拆开（↑<!-- --> <!-- -->47<!-- -->%），
    # 旧版是紧挨着的，所以整段 strip 掉注释/标签后再判断。
    badge_re = _re.compile(r'title="较 ([^"]*)"[^>]*>(.*?)</span>', _re.S)
    # hero 卡用 <article>，列表卡用 aria-label="热度排名第 N 位" 作容器起点，合并排序即 10 段
    markers = [m.start() for m in _re.finditer(r'<article|aria-label="热度排名第', html)]
    markers.sort()
    out = {}
    # 第一条 hero 卡新版不显示热度数字，单独从「N 位参与者」兜一个 heat，
    # 否则它会因为 heat=None 被整条丢掉，前端就少一条。
    hero_fallback = {}
    for m in _re.finditer(r'aria-label="(\d+) 位参与者，查看名单"', html):
        hero_fallback.setdefault("participants", int(m.group(1)))
    for i, m in enumerate(markers):
        seg = html[m: (markers[i + 1] if i + 1 < len(markers) else len(html))]
        um = uuid_re.search(seg)
        if not um:
            continue
        sid = um.group(1)
        hm = heat_re.search(seg)
        heat = int(hm.group(1)) if hm else None
        bm = badge_re.search(seg)
        d = None
        if bm:
            badge = _re.sub(r"<!--.*?-->", "", bm.group(2), flags=_re.S)
            badge = _re.sub(r"<[^>]+>", "", badge).strip()
            if "持平" in badge:
                d = 0
            else:
                nums = _re.findall(r"(\d+)", badge)
                if nums:
                    d = int(nums[0]) * (1 if "↑" in badge else -1)
        ferment = "讨论仍在增加" in seg
        if heat is None:
            # 先试本卡自己的参与者数，最后用全页第一个（就是 hero 卡）
            local = _re.search(r'aria-label="(\d+) 位参与者，查看名单"', seg)
            heat = int(local.group(1)) if local else hero_fallback.get("participants")
        if heat is None:
            continue
        out[sid] = {"heat": heat, "deltaPct": d, "isFermenting": ferment}
    return out if out else None


async def _aihot_real_trends():
    """带 5 分钟缓存地取真实热度（和 AIHOT 的「较 6 小时前」节奏匹配，也不至于刷太勤）。"""
    now = time.time()
    if _AIHOT_SCRAPE["data"] is not None and now - _AIHOT_SCRAPE["at"] < 300:
        return _AIHOT_SCRAPE["data"]
    data = await asyncio.to_thread(_aihot_scrape_real)
    if data:
        _AIHOT_SCRAPE.update({"at": now, "data": data, "err": ""})
        return data
    if _AIHOT_SCRAPE["data"] is not None:
        return _AIHOT_SCRAPE["data"]   # 抓不到就保留上次成功结果
    return None


async def _aihot_apply_trends(items: list):
    """能抓到真实热度就贴真实值；抓不到回退到 signalCount+participantCount 派生。"""
    real = await _aihot_real_trends()
    if not real:
        _aihot_enrich_trends(items)      # 回退派生（含 isNew / 历史涨跌）
        return
    cur = set()
    for it in (items or []):
        sid = it.get("storyId")
        info = real.get(sid) if sid else None
        if info:
            it["heat"] = info["heat"]
            it["deltaPct"] = info["deltaPct"]
            it["isFermenting"] = info["isFermenting"]
            it["isNew"] = sid not in _AIHOT_PREV_IDS
            cur.add(sid)
        else:
            basis = int(it.get("signalCount") or 0) + int(it.get("participantCount") or 0)
            it["heat"] = basis
            it["deltaPct"] = None
            it["isFermenting"] = False
            it["isNew"] = sid not in _AIHOT_PREV_IDS
    _AIHOT_PREV_IDS.clear()
    _AIHOT_PREV_IDS.update(cur)


@app.get("/api/aihot/topics")
async def api_aihot_topics(fresh: int = 0):
    """当前 AI 热点榜（事件级），给左栏选题卡片和放大弹窗用。

    拉不到时退回上一次的结果并带上 err，前端标一句「刚才那份」，不让整块变空白。
    """
    now = time.time()
    have = bool(_AIHOT_HOT["items"])
    if have and not fresh and now - _AIHOT_HOT["at"] < _AIHOT_TTL:
        return JSONResponse({"ok": True, "stale": False, "at": _AIHOT_HOT["at"],
                             "items": _AIHOT_HOT["items"]})
    try:
        items = _aihot_slim(await _aihot_json("/hot-topics"))
        if not items:
            raise RuntimeError("接口没返回内容")
        await _aihot_attach_digests(items)
        await _aihot_apply_trends(items)
        _AIHOT_HOT.update({"at": now, "items": items, "err": ""})
        return JSONResponse({"ok": True, "stale": False, "at": now, "items": items})
    except Exception as e:
        msg = (str(e) or e.__class__.__name__)[:120]
        _AIHOT_HOT["err"] = msg
        return JSONResponse({"ok": have, "stale": have, "at": _AIHOT_HOT["at"],
                             "items": _AIHOT_HOT["items"], "err": msg})


def _aihot_slim_feed(raw: dict, channel: str) -> list:
    """把 /items（精选/全部动态）和 /dailies（日报）规整成一种卡片结构。

    统一成前端 renderList 认识的字段：title / digest / source / date / aihot / original。
    这些是 item 级内容，没有 storyId，所以不会有事件综述和热度徽章——前端据此只给
    「站内看 / 原文 / 用作选题」，不拉综述、不填 state.hotStory。
    """
    out = []
    if channel == "daily":
        # 日报列表：{date, generatedAt, leadTitle, leadParagraph, links}
        for it in (raw.get("items") or []):
            if not isinstance(it, dict):
                continue
            title = str(it.get("leadTitle") or "").strip()
            if not title:
                continue
            links = it.get("links") or {}
            date = str(it.get("date") or "")
            out.append({
                "rank": len(out) + 1,
                "title": title,
                "digest": str(it.get("leadParagraph") or "").strip(),
                "source": "AI 日报" + (" · " + date if date else ""),
                "date": date,
                "aihot": str(links.get("aihot") or ""),
                "original": "",
            })
    else:
        # 精选 / 全部动态：{title, summary, source{name}, links, category, publishedAt}
        for it in (raw.get("items") or []):
            if not isinstance(it, dict):
                continue
            title = str(it.get("title") or "").strip()
            if not title:
                continue
            links = it.get("links") or {}
            src = it.get("source") or {}
            src_name = str(src.get("name") or "") if isinstance(src, dict) else str(src)
            out.append({
                "rank": len(out) + 1,
                "title": title,
                "digest": str(it.get("summary") or it.get("reason") or "").strip(),
                "source": src_name,
                "date": str(it.get("publishedAt") or it.get("discoveredAt") or ""),
                "category": str(it.get("category") or ""),
                "aihot": str(links.get("aihot") or ""),
                "original": str(links.get("original") or ""),
            })
    return out


# ---- 单日日报明细：公开 /dailies 每天只有头条 1 条，完整 N 条在官网日报页 SSR 里 ----
_AIHOT_DAILY_TTL = 600
_AIHOT_DAILY: dict = {}


def _clean_html(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", str(s or ""))).strip()


def _aihot_daily_parse(page: str, date: str) -> list:
    """纯解析：把日报页 SSR HTML 拆成头条 + 明细条目。抽出来便于离线回归。"""
    out = []
    # 头条：ld+json 的 NewsArticle.headline / description
    lm = re.search(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S)
    if lm:
        try:
            ld = json.loads(lm.group(1))
            head = re.sub(r"^AI 日报｜[^：]*：", "", str(ld.get("headline") or ""))
            desc = re.sub(r"^11月\d+日 AI 新闻：", "", str(ld.get("description") or ""))
            if head:
                out.append({"title": head, "digest": desc, "source": "头条",
                            "aihot": "https://aihot.news/daily/" + date, "original": ""})
        except Exception:
            pass

    # 明细：每个 id="r-xxx" 的 article = 一条
    for am in re.finditer(r'<article\b[^>]*id="r-([a-z0-9]+)".*?</article>', page, re.S):
        block = am.group(0)
        tm = re.search(r'<h3[^>]*>\s*<a[^>]*href="(/items/[^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not tm:
            continue
        sm = re.search(r'<span class="truncate">([^<]+)</span>', block)
        pm = re.search(r'<p class="mt-2 line-clamp-4[^"]*"[^>]*>(.*?)</p>', block, re.S)
        om = re.search(r'<a href="(https?://[^"]+)"[^>]*aria-label="阅读[^"]*原文[^"]*"[^>]*>\s*原文', block)
        out.append({
            "title": _clean_html(tm.group(2)),
            "digest": _clean_html(pm.group(1)) if pm else "",
            "source": _clean_html(sm.group(1)) if sm else "",
            "aihot": "https://aihot.news" + tm.group(1),
            "original": html.unescape(om.group(1)) if om else "",
        })
    return out


def _aihot_daily_scrape(date: str) -> list:
    """抓 aihot.news/daily/<date> 的服务端渲染页并解析当天全部条目。

    = 1 条头条（ld+json 的 headline/description）+ N 条分类明细（id="r-xxx" 的 article）。
    普通 HTTP GET 可绕过 Cloudflare（同 /hot 的结论），失败返回 [] 由上层回退。
    """
    import httpx as _hx
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
        return []
    try:
        with _hx.Client(trust_env=False, timeout=15, follow_redirects=True,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                 "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
                                 "Accept-Language": "zh-CN,zh;q=0.9"}) as c:
            r = c.get("https://aihot.news/daily/" + date)
        if r.status_code != 200:
            return []
        return _aihot_daily_parse(r.text, date)
    except Exception:
        return []


@app.get("/api/aihot/daily")
async def api_aihot_daily(date: str = "", fresh: int = 0):
    """某一天 AI 日报的完整条目（头条 + 全部分类明细），带 10 分钟缓存。

    只给前端「展开某天」时按需调用，列表页仍走 /api/aihot/feed 的轻量头条，不额外抓页面。
    抓不到时退回上次缓存并带 err/stale。
    """
    day = str(date or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return JSONResponse({"ok": False, "err": "日期格式不对", "items": []}, status_code=400)
    now = time.time()
    hit = _AIHOT_DAILY.get(day)
    if hit and not fresh and now - hit["at"] < _AIHOT_DAILY_TTL:
        return JSONResponse({"ok": True, "stale": False, "date": day, "items": hit["items"]})
    try:
        items = await asyncio.to_thread(_aihot_daily_scrape, day)
        if not items:
            raise RuntimeError("日报页面没解析出条目")
        _AIHOT_DAILY[day] = {"at": now, "items": items, "err": ""}
        return JSONResponse({"ok": True, "stale": False, "date": day, "items": items})
    except Exception as e:
        msg = (str(e) or e.__class__.__name__)[:120]
        have = bool(hit and hit["items"])
        if hit:
            hit["err"] = msg
        return JSONResponse({"ok": have, "stale": have, "date": day,
                             "items": (hit or {}).get("items", []), "err": msg})


@app.get("/api/aihot/channels")
async def api_aihot_channels():
    """弹窗频道与分类菜单：前端据此渲染两级 tab，不用在页面里写死。"""
    return JSONResponse({"ok": True, "channels": AIHOT_CHANNELS})


@app.get("/api/aihot/feed")
async def api_aihot_feed(channel: str = "selected", category: str = "", fresh: int = 0):
    """精选 / 全部动态 / AI 日报三个频道的内容，带 10 分钟缓存。

    channel: selected | all | daily；category 只对 selected/all 生效，须是站内分类 key。
    拉不到时退回上次结果并带 err/stale，前端标一句「上一份」，不让弹窗空白。
    """
    ch = str(channel or "selected").strip()
    if ch not in ("selected", "all", "daily"):
        return JSONResponse({"ok": False, "err": "未知频道", "items": []}, status_code=400)
    cat = str(category or "").strip()
    if ch == "daily" or cat not in _AIHOT_CAT_KEYS:
        cat = ""                      # 日报无分类；非法/空分类一律当「全部」
    key = ch + "|" + cat
    now = time.time()
    hit = _AIHOT_FEED.get(key)
    if hit and not fresh and now - hit["at"] < _AIHOT_FEED_TTL:
        return JSONResponse({"ok": True, "stale": False, "at": hit["at"],
                             "channel": ch, "category": cat, "items": hit["items"]})
    try:
        if ch == "daily":
            raw = await _aihot_json("/dailies")
        else:
            path = "/items?mode=" + ch + "&limit=30"
            if cat:
                path += "&category=" + cat
            raw = await _aihot_json(path)
        items = _aihot_slim_feed(raw, ch)
        if not items:
            raise RuntimeError("接口没返回内容")
        _AIHOT_FEED[key] = {"at": now, "items": items, "err": ""}
        return JSONResponse({"ok": True, "stale": False, "at": now,
                             "channel": ch, "category": cat, "items": items})
    except Exception as e:
        msg = (str(e) or e.__class__.__name__)[:120]
        have = bool(hit and hit["items"])
        if hit:
            hit["err"] = msg
        return JSONResponse({"ok": have, "stale": have,
                             "at": hit["at"] if hit else 0,
                             "channel": ch, "category": cat,
                             "items": (hit or {}).get("items", []), "err": msg})


def _aihot_story_clean(sid: str) -> str:
    """事件 id 只认 AIHOT 自己给的 uuid，顺手挡掉拼 URL 的花样。"""
    return re.sub(r"[^0-9a-zA-Z\-]", "", str(sid or ""))[:64]


def _aihot_story_pack(raw: dict) -> dict:
    """事件详情压成前端和写作提示词共用的字段。"""
    st = raw.get("story") or {}
    return {
        "ok": True,
        "title": str(st.get("title") or ""),
        "digest": str(st.get("digest") or ""),
        "latest": str(st.get("latest") or ""),
        "sourceCount": int(st.get("sourceCount") or 0),
        "reportCount": int(st.get("reportCount") or 0),
        "firstReportAt": str(st.get("firstReportAt") or ""),
        "latestAt": str(st.get("latestAt") or ""),
    }


async def _aihot_story_data(sid: str) -> dict | None:
    """「AI 生成文章」取事实资料：优先用 30 分钟缓存，用户没点开过综述就现拉一次。

    取不到就返回 None，提示词退回老模板，绝不因为热点接口抖动挡住用户写稿。
    """
    sid = _aihot_story_clean(sid)
    if not sid:
        return None
    hit = _AIHOT_STORY.get(sid)
    if hit and time.time() - hit["at"] < _AIHOT_STORY_TTL:
        return hit["data"] if str((hit["data"] or {}).get("digest") or "").strip() else None
    try:
        raw = await _aihot_json("/stories/" + sid)
    except Exception:
        return None
    data = _aihot_story_pack(raw)
    if not data["digest"].strip():
        return None
    _AIHOT_STORY[sid] = {"at": time.time(), "data": data}
    return data


def _same_topic(a: str, b: str) -> bool:
    """选题文字和热点标题是不是同一件事。去空白后再比，容忍前端截断或补词。"""
    x = re.sub(r"\s+", "", str(a or ""))
    y = re.sub(r"\s+", "", str(b or ""))
    if not x or not y:
        return False
    return x == y or x in y or y in x or x[:8] == y[:8]


async def _text_story(req: "GenRequest") -> dict | None:
    """写文章时才取热点资料，并核对选题确实就是这条热点。

    前端已经比对过标题，这里再兜一层：手动构造请求、或者会话恢复出旧 id 时，
    不会把 A 事件的综述塞进 B 选题的提示词。
    """
    if req.mode != "text" or not req.story_id:
        return None
    story = await _aihot_story_data(req.story_id)
    if not story:
        return None
    st = str(story.get("title") or "").strip()
    topic = (req.topic or "").strip()
    if not st or not topic:
        return None
    if not _same_topic(st, topic):
        return None
    return story


def _hot_story_pack(data: dict) -> dict:
    """把 hot_facts 的结果翻成 _story_fact_block 认的形状。"""
    level = str(data.get("level") or "none")
    if level == "none":
        return {"title": str(data.get("title") or ""), "digest": "", "degraded": True}
    return {"title": str(data.get("title") or ""), "digest": str(data.get("digest") or ""),
            "kind": level, "sources": data.get("sources") or []}


async def _hot_story(req: "GenRequest") -> dict | None:
    """每日热榜条目的资料。

    热榜一行只有标题和链接，没有 AIHOT 那种综述。点「用作选题」时前端已经调
    /api/hot/facts 抓过一次并存进缓存；写稿这里按 id 取回。缓存过期（或服务重启过）
    就用前端带回来的标题和链接当场再抓一次，保证这篇稿子不会突然失去事实依据。
    """
    if req.mode != "text":
        return None
    topic = (req.topic or "").strip()
    if not topic:
        return None
    hid = (req.hot_id or "").strip()
    if hid:
        hit = hot_facts.cached(hid)
        if hit and _same_topic(str(hit.get("title") or ""), topic):
            return _hot_story_pack(hit)
    title = (req.hot_title or "").strip()
    if not title:
        # 只给了 id 但缓存没了，也没带标题：宁可当没资料，也不要猜别的热点
        return {"title": topic, "digest": "", "degraded": True} if hid else None
    if not _same_topic(title, topic):
        # 用户改过选题文字，就不再挂这条热点的资料
        return None
    try:
        data = await hot_facts.build(title, req.hot_url or "", req.hot_platform or "")
    except Exception:
        data = {"level": "none", "title": title}
    return _hot_story_pack(data)


async def _text_facts(req: "GenRequest") -> dict | None:
    """写文章的资料来源：AIHOT 事件综述优先，其次热榜取证，都没有就返回 None。"""
    story = await _text_story(req)
    if story:
        return story
    return await _hot_story(req)


@app.get("/api/aihot/story")
async def api_aihot_story(id: str = ""):
    """单个事件的 AI 综述。id 只来自热点榜返回的 storyId，不接受猜测。"""
    sid = _aihot_story_clean(id)
    if not sid:
        raise HTTPException(status_code=400, detail="缺少事件 id")
    hit = _AIHOT_STORY.get(sid)
    if hit and time.time() - hit["at"] < _AIHOT_STORY_TTL:
        return JSONResponse(hit["data"])
    try:
        raw = await _aihot_json("/stories/" + sid)
    except Exception as e:
        raise HTTPException(status_code=502,
                            detail=(str(e) or "AIHOT 拉取失败")[:120])
    data = _aihot_story_pack(raw)
    _AIHOT_STORY[sid] = {"at": time.time(), "data": data}
    return JSONResponse(data)


# ---------------- 热点漫画：事件 → 连续分镜 ----------------
# 每格单独出一张图，连贯性全靠两样东西：全组固定的角色/场景锚点（bible），
# 以及每格对上一格的承接。没有这两样，逐张出图会变成「同题不同人」的插画集。

def _comic_clean(s, limit: int) -> str:
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(s or "")).strip()
    s = s.replace("**", "").replace("`", "")
    s = s.replace("“", "「").replace("”", "」").replace("‘", "「").replace("’", "」")
    s = s.replace("——", "，").replace("—", "，").replace("–", "，")
    return re.sub(r"\s+", " ", s).strip().strip('"\'')[:limit]


def _comic_panels_to_doc(panels: list[dict]) -> str:
    """分镜写成正文框格式，01｜ 编号能被前端 splitDoc 直接拆成分镜卡。"""
    out = []
    for p in panels:
        line = p["body"]
        if p.get("dialog"):
            line += " 气泡文字：" + p["dialog"]
        out.append("%02d｜%s\n%s" % (p["no"], p["title"], line))
    return "\n\n".join(out)


def _comic_bible_text(d: dict) -> str:
    lines = ["角色固定设定：每格原样保持脸型、发型、发色、衣服、颜色和标志物，不要重新设计人物。"]
    for c in d.get("chars") or []:
        lines.append("- " + c["name"] + "：" + c["anchor"])
    lines.append("场景与光线：" + (d.get("scene_anchor")
                             or "与事件现场一致，全组光线与色调统一。"))
    lines.append("画面形式：每格是一张独立的单格漫画，不要在一张图里画多格、不要分页。")
    return "\n".join(lines)


def _comic_parse_storyboard(raw: str, limit: int) -> dict:
    raw = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", (raw or "").strip())
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    d = None
    try:
        d = json.loads(raw)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", raw)
        if m:
            try:
                d = json.loads(m.group(0))
            except Exception:
                d = None
    if not isinstance(d, dict):
        raise ValueError("分镜脚本不是 JSON 对象")

    chars = []
    for c in d.get("chars") or []:
        if not isinstance(c, dict):
            continue
        name = _comic_clean(c.get("name"), 12)
        anchor = _comic_clean(c.get("anchor"), 100)
        if name and anchor:
            chars.append({"name": name, "anchor": anchor})
        if len(chars) >= 4:
            break

    panels = []
    for p in d.get("panels") or []:
        if not isinstance(p, dict):
            continue
        body = _comic_clean(p.get("body"), 150)
        if not body:
            continue
        no = len(panels) + 1
        panels.append({
            "no": no,
            "title": _comic_clean(p.get("title"), 14) or ("第%d格" % no),
            "body": body,
            "dialog": _comic_clean(p.get("dialog"), 45),
            # 旁白：出图后叠在画面顶部的那句话，必须来自资料，不能是画面描述
            "caption": _comic_clean(p.get("caption"), 200) or _comic_clean(p.get("dialog"), 45),
            "link": _comic_clean(p.get("link"), 80),
        })
        if len(panels) >= limit:
            break
    if len(panels) < 3:
        raise ValueError("分镜少于 3 格")

    return {
        "title": _comic_clean(d.get("title"), 64),
        "background": _comic_clean(d.get("background"), 200),
        "chars": chars,
        "scene_anchor": _comic_clean(d.get("scene_anchor"), 120),
        "panels": panels,
    }


async def _comic_storyboard_ai(fact: str, topic: str, limit: int) -> dict:
    prompt = (
        "你是漫画分镜编辑。把下面这条热点事件改写成一组连续的单格漫画分镜。\n"
        "事实只能来自下面的资料，人物、时间、地点、数字和结果都不许编造；"
        "资料没写的细节只能用不涉及事实的画面动作补齐。\n\n"
        "要求：\n"
        "- 格数自己判断：以把这件事讲清楚为准，最少 5 格、最多 %d 格，"
        "用户另给了格数就严格按那个数\n"
        "- 第一格交代时间和现场，最后一格交代结果或影响；中间按事件发生顺序推进，"
        "关键数字、各方反应和转折都要有着落\n"
        "- 每格 body 写画面：谁在哪里做什么、什么表情、什么镜头（远景/中景/特写），"
        "35 到 70 字，不要写成新闻概述\n"
        "- dialog 是画面里的气泡文字或旁白，20 字以内，可以是原话的转述；没有就留空字符串\n"
        "- caption 是要叠在画面顶部的那段旁白，30 到 90 字，必须整句取自资料或资料的"
        "紧凑转述，别写画面描述；有原话时用「」把原话括起来，出图后会标红\n"
        "- link 写这一格怎么接上一格，例如「上一格众人还在等，这一格屏幕亮了」，"
        "20 到 40 字，第一格留空字符串\n"
        "- chars 是 2 到 4 个出场角色，每个 anchor 用 40 到 70 字固定外貌："
        "性别、大致年龄、发型发色、衣服颜色、眼镜帽子等标志物，之后每格都不能变\n"
        "- scene_anchor 固定场景、光线和色调，40 字以内\n"
        "- background 用一句话说明这件事的背景，40 字以内\n"
        "- 禁止空词大词：坚持、努力、重要、重视、关键、认知、思维、突破、赋能、打造、助力、旨在\n"
        "- 不要破折号、不要弯引号（用「」）、不要 markdown、不要 emoji\n"
        "- 只输出一个 JSON 对象，不要解释，不要代码块，格式：\n"
        '{"title":"整组标题","background":"背景","chars":[{"name":"角色名","anchor":"外貌固定描述"}],'
        '"scene_anchor":"场景光线色调","panels":[{"title":"8字内小标题","body":"画面描述",'
        '"dialog":"气泡文字","caption":"叠在图顶的旁白，原话用「」括起来",'
        '"link":"与上一格的衔接"}]}\n\n'
        "事件标题：%s\n资料：\n%s" % (limit, topic[:120], fact[:4000])
    )
    # 号池聊天通道常常要几十秒才吐第一个字，60s 超时会让弹窗干等近一分钟。
    # 20s 内拿不到就走兜底：宁可这版分镜平一点，也要让用户立刻看到结果、
    # 还能点「重新拆分」再试 AI。真正耗时的调用单独包一层 wait_for，
    # 防止 chat_once 内部忽略 timeout 时把整条请求拖死。
    async def _ask():
        return await pool_mod.chat_once(prompt, max_tokens=4000, temperature=0.5, timeout=20)

    try:
        raw = await asyncio.wait_for(_ask(), timeout=22)
    except asyncio.TimeoutError:
        raise RuntimeError("AI 拆分镜超时")
    return _comic_parse_storyboard(raw, limit)


def _comic_fallback_title(sent: str, idx: int) -> str:
    """兜底分镜也要有小标题，不能一律「第N格」。标题词必须来自原句，不另编。"""
    def clip(s: str, n: int = 18) -> str:
        if len(s) <= n:
            return s
        cut = s[:n]
        if " " in cut:           # 中英混排时别把英文型号砍一半
            cut = cut[:cut.rfind(" ")]
        return cut or s[:n]

    s = str(sent or "").strip()
    # 动作词后面就是这件事的要点：发布 XX、采用 XX、回应 XX
    m = re.search(r"(?:发布|推出|上线|开源|采用|回应|宣布|表示|称|获批|完成|击败|突破|支持)"
                  r"\s*(.{2,40}?)(?:[，,：:；;。！？!?]|$)", s)
    if m:
        tail = m.group(1).strip(" 的了着")
        if tail:
            return clip(tail)
    first = re.split(r"[，,：:；;。！？!?]", s)[0].strip()
    if first:
        return clip(first)
    return "第%d格" % idx


def _comic_storyboard_fallback(fact: str, topic: str, limit: int) -> dict:
    """AI 不可用时按句号拆资料，不编角色、不编对白，宁可平淡也不造假。"""
    fact = str(fact or "").replace("“", "「").replace("”", "」")
    sents = [x.strip() for x in re.split(r"(?<=[。！？!?])", fact) if len(x.strip()) >= 8]
    if not sents:
        sents = [topic.strip() or "这条热点暂时没有更多资料。"]
    # 「是的。」这种引语被句号切开，收尾引号会甩到下一句开头；叠字时不标红还多个孤零零的 」
    for j in range(len(sents) - 1):
        if sents[j].count("「") > sents[j].count("」") and sents[j + 1].startswith("」"):
            sents[j] += "」"
            sents[j + 1] = sents[j + 1][1:].strip()
    panels = []
    for i, sent in enumerate(sents[:limit]):
        panels.append({
            "no": i + 1,
            "title": _comic_fallback_title(sent, i + 1),
            "body": _comic_clean(sent, 150),
            "dialog": "",
            # 兜底没有 AI 旁白，直接拿原句当叠字文案，保证每格顶部都有话
            "caption": _comic_clean(sent, 150),
            "link": "承接上一格，时间线继续往前。" if i else "",
        })
    # 标题别再截到 40 字：46 字的英文型号标题会只剩 "Inking "，和选题对不上
    return {"title": _comic_clean(topic, 64), "background": "", "chars": [],
            "scene_anchor": "", "panels": panels}


@app.post("/api/comic/storyboard")
async def api_comic_storyboard(req: ComicStoryboardRequest):
    """热点事件 → 连续漫画分镜脚本。事实只取事件综述或条目摘要，不让模型凭标题脑补。"""
    topic = (req.topic or "").strip()
    fact = (req.digest or "").strip()
    source = "digest" if fact else "topic"

    if req.story_id:
        sid = _aihot_story_clean(req.story_id)
        candidate = await _aihot_story_data(sid) if sid else None
        st = str((candidate or {}).get("title") or "").strip()
        # 和 _text_story 同一套校验：标题对不上就不把 A 事件的资料塞给 B 选题
        if candidate and st and (not topic or st == topic or st in topic
                                 or topic in st or st[:8] == topic[:8]):
            parts = [str(candidate.get("digest") or "").strip(),
                     str(candidate.get("latest") or "").strip()]
            merged = "\n".join(dict.fromkeys(x for x in parts if x))
            if merged:
                fact = merged
                source = "story"
                topic = topic or st

    if not fact:
        raise HTTPException(400, "这条热点没有可用摘要，先点「站内看」看完原文再做漫画")
    if not topic:
        topic = fact[:40]

    limit = req.n or 20
    fallback = False
    try:
        data = await _comic_storyboard_ai(fact, topic, limit)
    except Exception as e:
        print("comic storyboard AI failed:", e)
        data = _comic_storyboard_fallback(fact, topic, limit)
        fallback = True

    data["bible"] = _comic_bible_text(data)
    data["doc_body"] = _comic_panels_to_doc(data["panels"])
    data["count"] = len(data["panels"])
    data["fallback"] = fallback
    data["source"] = source
    # 前端按 !r.ok || !d.ok 判失败：HTTP 200 但缺这个字段会被报成「拆分镜失败：HTTP 200」。
    data["ok"] = True
    return JSONResponse(data)


# ---------------- 推荐话题 ----------------
# 用户 2026-11-26 定：这块只从「每日热榜」详情里随机抽，必须是那份榜单上真实存在的条目。
# 所以池子由 hot.json 快照生成（_rec_from_hotv），不再混知乎热榜 / AIHOT / 内置题库，
# 也不再为这一栏单独联网——点开热榜能看到什么，这里就只能抽到什么。
# 下面几个 _topics_from_titles / _rec_interleave / _evergreen_topics 只留给旧的
# /api/topics/platforms 与缺源平台兜底用，不要再接回推荐话题。
_REC_TTL = 1800
_REC_CACHE: dict = {"at": 0.0, "items": [], "source": "", "live": False}
# 公开聚合站对非浏览器 UA 直接 403（实测 403 / 200 只差这一行），
# 这里只用于匿名只读热榜，不携带任何本机信息。
_REC_UA = "Mozilla/5.0"

# 空词和大词：命中就不加工，避免把热榜标题熬成毒鸡汤
_TOPIC_BAD = re.compile(
    r"震惊|泪目|破防|一定要|人生赢家|格局|认知差|真正厉害|成年人的世界|"
    r"逆袭|揭秘|看完沉默|建议收藏|他说了一句话|扎心|治愈|自律|坚持|努力")
# 干货的最低门槛：得有数字，或者有一个能动手验证的动作
_TOPIC_SOLID = re.compile(r"\d|[0-9一二三四五六七八九十]|[先查算改拆记核实标列数试对比留换删]")
# 热榜原题自带的「你怎么看」式空问句：加工前先剥掉，别让表态句混进选题
_TOPIC_FILLER = re.compile(r"[，,]?\s*(?:对此|你对此)?\s*你怎么看\s*[，,？?]?")

# 把一条热点标题变成可讨论的选题切口。每条都要求读者给出依据或做法，
# 而不是表态。选哪个角度由标题决定，同一条热点每次都稳定落在同一个角度。
_HOT_ANGLES = (
    ("{t}：先别急着转发，把信息源、时间线、原始出处这 3 类公开数据查一遍再下结论", "事实核查 · 3 类公开数据可复核"),
    ("{t}：如果要把这条写进团队周报，哪 2 个数字必须先核实？", "逼出具体数字，不靠印象站队"),
    ("同一个「{t}」，写给老板看和写给同行看，信息顺序该怎么换？", "同一事实两种写法，同行能直接晒自己的顺序"),
    ("{t}之后，团队里哪一件重复劳动可以真的删掉？给一个能算清工时的判断法", "落到工时，能算出结论就吵不起来"),
    ("拿「{t}」练一次提示词：怎么让 AI 只复述可核实的事实，不自己补细节", "有可复制的提示词做法"),
    ("{t}：这类变化要不要直接写进团队 SOP？先摆清 3 个前提再站队", "明确两难，正反两边都有话说"),
)

# 兜底题库：按知乎 / 小红书上长期有人讨论的方向写，全部带可验证的细节。
# 这些不是「今日热榜」，也不是从任何平台抓的，所以对外不挂来源标签（用户 2026-11-26）。
_EVERGREEN_TOPICS = (
    ("用 AI 写了 3 周会议纪要，我把出错分成 4 类：最麻烦的不是错别字，是把待办派给了没参会的人", "知乎向", "有出错分类，同行能补自己的第 5 类"),
    ("同一份 200 页 PDF，先标页码再问 AI 和整本直接丢进去，答案能不能翻回原文核对，差在哪", "知乎向", "两步做法可照着复现"),
    ("让 AI 总结 90 分钟会议，提示词里加「只写有原话支撑的结论」之后，我删掉了几段很顺但没人说过的话", "知乎向", "一句约束能直接试"),
    ("团队要不要把 AI 生成的内容直接进 SOP？先算清返工工时、责任人、留痕这 3 笔账", "知乎向", "三笔账给出判断框架"),
    ("用 AI 做竞品调研，最该防的不是它编造，而是它把 3 个来源的时间线揉成一条", "知乎向", "指出一个常被漏掉的具体错误"),
    ("「会用 AI」要不要算进招聘要求？拿一份可复核的交付物来判，比问会不会写提示词靠谱", "知乎向", "两边都有明确立场"),
    ("把一个重复了半年的表格流程交给 AI 之前，我先记了 5 天工时，才敢说到底省了多少", "知乎向", "先有基线再谈收益"),
    ("AI 改写的文案读起来更顺，却把具体数字和责任主体改没了，这种损失该怎么量化", "知乎向", "把「变味」变成可算的项"),
    ("本地小模型和云端大模型做同一件整理工作，我按准确率、等待时间、单次成本记了 3 列", "小红书向", "三列对照表能直接抄"),
    ("让 AI 读合同，我要求每条结论后面附原文行号，这条约束挡掉过哪些看起来很确定的错", "知乎向", "可验证的行号约束"),
    ("为什么同一条提示词换一批资料就从好用变瞎编？我拆了输入长度和字段顺序两个变量", "知乎向", "把玄学问题拆成变量"),
    ("知识库接了 AI 问答之后，最先暴露的不是模型不行，是文档从来没人写清适用范围", "知乎向", "反直觉但有现场细节"),
    ("用 AI 生成周报，要不要保留「本周没做成的事」？删掉之后我少拿到了哪些反馈", "知乎向", "一个小改动引出管理话题"),
    ("把客户邮件交给 AI 起草，哪 3 类句子必须人工改，不然语气容易越界", "小红书向", "给出可执行的检查清单"),
    ("AI 给的方案看着完整，怎么在 10 分钟内判断哪一步没法落地？先查有没有写责任人和截止日", "知乎向", "10 分钟判断法"),
    ("我把 7 个 AI 写作工具用同一篇稿子跑了一遍，只留下能一次改好标题和小标题的那个", "小红书向", "同一篇稿子做对照"),
    ("提示词里写「给 3 个版本并说明取舍」，比写「写得更好」多花的 20 秒值不值", "小红书向", "差异能当场计时"),
    ("手机备忘录加 AI 整理能不能替代专门笔记软件？我按找得到、改得动、带得走三项试了两周", "小红书向", "三项标准可直接套用"),
    ("做图文封面，AI 出图和模板改图各花多久？我按 10 张图记了时间", "小红书向", "有样本量有时间账"),
    ("把长文拆成 9 张贴图，先写小标题还是先配图？两种顺序我各做了一次", "小红书向", "同题两种流程对比"),
    ("用 AI 起标题，一次给 20 个和分 4 轮各给 5 个，哪种更容易挑出能用的", "小红书向", "两种做法能复跑验证"),
    ("AI 写的口播稿念出来总别扭，我把句子压到 18 字以内才顺，这个长度对所有题材都成立吗", "小红书向", "给了具体数字也留了争议"),
    ("同一份素材发公众号和小红书，标题、开头、结尾各要换什么？我列了 6 处", "小红书向", "六处改动能逐条对照"),
    ("把 AI 当校对用，让它只挑错不改文，比让它润色少踩了哪些坑", "小红书向", "两种用法对比"),
    ("用 AI 做选题库，30 条里最后真能写的只有 5 条，卡住的是哪一类", "知乎向", "把转化率摆到台面上"),
    ("拍照笔记转文字再让 AI 整理，识别错的字会把结论带偏多少？我故意留了 5 处错试了下", "小红书向", "故意注入错误做实验"),
    ("给 AI 的参考样例放 1 个还是 3 个？我用同一段文案对比了输出稳定性", "小红书向", "变量单一，结论可复现"),
    ("把 AI 生成的内容打回重写，写「哪里不对」和写「改成什么样」，返工次数差多少", "小红书向", "两种反馈写法可计数"),
    ("一份提示词用到第 3 周开始失灵，是模型变了还是输入变了？我留了版本记录才分清", "知乎向", "引出版本管理习惯"),
    ("先让 AI 列大纲再写，和直接写再让它补结构，哪版更少改？我拿 8 篇稿子数了改动行数", "小红书向", "用改动行数代替感觉"),
)


def _topic_clean(text: str) -> str:
    """压掉空白、剥掉原题自带的空问句，截断到能塞进选题框的长度。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    s = _TOPIC_FILLER.sub("", s).strip().rstrip("，,、：:？? ")
    if len(s) > 64:
        s = s[:63].rstrip("，,、：: ") + "…"
    return s


def _topic_ok(text: str) -> bool:
    """干货闸门：长度够、不含鸡汤空词、有数字或可动手验证的动作。"""
    s = str(text or "")
    # 上限放到 130：热点标题本身可能就 60 多字，套上讨论角度会到 100 出头，
    # 截断到 100 会把句子切坏；选题框能放两行，长一点不影响阅读。
    return (12 <= len(s) <= 130 and not _TOPIC_BAD.search(s)
            and bool(_TOPIC_SOLID.search(s)))


def _topic_angle(title: str) -> tuple[str, str]:
    """同一条热点稳定挑一个讨论角度，不在「你怎么看」里打转。"""
    key = hashlib.md5(title.encode("utf-8", "replace")).digest()[0]
    tpl, why = _HOT_ANGLES[key % len(_HOT_ANGLES)]
    return tpl.format(t=title), why


def _topics_from_titles(titles: list, tag: str) -> list:
    out, seen, used_angle = [], set(), set()
    for raw in titles:
        t = _topic_clean(raw)
        if len(t) < 6 or _TOPIC_BAD.search(t) or t in seen:
            continue
        seen.add(t)
        # 同一批里角度尽量摊开，别连着三条都是「先别急着转发」
        idx = hashlib.md5(t.encode("utf-8", "replace")).digest()[0] % len(_HOT_ANGLES)
        if idx in used_angle:
            idx = next((j for j in range(len(_HOT_ANGLES)) if j not in used_angle), idx)
        used_angle.add(idx)
        tpl, why = _HOT_ANGLES[idx]
        text = tpl.format(t=t)
        if not _topic_ok(text):
            continue
        out.append({"id": "h" + hashlib.md5((tag + t).encode("utf-8", "replace")).hexdigest()[:10],
                    "text": text, "tag": tag, "why": why})
    return out


def _evergreen_topics() -> list:
    """兜底题库里的题，不带任何来源标签（用户 2026-11-26 要求）。

    这些题不是从任何平台抓的，标「常青题」或「小红书向」都会让人误以为有出处；
    唯一的真实来源是 left 栏自己攒的选题方向。所以对外只有 text / why，
    调性留在 kind 里，只给缺源平台挑题用（_hb_curated）。
    """
    out = []
    for i, (text, kind, why) in enumerate(_EVERGREEN_TOPICS):
        if not _topic_ok(text):
            continue
        out.append({"id": "e%02d" % i, "text": text, "kind": kind, "why": why})
    return out


def _rec_interleave(groups: list) -> list:
    """按层轮流取，保证前几批就掺着实时热点和常青题，不会连着 10 条都是一类。"""
    out, seen = [], set()
    for i in range(max((len(g) for g in groups), default=0)):
        for g in groups:
            if i >= len(g):
                continue
            it = g[i]
            if it["text"] in seen:
                continue
            seen.add(it["text"])
            out.append(it)
    return out


def _hot_titles_from_json(data) -> list:
    """兼容几种公开热榜的返回壳：直接数组 / items / data / data.items。"""
    rows = data
    if isinstance(data, dict):
        rows = data.get("items") or data.get("data") or data.get("list") or []
        if isinstance(rows, dict):
            rows = rows.get("items") or rows.get("list") or []
    if not isinstance(rows, list):
        return []
    out = []
    for x in rows:
        if isinstance(x, str):
            t = x
        elif isinstance(x, dict):
            t = (x.get("title") or x.get("name") or x.get("query")
                 or x.get("word") or x.get("desc") or "")
        else:
            t = ""
        t = str(t).strip()
        if t:
            out.append(t)
    return out


async def _fetch_zhihu_titles() -> list:
    """尽力抓一次真实知乎热榜；拿不到就返回空，交给下面两层兜底。

    公共聚合站会限流，所以每跳只给 2 秒、整体最多 4.5 秒；请求失败不算错误，
    更不能让首屏或「换一批」卡在转圈上。要走代理的机器先试代理再试直连。
    """
    import httpx

    custom = str(os.environ.get("TOPIC_HOT_API") or "").strip()
    urls = ([custom] if custom else []) + [
        "https://newsnow.busiyi.world/api/s?id=zhihu",
        "https://api-hot.imsyy.top/zhihu",
        "https://api.vvhan.com/api/hotlist/zhihuHot",
    ]
    has_proxy = bool(os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY"))
    # 直连优先。实测本机代理转发要多花 4 秒，先走代理会把整段超时吃光。
    modes = (False, True) if has_proxy else (False,)

    async def probe():
        for trust_env in modes:
            for url in urls:
                if not url.startswith(("http://", "https://")):
                    continue
                try:
                    async with httpx.AsyncClient(
                        trust_env=trust_env, timeout=2.6, follow_redirects=True,
                        headers={"User-Agent": _REC_UA, "Accept": "application/json"},
                    ) as c:
                        r = await c.get(url)
                    if r.status_code != 200:
                        continue
                    titles = _hot_titles_from_json(r.json())
                    if titles:
                        return titles
                except Exception:
                    continue
        return []

    try:
        return await asyncio.wait_for(probe(), timeout=5)
    except Exception:
        return []


async def _ensure_aihot_hot():
    """推荐话题可能比左栏热点卡片先到，这里自己补一次，别让第 2 层永远落空。"""
    if _AIHOT_HOT.get("items"):
        return
    try:
        items = _aihot_slim(await _aihot_json("/hot-topics"))
        if items:
            await _aihot_apply_trends(items)
            _AIHOT_HOT.update({"at": time.time(), "items": items, "err": ""})
    except Exception:
        pass


def _rec_from_hotv(rows: list) -> list:
    """把每日热榜的详情条目转成推荐话题（用户 2026-11-26 定）。

    推荐池只有这一个来源：每日热榜弹窗里那份榜单。不掺知乎、不掺 AIHOT、
    不掺内置题库——列表里出现的每一条，打开「每日热榜」都能在同一天榜单里找到。
    标题原样用（只压空白、剥掉「你怎么看」这类空问句），不套讨论角度模板，
    否则点了填进选题框的句子和详情页看到的对不上。
    """
    out, seen = [], set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        text = re.sub(r"\s+", " ", str(r.get("title") or "")).strip()
        text = _TOPIC_FILLER.sub("", text).strip().rstrip("，,、：:？? ")
        if len(text) < 6 or text in seen or _TOPIC_BAD.search(text):
            continue
        seen.add(text)
        platform = str(r.get("platform") or "").strip()
        hot = str(r.get("hot") or "").strip()
        rank = r.get("rank") or 0
        bits = [x for x in (platform,
                            ("第 %s 位" % rank) if rank else "",
                            ("热度 " + hot) if hot else "") if x]
        out.append({
            "id": "t" + hashlib.md5((platform + text).encode("utf-8", "replace")).hexdigest()[:10],
            "text": text[:80],
            "tag": platform,
            "why": " · ".join(bits) or "每日热榜",
            "url": str(r.get("url") or ""),
        })
    return out


@app.get("/api/topics/recommend")
async def api_topics_recommend(fresh: int = 0):
    """推荐话题：只从每日热榜里随机抽，前端每次露 3 条、点「下一批」本地翻。

    只读本地热榜快照，不为这一栏单独联网；快照一条都没有时才由 _hotv_get
    兜底抓一次（首次安装），或者用户点「下一批」重试时带 fresh=1 才真去抓。
    """
    view = await _hotv_get(bool(fresh))
    rows = (view.get("byDate") or {}).get(view.get("today") or "") or []
    stamp = "%s|%s" % (view.get("today") or "", view.get("fetchedAt") or "")
    now = time.time()
    if (not fresh and _REC_CACHE["items"] and _REC_CACHE.get("stamp") == stamp
            and now - _REC_CACHE["at"] < _REC_TTL):
        return JSONResponse({"ok": True, "stale": view.get("stale"), "at": _REC_CACHE["at"],
                             "items": _REC_CACHE["items"], "source": "每日热榜",
                             "live": False, "fetchedAt": view.get("fetchedAt") or ""})
    items = _rec_from_hotv(rows)
    _REC_CACHE.update({"at": now, "items": items, "source": "每日热榜",
                       "stamp": stamp, "live": False})
    return JSONResponse({"ok": True, "stale": view.get("stale"), "at": now, "items": items,
                         "source": "每日热榜", "live": False,
                         "fetchedAt": view.get("fetchedAt") or "",
                         "error": view.get("error") or ""})


# ---------------- 多平台热点榜（1.1.37）----------------
# 弹窗只读展示各平台热榜标题，每条再挂一个能直接写进选题框的讨论切口。
# 公开聚合站会限流，抓不到的平台不空白也不造假：明确标成「平台向 · 加工题」。
_HB_TTL = 600
_HB_CACHE: dict = {"at": 0.0, "data": None}
_HB_PLATFORMS = (
    ("zhihu",    "知乎",     ("https://newsnow.busiyi.world/api/s?id=zhihu",)),
    ("xhs",      "小红书",   ()),
    ("douyin",   "抖音",     ("https://newsnow.busiyi.world/api/s?id=douyin",
                              "https://60s.viki.moe/v2/douyin")),
    ("toutiao",  "今日头条", ("https://newsnow.busiyi.world/api/s?id=toutiao",)),
    ("kuaishou", "快手",     ()),
    ("weibo",    "微博",     ("https://newsnow.busiyi.world/api/s?id=weibo",
                              "https://60s.viki.moe/v2/weibo")),
    ("bilibili", "B 站",     ("https://newsnow.busiyi.world/api/s?id=bilibili",)),
)
_HB_NOTE = ("实时榜来自公开聚合站，缓存 10 分钟。带黄点的平台没有稳定公开热榜源，"
            "显示按该平台调性加工的讨论题，不冒充实时；"
            "可用 TOPIC_HOT_API_<平台 KEY> 环境变量接自己的源。")

# 弹窗里的热榜什么题材都有：油价、球赛、辟谣、社会新闻。
# _HOT_ANGLES 是给 AI 办公类热点写的，套到「油价下调」上会变成
# 「团队里哪件重复劳动可以删掉」这种不通顺的句子。这里只用对任何题材都成立的
# 事实核查 / 信息组织角度，依旧带数字、带可动手验证的动作。
_HB_ANGLES = (
    ("{t}：这条里哪 2 个数字最该先核实？先把能查到的来源列出来再下结论", "逼出具体数字和可查来源"),
    ("围绕「{t}」，把已确认的事实和还没证实的说法分成两栏，哪一栏更容易漏", "两栏对照能当场做"),
    ("{t}：只给 30 秒讲清这件事，你会保留哪个数字、砍掉哪句背景", "有限时间逼出取舍"),
    ("同一条「{t}」，写给客户看和发给同行看，哪 2 处信息顺序必须换", "同一事实两种写法"),
    ("拿「{t}」练一次提示词：怎么让 AI 只复述可核实的事实，不自己补细节", "有可复制的提示词做法"),
    ("{t}：先别急着转发，把信息源、时间线、原始出处这 3 类公开数据查一遍", "3 类公开数据可复核"),
)


def _hb_angle(title: str):
    """给一条任意题材的热榜标题挑通用讨论角度；标题带情绪词就只展示原题。"""
    # 太短的榜单词（例如「白小纯成绩」）本身没给足事实，只展示原题
    if len(title) < 8 or _TOPIC_BAD.search(title):
        return None
    key = hashlib.md5(title.encode("utf-8", "replace")).digest()[0]
    tpl, why = _HB_ANGLES[key % len(_HB_ANGLES)]
    text = tpl.format(t=_topic_clean(title))
    if not _topic_ok(text):
        return None
    return text, why

# 缺源平台的内置讨论题。依旧守干货闸门：具体数字 / 可复现动作 + 一个能站队的两难，
# 不写「真正厉害的人」「你怎么看」这类空句。
_HB_CURATED = {
    "xhs": (
        ("把一篇 1200 字长文拆成 9 张贴图，先写小标题和先配图各做一版，哪版返工少", "两版流程能照着复跑"),
        ("同一套封面换 3 种标题字号，收藏率差多少？我记了 10 篇笔记的数字", "有样本量有可查的数字"),
        ("笔记发布 2 小时后改标题，和一开始多花 20 分钟想标题，哪种更划算", "时间成本能当场算清"),
        ("用 AI 生成 20 个标题，最后能直接发的只有 3 个，剩下 17 个卡在同一类问题上", "把转化率摆到台面上"),
        ("口播稿压到每句 18 字以内，念着顺了但少了几条信息，这个取舍怎么算", "给了具体数字也留了争议"),
        ("笔记放 3 张步骤截图和放 1 张长图，评论区问的问题差在哪？我翻了 60 条评论", "有可复核的评论区样本"),
    ),
    "kuaishou": (
        ("同一条 45 秒口播，开头先报结论还是先摆现场，完播率差多少？两版各发 3 天", "两版对照能复跑"),
        ("把 3 分钟长视频剪成 6 条切片，哪条留住了来问做法的人？我按评论数排了一遍", "给出可数的判断口径"),
        ("字幕每行 12 字和 20 字，念起来都顺，评论区问的细节却不一样，差在哪", "把体感问题拆成变量"),
        ("拍同一套操作，固定机位一遍过和分 5 个镜头剪，返工时间我记了两天", "工时账能自己核对"),
        ("视频里报一个能查到的数字，比说效果好带来多少认真提问？我数了 4 条视频", "把虚的形容词换成计数"),
        ("把评论区问得最多的 3 个问题做成下一条，和不看评论直接拍，数据差在哪", "正反两种做法都有话说"),
    ),
}


def _hb_hot(v) -> str:
    """热度值统一成人能读的短串；上游没给就留空，不编数字。"""
    s = str(v or "").strip()
    if not s:
        return ""
    try:
        n = float(s)
        if n >= 100000000:
            return "%.1f 亿" % (n / 100000000)
        if n >= 10000:
            return "%.1f 万" % (n / 10000)
        return str(int(n))
    except Exception:
        return s[:12]


def _hot_board_rows(data) -> list:
    """兼容 NewsNow(items) / 60s(data) / vvhan(data) 三种壳，留标题、热度、链接、摘要。"""
    rows = data
    if isinstance(data, dict):
        rows = data.get("items") or data.get("data") or data.get("list") or []
        if isinstance(rows, dict):
            rows = rows.get("items") or rows.get("data") or rows.get("list") or []
    if not isinstance(rows, list):
        return []
    out = []
    for x in rows:
        if isinstance(x, str):
            t, hot, url, desc = x, "", "", ""
        elif isinstance(x, dict):
            t = str(x.get("title") or x.get("name") or x.get("word")
                    or x.get("query") or x.get("desc") or "")
            hot = _hb_hot(x.get("hot_value") or x.get("hot") or x.get("hotValue")
                          or x.get("heat") or "")
            url = str(x.get("url") or x.get("link") or x.get("mobileUrl") or "")
            # 个别源会在 desc/content/summary 里直接带一句话摘要，尽量抓出来当「内容」
            desc = str(x.get("desc") or x.get("content") or x.get("summary")
                       or x.get("brief") or x.get("description") or x.get("digest") or "")
        else:
            continue
        t = re.sub(r"\s+", " ", t).strip()[:80]
        if t:
            d = re.sub(r"\s+", " ", desc).strip()
            # 摘要和标题重复就没必要单独显示了
            out.append({"title": t, "hot": hot, "url": url[:300],
                        "desc": (d[:200] if (d and d != t) else "")})
    return out[:30]


def _hot_board_items(rows: list, name: str, status: str) -> list:
    """实时标题原样展示；能过闸门才套讨论角度，套不上就只给原题。"""
    out = []
    for i, r in enumerate(rows[:12], 1):
        title = str(r.get("title") or "")
        made = _hb_angle(title) if status == "live" else None
        if made:
            text, why, angle = made[0], made[1], True
        else:
            text, why, angle = title, "原始热榜标题，未套讨论角度", False
        out.append({"rank": i, "title": title, "hot": str(r.get("hot") or ""),
                    "url": str(r.get("url") or ""), "desc": str(r.get("desc") or ""),
                    "text": text, "why": why,
                    "angle": angle, "status": status})
    return out


def _hb_curated(key: str, name: str) -> list:
    """缺源 / 断线时的平台向常青题，status 一律 curated，界面不冒充实时。"""
    pool = list(_HB_CURATED.get(key) or ())
    if not pool:
        ev = _evergreen_topics()
        want = "小红书向" if key == "xhs" else "知乎向"
        # 调性看 kind；对外不带任何来源标签（见 _evergreen_topics）
        ev = ([x for x in ev if x.get("kind") == want]
              + [x for x in ev if x.get("kind") != want])
        pool = [(x["text"], x["why"]) for x in ev[:8]]
    return [{"rank": i + 1, "title": t, "text": t, "why": w, "angle": True,
             "status": "curated", "hot": "", "url": ""}
            for i, (t, w) in enumerate(pool)]


async def _hb_fetch_all(specs: list) -> list:
    """多平台共用一个连接池并发抓。

    实测：七个平台各建一个 AsyncClient 会互相拖到 10 秒以上、全部超时；
    共用一个 client 时同域名 5 个平台 3.4 秒全回来。所以这里按「轮」抓，
    直连一轮，失败的才用代理补一轮，任何一轮超时都只丢弃没回来的那几个。
    """
    import httpx

    has_proxy = bool(os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY"))
    headers = {"User-Agent": _REC_UA, "Accept": "application/json"}
    limits = httpx.Limits(max_connections=8, max_keepalive_connections=8)
    result = [[] for _ in specs]

    async def one_round(trust_env: bool, idxs: list, budget: float):
        if not idxs:
            return
        async with httpx.AsyncClient(
            trust_env=trust_env, timeout=3.0, follow_redirects=True,
            headers=headers, limits=limits,
        ) as c:
            async def one(i: int):
                for url in specs[i]:
                    if not str(url).startswith(("http://", "https://")):
                        continue
                    try:
                        r = await c.get(str(url))
                        if r.status_code == 200:
                            rows = _hot_board_rows(r.json())
                            if rows:
                                return i, rows
                    except Exception:
                        continue
                return i, []

            tasks = [asyncio.create_task(one(i)) for i in idxs]
            try:
                done, pending = await asyncio.wait(tasks, timeout=budget)
                for t in pending:
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                for t in done:
                    try:
                        i, rows = t.result()
                    except Exception:
                        continue
                    if rows:
                        result[i] = rows
            except Exception:
                for t in tasks:
                    t.cancel()

    await one_round(False, list(range(len(specs))), 4.2)
    if has_proxy:
        # 没有配置源的平台（小红书 / 快手）不用再开一轮空请求
        await one_round(True, [i for i, r in enumerate(result) if not r and specs[i]], 4.0)
    return result


@app.get("/api/topics/platforms")
async def api_topics_platforms(fresh: int = 0):
    """多平台热点榜：并发抓各平台，缓存十分钟；切页签在前端本地做。"""
    now = time.time()
    ttl = _HB_CACHE.get("ttl", _HB_TTL)
    if (not fresh and _HB_CACHE["data"]
            and now - _HB_CACHE["at"] < ttl):
        return JSONResponse({"ok": True, "stale": False, "at": _HB_CACHE["at"],
                             "note": _HB_NOTE, "platforms": _HB_CACHE["data"]})

    specs = []
    for key, _name, urls in _HB_PLATFORMS:
        custom = str(os.environ.get("TOPIC_HOT_API_" + key.upper()) or "").strip()
        specs.append(((custom,) if custom else ()) + tuple(urls))
    try:
        got = await _hb_fetch_all(specs)
    except Exception:
        got = [[] for _ in _HB_PLATFORMS]

    prev = {p["key"]: p for p in (_HB_CACHE["data"] or [])}
    platforms = []
    for (key, name, _urls), rows in zip(_HB_PLATFORMS, got):
        if rows:
            items, status, updated = _hot_board_items(rows, name, "live"), "live", now
        elif prev.get(key, {}).get("status") == "live":
            # 单次限流别让页签突然从「实时」掉成「加工题」，沿用上一次真数据
            old = prev[key]
            items, status, updated = old["items"], "live", old.get("updated") or now
        else:
            items, status, updated = _hb_curated(key, name), "curated", 0
        platforms.append({"key": key, "name": name, "status": status,
                          "updated": updated, "count": len(items),
                          "items": items})
    if platforms:
        live_n = sum(1 for p in platforms if p["status"] == "live")
        # 几乎全没抓到时别缓存十分钟，给下次打开留一次快速重试
        _HB_CACHE.update({"at": now, "data": platforms,
                          "ttl": _HB_TTL if live_n >= 3 else 90})
    elif _HB_CACHE["data"]:
        return JSONResponse({"ok": True, "stale": True, "at": _HB_CACHE["at"],
                             "note": _HB_NOTE, "platforms": _HB_CACHE["data"]})
    return JSONResponse({"ok": True, "stale": False, "at": now,
                         "note": _HB_NOTE, "platforms": platforms})


# ---------------- 每日热榜（2026-11-26）----------------
# 用户要求「全平台热点」换成成稿台第一个「热榜」的同款数据，同时强调两个工作台独立：
# 所以把成稿台自建的抓取脚本复制进本插件（server/trends/），运行时不读、不依赖
# dsh-wechat-studio 的安装状态；快照写自己的 <DSH_HOME>/image-workbench/trends/hot.json。
# 榜单口径（8 个平台、热度、信源、摘要、7 天）与成稿台一致，但两边数据各存各的。
_DSH_HOME = Path(os.environ.get("DSH_HOME") or str(Path.home() / ".dsh"))
_HOTV_ROOT = _DSH_HOME / "image-workbench"
_HOTV_FILE = _HOTV_ROOT / "trends" / "hot.json"
_HOTV_JS = Path(__file__).resolve().parent / "trends" / "trends.js"
_HOTV_JS_FILES = ("trends.js", "fs-json.js", "wechat-article.js")
_HOTV_TTL = 6 * 3600          # 只用来提示「快照偏旧」，不再触发自动抓取
_HOTV_LOCK = asyncio.Lock()
_HOTV_PLATFORMS = ("今日头条", "百度", "抖音", "微博", "知乎", "B站", "AI 热点", "AI 资讯")
# 进程内缓存：按 (mtime, size) 失效。打开弹窗只读快照，不再每次读盘 + 解析 200 条。
_HOTV_CACHE = {"key": None, "data": None}


def _hotv_read():
    try:
        st = _HOTV_FILE.stat()
        key = (st.st_mtime_ns, st.st_size)
        if _HOTV_CACHE["key"] == key and _HOTV_CACHE["data"] is not None:
            return _HOTV_CACHE["data"]
        data = json.loads(_HOTV_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        _HOTV_CACHE["key"] = key
        _HOTV_CACHE["data"] = data
        return data
    except Exception:
        return None


def _hotv_age(stamp):
    """快照距现在多少秒；时间戳解析不了返回 -1（前端显示「时间未知」）。"""
    try:
        at = datetime.strptime(str(stamp or ""), "%Y-%m-%d %H:%M")
        return int(max(0.0, time.time() - at.timestamp()))
    except Exception:
        return -1


def _hotv_view(snap):
    """和成稿台 hotView() 同形：前端拿到的字段与它自己画热榜时一致。"""
    by_date = (snap or {}).get("byDate") or {}
    dates = sorted(by_date)
    today = datetime.now().strftime("%Y-%m-%d")
    latest = today if today in by_date else (dates[-1] if dates else "")
    fetched = (snap or {}).get("updatedAt") or ""
    age = _hotv_age(fetched)
    return {"ok": True, "today": latest, "dates": dates,
            "platforms": list(_HOTV_PLATFORMS),
            "fetchedAt": fetched, "ageSeconds": age,
            "old": age < 0 or age > _HOTV_TTL,
            "byDate": by_date, "sources": (snap or {}).get("sources") or []}


def _hotv_empty(view):
    """本地连一条快照都没有（首次安装 / 文件被删）才需要兜底抓一次。"""
    if not view or not view.get("today"):
        return True
    return not ((view.get("byDate") or {}).get(view["today"]) or [])


def _find_node() -> str:
    """找跑热榜脚本用的 node：宿主注入 → PATH → WorkBuddy 运行时 → 常见安装位置。

    新装电脑常见两种坑：node 不在系统 PATH；或只装了 DSH 没有 WorkBuddy。
    host.js 启动后端时会把宿主自己的 process.execPath 注入 DSH_IMAGE_NODE，
    这是最可靠的一条——DSH 能跑插件就必然自带 JS 运行时，不依赖用户配 PATH。
    """
    injected = (os.environ.get("DSH_IMAGE_NODE") or "").strip()
    if injected and Path(injected).is_file():
        return injected
    n = shutil.which("node")
    if n:
        return n
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    bases = [home / ".workbuddy" / "binaries" / "node" / "versions"]
    dsh_home = os.environ.get("DSH_HOME")
    if dsh_home:
        bases.append(Path(dsh_home).parent / ".workbuddy" / "binaries" / "node" / "versions")
    cands: list[Path] = []
    for base in bases:
        if base.is_dir():
            for pat in ("*/node.exe", "*/node"):
                try:
                    cands.extend(sorted(base.glob(pat), reverse=True))
                except OSError:
                    pass
    for pf in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if pf:
            p = Path(pf) / "nodejs" / "node.exe"
            if p.is_file():
                cands.append(p)
    for p in cands:
        if p.is_file():
            return str(p)
    return ""


def _hotv_js() -> Path:
    """热榜脚本路径：运行时副本优先，缺了就从真实插件包拷回来（自愈）。

    1.1.127 把 server/trends 加进升级白名单，但升级链路任何一环没写进运行时
    目录，后端就只剩一个固定路径可找，报错后再也不会去别处看。新电脑从旧版
    一路升上来最容易踩这个坑。这里在每次抓取前兜一次底：包本体带这三个脚本，
    拷回运行时目录后照常走原路径，下次就不用再找。拷贝失败也不吞掉原始错误。
    """
    if _HOTV_JS.is_file():
        return _HOTV_JS
    for pkg in _pkg_dirs():
        src = pkg / "server" / "trends"
        if not (src / "trends.js").is_file():
            continue
        try:
            _HOTV_JS.parent.mkdir(parents=True, exist_ok=True)
            for name in _HOTV_JS_FILES:
                s = src / name
                if s.is_file():
                    shutil.copyfile(s, _HOTV_JS.parent / name)
            print(f"[热榜] 运行时脚本缺失，已从插件包补齐：{pkg}")
            return _HOTV_JS
        except OSError as exc:
            print(f"[热榜] 从插件包补脚本失败（{pkg}）：{exc}")
    return _HOTV_JS


async def _hotv_ensure_js() -> Path:
    """热榜脚本最后兜底：本机任何副本都没有时，直接从 CDN 把三个脚本拉回来。

    为什么要这一层：_hotv_js 的自愈靠「从插件包目录拷回」，但有的宿主结构是
    运行时 = 包目录（app.py 直接跑在包的 server/ 里），包目录会被 _pkg_dirs 的
    去重排除；安装器若没把 server/trends 子目录拷出来（2026-11-30 新电脑实际
    踩到），本机就一份副本都没有，报错后再也起不来。npm 包里始终自带这三个
    脚本，联网就能从 jsdelivr / unpkg 拉回，写进运行时后照常走原路径。
    """
    js = _hotv_js()
    if js.is_file():
        return js
    ver = VERSION
    if not ver or ver == "unknown":
        return js
    try:
        import httpx

        sem = asyncio.Semaphore(3)
        async with httpx.AsyncClient(trust_env=False, timeout=20, follow_redirects=True) as c:
            blobs = await asyncio.gather(*[
                _fetch_one_file(c, ver, "server/trends/" + name, sem)
                for name in _HOTV_JS_FILES])
        # CDN 偶尔回一份 200 的错误页：脚本都是 ES module，拿「有 export」当最低校验
        if not all(b and b"export" in b for b in blobs):
            print("[热榜] CDN 补脚本没拿全（可能版本还没同步到 CDN），放弃写入")
            return js
        _HOTV_JS.parent.mkdir(parents=True, exist_ok=True)
        for name, raw in zip(_HOTV_JS_FILES, blobs):
            (_HOTV_JS.parent / name).write_bytes(raw)
        print(f"[热榜] 运行时脚本缺失，已从 CDN（v{ver}）补齐")
    except Exception as exc:
        print(f"[热榜] 从 CDN 补脚本失败：{type(exc).__name__}: {exc}")
    return js


async def _hotv_refresh(force: bool):
    """调用本插件自带的数据层抓热榜；脚本自己写 hot.json，这里只读返回的视图。"""
    async with _HOTV_LOCK:
        js = await _hotv_ensure_js()
        if not js.is_file():
            raise RuntimeError("找不到自带热榜数据层：" + str(js))
        node = _find_node()
        if not node:
            raise RuntimeError("本机找不到 node（PATH / 宿主运行时 / WorkBuddy 目录都没有），无法抓取热榜")
        call = "m.refreshHotFor(root)" if force else "m.hotViewFor(root)"
        script = (
            "import { pathToFileURL } from 'node:url';\n"
            "const m = await import(pathToFileURL(" + json.dumps(js.as_posix()) + ").href);\n"
            "const root = " + json.dumps(_HOTV_ROOT.as_posix()) + ";\n"
            "await " + call + ";\n"
        )
        # DSH 宿主的 execPath 可能是 Electron 主程序，要带 ELECTRON_RUN_AS_NODE
        # 才会按 node 解释脚本；纯 node.exe 加上这个变量也无害。
        node_env = os.environ.copy()
        node_env["ELECTRON_RUN_AS_NODE"] = "1"
        try:
            proc = await asyncio.to_thread(
                lambda: subprocess.run([node, "--input-type=module", "-e", script],
                                       capture_output=True, text=True, timeout=90,
                                       env=node_env, cwd=str(_DSH_HOME)))
        except subprocess.TimeoutExpired:
            raise RuntimeError("抓取超时（超过 90 秒）")
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "抓取脚本退出失败").strip()[:180])
        # 脚本已经把最新快照原子写进 hot.json；以落盘结果为准，不依赖 stdout 回传。
        _HOTV_CACHE["key"] = None      # 文件刚被重写，强制下一次重新读
        _HOTV_CACHE["data"] = None
        snap = _hotv_read()
        if not snap:
            raise RuntimeError("抓取完成后没读到热榜快照")
        return _hotv_view(snap)


async def _hotv_get(refresh: bool = False):
    """读每日热榜。

    只有 refresh=True（手动点「抓一次热榜」）才联网。打开弹窗、重启插件、
    超过 6 小时，一律只读本地快照——用户明确要求不要每次启动拉一次。
    唯一的例外：本地一条快照都没有（首次安装 / 文件被删），这时抓一次兜底，
    否则界面全空没法用；之后就一直用缓存，除非用户自己点抓取。
    """
    snap = _hotv_read()
    cached = _hotv_view(snap) if snap else None
    if refresh or not cached or _hotv_empty(cached):
        try:
            view = await _hotv_refresh(True)
            view.update({"ok": True, "stale": False, "refreshed": True, "cached": False})
            return view
        except Exception as exc:
            if cached and cached.get("today"):
                cached.update({"ok": True, "stale": True, "refreshed": False,
                               "cached": True, "error": str(exc)[:200]})
                return cached
            return {"ok": False, "error": str(exc)[:200], "stale": True, "cached": False}
    cached.update({"ok": True, "stale": False, "refreshed": False, "cached": True})
    return cached


@app.get("/api/trends/hot")
async def api_trends_hot(refresh: int = 0):
    """每日热榜：默认只读本地快照（不联网），?refresh=1 才顺带抓一次。"""
    data = await _hotv_get(bool(refresh))
    return JSONResponse(data, status_code=200 if data.get("ok") else 502)


@app.post("/api/trends/hot/refresh")
async def api_trends_hot_refresh():
    """手动抓一次最新热榜；由本插件自带的 trends.js 落盘，失败时保留旧快照。"""
    data = await _hotv_get(True)
    return JSONResponse(data, status_code=200 if data.get("ok") else 502)


class HotFactsRequest(BaseModel):
    title: str = Field(default="", max_length=200)
    url: str | None = Field(default=None, max_length=2000)
    platform: str | None = Field(default=None, max_length=40)


@app.post("/api/hot/facts")
async def api_hot_facts(req: HotFactsRequest):
    """给一条热榜选题取证：先抓原文，抓不到就按标题检索新闻，都没有就明说没有。

    点「用作选题」时调一次，结果缓存在进程里；写稿时按 id 取回同一份资料，
    所以要么这篇有依据，要么提示词里明确写了「不许编数字」，不会含糊过去。
    """
    title = (req.title or "").strip()
    if not title:
        raise HTTPException(400, "缺少热点标题")
    key = hot_facts.key_of(title, req.url or "")
    data = hot_facts.cached(key)
    if data is None:
        try:
            data = await hot_facts.build(title, req.url or "", req.platform or "")
        except Exception as e:
            raise HTTPException(502, ("取资料失败：" + (str(e) or "未知错误"))[:120])
    digest = str(data.get("digest") or "")
    return {
        "ok": True,
        "id": key,
        "level": data.get("level") or "none",
        "title": data.get("title") or title,
        "chars": int(data.get("chars") or 0),
        "sources": data.get("sources") or [],
        "preview": re.sub(r"\s+", " ", digest)[:120],
    }


_SAMPLES_CACHE = {"at": 0.0, "data": None}


def _sample_progress() -> dict:
    """数一遍缩略图准备到哪了。

    首次安装时 repo_images 是空的（这 500 多张图不进发布包），插件在后台慢慢补。
    前端拿这个数字决定要不要在顶部提示条里说一句「先看到渐变占位是正常的」，
    补完自动撤掉，不做成永久横幅。
    """
    expected = have = 0
    for key in ("styles", "layouts", "colors"):
        for item in CATALOG.get(key) or []:
            # catalog 里写成 images/individual/...，落到磁盘时去掉 images/ 前缀，
            # 和前端 imgUrl() 的拼法、/img 路由的取法保持一致，否则永远数成 0 张。
            rel = re.sub(r"^images/", "", str((item or {}).get("img") or "").strip())
            if not rel:
                continue
            expected += 1
            if (REPO_IMAGES / rel).is_file():
                have += 1
    return {
        "total": expected,
        "have": have,
        "missing": expected - have,
        "ready": expected == 0 or have >= expected,
    }


@app.get("/api/samples")
async def api_samples(fresh: int = 0):
    """缩略图同步进度（只读）。补图是后台进行的，这里只报数。"""
    now = time.time()
    cached = _SAMPLES_CACHE["data"]
    if cached is not None and not fresh and now - _SAMPLES_CACHE["at"] < 10:
        return JSONResponse(cached)
    data = await run_in_threadpool(_sample_progress)
    _SAMPLES_CACHE["at"] = now
    _SAMPLES_CACHE["data"] = data
    return JSONResponse(data)


@app.get("/api/pool")
async def api_pool():
    # 前端每 10 秒轮询一次，顺手在这里做离线自愈：号池后起也能自己从「离线」翻成在线
    await POOL.ensure_online()
    return JSONResponse(POOL.snapshot())


@app.post("/api/pool/refresh")
async def api_pool_refresh():
    await POOL.refresh_env_ids()
    return JSONResponse(POOL.snapshot())


# 并行数：默认 3，可调，上限 = 可用账号数。调完立即生效（不重启）
class WorkersBody(BaseModel):
    workers: int = 0


@app.post("/api/pool/workers")
async def api_pool_workers(body: WorkersBody):
    res = await POOL.set_workers(body.workers)
    # 带一份最新快照回去，前端不用再等下一轮轮询
    res["snapshot"] = {"workers": POOL.workers, "workers_max": POOL.workers_cap(),
                       "queued": POOL.snapshot()["queued"]}
    return JSONResponse(res)


@app.get("/api/pool/fails")
async def api_pool_fails(days: int = 7):
    """账号失败账本：今天每个号失败几次、最近几天各失败几次。

    失败不会让任务中断（自动换号重试），但账必须留痕，用户要能核对。
    """
    days = max(1, min(30, int(days or 7)))
    try:
        ledger = json.loads(pool_mod.FAIL_LEDGER.read_text(encoding="utf-8"))
    except Exception:
        ledger = {}
    all_days = ledger.get("days") or {}
    last = ledger.get("last") or {}
    order = sorted(all_days.keys(), reverse=True)[:days]
    rows = []
    for email, n in sorted((all_days.get(time.strftime("%Y-%m-%d")) or {}).items(),
                           key=lambda kv: -int(kv[1])):
        info = last.get(email) or {}
        rows.append({"account": pool_mod.mask_email(email) if "@" in email else "未知账号",
                     "account_email": email, "today": int(n),
                     "error": str(info.get("error") or ""), "at": int(info.get("at") or 0)})
    return JSONResponse({
        "today": time.strftime("%Y-%m-%d"),
        "items": rows,
        "total_today": sum(int(v) for v in (all_days.get(time.strftime("%Y-%m-%d")) or {}).values()),
        "recent": [{"day": d, "total": sum(int(v) for v in (all_days.get(d) or {}).values())}
                   for d in order],
    })


@app.post("/api/pool/reset")
async def api_pool_reset():
    POOL.reset_statuses()
    await POOL.refresh_env_ids()
    return JSONResponse(POOL.snapshot())


# ---------- 号池管理（「接口与号池」面板里用） ----------
@app.get("/api/pool/panel")
async def api_pool_panel():
    return JSONResponse(await pool_admin.panel())


@app.post("/api/pool/accounts/import")
async def api_pool_import(body: dict):
    res = await pool_admin.import_accounts(str(body.get("text") or ""))
    if res.get("ok"):
        # 新号立刻进轮转：页头和监控不用等下一轮后台同步
        await POOL.refresh_accounts(force=True)
    pool_mod.log(f"号池导入：{res.get('added', 0)} 个新增 / {res.get('skipped', 0)} 个已存在")
    return JSONResponse(res)


@app.post("/api/pool/accounts/delete")
async def api_pool_delete(body: dict):
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not ids:
        raise HTTPException(400, "没选中账号")
    res = await pool_admin.delete_accounts([str(i) for i in ids])
    if res.get("ok"):
        await POOL.refresh_accounts(force=True)
    return JSONResponse(res)


@app.post("/api/pool/accounts/status")
async def api_pool_account_status(body: dict):
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not ids:
        raise HTTPException(400, "没选中账号")
    res = await pool_admin.set_status([str(i) for i in ids], bool(body.get("disabled")))
    if res.get("ok"):
        await POOL.refresh_accounts(force=True)
    return JSONResponse(res)


@app.post("/api/pool/key/ensure")
async def api_pool_key(body: dict | None = None):
    """取（或新建）一把号池用户 Key，供本页复制出去接别的工具。"""
    body = body or {}
    return JSONResponse(await pool_admin.ensure_key(force_new=bool(body.get("new"))))


# ---------- 号池出口代理（受限网络必填，默认直连） ----------
@app.get("/api/pool/proxy")
async def api_pool_proxy():
    """读取本机号池的出口代理配置（admin 透传，浏览器不碰 key）。"""
    res = await pool_admin.get_pool_proxy()
    # 顺带回传工作台侧记录的「自动探测」标记，让前端区分手动/自动
    try:
        home = pool_service.view()["home"]
        res["proxy_auto_url"] = pool_service._read_state(home).get("proxy_auto_url") or ""
    except Exception:
        res["proxy_auto_url"] = ""
    return JSONResponse(res)


@app.get("/api/pool/egress")
async def api_pool_egress(fresh: int = 0):
    """探测当前设备实际可用的出口代理（只读，不改号池配置）。

    生图必须过代理，所以面板里这一栏永远展示本机真实情况：换电脑、换代理
    端口，反显的值跟着变，不会停在某个写死的地址上。
    """
    try:
        data = await asyncio.to_thread(
            pool_service.detect_egress, 0 if fresh else 20.0)
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)[:160]})
    return JSONResponse(data)


@app.post("/api/pool/proxy")
async def api_pool_proxy_save(body: dict):
    """保存本机号池的出口代理配置。默认直连；受限网络由用户填自己的代理。"""
    return JSONResponse(await pool_admin.set_pool_proxy(body or {}))


@app.post("/api/pool/proxy/test")
async def api_pool_proxy_test(body: dict):
    """用号池已保存的代理测连通性。"""
    return JSONResponse(await pool_admin.test_pool_proxy(str((body or {}).get("url", ""))))


@app.post("/api/pool/accounts/refresh")
async def api_pool_accounts_refresh():
    """换出口代理后重算额度：让号池重新拉一遍每个账号的可用次数。"""
    return JSONResponse(await pool_admin.refresh_accounts())


@app.get("/api/pool/accounts/refresh/{progress_id}")
async def api_pool_accounts_refresh_progress(progress_id: str):
    """刷新进度：total / processed / done / status_counts / total_quota。"""
    return JSONResponse(await pool_admin.refresh_progress(progress_id))


# ---------- 工作台自带号池：进程生命周期 ----------
# 这些路由只在「当前接口指向本机号池」时生效；第三方接口与写作台 38650 一律不动。
# 启动 / 停止会等几十秒（首次还要复制运行时），全部丢到线程池，别堵住事件循环。
@app.get("/api/pool/service")
async def api_pool_service():
    return JSONResponse(await run_in_threadpool(pool_service.status))


@app.post("/api/pool/service/start")
async def api_pool_service_start(body: dict | None = None):
    body = body or {}
    res = await run_in_threadpool(pool_service.start, bool(body.get("force")))
    if res.get("ok"):
        await POOL.refresh_accounts(force=True)
    return JSONResponse(res)


@app.post("/api/pool/service/stop")
async def api_pool_service_stop():
    return JSONResponse(await run_in_threadpool(pool_service.stop))


@app.post("/api/pool/service/restart")
async def api_pool_service_restart():
    res = await run_in_threadpool(pool_service.restart)
    if res.get("ok"):
        await POOL.refresh_accounts(force=True)
    return JSONResponse(res)


@app.post("/api/pool/service/auto")
async def api_pool_service_auto(body: dict):
    home = pool_service.view()["home"]
    return JSONResponse(pool_service.set_auto_start(home, bool(body.get("enabled"))))


@app.get("/api/pool/builtin-key")
async def api_pool_builtin_key():
    """内置号池（38651）的用户 Key 状态：与当前出图接口无关。

    号池页的密钥入口固定指向工作台自带的内置池——用户哪怕正用 38650 /
    第三方接口出图，也能先给内置池备好 Key，为切回做准备。
    """
    home = Path.home() / ".dsh" / "chatgpt2api-image"
    key = pool_mod._read_pool_user_key({"pool_dir": str(home)}) or ""
    try:
        svc = pool_service.status({"pool_dir": str(home)})
    except Exception:
        svc = {}
    return JSONResponse({
        "has_key": bool(key),
        "api_key": key,
        "masked": pool_admin.mask_key(key) if key else "",
        "base_url": "http://127.0.0.1:38651/v1",
        "home": str(home),
        "running": bool(svc.get("running")),
        "message": str(svc.get("message") or ""),
    })


@app.post("/api/pool/builtin-key")
async def api_pool_builtin_key_new(body: dict | None = None):
    """给内置号池（38651）确保 / 新签一把用户 Key，同样不随当前出图接口走。

    默认只「确保有」：本地已有就直接返回；body 带 new:true 才真签新 Key
    （老 Key 不删），此时内置池必须在跑，因为 Key 由号池进程签发。
    """
    body = body or {}
    home = Path.home() / ".dsh" / "chatgpt2api-image"
    builtin_url = "http://127.0.0.1:38651/v1"
    if not body.get("new"):
        key = pool_mod._read_pool_user_key({"pool_dir": str(home)}) or ""
        if key:
            return JSONResponse({"ok": True, "created": False, "api_key": key,
                                 "masked": pool_admin.mask_key(key),
                                 "home": str(home), "message": ""})
    bcfg = {"api_base_url": builtin_url, "pool_base_url": builtin_url,
            "pool_dir": str(home), "monitor_mode": "auto"}
    res = await pool_admin.ensure_key(force_new=bool(body.get("new")),
                                      name="生图工作台", cfg=bcfg)
    if not res.get("ok"):
        return JSONResponse({"ok": False, "api_key": "",
                             "message": res.get("message", "生成失败"),
                             "home": str(home)})
    key = str(res.get("key") or "")
    return JSONResponse({"ok": True, "created": bool(res.get("created")),
                         "api_key": key, "masked": pool_admin.mask_key(key),
                         "home": str(home), "message": ""})


@app.post("/api/pool/use-builtin")
async def api_pool_use_builtin():
    """一键切回本工作台自带的内置号池（38651）并启动它。

    典型场景：出图接口曾指向外部号池 / 写作台号池（如 38650），想切回来。
    只动 config.local.json 与内置池的停止标记，不碰外部号池的账号与进程。
    注意必须同时把 api_key 对齐到内置池：只改 base_url 不换 key，会用旧外部
    key 去打内置池的 /v1，结果 401，账号面板照样刷不出内置号。
    """
    home = Path.home() / ".dsh" / "chatgpt2api-image"
    builtin_url = "http://127.0.0.1:38651/v1"
    # 读内置池自带的用户 Key，写进 config，确保接口密钥与内置池对齐。
    # 没有时不能拿 admin key 顶替——admin key 只管 /api 管理接口，拿去打
    # /v1 出图必 401。这里先启动内置池，再用 ensure_key 签一把真正的用户 Key。
    user_key = pool_mod._read_pool_user_key({"pool_dir": str(home)}) or ""
    cfg = {}
    if POOL_CONFIG_FILE.exists():
        try:
            cfg = json.loads(POOL_CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    cfg["api_base_url"] = builtin_url
    cfg["pool_base_url"] = builtin_url
    cfg["api_key"] = user_key
    cfg["pool_dir"] = str(home)
    cfg["monitor_mode"] = "auto"
    # 显示名跟着接口走：不清掉会残留上一个外部池的名字（如 ChatGPT2API号池），
    # 切到内置池后界面还叫旧名，容易和本机外部号池混为一谈。
    cfg["provider_name"] = "内置号池"
    cfg.setdefault("port", 8092)
    try:
        if POOL_CONFIG_FILE.exists():
            shutil.copy2(POOL_CONFIG_FILE, POOL_CONFIG_FILE.with_suffix(".json.bak"))
    except Exception:
        pass
    POOL_CONFIG_FILE.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # 清掉手动停止标记，让内置池能被启动 / 守护自动拉起
    try:
        (home / pool_service.STOP_FLAG).unlink(missing_ok=True)
    except Exception:
        pass
    # 启动内置池（首次建运行时可能要几十秒，丢线程池不堵事件循环）
    res = await run_in_threadpool(pool_service.start)
    if not user_key and res.get("ok", True):
        # 内置池已在跑，补签一把真正的用户 Key 并回写 config（老 Key 不受影响）
        try:
            bcfg = {"api_base_url": builtin_url, "pool_base_url": builtin_url,
                    "pool_dir": str(home), "monitor_mode": "auto"}
            kres = await pool_admin.ensure_key(cfg=bcfg)
            if kres.get("ok") and kres.get("key"):
                user_key = str(kres["key"])
                cfg["api_key"] = user_key
                POOL_CONFIG_FILE.write_text(
                    json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
        except Exception:
            pass
    await POOL.refresh_env_ids()
    await POOL.refresh_accounts(force=True)
    return JSONResponse({
        "ok": bool(res.get("ok", True)),
        "started": bool(res.get("ok", True)),
        "message": res.get("message", ""),
        "config": _cfg_view(),
    })


# ---------- 接口配置历史（用过的号池 / 接口，一键切回来） ----------
# 切接口最容易翻车的是三件套不同步：Base URL 换了、用户 Key 还是上一个池的、
# pool_dir 也没跟着走，/api/accounts 立刻 401。所以档案必须整套管参数一起存，
# 切换时一起恢复，不能只记个地址让用户自己补 Key。
# 档案随 config.local.json 走，明文 Key 只落本机（这个文件本来就不随插件分发），
# 对外视图一律脱敏。图片保存目录、微信推送这些全局设置不跟接口走，不进档案。
PROFILE_KEYS = (
    "api_base_url", "pool_base_url", "pool_dir", "api_key", "provider_name",
    "model_image", "model_text", "supports_edits", "edits_style",
    "image_response_format", "monitor_mode",
)
PROFILE_MAX = 12


def _profile_id(base_url: str) -> str:
    return hashlib.sha1(norm_base_url(str(base_url or "")).encode("utf-8")).hexdigest()[:12]


def _profile_values(cfg: dict) -> dict:
    """从完整配置里抽出接口相关的键；密钥取实际生效值（含号池目录兜底）。"""
    v = {k: cfg.get(k) for k in PROFILE_KEYS if cfg.get(k) is not None}
    try:
        v["api_key"] = provider_cfg(cfg)["api_key"]
    except Exception:
        pass
    base = norm_base_url(str(cfg.get("api_base_url") or cfg.get("pool_base_url") or ""))
    v["api_base_url"] = base
    v["pool_base_url"] = base
    # 手填地址切池时 pool_dir 常常没跟着换（38650 却还指着生图池目录）。
    # 档案里按端口校正一次，避免把这套脏参数固化，日后切回来又 401。
    try:
        from urllib.parse import urlparse
        port = str(urlparse(base).port or "")
        mapped = pool_mod.LOCAL_POOL_PORTS.get(port)
        if mapped:
            d = pool_mod._dsh_home() / mapped
            if (d / "admin-key").exists() or (d / "user-api-keys.json").exists():
                v["pool_dir"] = str(d)
    except Exception:
        pass
    return v


def _profile_name(cfg: dict, v: dict) -> str:
    n = str(cfg.get("provider_name") or "").strip()
    # 旧版默认名「生图接口」和现行「当前接口」都不该当档案名，改成用地址识别
    if n and n not in ("生图接口", "当前接口"):
        return n[:40]
    base = str(v.get("api_base_url") or "")
    try:
        from urllib.parse import urlparse
        return (urlparse(base).netloc or base or "未命名接口")[:40]
    except Exception:
        return (base or "未命名接口")[:40]


def _profiles(cfg: dict) -> list[dict]:
    raw = cfg.get("provider_profiles")
    if not isinstance(raw, list):
        return []
    return [x for x in raw if isinstance(x, dict) and x.get("id") and isinstance(x.get("values"), dict)]


def _upsert_profile(cfg: dict, values: dict | None = None, name: str = "") -> list[dict]:
    """把一套接口配置记进历史；同地址只留一份，最近用过的排最前。"""
    v = dict(values or _profile_values(cfg))
    base = str(v.get("api_base_url") or "").strip()
    if not base:
        return _profiles(cfg)
    pid = _profile_id(base)
    items = _profiles(cfg)
    hit = next((x for x in items if x.get("id") == pid), None)
    now = int(time.time())
    if hit:
        merged = dict(hit.get("values") or {})
        # 空值不覆盖已有值：API Key 留空是「沿用」，别把历史里的 Key 抹掉
        merged.update({k: val for k, val in v.items() if val not in (None, "")})
        hit["values"] = merged
        hit["name"] = name or hit.get("name") or _profile_name(cfg, merged)
        hit["base_url"] = base
        hit["last_used"] = now
        items.remove(hit)
        items.insert(0, hit)
    else:
        items.insert(0, {
            "id": pid, "name": name or _profile_name(cfg, v), "base_url": base,
            "values": v, "last_used": now, "created": now,
        })
    return items[:PROFILE_MAX]


def _seed_profiles(cfg: dict) -> list[dict]:
    """首次启用历史：当前这套 + 本机已知的两个号池端口一次补齐。

    过去没记过档案，但 38650 / 38651 的用户 Key 都在各自数据目录里，
    直接读出来就能让下拉框一开始就有得切，不用用户回去翻旧配置。
    """
    items = _upsert_profile(cfg)
    cur = _active_profile_id(cfg)
    now = int(time.time())
    for port, dirname in pool_mod.LOCAL_POOL_PORTS.items():
        d = pool_mod._dsh_home() / dirname
        if not (d / "user-api-keys.json").exists():
            continue
        base = norm_base_url(f"http://127.0.0.1:{port}/v1")
        pid = _profile_id(base)
        if pid == cur or any(x.get("id") == pid for x in items):
            continue
        seed = {
            "api_base_url": base, "pool_base_url": base, "pool_dir": str(d),
            "provider_name": ("本机外部号池" if port == "38650" else "内置号池"),
            "model_image": str(cfg.get("model_image") or ""),
            "model_text": str(cfg.get("model_text") or "auto"),
            "supports_edits": bool(cfg.get("supports_edits", True)),
            "edits_style": str(cfg.get("edits_style") or "auto"),
            "image_response_format": str(cfg.get("image_response_format") or "auto"),
            "monitor_mode": "pool",
        }
        key = pool_mod._read_pool_user_key(seed)
        if not key:
            continue
        seed["api_key"] = key
        items.append({
            "id": pid, "name": seed["provider_name"], "base_url": base,
            "values": seed, "last_used": 0, "created": now,
        })
    return items[:PROFILE_MAX]


def _profile_view_item(x: dict) -> dict:
    v = x.get("values") or {}
    key = str(v.get("api_key") or "")
    masked = (key[:6] + "***" + key[-4:]) if len(key) > 12 else ("***" if key else "")
    return {
        "id": x.get("id"), "name": x.get("name") or "未命名接口",
        "base_url": x.get("base_url") or "", "last_used": int(x.get("last_used") or 0),
        "api_key_set": bool(key), "api_key_masked": masked,
        "model_image": str(v.get("model_image") or ""),
        "pool_dir": str(v.get("pool_dir") or ""),
    }


def _active_profile_id(cfg: dict) -> str:
    return _profile_id(str(cfg.get("api_base_url") or cfg.get("pool_base_url") or ""))


def _read_cfg_file() -> dict:
    try:
        if POOL_CONFIG_FILE.exists():
            got = json.loads(POOL_CONFIG_FILE.read_text(encoding="utf-8"))
            return got if isinstance(got, dict) else {}
    except Exception:
        pass
    return {}


def _write_cfg_file(cfg: dict) -> None:
    # 覆盖前留一份 .bak：接口档案、推送网关这类配置被误覆盖还能捞回来
    try:
        if POOL_CONFIG_FILE.exists():
            shutil.copy2(POOL_CONFIG_FILE, POOL_CONFIG_FILE.with_suffix(".json.bak"))
    except Exception:
        pass
    POOL_CONFIG_FILE.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------- 接口设置（通用 OpenAI 兼容接口） ----------
def _cfg_view() -> dict:
    """当前接口配置的脱敏视图，绝不回传完整 API Key。"""
    p = provider_cfg()
    pool = (POOL.snapshot().get("pool") or {})
    key = p["api_key"]
    masked = ""
    if key:
        masked = (key[:6] + "***" + key[-4:]) if len(key) > 12 else "***"
    return {
        "app_name": (load_config().get("app_name") or "").strip() or DEFAULT_APP_NAME,
        "app_name_default": DEFAULT_APP_NAME,
        "provider_name": p["name"],
        "base_url": p["base_url"],
        "output_dir": str(out_dir()),
        "output_dir_default": str(OUT_DIR),
        "output_dir_is_default": str(out_dir()) == str(OUT_DIR),
        "model_image": p["model_image"],
        "model_text": p["model_text"],
        "supports_edits": p["supports_edits"],
        "edits_style": p["edits_style"],
        "image_response_format": p["image_format"],
        "monitor_mode": p["monitor_mode"],
        "api_key_set": bool(key),
        "api_key_masked": masked,
        "is_pool": p["is_pool"],
        "mode": pool.get("mode") or ("pool" if p["is_pool"] else "single"),
        "pool_message": pool.get("message") or "",
        "port": load_config().get("port", 8092),
        "version": VERSION,
        "active_profile_id": _profile_id(p["base_url"]),
        # 自动清理失效号：默认开，可在「本地号池」页签关掉
        "auto_purge_dead": (lambda v: v is not False and str(v).lower() not in ("0", "false", "no", "off"))(
            load_config().get("auto_purge_dead", True)),
        # 微信公众号推送：网关地址可明文回显；Token 只回脱敏，绝不回传完整值
        # 走 _wx_cfg：配置被覆盖时从本机凭据备份取回，并自动写回 config.local.json
        "wx_gateway": _wx_cfg()[0],
        "wx_push_mode": (load_config().get("wx_push_mode") or "news").strip().lower(),
        "wx_token_set": bool(_wx_cfg()[1]),
        "wx_token_masked": (lambda t: (t[:3] + "***" + t[-3:]) if len(t) > 8 else "***")(_wx_cfg()[1]),
    }


@app.get("/api/config")
async def api_config_get():
    return JSONResponse(_cfg_view())


@app.post("/api/config")
async def api_config_save(body: dict):
    cfg = _read_cfg_file()

    def put(k: str, v) -> None:
        cfg[k] = v

    # 先把「保存前」这套接口存档：第一次换池时，旧池的 Key / 数据目录不能丢
    cfg["provider_profiles"] = _upsert_profile(cfg)

    if "app_name" in body:
        # 只影响显示名：留空 = 回到内置默认名
        put("app_name", str(body["app_name"] or "").strip()[:40])
    if "provider_name" in body:
        put("provider_name", str(body["provider_name"]).strip() or "当前接口")
    if "base_url" in body:
        b = norm_base_url(str(body["base_url"]))
        put("api_base_url", b)
        put("pool_base_url", b)   # 兼容旧字段
    if "pool_dir" in body:
        # 号池数据目录：决定 admin-key / 用户 Key 从哪读。只接受真实存在的目录
        raw = str(body["pool_dir"] or "").strip()
        if raw and Path(raw).is_dir():
            put("pool_dir", str(Path(raw)))
    if "output_dir" in body:
        raw = str(body["output_dir"] or "").strip()
        old = str(cfg.get("output_dir") or "")
        if raw:
            d = Path(os.path.expandvars(os.path.expanduser(raw)))
            if not d.is_absolute():
                d = LAB / d
            try:
                d.mkdir(parents=True, exist_ok=True)
                probe = d / ".wb_write_test"
                probe.write_bytes(b"ok")
                probe.unlink()
            except Exception as e:
                raise HTTPException(400, f"保存目录不可用：{d}（{e}）")
            # 界面现在把默认路径直接摆在输入框里，用户原样保存回来不该变成
            # 「自定义目录」——认回默认就存空，语义干净（用户 2026-11-27）
            put("output_dir", "" if d.resolve() == OUT_DIR.resolve() else str(d))
        else:
            put("output_dir", "")     # 留空 = 回到默认 images/
        # 记下用过的旧目录：换走之后，老图在历史里还得打得开
        seen = [str(s) for s in (cfg.get("output_dirs_seen") or []) if str(s).strip()]
        if old and Path(old) != OUT_DIR and old not in seen:
            seen.append(old)
        new = str(cfg.get("output_dir") or "")
        if new and Path(new) != OUT_DIR and new not in seen:
            seen.append(new)
        put("output_dirs_seen", seen[-8:])
    if body.get("api_key"):       # 留空表示不改，保留原密钥
        put("api_key", str(body["api_key"]).strip())
    # 模型名留空 = 沿用已存值，绝不写死成 gpt-image-2 冒充用户选择。
    # 全新安装没有已存值时，load_config 自带的默认仍兜得住。
    if "model_image" in body and str(body["model_image"] or "").strip():
        put("model_image", str(body["model_image"]).strip())
    if "model_text" in body and str(body["model_text"] or "").strip():
        put("model_text", str(body["model_text"]).strip())
    if "supports_edits" in body:
        put("supports_edits", bool(body["supports_edits"]))
    if "edits_style" in body:
        put("edits_style", str(body["edits_style"]).strip() or "auto")
    if "image_response_format" in body:
        put("image_response_format", str(body["image_response_format"]).strip() or "auto")
    # 微信公众号推送：网关地址与 Token，留空表示不推送；Token 留空 = 沿用已保存值
    if "wx_gateway" in body:
        put("wx_gateway", str(body["wx_gateway"]).strip())
    if body.get("wx_token"):
        put("wx_token", str(body["wx_token"]).strip())
    # 保存即落第二份：凭据不再只活在工作台目录里
    _persist_wx_secrets(cfg.get("wx_gateway"), cfg.get("wx_token"))
    if "wx_push_mode" in body:
        m = str(body["wx_push_mode"]).strip().lower()
        put("wx_push_mode", m if m in ("news", "newspic") else "news")
    if "monitor_mode" in body:
        put("monitor_mode", str(body["monitor_mode"]).strip() or "auto")
    if "auto_purge_dead" in body:
        put("auto_purge_dead", bool(body["auto_purge_dead"]))
    cfg.setdefault("port", 8092)
    # 再把「保存后」这套存档（可能是个全新地址）
    cfg["provider_profiles"] = _upsert_profile(cfg)
    _write_cfg_file(cfg)
    # 立即重探，让前端保存后马上看到新状态
    await POOL.refresh_env_ids()
    await POOL.refresh_accounts(force=True)
    return JSONResponse(_cfg_view())


@app.get("/api/config/profiles")
async def api_config_profiles():
    """用过的接口 / 号池列表（脱敏）。老配置没有历史时拿当前这套种第一条。"""
    cfg = _read_cfg_file()
    items = _profiles(cfg)
    if not items:
        items = _seed_profiles(cfg)
        cfg["provider_profiles"] = items
        _write_cfg_file(cfg)
    return JSONResponse({
        "active_id": _active_profile_id(cfg),
        "items": [_profile_view_item(x) for x in items],
    })


@app.post("/api/config/profiles/switch")
async def api_config_profile_switch(body: dict):
    """整套恢复一份历史接口：Base URL、用户 Key、号池数据目录、模型、开关一起换。"""
    pid = str((body or {}).get("id") or "").strip()
    cfg = _read_cfg_file()
    hit = next((x for x in _profiles(cfg) if x.get("id") == pid), None)
    if not hit:
        raise HTTPException(404, "这份接口配置不存在")
    v = dict(hit.get("values") or {})
    raw = str(v.get("api_base_url") or v.get("pool_base_url") or "").strip()
    base = norm_base_url(raw) if raw else ""
    if not base:
        raise HTTPException(400, "这份配置缺接口地址")
    # 切走之前先把当前这套（含可能被手改过的 Key）存好
    cfg["provider_profiles"] = _upsert_profile(cfg)
    for k in PROFILE_KEYS:
        if k in v and v[k] not in (None, ""):
            cfg[k] = v[k]
    cfg["api_base_url"] = base
    cfg["pool_base_url"] = base
    cfg["provider_profiles"] = _upsert_profile(cfg)
    _write_cfg_file(cfg)
    await POOL.refresh_env_ids()
    await POOL.refresh_accounts(force=True)
    # 切过去发现目标号池没在跑：auto_start 开着就顺手拉起来。
    # 用户要的是「切一下就能用」，不该切完还看到「已手动停止」再去点启动。
    try:
        if EXEC_LAYER_OWNER:
            v = pool_service.view()
            if v.get("manageable") and not pool_service.probe(v["port"], 0.5):
                if pool_service.auto_start(v["home"]):
                    pool_mod.log(f"切换接口后目标号池未运行，按自动拉起设置启动端口 {v['port']}")
                    asyncio.create_task(run_in_threadpool(pool_service.start))
    except Exception as e:
        pool_mod.log("切换接口后自动拉起号池失败：" + str(e)[:110])
    return JSONResponse(_cfg_view())


@app.post("/api/config/profiles/delete")
async def api_config_profile_delete(body: dict):
    pid = str((body or {}).get("id") or "").strip()
    cfg = _read_cfg_file()
    if pid == _active_profile_id(cfg):
        raise HTTPException(400, "正在用的这份不能删，先切到别的号池")
    old = _profiles(cfg)
    items = [x for x in old if x.get("id") != pid]
    if len(items) == len(old):
        raise HTTPException(404, "这份接口配置不存在")
    cfg["provider_profiles"] = items
    _write_cfg_file(cfg)
    return JSONResponse({"ok": True, "items": [_profile_view_item(x) for x in items]})


def _profile_detail(x: dict, cfg: dict) -> dict:
    """单份档案的可编辑详情。API Key 只回脱敏值，绝不回明文。"""
    v = dict(x.get("values") or {})
    key = str(v.get("api_key") or "")
    masked = (key[:6] + "***" + key[-4:]) if len(key) > 12 else ("***" if key else "")
    return {
        "id": x.get("id"), "name": x.get("name") or "未命名接口",
        "base_url": str(v.get("api_base_url") or x.get("base_url") or ""),
        "active": x.get("id") == _active_profile_id(cfg),
        "api_key_set": bool(key), "api_key_masked": masked,
        "model_image": str(v.get("model_image") or ""),
        "model_text": str(v.get("model_text") or ""),
        "pool_dir": str(v.get("pool_dir") or ""),
        "supports_edits": bool(v.get("supports_edits", True)),
        "edits_style": str(v.get("edits_style") or "auto"),
        "image_response_format": str(v.get("image_response_format") or "auto"),
        "last_used": int(x.get("last_used") or 0),
    }


def _profile_check_dir(raw: str) -> str:
    p = str(raw or "").strip()
    if p and not Path(os.path.expandvars(os.path.expanduser(p))).is_dir():
        raise HTTPException(400, "号池数据目录不存在：" + p)
    return p


@app.get("/api/config/profiles/{pid}")
async def api_config_profile_get(pid: str):
    """查看态用：取一份档案的完整可编辑字段（Key 脱敏）。"""
    cfg = _read_cfg_file()
    hit = next((x for x in _profiles(cfg) if x.get("id") == pid), None)
    if not hit:
        raise HTTPException(404, "这份接口配置不存在")
    return JSONResponse(_profile_detail(hit, cfg))


@app.get("/api/config/profiles/{pid}/api-key")
async def api_config_profile_key(pid: str):
    """「显示」按钮专用：把这份档案已保存的 Key 明文交给本机页面。

    查看态和列表一律只给脱敏值（`_profile_detail`），这里是唯一的明文出口，
    只在用户手动点「显示」时才调——编辑态输入框是空的（留空=沿用），
    不给明文的话用户点了按钮看不到任何东西（用户 2026-11-28 反馈）。
    服务只监听 127.0.0.1，不对外暴露。
    """
    cfg = _read_cfg_file()
    hit = next((x for x in _profiles(cfg) if x.get("id") == pid), None)
    if not hit:
        raise HTTPException(404, "这份接口配置不存在")
    v = dict(hit.get("values") or {})
    return JSONResponse({"api_key": str(v.get("api_key") or "")})


@app.post("/api/config/profiles")
async def api_config_profile_create(body: dict):
    """新增态用：只往历史里加一份档案，不改当前运行配置（新增 ≠ 启用）。"""
    b = body or {}
    name = str(b.get("name") or "").strip()[:40]
    base = norm_base_url(str(b.get("base_url") or "").strip())
    key = str(b.get("api_key") or "").strip()
    if not name:
        raise HTTPException(400, "请填名称（用于列表展示）")
    # norm_base_url 会补协议头与 /v1（既有约定），这里只拦空值；
    # 严格格式校验放在前端，避免把「少打 https://」这种正常输入误判成错误。
    if not base:
        raise HTTPException(400, "请填接口地址")
    if not key:
        raise HTTPException(400, "新增接口必须填 API Key")
    cfg = _read_cfg_file()
    items = _profiles(cfg)
    pid = _profile_id(base)
    if any(x.get("id") == pid for x in items):
        dup = next(x for x in items if x.get("id") == pid)
        raise HTTPException(409, "该地址已有档案：" + str(dup.get("name") or "未命名接口"))
    if any(str(x.get("name") or "") == name for x in items):
        raise HTTPException(409, "已有同名号池，换个名字")
    pool_dir = _profile_check_dir(str(b.get("pool_dir") or ""))
    v = {
        "api_base_url": base, "pool_base_url": base, "api_key": key,
        "provider_name": name, "pool_dir": pool_dir,
        "supports_edits": bool(b.get("supports_edits", True)),
        "edits_style": str(b.get("edits_style") or "auto"),
        "image_response_format": str(b.get("image_response_format") or "auto"),
        "monitor_mode": "auto",
    }
    # 新增接口：模型名留空就继承当前在用的那套，别写死 gpt-image-2。
    v["model_image"] = str(b.get("model_image") or cfg.get("model_image") or "").strip()
    v["model_text"] = str(b.get("model_text") or cfg.get("model_text") or "auto").strip()
    items = _upsert_profile(cfg, values=v, name=name)
    for x in items:
        if x.get("id") == pid:
            x["last_used"] = 0      # 没启用过，别在列表里冒充「最近使用」
    cfg["provider_profiles"] = items
    _write_cfg_file(cfg)
    return JSONResponse({"ok": True, "created_id": pid,
                         "active_id": _active_profile_id(cfg),
                         "items": [_profile_view_item(x) for x in items]})


@app.patch("/api/config/profiles/{pid}")
async def api_config_profile_patch(pid: str, body: dict):
    """编辑态用：只改这一份档案。改的是当前在用的那份时，同步顶层运行配置。"""
    b = body or {}
    cfg = _read_cfg_file()
    items = _profiles(cfg)
    hit = next((x for x in items if x.get("id") == pid), None)
    if not hit:
        raise HTTPException(404, "这份接口配置不存在")
    v = dict(hit.get("values") or {})
    name = str(b.get("name") if "name" in b else (hit.get("name") or "")).strip()[:40]
    raw_base = b.get("base_url") if "base_url" in b else (v.get("api_base_url") or hit.get("base_url") or "")
    base = norm_base_url(str(raw_base or "").strip())
    if not name:
        raise HTTPException(400, "请填名称（用于列表展示）")
    # norm_base_url 会补协议头与 /v1（既有约定），这里只拦空值；
    # 严格格式校验放在前端，避免把「少打 https://」这种正常输入误判成错误。
    if not base:
        raise HTTPException(400, "请填接口地址")
    new_pid = _profile_id(base)
    if new_pid != pid and any(x.get("id") == new_pid for x in items):
        dup = next(x for x in items if x.get("id") == new_pid)
        raise HTTPException(409, "该地址已有档案：" + str(dup.get("name") or "未命名接口"))
    if any(str(x.get("name") or "") == name and x.get("id") != pid for x in items):
        raise HTTPException(409, "已有同名号池，换个名字")
    if b.get("api_key"):        # 留空 = 沿用，绝不把已保存的 Key 清空
        v["api_key"] = str(b["api_key"]).strip()
    # 留空 = 沿用档案里的原值。前端读模型列表失败时下拉可能没选中项，
    # 若把空串写进去，保存一次就把用户自定义的 gpt-image-2.6-flare 抹掉了。
    for k in ("model_image", "model_text", "edits_style", "image_response_format", "pool_dir"):
        if k in b and str(b[k] or "").strip():
            v[k] = str(b[k]).strip()
    if "supports_edits" in b:
        v["supports_edits"] = bool(b["supports_edits"])
    v["pool_dir"] = _profile_check_dir(v.get("pool_dir") or "")
    v["api_base_url"] = base
    v["pool_base_url"] = base
    v["provider_name"] = name
    hit.update({"values": v, "name": name, "base_url": base, "id": new_pid})
    was_active = pid == _active_profile_id(cfg)
    if was_active:
        for k in PROFILE_KEYS:
            if k in v and v[k] not in (None, ""):
                cfg[k] = v[k]
        cfg["api_base_url"] = base
        cfg["pool_base_url"] = base
    cfg["provider_profiles"] = items
    _write_cfg_file(cfg)
    if was_active:
        await POOL.refresh_env_ids()
        await POOL.refresh_accounts(force=True)
    return JSONResponse({"ok": True, "id": new_pid,
                         "active_id": _active_profile_id(cfg),
                         "items": [_profile_view_item(x) for x in items],
                         "config": _cfg_view() if was_active else None})


# ---------- 出图 / 文案模型下拉的候选来源 ----------
# 号池与 OpenAI 兼容接口都提供 /v1/models，实测本机 38650 会返回 auto、gpt-image-2
# 以及一批文本模型。候选必须从「当前正在编辑的那份档案」取，不能用全局在用的接口：
# 用户在编辑一份还没启用的档案时，模型列表跟着全局接口走会给出错误选项。
# 编辑态的 API Key 允许留空（沿用已保存值），密钥只能在后端补齐，绝不回传浏览器。
_IMAGE_MODEL_HINTS = ("image", "dall-e", "flux", "imagen", "seedream",
                      "wanx", "qwen-image", "kolors", "midjourney", "sd-")
_FALLBACK_IMAGE_MODELS = ("gpt-image-2", "gpt-image-1", "dall-e-3")
_FALLBACK_TEXT_MODELS = ("auto", "gpt-4o", "gpt-4o-mini", "gpt-5", "gpt-5-mini")


def _is_image_model(name: str) -> bool:
    low = str(name or "").lower()
    return any(k in low for k in _IMAGE_MODEL_HINTS)


@app.post("/api/config/models")
async def api_config_models(body: dict):
    """给编辑态的两个模型下拉取候选；接口不通时退回常用值，仍可手动输入。"""
    b = body or {}
    cfg = _read_cfg_file()
    pid = str(b.get("profile_id") or "").strip()
    explicit_base = "base_url" in b
    hit = next((x for x in _profiles(cfg) if x.get("id") == pid), None) if pid else None
    v = dict((hit or {}).get("values") or {})
    base = (str(b.get("base_url") or "").strip()
            or str(v.get("api_base_url") or (hit or {}).get("base_url") or ""))
    key = str(b.get("api_key") or "").strip() or str(v.get("api_key") or "")
    if not key and not hit:
        key = str(cfg.get("api_key") or "")
    # 表单里明确把地址清空了，别悄悄拿「当前在用的接口」去探，那会把别的号池
    # 模型塞进这份档案；整个 body 为空则是「查当前生效接口」，正常走全局配置。
    if not base and explicit_base:
        return JSONResponse({"ok": False, "source": "fallback", "all": [],
                             "message": "先填接口地址再读取模型",
                             "image": list(_FALLBACK_IMAGE_MODELS),
                             "text": list(_FALLBACK_TEXT_MODELS),
                             "image_extra": []})
    if not base:
        base = str(cfg.get("api_base_url") or cfg.get("pool_base_url") or "")
    # 这份档案已存的模型名：接口没返回它时也要塞进候选。否则升级后号池暂不可达，
    # 前端只剩写死的 gpt-image-2 三个候选，用户自定义模型名会被顶掉（2026-11-29）。
    saved_image = str(v.get("model_image") or "").strip()
    saved_text = str(v.get("model_text") or "").strip()
    if not saved_image and not pid:
        saved_image = str(cfg.get("model_image") or "").strip()
    if not saved_text and not pid:
        saved_text = str(cfg.get("model_text") or "").strip()
    ov = {"base_url": base}
    if key:
        ov["api_key"] = key
    r = await test_connection(ov)
    live = [str(m).strip() for m in (r.get("models") or []) if str(m).strip()]
    if live:
        images = [m for m in live if _is_image_model(m)]
        texts = [m for m in live if not _is_image_model(m)]
        source = "live"
        message = str(r.get("message") or "已读取接口模型列表")
        # 号池的 /v1/models 会按账号能力动态追加图像模型，普通账号池常常只列出
        # 一个 gpt-image-2，一个选项的下拉等于没得选。把常见图像模型作为「未列出」
        # 候选补上，但单独返回，前端必须分组注明「需上游支持」，不能冒充可用。
        image_extra = [m for m in _FALLBACK_IMAGE_MODELS if m not in images]
    else:
        images, texts = list(_FALLBACK_IMAGE_MODELS), list(_FALLBACK_TEXT_MODELS)
        source = "fallback"
        message = str(r.get("message") or "接口未返回模型") + "，已显示常用候选"
        image_extra = []
    # 已存值优先插到候选最前：它是用户真实在用的，不是「未列出的候选」。
    # 两份来源都插，live 时号池没列出也保得住，fallback 时更不会丢。
    if saved_image and saved_image not in images:
        images.insert(0, saved_image)
    if saved_text and saved_text not in texts:
        texts.insert(0, saved_text)
    # auto 是号池「自动挑号」的内部约定，永远排在文案候选第一位
    texts = (["auto"] if "auto" in texts else []) + [m for m in texts if m != "auto"]
    return JSONResponse({"ok": bool(r.get("ok")), "source": source, "message": message,
                         "image": images[:40], "text": texts[:40], "all": live[:60],
                         "image_extra": image_extra})


@app.post("/api/config/test")
async def api_config_test(body: dict):
    """按提交的临时配置试连（也可空 body 用当前配置），不落盘。"""
    return JSONResponse(await test_connection(body or {}))


@app.post("/api/config/open-dir")
async def api_config_open_dir(request: Request):
    """在运行本服务的电脑上打开保存目录。

    只有本机浏览器能用（远端访问时打开的是服务器上的资源管理器，没有意义），
    远端就直接把路径返回去，让用户自己复制。
    """
    d = out_dir()
    if _client_ip(request) not in ("127.0.0.1", "::1", "localhost"):
        return JSONResponse({"ok": False, "path": str(d),
                            "message": "只有本机访问时能直接打开目录，请复制路径到资源管理器"})
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(d))                       # noqa: S606 - 本机打开文件夹
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(d)])
        else:
            subprocess.Popen(["xdg-open", str(d)])
        return JSONResponse({"ok": True, "path": str(d)})
    except Exception as e:
        return JSONResponse({"ok": False, "path": str(d), "message": f"打开失败：{e}"})


# ---------------- 小说拆最小单元 ----------------
# 独立链路：不碰 splitDoc / splitToItems 那套老拆分。核心约束是「忠实原文」，
# 所以模型只给分页的句子编号区间与画面表演要点，正文由程序按编号从原文逐字截取，
# 模型根本没有改写正文的机会。AI 不可用时降级成按句窗口的保守拆分，并如实标记 degraded。
NOVEL_MIN_CHARS = 4
NOVEL_MAX_CHARS = 8000
NOVEL_MAX_PAGES = 120
_SENT_END = "。！？!?…"
_QUOTE_TAIL = "」』”\"’')）】"


class NovelSplitRequest(BaseModel):
    text: str = ""
    title: str = ""


def _novel_clean(s, limit: int) -> str:
    """模型字段统一清洗：去 markdown / 破折号 / 弯引号 / 多余空白。"""
    t = str(s or "").strip()
    t = t.replace("**", "").replace("`", "").replace("#", "")
    t = t.replace("——", "，").replace("—", "，").replace("–", "，")
    t = t.replace("“", "「").replace("”", "」").replace("‘", "「").replace("’", "」")
    t = re.sub(r"\s+", " ", t).strip().strip('"\'')
    return t[:limit].strip()


def _novel_sentences(text: str) -> list[str]:
    """按句末标点 / 换行切原文，保留全部字符（拼接后与原文逐字相同）。

    纯空白段并进上一句，不单独占编号，免得给模型的编号里夹一堆空行。
    """
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        buf.append(c)
        cut = False
        if c in _SENT_END:
            while i + 1 < n and text[i + 1] in _QUOTE_TAIL:
                i += 1
                buf.append(text[i])
            cut = True
        elif c == "\n":
            cut = True
        if cut:
            seg = "".join(buf)
            if not seg.strip() and out:
                out[-1] += seg
            else:
                out.append(seg)
            buf = []
        i += 1
    if buf:
        seg = "".join(buf)
        if not seg.strip() and out:
            out[-1] += seg
        else:
            out.append(seg)
    return out


def _novel_autotitle(unit: str, limit: int = 14) -> str:
    t = re.sub(r"\s+", "", str(unit or ""))
    t = re.split(r"[。！？!?…，,；;：:]", t)[0] or t
    return t[:limit] or "这一页"


def _novel_local_split(text: str) -> list[dict]:
    """AI 不可用时的保守拆分：按 120 到 180 字窗口合并原句，正文逐字取自原文，画面要点留空。"""
    sents = _novel_sentences(text)
    pages: list[dict] = []
    a = 0
    while a < len(sents):
        b, size = a, 0
        while b < len(sents):
            ln = len(sents[b])
            if size and size + ln > 180:
                break
            size += ln
            b += 1
            if size >= 120:
                break
        if b <= a:
            b = a + 1
        body = "".join(sents[a:b]).strip()
        if body:
            pages.append({"title": _novel_autotitle(body), "body": body, "visual": ""})
        a = b
    return pages


def _novel_prompt(text: str, sents: list[str], title: str) -> str:
    numbered = "\n".join(f"[{i + 1}] {s.strip()}" for i, s in enumerate(sents))
    return (
        "你是漫画分镜编辑。下面是一篇连贯小说的原文，已经按句编号。请通读全文后把它拆成一页页分镜，"
        "每页是一个最小完整表达。只输出一个 JSON 对象，不要解释、不要代码块。\n\n"
        "【输出格式】\n"
        '{"pages":[{"from":1,"to":3,"title":"本页小标题","visual":"本页画面与表演要点"}]}\n'
        "- from / to 是句子编号，含两端。所有页必须连续且不重不漏：第一页 from=1，"
        "下一页 from = 上一页 to + 1，最后一页 to = 总句数。\n"
        "- 正文由程序按编号从原文逐字截取，你不要复述、不要改写、不要输出 body 字段。\n"
        "- title 从本页原文里摘 6 到 14 个字，不要编号、不要引号、不要新增原文没有的信息。\n"
        "- visual 用 60 到 120 字写清本页画面，不要标签式情绪词。\n"
        "- 顶层只输出 pages 一个字段。\n\n"
        "【六条制作准则，必须逐条落实】\n"
        "1. 先理解全文：结合人物关系、事件因果、情绪变化与信息揭露顺序，再安排分页和画面。"
        "核心目标是在忠实于原文的前提下，让读者读得顺、看得懂、情绪接得上，翻页有意义；"
        "文字讲清经过，配图表现重点。\n"
        "2. 每页要形成最小完整表达，或承担明确的情绪、期待与停顿作用。"
        "不要把引出动作和实际内容机械拆开，也不要把多个需要强调的重要变化挤在同一页。"
        "页数与每页字数服从实际表达，不机械凑数。\n"
        "3. 画面抓住最有表现力的瞬间：先确定本页要让读者理解什么、感受到什么，再选代表瞬间。"
        "优先抓人物做出决定、动作发生、受到触动或反应显露的时刻，让画面准确承接本页文字。\n"
        "4. 人物情绪、表情、动作必须准确、鲜明、看得见。根据原文支持的情绪及强度，"
        "把反应落实到具体的眉眼、嘴部、视线、手部、肩背、身体重心和人物间距离；"
        "动作写清对象、方向、接触关系和所处阶段，让人看出力度、迟疑或停顿；"
        "景别和取景要让这些细节看得见。克制、沉默的场面也要体现内在变化。"
        "表现强度符合原文，不擅自增加哭喊、摔物、攻击等原文没有的行为。"
        "禁止只写生气、难过、震惊这类标签。\n"
        "5. 表演和情绪要连续、有变化：文字、画面与翻页共同服务本页重点，"
        "保持人物、物件和空间状态连续。相邻页要体现情绪的积累、变化或释放，"
        "避免反复使用相同站姿、表情和动作，不提前揭露后文信息。\n"
        "6. 定稿前连续回看相邻页，检查零碎页、拥挤页、图文不对应、阅读顺序问题；"
        "检查关键情绪能否从表演看出来、动作是否明确、力度是否合情境、"
        "连续页是否只是换了文字却重复同一种状态。不达标的页在原文范围内重新选瞬间、"
        "调整取景或补足可见细节。\n\n"
        "【硬性约束】\n"
        "- 严禁改写、概括、扩写、删减原文，严禁调换事件顺序，严禁提前透露后文。\n"
        "- 不要破折号、不要弯引号（用「」）、不要 markdown、不要 emoji、不要碎片化短句。\n\n"
        f"整组标题（可空）：{(title or '（无）').strip()}\n"
        f"原文共 {len(sents)} 句：\n{numbered}"
    )


def _novel_build_pages(raw: str, text: str, sents: list[str]) -> list[dict]:
    """解析模型的分页区间，正文按编号从原文逐字拼回，顺带做覆盖率校验。"""
    raw = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", (raw or "").strip())
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        d = json.loads(raw)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            raise ValueError("模型没有返回 JSON")
        d = json.loads(m.group(0))
    rows = d.get("pages") if isinstance(d, dict) else (d if isinstance(d, list) else None)
    if not isinstance(rows, list) or not rows:
        raise ValueError("模型没有给出分镜页")
    if len(rows) > NOVEL_MAX_PAGES:
        raise ValueError("分镜页数过多")
    n = len(sents)
    pages: list[dict] = []
    prev = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            a, b = int(row.get("from")), int(row.get("to"))
        except Exception:
            continue
        a = max(prev + 1, min(a, n))
        b = max(a, min(b, n))
        if a > n:
            continue
        body = "".join(sents[a - 1:b]).strip()
        if not body:
            continue
        pages.append({
            "title": _novel_clean(row.get("title"), 20) or _novel_autotitle(body),
            "body": body,
            "visual": _novel_clean(row.get("visual"), 220),
        })
        prev = b
    if prev < n:
        body = "".join(sents[prev:]).strip()
        if body:
            pages.append({"title": _novel_autotitle(body), "body": body, "visual": ""})
    if not pages:
        raise ValueError("分镜页为空")
    joined = re.sub(r"\s+", "", "".join(p["body"] for p in pages))
    origin = re.sub(r"\s+", "", text)
    if len(joined) < len(origin) * 0.92:
        raise ValueError("分镜没有覆盖全文")
    return pages


@app.post("/api/novel/split")
async def api_novel_split(req: NovelSplitRequest):
    text = (req.text or "").strip()
    n = len(text)
    if n < NOVEL_MIN_CHARS:
        return JSONResponse({"ok": False, "error": f"小说太短，至少 {NOVEL_MIN_CHARS} 个字"}, status_code=400)
    if n > NOVEL_MAX_CHARS:
        return JSONResponse({"ok": False, "error": f"小说超过 {NOVEL_MAX_CHARS} 字，请先删减到 8000 字以内"}, status_code=400)
    sents = _novel_sentences(text)
    if not sents:
        return JSONResponse({"ok": False, "error": "没有可拆分的正文"}, status_code=400)
    title = (req.title or "").strip()[:60]
    err = ""
    try:
        raw = await pool_mod.chat_once(
            _novel_prompt(text, sents, title),
            max_tokens=min(12000, 3600 + n * 2),
            temperature=0.35,
            # 长文实测 7900 字约 122 秒；按字数留余量，避免临界超时掉进保守拆分
            timeout=min(300, 120 + n // 25),
        )
        pages = _novel_build_pages(raw, text, sents)
        degraded = False
    except Exception as e:
        pages = _novel_local_split(text)
        degraded = True
        err = str(e)[:160]
    return JSONResponse({
        "ok": True, "degraded": degraded, "pages": pages,
        "chars": n, "sentences": len(sents), "error": err,
    })


@app.post("/api/compose")
async def api_compose(req: ComposeRequest):
    """把风格 + 主题色 + 图型 + 融合 + 每条文字，拼成出图指令与完整提示词。"""
    payload = {
        "style_id": req.style_id,
        "layout_id": req.layout_id,
        "color_id": req.color_id,
        "ratio": req.ratio,
        "mood": req.mood,
        "fusion": req.fusion,
        "whitespace": req.whitespace,
        "note": req.note,
        "topic": req.topic,
        "ref": req.ref,
        "ref_mode": req.ref_mode,
        "image_mode": req.image_mode,
        "shoot_type": req.shoot_type,
        "instruction": req.instruction,
        "allow_blank": req.allow_blank,
        "items": [{"title": it.title, "body": it.body, "scene": it.scene,
                   "visual": it.visual} for it in req.items],
    }
    return JSONResponse(await composer.compose(payload, CATALOG["styles"], CATALOG["layouts"], CATALOG["colors"]))


@app.post("/api/random-combo")
async def api_random_combo(req: RandomComboRequest):
    """单图「随机一套」：随机主题 → 成套三张卡 → AI 按真实图文信息写画面关键词。

    和 /api/recommend 的区别：那边读用户写的内容打分，这边没有内容可读，
    所以先随机挑一个主题方向，用那个主题的命中词去打分配三张卡，
    保证图型 / 风格 / 主题色是合得来的一整套，而不是三张卡各自乱抽。
    AI 只负责把「这套卡长什么样」写成一句能直接出图的画面描述；
    完整提示词仍交给前端 /api/compose 拼，拼词铁律不在这里绕开。
    """
    import secrets as _secrets

    tags = [t for t in recommend_mod.TAGS
            if t.get("key") != "general" and t.get("key") != req.avoid_theme]
    theme = tags[_secrets.randbelow(len(tags))]
    seed = _secrets.randbelow(1_000_000_000)
    # 用这个主题的命中词当内容喂给推荐器：它会按题材挑选图型 / 风格 / 配色，还带兼容判断
    text = " ".join(theme["kw"][:14])
    rec = recommend_mod.recommend(
        text, seed=seed,
        mode=req.mode if req.mode in ("pure-image", "graphic-text", "photo") else "graphic-text",
        avoid={"layout": [req.avoid_layout] if req.avoid_layout else [],
               "style": [req.avoid_style] if req.avoid_style else [],
               "color": [req.avoid_color] if req.avoid_color else []},
    )

    def _full(items: list[dict], rid: str) -> dict:
        return next((x for x in items if x.get("id") == rid), {"id": rid})

    L = _full(CATALOG["layouts"], (rec.get("layout") or {}).get("id", ""))
    S = _full(CATALOG["styles"], (rec.get("style") or {}).get("id", ""))
    C = _full(CATALOG["colors"], (rec.get("color") or {}).get("id", ""))

    # 关键词会进提示词发给上游，绝不能用 ref（真实画家名），否则撞内容审核 400。
    # 用 name_en（不点名的风格名）；catalog 里的 ref 只留给卡片展示。
    style_name = str(S.get("name_en") or S.get("id") or "").strip()
    color_name = str(C.get("name") or "").strip()

    # 关键词全部本地拼：从这套卡片的真实说明文字抽取组合，不调 AI。
    # 用户 2026-11-28 反馈「随机半天、不够丝滑」——AI 写词要等 25 秒；
    # 还原示例是纯本地填卡填词、秒出，随机照这个来，点下去毫秒级返回。
    def _bits(s, n=3):
        # 有些 features 本身以句号收尾（如「错透视、鲜艳平涂、大量留白。」），
        # 切开后末段还挂着句号，拼进关键词会读成「大量留白。，中国农民画风格」，先削掉尾标点
        return [b.strip().rstrip("。！!；;，, ")
                for b in re.split(r"[、；;，,]", str(s or "")) if len(b.strip()) >= 2][:n]

    layout_title = str(L.get("title") or "").strip()
    parts = []
    theme_words = list(theme["kw"][:3])
    if theme_words:
        parts.append("、".join(theme_words))
    feat_bits = _bits(composer.strip_ref_name(S.get("features", ""), S.get("ref", "")))
    if feat_bits:
        parts.append("、".join(feat_bits))
    if style_name:
        parts.append(style_name + "风格")
    if color_name:
        parts.append(color_name + "为主色调")
    if layout_title:
        parts.append(layout_title + "版式")
    parts.append("画面干净")
    keyword = re.sub(r"\s+", " ", "，".join(parts)).strip()[:170]
    ai_note = ""

    return JSONResponse({
        "theme": {"key": theme["key"], "name": theme["name"]},
        "layout": L, "style": S, "color": C,
        "keyword": keyword,
        "note": rec.get("note") or "",
        "ai_note": ai_note,
        "summary": rec.get("summary") or "",
    })


@app.post("/api/recommend")
async def api_recommend(req: RecommendRequest):
    """按内容推荐一组「图型 + 风格 + 主题色」。

    纯词表打分，不调模型：同一段文字、同一个 seed 结果固定；换 seed 从同档候选里另抽一个，
    avoid 把上一组压下去，所以连点「换一组」不会原地打转。
    """
    seed = req.seed if req.seed is not None else secrets.randbelow(1_000_000)
    out = recommend_mod.recommend(
        (req.text or "")[:8000], seed=seed, mode=req.mode,
        avoid={"layout": req.avoid_layout, "style": req.avoid_style, "color": req.avoid_color},
    )
    return JSONResponse(out)


@app.post("/api/autoscene")
async def api_autoscene(req: ComposeRequest):
    """只回填「中景小道具」：给所有空 scene 的条目挑一件实物道具，不拼完整提示词。

    供「拆分镜」后立刻同步显示用——用户不必自己填，生成提示词前就能看见每一条挑了什么。
    大模型批量挑，失败静默回退关键词规则，返回的 scene 数量与入参 items 一一对应。
    """
    payload = {
        "style_id": req.style_id,
        "layout_id": req.layout_id,
        "color_id": req.color_id,
        "ratio": req.ratio,
        "mood": req.mood,
        "fusion": req.fusion,
        "whitespace": req.whitespace,
        "note": req.note,
        "topic": req.topic,
        "ref": req.ref,
        "ref_mode": req.ref_mode,
        "image_mode": req.image_mode,
        "shoot_type": req.shoot_type,
        "instruction": req.instruction,
        "allow_blank": req.allow_blank,
        "items": [{"title": it.title, "body": it.body, "scene": it.scene,
                   "visual": it.visual} for it in req.items],
    }
    scenes = await composer.fill_scenes(payload["items"], bool(payload["fusion"]))
    return JSONResponse({"items": [{"scene": s} for s in scenes]})


@app.post("/api/preview")
async def api_preview(req: GenRequest):
    story = await _text_facts(req)
    if req.mode == "text":
        prompt = build_text_prompt(req, story)
    elif req.mode == "polish":
        prompt = build_polish_prompt(req)
    else:
        prompt = build_image_prompt(req)
    return {"prompt": prompt}


@app.post("/api/generate")
async def api_generate(req: GenRequest):
    if EXEC_LAYER_TRIED and not EXEC_LAYER_OWNER:
        # 任务交给没拿到执行层的进程只会排队不动，明确拒绝比静默卡住好
        raise HTTPException(
            409, "另一个工作台实例正在执行任务。请关掉多余的工作台窗口或标签页，只保留一个再试。")
    rid = (req.replace_id or "").strip()
    if rid and not re.fullmatch(r"[0-9a-z]{6,32}", rid):
        raise HTTPException(400, "bad replace_id")
    if req.mode not in ("text", "image", "polish"):
        raise HTTPException(400, "mode must be text, image or polish")
    # 号池未就绪：单接口模式本就不拉账号，放行（由真实请求暴露错误）；
    # 号池 / auto 模式账号为空时，给出明确指引而非笼统的「pool is empty」。
    if not POOL.accounts and provider_cfg().get("monitor_mode") != "single":
        cfg = load_config()
        base = provider_cfg(cfg).get("base_url") or ""
        user_set = bool(cfg.get("api_base_url"))
        if not base:
            raise HTTPException(
                400,
                "尚未配置接口。请在「接口与号池」面板填写接口地址与 API Key 后再生成。")
        if not user_set:
            raise HTTPException(
                400,
                "尚未配置接口：当前仍指向内置空号池。请在「接口与号池」面板填写你自己的接口地址"
                "（例如 http://127.0.0.1:38650/v1）与 API Key，或先启动内置号池并导入账号。")
        raise HTTPException(
            400,
            f"号池 {base} 已配置但暂无可用账号。请确认号池进程已启动并已导入账号；"
            "可在「接口与号池」面板点「测试」验证连通性。")
    if req.mode == "text":
        prompt = build_text_prompt(req, await _text_facts(req))
    elif req.mode == "polish":
        prompt = build_polish_prompt(req)
    else:
        prompt = build_image_prompt(req)
    ref_path = ""
    if req.mode == "image" and req.ref_id:
        rid = req.ref_id.strip()
        # 只认我们自己生成的 hex id，避免路径穿越
        if not re.fullmatch(r"[0-9a-f]{4,32}", rid):
            raise HTTPException(400, "bad ref_id")
        p = REFS_DIR / f"{rid}.png"
        if not p.is_file():
            raise HTTPException(404, "reference image not found")
        ref_path = str(p)
    job = {
        "id": uuid.uuid4().hex[:12],
        "task_id": (req.task_id or "").strip()[:40] or uuid.uuid4().hex[:10],
        "mode": req.mode,
        "topic": req.topic.strip(),
        "title": (req.title or req.topic).strip(),
        "body": (req.body or "").strip(),
        "doc_body": (req.doc_body or "").strip(),
        "seq": req.seq,
        "group": (req.group or "").strip(),
        "style_id": req.style_id,
        "layout_id": req.layout_id,
        "color_id": req.color_id,
        "ratio": req.ratio,
        "ref_id": (req.ref_id or "") if ref_path else "",
        "ref_path": ref_path,
        "ref_mode": (req.ref_mode or "style") if ref_path else "",
        # 小说推文叠字：worker 出完图调 novel_overlay 把旁白压到顶部，再落历史
        "novel_overlay": bool(req.novel_overlay),
        "overlay_text": (req.overlay_text or "").strip() if req.novel_overlay else "",
        "image_mode": (req.image_mode or "graphic-text"),
        "shoot_type": (req.shoot_type or ""),
        "replace_id": rid,
        "prompt": prompt,
        "prompt_zh": (req.prompt_zh or "").strip()[:4000],
        "source": (req.source or "").strip()[:24],
        "status": "queued",
        "created": int(time.time()),
        "account": "",
    }
    await POOL.submit(job)
    return {"job_id": job["id"], "status": job["status"]}


@app.post("/api/generate/stop")
async def api_generate_stop(request: Request):
    '''停止生图任务：中断在途请求、清空排队、阻止换号重试。

    带 job_id / job_ids 时精确停那几个任务（单图快出、多图批量各自
    用，互不串扰）；不带则全局停（监控里的「停止当前任务」）。
    '''
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    ids = body.get("job_ids")
    if not isinstance(ids, list):
        ids = [body["job_id"]] if body.get("job_id") else []
    ids = [str(x) for x in ids if x]
    if ids:
        stopped = 0
        for jid in ids:
            r = await POOL.cancel_one(jid)
            stopped += int(r.get("stopped") or 0)
        return JSONResponse({"ok": True, "stopped": stopped,
                             "message": (f"已停止 {stopped} 个任务" if stopped
                                         else "任务已结束，无需停止")})
    return JSONResponse(await POOL.cancel_all())


@app.post("/api/zip")
async def api_zip(req: ZipRequest):
    """把一批 job 的图片按展示顺序打成 zip；重启后从历史回退，仍是原图。"""
    import io
    import zipfile

    buf = io.BytesIO()
    used: set[str] = set()
    packed = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for idx, jid in enumerate(req.ids, 1):
            if not re.fullmatch(r"[0-9a-f]{4,32}", jid or ""):
                continue
            # 服务重启后 POOL.jobs 会清空，但历史里还记着图片文件名，退回历史照打不误
            job = POOL.jobs.get(jid)
            rec = HISTORY.get(jid) if not job else None
            img = ((job.get("result") or {}).get("image") if job else None) or (rec or {}).get("image")
            if not img:
                continue
            p = image_path(img)
            if not p:
                continue
            title = str(((job.get("title") or job.get("topic")) if job else
                         ((rec or {}).get("title") or (rec or {}).get("topic"))) or "").strip()
            safe = re.sub(r'[\\/:*?"<>|\s]+', "_", title)[:40].strip("_") or "card"
            name = f"{idx:02d}-{safe}{p.suffix or '.png'}"
            k = 2
            while name in used:
                name = f"{idx:02d}-{safe}-{k}{p.suffix or '.png'}"
                k += 1
            used.add(name)
            ratio = (job.get("ratio") if job else (rec or {}).get("ratio"))
            z.writestr(name, imaging.export_bytes(THUMB_DIR, jid, p, ratio))
            packed += 1
    if not packed:
        raise HTTPException(404, "no downloadable images in this batch")
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="task-images.zip"'},
    )


@app.get("/api/jobs/{job_id}")
async def api_job(job_id: str):
    """查不到内存 job 时退回历史记录，服务重启后轮询与预览 URL 照样可用。"""
    job = POOL.jobs.get(job_id)
    if not job:
        rec = HISTORY.get(job_id)
        if not rec:
            raise HTTPException(404, "job not found")
        img = str(rec.get("image") or "")
        job = {
            "id": job_id, "status": rec.get("status") or "done",
            "topic": rec.get("topic") or "", "title": rec.get("title") or "",
            "account": rec.get("account") or "", "created": rec.get("created"),
            "finished": rec.get("finished"), "error": rec.get("error") or "",
            "ratio": rec.get("ratio"),
            # 失败换号的轨迹要能跨重启还在，否则刷新一下就看不出是谁失败了
            "attempts": rec.get("attempts") or [],
            "account_email": rec.get("account_email") or "",
            "result": ({"image": img, "width": rec.get("width"),
                        "height": rec.get("height"), "bytes": rec.get("bytes")}
                       if img else {}),
        }
    payload = dict(job)
    result = payload.get("result") or {}
    if result.get("image"):
        raw = f"/files/{result['image']}"
        payload["raw_url"] = raw
        # 2.35:1 公众号首图：轮询拿到的就是裁好的成品，前端各处不用再自己判断比例
        payload["image_url"] = (f"/api/history/{job_id}/final"
                                if imaging.needs_crop(payload.get("ratio")) else raw)
        payload["preview_url"] = f"/api/history/{job_id}/preview"
    return JSONResponse(payload)


@app.get("/api/recent")
async def api_recent():
    jobs = sorted(POOL.jobs.values(), key=lambda j: j["created"], reverse=True)[:20]
    out = []
    for j in jobs:
        result = j.get("result") or {}
        img = result.get("image")
        out.append({
            "id": j["id"], "mode": j["mode"], "status": j["status"], "topic": j["topic"],
            "account": j.get("account", ""), "created": j["created"],
            "image_url": ((f"/api/history/{j['id']}/final" if imaging.needs_crop(j.get("ratio"))
                           else f"/files/{img}") if img else None),
            "error": j.get("error", ""),
        })
    return JSONResponse(out)


@app.get("/api/history")
async def api_history(limit: int = 24, offset: int = 0, q: str = "", status: str = ""):
    return JSONResponse(HISTORY.list(limit=limit, offset=offset, q=q, status=status))


@app.get("/api/history/pick")
async def api_history_pick(q: str = "", limit: int = 24, offset: int = 0,
                           exclude_task: str = ""):
    """换图弹窗的候选：其他批次已生成成功的图。

    必须注册在 /api/history/{job_id} 之前，否则 "pick" 会被当成 job_id。
    """
    return JSONResponse(HISTORY.pick(q=q, limit=limit, offset=offset,
                                     exclude_task=exclude_task))


@app.get("/api/tasks")
async def api_tasks(limit: int = 20, offset: int = 0, q: str = ""):
    """历史按「一次批量出图」分组，默认一页 20 个任务。"""
    return JSONResponse(HISTORY.tasks(limit=limit, offset=offset, q=q))


class FillSlotRequest(BaseModel):
    dst_id: str
    src_id: str


@app.post("/api/tasks/{task_id}/fill")
async def api_task_fill(task_id: str, req: FillSlotRequest):
    """从别的批次拉一张成图填到这一位：图、标题、正文、提示词一起换。"""
    dst = HISTORY.get(req.dst_id)
    if not dst:
        raise HTTPException(404, "目标记录不存在")
    if str(dst.get("task_id") or "") != str(task_id):
        raise HTTPException(400, "目标记录不属于这个任务")
    r = HISTORY.fill_slot(req.dst_id, req.src_id)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "填充失败")
    return JSONResponse({"ok": True, "task": HISTORY.task_one(task_id)})


@app.get("/api/tasks/{task_id}")
async def api_task_detail(task_id: str):
    """载入历史任务：带提示词全文 + 当时选的图型/风格/主题色/比例。"""
    d = HISTORY.task_detail(task_id)
    if not d:
        raise HTTPException(404, "task not found")
    return JSONResponse(d)


def _plain_text(s: str) -> str:
    """把可能的 markdown 痕迹洗成纯文本：去代码围栏、# 标题、加粗、列表符、引用、链接壳。"""
    s = str(s or "")
    s = re.sub(r"```+[a-zA-Z0-9_-]*", "", s)
    s = re.sub(r"^\s{0,3}#{1,6}\s*", "", s, flags=re.M)
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s, flags=re.S)
    s = re.sub(r"__(.+?)__", r"\1", s, flags=re.S)
    s = re.sub(r"^\s*[-*+·]\s+", "", s, flags=re.M)
    s = re.sub(r"^\s*>\s?", "", s, flags=re.M)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"`([^`]*)`", r"\1", s)
    return s.strip()


@app.get("/api/tasks/{task_id}/bundle")
async def api_task_bundle(task_id: str):
    """整任务打包下载：所有原图 + 文案.txt（标题 + 正文，纯文本不带 markdown 标记）。"""
    data = HISTORY.bundle_data(task_id)
    if not data:
        raise HTTPException(404, "task not found")
    title = str(data["title"] or "未命名任务")

    def safename(s, maxlen: int = 60) -> str:
        return "".join(ch for ch in str(s or "") if ch not in '\\/:*?"<>|\n\r\t').strip()[:maxlen]

    buf = io.BytesIO()
    n_img = 0
    used: set[str] = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        body = _plain_text(data["doc_body"])
        if not body:
            # 老记录没有 doc_body：退回每条的 标题+正文
            parts = []
            for i, r in enumerate(data["rows"], 1):
                t = (r.get("title") or r.get("topic") or "").strip()
                b = _plain_text(r.get("body") or "")
                if t or b:
                    parts.append((t or f"第{i:02d}条") + (("\n" + b) if b else ""))
            body = "\n\n".join(parts)
        z.writestr("文案.txt", (title + "\n\n" + body).strip() + "\n")
        for r in data["rows"]:
            if not r.get("image"):
                continue
            p = HISTORY.image_path(str(r["id"]))
            if not p:
                continue
            n_img += 1
            stem = safename(r.get("title") or r.get("topic") or "") or f"图片{n_img:02d}"
            base = f"{n_img:02d}_{stem}"
            name, j = base, 2
            while name in used:
                name = f"{base}_{j}"
                j += 1
            used.add(name)
            z.write(str(p), f"images/{name}.png")
    fname = (safename(title, 40) or task_id) + "_图片文案.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fname)},
    )


@app.delete("/api/tasks/{task_id}")
async def api_task_delete(task_id: str):
    """删掉整个任务（索引 + 原图 + 缩略图），删完不能恢复。"""
    r = HISTORY.delete_task(task_id)
    if not r.get("deleted"):
        raise HTTPException(404, "task not found")
    return JSONResponse(r)


@app.get("/api/drafts")
async def api_drafts():
    return JSONResponse(DRAFTS.list())


@app.post("/api/drafts")
async def api_draft_save(body: dict):
    rec = DRAFTS.save(body)
    return JSONResponse({"ok": True, "id": rec["id"], "updated": rec.get("updated"),
                         "count": rec.get("count", 0)})


@app.get("/api/drafts/{draft_id}")
async def api_draft_get(draft_id: str):
    rec = DRAFTS.get(draft_id)
    if not rec:
        raise HTTPException(404, "draft not found")
    return JSONResponse(rec)


@app.delete("/api/drafts/{draft_id}")
async def api_draft_del(draft_id: str):
    if not DRAFTS.delete(draft_id):
        raise HTTPException(404, "draft not found")
    return {"ok": True}


@app.patch("/api/drafts/{draft_id}")
async def api_draft_rename(draft_id: str, body: dict):
    rec = DRAFTS.rename(draft_id, body.get("name") or "")
    if rec is None:
        raise HTTPException(404, "draft not found")
    return {"ok": True, "id": draft_id, "name": rec.get("name") or ""}


@app.post("/api/ref")
async def api_ref_upload(req: RefRequest):
    """参考图上传：前端压到 1400px 的 dataURL，这里只做落盘（PNG）。"""
    raw = (req.data or "").strip()
    if raw.lower().startswith("data:"):
        _, _, raw = raw.partition(",")
    try:
        blob = base64.b64decode(raw, validate=False)
    except Exception:
        raise HTTPException(400, "bad image data")
    if not blob or len(blob) > 12 * 1024 * 1024:
        raise HTTPException(400, "reference image too large (max 12MB)")

    import io

    from PIL import Image, ImageOps
    try:
        im = Image.open(io.BytesIO(blob))
        im = ImageOps.exif_transpose(im)
        im.load()
    except Exception:
        raise HTTPException(400, "not a readable image")
    if max(im.size) > 1400:
        im.thumbnail((1400, 1400))
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA" if "A" in im.getbands() else "RGB")

    rid = uuid.uuid4().hex[:10]
    dst = REFS_DIR / f"{rid}.png"
    im.save(dst, "PNG", optimize=True)
    # 只留最近 120 张，老的自生自灭
    try:
        olds = sorted(REFS_DIR.glob("*.png"), key=lambda f: f.stat().st_mtime, reverse=True)[120:]
        for f in olds:
            f.unlink()
    except Exception:
        pass
    return JSONResponse({"id": rid, "url": f"/refs/{rid}.png",
                         "w": im.width, "h": im.height, "bytes": dst.stat().st_size})


@app.get("/api/history/{job_id}")
async def api_history_one(job_id: str):
    """单条完整记录（含提示词全文），历史里的「复用」用它。"""
    rec = HISTORY.get(job_id)
    if not rec:
        raise HTTPException(404, "record not found")
    return JSONResponse(HISTORY._public(rec))


@app.delete("/api/history/{job_id}")
async def api_history_delete(job_id: str):
    """删掉历史里的单张记录（图 + 这一条的标题/正文/提示词），删完找不回来。

    只删这一条，同批次其他图不动。删掉之后这一批再推送公众号，就少这一屏。
    """
    r = HISTORY.remove_one(job_id)
    if not r.get("deleted"):
        raise HTTPException(404, "record not found")
    return JSONResponse(r)


def _source_image(job_id: str) -> Path | None:
    """按任务号找原图：先查历史，历史还没落盘就退回内存里的任务。

    任务状态是「先 done、后写历史」：置 done 之后还要回查一次号池日志补账号名，
    这中间几十毫秒到一两秒里，前端已经拿到 done 去加载预览了。
    只认 HISTORY 的话这段时间的预览请求会 404，界面上就是「这张预览没加载出来」。
    """
    p = HISTORY.image_path(job_id)
    if p:
        return p
    job = POOL.jobs.get(job_id) or {}
    img = str((job.get("result") or {}).get("image") or "")
    # 只认与本任务号同名的文件，别把别的任务的图张冠李戴
    if not img or img != f"{job_id}.png":
        return None
    cand = image_path(img)
    return cand if cand and cand.is_file() else None


def _job_meta(job_id: str) -> dict:
    """历史缺失时按内存任务补齐比例 / 标题，派生的裁切尺寸才不会跑偏。"""
    rec = HISTORY.get(job_id)
    if rec:
        return rec
    job = POOL.jobs.get(job_id) or {}
    return {"ratio": job.get("ratio"), "title": job.get("title") or job.get("topic") or ""}


def _variant_response(job_id: str, kind: str):
    """派生图统一出口。原图永远只在下载与大图弹窗里出现。

    公众号首图 2.35:1 是裁出来的：卡片和右侧预览都按记录里的比例裁，
    否则预览里看到的构图和发出去的不是一张。
    """
    src = _source_image(job_id)
    if not src:
        raise HTTPException(404, "image not found")
    rec = _job_meta(job_id)
    ratio = rec.get("ratio")
    try:
        # Pillow 解码 3MB PNG 要几百毫秒，整段放线程池，别堵住 event loop
        dst = imaging.ensure(THUMB_DIR, job_id, kind, src, ratio)
        return FileResponse(str(dst), media_type="image/webp",
                            headers={"Cache-Control": "private, max-age=604800"})
    except Exception:
        return FileResponse(str(src), media_type="image/png")


@app.get("/api/history/{job_id}/thumb")
async def api_history_thumb(job_id: str):
    """历史卡片小图：360px WebP 约 40KB；原图仍在 /files 供下载。"""
    return await run_in_threadpool(_variant_response, job_id, "card")


@app.get("/api/history/{job_id}/preview")
async def api_history_preview(job_id: str):
    """右侧排版预览：960px WebP 约 280KB；双击大图与所有下载都走原图。"""
    return await run_in_threadpool(_variant_response, job_id, "preview")


@app.get("/api/history/{job_id}/download")
async def api_history_download(job_id: str):
    path = _source_image(job_id)
    if not path:
        raise HTTPException(404, "image not found")
    rec = _job_meta(job_id)
    title = str(rec.get("title") or rec.get("topic") or job_id)
    name = "".join(ch for ch in title if ch not in '\\/:*?"<>|\n\r').strip() or job_id
    name = f"{name[:40]}.png"
    # 2.35:1 这类上游没有的尺寸，导出的就是裁好的成品；原图文件保持完整不覆盖
    dst = await run_in_threadpool(imaging.export_path, THUMB_DIR, job_id, path, rec.get("ratio"))
    return FileResponse(str(dst), media_type="image/png",
                        headers={"Content-Disposition":
                                 f"attachment; filename*=UTF-8''{quote(name)}"})


@app.get("/api/history/{job_id}/final")
async def api_history_final(job_id: str):
    """成品图（inline）：公众号首图这类需要裁切的比例，大图弹窗和下载看到的是同一张。"""
    path = _source_image(job_id)
    if not path:
        raise HTTPException(404, "image not found")
    rec = _job_meta(job_id)
    dst = await run_in_threadpool(imaging.export_path, THUMB_DIR, job_id, path, rec.get("ratio"))
    return FileResponse(str(dst), media_type="image/png",
                        headers={"Cache-Control": "private, max-age=604800"})


@app.get("/api/monitor")
async def api_monitor():
    # 号池占用状态只在出图时才变：有任务在跑 3 秒一刷，空闲时拉长到 20 秒，
    # 免得监控页开着就在后台空转打号池
    await POOL.refresh_accounts_throttled()
    snap = POOL.snapshot()
    by_env, by_mask = HISTORY.account_stats()
    for a in snap["accounts"]:
        st = (by_env.get(str(a["env_id"])) if a.get("env_id") else None) or by_mask.get(a["masked"]) or {}
        if st:  # 仅当工作台自身有该账号的历史记录时才覆盖，否则保留号池提供的成功/失败/最近成功
            a["hist_done"] = int(st.get("done") or 0)
            a["hist_error"] = int(st.get("error") or 0)
            a["hist_last_ok"] = int(st.get("last_ok") or 0)
    snap["history"] = HISTORY.stats()
    snap["check"] = POOL.check_state
    snap["recent_errors"] = HISTORY.recent_errors(6)
    return JSONResponse(snap)


@app.post("/api/pool/check")
async def api_pool_check():
    return JSONResponse(await POOL.check_all())


@app.get("/api/pool/check")
async def api_pool_check_state():
    return JSONResponse(POOL.check_state)


@app.get("/access")
async def access_page(request: Request):
    # expired=1 是前端 401 拦截带过来的：会话中途失效时不要弹回首页，
    # 否则「/access -> / -> 401 -> /access」会形成无限重载。
    if (request.query_params.get("expired") != "1"
            and access.check_session(request.cookies.get("wb_sid", ""))):
        return RedirectResponse("/", status_code=302)
    return FileResponse(str(STATIC / "access.html"))


@app.post("/api/access/request")
async def api_access_request(req: AccessRequest, request: Request):
    d = await run_in_threadpool(access.request_code, req.email or req.user,
                                _client_ip(request), request.headers.get("user-agent", ""))
    return JSONResponse(d, status_code=200 if d.get("ok") else (429 if d.get("limited") else 400))


@app.post("/api/access/verify")
async def api_access_verify(req: AccessVerify, request: Request):
    d = await run_in_threadpool(access.verify_code, req.email or req.user,
                                req.code, _client_ip(request))
    if not d.get("ok"):
        return JSONResponse(d, status_code=429 if d.get("limited") else 400)
    resp = JSONResponse({"ok": True, "msg": d["msg"]})
    _set_session_cookie(resp, d["token"])
    return resp


@app.post("/api/access/master")
async def api_access_master(req: MasterRequest, request: Request):
    d = await run_in_threadpool(access.master_login, req.password, _client_ip(request))
    if not d.get("ok"):
        return JSONResponse(d, status_code=429 if d.get("limited") else 400)
    resp = JSONResponse({"ok": True, "msg": d["msg"]})
    _set_session_cookie(resp, d["token"])
    return resp


@app.get("/")
async def index():
    # 工作台是单页应用，改版频繁；禁止缓存，避免用户拿到旧的 index.html
    return FileResponse(str(STATIC / "index.html"),
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/{path:path}")
async def static_page(path: str):
    f = STATIC / path
    if f.is_file():
        return FileResponse(str(f))
    raise HTTPException(404, "not found")


# ============================================================
# 微信公众号「图文消息」草稿箱推送（news 类型，带正文）
# 每张图是一屏：正文图经 /uploadimg 拿到 url 嵌进 content；
# 首图经 /material/add 拿 media_id 当封面 thumb_media_id；
# access_token 走 /token，草稿走 /draft/add?access_token=。
# 推送前对每张图反复确认落盘（6×1.5s），解决「4 张只推 3 张」的竞态。
# ============================================================
# 默认不内置任何网关 / Token：必须在「接口与号池」配置页由用户自己填写，
# 避免凭据随插件包（GitHub/npm）公开，导致他人装了也能往你的公众号草稿箱推。
WX_GATEWAY = ""
WX_TOKEN = ""
# 凭据留一份在插件目录之外：插件升级 / 重装 / config.local.json 被覆盖时，
# 网关和 Token 不会跟着一起消失。这里只存本机自己的值，绝不随插件包分发。
WX_SECRETS_FILE = Path.home() / ".dsh" / "image-workbench" / "credentials.json"


def _wx_secrets() -> dict:
    try:
        d = json.loads(WX_SECRETS_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _persist_wx_secrets(gw: str, token: str) -> None:
    """配置页保存时同步写备份；空值表示「留空沿用」，不覆盖已存的值。"""
    cur = _wx_secrets()
    for k, v in (("wx_gateway", gw), ("wx_token", token)):
        v = str(v or "").strip()
        if v:
            cur[k] = v
    try:
        WX_SECRETS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = WX_SECRETS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(WX_SECRETS_FILE)
    except Exception as e:
        print("wx secrets save failed:", e)


class PushDraftItem(BaseModel):
    job_id: str
    caption: str = ""   # 正文
    title: str = ""     # 小标题（每张分镜的标题，图文模式会渲染为带色条的 h2）

class PushDraftRequest(BaseModel):
    title: str = ""
    mode: str = "news"  # "news" 图文消息（带正文+小标题） / "newspic" 贴图（纯图片）
    items: list[PushDraftItem] = []

def _wx_cfg() -> tuple[str, str]:
    cfg = load_config()
    raw_gw = str(cfg.get("wx_gateway") or "").strip()
    raw_token = str(cfg.get("wx_token") or "").strip()
    backup = _wx_secrets()
    gw = raw_gw or str(backup.get("wx_gateway") or "").strip()
    token = raw_token or str(backup.get("wx_token") or "").strip()
    if gw and "://" not in gw:        # 配置页可能只填了域名，自动补 https://
        gw = "https://" + gw
    # 配置被别的流程覆盖时自动回填，界面和推送都不再受影响
    heal = {}
    if gw and gw != raw_gw:
        heal["wx_gateway"] = gw
    if token and token != raw_token:
        heal["wx_token"] = token
    if heal:
        pool_mod.save_config(heal)
    return (gw, token)

def _wx_title(s: str, limit: int = 64) -> str:
    """微信草稿标题：上限 64 字，超了往回找标点收尾，别把最后一个词切一半。

    以前按 32 字硬切，「……发放 5 万个新名额！」会变成「……发放 5 万个新名」，
    标题和首图上那句对不上，读者一眼就看出是截断的。
    """
    t = re.sub(r"\s+", " ", str(s or "")).strip()
    if len(t) <= limit:
        return t
    cut = t[:limit]
    m = max(cut.rfind(p) for p in "，。！？；：、,.!?;:")
    return cut[:m + 1] if m >= limit * 0.6 else cut


def _wx_escape(s: str) -> str:
    return html.escape(str(s or ""), quote=False)

def _wx_resize(raw: bytes, max_edge: int = 1080) -> bytes:
    """微信正文图压成 1080 长边的 JPEG（q82）。最长边都不超 1080 时跳过缩放。"""
    from io import BytesIO
    from PIL import Image, ImageOps
    im = Image.open(BytesIO(raw))
    im = ImageOps.exif_transpose(im).convert("RGB")
    w, h = im.size
    if max(w, h) > max_edge:
        if w >= h:
            im = im.resize((max_edge, int(h * max_edge / w)), Image.LANCZOS)
        else:
            im = im.resize((int(w * max_edge / h), max_edge), Image.LANCZOS)
    buf = BytesIO()
    im.save(buf, "JPEG", quality=82)
    return buf.getvalue()

async def _wx_confirm_on_disk(job_id: str) -> Path | None:
    """反复确认图片真的落盘了再上传：6 次 × 1.5s，存在且 >1KB 才认。"""
    for _ in range(6):
        p = HISTORY.image_path(job_id)
        if p and p.is_file() and p.stat().st_size > 1024:
            return p
        await asyncio.sleep(1.5)
    return HISTORY.image_path(job_id)

async def _wx_post_media(gateway: str, token: str, img_bytes: bytes,
                         endpoint: str, retries: int = 3) -> str | None:
    """上传一张图到网关。uploadimg→返回 url（嵌正文）；material/add→返回 media_id（封面）。"""
    import httpx
    b64 = base64.b64encode(img_bytes).decode()
    payload = json.dumps({"media_b64": b64, "filename": "sticker.jpg",
                          "content_type": "image/jpeg"}).encode()
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "User-Agent": "Mozilla/5.0"}
    last_err = ""
    async with httpx.AsyncClient(trust_env=False, timeout=90) as c:
        for attempt in range(1, retries + 1):
            try:
                r = await c.post(gateway + "/" + endpoint, content=payload, headers=headers)
                d = r.json() if r.content else {}
                if endpoint == "uploadimg":
                    url = d.get("url") or d.get("media_url")
                    if url:
                        return url
                else:
                    mid = d.get("media_id") or d.get("mediaId")
                    if mid:
                        return mid
                last_err = f"{endpoint} 第{attempt}次未返回有效结果: {str(d)[:120]}"
            except Exception as e:
                last_err = f"{endpoint} 第{attempt}次异常: {e}"
            await asyncio.sleep(1.0)
    print("wx upload failed:", last_err)
    return None

async def _wx_get_token(gateway: str, token: str) -> str | None:
    import httpx
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=30) as c:
            r = await c.get(gateway + "/token",
                            headers={"Authorization": "Bearer " + token,
                                     "User-Agent": "Mozilla/5.0"})
            return (r.json() or {}).get("access_token")
    except Exception as e:
        print("wx token failed:", e)
        return None

# ---------- 图文消息（news）推送模板 ----------
# 每一屏 = 一个小标题（h2，带左侧色条）+ 正文段落 + 一张配图。
# 小标题来自每条分镜的 title 字段；若为空则只显示正文与图片，不出空标题。
# tail_html：首屏专用，在第一张图之后追加「内容要点」等区块。
# first=True 表示这是文章第一屏：标题紧贴作者行下方，不再额外留出顶部空行（否则顶部会多出一行空白）。
def _wx_prompt_lines(text: str) -> list[str]:
    """把整段中文骨架按句读拆成一条条提示词，内容一字不改。

    骨架本来就是「风格参数；画面内容；构图；不要……」的格式，按句号/分号断开
    正好是一行一条，读起来像提示词清单，不像图片说明。画幅 2:3 这类参数也留着：
    用户要的就是能直接复制去改的完整提示词。
    """
    raw = re.sub(r"\s+", " ", (text or "").strip())
    if not raw:
        return []
    return [p for p in (x.strip(" ，,、；;。") for x in re.split(r"[；;。]", raw)) if p]


def _wx_prompt_block(text: str) -> str:
    """图片下方的提示词区块：小标题 + 逐条列出，和正文说明区分开。"""
    lines = _wx_prompt_lines(text)
    if not lines:
        return ""
    label = ('<div style="font-size:12px;font-weight:700;color:#3f7d68;'
             'letter-spacing:1px;margin:0 0 5px;">提示词</div>')
    items = "".join(
        '<p style="margin:0 0 4px;font-size:13px;line-height:1.65;color:#3c5140;">· '
        + _wx_escape(x) + "</p>" for x in lines)
    return ('<div style="margin:2px 0 16px;padding:10px 12px;background:#f6f9f1;'
            'border-left:3px solid #3f7d68;border-radius:4px;">' + label + items + "</div>")


def _wx_prompt_feature(group: str) -> str:
    """按系列名取一句特色，回答「为什么要推这个风格」。

    文案跟系列一起放在 prompt_studio 的元数据里，加新系列时顺手写；
    查不到时用一段有信息量的兜底，不讲「内容丰富」这类空话。
    """
    g = re.sub(r"\s+", " ", (group or "").strip())
    for s in (prompt_studio.catalog().get("series") or []):
        if g and g in (s.get("name", ""), s.get("label", ""), s.get("id", "")):
            return s.get("wx_feature", "")
    return ("这一组按统一的构图、配色和留白规则出，换主题就能复用，"
            "风格稳定不容易翻车。")


def _wx_prompt_intro(group: str, topics: list[str], count: int) -> str:
    """提示词页专属开场白：本地拼，不调模型、不烧额度、措辞可预测。

    group 是系列名（如「新中式水墨」），topics 是本次各张的主题（如「远山」「竹影」）。
    开场黄金位置讲风格特色，提示词全文放在每张图下面。
    """
    g = re.sub(r"\s+", " ", (group or "").strip()) or "图片"
    names = [t.strip() for t in topics if t and t.strip()][:8]
    head = "今天给大家介绍一组配图。" if g == "图片" else "今天给大家介绍一组" + g + "配图。"
    if names:
        joined = "、".join(names)
        body = "这次一共做了 " + str(count) + " 张，分别是" + joined + "。"
    else:
        body = "这次一共做了 " + str(count) + " 张。"
    return head + body + _wx_prompt_feature(g)


def _wx_intro_block(text: str) -> str:
    """开场白区块：与正文同款绿色小标题，正文段落走同一套字号行高。"""
    h2 = ('<h2 style="font-size:18px;font-weight:700;color:#1f9d6b;margin:0 0 10px;'
          'padding:4px 0 4px 12px;line-height:1.45;'
          'border-left:4px solid #1f9d6b;'
          'background:linear-gradient(90deg,rgba(31,157,107,.10),rgba(31,157,107,0));">')
    p = ('<p style="margin:0 0 14px;font-size:16px;line-height:1.85;'
         'color:#3a3a3a;letter-spacing:.2px;">')
    return ('<section style="margin:0 0 22px;">' + h2 + '写在前面</h2>'
            + p + _wx_escape(text) + "</p></section>")


def _wx_news_section(title: str, caption: str, url: str, tail_html: str = "",
                     first: bool = False, zh_line: str = "") -> str:
    esc_title = _wx_escape((title or "").strip())
    esc_cap = _wx_escape((caption or "").strip())
    parts: list[str] = ['<section style="margin:0 0 22px;">']
    if esc_title:
        title_mt = "0" if first else "18px"
        parts.append(
            '<h2 style="font-size:18px;font-weight:700;color:#1f9d6b;margin:' + title_mt + ' 0 10px;'
            'padding:4px 0 4px 12px;line-height:1.45;'
            'border-left:4px solid #1f9d6b;'
            'background:linear-gradient(90deg,rgba(31,157,107,.10),rgba(31,157,107,0));">'
            + esc_title + "</h2>")
    if esc_cap:
        parts.append('<p style="margin:0 0 14px;font-size:16px;line-height:1.85;'
                     'color:#3a3a3a;letter-spacing:.2px;">' + esc_cap + "</p>")
    parts.append('<p style="text-align:center;margin:6px 0 10px;">'
                 '<img src="' + url + '" style="max-width:100%;border-radius:10px;'
                 'box-shadow:0 2px 12px rgba(0,0,0,.08);"></p>')
    # 提示词页专属：图片下方贴完整中文骨架，按句拆条，能直接复制去改
    if zh_line:
        parts.append(_wx_prompt_block(zh_line))
    if tail_html:
        parts.append(tail_html)
    parts.append("</section>")
    return "".join(parts)


def _wx_lead_block(points: list[str]) -> str:
    """首图下方的「内容要点」区块：同款 h2 + 每条一个段落，紧扣事实、不抒情。"""
    h2 = ('<h2 style="font-size:18px;font-weight:700;color:#1f9d6b;margin:16px 0 10px;'
          'padding:4px 0 4px 12px;line-height:1.45;'
          'border-left:4px solid #1f9d6b;'
          'background:linear-gradient(90deg,rgba(31,157,107,.10),rgba(31,157,107,0));">'
          "内容要点</h2>")
    ps = []
    for pt in points[:5]:
        ps.append('<p style="margin:0 0 8px;font-size:15px;line-height:1.7;'
                  'color:#3a3a3a;letter-spacing:.2px;">' + _wx_escape(pt) + "</p>")
    return '<section style="margin:14px 0 4px;">' + h2 + "".join(ps) + "</section>"


def _wx_parse_points(raw: str) -> list[str]:
    """解析模型返回的要点 JSON 数组，清洗成带「· 」前缀的要点列表。"""
    raw = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", (raw or "").strip())
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        d = json.loads(raw)
    except Exception:
        m = re.search(r"\[[\s\S]*\]", raw)
        if not m:
            return []
        try:
            d = json.loads(m.group(0))
        except Exception:
            return []
    if not isinstance(d, list) or not d:
        return []
    out = []
    for x in d:
        s = _wx_clean_line(x, 44)
        if not s or not re.search(r"[一-鿿]", s):
            continue
        # 模型偶尔会把「正文未注明日期」这种交代材料的话写进要点，读者看了莫名其妙，直接丢
        if _WX_META.search(s):
            continue
        out.append("· " + re.sub(r"^\s*·\s*", "", s))
    return out[:5]


# 带明确时间的句子要顶到要点第一条：读者第一眼就得知道「什么时候发生了什么」。
# 强时间＝具体日期；弱时间＝今天/昨日这类相对说法，仅在没有具体日期时兜底。
_WX_TIME_STRONG = re.compile(
    r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]"
    r"|\d{1,2}\s*月\s*\d{1,2}\s*[日号]"
    r"|\d{4}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2}"
)
_WX_TIME_WEAK = re.compile(r"今天|今日|昨天|昨日|前天|本周|上周|本月|当月")
# 核心动作决定「这条是不是中心思想」。「推出」太宽泛（推出新品 / 推出优惠）不算核心，
# 只有发布、上线、开源、宣布这类硬事件才配占正位
_WX_CORE_ACT = re.compile(r"发布|上线|开源|宣布|官宣|融资|收购|获批|任命|辞任|离职|上市|发售")
_WX_ACT = re.compile(
    r"发布|上线|开源|宣布|推出|公布|官宣|开售|预售|定档|生效|"
    r"融资|收购|获批|任命|辞任|离职|接入|开放|上市|发售"
)
# 促销与流程性日期（限时优惠、报名截止）不算中心思想，别让它把正位占了
_WX_PROMO = re.compile(r"优惠|折扣|促销|限时|补贴|红包|代金券|券后")
_WX_MINOR = re.compile(r"截止|报名|开奖|抽奖|结束|敬请期待")
# 交代材料本身的话（「正文未注明」「本文」）不能出现在读者看的要点里
_WX_META = re.compile(r"正文未|文中未|正文没|文中没|本文|上文|上述|综上|据材料|从内容看")
_WX_TIME_MIN = 4      # 到这个分才算「够格当中心思想」


def _wx_lead_from_seg(seg: str) -> str:
    """从一段原文里抠「几月几日发生了什么」：先按逗号凑到日期+核心动作，
    凑不齐再往后扫带日期的事实句。抠不出来返回空，绝不自己编日期。"""
    seg = re.sub(r"\s+", " ", str(seg or "")).strip()
    if not seg:
        return ""
    first = re.split(r"[。！？!?]", seg)[0]
    # 综述第一句常常是一长串参数罗列，按逗号累加，凑到「日期 + 核心动作」就收
    acc = ""
    for piece in re.split(r"[，；;]", first):
        acc = (acc + "，" + piece) if acc else piece
        if (len(acc) >= 8 and _WX_TIME_STRONG.search(acc)
                and _WX_CORE_ACT.search(acc)):
            return _wx_clean_line(acc, 44)
        if len(acc) > 60:
            break
    # 第一句没写日期：往后找带日期的事实句，促销和报名截止这类跳过
    for sent in re.split(r"(?<=[。！？!?])", seg):
        if not _WX_TIME_STRONG.search(sent):
            continue
        if _WX_PROMO.search(sent) or _WX_MINOR.search(sent):
            continue
        head = re.split(r"[，；;]", sent)[0]
        pick = head if (_WX_CORE_ACT.search(head) and len(head) >= 10) else sent
        return _wx_clean_line(pick, 44)
    return ""


def _wx_story_lead(prompt: str) -> str:
    """热点选题的原文第一句：从 prompt 里存的「综述：…」抠出时间和事件。

    热点原文第一句本身就是「谁 + 几月几日 + 发布了什么」，这比让模型从各屏正文
    回头提炼可靠得多——提炼环节最容易把日期压成「近日」，或者干脆当冗余删掉。
    抠不出来就返回空，绝不自己补日期。
    """
    m = re.search(r"综述：\s*([^\n]+)", str(prompt or ""))
    if not m:
        return ""
    return _wx_lead_from_seg(m.group(1))


def _wx_doc_lead(doc_body: str) -> str:
    """手动输入选题时的中心思想：从整篇正文的首句抠时间和事件。

    热点选题有「综述：」可依赖，手动选题没有；但它的正文第一段开头就是
    「谁 + 几月几日 + 发布了什么」。只取首句（最多两段），不扫全文，避免把
    后面的促销价或截止日误当成中心思想。抠不出来返回空，绝不补日期。
    """
    text = _plain_text(doc_body)
    if not text:
        return ""
    head = re.split(r"(?<=[。！？!?])\s*", text, maxsplit=4)
    return _wx_lead_from_seg("".join(head[:2]))


def _wx_pts_key(s: str) -> str:
    """要点去重用的指纹：去掉「· 」、空白和标点再比，避免「Qwen 团队 11 月 16 日」
    和「Qwen团队11月16日」被当成两句不同的话。"""
    t = re.sub(r"^\s*·\s*", "", str(s or ""))
    return re.sub(r"[^\w\u4e00-\u9fff]", "", t)[:12]


def _wx_lead_same_key(s: str) -> str:
    """判断某条要点是不是在复述 lead 的同一件事：抹掉日期和「于」再比前 14 字。

    lead 带日期、AI 提炼的那条不带，两者的普通指纹不一样，会同时留在要点里
    （「11 月 18 日发布 Astra」和「发布 Astra 面向复杂创作」）。这里按事件主体
    再比一次，把重复的那条去掉，别让读者连读两句同一件事。
    """
    t = re.sub(r"^\s*·\s*", "", str(s or "")).strip()
    t = _WX_TIME_STRONG.sub("", t).replace("于", "")
    return re.sub(r"[^\w\u4e00-\u9fff]", "", t)[:14]


def _wx_timed_first(points: list[str], screens: list[dict],
                    lead: str = "") -> list[str]:
    """把带明确时间的那条提到第一句，作为整篇的中心思想。

    正解是热点原文第一句（lead），它天生写着「几月几日发生了什么」，直接顶上去；
    拿不到时才退两步：已有的带时间要点置顶（优先「日期 + 发布/上线」这类动作句，
    别让「某日截止报名」占了正位），再不行从正文里抠一句带日期的事实补第一条。
    """
    pts = [p for p in (points or []) if str(p).strip()]
    hint = re.sub(r"^\s*·\s*", "", str(lead or "")).strip()
    if hint and _WX_TIME_STRONG.search(hint):
        # 提炼出来的要点常和原文第一句重复：既要按原指纹去重，也要按「抹掉日期
        # 和连接词」的事件指纹去重，免得「11 月 18 日发布 X」和「发布 X」并存
        key = _wx_pts_key(hint)
        same = _wx_lead_same_key(hint)
        pts = [p for p in pts if _wx_pts_key(p) != key and _wx_lead_same_key(p) != same]
        return ["· " + hint] + pts
    if not pts:
        return pts

    def score(p: str) -> int:
        strong = bool(_WX_TIME_STRONG.search(p))
        if not (strong or _WX_TIME_WEAK.search(p)):
            return 0
        # 具体日期 4 / 今天这类相对时间 3；核心动作 +2、次要动作 +1
        s = (4 if strong else 3) + (2 if _WX_CORE_ACT.search(p)
                                   else 1 if _WX_ACT.search(p) else 0)
        # 促销价、报名截止这类日期不是中心思想，压下去；句子里另带发布/上线则从轻
        if _WX_PROMO.search(p) or _WX_MINOR.search(p):
            s -= 1 if _WX_CORE_ACT.search(p) else 3
        return s

    best = max(range(len(pts)), key=lambda i: (score(pts[i]), -i))
    if score(pts[best]) >= _WX_TIME_MIN:
        return [pts[best]] + [p for i, p in enumerate(pts) if i != best]

    # 要点里没有够格的：从正文抠一句带具体日期的事实补到第一位。
    # 先找「日期 + 核心动作」，没有再放宽到任意日期句；促销/截止类一律跳过，
    # 否则「11 月 11 日起限时优惠」会被当成整篇的中心思想。
    caps: list[str] = []
    for sc in screens or []:
        cap = re.sub(r"\s+", " ", str(sc.get("caption") or "")).strip()
        if cap:
            caps.extend(re.split(r"(?<=[。！？!?])", cap))
    for need_core in (True, False):
        for sent in caps:
            if not _WX_TIME_STRONG.search(sent):
                continue
            if _WX_PROMO.search(sent) or _WX_MINOR.search(sent):
                continue
            if need_core and not _WX_CORE_ACT.search(sent):
                continue
            line = _wx_clean_line(sent, 44)
            if line and re.search(r"[一-鿿]", line):
                return ["· " + re.sub(r"^\s*·\s*", "", line)] + pts

    # 一条够格的都没有：至少别让促销 / 截止这类日期占着第一句，往下沉一位
    if pts and 0 < score(pts[0]) < _WX_TIME_MIN:
        return pts[1:] + [pts[0]]
    return pts


def _wx_lead_fallback(screens: list[dict]) -> list[str]:
    """AI 不可用时的兜底：取前 3 屏正文第一句当作要点。"""
    out = []
    for sc in screens[:3]:
        c = re.sub(r"\s+", "", (sc.get("caption") or "").strip())
        if not c:
            continue
        first = re.split(r"(?<=[。！？!?])", c)[0].strip()[:44]
        if first and re.search(r"[一-鿿]", first):
            out.append("· " + first)
        if len(out) >= 3:
            break
    return out


async def _wx_lead_summary(topic: str, screens: list[dict],
                           lead: str = "") -> list[str]:
    """从本期图文正文提炼 3-5 条事实要点，放在首图下方。AI 不可用/非法时降级。

    lead 是热点原文的第一句（时间和事件），有它就直接占第一条，不让提炼环节
    把日期磨掉。没有它才靠正文和模型。
    """
    lines = []
    for i, sc in enumerate(screens[:12], 1):
        t = re.sub(r"\s+", " ", (sc.get("title") or "").strip())[:40]
        c = re.sub(r"\s+", " ", (sc.get("caption") or "").strip())[:200]
        if t or c:
            lines.append(f"{i}. 小标题：{t}｜正文：{c}")
    if not lines:
        return ["· " + lead] if (lead and _WX_TIME_STRONG.search(lead)) else []
    prompt = (
        "你是公众号编辑，下面是一期图文的内容（各屏小标题与正文）。请提炼 3 到 5 条「内容要点」，"
        "放在首图下方给读者快速过一遍。\n"
        "要求：\n"
        "- 第一条是整篇的中心思想：如果本期讲的是某月某日发布、上线、开源、宣布、收购这类事件，"
        "第一条必须点明「几月几日发生了什么」，日期放在句首，不要写成「近日」「日前」\n"
        "- 正文里写了日期的，日期必须原样保留；正文没写日期就不要补，"
        "也不要写「近日」「日前」这种模糊说法\n"
        "- 不知道具体日期时，直接写事件本身，绝对不要写「正文未注明」「文中未提」「本文」这类元描述\n"
        "- 不要出现「正文」「本文」「上述」「综上」这类指代材料本身的词\n"
        "- 限时优惠、报名截止这类日期不算中心思想，不要放在第一条\n"
        "- 第一条必须是能一眼看出「什么时候发生了什么」的事实，不要写成泛泛的行业判断\n"
        "- 其余几条按重要性往下排，补关键数字、条件、影响\n"
        "- 只说清楚事实，不抒情、不喊口号、不写金句、不复述小标题原话\n"
        "- 每条是一句完整的话，不超过 40 字，直接点出关键信息（数字、人物、结论）\n"
        "- 禁止空词大词：坚持、努力、重要、重视、关键、认知、思维、突破、赋能、打造、助力、"
        "旨在、标志着、大家都知道、我们要、一定要\n"
        "- 不要破折号、不要弯引号（用「」）、不要加粗、不要 emoji、不要 markdown\n"
        "- 只输出一个 JSON 数组，元素是字符串，不要解释，不要代码块\n\n"
        f"本期标题：{(topic or '').strip() or '（无）'}\n"
        "本期内容：\n" + "\n".join(lines)
    )
    # 推送是同步等结果的：号池聊天通道动辄 20s+，再叠加内部 3 次重试会把
    # 「推送中」拖到几分钟。这里硬限时 8s，超时立刻用本地兜底，不让润色拖垮推送。
    async def _ask():
        return await pool_mod.chat_once(prompt, max_tokens=400, temperature=0.4, timeout=8)
    try:
        raw = await asyncio.wait_for(_ask(), timeout=9)
        pts = _wx_parse_points(raw)
        if pts:
            return _wx_timed_first(pts, screens, lead)
    except Exception as e:
        print("wx lead summary AI failed:", e)
    return _wx_timed_first(_wx_lead_fallback(screens), screens, lead)


_WX_FOLLOW = "觉得有用，点个「关注」，我会持续分享能落地的 AI 新技术、新玩法。"
_WX_BRAND_TAG = "#Bluxe的AI办公笔记"


def _wx_topic_key(topic: str, screens: list[dict]) -> str:
    """从文章标题或第一屏小标题里抠一个本期主题词，供兜底文案使用。"""
    raw = (topic or "").strip()
    if not raw and screens:
        raw = (screens[0].get("title") or "").strip()
    raw = re.sub(r"^\s*\d+\s*[｜|、.:：\-]\s*", "", raw)
    raw = re.sub(r"[\s#《》「」“”\"'，,。！!？?]+", "", raw)
    return raw[:12] or "这期内容"


def _wx_clean_line(s: str, limit: int) -> str:
    """清洗模型输出：去 markdown 残留、弯引号、破折号，压成单行并限长。"""
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(s or "")).strip()
    s = s.replace("**", "").replace("`", "")
    s = s.replace("“", "「").replace("”", "」").replace("‘", "「").replace("’", "」")
    s = s.replace("——", "，").replace("—", "，").replace("–", "，")
    s = re.sub(r"\s+", " ", s).strip().strip('"\'')
    return s[:limit]


def _wx_parse_footer(raw: str) -> dict:
    """解析模型给的结尾 JSON，字段不齐直接抛，交给调用方降级。"""
    raw = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", (raw or "").strip())
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        d = json.loads(raw)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            raise ValueError("结尾文案不是 JSON")
        d = json.loads(m.group(0))
    if not isinstance(d, dict):
        raise ValueError("结尾文案不是对象")
    out = {
        "closing": _wx_clean_line(d.get("closing"), 90),
        "quote": _wx_clean_line(d.get("quote"), 50),
        "discuss": _wx_clean_line(d.get("discuss"), 60),
        "follow": _WX_FOLLOW,
    }
    tags = [t for t in dict.fromkeys(re.findall(r"#[^\s#]+", str(d.get("tags") or "")))][:6]
    if _WX_BRAND_TAG not in tags:
        tags.append(_WX_BRAND_TAG)
    out["tags"] = " ".join(tags)
    for k in ("closing", "quote", "discuss", "tags"):
        if not out[k] or not re.search(r"[一-鿿]", out[k]):
            raise ValueError("结尾文案字段缺失：" + k)
    return out


def _wx_footer_fallback(topic: str, screens: list[dict]) -> dict:
    """AI 不可用时的兜底：也紧扣本期主题，不再塞通用 AI 金句。"""
    key = _wx_topic_key(topic, screens)
    words: list[str] = []
    for sc in screens[:4]:
        t = re.sub(r"^\s*\d+\s*[｜|、.:：\-]\s*", "", (sc.get("title") or "").strip())
        t = re.sub(r"[\s#《》「」“”\"'，,。！!？?]+", "", t)[:8]
        if t and t not in words:
            words.append(t)
    tags = ["#" + w for w in words[:3]] + [_WX_BRAND_TAG]
    step = words[0] if words else key
    focus = words[1] if len(words) > 1 else key
    return {
        "closing": f"这期聊到的「{key}」，看着是小事，真上手才知道卡在哪一步。"
                   f"今晚先挑其中一条试一次，做过一遍，再回来看这几张图会有不一样的感受。",
        "quote": f"把「{step}」这一步做实了，比多收藏十篇教程管用。",
        "discuss": f"关于「{focus}」，你踩过哪一次坑？评论区说说，我挑几条写进下一期。",
        "follow": _WX_FOLLOW,
        "tags": " ".join(tags),
    }


async def _wx_footer_content(topic: str, screens: list[dict]) -> dict:
    """按这一期图文的标题和正文现写结尾；没配号池/限流/返回非法时静默降级。"""
    lines = []
    for i, sc in enumerate(screens[:12], 1):
        t = re.sub(r"\s+", " ", (sc.get("title") or "").strip())[:40]
        c = re.sub(r"\s+", " ", (sc.get("caption") or "").strip())[:160]
        lines.append(f"{i}. 小标题：{t}｜正文：{c}")
    if not any((sc.get("title") or sc.get("caption") or "").strip() for sc in screens):
        return _wx_footer_fallback(topic, screens)   # 纯图片没文字，别让模型瞎编
    prompt = (
        "你是公众号编辑，要给下面这期图文写结尾。只输出一个 JSON 对象，字段：\n"
        "closing：60 字以内的收尾感悟，紧扣本期具体主题，写一个具体场景或一个能上手的动作，"
        "可以带一点人生感悟或正能量，不要讲道理\n"
        "quote：30 字以内的一句金句，紧扣本期主题，口语、有画面\n"
        "discuss：35 字以内，一个引导读者在评论区讨论的具体问题，必须和本期主题相关\n"
        "tags：4 到 6 个与本期主题相关的中文话题标签，空格分隔，每个以 # 开头\n"
        "要求：\n"
        "- 只写本期内容里真实出现的东西。本期没讲 AI、工具、效率，就一个字都不要提它们\n"
        "- 禁止空词大词：坚持、努力、重要、重视、关键、认知、思维、突破、赋能、打造、助力、"
        "旨在、标志着、大家都知道、我们要、一定要\n"
        "- 不要破折号、不要弯引号（用「」）、不要加粗、不要 emoji、不要 markdown、"
        "不要碎片化短句、不要复述标题、不要写「以上就是本期内容」\n"
        "- 只输出 JSON，不要解释，不要代码块\n\n"
        f"本期标题：{(topic or '').strip() or '（无）'}\n"
        "本期分镜：\n" + "\n".join(lines)
    )
    # 同上：结尾文案是润色项，硬限时 8s，超时用本地兜底，别让推送卡在这里
    async def _ask():
        return await pool_mod.chat_once(prompt, max_tokens=500, temperature=0.7, timeout=8)
    try:
        raw = await asyncio.wait_for(_ask(), timeout=9)
        return _wx_parse_footer(raw)
    except Exception as e:
        print("wx footer AI failed:", e)
        return _wx_footer_fallback(topic, screens)


def _wx_prompt_footer(group: str | list[str], topics: list[str], count: int) -> dict:
    """提示词配图专属结尾：本地拼，不调模型。

    这类图文没有新闻正文，AI 结尾会写成「这期聊到的话题」，和一张张配图对不上。
    结尾按读者真正能做的事写：把提示词拿走、换个主题复用、说下期想看什么。
    标签按实际出图系列取（水墨画 / 微缩场景 / 旅行海报…），不拿「三组配图」这类
    场合词凑数；查不到系列就不硬编题材标签，只保留账号固定标签。
    """
    groups = [group] if isinstance(group, str) else list(group or [])
    groups = [re.sub(r"\s+", " ", (g or "").strip()) for g in groups]
    groups = [g for g in groups if g]
    names = [t.strip() for t in topics if t and t.strip()][:3]
    subject = "、".join(names) if names else ("、".join(groups) if groups else "图片")

    all_series = prompt_studio.catalog().get("series") or []
    tag_lists: list[list[str]] = []
    for g in groups:
        for s in all_series:
            if g in (s.get("name", ""), s.get("label", ""), s.get("id", "")):
                tag_lists.append([t for t in (s.get("wx_tags") or []) if t.startswith("#")])
                break
    tags: list[str] = []
    if len(tag_lists) > 1:
        # 一次推多个系列：每个只取一个主标签，别让前两个把名额吃光
        for lst in tag_lists:
            if lst and lst[0] not in tags:
                tags.append(lst[0])
    else:
        tags = list((tag_lists[0] if tag_lists else [])[:3])
    tags = tags[:5] + ["#提示词", _WX_BRAND_TAG]
    return {
        "closing": ("这组图一共 " + str(count) + " 张，主题是" + subject + "。"
                    "每张下面的提示词就是出图时用的原文，复制出去换个主题词就能再用一次。"),
        "quote": "存一条能用的提示词，比收藏十张好看的图更划算。",
        "discuss": "你最想用哪套风格做自己的封面？评论区说个主题，我下一批按它出。",
        "follow": _WX_FOLLOW,
        "tags": " ".join(dict.fromkeys(tags)),
    }


def _wx_news_footer(data: dict) -> str:
    """图文消息结尾：版式与正文每一屏完全一致（同款 h2 + 同款正文段落），仅 news 追加。"""
    h2 = ('<h2 style="font-size:18px;font-weight:700;color:#1f9d6b;margin:0 0 10px;'
          'padding:4px 0 4px 12px;line-height:1.45;'
          'border-left:4px solid #1f9d6b;'
          'background:linear-gradient(90deg,rgba(31,157,107,.10),rgba(31,157,107,0));">')
    p = ('<p style="margin:0 0 14px;font-size:16px;line-height:1.85;'
         'color:#3a3a3a;letter-spacing:.2px;">')
    p_gap = ('<p style="margin:22px 0 14px;font-size:16px;line-height:1.85;'
             'color:#3a3a3a;letter-spacing:.2px;">')
    p_end = ('<p style="margin:0;font-size:16px;line-height:1.85;'
             'letter-spacing:.2px;color:#1f9d6b;">')
    parts = ['<section style="margin:0 0 22px;">', h2, '写在最后', '</h2>']
    parts.append(p + _wx_escape(data["closing"]) + "</p>")
    parts.append(p + _wx_escape(data["quote"]) + "</p>")
    parts.append(p + "💬 " + _wx_escape(data["discuss"]) + "</p>")
    parts.append(p_gap + "⭐ " + _wx_escape(data["follow"]) + "</p>")
    parts.append(p_end + _wx_escape(data["tags"]) + "</p>")
    parts.append("</section>")
    return "".join(parts)


@app.post("/api/push_wechat_draft")
async def api_push_wechat_draft(req: PushDraftRequest):
    """把一批生成的图推到微信公众号草稿箱。

    mode="news"    → 图文消息（带正文+小标题，每屏一张图）
    mode="newspic" → 贴图（纯图片，无正文；每屏一张图，最多 20 张）
    """
    import httpx
    if not req.items:
        raise HTTPException(400, "没有要推送的图片")
    mode = (req.mode or "news").strip().lower()
    if mode not in ("news", "newspic"):
        raise HTTPException(400, "mode 只能是 news 或 newspic，收到：" + str(req.mode))
    if len(req.items) > 20:
        raise HTTPException(400, "微信一次最多 20 张，当前 " + str(len(req.items)))
    gateway, token = _wx_cfg()
    if not gateway or not token:
        return JSONResponse({"ok": False, "error": "未配置微信网关：请在「接口与号池」配置页填写微信网关地址和 Token"})

    # 先逐张确认落盘并压缩，得到本地图字节（后面两种模式复用）
    prepared: list[dict] = []   # {job_id, title, caption, jpg}
    errors: list[str] = []
    for it in req.items:
        p = await _wx_confirm_on_disk(it.job_id)
        if not p or not p.is_file():
            errors.append("找不到图片或尚未落盘: " + it.job_id)
            continue
        try:
            jpg = _wx_resize(p.read_bytes())
        except Exception as e:
            errors.append("压缩失败: " + it.job_id + " " + str(e)[:80])
            continue
        prepared.append({"job_id": it.job_id, "title": it.title or "",
                         "caption": it.caption or "", "jpg": jpg})
    if not prepared:
        return JSONResponse({"ok": False, "error": "没有成功读取任何图片", "errors": errors})

    if mode == "newspic":
        # 贴图：每张都要永久素材 media_id
        media_ids: list[str] = []
        for it in prepared:
            mid = await _wx_post_media(gateway, token, it["jpg"], "material/add", retries=3)
            if not mid:
                errors.append("贴图素材上传失败: " + it["job_id"])
                continue
            media_ids.append(mid)
        if not media_ids:
            return JSONResponse({"ok": False, "error": "没有成功上传任何贴图", "errors": errors})
        article = {
            "article_type": "newspic",
            "title": _wx_title((req.title or "").strip() or "AI 生成的贴图"),
            "image_info": {"image_list": [{"image_media_id": m} for m in media_ids]},
            "need_open_comment": 0,
            "only_fans_can_comment": 0,
        }
        wx_token = await _wx_get_token(gateway, token)
        if not wx_token:
            return JSONResponse({"ok": False, "error": "无法获取微信 access_token", "errors": errors})
        payload = json.dumps({"articles": [article]}, ensure_ascii=False).encode()
        url = gateway + "/draft/add" + ("?access_token=" + wx_token)
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=30) as c:
                r = await c.post(url, content=payload,
                                headers={"Authorization": "Bearer " + token,
                                         "Content-Type": "application/json",
                                         "User-Agent": "Mozilla/5.0"})
                return JSONResponse({"ok": True, "status": r.status_code, "mode": "newspic",
                                     "screens": len(media_ids), "pushed": len(media_ids),
                                     "body": r.text[:500], "errors": errors})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e), "errors": errors})

    # ---- news 图文消息 ----
    screens: list[dict] = []        # 每屏：{title, caption, url, zh_line}
    thumb_media_id: str | None = None
    # 提示词页专属：这批图里若有 source=prompt 的记录，正文改成「开场白 + 每图一份完整提示词」。
    # 单图 / 多图 / 文案出的图没有 source，读历史拿不到，就走原来的正文逻辑，一行不动。
    prompt_group = ""
    prompt_topics: list[str] = []
    has_prompt = False
    for idx, it in enumerate(prepared):
        url = await _wx_post_media(gateway, token, it["jpg"], "uploadimg", retries=3)
        if not url:
            errors.append("正文图上传失败: " + it["job_id"])
            continue
        rec = HISTORY.get(it["job_id"]) or {}
        is_prompt = (rec.get("source") or "") == "prompt"
        zh_line = (rec.get("prompt_zh") or "").strip() if is_prompt else ""
        if is_prompt:
            has_prompt = True
            if not prompt_group:
                prompt_group = (rec.get("group") or "").strip()
            prompt_topics.append((it["title"] or rec.get("topic") or "").strip())
        screens.append({"title": it["title"], "caption": it["caption"],
                        "url": url, "zh_line": zh_line})
        if idx == 0:
            thumb_media_id = await _wx_post_media(gateway, token, it["jpg"], "material/add", retries=3)
    if not screens:
        return JSONResponse({"ok": False, "error": "没有成功上传任何图片", "errors": errors})
    if not thumb_media_id:
        return JSONResponse({"ok": False, "error": "封面 media_id 未取得（正文图已传完，material/add 失败）",
                             "errors": errors})
    # 拼带小标题+正文+插图的 HTML；结尾按本期文案现写，AI 不可用时自动降级
    # 首图下方追加「内容要点」：从本期正文提炼 3-5 条事实，直接说清关键信息
    # 热点选题的原文第一句天生带着「几月几日 + 发生了什么」（prompt 里存着事件综述），
    # 直接拿它当中心思想，别指望模型从各屏正文回头提炼——那一步最会把日期磨成「近日」
    lead_hint = ""
    for it in prepared:
        rec = HISTORY.get(it["job_id"]) or {}
        lead_hint = _wx_story_lead(rec.get("prompt") or "")
        if not lead_hint:
            lead_hint = _wx_doc_lead(rec.get("doc_body") or "")
        if lead_hint:
            break
    # 要点和结尾两处润色彼此独立，并发跑：原本串行 20s+20s，现在只等最慢那一个。
    # 各自内部已有 8s 硬超时 + 本地兜底，推送不会再被号池聊天通道拖住。
    if has_prompt:
        # 提示词页这批图没有新闻正文：要点与结尾都改成模板，两次 AI 调用都省掉。
        # AI 结尾会写成「这期聊到的话题」，配一组提示词图读起来对不上。
        lead_points, footer_data = [], _wx_prompt_footer(prompt_group, prompt_topics, len(screens))
    else:
        lead_points, footer_data = await asyncio.gather(
            _wx_lead_summary(req.title, screens, lead_hint),
            _wx_footer_content(req.title, screens),
        )
    if lead_points is None:
        lead_points = []
    intro_text = _wx_prompt_intro(prompt_group, prompt_topics, len(screens)) if has_prompt else ""
    sections = []
    if intro_text:
        # 开场白放最前，讲清这是哪个系列、这次有哪几张
        sections.append(_wx_intro_block(intro_text))
    for i, sc in enumerate(screens):
        tail = "" if has_prompt else (_wx_lead_block(lead_points) if (i == 0 and lead_points) else "")
        sections.append(_wx_news_section(sc["title"], sc["caption"], sc["url"],
                                         tail_html=tail, first=(i == 0),
                                         zh_line=(sc.get("zh_line") or "")))
    parts = sections + [_wx_news_footer(footer_data)]
    content_html = (
        '<div style="font-size:16px;line-height:1.85;color:#3a3a3a;letter-spacing:.2px;'
        "font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB',"
        "'Microsoft YaHei',sans-serif;padding:2px 2px 20px;\">"
        + "".join(parts) + "</div>"
    )
    first_title = _wx_escape((screens[0]["title"] or "").strip())
    first_cap = (screens[0]["caption"] or "").strip()
    # 摘要优先用要点第一条：那句带时间的中心思想，订阅号列表里一眼就能看到「发生了什么」，
    # 没提炼出来才退回「首屏小标题：首屏正文」
    lead_line = re.sub(r"^\s*·\s*", "", (lead_points[0] if lead_points else "")).strip()
    digest = (intro_text or lead_line or ((first_title + "：" if first_title else "") + first_cap))[:64]
    title = _wx_title((req.title or "").strip() or "AI 生成的图文")
    wx_token = await _wx_get_token(gateway, token)
    if not wx_token:
        return JSONResponse({"ok": False, "error": "无法获取微信 access_token", "errors": errors})
    article = {
        "title": title,
        "author": "Bluxe",
        "digest": digest,
        "content": content_html,
        "thumb_media_id": thumb_media_id,
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
    }
    payload = json.dumps({"articles": [article]}, ensure_ascii=False).encode()
    url = gateway + "/draft/add" + ("?access_token=" + wx_token)
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=30) as c:
            r = await c.post(url, content=payload,
                            headers={"Authorization": "Bearer " + token,
                                     "Content-Type": "application/json",
                                     "User-Agent": "Mozilla/5.0"})
            return JSONResponse({"ok": True, "status": r.status_code, "mode": "news",
                                 "screens": len(screens), "pushed": len(screens),
                                 "body": r.text[:500], "errors": errors})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e), "errors": errors})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8020, log_level="info")

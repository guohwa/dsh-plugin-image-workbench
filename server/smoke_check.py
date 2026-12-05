"""本地生图工作台冒烟：符号断言 + 全量读接口 + 一次真实端到端出图。

用法：
  .venv/Scripts/python.exe smoke_check.py           # 全量（含真实出图，约 1 分钟）
  .venv/Scripts/python.exe smoke_check.py --quick   # 只跑符号与读接口
"""
from __future__ import annotations

import asyncio, json, pathlib, sys, tempfile, time
from datetime import datetime
import httpx

BASE = 'http://127.0.0.1:8092'
QUICK = '--quick' in sys.argv
ROOT = pathlib.Path(__file__).resolve().parent
passed = failed = 0


def ok(name, cond, detail=''):
    global passed, failed
    if cond:
        passed += 1
        print('PASS  ' + name + (('  ' + str(detail)) if detail else ''))
    else:
        failed += 1
        print('FAIL  ' + name + (('  ' + str(detail)) if detail else ''))


# ---- 1) 离线符号断言：抓「语法合法但符号丢失」 ----
print('=== 1. 关键符号 ===')
sys.path.insert(0, str(ROOT))
import app, pool, pool_admin, pool_service, composer, history, imaging, catalog, access, drafts, novel_overlay
import hot_facts, prompt_studio
for mod, names in [
    # 提示词工坊：独立分组，接口在就说明没被别的改动顺手删掉
    (prompt_studio, ['catalog', 'build', 'PRESETS_DATA', '_find', '_split_colors']),
    (app, ['app', 'POOL', 'HISTORY', 'DRAFTS', 'CATALOG', 'api_generate',
           'api_compose', '_finish_with_replace']),
    (pool, ['PoolManager', 'load_config', 'pool_api_key', 'raise_for_response',
            'size_for_ratio', 'pool_home', 'pool_admin_key']),
    # 号池面板：导入账号 / 删号 / 签发 Key 全靠这几个入口，缺一个面板就是死的
    (pool_admin, ['panel', 'import_accounts', 'delete_accounts', 'set_status',
                  'ensure_key', 'parse_tokens', 'parse_import', '_parse_dash_row',
                  'IMPORT_FIELDS', 'target']),
    # 工作台自带号池：进程生命周期全在这里，不再有独立号池插件
    (pool_service, ['status', 'start', 'stop', 'restart', 'bootstrap',
                    'ensure_admin_key', 'set_auto_start', 'start_watchdog', 'view']),
    (composer, ['compose']),
    (history, ['History']),
    (imaging, ['ensure', 'ensure_all', 'variant_path']),
    (catalog, ['build']),
    (drafts, ['Drafts']),
]:
    for n in names:
        ok(f'{mod.__name__}.{n}', hasattr(mod, n))

# 参考图模式（style=只借画风 / full=完整复刻，对齐漫画工作台的身份/姿势解耦思路）
_src_index = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
ok('GenRequest 默认 ref_mode=style', app.GenRequest(mode='image', topic='t').ref_mode == 'style')
ok('ComposeRequest 默认 ref_mode=style', app.ComposeRequest().ref_mode == 'style')
ok('REF_FUSION 只借风格不抄内容',
   '借鉴风格' in composer.REF_FUSION and '复制这张图' in composer.REF_FUSION)
ok('REF_FUSION_FULL 身份照参考图、其余听提示词（不再整张照抄让组合失效）',
   '人物身份、性别、五官与年龄以参考图为准' in composer.REF_FUSION_FULL
   and '其余一律服从提示词' in composer.REF_FUSION_FULL
   and '不要整张照抄参考图' in composer.REF_FUSION_FULL)
_r1 = app.GenRequest(mode='image', topic='t'); _r1.ref_id = 'x'; _r1.ref_mode = 'style'; _r1.prompt = None
_r2 = app.GenRequest(mode='image', topic='t'); _r2.ref_id = 'x'; _r2.ref_mode = 'full'; _r2.prompt = None
ok('build_image_prompt 按 ref_mode 走不同指令',
   '借鉴风格' in app.build_image_prompt(_r1)
   and '其余一律服从提示词' in app.build_image_prompt(_r2)
   and app.build_image_prompt(_r1) != app.build_image_prompt(_r2))
ok('build_image_prompt 已有 prompt 也把参考约束拼在最前（不丢约束）',
   app.build_image_prompt(app.GenRequest(mode='image', topic='t', ref_id='x',
                                        ref_mode='style', prompt='用户自己的提示词正文')).startswith('参考我上传的这张图'))
ok('build_image_prompt 无参考图时不塞入约束',
   '参考我上传的这张图' not in app.build_image_prompt(app.GenRequest(mode='image', topic='t', prompt='纯文案')))
_sel = {'style': None, 'layout': None, 'color': None}
ok('build_prompt 不把参考约束写进展示用提示词（避免像「代码」混进用户文案）',
   '借鉴风格' not in composer.build_prompt({'title': 't', 'body': 'b'}, _sel, '3:4', [], False, 'normal', ref=True, ref_mode='style')
   and '复制这张图' not in composer.build_prompt({'title': 't', 'body': 'b'}, _sel, '3:4', [], False, 'normal', ref=True, ref_mode='full'))
ok('前端参考图卡片带「参考图模式」下拉',
   'id="refMode"' in _src_index and '只借画风' in _src_index and '完整复刻参考图' in _src_index)
ok('前端 payload 与 composeBody 透传 ref_mode', 'ref_mode: state.refMode' in _src_index)
ok('PoolManager._execute', callable(getattr(pool.PoolManager, '_execute', None)))
ok('PoolManager.snapshot', callable(getattr(pool.PoolManager, 'snapshot', None)))
ok('PoolManager.check_all', callable(getattr(pool.PoolManager, 'check_all', None)))
ok('PoolManager.cancel_all', callable(getattr(pool.PoolManager, 'cancel_all', None)))
ok('PoolManager.cancel_one（单图精确停止）', callable(getattr(pool.PoolManager, 'cancel_one', None)))
ok('app.api_generate_stop', hasattr(app, 'api_generate_stop'))
ok('POST /api/generate/stop 已注册',
   any(getattr(r, 'path', '') == '/api/generate/stop'
       and 'POST' in getattr(r, 'methods', set()) for r in app.app.routes))
ok('POST /api/upgrade/apply 已注册',
   any(getattr(r, 'path', '') == '/api/upgrade/apply'
       and 'POST' in getattr(r, 'methods', set()) for r in app.app.routes))
ok('POST /api/upgrade/restart 已注册',
   any(getattr(r, 'path', '') == '/api/upgrade/restart'
       and 'POST' in getattr(r, 'methods', set()) for r in app.app.routes))
# AI 热点选题：左栏那块资讯靠这两个路由，路由没了就是一块死内容
ok('GET /api/aihot/topics 已注册',
   any(getattr(r, 'path', '') == '/api/aihot/topics'
       and 'GET' in getattr(r, 'methods', set()) for r in app.app.routes))
ok('GET /api/aihot/story 已注册',
   any(getattr(r, 'path', '') == '/api/aihot/story'
       and 'GET' in getattr(r, 'methods', set()) for r in app.app.routes))
ok('aihot 事件 id 解析：只认 /story/<id>',
   app._aihot_story_id('https://aihot.news/story/760e0591-91c2-4b7a-aea8-5a33ba5d86b1')
   == '760e0591-91c2-4b7a-aea8-5a33ba5d86b1'
   and app._aihot_story_id('') == ''
   and app._aihot_story_id('https://aihot.news/items/abc') == '')
_tmp_hot = app._aihot_slim({"items": [
    {"rank": 1, "title": "测试事件", "sourceCount": 7,
     "links": {"story": "https://aihot.news/story/abc-1", "aihot": "https://aihot.news/items/x"}},
    {"rank": 2, "title": "   "},          # 没标题的丢掉，别渲染成一行空白
    "not a dict",
]})
ok('热点榜瘦身：丢空标题、字段齐全',
   len(_tmp_hot) == 1 and _tmp_hot[0]['sourceCount'] == 7 and _tmp_hot[0]['storyId'] == 'abc-1')
ok('热点榜瘦身：坏输入不抛异常', app._aihot_slim({}) == [] and app._aihot_slim({"items": None}) == [])
# 多频道：四个频道 + 两个新路由，菜单/瘦身逻辑别在升级中被碰丢
ok('GET /api/aihot/channels 已注册',
   any(getattr(r, 'path', '') == '/api/aihot/channels'
       and 'GET' in getattr(r, 'methods', set()) for r in app.app.routes))
ok('GET /api/aihot/feed 已注册',
   any(getattr(r, 'path', '') == '/api/aihot/feed'
       and 'GET' in getattr(r, 'methods', set()) for r in app.app.routes))
ok('GET /api/aihot/daily 已注册',
   any(getattr(r, 'path', '') == '/api/aihot/daily'
       and 'GET' in getattr(r, 'methods', set()) for r in app.app.routes))
ok('GET /api/history/pick 已注册',
   any(getattr(r, 'path', '') == '/api/history/pick'
       and 'GET' in getattr(r, 'methods', set()) for r in app.app.routes))
ok('POST /api/tasks/{task_id}/fill 已注册',
   any(getattr(r, 'path', '') == '/api/tasks/{task_id}/fill'
       and 'POST' in getattr(r, 'methods', set()) for r in app.app.routes))
_route_paths = [getattr(r, 'path', '') for r in app.app.routes]
ok('换图候选接口必须排在 /api/history/{job_id} 之前',
   _route_paths.index('/api/history/pick') < _route_paths.index('/api/history/{job_id}'),
   '顺序反了会把 pick 当成 job_id，候选列表永远 404')
ok('DELETE /api/history/{job_id} 已注册（删单张）',
   any(getattr(r, 'path', '') == '/api/history/{job_id}'
       and 'DELETE' in getattr(r, 'methods', set()) for r in app.app.routes))
ok('AIHOT 四频道齐全（热点榜/精选/全部动态/AI 日报）',
   [c['key'] for c in app.AIHOT_CHANNELS] == ['hot', 'selected', 'all', 'daily']
   and all(len(c['cats']) == 7 for c in app.AIHOT_CHANNELS if c['key'] in ('selected', 'all')))
_tmp_feed = app._aihot_slim_feed({"items": [
    {"title": "模型甲", "category": "ai-models", "summary": "摘要一",
     "source": {"name": "信源甲"}, "links": {"aihot": "https://aihot.news/items/m1"}},
    {"title": "   "}, "bad",
]}, "selected")
ok('feed 瘦身：精选保留分类、丢空标题与非字典',
   len(_tmp_feed) == 1 and _tmp_feed[0]['category'] == 'ai-models'
   and _tmp_feed[0]['title'] == '模型甲' and _tmp_feed[0]['source'] == '信源甲')
ok('feed 瘦身：日报取 leadTitle、坏输入不抛异常',
   app._aihot_slim_feed({"items": [{"leadTitle": "今日日报", "date": "2026-11-14",
                                    "leadParagraph": "昨天发生了这些"}]}, "daily")[0]['title'] == '今日日报'
   and app._aihot_slim_feed({}, "all") == [])
# 单日日报明细：SSR 解析必须头条 + 明细都拿到，非法日期不抓（离线内联 HTML，不依赖网络）
ok('日报明细抓取：非法日期直接返回空',
   app._aihot_daily_scrape('') == [] and app._aihot_daily_scrape('not-a-date') == [])
_daily_html = '''
<script type="application/ld+json">{"@type":"NewsArticle",
 "headline":"AI 日报｜11月14日：今日头条事件","description":"11月14日 AI 新闻：头条摘要内容"}</script>
<article id="r-aaa111"><span class="truncate">信源甲</span>
 <h3><a href="/items/aaa111">明细标题甲</a></h3>
 <p class="mt-2 line-clamp-4 text-ink-2">明细摘要甲</p>
 <a href="https://example.com/a" aria-label="阅读信源甲原文：明细标题甲（新标签页）">原文</a></article>
<article id="r-bbb222"><span class="truncate">信源乙</span>
 <h3><a href="/items/bbb222">明细标题乙</a></h3>
 <p class="mt-2 line-clamp-4">明细摘要乙</p></article>
'''
_daily_parsed = app._aihot_daily_parse(_daily_html, '2026-11-14')
ok('日报解析：头条 + 2 条明细都抽到',
   len(_daily_parsed) == 3
   and _daily_parsed[0]['title'] == '今日头条事件'
   and _daily_parsed[0]['digest'] == '头条摘要内容')
ok('日报解析：明细字段齐全且原文/分类来源正确',
   _daily_parsed[1]['title'] == '明细标题甲'
   and _daily_parsed[1]['source'] == '信源甲'
   and _daily_parsed[1]['digest'] == '明细摘要甲'
   and _daily_parsed[1]['aihot'] == 'https://aihot.news/items/aaa111'
   and _daily_parsed[1]['original'] == 'https://example.com/a'
   and _daily_parsed[2]['original'] == '')
# 版本比较：必须按数字段比，字符串比会把 1.1.9 判成比 1.1.10 新
_ver_cases = [('1.1.9', '1.1.10', False), ('1.1.17', '1.1.16', True), ('1.1', '1.1.0', False),
              ('1.1.17', '1.1.17', False), ('1.1.17-beta.1', '1.1.17', False),
              ('1.1.17-beta.1', '1.1.16', True), ('1.10.0', '1.9.9', True)]
ok('版本比较：按数字段比，预发布版低于同号正式版',
   all((app._ver_key(a) > app._ver_key(b)) == exp for a, b, exp in _ver_cases))

_src_pool = (ROOT / 'pool.py').read_text(encoding='utf-8')
_src_html = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
_src_app = (ROOT / 'app.py').read_text(encoding='utf-8')
_src_lib = (ROOT / 'prompt_lib.py').read_text(encoding='utf-8')
# 多开会话时两个执行层会把同一批任务各跑一遍、进度文件互相覆盖（2026-11-27 事故）
ok('执行层单实例互斥（端口占位，第二个实例不接任务）',
   '_acquire_instance_lock' in _src_app
   and '_INSTANCE_LOCK_PORT' in _src_app
   and 'EXEC_LAYER_TRIED and not EXEC_LAYER_OWNER' in _src_app)
# 切换档案不等于「使用」：旧文案会让人以为当前这套很久没用了
ok('接口档案区分「当前使用中」与「上次启用」',
   '上次启用 ' in _src_html and '最近使用' not in _src_html)
ok('已停止状态不落盘', 'not in ("done", "error", "cancelled")' in _src_pool)
ok('取消后不再换号重试', 'if job.get("status") == "cancelled":' in _src_pool)
ok('前端两个停止按钮齐全', 'id="stopGen"' in _src_html and 'id="monStop"' in _src_html)
# 界面上不再出现平台名（用户 2026-11-26：内容工坊产出的是图文笔记，不绑定渠道）
ok('内容工坊与预览条不再标小红书',
   'id="modePill">图文笔记' in _src_html
   and '小红书笔记' not in _src_html
   and '小红书 · 预览' not in _src_html
   and "'图文 · 预览'" in _src_html)
ok('前端停止链路完整',
   all(x in _src_html for x in ('async function stopAllJobs', '/api/generate/stop',
                                'clearBatch();', "d.status === 'cancelled'")))
# 2026-11-27：停止按任务拆分——单图只停自己、多图只停本批、监控保留全局停
ok('单图快出有独立停止按钮，只停自己的任务',
   'id="qsStop"' in _src_html and 'let _qsJobId = null;' in _src_html
   and 'body: JSON.stringify({job_id: _qsJobId})' in _src_html
   and "$('#stopGen').onclick = ()=>" in _src_html
   and 'return stopBatchJobs();' in _src_html
   and "$('#monStop').onclick = stopAllJobs;" in _src_html
   and 'async function stopBatchJobs' in _src_html
   and 'body: JSON.stringify({job_ids: ids})' in _src_html)
ok('poll 认识 cancelled 状态立即收尾（单图停止卡死根因）',
   "if (d.status === 'cancelled'){" in _src_html
   and "if (onFinish) onFinish('cancelled');" in _src_html
   and 'else if (result === \'cancelled\') qsStatus(\'已停止本次出图\');' in _src_html)
ok('后端支持按 job_id 精确停止', 'async def cancel_one' in _src_pool
   and 'POOL.cancel_one' in _src_app and 'body.get("job_ids")' in _src_app)
# 2026-11-27：上游 400 内容审核（版权相似）跟账号无关——不能换号重试、不能记到账号失败账本，
# 否则监控页「今日失败账号」一片红，好号被冤枉、额度白耗 3 次
ok('内容审核 400 单独归类：不换号重试、不记账号失败',
   'class PromptRejected(RuntimeError)' in _src_pool
   and 'def is_prompt_reject(' in _src_pool
   and 'if is_prompt_reject(r):' in _src_pool
   and 'soft = isinstance(e, PromptRejected)' in _src_pool
   and 'if email and not soft:' in _src_pool
   and 'attempt["prompt_rejected"] = 1' in _src_pool)
# AI 热点选题：卡片必须真的落在「选题」输入框上方，节点顺序错了会跑到下面去
ok('前端 AI 热点选题节点齐全',
   all(x in _src_html for x in ('id="aihotList"', 'id="aihotDlg"', 'id="aihotDList"',
                                'id="aihotMore"', 'id="aihotRefresh"')))
ok('前端热点两级 tab 节点与切换逻辑齐全',
   'id="ahTabs"' in _src_html and 'id="ahCats"' in _src_html
   and all(x in _src_html for x in ('function renderTabs', 'function selectChannel',
                                    'function selectCat', '/api/aihot/channels',
                                    "'/api/aihot/feed?channel='")))
ok('前端左栏热点数据与弹窗频道解耦（hotItems 已声明）',
   'let hotItems = []' in _src_html and 'hotItems.slice(0, 3)' in _src_html
   and 'items = hotItems' in _src_html)
ok('前端跨批次换图节点齐全',
   all(x in _src_html for x in ('id="pickDlg"', 'id="pickList"', 'id="pickConfirm"',
                                'id="pickFilter"', 'id="pickSelText"', 'data-act="fill"',
                                'function openPick', 'function confirmFill',
                                '/api/history/pick')))
ok('换图后只重建单个任务行，不整页重载',
   'function taskRowEl' in _src_html and 'function replaceTaskRow' in _src_html
   and 'row.dataset.taskId' in _src_html and 'old.replaceWith(el)' in _src_html)
ok('前端历史卡片有单张删除入口',
   'data-act="del"' in _src_html and 'function deleteHistoryOne' in _src_html
   and '/api/history/' in _src_html)
ok('删单张后同步头部计数，删空则移除任务行',
   'function removeFromTask' in _src_html and 'replaceTaskRow(task)' in _src_html
   and 'row.remove()' in _src_html)
ok('前端选题卡片排在选题输入框之前',
   0 < _src_html.find('id="aihotList"') < _src_html.find('label for="topic"'))
ok('前端标注了数据来源 AIHOT', 'AIHOT（aihot.news）' in _src_html)
ok('前端「用作选题」只填框、不立刻存草稿',
   all(x in _src_html for x in ('function useAsTopic', 'bindDraft(null, \'\')',
                                'markContentClean()', 'ai-use')),
   '选题应当只填空、不立刻存草稿；漏了会退化成每选一次存一版')
ok('前端自动暂存：只有选题、还没成文时不存草稿',
   '只有选题、还没成文' in _src_html and 'hasArticleContent(d)' in _src_html,
   '漏了会让「用作选题」又变成每次都存一版')
ok('前端草稿标题可点击载入',
   all(x in _src_html for x in ('b[data-role="label"]', 'labelEl.onclick = loadDraft',
                                '点击载入这份草稿')),
   '漏了草稿标题就点不动，只能去瞄那个小按钮')
ok('草稿列表小字 = 时间 · 正文首句，不拼张数/选题片段',
   all(x in _src_html for x in ('const preview = (it.preview ||',
                                'fmtTime(it.updated)', '${esc(dsTxt)}</span>',
                                "fmtTime(it.updated) + ' · ' + preview"))
   and 'const sub = clipText([it.count' not in _src_html,
   '漏了会让草稿卡片又冒出「N张图·选题片段」那行脏内容')
ok('后端草稿列表返回 preview 首句字段',
   'preview' in (drafts.Drafts(ROOT / 'workbench' / 'drafts.json').list().get('items', [{}])[0]
                if drafts.Drafts(ROOT / 'workbench' / 'drafts.json').list().get('items') else {}),
   '前端靠 it.preview 渲染，后端不返回就会整片空白')
ok('AI 生成文章带「条数」输入框，默认 7，范围 1-20',
   all(x in _src_html for x in ('id="genCount"', 'type="number"', 'value="7"',
                                'min="1"', 'max="20"')),
   '漏了条数框，正文就不知道要拆成几条贴图')
ok('payload 把条数带进请求（num_items）',
   "num_items: Number.isFinite(n)" in _src_html and "$('#genCount')" in _src_html,
   '前端不传 num_items，后端就用不了条数框')
ok('后端：num_items 优先控制编号清单条数并带标签',
   'req.num_items and req.num_items >= 1' in _src_app
   and '严格输出 {n} 条贴图文案' in _src_app
   and '3-5 个 #话题标签' in _src_app,
   '漏了会让条数框失效、或生成的正文没有标签')
ok('编号清单模板先写概述段落、再列 01，且不禁止开场导语',
   '先写一段 2-4 句的概述段落' in _src_app
   and '作为整组内容的总起' in _src_app
   and '不要开场导语' not in _src_app,
   '漏了「概述」会导致正文直接 01 开头、很突兀')
ok('编号清单模板要求编号行与正文紧挨、无中间空行',
   '编号行和正文之间不要有空行' in _src_app,
   '漏了会让「01｜标题」和正文之间多出一行空行')
ok('文本提示词要求简体中文、禁止乱码/英文碎片/字母数字组合',
   '全程使用流畅的简体中文写作' in _src_app
   and '字母数字组合' in _src_app,
   '漏了反乱码约束，模型偶发会吐 turn/5u8495ea07e7 这类碎片')

# ---- 热点事件综述进文本提示词：别让模型只凭一句标题脑补日期和名单 ----
ok('GenRequest 收 story_id 且默认不带',
   app.GenRequest(mode='text', topic='t').story_id is None)
_req_hot = app.GenRequest(mode='text', topic='黄仁勋辞任英伟达CEO并退出董事会', num_items=7)
_story_mock = {'title': '黄仁勋辞任英伟达CEO并退出董事会',
               'digest': '11月12日董事会宣布人事变动，董事会启动继任者遴选。',
               'latest': '', 'sourceCount': 17,
               'firstReportAt': '2026-10-29T13:42:38', 'latestAt': '2026-11-12T18:39:23'}
_p_old = app.build_text_prompt(_req_hot)
_p_new = app.build_text_prompt(_req_hot, _story_mock)
ok('无热点资料时提示词不含事实红线', '事实红线' not in _p_old)
ok('带热点资料时插入综述与事实红线',
   '综述：11月12日董事会宣布人事变动' in _p_new and '事实红线' in _p_new)
ok('资料块不改原有模板一个字', _p_new.endswith(_p_old))
ok('资料块带信源数与时间，减少模型编日期',
   '17 个信源' in _p_new and '首次报道 2026-10-29' in _p_new)
ok('空综述不插入资料块',
   app.build_text_prompt(_req_hot, {'title': 'x', 'digest': ''}) == _p_old)
ok('preview 与 generate 都接了资料取值', _src_app.count('await _text_facts(req)') == 2)


async def _probe_text_story():
    async def _fake(_sid):
        return _story_mock
    orig = app._aihot_story_data
    app._aihot_story_data = _fake
    try:
        return (
            await app._text_story(app.GenRequest(
                mode='text', topic=_story_mock['title'], story_id='x')),
            await app._text_story(app.GenRequest(
                mode='text', topic='完全不相关的选题', story_id='x')),
            await app._text_story(app.GenRequest(
                mode='text', topic=_story_mock['title'])),
            await app._text_story(app.GenRequest(
                mode='image', topic=_story_mock['title'], story_id='x')),
        )
    finally:
        app._aihot_story_data = orig


_a, _b, _c, _d = asyncio.run(_probe_text_story())
ok('选题匹配热点才带资料', _a is _story_mock)
ok('选题与热点不一致不带资料', _b is None)
ok('没有 story_id 不取资料', _c is None)
ok('出图模式不取热点资料', _d is None)

# ---- 每日热榜取证：热榜一行只有标题，别让模型凭标题编日期、数字和名单 ----
ok('取证模块提供原文抓取 / 检索 / 降级三级能力',
   hasattr(hot_facts, 'build') and hasattr(hot_facts, 'filter_snippets')
   and hasattr(hot_facts, 'parse_rss') and hasattr(hot_facts, 'cached'))

_RSS_SAMPLE = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>某公司发布新模型 X2</title>
  <description>11月26日，某公司在北京发布新模型 X2，参数规模 3200 亿，并宣布下月开放接口，同时公布了推理成本与首批合作方名单。</description>
  <pubDate>Wed, 26 Nov 2026 09:00:00 GMT</pubDate><link>https://news.example.com/a/1</link></item>
<item><title>百度一下，你就知道</title>
  <description>全球领先的中文搜索引擎、致力于让网民更便捷地获取信息，找到所求。</description>
  <link>https://www.baidu.com/</link></item>
<item><title>太短的摘要</title><description>太短</description>
  <link>https://short.example.org/p/1</link></item>
<item><title>某公司新模型 X2 细节曝光</title>
  <description>某公司新模型 X2 的细节曝光，参数规模 3200 亿，训练投入 2 万张卡，团队来自多个实验室。</description>
  <pubDate>Tue, 25 Nov 2026 18:00:00 GMT</pubDate><link>https://tech.example.org/a/2</link></item>
</channel></rss>"""
_rows = hot_facts.filter_snippets(hot_facts.parse_rss(_RSS_SAMPLE), '某公司发布新模型 X2')
ok('检索结果去掉门户首页与短摘要，同一站点只留一条',
   len(_rows) == 2 and all('baidu.com' not in r['link'] for r in _rows)
   and len({r['host'] for r in _rows}) == 2,
   str([(r['host'], r['title'][:12]) for r in _rows]))
ok('跟标题不沾边的检索结果一律丢掉，宁可没资料也不喂垃圾',
   hot_facts.filter_snippets(hot_facts.parse_rss(_RSS_SAMPLE), '南方多地暴雨预警升级') == [])
ok('检索结果带站点名与日期，来源看得见',
   _rows[0]['site'] == 'example' and _rows[0]['date'] == '2026-11-26',
   str((_rows[0]['site'], _rows[0]['date'])))
_pack = hot_facts._pack_snippets(_rows, '某公司发布新模型 X2')
ok('多个来源拼成带编号的资料块，并留来源清单',
   bool(_pack) and '[1]' in _pack['digest'] and len(_pack['sources']) == 2,
   str(_pack and _pack['chars']))
ok('同一标题的缓存键稳定，换了站点就算另一条',
   hot_facts.key_of('某公司发布新模型 X2', 'https://a.example.com/1')
   == hot_facts.key_of('某公司发布新模型 X2', 'https://a.example.com/1?x=2')
   and hot_facts.key_of('某公司发布新模型 X2', 'https://a.example.com/1')
   != hot_facts.key_of('某公司发布新模型 X2', 'https://b.example.com/1'))

_hb_story = {'title': '某公司发布新模型 X2', 'digest': _pack['digest'],
             'kind': 'search', 'sources': _pack['sources']}
_hb_p = app.build_text_prompt(
    app.GenRequest(mode='text', topic='某公司发布新模型 X2', num_items=7), _hb_story)
ok('热榜检索资料进提示词，标明多来源并列出出处',
   '公开新闻报道摘要' in _hb_p and '资料来源：' in _hb_p and '[1]' in _hb_p)
ok('热榜资料守同一条事实红线', '事实红线' in _hb_p)
_deg_p = app.build_text_prompt(
    app.GenRequest(mode='text', topic='某公司发布新模型 X2', num_items=7),
    {'title': '某公司发布新模型 X2', 'digest': '', 'degraded': True})
ok('一条资料都取不到时明确降级：只写框架，不许编日期和数字',
   '没有检索到可用的公开资料' in _deg_p and '不写具体日期' in _deg_p
   and '事实红线' in _deg_p)
ok('降级块不会混进一份空综述', '综述：' not in _deg_p)

ok('GenRequest 收热榜取证字段，默认都不带',
   all(getattr(app.GenRequest(mode='text', topic='t'), k) is None
       for k in ('hot_id', 'hot_title', 'hot_url', 'hot_platform')))
ok('后端提供 /api/hot/facts，并把热榜资料接进写稿',
   '"/api/hot/facts"' in _src_app and 'async def _hot_story' in _src_app
   and _src_app.count('await _text_facts(req)') == 2)


async def _probe_hot_story():
    orig = hot_facts.build

    async def _fake(title, url='', platform='', timeout=12.0):
        return {'level': 'search', 'title': title,
                'digest': '检索摘要', 'sources': [], 'chars': 4}

    hot_facts.build = _fake
    try:
        hit = await app._hot_story(app.GenRequest(
            mode='text', topic='甲事件', hot_title='甲事件', hot_url='https://a/1'))
        mism = await app._hot_story(app.GenRequest(
            mode='text', topic='乙事件', hot_title='甲事件', hot_url='https://a/1'))
        bare = await app._hot_story(app.GenRequest(mode='text', topic='乙事件'))
        img = await app._hot_story(app.GenRequest(
            mode='image', topic='甲事件', hot_title='甲事件'))
    finally:
        hot_facts.build = orig
    return hit, mism, bare, img


_h1, _h2, _h3, _h4 = asyncio.run(_probe_hot_story())
ok('热榜选题按标题+链接取回资料，并标成检索来源', _h1 and _h1['kind'] == 'search'
   and _h1['digest'] == '检索摘要')
ok('选题文字被改过就不再挂原热点的资料', _h2 is None)
ok('没带热榜字段的普通选题不触发取证', _h3 is None)
ok('出图模式不跑热榜取证', _h4 is None)

ok('前端点热榜「用作选题」就顺手取证：按钮变「取资料…」、结果进 state.hotRef',
   all(x in _src_html for x in ('applyHotTopic', "btn.textContent = '取资料…'",
                                'state.hotRef = ', "'/api/hot/facts'")),
   '漏了取证，点选题只会填一句标题')
ok('payload 只在标题没被改过时带热榜资料，生成前等取证回来',
   'hot_id: hotOk ? hr.id : undefined' in _src_html
   and 'text === hr.title' in _src_html
   and 'await hotFactsPending' in _src_html,
   '漏了比对，改了选题还会挂原事件资料')
ok('取证结果进会话快照，载入草稿不继承',
   'snap.hot_ref = state.hotRef' in _src_html and 'd.hot_ref' in _src_html
   and 'state.hotRef = null' in _src_html)
ok('前端记住热点 storyId 并随生成请求传',
   all(x in _src_html for x in ('hotStory:null', 'story_id: story_id || undefined',
                                'useAsTopic(hit)')),
   '漏了就退回只给模型一句标题')
ok('选题文字改动即失效、会话快照带上 hot_story',
   'text === hs.title' in _src_html and 'snap.hot_story = state.hotStory' in _src_html)
ok('后端 sanitizer 清掉 word/hex 垃圾串、保留中文与 http 链接',
   '_sanitize_text' in _src_pool
   and '_GARBAGE_RE' in _src_pool
   and '5u8495ea07e7' not in pool._sanitize_text('正文里有 turn/5u8495ea07e7 也该清')
   and 'http://5u8495ea07e7' in pool._sanitize_text('链接 http://5u8495ea07e7 保留')
   and '(?<!:)' in _src_pool,
   '漏了清洗，正文会出现 turn/5u8495ea07e7 这类乱码')
ok('选择器单击放大预览：弹窗 / 确认按钮 / 双击直选都在',
   all(x in _src_html for x in ('id="pickPrev"', 'id="ppPick"', 'function openPickPrev',
                                'function confirmPick', 'b.ondblclick = ',
                                'function fitPrevWidth')),
   '缺一个就会出现「点了没反应」或「选不中」')
ok('选择器弹窗固定高度 + 焦点进框 + 滚轮接管',
   all(x in _src_html for x in ('height:min(86vh,880px)', 'dlg.focus()',
                                'function wirePickerWheel', 'wirePickerWheel()')),
   '高度改回内容自适应会随分组抽动；少了滚轮接管，鼠标停在标题上滚不动')

# 更新说明随包发布，升级面板从新版本的包里读它
_log = json.loads((ROOT / 'changelog.json').read_text(encoding='utf-8'))
_vers = [x.get('version') for x in _log if isinstance(x, dict)]
ok('更新说明文件可用', isinstance(_log, list) and _vers
   and all(x.get('items') for x in _log), f'{len(_log)} 个版本：{_vers[:3]}')
ok('更新说明按版本区间取，最新在前，同版本为空',
   len(_vers) >= 2
   and [r['version'] for r in app._notes_between(_vers[-1], _vers[0], _log)][0] == _vers[0]
   and app._notes_between(_vers[0], _vers[0], _log) == [],
   '跨版本升级要把漏掉的几条一次补全，否则用户只看到最后一版')
ok('更新说明不落后于当前版本', app._ver_key(_vers[0]) >= app._ver_key(app.VERSION),
   f'changelog {_vers[0]} / 当前 {app.VERSION} —— 发了版忘记写说明，面板就空了')
ok('升级白名单带上 changelog.json',
   app._upgrade_rel('server/changelog.json') == 'server/changelog.json'
   and app._upgrade_rel('server/other.json') is None)
# 热榜数据层随版本更新：漏了 server/trends 会让它永远停在旧脚本
ok('升级白名单放行自带热榜脚本 server/trends/*.js',
   app._upgrade_rel('server/trends/trends.js') == 'server/trends/trends.js'
   and app._upgrade_rel('server/trends/fs-json.js') == 'server/trends/fs-json.js'
   and app._upgrade_rel('server/trends/wechat-article.js') == 'server/trends/wechat-article.js')
ok('升级面板有更新说明区块',
   all(x in _src_html for x in ('id="upNotes"', 'id="upNotesBody"', 'function renderNotes',
                                '本次升级解决什么')))
ok('升级面板不放升级过程说明（下包 / 覆盖 / 备份路径那些）',
   '不会动的数据' not in _src_html and '>升级流程<' not in _src_html
   and 'server/workbench/backup/' not in _src_html)

# 「已是最新版本」时面板原来空着一大片：现在换成最近几个版本的更新记录。
# 只列已经装上的版本（比当前新的一律不显示），条数有上限，否则末行会被卡片裁掉。
_rec = app._recent_log(app.VERSION)
ok('已是最新时列出最近几个版本（上限内、不含未来版本、当前版本在最前）',
   bool(_rec) and len(_rec) <= app._RECENT_MAX_VERSIONS
   and (app.VERSION == 'unknown' or _rec[0]['version'] == app.VERSION)
   and all(app._ver_key(r['version']) <= app._ver_key(app.VERSION) for r in _rec)
   and all(r['items'] for r in _rec),
   f"{len(_rec)} 条：{[r['version'] for r in _rec]}")
ok('已是最新时说明块撑满面板（标题会切到最近版本）',
   all(x in _src_html for x in ('id="upNotesT"', '最近几个版本更新了什么',
                                '.up-notes.fill{flex:1 1 auto')),
   '空着大半屏就是这条丢了')

# 界面风格：护眼（默认）/ 浅色 / 黑色 / 跟随系统。全站配色走 CSS 变量，
# 任何一处写死颜色都会在换主题时变成刺眼亮块，所以这两条要守住。
ok('更早版本的页脚是可点击展开按钮（不说「没列出」）',
   'data-up-more' in _src_html and '展开查看' in _src_html
   and '收起更早的版本' in _src_html and '个更早的版本没列出' not in _src_html,
   '裁掉版本后只写一句「没列出」又不给入口太随意；现在点一下展开全部，再点收起')
ok('界面风格四档齐备（护眼为默认）',
   all(x in _src_html for x in (':root[data-theme="light"]', ':root[data-theme="dark"]',
                                '--s0:', '--accent-ink:', "var mode = 'eye'",
                                "'eye', 'light', 'dark', 'system'"))
   and _src_html.count('data-theme-pick') >= 8)
ok('界面风格分组挂在设置弹窗里',
   'data-set="theme"' in _src_html and 'id="setPaneTheme"' in _src_html
   and "theme:'setPaneTheme'" in _src_html)
ok('换主题没有写死的白底（预览小样除外）',
   _src_html.count('background:#fff') <= 1 and 'background: #fff' not in _src_html
   and 'background:#ffffff' not in _src_html)

# 增量升级：靠包里那份 update-manifest.json 只拉变化的文件，清单过期会静默漏更新，
# 所以「版本号对得上」是硬门槛；全量模式再逐文件核对指纹（发版前必须重跑生成脚本）
import upgrade_files as _uf
_man_p = ROOT / 'update-manifest.json'
_man = json.loads(_man_p.read_text(encoding='utf-8')) if _man_p.is_file() else {}
_man_files = _man.get('files') or {}
_pkg_ver = str(json.loads((ROOT.parent / 'package.json').read_text(encoding='utf-8')).get('version') or '')
ok('增量升级清单存在且版本与 package.json 一致',
   bool(_man_files) and str(_man.get('version') or '') == _pkg_ver,
   f"清单 {_man.get('version') or '缺'} / 包 {_pkg_ver} —— 改完版本记得跑 scripts/make_manifest.py")
ok('清单覆盖白名单且不含 vendor / 数据',
   'server/app.py' in _man_files and 'server/static/index.html' in _man_files
   and 'server/update-manifest.json' not in _man_files
   and not any(k.startswith(('vendor/', 'server/workbench/')) for k in _man_files))
# 清单里的每个文件都必须真的在 npm 包里。漏一个 → 客户端去 CDN 拉 404 →
# 整个增量升级退回整包下载（1.1.120 踩过：static 下的 .bak_ 备份文件混进清单）。
import fnmatch as _fnm
_pkg_files = json.loads((ROOT.parent / 'package.json').read_text(encoding='utf-8')).get('files') or []


def _packed(rel: str) -> bool:
    # npm 无条件打包 package.json / README / LICENSE，不必出现在 files 里
    if rel in ('package.json', 'README.md', 'LICENSE', 'LICENSE.md'):
        return True
    for pat in _pkg_files:
        pat = pat.rstrip('/')
        if _fnm.fnmatch(rel, pat) or rel.startswith(pat + '/'):
            return True
    return False


_junk = [k for k in _man_files if any(m in k.rsplit('/', 1)[-1] for m in _uf.JUNK_MARKS)]
ok('清单不含备份 / 临时文件', not _junk, _junk[:4])
_notpacked = [k for k in _man_files if not _packed(k)]
ok('清单里的文件全部在 npm 包内（否则增量必退整包）', not _notpacked, _notpacked[:4])
# 装在 node_modules 里时，DSH 加载的是插件包本体，后端跑的是 ~/.dsh/image-workbench
# 的副本。升级只写副本 → 重启被旧包盖回去，界面回退（1.1.121 的故障）。这三条守住。
_src_host = (ROOT.parent / 'host.js').read_text(encoding='utf-8')
ok('升级双写：运行时副本 + 插件包目录一起覆盖',
   hasattr(app, '_pkg_dirs') and hasattr(app, '_write_plans')
   and 'for pkg in _pkg_dirs():' in _src_app)
ok('host.js 把插件包路径传给后端',
   'DSH_IMAGE_PLUGIN_DIR: PLUGIN_DIR' in _src_host)
ok('host.js 启动时不做反向覆盖（副本比包新就跳过同步）',
   'verKey(runVer) > verKey(pkgVer)' in _src_host and '跳过反向同步' in _src_host)
ok('升级面板说明 2.0.0 迭代阶段',
   'id="upBranch"' in _src_html and '2.0.0 之前的过渡版本' in _src_html)
ok('升级走整包（增量实现保留可切回）',
   all(hasattr(app, n) for n in ('_delta_plan', '_download_delta', '_apply_delta',
                                 '_apply_full', '_write_code_files'))
   and 'await _apply_full(latest)' in _src_app
   and 'await _apply_delta(latest)' not in _src_app)
ok('写盘成功后端自己安排重启，不等页面补发请求（下载十几秒里用户刷新/关窗，重启就永远发不出来）',
   'async def _bye():' in _src_app
   and 'await asyncio.sleep(1.5)' in _src_app
   and 'os._exit(0)' in _src_app
   and _src_app.index('async def _bye():') > _src_app.index('if resp.status_code == 200:'),
   '升级靠页面回头调 /api/upgrade/restart 才重启，页面一断升级就卡在「写盘成功、版本号不动」')
ok('有新版本时两处红点 + 主动补推（首屏/10 分钟/切回页面）',
   all(x in _src_html for x in ('id="railSetDot"', 'id="setUpdateDot"',
                                'function setDots(on)', 'function pushOnce(v)',
                                'setDots(true)', '看这次修好了什么',
                                'check();', 'setInterval(check, 10 * 60 * 1000)',
                                "visibilitychange', function(){ if (!document.hidden) check()",
                                "localStorage.getItem('iw_upd_read_'",
                                "localStorage.getItem('iw_upd_tipat_'",
                                'window.markUpgradeSeen = function(v)'))
   and 'openSettings(dot && !dot.hidden ? \'update\' : \'ws\')' in _src_html)
ok('已是最新时「立即升级」置灰，不让人点出 400',
   "goBtn.textContent = '已是最新'" in _src_html
   and 'if (newer === false){' in _src_html)
if not QUICK:
    _drift = []
    for _r, _m in _man_files.items():
        _p = ROOT.parent / _r
        try:
            _raw = _p.read_bytes()
        except OSError:
            _drift.append(_r); continue
        if _uf.sha_norm(_raw, _r) != str(_m.get('sha1') or ''):
            _drift.append(_r)
    ok('清单指纹与当前代码一致（发版前跑 make_manifest.py）', not _drift, _drift[:4])
ok('access 无 fcntl 依赖', not hasattr(access, 'fcntl'))
ok('工作台目录可用', (ROOT / 'app.py').is_file())
ok('AUTH 为空(本地全放行)', app.AUTH is None)
ok('catalog 三类齐全', all(len(app.CATALOG[k]) > 0 for k in ('styles', 'layouts', 'colors')),
   {k: len(v) for k, v in app.CATALOG.items()})
ok('配置可缺省（整包首次运行）', isinstance(pool.load_config(), dict))
cfg = pool.load_config()
# 接口地址允许换（38651 生图号池 / 38650 写作号池 / 任意 OpenAI 兼容地址），
# 这里只校验「配置能读出来且是合法 URL」，端口写死会让冒烟在换接口后假失败
ok('接口地址可读', bool(cfg['pool_base_url']) and cfg['pool_base_url'].startswith('http'),
   cfg['pool_base_url'])
ok('号池用户 Key 可读', bool(pool.pool_api_key(cfg)))
# 出图模型允许在工作台里切换，也可能是任意 OpenAI 兼容接口的自定模型名。
# 只校验非空字符串：写死前缀会让用户换成 dall-e / 自定名后冒烟假失败。
ok('出图模型可读且合法', isinstance(cfg.get('model_image'), str)
   and bool(cfg['model_image'].strip()), cfg.get('model_image'))

# 公众号首图 2.35:1：上游没有这个尺寸，靠 3:2 出图 + 本地居中裁切；
# 提示词里必须先说清「上下留可裁背景」，否则裁完砍标题
ok('2.35:1 按 1536x1024 出图', pool.size_for_ratio('2.35:1') == '1536x1024',
   pool.size_for_ratio('2.35:1'))
ok('认得出要裁切的比例', imaging.needs_crop('2.35:1') and not imaging.needs_crop('3:4'))
ok('提示词带横向安全区约束',
   bool(composer.WIDE_CROP_HINT) and composer.WIDE_CROP_HINT[:6] in
   composer.build_prompt({'title': '选题', 'body': ''}, {}, '2.35:1', [],
                         False, 'normal', '', False, 'graphic-text', ''))
# 元素库自动选：空 scene 不再一律画杯子，且相邻不重复、按文案匹配
ok('元素库自动选：PROP_LIB/_pick_prop/_auto_scene 就位',
   hasattr(composer, 'PROP_LIB') and hasattr(composer, '_pick_prop') and hasattr(composer, '_auto_scene'),
   '缺元素库，空 scene 会退回固定的「具体实物道具」被模型画成杯子')
_L = [{'id': 'SC-002', 'prompt': '三层版式：上层主标题、中层小辅助图、下层副标题'}]
_c = asyncio.run(composer.compose({'ratio': '3:4', 'mood': ['治愈'], 'fusion': True, 'layout_id': 'SC-002', 'items': [
    {'title': '工资到账', 'body': '还完花呗钱包轻松'},
    {'title': '熬夜体检', 'body': '颈椎睡眠亮红灯养生该提上日程'},
    {'title': '周末躺平', 'body': '闹钟沙发日历一起休息'},
]}, [], _L, []))
ok('元素库自动选：空 scene 不再默认画杯子且进了提示词',
   all('杯' not in it['scene'] for it in _c['items']) and
   all('中层小辅助图' in it['prompt'] for it in _c['items']),
   '仍出现杯子或没进提示词：' + str([it['scene'] for it in _c['items']]))
ok('元素库自动选：相邻分镜元素不重复且不再单一（无杯子）',
   len({it['scene'] for it in _c['items']}) == len(_c['items']) and
   all('杯' not in it['scene'] for it in _c['items']),
   '相邻重复或仍出现杯子：' + str([it['scene'] for it in _c['items']]))
_c2 = asyncio.run(composer.compose({'ratio': '3:4', 'mood': ['治愈'], 'fusion': True, 'layout_id': 'SC-002', 'items': [
    {'title': 't', 'body': '', 'scene': '我手填的：小人举着一杯奶茶'}]}, [], _L, []))
ok('元素库自动选：用户手填 scene 不被覆盖',
   _c2['items'][0]['scene'] == '我手填的：小人举着一杯奶茶',
   '手填被覆盖：' + _c2['items'][0]['scene'])

# 用户 2026-11-28 明确：融合不替用户判断用哪条，开关开着就统一「缩微比例融合」一条。
# 效果不好用户自己把前端勾去掉，系统不按图型 / 风格切换文案。
_cat_styles = {s['id']: s for s in catalog.build()['styles']}
_ink_style = _cat_styles.get('FE-060')      # 小林漫画：白底、毛笔线稿、大面积留白
_photo_style = _cat_styles.get('FI-015')    # 黑白肖像摄影：features 里有「黑白」但不是线稿
_ink_prompt = composer.build_prompt(
    {'title': '有很多事当时你想不通', 'body': '', 'scene': '一个微缩尺寸的小人和一本旧书'},
    {'style': _ink_style, 'layout': _L[0], 'color': None},
    '3:4', ['治愈'], True, 'normal', '', False, 'graphic-text', '')
ok('线稿风格开融合也只带统一一条缩微比例融合，不再切 INK 文案',
   composer.MICRO_FUSION_FLAT in _ink_prompt
   and '暖调写实生活摄影' not in _ink_prompt
   and composer.MICRO_FUSION_INK not in _ink_prompt)
ok('摄影 / 无风格开融合同样只带这一条，不再切写实摄影文案',
   composer.MICRO_FUSION_FLAT in composer.build_prompt(
       {'title': 't', 'body': '', 'scene': '小人和旧书'},
       {'style': _photo_style}, '3:4', [], True, 'normal', '', False, 'graphic-text', '')
   and composer.MICRO_FUSION not in composer.build_prompt(
       {'title': 't', 'body': '', 'scene': '小人和旧书'},
       {'style': None}, '3:4', [], True, 'normal', '', False, 'graphic-text', ''))
ok('融合关掉时三条都不出现（开关仍是用户说了算）',
   all(m not in composer.build_prompt(
       {'title': 't', 'body': 'b', 'scene': ''},
       {'style': None}, '3:4', [], False, 'normal', '', False, 'graphic-text', '')
       for m in (composer.MICRO_FUSION, composer.MICRO_FUSION_INK,
                 composer.MICRO_FUSION_FLAT)))

# 图文卡的另一半毛病（用户 2026-11-26）：图型写着「纯色背景、留白」，融合句却要求暖调实景摄影，
# 两条要求打架，出来的不是卡片而是一张桌面实拍；而且「上方是角色或场景图」只说了位置、没说画什么，
# 挑好的画面内容被丢掉，模型只能自己编。
_cat_layouts = {l['id']: l for l in catalog.build()['layouts']}
_flat_layout = _cat_layouts['SC-008']      # 图上文下留白卡
_three_layout = _cat_layouts['SC-006']     # 三层标题辅助图卡
_flat_prompt = composer.build_prompt(
    {'title': '', 'body': '有很多事你当时想不通，别着急，过段时间你可能就忘了。',
     'scene': '一个微缩尺寸的小人和一本日记本'},
    {'style': None, 'layout': _flat_layout, 'color': None},
    '3:4', ['治愈'], True, 'normal', '', False, 'graphic-text', '')
ok('纯色留白图型不再要求暖调实景摄影，改纯色底融合',
   composer.MICRO_FUSION_FLAT in _flat_prompt
   and '暖调写实生活摄影' not in _flat_prompt,
   '图型要留白、融合句要实景，两条打架')
ok('图文卡把挑好的画面内容写进提示词',
   '画面：一个微缩尺寸的小人和一本日记本' in _flat_prompt,
   '只写了图块位置没写画什么，模型只能自己编')
ok('没有画面内容时不硬拼一个空的「画面：」',
   '画面：' not in composer.build_prompt(
       {'title': 't', 'body': 'b', 'scene': ''},
       {'layout': _flat_layout}, '3:4', [], True, 'normal', '', False, 'graphic-text', ''))
ok('三层版式仍走「中层小辅助图」，不重复加画面行',
   '中层小辅助图' in composer.build_prompt(
       {'title': '', 'body': '副标题', 'scene': '小人和日记本'},
       {'layout': _three_layout}, '3:4', [], True, 'normal', '', False, 'graphic-text', '')
   and '画面：' not in composer.build_prompt(
       {'title': '', 'body': '副标题', 'scene': '小人和日记本'},
       {'layout': _three_layout}, '3:4', [], True, 'normal', '', False, 'graphic-text', ''))
ok('画面描述不再指代不存在的「上层标题」',
   '上层标题' not in composer._wrap_scene('一本旧书', True)
   and '上层标题' not in composer.SCENE_FALLBACK)

# 图文提示词的字段与顺序必须和官方技能包一致（用户 2026-11-26：同一图型同一主题，
# 工作台出的图明显不如官方技能包像小林漫画，逐条比对后发现差在风格特征被截断、
# 编号标签缺失、画幅情绪挤在最后一行、还硬塞了一句自动挑的道具画面）
_traits_full = composer.clean_traits(_ink_style.get('features', ''))
ok('风格特征不再截到 110 字（丢掉的红黄绿点涂正是小林漫画的辨识度）',
   '红黄绿局部平涂' in _traits_full and '写意人物画' in _traits_full,
   '特征被截断：' + _traits_full[-30:])
_order_prompt = composer.build_prompt(
    {'title': '有很多事你当时想不通', 'body': '', 'scene': ''},
    {'style': _ink_style, 'layout': _flat_layout, 'color': {'prompt': '主题色：奶油白（Cream White）。',
                                                            'name': '奶油白'}},
    '3:4', ['治愈', '松弛'], False, 'normal', '', False, 'graphic-text', '')
_heads = ['风格名称：', '主题色：', '画幅比例：', '排版要求：', '核心风格特征：', '情绪基调：']
_pos = [_order_prompt.find(h) for h in _heads]
ok('图文提示词按官方顺序排列：风格名称→主题色→画幅→排版→核心特征→情绪',
   all(p >= 0 for p in _pos) and _pos == sorted(_pos), '字段位置：' + str(dict(zip(_heads, _pos))))
ok('图文提示词带上官方固定图文后缀（文案升华 + 先设计隐喻 + 文字参与构图）',
   composer.GRAPHIC_SUFFIX in _order_prompt and '文案由你来升华' in _order_prompt
   and '由你先设计画面隐喻' in _order_prompt
   and '文字清晰可读' not in _order_prompt)
ok('图文提示词里没有「禁止饮用容器」这一大段噪声（和风格、画面都无关）',
   '禁止出现任何饮用容器' not in _order_prompt)
_auto_scene_prompt = composer.build_prompt(
    {'title': '有很多事你当时想不通', 'body': '', 'scene': '一个涂鸦小人和一本日历'},
    {'style': _ink_style, 'layout': _flat_layout, 'color': None},
    '3:4', ['治愈'], False, 'normal', '', False, 'graphic-text', '', scene_manual=False)
ok('纯色留白卡不把系统自动挑的道具写进提示词（一句忘记的话被画成一页日历）',
   '日历' not in _auto_scene_prompt and '画面：' not in _auto_scene_prompt)
_manual_scene_prompt = composer.build_prompt(
    {'title': '有很多事你当时想不通', 'body': '', 'scene': '一个涂鸦小人和一本日历'},
    {'style': _ink_style, 'layout': _flat_layout, 'color': None},
    '3:4', ['治愈'], False, 'normal', '', False, 'graphic-text', '', scene_manual=True)
ok('用户手填的画面描述在纯色留白卡上照样写进提示词',
   '画面：一个涂鸦小人和一本日历' in _manual_scene_prompt)
_cat_colors = catalog.build()['colors']
_cid_pick = {c['id']: c for c in _cat_colors}
ok('没选主题色时，白底线稿 + 纯色留白卡自动补纸白（否则纯色底被铺成蓝底）',
   (composer.default_color(_ink_style, _flat_layout, _cat_colors) or {}).get('name') in ('奶油白', '象牙白', '米驼色')
   and composer.default_color(_photo_style, _flat_layout, _cat_colors) is None
   and composer.default_color(_ink_style, None, _cat_colors) is None)
_auto_c = asyncio.run(composer.compose(
    {'ratio': '3:4', 'layout_id': 'SC-008', 'style_id': 'FE-060',
     'items': [{'title': '有很多事你当时想不通，别着急，过段时间你可能就忘了。', 'body': ''}]},
    catalog.build()['styles'], catalog.build()['layouts'], _cat_colors))
ok('拼词接口会自动补主题色并标出 auto_color',
   _auto_c.get('auto_color') is True and '主题色：' in _auto_c['items'][0]['prompt']
   and _auto_c['items'][0]['scene'] == '',
   'scene 不该再自动挑道具：' + str(_auto_c['items'][0]['scene']))

_single_pure = asyncio.run(composer.compose(
    {'image_mode': 'pure-image', 'ratio': '3:4', 'style_id': 'FE-060',
     'items': [{'title': '一只橘猫', 'body': '趴在窗台晒太阳'}]},
    catalog.build()['styles'], catalog.build()['layouts'], _cat_colors))
ok('单图快出不自动配道具：一句主题交给模型，不白等十几秒挑道具',
   _single_pure['items'][0]['scene'] == ''
   and '一个涂鸦小人' not in _single_pure['items'][0]['prompt'],
   '仍在自动挑道具：' + str(_single_pure['items'][0]['scene']))

# 纯图模式（用户 2026-11-26）：只出画面、不排文字，也不套图型版式
_pure = composer.build_prompt({'title': '一只橘猫', 'body': '趴在窗台晒太阳'},
                              {'layout': _L[0]}, '3:4', [], False, 'normal', '', False, 'pure-image', '')
ok('纯图模式不套图型版式，也不进文字槽位',
   all(x not in _pure for x in ('三层版式', '主标题文字', '正文文字', '文字清晰可读', '上层主标题')))
ok('纯图模式明令不出字，标题正文只当画面内容',
   composer.PURE_NO_TEXT in _pure and '画面：一只橘猫' in _pure and '趴在窗台晒太阳' in _pure)
# 纯图也要官方字段结构（用户 2026-11-26：选了 SC-008 点优化提示词，拿到一段没头没尾的纯图文本）
_pure_real = composer.build_prompt(
    {'title': '', 'body': '有很多事你当时想不通，别着急，过段时间你可能就忘了。', 'scene': ''},
    {'style': next((s for s in catalog.build()['styles'] if s['id'] == 'FE-060'), None),
     'layout': _cat_layouts.get('SC-008'),
     'color': next((c for c in catalog.build()['colors'] if c['id'] == 'C-34'), None)},
    '3:4', ['治愈'], False, 'normal', ref=False, image_mode='pure-image')
ok('纯图提示词同样是官方字段结构，不再把风格名和特征揉进括号',
   all(x in _pure_real for x in ('风格名称：', '主题色：', '画幅比例：3:4。',
                                 '核心风格特征：', '情绪基调：')),
   '纯图提示词：' + _pure_real[:60])
ok('纯图不再出现「纯图模式。」这种模型读不懂的系统术语，也不写排版要求',
   '纯图模式' not in _pure_real and '排版要求' not in _pure_real)

# ---------- 作者名不得进入提示词（2026-11-29）----------
# catalog 每个 style.ref 都是真实画家 / 作品名（Quentin Blake、Gemma Correll、三体…），
# 发给上游会撞「相似内容 / 版权」审核 400。1.1.126 的说明声称已修，代码却一直没改。
_all_styles = catalog.build()['styles']
_person_refs = [s for s in _all_styles if composer._looks_like_person(s.get('ref'))]
_ref_bad = []
for _st in _person_refs:
    _rf = str(_st.get('ref') or '').strip()
    _sel = {'style': _st, 'layout': _flat_layout, 'color': _cat_colors[0]}
    for _mode in ('graphic-text', 'pure-image', 'photo'):
        _p = composer.build_prompt(
            {'title': 't', 'body': 'b', 'scene': ''}, _sel, '3:4', [], False, 'normal',
            ref=False, image_mode=_mode)
        _p += composer.style_line(_st)
        if _rf.lower() in _p.lower():
            _ref_bad.append((_st.get('id'), _mode, _rf))
            break
ok('全部 %d 个风格的作者名都不进入任何模式提示词' % len(_person_refs),
   not _ref_bad, '前几条泄漏：' + str(_ref_bad[:5]))
ok('style_line 不写「参考 作者名」，graphic_head 不写「参考作者/风格名称」',
   '参考作者/风格名称' not in composer.graphic_head(
       {'ref': 'Quentin Blake', 'name_en': 'Loose Ink', 'features': '抖动墨线'},
       None, '3:4', None)
   and 'Quentin Blake' not in composer.style_line(
       {'ref': 'Quentin Blake', 'name_en': 'Loose Ink', 'features': '抖动墨线'})
   and '抖动墨线' in composer.style_line(
       {'ref': 'Quentin Blake', 'name_en': 'Loose Ink', 'features': '抖动墨线'}))
ok('随机推荐的关键词用 name_en 不用 ref',
   'style_name = str(S.get("name_en") or S.get("id") or "").strip()' in _src_app
   and 'style_name = str(S.get("ref")' not in _src_app)
# 单图快出图文（用户 2026-11-28）：只有一个 keyword 框、title 恒为空，以前整行文字槽位被丢掉，
# 出的全是画面没有字。现在 keyword 进「主题」槽位排字；theme 与 body 相同，只落一行不重复。
_single_graphic = composer.build_prompt(
    {'title': '', 'body': '有很多事你当时想不通，别着急，过段时间你可能就忘了。', 'scene': ''},
    {'layout': _cat_layouts.get('SC-008')}, '3:4', ['治愈'], False, 'normal', '',
    False, 'graphic-text', '')
ok('单图图文「主题 + 正文文字」两行都在，缺正文文字就只出画面不出字',
   '主题：有很多事你当时想不通' in _single_graphic
   and '正文文字：有很多事你当时想不通' in _single_graphic,
   '单图图文提示词：' + _single_graphic[-180:])
# 多图正常图文：title 与 body 各一句，仍按官方写法两行都给，不能被单图的去重误伤
_multi_graphic = composer.build_prompt(
    {'title': '别着急，很多事过段时间就忘了',
     'body': '有很多事你当时想不通，别着急，过段时间你可能就忘了。', 'scene': ''},
    {'layout': _cat_layouts.get('SC-008')}, '3:4', ['治愈'], False, 'normal', '',
    False, 'graphic-text', '')
ok('多图图文仍是主题 + 正文文字两行，不被单图去重误伤',
   '主题：别着急' in _multi_graphic and '正文文字：有很多事' in _multi_graphic,
   '多图图文提示词：' + _multi_graphic[-200:])

# SC-021 提示词截断（用户 2026-11-28）：2221 字里后半是类型枚举 + 点选交互规范，
# 是写给写词的人 / UI 看的，不是画面指令。layout_line 命中标记即从那里截断。
_sc021 = _cat_layouts.get('SC-021')
if _sc021:
    _sc021_line = composer.layout_line(_sc021)
    _sc021_raw = _sc021.get('prompt', '')
    ok('SC-021 排版要求砍掉类型枚举与交互点选规范，只留画面指令',
       all(x not in _sc021_line for x in ('七大核心转译类型', '交互点选输出规范',
                                          '1 种类型', '若需切换可直接回复编号'))
       and '真实摄影区' in _sc021_line and '艺术转译区' in _sc021_line
       and '40%–80%' in _sc021_line
       and len(_sc021_line) < len(_sc021_raw) * 0.6,
       '原始 %d 字 -> 保留 %d 字' % (len(_sc021_raw), len(_sc021_line)))
    ok('SC-021 截断后不留半截序号',
       not _sc021_line.rstrip().endswith(('3.', '3．', '3、')),
       '结尾：' + _sc021_line[-40:])
# 只选图型不选风格：提示词里一个画风字都没有，出图只能靠模型自由发挥（用户 2026-11-26 踩坑）
_no_style = asyncio.run(composer.compose({'layout_id': 'SC-008', 'ratio': '3:4',
                                          'mood': '治愈、松弛、幽默', 'image_mode': 'graphic-text',
                                          'topic': '有很多事你当时想不通，别着急，过段时间你可能就忘了。'},
                                         [], catalog.build()['layouts'], catalog.build()['colors']))
ok('没选风格时明确标记 style_missing，前端据此自动补画风',
   _no_style.get('style_missing') is True and _no_style['selection']['style'] is None,
   'selection：' + str(_no_style.get('selection')))
ok('没选风格时提示词确实没有风格字段（不是拼词偶发丢失）',
   '风格名称：' not in _no_style['items'][0]['prompt']
   and '核心风格特征：' not in _no_style['items'][0]['prompt'])
ok('纯图/图文/摄影三种模式指令各自独立',
   '纯图模式' in composer.build_instruction({'layout': _L[0]}, '3:4', [], False, 'normal', False, 'pure-image', '')
   and '图型：SC-002' not in composer.build_instruction({'layout': _L[0]}, '3:4', [], False, 'normal', False, 'pure-image', '')
   and '图文模式' in composer.build_instruction({}, '3:4', [], False, 'normal', False, 'graphic-text', '')
   and '摄影写真模式' in composer.build_instruction({}, '3:4', [], False, 'normal', False, 'photo', ''))
# 2026-11-27 晚（用户拿官方 skill 截图对比）：摄影模式以前把图型吞了，选了等于没选
_photo_instr = composer.build_instruction({'layout': _L[0], 'style': {'id': 'FE-005'},
                                          'color': {'id': 'C-31'}},
                                         '3:4', [], False, 'normal', False, 'photo', '情侣')
_photo_prompt = composer.build_prompt(
    {'title': '周末', 'body': '把手机放远'}, {'layout': _L[0]}, '3:4', [], False, 'normal',
    image_mode='photo', shoot='情侣')
ok('摄影模式带图型：指令有「图型：SC-002」，提示词有构图版式且明确不排字',
   '图型：SC-002' in _photo_instr
   and _photo_instr.startswith('摄影写真模式')
   # 字段顺序对齐官方：模式 → 图型 → 风格 → 主题色 → 画幅
   and _photo_instr.index('图型') < _photo_instr.index('风格') < _photo_instr.index('主题色')
   and '构图版式' in _photo_prompt and '画面里不排任何文字' in _photo_prompt)
_pure_c = asyncio.run(composer.compose({'image_mode': 'pure-image', 'ratio': '3:4',
                                        'items': [{'title': '猫', 'body': '窗台'}]}, [], _L, []))
ok('拼词接口接受 pure-image，模式集合齐全',
   composer.IMAGE_MODES == ('pure-image', 'graphic-text', 'photo')
   and composer.PURE_NO_TEXT in _pure_c['items'][0]['prompt'])

# _parse_props 健壮性：直接覆盖 LLM 返回变异形态（live 实测踩过的坑）
_pp = composer._parse_props
# 1) 纯 JSON 数组
_a1 = _pp('["一枚硬币","一卷瑜伽垫","一张工资条"]', 3)
ok('_parse_props：纯 JSON 数组解析正确',
   _a1 == ['一枚硬币', '一卷瑜伽垫', '一张工资条'], '解析结果：' + str(_a1))
# 2) JSON 字符串里套数组（模型把数组包成字符串返回：用 json.dumps 包两层，
#    保证外层是「字符串」而非数组，复刻模型真实返回形态）
_inner_json = json.dumps(['一枚硬币', '一卷瑜伽垫', '一张工资条'], ensure_ascii=False)
_a2 = _pp(json.dumps(_inner_json, ensure_ascii=False), 3)
ok('_parse_props：字符串套 JSON 双层解析正确',
   _a2 == ['一枚硬币', '一卷瑜伽垫', '一张工资条'], '解析结果：' + str(_a2))
# 3) ESC 等控制字符污染（实测出现 \x1b）
_a3 = _pp('[\x1b"一枚硬币", "一卷瑜伽垫", "一张工资条"]', 3)
ok('_parse_props：ESC/控制字符被清掉',
   _a3 == ['一枚硬币', '一卷瑜伽垫', '一张工资条'], '解析结果：' + str(_a3))
# 4) 夹带无中文的垃圾元素（如残留方括号/前缀符号）应被过滤，只留有效项
_a4 = _pp('["一枚硬币", "abc123", "一卷瑜伽垫"]', 2)
ok('_parse_props：无中文的垃圾元素被过滤、只留有效项',
   _a4 == ['一枚硬币', '一卷瑜伽垫'], '解析结果：' + str(_a4))
# 5) 返回数量与预期 n 不符时必须抛错，绝不带着错位继续
try:
    _bad = _pp('["一枚硬币", "一卷瑜伽垫"]', 3)
    _raise_ok = False
except RuntimeError:
    _raise_ok = True
ok('_parse_props：返回数量与预期不符时抛错（绝不带着错位继续）',
   _raise_ok, '期望抛 RuntimeError 却返回：' + (str(_bad) if not _raise_ok else ''))
# 5) 退化成逐行文本也能解析
_a5 = _pp('一枚硬币\n一卷瑜伽垫\n一张工资条', 3)
ok('_parse_props：逐行文本退化形态可解析',
   _a5 == ['一枚硬币', '一卷瑜伽垫', '一张工资条'], '解析结果：' + str(_a5))
# 6) ESC 被上游渲染成字面标签：`["一本旧书"]</escape>` 在 JSON 解析失败后会退化成
#    按行兜底，旧实现只剥首尾引号方括号，把 `" ]</escape>` 直接印进了提示词（v1.1.58 用户截图）
_a6 = _pp('["一本旧书"]</escape>', 1)
ok('_parse_props：ESC 残片 </escape> 不进道具名',
   _a6 == ['一本旧书'], '解析结果：' + str(_a6))
ok('道具名两边的孤立引号方括号一起削掉',
   composer.tidy_phrase('一本旧书" ]</escape>') == '一本旧书'
   and composer.tidy_phrase('["一枚硬币"') == '一枚硬币'
   and composer.tidy_phrase('&lt;/escape&gt;一卷瑜伽垫') == '一卷瑜伽垫',
   str([composer.tidy_phrase('一本旧书" ]</escape>'), composer.tidy_phrase('["一枚硬币"')]))
ok('号池清洗同时删开标签与闭标签，正文内容留住',
   pool._sanitize_text('正文<escape>[A</escape>结束') == '正文[A结束'
   and pool._sanitize_text('正文<ESC>B</ESC>结束') == '正文B结束'
   and pool._sanitize_text('a&lt;/escape&gt;b') == 'ab',
   repr(pool._sanitize_text('正文<escape>[A</escape>结束')))
_wrapped = composer._wrap_scene('一本旧书" ]</escape>', True)
ok('混进道具名的代码残片不会出现在小辅助图描述里',
   '</escape>' not in _wrapped and '" ]' not in _wrapped and '一本旧书' in _wrapped,
   _wrapped)
_dirty_prompt = composer.build_prompt(
    {'title': '猫', 'body': '窗台', 'scene': '一个微缩尺寸的小人和一本旧书" ]</escape>'},
    {}, '3:4', [], False, 'normal', '', False, 'pure-image', '')
ok('纯图提示词里不会有任何 ESC 标签残片',
   '</escape>' not in _dirty_prompt and '<escape>' not in _dirty_prompt
   and '一个微缩尺寸的小人和一本旧书。' in _dirty_prompt,
   _dirty_prompt[-260:])
try:
    from PIL import Image as _Img
    _src = _Img.new('RGB', (1536, 1024), (250, 245, 255))
    _cut = imaging.crop_to(_src, '2.35:1')
    ok('居中裁切比例正确', _cut.size[0] == 1536 and abs(_cut.size[0] / _cut.size[1] - 2.35) < 0.01,
       _cut.size)
    ok('不用裁的比例原样返回', imaging.crop_to(_src, '3:4').size == (1536, 1024))
except Exception as e:
    ok('裁切函数可用', False, str(e)[:100])

# ---- 2) 全量读接口 ----
print('\n=== 2. 读接口 ===')
client = httpx.Client(base_url=BASE, trust_env=False, timeout=30)
routes = [
    ('/', 200), ('/health', 200), ('/api/catalog', 200), ('/api/samples', 200), ('/api/pool', 200),
    ('/api/monitor', 200), ('/api/recent', 200), ('/api/history', 200),
    ('/api/tasks', 200), ('/api/drafts', 200), ('/api/pool/check', 200),
    ('/api/pool/fails', 200), ('/api/pool/panel', 200),
    ('/api/pool/service', 200),
    ('/api/pool/proxy', 200),
    ('/api/config', 200),
    ('/api/prompt/catalog', 200),
    ('/api/recipes', 200),
    ('/img/individual/FA/FA-001.webp', 200),
]
for path, expect in routes:
    try:
        r = client.get(path)
        ok(f'GET {path}', r.status_code == expect, f'HTTP {r.status_code} / {len(r.content)}B')
    except Exception as e:
        ok(f'GET {path}', False, type(e).__name__ + ': ' + str(e)[:100])

try:
    pc = client.get('/api/prompt/catalog').json()
    ok('提示词口味表非空', len(pc.get('flavors') or []) >= 10, f"{len(pc.get('flavors') or [])} 个口味")
    ok('提示词选项齐全', all(pc.get(k) for k in ('shots', 'tones', 'genders')),
       f"{len(pc.get('shots') or [])}/{len(pc.get('tones') or [])}/{len(pc.get('genders') or [])}")
    b1 = client.post('/api/prompt/build', json={'flavor': 'strawberry-cake'}).json()
    ok('提示词能拼出来', bool(b1.get('ok')) and 'pop-art' in (b1.get('prompt') or ''),
       f"{len(b1.get('prompt') or '')} 字符")
    ok('提示词中英双份', bool(b1.get('prompt_zh')) and '波普' in b1.get('prompt_zh', ''))
    b2 = client.post('/api/prompt/build',
                     json={'flavor': 'matcha-pudding', 'shot': 'close', 'tone': 'pastel'}).json()
    ok('构图档生效', 'close-up crop' in b2.get('prompt', ''))
    ok('色调档生效', 'pastel' in b2.get('prompt', '') and 'ultra saturated' not in b2.get('prompt', ''))
    ok('少年档生效', 'anime boy' in b2.get('prompt', ''))
    b3 = client.post('/api/prompt/build', json={'food': 'Tiramisu', 'colors': 'Coffee Brown'}).json()
    ok('自定义口味 + 单色告警', bool(b3.get('ok')) and bool(b3.get('warnings')),
       '; '.join(b3.get('warnings') or [])[:60])

    # 多系列 + 批量：系列下拉是数据驱动的，批量按口味顺序往后取
    ok('目录里系列表带 Niji 系',
       any(x.get('id') == 'pop-food-girl' and 'Niji' in (x.get('label') or '')
           for x in (pc.get('series') or [])))
    ok('系列不再带副标题 hint',
       all('hint' not in x for x in (pc.get('series') or [])),
       '用户 2026-11-30：那句「粗描边 + 网点…」看不懂，去掉')
    ok('目录带张数刻度且与上限一致',
       pc.get('max_batch') == 8 and pc.get('counts') == list(range(1, 9)),
       f"max_batch={pc.get('max_batch')}")
    bs = client.post('/api/prompt/batch', json={'flavor': 'cat', 'count': 3}).json()
    _bs_items = bs.get('items') or []
    ok('批量按口味顺序往后取，三条互不相同',
       bool(bs.get('ok')) and len(_bs_items) == 3
       and len({i.get('food') for i in _bs_items}) == 3,
       str([i.get('food_zh') for i in _bs_items])[:60])
    ok('批量条数上限夹在 8',
       client.post('/api/prompt/batch', json={'flavor': 'cat', 'count': 99}).json().get('count') == 8)
    _bc = client.post('/api/prompt/batch', json={'food': 'Tiramisu', 'count': 5}).json()
    ok('自定义食物批量退化为单条并给出说明',
       _bc.get('count') == 1 and bool(_bc.get('note')), str(_bc.get('note'))[:40])
    # 场景配方：按发布场景给成套参数，卡号必须在库里，内容包与代码分离
    try:
        import recipes as recipes_mod, os
        _dk = tempfile.mkdtemp(prefix='wb-recipes-')
        _old_home = os.environ.get('DSH_HOME')
        os.environ['DSH_HOME'] = _dk
        try:
            rc = recipes_mod.load()
            ok('场景配方三场景齐且每套卡号有效',
               {'wx-cover', 'xhs', 'video-cover'} <= {s['id'] for s in rc['scenes']}
               and rc['count'] >= 9 and not rc['invalid'],
               f"{rc['count']} 套 / 失效 {len(rc['invalid'])}")
            _wx = next(s for s in rc['scenes'] if s['id'] == 'wx-cover')
            _r0 = _wx['recipes'][0]
            ok('配方字段齐全：三张卡 + 画幅 + 关键词 + 字位 + 理由',
               all(_r0.get(k) for k in ('layout_id', 'style_id', 'color_id', 'ratio',
                                        'keyword', 'note', 'why')) and _r0['ratio'] == '2.35:1')
            ok('数据文件落在运行时目录，不在包内',
               str(recipes_mod._path()).startswith(_dk) and 'recipes.json' in str(recipes_mod._path()))
            _bad = {'scenes': [{'id': 'x', 'recipes': [{'id': 'r', 'ratio': '7:1'}]}]}
            _pf = pathlib.Path(_dk) / 'image-workbench' / 'recipes.json'
            _before = _pf.read_bytes()
            ok('坏内容包被拒且不写盘', recipes_mod.import_data(_bad).get('ok') is False
               and _pf.read_bytes() == _before)
            _new = {'version': 2, 'scenes': [
                {'id': 'xhs', 'recipes': [{'id': 'new-one', 'name': '新配方',
                  'layout_id': 'EC-001', 'style_id': 'FD-002', 'color_id': 'C-21',
                  'ratio': '3:4', 'keyword': '测试', 'note': '测试', 'why': '测试'}]}]}
            ok('导入新内容包后总数生效', recipes_mod.import_data(_new).get('ok') is True
               and recipes_mod.load()['count'] == 1)
            ok('恢复内置配方回到九套', recipes_mod.reset_seed()['count'] >= 9)
        finally:
            if _old_home is None:
                os.environ.pop('DSH_HOME', None)
            else:
                os.environ['DSH_HOME'] = _old_home
    except Exception as e:
        ok('场景配方模块', False, type(e).__name__ + ': ' + str(e)[:120])
    _html_recipes = ROOT / 'static' / 'index.html'
    _src_recipes = _html_recipes.read_text(encoding='utf-8')
    ok('前端有场景配方入口与载入逻辑',
       all(s in _src_recipes for s in ('id="comboRecipeBtn"', 'id="recipeDlg"',
                                       '/api/recipes', 'function rpApply'))
       and 'recipes_mod' in (ROOT / 'app.py').read_text(encoding='utf-8'))
    # 提示词页推送公众号：中文骨架随图进历史，历史推送时写开场白 + 每图完整提示词
    _zh_full = ("日系波普动漫海报，竖版 2:3，一个可爱少女拟人化成草莓蛋糕，粉色双马尾，"
                "草莓发卡，大眼睛；粗黑描边、平涂；背景是超大泡泡字；不要多余文字。")
    ok('中文骨架按句拆成一条条提示词，画幅参数也留着',
       app._wx_prompt_lines(_zh_full) == [
           '日系波普动漫海报，竖版 2:3，一个可爱少女拟人化成草莓蛋糕，粉色双马尾，草莓发卡，大眼睛',
           '粗黑描边、平涂', '背景是超大泡泡字', '不要多余文字'],
       str(app._wx_prompt_lines(_zh_full)))
    ok('空骨架不渲染提示词块',
       app._wx_prompt_lines('') == [] and app._wx_prompt_block('') == '')
    _intro = app._wx_prompt_intro('新中式水墨', ['远山', '竹影', '寒江孤舟'], 3)
    ok('开场白本地拼：系列名 + 张数 + 主题列表 + 风格特色',
       '新中式水墨' in _intro and '3 张' in _intro and '远山、竹影、寒江孤舟' in _intro
       and '宣纸' in _intro and '朱印' in _intro
       and '中文骨架提示词' not in _intro, _intro[:50])
    _feats = [(s.get('name'), s.get('wx_feature', ''))
              for s in (pc.get('series') or [])]
    ok('每个系列都写好了自己的特色，且互不重复',
       len(_feats) >= 5 and all(len(f) >= 40 for _, f in _feats)
       and len({f for _, f in _feats}) == len(_feats),
       str([(n, len(f)) for n, f in _feats]))
    _fb = app._wx_prompt_intro('没见过的系列', ['甲'], 1)
    ok('陌生系列兜底讲规则不讲空话',
       '统一的构图、配色和留白规则' in _fb and '中文骨架提示词' not in _fb,
       _fb[:60])
    ok('系列名为空时不出现「一组图片配图」',
       '一组图片配图' not in app._wx_prompt_intro('', [], 1))
    _pf = app._wx_prompt_footer('新中式水墨', ['远山', '竹影'], 2)
    _pf_html = app._wx_news_footer(_pf)
    ok('提示词配图结尾走本地模板，讲拿走提示词不讲本期话题',
       '写在最后' in _pf_html and '复制出去换个主题词' in _pf['closing']
       and '这期聊到' not in _pf_html and '#Bluxe的AI办公笔记' in _pf['tags'], _pf['closing'])
    ok('标签按真实题材走，不拿系列名或场合词凑数',
       all(t in _pf['tags'] for t in ('#水墨画', '#新中式', '#国风插画'))
       and '#新中式水墨' not in _pf['tags'] and '#AI配图' not in _pf['tags'], _pf['tags'])
    _pf_mix = app._wx_prompt_footer(['复古旅行海报', '新中式水墨', '等距微缩场景'], [], 3)
    ok('多系列合并时各取一张题材标签，不出现「三组配图」',
       all(t in _pf_mix['tags'] for t in ('#旅行海报', '#水墨画', '#微缩场景'))
       and '#三组配图' not in _pf_mix['tags'], _pf_mix['tags'])
    ok('系列名查不到时不硬编题材标签',
       app._wx_prompt_footer('没见过的系列', ['甲'], 1)['tags'] == '#提示词 #Bluxe的AI办公笔记')
    _sec = app._wx_news_section('远山', '', 'http://x/img.jpg', zh_line=_zh_full)
    ok('完整提示词渲染在图片下方，带标签且逐条列出',
       _sec.find('/img.jpg') < _sec.find('>提示词<')
       and _sec.count('border-left:3px solid') == 1
       and _sec.count('· ') == 4, _sec[-260:])
    _sec_plain = app._wx_news_section('远山', '', 'http://x/img.jpg')
    ok('普通图不渲染骨架行', 'border-left:3px solid' not in _sec_plain)
    _gr = app.GenRequest.model_fields
    ok('出图请求有 prompt_zh 与 source 字段',
       'prompt_zh' in _gr and 'source' in _gr and 'source' in _gr)
    _src_pg = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
    ok('提示词页提交带骨架与来源',
       all(s in _src_pg for s in ("prompt_zh: it.prompt_zh || ''", "source: 'prompt'",
                                  'group: (curSeries() && curSeries().name)')))
    ok('未知系列明确报错不静默回默认',
       client.post('/api/prompt/build',
                   json={'series': 'nope', 'flavor': 'cat'}).json().get('ok') is False)

    # 系列表扩容：一个系列一套题材语法，字段释义必须跟着系列换，不能全都是「发色/发饰」
    _sids = {x.get('id'): x for x in (pc.get('series') or [])}
    ok('系列表五套齐：波普少女 / 复古旅行 / 等距微缩 / 新中式水墨 / 彩铅折纸',
       {'pop-food-girl', 'vintage-travel', 'iso-diorama', 'ink-wash',
        'origami-paper'} <= set(_sids),
       '/'.join(_sids.keys()))
    ok('每个系列都备够主题，且六个参数槽齐全',
       all(len(x.get('flavors') or []) >= 6 and len(x.get('fields') or []) == 6
           for x in _sids.values()),
       str({k: len(v.get('flavors') or []) for k, v in _sids.items()}))
    _tv = client.post('/api/prompt/build',
                      json={'series': 'vintage-travel', 'flavor': 'kyoto',
                            'shot': 'frame', 'tone': 'warm'}).json()
    ok('旅行海报：地名进画面，画框档与暖旧纸档都落到提示词',
       bool(_tv.get('ok')) and 'Kyoto' in _tv.get('prompt', '')
       and 'cream paper border' in _tv.get('prompt', '')
       and 'aged paper tone' in _tv.get('prompt', '')
       and '[' not in _tv.get('prompt', '') and '[' not in _tv.get('prompt_zh', ''))
    _iso = client.post('/api/prompt/build',
                       json={'series': 'iso-diorama', 'flavor': 'konbini',
                             'shot': 'macro', 'tone': 'night'}).json()
    ok('等距微缩：场景名进提示词，微距与夜灯档生效',
       bool(_iso.get('ok')) and 'Convenience Store' in _iso.get('prompt', '')
       and 'top-down macro crop' in _iso.get('prompt', '')
       and 'Night mood' in _iso.get('prompt', ''))
    _ink = client.post('/api/prompt/build',
                       json={'series': 'ink-wash', 'flavor': 'mountain',
                             'shot': 'album', 'tone': 'dense'}).json()
    ok('水墨：留白与朱印写进模板，册页与浓墨档生效',
       bool(_ink.get('ok')) and 'seventy percent' in _ink.get('prompt', '')
       and 'album leaf' in _ink.get('prompt', '')
       and 'Dense dark ink' in _ink.get('prompt', '')
       and '七成留白' in _ink.get('prompt_zh', ''))
    _og1 = client.post('/api/prompt/build',
                       json={'series': 'origami-paper', 'flavor': 'hospital-corridor',
                             'shot': 'close', 'tone': 'art'}).json()
    ok('彩铅折纸：场景名进提示词，折纸艺术档与特写档生效',
       bool(_og1.get('ok')) and 'Hospital Corridor' in _og1.get('prompt', '')
       and 'Full-color paper sculpture mode' in _og1.get('prompt', '')
       and 'Tight medium close-up' in _og1.get('prompt', '')
       and '全彩纸雕' in _og1.get('prompt_zh', '')
       and '[' not in _og1.get('prompt', '') and '[' not in _og1.get('prompt_zh', ''))
    _og2 = client.post('/api/prompt/build',
                       json={'series': 'origami-paper', 'flavor': 'rainy-station',
                             'tone': 'deep'}).json()
    ok('彩铅折纸：折纸立体档纵深与浅桃粉肤落词',
       bool(_og2.get('ok')) and 'Three-dimensional paper diorama mode' in _og2.get('prompt', '')
       and 'peachy-pink' in _og2.get('prompt', '')
       and '浅桃粉' in _og2.get('prompt_zh', ''))
    ok('三套新系列没有「人物」维度，前端不该空占一列',
       all(_sids.get(k, {}).get('genders') == []
           for k in ('vintage-travel', 'iso-diorama', 'ink-wash')))
    ok('主色 1/2/3 个都说成人话，不留语法残渣',
       prompt_studio._palette(['A']) == 'A'
       and prompt_studio._palette(['A', 'B']) == 'A and B'
       and prompt_studio._palette(['A', 'B', 'C']) == 'A, B and C')
    _bm = client.post('/api/prompt/batch', json={'flavor': 'matcha-pudding', 'count': 2}).json()
    _bm_items = _bm.get('items') or []
    _bg = client.post('/api/prompt/batch',
                      json={'flavor': 'matcha-pudding', 'count': 2, 'gender': 'boy',
                            'gender_touched': True}).json()
    ok('点过性别才统一套用，否则每条按自己预设',
       [i.get('gender') for i in _bm_items] == ['boy', 'girl']
       and all(i.get('gender') == 'boy' for i in (_bg.get('items') or [])),
       str([i.get('gender') for i in _bm_items]))
    # 「选 3 种」时用户最容易怀疑「是不是出了三个一样的」，两点必须成立：
    # 批次内口味互不重复；手改字段被忽略时要明说
    _br = client.post('/api/prompt/batch',
                      json={'flavor': 'strawberry-cake', 'count': 3}).json()
    ok('选 3 种出的是 3 个不同口味，不是同一口味的 3 张',
       _br.get('count') == 3
       and len({i.get('food') for i in (_br.get('items') or [])}) == 3,
       str([i.get('food_zh') for i in (_br.get('items') or [])])[:60])
    _bt = client.post('/api/prompt/batch',
                      json={'flavor': 'strawberry-cake', 'count': 3,
                            'hair': 'black long hair', 'colors': 'Sky Blue,Grey'}).json()
    ok('批量忽略手改参数时明确告知，不静默吞掉',
       '发型' in (_bt.get('note') or '') and '配色' in (_bt.get('note') or ''),
       str(_bt.get('note'))[:60])
    ok('没改参数时不塞无意义的提示',
       not _br.get('note'))
except Exception as e:
    ok('提示词工坊接口', False, type(e).__name__ + ': ' + str(e)[:100])

try:
    p = client.get('/api/pool').json()
    ok('号池 snapshot 有 pool 统计', isinstance(p.get('pool'), dict),
       f"{p.get('pool', {}).get('total')} 号 / 配额 {p.get('pool', {}).get('quota_total')}")
    ok('号池在线', bool(p.get('pool', {}).get('online')))
    # 失败换号：snapshot 要能给出「今天谁失败过几次」
    ok('号池 snapshot 有今日失败统计', isinstance(p.get('fails_today'), int),
       f"今日失败 {p.get('fails_today')} 次 / 涉及 {len(p.get('fail_accounts') or [])} 个号")
    f = client.get('/api/pool/fails').json()
    ok('GET /api/pool/fails 有结构', isinstance(f.get('items'), list) and 'total_today' in f,
       f"{f.get('total_today')} 次")
except Exception as e:
    ok('号池 snapshot 可解析', False, str(e)[:120])

# 出口代理 GET 应回传 proxy_auto_url 字段（零配置自动探测标记）
try:
    pr = client.get('/api/pool/proxy').json()
    ok('GET /api/pool/proxy 回传 proxy_auto_url 字段',
       'proxy_auto_url' in pr, f"auto={pr.get('proxy_auto_url') or '—'}")
except Exception as e:
    ok('GET /api/pool/proxy 可解析', False, str(e)[:120])

# 出口代理那一栏按本机实时探测结果反显，不写死地址：换机器要能跟着变
try:
    eg = client.get('/api/pool/egress').json()
    ok('GET /api/pool/egress 给出本机探测结果',
       eg.get('ok') is True and 'url' in eg and isinstance(eg.get('ports'), list),
       f"{eg.get('url') or '未探测到'}（来源 {eg.get('source')}）")
    ok('探测结果带候选端口列表', isinstance(eg.get('ports'), list),
       f"{len(eg.get('ports') or [])} 个端口在监听")
except Exception as e:
    ok('GET /api/pool/egress 可解析', False, str(e)[:120])

# 「接口与号池」面板：账号导入 / 删号全靠它，字段缺一个前端就是空白
try:
    pn = client.get('/api/pool/panel').json()
    ok('panel 有 local / online 标志',
       isinstance(pn.get('local'), bool) and isinstance(pn.get('online'), bool),
       f"local={pn.get('local')} online={pn.get('online')}")
    ok('panel 给出对外接口地址', str(pn.get('base_url', '')).startswith('http'),
       pn.get('base_url'))
    sv = pn.get('service') or {}
    ok('panel 带内置号池服务快照',
       isinstance(sv.get('manageable'), bool) and isinstance(sv.get('runtime_ready'), bool)
       and 'auto_start' in sv, f"port={sv.get('port')} runtime={sv.get('runtime_ready')}")
    # 用户可能临时把接口切到 38650 写作池，那时 manageable=False 是正确行为，
    # 不能拿「当下选了哪个池」当回归标准；只校验常量与端口-自洽关系。
    ok('内置号池默认端口仍是 38651（不是写作台 38650）',
       pool_service.DEFAULT_PORT == 38651 and 38650 in pool_service.FOREIGN_PORTS,
       f'DEFAULT_PORT={pool_service.DEFAULT_PORT}')
    ok('manageable 与当前端口自洽',
       (sv.get('manageable') is True) ==
       (bool(sv.get('local')) and int(sv.get('port') or 0) not in pool_service.FOREIGN_PORTS),
       f'port={sv.get("port")} local={sv.get("local")} manageable={sv.get("manageable")}')
    ok('号池运行时就绪（uv + source + venv）', sv.get('runtime_ready') is True,
       sv.get('runtime_reason'))
    if pn.get('local') and pn.get('online'):
        accs = pn.get('accounts') or []
        ok('panel 账号带掩码邮箱与状态',
           bool(accs) and all(a.get('email') and a.get('status') for a in accs),
           f"{accs[0]['email'] if accs else '—'} / 共 {pn.get('total')} 个")
        # 账号 id 必须是 12 位摘要：access_token 不能出现在前端
        ok('panel 账号 id 是摘要不是 token',
           all(len(str(a.get('id') or '')) == 12 for a in accs),
           accs[0].get('id') if accs else '')
        ok('panel 能拿到用户 Key 明文（供复制）', bool(pn.get('api_key')),
           pn.get('api_key_masked'))
    else:
        print('      当前接口不是本机号池，跳过账号字段断言')
except Exception as e:
    ok('GET /api/pool/panel 可用', False, str(e)[:120])

# 内置号池服务：状态可读、自动拉起开关可写（只写回原值，不改变用户设置）
try:
    svc = client.get('/api/pool/service').json()
    ok('服务状态字段齐全',
       all(k in svc for k in ('port', 'home', 'running', 'online', 'auto_start',
                              'runtime_ready', 'manageable', 'message')),
       f"port={svc.get('port')} online={svc.get('online')} total={svc.get('total')}")
    r = client.post('/api/pool/service/auto', json={'enabled': bool(svc.get('auto_start'))})
    d = r.json()
    ok('POST /api/pool/service/auto 可写', r.status_code == 200 and d.get('ok') is True
       and d.get('auto_start') == bool(svc.get('auto_start')), f'HTTP {r.status_code}')
except Exception as e:
    ok('GET /api/pool/service 可用', False, str(e)[:120])

# 导入解析：三种常见粘贴格式都要认，认不出时不能瞎编 token
try:
    _tk = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.abc12345'
    _a, _ = pool_admin.parse_tokens(_tk)
    _b, _ = pool_admin.parse_tokens(json.dumps([{'access_token': _tk}]))
    _c, _bad = pool_admin.parse_tokens('a@b.com----pw----' + _tk + '\n乱七八糟')
    ok('导入解析：裸 token / JSON / 老导出格式',
       _a == [_tk] and _b == [_tk] and _c == [_tk] and _bad == 1,
       f'{len(_a)}/{len(_b)}/{len(_c)} bad={_bad}')
    ok('导入解析：没有 token 时不编造', pool_admin.parse_tokens('这不是 token')[0] == [])
    _row = {'access_token': _tk, 'email': 'a@x.com', 'password': 'pw1',
            'source_type': 'web', 'quota': 25, 'status': '正常'}
    _t, _it, _b = pool_admin.parse_import(json.dumps([_row]))
    ok('JSON 导入保留密码与来源类型',
       _t == [] and len(_it) == 1 and _it[0].get('password') == 'pw1'
       and _it[0].get('source_type') == 'web' and _b == 0,
       f'{len(_it)} 条 / {sorted(_it[0]) if _it else []}')
    ok('JSON 导入不灌运行态数据',
       'quota' not in (_it[0] if _it else {}) and 'status' not in (_it[0] if _it else {}))
    _tk2 = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ5In0.bbb67890'
    _t2, _it2, _ = pool_admin.parse_import(json.dumps({'items': [_row, _tk2]}))
    ok('导入混合格式：对象走 accounts、纯串走 tokens',
       len(_it2) == 1 and _t2 == [_tk2], f'obj={len(_it2)} raw={len(_t2)}')
    ok('导入解析：accessToken 别名归一',
       pool_admin.parse_import(json.dumps({'accessToken': _tk, 'password': 'pw'}))[1][0]['access_token'] == _tk)
    ok('导入解析：带 BOM 的 txt 文件',
       pool_admin.parse_import('\ufeff' + _tk)[0] == [_tk])
    _csv = 'email,password,access_token\r\na@b.com,pw1,' + _tk + '\r\nc@d.com,pw2,' + _tk2
    _ct, _, _cb = pool_admin.parse_import(_csv)
    ok('导入解析：CSV 表头跳过、CRLF 兼容',
       _ct == [_tk, _tk2] and _cb == 0, f'{len(_ct)} 条 / bad={_cb}')
    # 五段式「首登料」：邮箱----密码----邮箱Client ID----邮箱Refresh Token----AT
    # 第 4 段是微软 MSA 邮箱令牌，绝不能被当成号池的 refresh_token 提交。
    _mail_rt = ('M.C535_SN1.0.U.MsaArtifacts.-CgyvaETosvszterVMMhyTAqQdRDx0FMPDuNxRjzP'
                '!mpzzeyPlYSeqOkMN9W0m9aWwvjO5DZtLl6jb3dKlIP7PHuCRV7$')
    _cid = '9e5f94bc-e8a4-4e73-b8be-63364c364c29d753'
    _five = 'a@b.com----pw1----' + _cid + '----' + _mail_rt + '----' + _tk
    _note = '不会用的别买，发货格式：邮箱----邮箱密码----邮箱Client ID----邮箱Refresh Token----AT'
    _t5, _i5, _b5 = pool_admin.parse_import(_five + '\n' + _note)
    _one = _i5[0] if _i5 else {}
    ok('导入解析：五段式发料保留完整资料',
       _t5 == [] and len(_i5) == 1 and _b5 == 0
       and _one.get('email') == 'a@b.com' and _one.get('password') == 'pw1'
       and _one.get('mail_client_id') == _cid
       and _one.get('mail_refresh_token') == _mail_rt
       and _one.get('access_token') == _tk and _one.get('source_type') == 'web',
       f'items={len(_i5)} bad={_b5} keys={sorted(_one)}')
    ok('导入解析：邮箱 Refresh Token 不写成号池 refresh_token',
       'refresh_token' not in _one and _one.get('mail_refresh_token') == _mail_rt)
    ok('导入解析：发料说明行不算坏行', _b5 == 0, f'bad={_b5}')
    _t3, _i3, _ = pool_admin.parse_import('c@d.com----pw2----' + _tk2)
    ok('导入解析：三段式发料也带邮箱密码',
       _t3 == [] and len(_i3) == 1 and _i3[0].get('password') == 'pw2'
       and _i3[0].get('access_token') == _tk2)
    _guarded = pool_admin.parse_import(
        json.dumps([{'access_token': _tk, 'refresh_token': _mail_rt}]))[1][0]
    ok('导入解析：误填到 refresh_token 的邮箱料自动归档',
       'refresh_token' not in _guarded and _guarded.get('mail_refresh_token') == _mail_rt)
    # 真实发料里出现过 JWT 签名含连续横线的行，按分隔符硬切会把资料劈丢
    _tk_dash = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ6In0.abc----def12345'
    _dash_row = 'e@f.com----pw3----' + _cid + '----' + _mail_rt + '----' + _tk_dash
    _td, _idd, _bd = pool_admin.parse_import(_dash_row)
    ok('导入解析：JWT 内含连续横线也不丢资料',
       _td == [] and len(_idd) == 1 and _bd == 0
       and _idd[0].get('access_token') == _tk_dash
       and _idd[0].get('password') == 'pw3'
       and _idd[0].get('mail_refresh_token') == _mail_rt,
       f'items={len(_idd)} bad={_bd}')
    _mt, _mi, _mb = pool_admin.parse_import(_five + '\n' + _tk2)
    ok('导入解析：五段式与裸 token 混贴不重复',
       _mt == [_tk2] and len(_mi) == 1 and _mb == 0,
       f'raw={len(_mt)} obj={len(_mi)} bad={_mb}')
except Exception as e:
    ok('导入解析可用', False, str(e)[:120])

# 人工剔除名单：只存摘要、重导自动跳过、启用解封
try:
    import tempfile
    from pathlib import Path as _Path
    with tempfile.TemporaryDirectory() as _td:
        _bid = pool_admin.blacklist_id(_tk)
        ok('剔除名单：只存摘要不存明文',
           _bid != _tk and len(_bid) == 24 and pool_admin.load_blacklist(_td) == set())
        _n = pool_admin.blacklist_add(_td, [_tk, _tk2, _tk])
        ok('剔除名单：停用 / 删除后入名单且去重',
           _n == 2 and len(pool_admin.load_blacklist(_td)) == 2, f'added={_n}')
        _ft, _fi, _fb = pool_admin.filter_blacklisted(
            [_tk, _tk2], [{'access_token': _tk}], pool_admin.load_blacklist(_td))
        ok('剔除名单：重导时自动跳过',
           _ft == [] and _fi == [] and _fb == 3, f'skipped={_fb}')
        _raw = (_Path(_td) / pool_admin.BLACKLIST_FILE).read_text(encoding='utf-8')
        ok('剔除名单：磁盘上无明文 token', _tk not in _raw and _tk2 not in _raw)
        _n2 = pool_admin.blacklist_remove(_td, [_tk])
        ok('剔除名单：启用账号即解封',
           _n2 == 1 and len(pool_admin.load_blacklist(_td)) == 1, f'removed={_n2}')
except Exception as e:
    ok('剔除名单可用', False, str(e)[:120])

# 跨批次换图：原位替换，图和标题/文案/提示词一起搬，位置与批次归属不动
try:
    import tempfile, json as _json
    from pathlib import Path as _P
    import history as _hist
    with tempfile.TemporaryDirectory() as _td:
        _root = _P(_td)
        _img = _root / 'images'; _img.mkdir()
        _th = _root / 'thumbs'; _th.mkdir()
        (_img / 'src.png').write_bytes(b'PNG' * 100)
        (_th / 'dst1_c.webp').write_bytes(b'old')
        _rows = [
            {'id': 'dst1', 'task_id': 'T1', 'seq': 0, 'created': 1, 'finished': 2,
             'group': '批次A', 'status': 'error', 'error': '高度重复',
             'title': '旧标题', 'body': '旧文案', 'prompt': '旧提示词', 'image': None},
            {'id': 'src1', 'task_id': 'T2', 'seq': 1, 'created': 3, 'finished': 4,
             'group': '批次B', 'status': 'done', 'title': '新标题', 'body': '新文案',
             'prompt': '新提示词', 'image': 'src.png', 'ratio': '1:1',
             'account': 'new@x.com'},
        ]
        _hp = _root / 'hist.jsonl'
        _hp.write_text('\n'.join(_json.dumps(r, ensure_ascii=False) for r in _rows) + '\n',
                       encoding='utf-8')
        _h = _hist.History(_hp, _img, _th)
        _r = _h.fill_slot('dst1', 'src1')
        _d = _h.get('dst1') or {}
        ok('换图：图 / 标题 / 文案 / 提示词一起搬过来',
           _r.get('ok') and _d.get('status') == 'done' and _d.get('title') == '新标题'
           and _d.get('body') == '新文案' and _d.get('prompt') == '新提示词',
           str(_d)[:120])
        ok('换图：位置、批次归属、排序字段不动',
           _d.get('id') == 'dst1' and _d.get('task_id') == 'T1'
           and _d.get('seq') == 0 and _d.get('group') == '批次A')
        ok('换图：图片独立复制，不和来源共用文件',
           bool(_d.get('image')) and (_img / _d['image']).is_file()
           and _d['image'] != 'src.png' and (_img / 'src.png').is_file())
        ok('换图：旧缩略图缓存清掉（不残留旧图）',
           not (_th / 'dst1_c.webp').exists())
        ok('换图：同一张拒绝自替换', _h.fill_slot('dst1', 'dst1').get('ok') is False)
        _pall = _h.pick()
        _pex = _h.pick(exclude_task='T1')
        ok('换图：候选只要成图，且能排除当前批次',
           _pall['total'] == 2 and _pex['total'] == 1
           and _pex['items'][0]['task_id'] == 'T2',
           f"all={_pall['total']} excl={_pex['total']}")
        ok('换图：原位替换不追加重复记录',
           len([x for x in _hp.read_text(encoding='utf-8').splitlines() if x.strip()]) == 2)
except Exception as e:
    ok('跨批次换图可用', False, str(e)[:120])

# 删单张：只删这一条，同批其他图不动；记录没了，推送里自然也不再有这一屏
try:
    import tempfile as _tf2, json as _json2
    from pathlib import Path as _P2
    import history as _hist2
    with _tf2.TemporaryDirectory() as _td2:
        _r2 = _P2(_td2)
        _img2 = _r2 / 'images'; _img2.mkdir()
        _th2 = _r2 / 'thumbs'; _th2.mkdir()
        for _n in ('a.png', 'b.png'):
            (_img2 / _n).write_bytes(b'PNG' * 100)
        for _n in ('a_c.webp', 'a_p.webp', 'b_c.webp'):
            (_th2 / _n).write_bytes(b'old')
        _rows2 = [
            {'id': 'a', 'task_id': 'T1', 'seq': 0, 'group': '批次A', 'status': 'done',
             'title': '要删的', 'body': '要删的文案', 'prompt': '要删的提示词', 'image': 'a.png'},
            {'id': 'b', 'task_id': 'T1', 'seq': 1, 'group': '批次A', 'status': 'done',
             'title': '要留的', 'body': '留下的文案', 'image': 'b.png'},
            {'id': 'c', 'task_id': 'T2', 'seq': 0, 'group': '批次B', 'status': 'error',
             'error': '高度重复', 'title': '别处的'},
        ]
        _hp2 = _r2 / 'hist.jsonl'
        _hp2.write_text('\n'.join(_json2.dumps(r, ensure_ascii=False) for r in _rows2) + '\n',
                        encoding='utf-8')
        _h2 = _hist2.History(_hp2, _img2, _th2)
        _dr = _h2.remove_one('a')
        ok('删单张：返回剩余条数与任务归属',
           _dr.get('ok') and _dr.get('left') == 1 and _dr.get('task_id') == 'T1',
           str(_dr))
        ok('删单张：记录、原图、缩略图一起清掉',
           _h2.get('a') is None and not (_img2 / 'a.png').exists()
           and not (_th2 / 'a_c.webp').exists() and _dr.get('images', 0) >= 3)
        ok('删单张：同批其他图和别的批次都不动',
           _h2.get('b') is not None and (_img2 / 'b.png').exists()
           and (_th2 / 'b_c.webp').exists() and _h2.get('c') is not None)
        ok('删单张：这条的标题/文案/提示词跟着消失（推送里也没了）',
           all(i.get('title') != '要删的' for i in (_h2.task_one('T1') or {}).get('items', [])))
        ok('删单张：删不存在的 id 安全返回',
           _h2.remove_one('nope').get('ok') is False)
except Exception as e:
    ok('删单张可用', False, str(e)[:120])

# 额度为 0 的号不再算「可用」
try:
    _rows = [{'status': '正常', 'quota': 0, 'cls': 'ok'},
             {'status': '正常', 'quota': 25, 'cls': 'ok'}]
    _o = {'active': 2, 'limited': 0, 'total': 2, 'quota': 25,
          'message': '2 个账号 · 可用 2 · 配额 25'}
    _z = pool_admin.normalize_zero_quota(_rows, _o)
    ok('面板：额度为 0 的号显示为限流且不计入可用',
       _z == 1 and _rows[0]['status'] == '限流' and _rows[1]['status'] == '正常'
       and _o['active'] == 1 and _o['limited'] == 1 and '可用 1' in _o['message'])
except Exception as e:
    ok('面板额度口径可用', False, str(e)[:120])

# 成品图路由：不裁切的比例直连原图，裁切的给裁好的 PNG
# 历史里混着「只生成文案」的 done 记录（image=None），拿它验图片路由必然 404，
# 所以先挑一条真正带图的记录，别被最新一条文案误报成回归。
try:
    _items = (client.get('/api/history').json() or {}).get('items') or []
    _with_img = [x for x in _items if x.get('image') or x.get('image_url')]
    if _with_img:
        _jid = _with_img[0]['id']
        r = client.get(f'/api/history/{_jid}/final')
        ok('GET /api/history/{id}/final', r.status_code == 200 and
           r.headers.get('content-type', '').startswith('image/'),
           f'HTTP {r.status_code} / {len(r.content)}B / 跳过 {len(_items)-len(_with_img)} 条无图记录')
    else:
        ok('历史里有可用记录', False, '没有带图记录，跳过 final 路由')
except Exception as e:
    ok('GET /api/history/{id}/final', False, str(e)[:120])

# ---- 3) 纯本地拼装（不消耗额度）----print('\n=== 3. 本地拼装 ===')
compose_body = {
    'style_id': app.CATALOG['styles'][0]['id'],
    'layout_id': app.CATALOG['layouts'][0]['id'],
    'color_id': app.CATALOG['colors'][0]['id'],
    'ratio': '3:4', 'mood': '治愈、松弛、幽默', 'fusion': True,
    'topic': '如何停止内耗', 'image_mode': 'graphic-text',
    'items': [{'title': '先把事情写下来', 'body': '写下来，脑子就空了', 'scene': '书桌前'}],
}
try:
    r = client.post('/api/compose', json=compose_body)
    d = r.json()
    ok('POST /api/compose', r.status_code == 200 and bool(d), f'HTTP {r.status_code}')
    print('      返回键:', list(d.keys())[:8])
except Exception as e:
    ok('POST /api/compose', False, str(e)[:120])
try:
    r = client.post('/api/preview', json={'mode': 'image', 'topic': '测试',
                                          'prompt': '一只橘猫在旧书店门口晒太阳'})
    ok('POST /api/preview', r.status_code == 200 and bool(r.json().get('prompt')))
except Exception as e:
    ok('POST /api/preview', False, str(e)[:120])

# ---- 4) 端到端真实出图 ----
if not QUICK:
    print('\n=== 4. 端到端出图（会消耗 1 次号池配额）===')
    gen_body = {
        'mode': 'image', 'topic': '冒烟测试', 'title': '冒烟测试',
        'body': '一只橘猫蜷在旧书店门槛上打盹', 'ratio': '3:4',
        'image_mode': 'graphic-text', 'seq': 0, 'group': '__smoke__',
        'prompt': ('请生成一张插画：清晨的旧书店门口，木质门框挂着一串黄铜风铃，'
                   '一只橘猫蜷在门槛上打盹，阳光斜射进来，空气里浮着细小尘埃。'
                   '手绘水彩质感，柔和暖色调，画面干净，不要文字，不要水印，竖版构图。'),
    }
    try:
        r = client.post('/api/generate', json=gen_body, timeout=30)
        jid = r.json().get('job_id') if r.status_code == 200 else ''
        ok('POST /api/generate', bool(jid), f'HTTP {r.status_code} job={jid}')
    except Exception as e:
        jid = ''
        ok('POST /api/generate', False, str(e)[:120])
    if jid:
        deadline = time.time() + 300
        status, job = '', {}
        while time.time() < deadline:
            time.sleep(3)
            try:
                job = client.get('/api/jobs/' + jid, timeout=20).json()
                status = str(job.get('status') or '')
                if status in ('done', 'error'):
                    break
            except Exception:
                pass
        ok('任务走到终态', status in ('done', 'error'), f'status={status}')
        if status == 'done':
            img = (job.get('result') or {}).get('image')
            f = ROOT / 'images' / str(img)
            ok('原图已落盘', bool(img) and f.is_file(),
               f'{img} / {f.stat().st_size if f.is_file() else 0} B')
            if f.is_file():
                ok('原图是 PNG', f.read_bytes()[:8] == b'\x89PNG\r\n\x1a\n')
                time.sleep(2)
                ok('card 压缩图已生成', (ROOT / 'thumbs' / f'{jid}_c.webp').is_file())
                ok('preview 压缩图已生成', (ROOT / 'thumbs' / f'{jid}_p.webp').is_file())
                try:
                    dl = client.get('/api/history/' + jid + '/download')
                    ok('下载返回原图', dl.status_code == 200 and len(dl.content) == f.stat().st_size,
                       f'{len(dl.content)} B')
                except Exception as e:
                    ok('下载返回原图', False, str(e)[:100])
                ok('历史记录已写入', any(x.get('id') == jid for x in
                                    client.get('/api/history').json().get('items', [])))
        else:
            print('      错误信息:', str(job.get('error') or '')[:250])

# ---------- 接口配置历史 + 失效号自动清理 ----------
_src_admin = (ROOT / 'pool_admin.py').read_text(encoding='utf-8')
ok('后端有档案存取 helper', all(x in _src_app for x in (
    'def _upsert_profile', 'def _seed_profiles', 'PROFILE_KEYS', 'provider_profiles')))
ok('档案存地址 / Key / 号池目录三件套',
   '"pool_dir", "api_key"' in _src_app and '"api_base_url"' in _src_app)
ok('档案视图只回脱敏 Key', 'api_key_masked' in _src_app and 'api_key_set' in _src_app)
ok('档案三个接口齐全', all(x in _src_app for x in (
    '@app.get("/api/config/profiles")',
    '@app.post("/api/config/profiles/switch")',
    '@app.post("/api/config/profiles/delete")')))
ok('切换整套恢复并重探号池', 'await POOL.refresh_env_ids()' in _src_app
   and 'cfg["provider_profiles"] = _upsert_profile(cfg)' in _src_app)
ok('删当前在用的档案有保护', '正在用的这份不能删' in _src_app)
ok('保存前后各存一次档案（换池不丢旧 Key）',
   _src_app.count('cfg["provider_profiles"] = _upsert_profile(cfg)') >= 3)
ok('首次启用补种本机两个号池', 'LOCAL_POOL_PORTS.items()' in _src_app
   and '_read_pool_user_key(seed)' in _src_app)
ok('档案按端口校正 pool_dir', 'LOCAL_POOL_PORTS.get(port)' in _src_app)
ok('前端有历史下拉、删除入口与清理开关', all(x in _src_html for x in (
    'id="cfgProfile"', 'id="cfgProfDel"', 'id="pPurgeDead"', 'loadProfiles(')))
ok('切换请求带档案 id', '/api/config/profiles/switch' in _src_html
   and 'JSON.stringify({id})' in _src_html)

ok('失效号判定三项同时命中', 'def is_hard_dead' in _src_admin
   and '!= "异常"' in _src_admin and '!= 0' in _src_admin)
ok('临时故障词被排除（代理/超时/限流）',
   'TEMP_ERR_RE' in _src_admin and 'proxy|connect|timeout' in _src_admin)
ok('限流号不会被删', pool_admin.is_hard_dead(
   {'status': '限流', 'quota': 0, 'error': 'token invalidated'}) is False)
ok('代理故障不会被删', pool_admin.is_hard_dead(
   {'status': '异常', 'quota': 0, 'error': 'proxy connect timeout'}) is False)
ok('人工停用不会被删', pool_admin.is_hard_dead(
   {'status': '禁用', 'quota': 0, 'error': 'token expired'}) is False)
ok('硬失效号命中', pool_admin.is_hard_dead(
   {'status': '异常', 'quota': 0, 'error': 'token invalidated (/backend-api/me)'}) is True)
ok('全池同时失效有跳过保护', 'len(dead) >= len(rows)' in _src_admin)
ok('清理有节流与防重入', '_PURGE_BUSY' in _src_admin and '_PURGE_INTERVAL' in _src_admin)
ok('清理可关且默认开', 'def purge_enabled' in _src_admin
   and 'auto_purge_dead' in _src_app)
ok('删除会进剔除名单', 'blacklist_add(tgt["home"], tokens)' in _src_admin)
ok('面板里接了自动清理', 'await _auto_purge_dead(rows, tgt, cfg)' in _src_admin)

# ---- 配置档案页：左右分栏 + 四态 + 三个新接口 ----
ok('第一项是独立的工作台重命名（全局项）',
   'id="cfgRenameInput"' in _src_html and 'JSON.stringify({app_name:v})' in _src_html)
ok('第二项左右分栏且列表末尾固定新增项',
   'class="prof-split"' in _src_html and 'data-padd="1"' in _src_html
   and '＋ 新增接口' in _src_html)
ok('详情区分查看 / 编辑 / 新增 / 空四态',
   all(x in _src_html for x in ("pChip('view')", "pChip('edit')",
                                "pChip('create')", "pChip('empty')")))
ok('未选中时是空态且不提供保存',
   '还没有选中号池' in _src_html and '未选中时不提供保存' in _src_html)
ok('新增必填三项、地址格式与唯一性校验齐全',
   all(x in _src_html for x in ('请填名称（用于列表展示）',
       '需以 http:// 或 https:// 开头', '新增接口必须填 API Key', '该地址已有档案')))
ok('保存失败保留表单与已填内容', '改动仍留在表单里' in _src_html)
# 用户 2026-11-27：目录框要直接回显真实路径，别留空让人猜；原样存回默认目录不能变成自定义
ok('保存目录回显实际路径 + 默认路径存回不落自定义',
   "$('#cfgOutDir').value = d.output_dir || def;" in _src_html
   and 'output_dir_is_default ? \'\' :' not in _src_html
   and 'function refreshWsPane()' in _src_html
   and "if (tab === 'ws'){" in _src_html
   and '"" if d.resolve() == OUT_DIR.resolve() else str(d)' in _src_app)
ok('档案保存走新增 / 编辑独立接口', "'POST':'PATCH'" in _src_html)
ok('老全局控件搬进设置弹窗后仍一个不少',
   all(x in _src_html for x in ('id="cfgBase"', 'id="cfgWxGateway"',
       'id="cfgSave"', 'id="cfgOutDir"'))
   and '<details class="cfg-more">' not in _src_html)
ok('后端补齐单档案详情 / 新增 / 编辑三接口',
   all(x in _src_app for x in ('@app.get("/api/config/profiles/{pid}")',
       '@app.post("/api/config/profiles")', '@app.patch("/api/config/profiles/{pid}")')))
ok('详情接口只回脱敏 Key', 'def _profile_detail' in _src_app
   and 'masked = (key[:6]' in _src_app and 'api_key_masked' in _src_app)
ok('新增档案不等于启用（不重探、不冒充最近使用）',
   'x["last_used"] = 0' in _src_app and 'api_config_profile_create' in _src_app)
ok('编辑激活项才同步顶层配置并重探号池',
   'was_active = pid == _active_profile_id(cfg)' in _src_app
   and 'if was_active:' in _src_app and 'await POOL.refresh_env_ids()' in _src_app)
ok('编辑时留空 API Key 沿用、不清空',
   'if b.get("api_key"):' in _src_app and '留空 = 沿用' in _src_app)
ok('重复地址 / 重名返回 409 且激活档案禁删',
   'raise HTTPException(409' in _src_app and '正在用的这份不能删' in _src_app)

# 状态栏「生成中 · X」不能再把账号占位写成接口类型（用户曾因此以为写文章走了生图接口）
ok('任务状态占位按模式区分且中性',
   'label = "出图任务" if job["mode"] == "image" else "文案任务"' in _src_pool
   and 'id": 0, "masked": "当前接口"' in _src_pool)
ok('endpoint / pool_stat / provider_cfg 默认名都不再叫生图接口',
   _src_pool.count('"生图接口"') == 0
   and '"当前接口"' in _src_pool)
ok('号池 chat 日志无 account_email 的已知限制已写明',
   '没有 account_email' in _src_pool and '无法归因到具体账号' in _src_pool)
ok('号池未就绪报错不再写「生图号池 / 再出图」',
   '尚未配置生图号池' not in _src_app and '后再出图' not in _src_app
   and '尚未配置接口' in _src_app)
ok('档案名兼容新旧两版默认名',
   'n not in ("生图接口", "当前接口")' in _src_app)
ok('配置页签改为「接口配置」且不再出现「出图接口」',
   'data-tab="iface" role="tab">接口配置<' in _src_html
   and '>出图接口<' not in _src_html)
ok('完成态只跟真实脱敏账号，占位不当账号显示',
   "const who = /@/.test(d.account || '') ? d.account : ''" in _src_html
   and "statusEl.textContent = '完成' + (who ? ' · ' + who : '')" in _src_html)

# ---------- 配置页去重：折叠区只留全局项，接口参数归第 2 项档案区 ----------
import re as _re
_m = _re.search(r'function cfgPayload\(\)\{(.*?)\n\}', _src_html, _re.S)
_cfg_body = _m.group(1) if _m else ''
ok('旧接口表单保留 DOM 与全部 id 但整体隐藏',
   '<div id="cfgLegacyIface" style="display:none"' in _src_html
   and all(f'id="{x}"' in _src_html for x in
           ('cfgBase', 'cfgKey', 'cfgAppName', 'cfgModelImage', 'cfgEdits', 'cfgFormat', 'cfgEditsStyle')))
ok('折叠区已拆除，全局项平铺在工作台设置分组',
   '<details class="cfg-more"' not in _src_html
   and 'id="setPaneWs"' in _src_html)
ok('「其他设置」标题不再写「当前接口参数」',
   '<summary>其他设置：图片保存目录 / 公众号推送</summary>' not in _src_html
   and '其他设置：当前接口参数' not in _src_html)
ok('接口配置分组说明只读一次、刷新才重查',
   '不会每次查看都查询' in _src_html and 'id="cfgRefresh"' in _src_html)
ok('图片目录与公众号推送在工作台设置分组，不在隐藏容器里',
   _re.search(r'id="setPaneWs".{0,6000}?id="cfgOutDir"', _src_html, _re.S) is not None
   and _re.search(r'id="setPaneWs".{0,12000}?id="cfgWxGateway"', _src_html, _re.S) is not None
   and _re.search(r'id="cfgLegacyIface".{0,4000}?id="cfgOutDir"', _src_html, _re.S) is None)
ok('底部保存只提交全局项，不再回写接口配置',
   bool(_cfg_body)
   and all(k in _cfg_body for k in ('output_dir', 'wx_gateway', 'wx_token', 'wx_push_mode'))
   and not any(k in _cfg_body for k in
               ('base_url', 'api_key', 'app_name', 'model_image', 'supports_edits',
                'edits_style', 'image_response_format')))
ok('试连改测当前生效配置（空 body），不依赖隐藏表单',
   "body: '{}'" in _src_html and '正在测试当前接口' in _src_html)
ok('底部按钮语义改为「保存全局设置 / 测试当前接口」',
   '>保存全局设置</button>' in _src_html and '>测试当前接口</button>' in _src_html)
ok('出图行为三项搬进档案编辑/新增表单',
   all(s in _src_html for s in (
       "pSelect('支持参考图','supports_edits'",
       "pSelect('返回格式','image_response_format'",
       "pSelect('参考图方式','edits_style'",
       'data-pf="${name}"'))
   and 'function pSelect(' in _src_html and 'pForm(pEmptyForm(), true)' in _src_html)
_b = _re.search(r'function pBody\(\)\{(.*?)\n\}', _src_html, _re.S)
_pbody = _b.group(1) if _b else ''
ok('pBody 不再硬编码 true/auto/auto 覆盖用户设置',
   bool(_pbody) and 'supports_edits: se !==' in _pbody
   and 'supports_edits:true' not in _pbody
   and "edits_style: pVal('edits_style')" in _pbody
   and "image_response_format: pVal('image_response_format')" in _pbody)
ok('select 改动也标脏，未保存离开会拦截',
   'i.onchange = ()=>{ PROF.dirty = true; }' in _src_html)
ok('查看态补上「参考图方式」只读行', "row('参考图方式'" in _src_html)

# ---------- 编辑态紧凑 + 出图/文案模型下拉 ----------
ok('紧凑只作用在编辑/新增态，且清掉全局 label 的 10px 顶部空白',
   all(s in _src_html for s in (
       'function pDense(on)', 'pDense(dense)', '.prof-split.dense{min-height:0}',
       '.prof-split.dense .prof-f label{margin:0 0 2px',
       '.prof-f label{display:block;font-size:11px;color:var(--ink-3);margin:0 0 3px}',
       "PROF.mode === 'create' || PROF.mode === 'edit'")))
ok('两个模型字段由手填改为下拉，仍保留手动输入兜底',
   all(s in _src_html for s in ("pModelField('出图模型'", "pModelField('文案模型'",
       'select data-pm="${name}"', '手动输入…', "const PM_CUSTOM = '__custom__'"))
   and "pField('出图模型'" not in _src_html and "pField('文案模型'" not in _src_html)
ok('下拉候选走后端模型接口，切态作废旧请求',
   all(s in _src_html for s in ("fetch('/api/config/models'", 'PM_TOKEN++',
       'if (token !== PM_TOKEN) return;', 'id="pmReload"'))
   and all(s in _src_app for s in ('@app.post("/api/config/models")',
       'await test_connection(ov)', '_is_image_model', '先填接口地址再读取模型')))
_model_fn = _re.search(r'async def api_config_models\(body: dict\):(.*?)\n@app\.post', _src_app, _re.S)
_model_body = _model_fn.group(1) if _model_fn else ''
ok('模型候选接口只在后端补 Key，不回明文',
   bool(_model_body) and 'str(v.get("api_key")' in _model_body
   and '"api_key":' not in _model_body and 'api_key_masked' not in _model_body)
ok('pVal 同时读下拉与手动输入',
   'select[data-pm="${n}"]' in _src_html and 'input[data-pfi="${n}"]' in _src_html
   and "pVal('model_image')" in _src_html)
_r = client.post('/api/config/models', json={'base_url': ''})
_d = _r.json() if _r.status_code == 200 else {}
ok('没填地址时不去探当前在用的接口',
   _r.status_code == 200 and _d.get('source') == 'fallback'
   and '先填接口地址' in str(_d.get('message') or ''))
_rm = client.post('/api/config/models', json={})
_dm = _rm.json() if _rm.status_code == 200 else {}
ok('模型接口恒有 image_extra 字段', 'image_extra' in _dm, sorted(_dm.keys()))
ok('只列一个出图模型时补常用候选，前端分组标注来源',
   all(s in _src_app for s in ('"image_extra": image_extra', '"image_extra": []'))
   and all(s in _src_html for s in ('function pmGroups(', '接口提供 · 可直接用',
                                    '常用候选 · 接口未列出，需上游支持',
                                    '接口列出 ${PM_OPTS.image.length} 个出图模型')))
ok('重拉候选保留手动输入值与 custom 状态',
   'const wasCustom = s.value === PM_CUSTOM' in _src_html
   and 'inp.value = typed' in _src_html)

# ---------- 已存模型名不被写死默认值覆盖（2026-11-29）----------
# 现象：改成 gpt-image-2.6-flare 后升级，重启瞬间号池没起来、模型候选读取失败，
# 下拉只剩写死的三个候选 → 选中态落到 gpt-image-2 → 一保存用户的值就没了。
ok('前端已存模型进 main 且从 extra 排除，fallback 时也不从下拉消失',
   'if (cur && !main.includes(cur)) main.unshift(cur)' in _src_html
   and 'const extra2 = extra.filter(m => m !== cur)' in _src_html
   and 'data-pm-cur=' in _src_html)
ok('重拉候选以打开表单时的已存值为准，不回退写死默认',
   "const saved = f ? String(f.getAttribute('data-pm-cur') || '') : ''" in _src_html
   and "const cur = wasCustom ? typed : (saved || String(s.value || ''))" in _src_html
   and "kind === 'image' ? 'gpt-image-2'" not in _src_html)
ok('表单与新增态不预选写死的模型名',
   "pModelField('出图模型','model_image',d.model_image||'','image'" in _src_html
   and "model_image:'', model_text:''" in _src_html)
ok('保存时空模型值不发写死的 gpt-image-2',
   'if (mi) b.model_image = mi;' in _src_html
   and 'if (mt) b.model_text = mt;' in _src_html
   and "model_image:pVal('model_image')||'gpt-image-2'" not in _src_html)
ok('后端保存空模型值沿用原值，不写死覆盖',
   'if "model_image" in body and str(body["model_image"] or "").strip():' in _src_app
   and 'if k in b and str(b[k] or "").strip():' in _src_app)
ok('模型候选接口把已存模型名插进候选，接口不通也保得住',
   all(s in _model_body for s in ('saved_image', 'saved_text',
       'if saved_image and saved_image not in images:', 'images.insert(0, saved_image)',
       'if saved_text and saved_text not in texts:')))
ok('新增档案继承当前配置模型，不写死 gpt-image-2',
   'v["model_image"] = str(b.get("model_image") or cfg.get("model_image") or "").strip()' in _src_app)

# ---- 推荐话题：知乎 / 小红书讨论方向加工（1.1.36）----
ok('GET /api/topics/recommend 已注册',
   any(getattr(r, 'path', '') == '/api/topics/recommend' for r in app.app.routes))
_rt = client.get('/api/topics/recommend')
_rd = _rt.json() if _rt.status_code == 200 else {}
_ritems = _rd.get('items') or []
ok('推荐话题接口返回成批可用选题',
   _rt.status_code == 200 and len(_ritems) >= 24
   and all(x.get('text') and x.get('why') for x in _ritems),
   '共 %d 条，来源 %s' % (len(_ritems), _rd.get('source')))
ok('推荐话题只来自每日热榜，徽标只可能是榜单平台名',
   _rd.get('source') == '每日热榜'
   and all(x.get('tag') in app._HOTV_PLATFORMS for x in _ritems)
   and not any(k in str(x.get('tag') or '') for x in _ritems
               for k in ('常青', '知乎热榜', 'AIHOT', '兜底')))
_hv = app._hotv_read() or {}
_hv_rows = (_hv.get('byDate') or {}).get(
    sorted(_hv.get('byDate') or {})[-1] if _hv.get('byDate') else '') or []
_hv_titles = set()
for _r in _hv_rows:
    _t = ' '.join(str(_r.get('title') or '').split())
    _t = app._TOPIC_FILLER.sub('', _t).strip().rstrip('，,、：:？? ')
    _hv_titles.add(_t[:80])
ok('推荐池每一条都能在热榜详情里找到（不掺外部来源）',
   bool(_hv_rows) and all(x['text'] in _hv_titles for x in _ritems),
   '热榜 %d 条 / 推荐 %d 条' % (len(_hv_rows), len(_ritems)))
ok('话题池不含毒鸡汤空词',
   not any(app._TOPIC_BAD.search(x['text']) for x in _ritems))
ok('话题池不出现「你怎么看」式空问句',
   not any('你怎么看' in x['text'] for x in _ritems))
ok('热榜原题的空问句在加工前被剥掉（单元级，不依赖实时数据）',
   '你怎么看' not in app._topic_clean('外媒曝某队收紧纹身限制，国脚需戴护臂，对此你怎么看，限制是否合理？')
   and '限制是否合理' in app._topic_clean('外媒曝某队收紧纹身限制，国脚需戴护臂，对此你怎么看，限制是否合理？'))
ok('鸡汤句被闸门拒绝', not app._topic_ok('只要努力坚持，人生一定会变好'))
ok('具体可验证的选题被接受',
   app._topic_ok('把 200 页 PDF 先标页码再问 AI，答案能翻回原文核对吗'))
ok('同一热点稳定落在同一个讨论角度',
   app._topic_angle('AI 工具进入团队周报之后怎么核数字')
   == app._topic_angle('AI 工具进入团队周报之后怎么核数字'))
_g = app._topics_from_titles(
    ['AI 工具进入团队周报之后怎么核数字',
     'AI 工具进入团队周报之后怎么核数字',
     '震惊！一定要看完的 3 个秘密'], '知乎热榜')
ok('热榜加工去重并跳过情绪标题',
   len(_g) == 1 and _g[0]['tag'] == '知乎热榜' and bool(_g[0]['why']), len(_g))
ok('热榜返回壳兼容 items / data / 数组',
   app._hot_titles_from_json({'items': [{'title': '甲'}]}) == ['甲']
   and app._hot_titles_from_json({'data': [{'title': '乙'}]}) == ['乙']
   and app._hot_titles_from_json(['丙']) == ['丙'])
_mix = app._rec_interleave([
    [{'text': 'a1'}, {'text': 'a2'}], [{'text': 'b1'}],
    [{'text': 'c1'}, {'text': 'c2'}]])
ok('三层话题交错，前三条来自不同层',
   [x['text'] for x in _mix[:3]] == ['a1', 'b1', 'c1'])
ok('兜底题库够翻十批以上', len(app._evergreen_topics()) >= 24,
   len(app._evergreen_topics()))
ok('兜底题不带任何来源标签（用户 2026-11-26 明确：不要出现常青题这种东西）',
   all('tag' not in x for x in app._evergreen_topics())
   and app._evergreen_topics()[0].get('kind') in ('知乎向', '小红书向'))
ok('缺源平台仍能按调性挑兜底题（小红书优先小红书向）',
   len(app._hb_curated('xhs', '小红书')) > 0
   and all('小红书' not in str(x.get('title') or '') + str(x.get('tag') or '')
           for x in app._hb_curated('xhs', '小红书')))
ok('推荐话题卡片插在热点榜与选题框之间',
   all(x in _src_html for x in ('id="recTopics"', 'id="recList"', 'id="recNext"'))
   and 0 < _src_html.find('id="aihotList"') < _src_html.find('id="recTopics"')
        < _src_html.find('label for="topic"'))
ok('每批固定三条、翻批只走本地洗牌',
   'const PAGE = 3' in _src_html and 'function shuffle(' in _src_html
   and 'if(pool.length) render(); else load(1)' in _src_html)
ok('点选推荐话题填进选题框、断开旧热点综述并顺手取证',
   all(x in _src_html for x in ('function pick(it)', 'applyHotTopic({title: String(it.text',
                                'state.hotStory = null', "bindDraft(null, '')",
                                'saveSession()')))
ok('来源标记已移除，卡片不再显示实时/常青来源标注',
   'id="recSource"' not in _src_html
   and 'function sourceLabel' not in _src_html
   and 'id="recPage"' not in _src_html)

# ---- 多平台热点榜弹窗（1.1.37）----
ok('GET /api/topics/platforms 已注册',
   any(getattr(r, 'path', '') == '/api/topics/platforms' for r in app.app.routes))
_cp = client.get('/api/topics/platforms')
_cd = _cp.json() if _cp.status_code == 200 else {}
_cps = _cd.get('platforms') or []
ok('覆盖七个平台且每个页签都不空',
   _cp.status_code == 200 and len(_cps) == len(app._HB_PLATFORMS)
   and all(p.get('key') and p.get('name')
           and p.get('status') in ('live', 'curated')
           and p.get('items') and p.get('count') == len(p['items']) for p in _cps),
   '%d 个平台' % len(_cps))
ok('热点条目保留原标题并带可填进选题框的文本',
   all(x.get('title') and x.get('text') and x.get('why')
       for p in _cps for x in p['items']))
ok('加工题不编造热度和链接',
   all(not x.get('hot') and not x.get('url')
       for p in _cps for x in p['items'] if x['status'] == 'curated'))
ok('热榜返回壳兼容 NewsNow / 60s / 纯数组',
   app._hot_board_rows({'items': [{'title': '甲', 'url': 'u'}]})[0]['title'] == '甲'
   and app._hot_board_rows({'data': [{'title': '乙', 'hot_value': 11126038, 'link': 'l'}]})[0]['hot'] == '1112.6 万'
   and app._hot_board_rows(['丙'])[0]['title'] == '丙')
ok('热度值换算成万 / 亿',
   app._hb_hot(11126038) == '1112.6 万' and app._hb_hot('') == ''
   and app._hb_hot('12 万') == '12 万')
ok('缺源平台的加工题同样过干货闸门',
   all(app._topic_ok(x['text'])
       for k in ('xhs', 'kuaishou') for x in app._hb_curated(k, ''))
   and all(not app._TOPIC_BAD.search(x['text'])
           for k in ('xhs', 'kuaishou') for x in app._hb_curated(k, '')))
ok('弹窗角度通用，不把球赛油价套进 AI 办公话术',
   all(x not in ''.join(a[0] for a in app._HB_ANGLES)
       for x in ('团队', 'SOP', '重复劳动', '周报'))
   and '油价下调' in app._hb_angle('油价下调 加满一箱油少花约26元')[0]
   and app._topic_ok(app._hb_angle('油价下调 加满一箱油少花约26元')[0]))
ok('情绪化热榜标题只展示原题不加工',
   app._hb_angle('震惊！一定要看完的 3 个秘密') is None)
ok('可接自定义热榜源',
   'TOPIC_HOT_API_' in _src_app and 'custom' in _src_app)
ok('底部入口能打开每日热榜弹窗',
   all(x in _src_html for x in ('id="recOpen"', 'recOpen.onclick = window.hbOpenHot', '每日热榜 ↗')))
ok('弹窗含八平台卡片、页签、日期、同步时间和完整榜单表格',
   all(x in _src_html for x in ('id="hotBoardDlg"', 'id="hbTabs"', 'id="hbNote"',
                                'id="hbList"', 'id="hbDay"', 'id="hbSynced"',
                                'id="hbRows"', 'hb-grid', '.hb-dot.off',
                                'hb-table', '抓一次热榜')))
ok('切页签本地渲染，打开和手动抓取才打接口',
   all(x in _src_html for x in ("fetch(force ? '/api/trends/hot/refresh' : '/api/trends/hot'",
                                'hbLoad(0)', 'hbLoad(1)', 'hbDayEl.onchange')))
ok('热榜详情行的「用作选题」也走同一套取证',
   'applyHotTopic({title: String(r.title)' in _src_html
   and 'if(hbDlg && hbDlg.open) hbDlg.close()' in _src_html)
ok('热榜桥接接口已注册（读取 / 手动抓取）',
   any(getattr(r, 'path', '') == '/api/trends/hot' for r in app.app.routes)
   and any(getattr(r, 'path', '') == '/api/trends/hot/refresh'
           and 'POST' in getattr(r, 'methods', set()) for r in app.app.routes))
ok('热榜数据层自带且写到本插件目录，不依赖成稿台插件',
   app._HOTV_JS.exists()
   and 'dsh-wechat-studio' not in str(app._HOTV_JS)
   and app._HOTV_ROOT.name == 'image-workbench'
   and app._HOTV_FILE.name == 'hot.json'
   and all((app._HOTV_JS.parent / f).exists()
           for f in ('trends.js', 'fs-json.js', 'wechat-article.js')))
_pkg_json = json.loads((pathlib.Path(app.__file__).resolve().parent.parent / 'package.json').read_text(encoding='utf-8'))
ok('发布白名单包含自带热榜脚本', 'server/trends' in (_pkg_json.get('files') or []))
ok('抓热榜找 node 优先用宿主注入，再退 PATH/WorkBuddy 目录，不依赖用户配 PATH',
   hasattr(app, '_find_node')
   and 'DSH_IMAGE_NODE' in _src_app and '.workbuddy' in _src_app and 'binaries' in _src_app
   and 'node = _find_node()' in _src_app
   and 'shutil.which("node")' not in _src_app[_src_app.index('async def _hotv_refresh'):]
   and 'ELECTRON_RUN_AS_NODE' in _src_app,
   '新电脑 node 常不在 PATH，注入宿主 execPath 后 Electron 也能当 node 跑脚本')
_host_src = (pathlib.Path(app.__file__).resolve().parent.parent / 'host.js').read_text(encoding='utf-8')
ok('host.js 把宿主 node 运行时注入后端，热榜不靠系统 PATH',
   'DSH_IMAGE_NODE: process.execPath' in _host_src,
   'DSH 自带 JS 运行时，注入后新电脑无需装 node 也能抓热榜')
ok('运行时脚本缺失时后端从插件包自愈拷回，不再只认一个固定路径',
   hasattr(app, '_hotv_js')
   and callable(app._hotv_js)
   and app._hotv_js() == app._HOTV_JS
   and 'def _hotv_js()' in _src_app
   and '_pkg_dirs()' in _src_app[_src_app.index('def _hotv_js()'):_src_app.index('async def _hotv_refresh')]
   and 'js = await _hotv_ensure_js()' in _src_app
   and _src_app.count('_HOTV_JS.as_posix()') == 0,
   '新电脑从旧版升上来，运行时副本可能没有 trends/；后端要能从包本体补回')
ok('包目录也找不到时（运行时=包目录会被去重排除的宿主），最后从 CDN 补回热榜脚本',
   'async def _hotv_ensure_js()' in _src_app
   and 'js = _hotv_js()' in _src_app[_src_app.index('async def _hotv_ensure_js()'):]
   and '_fetch_one_file(c, ver, "server/trends/" + name, sem)' in _src_app
   and 'b"export" in b' in _src_app
   and 'ver == "unknown"' in _src_app[_src_app.index('async def _hotv_ensure_js()'):_src_app.index('async def _hotv_refresh')],
   '有的宿主运行时=包目录，安装器又没拷 trends 子目录，本机一份副本都没有；不联网兜底热榜就永远起不来')

# 主体包瘦身：uv.exe 30 MB（压缩后 14 MB）不是主体的一部分，按需下载/复用即可。
_pkg_files_now = _pkg_json.get('files') or []
ok('发布包排除 30 MB 的 uv.exe，主体保持轻量',
   '!vendor/chatgpt2api/runtime/uv.exe' in _pkg_files_now
   and not any('uv.exe' in str(p) and not str(p).startswith('!') for p in _pkg_files_now),
   '主体包只放代码；运行时能力由系统 Python/pip 或按需下载提供')
ok('host.js 有 uv 按需下载动作与 SHA256 校验，不依赖别的插件',
   'install-runtime' in _host_src and 'createHash' in _host_src
   and 'sha256' in _host_src and 'downloadUv' in _host_src
   and "join(RUNTIME_DIR, 'runtime', exe)" in _host_src
   and 'needDownload' in _host_src)
ok('没有 uv 时走系统 Python + pip，工作台不靠号池插件启动',
   'initVenvWithPip' in _host_src and "'-m', 'venv'" in _host_src
   and "'pip', 'install'" in _host_src)
_src_pool_service = (pathlib.Path(app.__file__).resolve().parent / 'pool_service.py').read_text(encoding='utf-8')
ok('内置号池只是可选复用别处的 uv，缺了不影响主体启动',
   'def _shared_uv_candidates' in _src_pool_service
   and '_shared_uv_candidates()' in _src_pool_service
   and '"image-workbench" / "runtime"' in _src_pool_service)
_client_src = (pathlib.Path(app.__file__).resolve().parent.parent / 'client.js').read_text(encoding='utf-8')
ok('前端在缺运行时时给下载卡片，不渲染成故障红框',
   'iw-runtime' in _client_src and 'install-runtime' in _client_src
   and 'needRuntime' in _client_src)
ok('host.js 在版本守卫跳过同步与常规同步两处都补齐热榜脚本',
   'function ensureTrends(bundled, dst)' in _host_src
   and _host_src.count('ensureTrends(bundled, dst)') >= 2
   and '跳过反向同步' in _host_src
   and "'trends.js', 'fs-json.js', 'wechat-article.js'" in _host_src,
   '1.1.121 的版本守卫会整棵跳过同步，旧副本缺 trends/ 时就补不到了')
ok('升级写盘后回读校验，内容不符就报错不重启',
   'def _write_code_files' in _src_app
   and 'sha_norm(got, rel) != sha_norm(raw, rel)' in _src_app
   and 'bad = []' in _src_app
   and '未重启，请重试' in _src_app,
   '写一半还报成功，前端拿成功去重启，用户看到的是「重启完还是旧版」')
ok('插件包的 package.json 不写新版本，避免守卫误判一致后用旧代码盖新副本',
   "if rel != \"package.json\"]" in _src_app
   and 'package.json 保留旧版用于同步守卫' in _src_app
   and 'for pkg in _pkg_dirs():' in _src_app,
   'host.js 靠「副本版本 > 包版本」跳过反向同步；包版本一旦被写成新的，'
   '旧包代码就会盖回新副本，得反复升级好几次')
ok('/health 带进程启动标识，重启等待确认进程真的换过',
   'BOOT_ID = ' in _src_app
   and '"boot": BOOT_ID' in _src_app
   and 'waitBack(b.to, oldBoot, 90000)' in _src_html
   and 'd.boot !== oldBoot' in _src_html,
   'package.json 写盘后版本号已是新的、旧进程还没退，只看版本号会提前刷新看到旧代码')
ok('下载阶段有明确进度文案，不让用户以为卡住或提前重启',
   '正在下载安装包（约 4MB）' in _src_html
   and 'setInterval(function(){' in _src_html
   and '已等 ' in _src_html,
   '包实际约 4MB（vendor 不进包），旧文案写 16MB 让用户以为没下完就重启了')
ok('镜像返回残缺包时自动换源，缺关键文件不写盘不重启',
   '_UPGRADE_REQUIRED = (' in _src_app
   and 'missing = [k for k in _UPGRADE_REQUIRED if k not in files]' in _src_app
   and '安装包不完整' in _src_app
   and 'all(k in names for k in _UPGRADE_REQUIRED)' in _src_app
   and '换下一个源' in _src_app,
   'npmmirror 曾返回 200 但只含 25/37 文件的残缺包（缺 host.js/client.js），'
   '写一半就重启→旧宿主盖回代码→反复升级；现在下载阶段就验完整并换源')
ok('热榜视图保留同步时间、八个平台、按日快照和来源状态',
   all(k in app._hotv_view({'v': 2, 'updatedAt': '2026-11-26 10:00',
                            'byDate': {'2026-11-26': []}, 'sources': []})
       for k in ('fetchedAt', 'today', 'dates', 'platforms', 'byDate', 'sources'))
   and len(app._hotv_view({})['platforms']) == 8)
ok('热榜视图带快照年龄，供前端判断是否偏旧',
   all(k in app._hotv_view({'updatedAt': '2026-11-26 10:00',
                            'byDate': {'2026-11-26': [{'platform': p} for p in app._HOTV_PLATFORMS]}})
       for k in ('fetchedAt', 'ageSeconds', 'old'))
   and app._hotv_view({})['old'] is True
   and not hasattr(app, '_hotv_need_refresh'))

_hotv_calls = {'n': 0}
_orig_hotv_refresh = app._hotv_refresh
async def _fake_hotv_refresh(force):
    _hotv_calls['n'] += 1
    return app._hotv_view({'updatedAt': datetime.now().strftime('%Y-%m-%d %H:%M'),
                           'byDate': {datetime.now().strftime('%Y-%m-%d'):
                                      [{'platform': p} for p in app._HOTV_PLATFORMS]}})
app._hotv_refresh = _fake_hotv_refresh
try:
    _snap0 = app._hotv_read()
    _usable = bool(_snap0) and not app._hotv_empty(app._hotv_view(_snap0))
    _hv = asyncio.run(app._hotv_get(False))
finally:
    app._hotv_refresh = _orig_hotv_refresh
ok('打开弹窗只读本地快照不联网；仅本地完全没快照时兜底抓一次',
   (_hotv_calls['n'] == 0 and _hv.get('cached') is True) if _usable
   else (_hotv_calls['n'] == 1),
   'usable=%s calls=%s cached=%s' % (_usable, _hotv_calls['n'], _hv.get('cached')))
ok('热榜快照按文件 mtime 缓存，不重复读盘解析',
   _usable and app._HOTV_CACHE['key'] is not None and app._HOTV_CACHE['data'] is not None)
ok('前端复用已读榜单，再次打开弹窗不再请求接口',
   'if(hbData){ hbRender(); return; }' in _src_html
   and '正在读取本地快照…' in _src_html
   and '要最新榜单点「抓一次热榜」' in _src_html)

# ---- 图文首图下的「内容要点」----
print('=== 图文首图内容要点 ===')
_lead_raw = '["· 英伟达内网投票 97% 员工支持恢复黄仁勋职务","· 《硅谷》报道内部评论超 1600 条","· 两种表达指向同一问题"]'
ok('要点 JSON 解析并统一加「· 」前缀',
   app._wx_parse_points(_lead_raw) == [
       '· 英伟达内网投票 97% 员工支持恢复黄仁勋职务',
       '· 《硅谷》报道内部评论超 1600 条',
       '· 两种表达指向同一问题'], str(app._wx_parse_points(_lead_raw)))
ok('AI 返回带代码块也能解析',
   len(app._wx_parse_points('```json\n' + _lead_raw + '\n```')) == 3)
_lead_screens = [{"title": "97%员工支持！",
                  "caption": "一场来自英伟达内部的员工声援，正在引发关注。据内网科技报道，员工发起的内网投票中，超过97%的投票者希望恢复英伟达解信首席执行官。"}]
ok('AI 不可用兜底从正文第一句提炼要点',
   app._wx_lead_fallback(_lead_screens)[0].startswith('· 一场来自英伟达'),
   str(app._wx_lead_fallback(_lead_screens)))
ok('要点区块带「内容要点」标题且不含图片',
   '内容要点' in app._wx_lead_block(['· 要点一']) and '<img' not in app._wx_lead_block(['· 要点一']))
ok('首图区块能把要点插在图片之后',
   app._wx_news_section('标题', '正文', 'http://x/y.jpg',
                        tail_html=app._wx_lead_block(['· 要点一'])).count('内容要点') == 1)
ok('普通屏不带要点区块',
   app._wx_news_section('标题', '正文', 'http://x/y.jpg').count('内容要点') == 0)

# ---- 带明确时间的重点信息必须放第一句，作为整篇中心思想 ----
print('=== 要点时间置顶 ===')
_pts_mid = ['· 采用稀疏混合专家架构',
            '· Qwen 团队 11 月 16 日正式发布 Qwen4-Max',
            '· 输入价格每百万词元 1.5 美元']
ok('要点里的时间句被提到第一句',
   app._wx_timed_first(_pts_mid, [])[0].startswith('· Qwen 团队 11 月 16 日'),
   str(app._wx_timed_first(_pts_mid, [])))
ok('「正式发布」压过「截止报名」这类次要日期',
   '发布' in app._wx_timed_first(['· 活动报名 11 月 20 日截止',
                                  '· 11 月 16 日正式发布上线'], [])[0])
ok('要点无时间时从正文补抽带日期的事实',
   '11 月 16 日' in app._wx_timed_first(
       ['· 参数达到 2.4 万亿'],
       [{'caption': '先铺垫一句。Qwen 团队 11 月 16 日正式发布 Qwen4-Max。'}])[0])
ok('全篇无日期时不虚构时间',
   app._wx_timed_first(['· 参数很大'], [{'caption': '这段没有日期。'}]) == ['· 参数很大'])
ok('「今天」这类相对时间也能置顶',
   app._wx_timed_first(['· 参数很大', '· 今天正式开放申请'], [])[0].startswith('· 今天'))
_app_src = pathlib.Path(app.__file__).read_text(encoding='utf-8')
ok('公众号摘要优先用要点第一条（中心思想）',
   'lead_points[0] if lead_points' in _app_src)

# ---- 热点原文第一句本身就是时间和事件，直接拿它当中心思想 ----
print('=== 热点原文第一句 ===')
_story_prompt = ('事件：阿里发布 Qwen4-Max，预览版先行接入多产品\n'
                 '综述：Qwen 团队 11 月 16 日正式发布旗舰模型 Qwen4-Max，'
                 '这是基于新的 Qwen4 架构，采用 2.4 万亿参数稀疏 MoE。\n')
_story_lead = app._wx_story_lead(_story_prompt)
ok('热点综述第一句抽成中心思想',
   _story_lead.startswith('Qwen 团队 11 月 16 日正式发布'), repr(_story_lead))
ok('抽出的中心思想不超过 44 字', 0 < len(_story_lead) <= 44, len(_story_lead))
ok('综述里只有促销日期时不硬凑',
   app._wx_story_lead('综述：开放第三方模型，11 月 11 日起限时优惠。') == '')
ok('没有综述块（手动选题）时返回空',
   app._wx_story_lead('主题：画一张公众号封面') == '')
_p3 = app._wx_timed_first(['· 采用 2.4 万亿参数稀疏 MoE',
                           '· Qwen 团队 11 月 16 日正式发布 Qwen4-Max',
                           '· 输入价格 1.5 美元'], [], _story_lead)
ok('热点原文第一句排在要点第一位', _p3[0] == '· ' + _story_lead, repr(_p3[0]))
ok('与提炼出的重复句只留一条', len(_p3) == 3, _p3)
ok('去掉「· 」和空格后仍能认出重复句',
   app._wx_pts_key('Qwen 团队 11 月 16 日正式发布 Qwen4-Max')
   == app._wx_pts_key('Qwen团队11月16日正式发布Qwen4-Max'))
ok('推送时从历史提示词里取热点第一句',
   "_wx_story_lead(rec.get('prompt')" in _app_src.replace('"', "'"))

# ---- 草稿标题按微信 64 字上限，不再按 32 字硬切 ----
print('=== 草稿标题 ===')
_t34 = 'OpenAI扩大科学家免费使用ChatGPT计划，发放5万个新名额！'
ok('34 字标题完整保留，不再被截断', app._wx_title(_t34) == _t34, app._wx_title(_t34))
_t71 = ('OpenAI宣布把面向科学家的免费ChatGPT计划再扩大一倍，新增五万个名额，'
        '覆盖全球四十多个国家的科研机构与高校实验室，申请通道已经开放。')
_r71 = app._wx_title(_t71)
ok('超长标题收到 64 字以内', 0 < len(_r71) <= 64, len(_r71))
ok('超长标题在标点处收尾，不切断词', _r71[-1] in '，。！？；：、,.!?;:', repr(_r71[-6:]))
ok('没有标点时硬切 64 字', len(app._wx_title('一二三四五六七八九十' * 8)) == 64)
_html = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
ok('前端推送标题也放宽到 64 字',
   'slice(0, 32)' not in _html and _html.count('slice(0, 64)') >= 2,
   _html.count('slice(0, 64)'))

# ---- 手动选题：正文首句带日期时，内容要点第一条也要带 ----
print('=== 正文首句 lead ===')
_doc = ('OpenAI 于 11 月 18 日发布 GPT-6.2 Astra 和 Sol，两款模型即日起面向符合条件的用户开放，'
        '开发者也能通过 API 调用。这次升级不只是性能提升。\n\n01｜旗舰更能打\n如果你要搭一个复杂网站。')
_dlead = app._wx_doc_lead(_doc)
ok('正文首句抽到「日期 + 发布」', '11 月 18 日' in _dlead and '发布' in _dlead, repr(_dlead))
ok('lead 不把后面大段参数带进来', len(_dlead) <= 44 and '旗舰更能打' not in _dlead, repr(_dlead))
ok('正文没日期就不编', app._wx_doc_lead('今天聊聊模型的发展。继续往下看。') == '')
ok('只有促销日期不当 lead',
   app._wx_doc_lead('11 月 11 日起限时优惠，欢迎选购。') == '',
   repr(app._wx_doc_lead('11 月 11 日起限时优惠，欢迎选购。')))
ok('markdown 标题不干扰抽取',
   '11 月 18 日' in app._wx_doc_lead('# 新模型\n\nOpenAI 于 11 月 18 日发布 Astra，能力升级。'))
_dpts = app._wx_timed_first(
    ['· OpenAI 发布 Astra 与 Sol，两款模型面向复杂创作',
     '· Astra 价格比旧款低 20%'],
    [{'title': '01', 'caption': '如果你要搭一个复杂网站'}], _dlead)
ok('抽到的日期 lead 顶到要点第一条', '11 月 18 日' in _dpts[0], repr(_dpts))
_dup = app._wx_timed_first(
    ['· OpenAI 发布 GPT-6.2 Astra 和 Sol，两款模型面向复杂创作',
     '· Astra 价格低两成'], [], _dlead)
ok('lead 与无日期的同事件要点只留一条', len(_dup) == 2 and '面向复杂创作' not in ''.join(_dup), _dup)
_keep = app._wx_timed_first(
    ['· OpenAI 发布 GPT-5，另涨价', '· Astra 价格低两成'], [], _dlead)
ok('同公司不同产品的要点不被误删', len(_keep) == 3 and 'GPT-5' in ''.join(_keep), _keep)
ok('推送时正文首句是热点 lead 的兜底',
   "_wx_doc_lead(rec.get('doc_body')" in _app_src.replace('"', "'"))

# ---- 热点漫画：拆镜 + 逐格连续性约束 ----
print('=== 热点漫画 ===')
ok('出图请求带连续设定字段',
   'comic_bible' in app.GenRequest.model_fields and 'comic_link' in app.GenRequest.model_fields)
_cb = app.GenRequest(mode='image', topic='x', prompt='画面：小明看手机。',
                     comic_bible='角色：小明 短发蓝外套。', comic_link='上一格屏幕亮起')
_cb_prompt = app.build_image_prompt(_cb)
ok('固定设定拼在提示词最前', _cb_prompt.startswith('【这组连续漫画的固定设定'), _cb_prompt[:40])
ok('本格承接原样带上', '上一格屏幕亮起' in _cb_prompt)
ok('原来的提示词没丢', '画面：小明看手机。' in _cb_prompt)
ok('没有设定时提示词逐字不变',
   app.build_image_prompt(app.GenRequest(mode='image', topic='x', prompt='画面：只有一句。'))
   == '画面：只有一句。')
_sb_raw = json.dumps({
    'title': '测试热点漫画', 'background': '背景一句话',
    'chars': [{'name': '小明', 'anchor': '短发—戴眼镜——蓝外套“固定”'}],
    'scene_anchor': '傍晚室内暖光',
    'panels': [
        {'title': '开场', 'body': '小明站在门口看手机。', 'dialog': '来了', 'link': ''},
        {'title': '转折', 'body': '屏幕亮起。', 'dialog': '', 'link': '上一格还在等'},
        {'title': '结果', 'body': '众人围过来看。', 'dialog': '真的', 'link': '上一格屏幕亮了'},
    ]}, ensure_ascii=False)
_sb = app._comic_parse_storyboard(_sb_raw, 20)
ok('分镜脚本解析出角色与逐格内容',
   len(_sb['chars']) == 1 and len(_sb['panels']) == 3, str(len(_sb['panels'])))
ok('分镜里破折号与弯引号被清掉',
   '—' not in _sb['chars'][0]['anchor'] and '“' not in _sb['chars'][0]['anchor'],
   _sb['chars'][0]['anchor'])
_doc = app._comic_panels_to_doc(_sb['panels'])
ok('分镜正文是 01｜ 编号格式，可以直接拆分镜卡',
   _doc.startswith('01｜开场') and '气泡文字：来了' in _doc, _doc[:30])
_bible = app._comic_bible_text(_sb)
ok('视觉设定含角色锚点与单格约束',
   '小明' in _bible and '单格漫画' in _bible and '不要重新设计人物' in _bible)
try:
    app._comic_parse_storyboard(json.dumps({'panels': [{'body': '只有一格'}]}), 20)
except ValueError:
    ok('分镜少于 3 格直接拒绝', True)
else:
    ok('分镜少于 3 格直接拒绝', False)
_fb = app._comic_storyboard_fallback('第一句事实。第二句事实。第三句事实。', '测试', 20)
ok('AI 不可用时兜底不编角色和对白',
   _fb['chars'] == [] and all(not p['dialog'] for p in _fb['panels']), str(len(_fb['panels'])))
ok('分镜接口已注册', '/api/comic/storyboard' in _app_src)
ok('热点条目出现「做成漫画」按钮',
   '<button class="btn ghost mini ai-comic"' in _html)
ok('分镜预览弹窗与格数输入存在',
   'id="comicDlg"' in _html and 'id="comicN"' in _html)
ok('批量出图与单张重做都携带连续设定',
   _html.count('comic_bible: state.comicBible') >= 2
   and _html.count('comic_link: it.link') == 2,
   str(_html.count('comic_link: it.link')))
ok('点击做成漫画先弹等待态，不让界面看起来没反应',
   'showComicLoading();' in _html and '正在拆分镜' in _html
   and _html.index('showComicLoading();') < _html.index("fetch('/api/comic/storyboard'"))
ok('等待态禁用出图按钮，返回后再恢复',
   "use.disabled = true" in _html and "use.disabled = false" in _html
   and 'cb-spin' in _html)
ok('拆镜 AI 超时压到 20 秒内，不再干等近一分钟',
   'timeout=20' in _app_src and 'asyncio.wait_for(_ask(), timeout=22)' in _app_src)
ok('分镜接口返回 ok:true，避免 HTTP 200 被前端判失败',
   'data["ok"] = True' in _app_src and '!r.ok || !d.ok' in _html)
ok('漫画模式下拆成分镜按钮被拦，不重建清单不丢承接',
   'state.comicBible && state.items.length' in _html
   and '漫画分镜已拆好 ' in _html)
ok('一键清空连漫画角色锚点一起清',
   "state.comicBible = '';          // 角色锚点也要清，否则下一批手写内容会串到上一部漫画的人物" in _html)
# 2026-11-27：一键清空按分组拆分，只清当前页面内容，不跨分组
ok('一键清空按分组拆成三个函数，按当前页路由',
   'async function resetMulti(){' in _html
   and 'function resetSingle(){' in _html
   and 'function resetCopyOnly(){' in _html
   and "if (window.currentNav === 'copy') return resetCopyOnly();" in _html
   and "if (window.currentNav === 'single') return resetSingle();" in _html
   and 'async function resetAll' not in _html)
ok('单图清空不动多图内容，多图清空不动单图关键字',
   "['#topic', '#docTitle', '#docBody', '#novelBody', '#note'].forEach(id=>{ $(id).value = ''; });" in _html
   and "'#topic', '#docTitle', '#docBody', '#novelBody', '#note', '#qsKey'].forEach" not in _html
   and 'state.singleResults = []; state.singleIdx = 0;' in _html
   and '四张卡和参考图也清掉了' in _html)
# 2026-11-28：用户改需求——一键清空连四张卡和参考图一起清。三张卡是单图/内容侧共用 DOM，
# 两份 selByPage 都清，切页才不会又冒出来；推荐按钮状态、会话快照同步复位。
_reset_region = _html[_html.index('function patchSession'): _html.index('/* ---------- 参考图：点击')]
ok('一键清空连四张选型卡和参考图一起清（两份 selByPage 都清）',
   'function clearPicksAndRef(){' in _html
   and "['single', 'content'].forEach(page=>{" in _reset_region
   and "['style', 'layout', 'color'].forEach(k=>{ state.selByPage[page][k] = null; });" in _reset_region
   and 'state.ref = null;' in _reset_region
   and 'syncPicks();' in _reset_region and 'syncRef();' in _reset_region
   and _html.count('clearPicksAndRef();') >= 3)   # 三个 reset 都调用
ok('清空后会话快照抹掉选型和参考图，刷新不会回填',
   "sel_single: {style:'', layout:'', color:''}" in _reset_region
   and "sel_content: {style:'', layout:'', color:''}" in _reset_region
   and 'ref: null});' in _reset_region
   and "localStorage.removeItem('wb_session')" not in _html
   and 'Object.assign(s, patch);' in _html)
ok('文案页一键清空路由不变，草稿箱保留、提示同步改',
   'function resetCopyOnly(){' in _html
   and "if (window.currentNav === 'copy') return resetCopyOnly();" in _html
   and "patchSession({topic: '', title: '', body: '', novel: '', items: [], results: []," in _html
   and 'toast(\'文案页已清空，四张卡和参考图也清掉了，草稿箱保留\');' in _html)
ok('分镜写入后状态栏给出下一步指引',
   '不用再点「拆成分镜」，直接点右上「批量出图」' in _html)
ok('兜底分镜抽小标题，不再一律第N格',
   '_comic_fallback_title(sent, i + 1)' in _app_src
   and 'def _comic_fallback_title' in _app_src)
_fb2 = app._comic_storyboard_fallback(
    'Thinking Machines Lab 发布开源权重模型 Inking 2 Mini，回应部分用户认为参数过大。'
    '模型采用循环 Transformer 架构：24 层对每个 token 运行三次。', '测试', 20)
ok('兜底标题取自原句且有信息量',
   all('第%d格' % (i + 1) != p['title'] for i, p in enumerate(_fb2['panels'])),
   str([p['title'] for p in _fb2['panels']]))
ok('分镜写入与批量出图两处都回填中层小道具',
   _html.count('x.scene = d.items[k].scene') >= 1
   and _html.count('fillScenes();') >= 3,
   str(_html.count('fillScenes();')))
_long_title = 'Thinking Machines 开源 26.48 亿参数模型 Inking 2 Mini'
ok('兜底分镜标题不再截成 40 字',
   'topic[:40]' not in _app_src
   and app._comic_storyboard_fallback('这条热点正文足够长可以作为一格内容。',
                                       _long_title, 5)['title'] == _long_title,
   app._comic_storyboard_fallback('这条热点正文足够长可以作为一格内容。',
                                  _long_title, 5)['title'])
ok('AI 分镜标题上限放宽到 64 字',
   '_comic_clean(d.get("title"), 64)' in _app_src.replace("'", '"'))
ok('标题框换成自增高多行，长标题不再横向截断',
   '<textarea id="docTitle" rows="2"' in _html
   and '<input id="docTitle"' not in _html
   and 'field-sizing:content' in _html)

# ---- 小说推文叠字漫画 ----
_pool_src = pathlib.Path(pool.__file__).read_text(encoding='utf-8')
ok('出图请求支持叠字字段',
   'novel_overlay: bool = False' in _app_src and 'overlay_text: str' in _app_src
   and '"novel_overlay": bool(req.novel_overlay)' in _app_src)
ok('worker 出完图再叠字，且叠字失败不影响出图',
   'novel_overlay.apply(final, job["overlay_text"])' in _pool_src
   and 'overlay failed:' in _pool_src)
ok('叠字模式剥掉气泡文字并禁止模型画字',
   '气泡文字：' not in app._novel_no_text('画面描述 气泡文字：你好，世界')
   and '不要出现任何文字' in app._novel_no_text('画面描述'))
_fb3 = app._comic_storyboard_fallback('工作人员点头：“是的，我们会尽力满足。”她轻声说：好的。',
                                      '标题', 5)
ok('兜底分镜也带旁白，叠字不缺文案',
   all(p['caption'] for p in _fb3['panels']),
   str([p['caption'] for p in _fb3['panels']]))
ok('引号内对话会被标红解析',
   [r[0] for r in novel_overlay._colored_chars('他说：「初次见面，姐姐好。」后离开')
    if r[1]] == list('「初次见面，姐姐好。」'))
ok('前端提供叠字开关、旁白栏与 9:16 画幅',
   'id="comicNovel"' in _html and 'class="it-caption"' in _html
   and "$('#ratio').value = '9:16'" in _html)
ok('批量出图与单张出图都带叠字参数',
   _html.count('novel_overlay: true, overlay_text: it.caption.trim()') == 2,
   str(_html.count('novel_overlay: true, overlay_text: it.caption.trim()')))
ok('草稿快照保存旁白与叠字开关',
   'comic_novel: !!state.comicNovel' in _html
   and "...(it.caption ? {caption: it.caption} : {})" in _html)
# 2026-11-27 反馈：普通图文的分镜条目也挂出「旁白」框。根因是 state.comicNovel 默认 true，
# 加上拆分/草稿里给每条写了空串 caption，`typeof it.caption === 'string'` 恒真。
ok('旁白框只在漫画叠字模式或真有旁白文字时出现',
   'comicNovel:false};' in _html
   and "comicNovel || (typeof it.caption === 'string' && it.caption.trim())" in _html
   and "...(novel ? { caption: String(p.caption || p.dialog || '') } : {})" in _html
   and "state.comicNovel = _novCap && d.comic_novel !== false;" in _html)

# ---- 公众号推送网关持久化 ----
_secrets = pathlib.Path.home() / '.dsh' / 'image-workbench' / 'credentials.json'
ok('本机凭据备份存在且含网关地址',
   _secrets.exists() and 'wx.hyiplist.biz/api' in _secrets.read_text(encoding='utf-8'))
_saved_load = app.load_config
try:
    app.load_config = lambda: {'wx_gateway': '', 'wx_token': ''}
    _gw_back, _tk_back = app._wx_cfg()
finally:
    app.load_config = _saved_load
ok('网关配置被清空时仍能从备份取回',
   _gw_back == 'https://wx.hyiplist.biz/api' and bool(_tk_back),
   str((_gw_back, bool(_tk_back))))
ok('配置接口从 _wx_cfg 取网关值，不再只读可能被覆盖的字段',
   '\"wx_gateway\": _wx_cfg()[0]' in _app_src)
ok('保存配置时同步写本机凭据备份',
   '_persist_wx_secrets(cfg.get(\"wx_gateway\"), cfg.get(\"wx_token\"))' in _app_src)

# ---- 推送不再被号池 AI 润色拖死 ----
ok('推送要点/结尾润色各带硬超时，号池慢也不卡推送',
   _app_src.count('await asyncio.wait_for(_ask(), timeout=9)') == 2
   and 'timeout=8)' in _app_src)
ok('两处润色并发执行，不再串行叠加等待',
   'lead_points, footer_data = await asyncio.gather(' in _app_src)
ok('两处推送按钮都有 120s 硬超时兜底，不会永久停在推送中',
   _html.count('setTimeout(()=> ctrl.abort(), 120000)') == 2
   and _html.count('signal:ctrl.signal') == 2)

# 单图快出：参考图与前三张卡同排 + 关键字区（用户 2026-11-26）
ok('参考图卡与图型/风格/主题色四张同一行对齐（grid 4 列）',
   'grid-template-columns:repeat(4,minmax(0,1fr))' in _html
   and '#cardRef{max-width:none}' in _html)
ok('单图快出区存在：关键字框 + 优化提示词 / 直接出图按钮',
   all(x in _html for x in ('id="quickSingle"', 'id="qsKey"', 'id="qsPolish"', 'id="qsGen"')))
ok('单图快出不拆分镜：直接调 /api/generate 且带上 prompt，不写 state.items',
   'async function qsGenerate()' in _html
   and 'submitGenerate(p)' in _html
   and 'if (!_qsOptimized)' in _html)
ok('单图快出重拼时清空旧手改指令，以关键字为准',
   'body.instruction = \'\';' in _html and 'body.topic = keyword;' in _html)
# 2026-11-26 二次调整：优化结果原地覆盖输入框，不写下方出图指令；出图模式改名多图模式
ok('优化提示词原地覆盖关键字框，不占用下方出图指令',
   "$('#qsKey').value = prompt;" in _html
   and 'state.instrCustom = prompt; syncInstr();' not in _html
   and "$('#qsKey').addEventListener('input'" in _html)
ok('下方出图模式改名为「多图模式」，与单图快出成系列',
   'class="plabel mode-head"' in _html
   and '多图模式</span>' in _html
   and '<b>单图快出</b>' in _html)
_mh_css = _html.split('.mode-head{')[1].split('}')[0] if '.mode-head{' in _html else ''
ok('多图模式标题加粗、字号与单图快出一致，且带绿色图标',
   all(s in _mh_css for s in ('font-size:12.5px', 'font-weight:600', 'color:var(--ink)'))
   and '.mode-head svg{width:15px;height:15px;color:var(--accent-ink)}' in _html
   and 'class="plabel mode-head"><svg' in _html)
# 2026-11-29：工具条按钮改名「导入分镜」，弹窗说明收成一段、不再换行
ok('多图工具条按钮叫「导入分镜」，不再叫粘贴清单',
   'id="importItems" type="button">导入分镜</button>' in _html
   and '粘贴清单' not in _html)
ok('导入分镜说明改成「参照下面的格式」，提示词入口并到同一段',
   _html.count('整段贴进来即可，参照下面的格式。识别出几张就生成几张图。贴的是现成提示词？') == 2
   and '每条以' not in _html
   and '遇到下一个编号自动断开' not in _html)
ok('导入提示词说明紧跟前句不换行，改为「没有标题，直接点批量出图」',
   'markdown 代码围栏会自动剥掉。导入的提示词没有标题，直接点击「批量出图」即可。' in _html
   and '重新拼装' not in _html
   and '导入后标题和正文保持空白' not in _html)
# 2026-11-26 三次调整：单图快出与上方四张卡关联，选型变了重拼；不碰多图模式
ok('单图快出用选型指纹和原始关键字保证与上方四张卡关联',
   'function qsCardFingerprint()' in _html
   and 'function qsCurrentKeyword()' in _html
   and '_qsFingerprint !== nowFp' in _html
   and 'qsCompose(qsCurrentKeyword())' in _html)
ok('清空框才重置关键字态，非空手改保留不重拼',
   "if (!v){ _qsOptimized = false; _qsFingerprint = ''; }" in _html
   and 'if (!_qsOptimized) _qsRawKey = v;' in _html)
# 2026-11-26 四次调整：直接出图给工作动效，持续到出图完成
ok('直接出图有完整工作动效：按钮转圈 + 卡片扫光 + 状态脉冲',
   '@keyframes qsSpin' in _html and '@keyframes qsSweep' in _html and '@keyframes qsPulse' in _html
   and '.qs-btn.loading' in _html and '.quick-single.working' in _html
   and '.qs-status.working' in _html and 'function qsWorking(on)' in _html
   and 'qsBusy(true); qsWorking(true)' in _html)
ok('出图动效持续到图片生成完成，poll 四种终态都回调收尾',
   'async function poll(id, statusEl, mode, waitTxt, onFinish)' in _html
   and _html.count('if (onFinish) onFinish(') == 4
   and "'单图排队中…', (result, d)=>{" in _html
   and 'qsWorking(false); qsBusy(false); _qsJobId = null;' in _html)
ok('状态文字更新不冲掉工作动效类',
   "el.classList.contains('working') ? ' working' : ''" in _html)
# 2026-11-26 五次调整：内置示例，一键还原图型/风格/主题色和关键字
# 八次调整：示例换成纯图无字的真实记录，示例效果按钮整体去掉
ok('内置示例可一键还原图型/风格/主题色和关键字，且示例 prompt 是纯图无字版',
   'const QS_EXAMPLE = {' in _html
   and "layout:'IG-030', style:'FE-061', color:'C-27'" in _html
   and '93b2899443b2' in _html
   and '不要文字，不要水印' in _html
   and '小红书信息图' not in _html
   and 'function qsRestoreExample()' in _html
   and "$('#qsRestore').onclick = qsRestoreExample;" in _html)
ok('示例效果入口已去掉，只留还原示例按钮',
   'id="qsSample"' not in _html
   and 'qs-sample' not in _html
   and "$('#qsSample').onclick" not in _html
   and 'id="qsRestore"' in _html)
ok('还原示例记住原始关键字与选型指纹，换卡后仍能按新组合重拼',
   '_qsRawKey = QS_EXAMPLE.rawKey; _qsOptimized = true;' in _html
   and '_qsFingerprint = qsCardFingerprint();' in _html)
# 2026-11-27：示例提示词自己写着「不要文字」，还原后页签却被 qsAutoMode 顶到图文
_restore_body = _html.split('function qsRestoreExample(){')[1].split('function qsCardFingerprint')[0]
ok('还原示例按示例本身落到纯图，不再被图型自动顶成图文',
   "state.qsMode = 'pure-image';" in _restore_body
   and "state.qsModeAuto = false;" in _restore_body
   and 'qsPaintMode();' in _restore_body
   and _restore_body.index('syncPicks();') < _restore_body.index("state.qsMode = 'pure-image';")
   and _restore_body.index("state.qsMode = 'pure-image';") < _restore_body.index('_qsFingerprint ='))
# 2026-11-26 六次调整：单图快出成品登记进结果列表，修复右侧预览点不开
ok('单图出完登记进结果列表，右侧预览可点击',
   "if (onFinish) onFinish('done', d);" in _html
   and 'topic:text.slice(0, 60), seq:state.singleResults.length,' in _html
   and "qsStatus('出图完成，点右侧预览图可放大', 'ok')" in _html)
# 2026-11-27：单图已是独立分组，固定展开、不再有折叠开关；画幅/情绪/出图指令跟着页面走
ok('单图快出固定展开，画幅情绪与出图指令跟到单图页',
   'class="quick-single" id="quickSingle"' in _html
   and 'id="qsBody"' in _html and 'id="qsBody" hidden' not in _html
   and 'class="qs-fold" id="qsFold"' not in _html
   and 'qsSetOpen(true);' in _html
   and 'gen.id    = \'genShared\'' in _html
   and "single.insertBefore(gen, single.firstChild);" in _html
   and "if (multiTail) multi.insertBefore(gen, multiTail);" in _html
   and 'class="params" id="omodeRow"' in _html)
# 单图页顶部只留状态与号池，右侧预览不再借用多图文案
ok('单图页保留一键清空、隐藏批量按钮，预览与多图文案剥离',
   '.head-acts.single-mode #resetAll' not in _html
   and '.head-acts.single-mode #composeAll,' in _html
   and "headActs.classList.toggle('single-mode', name === 'single');" in _html
   and "if (window.currentNav === 'single'){" in _html
   and "$('#pTitle').textContent = '单图预览';" in _html
   and "bar.textContent = '单图 · 预览'" in _html
   and 'if (window.syncPreview) syncPreview();' in _html)
# 2026-11-28 20:23 反馈：点「优化提示词」后右侧预览又搬了整段提示词。
# qsFitKey() 内部会 syncPreview()：必须先置优化态，预览才会读 _qsRawKey 短句而不是框里的提示词。
_polish_fn = _html.split('async function qsPolish(){', 1)[-1].split('async function qsGenerate(){', 1)[0]
ok('优化提示词先标优化态再撑框，预览只留原始短句',
   'const kw = qsCurrentKeyword();' in _polish_fn
   and '_qsOptimized = true;' in _polish_fn
   and 'qsFitKey();' in _polish_fn
   and _polish_fn.index('_qsOptimized = true;') < _polish_fn.index('qsFitKey();'))
# 2026-11-27 反馈：单图和多图结果列表按模式隔离，预览/翻页/查看/下载/快照各自独立
ok('单图与多图结果列表隔离，预览按当前页取，切页不串图',
   'results:[], idx:0, singleResults:[], singleIdx:0' in _html
   and "function curResults(){ return (window.currentNav === 'single') ? state.singleResults : state.results; }" in _html
   and "function curIndex(){ return (window.currentNav === 'single') ? state.singleIdx : state.idx; }" in _html
   and "const rs = curResults();" in _html
   and "state.singleResults.push(rec);" in _html
   and "if (window.renderStrip) renderStrip();   // 预览按当前页取单图或多图那份结果，别串" in _html
   and "snap.singleResults = pack(state.singleResults);" in _html
   and "state.singleResults = unpack(d.singleResults);" in _html
   and "const rs = curResults();\n  const idsAll = rs.map(x=>x.id)" in _html)
ok('历史任务行标注单图/多图，两类各自独立成任务',
   "startsWith('q') ? '<span class=\"chipx kind-single\">单图</span>'" in _html
   and "startsWith('k') ? '<span class=\"chipx kind-multi\">多图</span>'" in _html
   and "task_id: 'q' + Date.now().toString(36)" in _html
   and "const taskId = 'k' + Date.now().toString(36)" in _html)
# 2026-11-28 反馈：单图历史任务的标题顶着多图的整组主题，单图多图必须绝对隔离
_hist_src = (ROOT / 'history.py').read_text(encoding='utf-8')
ok('单图出图显式清掉多图的 group / num_items，历史标题不取 group',
   "group: '', num_items: 1,\n      task_id: 'q' + Date.now().toString(36)" in _html
   and 'def _task_title(task_id: str, g: str, title: str, topic: str) -> str:' in _hist_src
   and 'if str(task_id or "").startswith("q"):' in _hist_src
   and '_task_title(tid, g, r.get("title"), r.get("topic"))' in _hist_src
   and '_task_title(task_id, first.get("group"), first.get("title"), first.get("topic"))' in _hist_src)
# 2026-12-04 反馈：提示词页出的图推公众号草稿只有图没有提示词。
# 根因是 history.record() 的落盘白名单漏了 source / prompt_zh，job 里写好了却被丢掉，
# 推送端读历史 source 为空退回老逻辑。这里锁死白名单，以后加字段不能只加 job 那头。
ok('历史落盘保留 source 与 prompt_zh，提示词推送不走丢',
   '"source": job.get("source") or ""' in _hist_src
   and '"prompt_zh": job.get("prompt_zh") or ""' in _hist_src)
# 2026-11-27 反馈：整张卡都能点开选择器；「更换」按钮去掉；X 放大且不占文字宽度
ok('四张选择卡整块可点，更换按钮已去掉，X 放大且浮在右上角',
   'id="chgLayout"' not in _html and 'id="chgStyle"' not in _html
   and 'id="chgColor"' not in _html and 'id="chgRef"' not in _html
   and 'class="pk-change"' not in _html
   and "if (e.target.closest('.pk-clear')) return;" in _html
   and "if (e.target.closest('.pk-btn')) return;" in _html
   and ".pk-acts{position:absolute;bottom:7px;right:7px" in _html
   and 'font-size:22px' in _html
   and "body.addEventListener('keydown'" in _html)
# 2026-11-26 八次调整：单图纯图/图文，多图纯图/图文/摄影
ok('单图默认纯图，多图三种模式齐全且彼此独立',
   'id="qsModeSeg"' in _html
   and 'data-qsmode="pure-image" class="on"' in _html
   and "state.qsMode = 'pure-image';" in _html
   and 'data-omode="pure-image"' in _html
   and 'data-omode="graphic-text" class="on"' in _html
   and 'data-omode="photo"' in _html)
ok('单图拼词用自己的模式，切换模式计入指纹自动重拼',
   'body.image_mode = state.qsMode;' in _html
   and 'b.image_mode = state.qsMode;' in _html
   and 'function qsSetMode(mode)' in _html
   and 'qsSetMode(b.dataset.qsmode);' in _html)
ok('多图切换直接取三模式值，历史与草稿还原兼容旧记录',
   "state.omode = b.dataset.omode || 'graphic-text';" in _html
   and _html.count("['pure-image','graphic-text','photo'].includes(") == 3)

print('=== 按内容推荐组合（图型 / 风格 / 主题色）===')
import recommend as rec
_cat = catalog.build()
_LAY_IDS = {x['id'] for x in _cat['layouts']}
_STY_IDS = {x['id'] for x in _cat['styles']}
_COL_IDS = {x['id'] for x in _cat['colors']}
HEAL = '有很多事你当时想不通，别着急，过段时间你可能就忘了。'
MONEY = '月薪八千怎么攒下第一个十万'
HUMOR = '周一开会被老板当众点名，我当场社死'


def _rec(text, seed, avoid=None):
    r = rec.recommend(text, seed=seed, avoid=avoid or {})
    return r, (r['layout']['id'], r['style']['id'], r['color']['id'])


_r0, _c0 = _rec(HEAL, 42)
ok('推荐的三个 id 都真实存在于库里',
   _c0[0] in _LAY_IDS and _c0[1] in _STY_IDS and _c0[2] in _COL_IDS, _c0)
ok('同一段内容 + 同一 seed 结果完全可复现', _rec(HEAL, 42)[1] == _c0)
ok('读得懂题材：治愈句命中治愈松弛，搞钱句命中理财搞钱',
   '治愈松弛' in [t['name'] for t in _r0['tags']]
   and '理财搞钱' in [t['name'] for t in _rec(MONEY, 3)[0]['tags']])
_heal = [_rec(HEAL, s)[0] for s in range(10)]
ok('治愈类内容只会配社媒卡，不会被推成信息图或分镜',
   all(x['layout']['group'] == '社媒卡' for x in _heal),
   {x['layout']['group'] for x in _heal})
ok('治愈类内容不会配写实摄影（和纯色留白卡冲突）',
   all(x['style']['group'] != '写实摄影与视觉大片' for x in _heal),
   {x['style']['group'] for x in _heal})
_money = [_rec(MONEY, s)[0] for s in range(10)]
ok('搞钱/教程类内容落到信息图，而不是情感卡',
   all(x['layout']['group'] == '信息图' for x in _money),
   {x['layout']['group'] for x in _money})
_humor = [_rec(HUMOR, s)[0] for s in range(10)]
ok('吐槽类内容配幽默画风（社论幽默组）',
   all(x['style']['group'] == '国际社论幽默' for x in _humor),
   {x['style']['group'] for x in _humor})
_cs = {_rec(HEAL, s)[1] for s in range(10)}
ok('换 seed 能换出不同组合，不是固定一套', len(_cs) >= 4, f'{len(_cs)}/10 种')
_a, _ = _rec(HEAL, 7)
_ca = (_a['layout']['id'], _a['style']['id'], _a['color']['id'])
_b, _cb = _rec(HEAL, 7, avoid={'layout': [_ca[0]], 'style': [_ca[1]], 'color': [_ca[2]]})
ok('「换一组」把上一组压下去，至少换掉一件', _ca != _cb, f'{_ca} → {_cb}')
_e, _ce = _rec('', 1)
ok('没内容也能给一组通用搭配并说明原因',
   _ce[0] in _LAY_IDS and _e['note'], _e['note'])
_photo = [rec.recommend(HEAL, seed=s, mode='photo') for s in range(6)]
ok('摄影模式只配写实那一路，并说明图型不参与',
   all(x['style']['group'] == '写实摄影与视觉大片' for x in _photo)
   and '摄影模式不套图型' in (_photo[0]['note'] or ''),
   {x['style']['group'] for x in _photo})
ok('纯图模式也说明图型不参与', '纯图模式不套图型' in rec.recommend(HEAL, seed=2, mode='pure-image')['note'])
ok('带使用场景的画风（监控/淘宝/随手拍/航拍）不会硬塞给无关内容',
   all(x['style']['id'] not in rec.ODD_STYLE_HINTS for x in _photo),
   {x['style']['id'] for x in _photo})
ok('内容真提到航拍时，航拍画风能回到候选里',
   any(rec.recommend('周末用无人机航拍了一段海岸线', seed=s, mode='photo')['style']['id'] == 'FI-034'
       for s in range(12)))
_rp = client.post('/api/recommend', json={'text': HEAL, 'seed': 9})
_rj = _rp.json() if _rp.status_code == 200 else {}
ok('推荐接口可用，返回三件套 / 题材 / 标签',
   _rp.status_code == 200 and (_rj.get('layout') or {}).get('id') in _LAY_IDS
   and isinstance(_rj.get('tags'), list))
# 2026-11-27 晚：「按内容推荐」按钮还原（配过一次变「换一组」），自动推荐保留
ok('按内容推荐按钮已还原，配过一次变「换一组」，自动推荐保留',
   'id="comboRecBtn"' in _html and 'id="comboAgain"' not in _html
   and 'id="comboTop"' not in _html and 'id="qsRec"' not in _html and 'id="randomCombo"' not in _html
   and "if ($('#comboRecBtn')) $('#comboRecBtn').onclick = ()=> comboRecommend('auto');" in _html
   and "btn.textContent = _comboLastByPage[pageKey] ? '换一组' : '按内容推荐';" in _html
   and 'function selUntouched(){' in _html
   and 'function snapshotSelInit(){' in _html
   and 'snapshotSelInit();       // 自动推荐以此为「用户没动过」的基线' in _html
   and 'function autoComboSoon(delay){' in _html
   and 'if (!quiet) autoComboSoon();' in _html
   and "'/api/recommend'" in _html and 'avoid_layout' in _html)
ok('推荐前先读原始关键字，不拿九行提示词去匹配题材',
   "(_qsOptimized && _qsRawKey) ? _qsRawKey : val('#qsKey')" in _html)
# 2026-11-27 晚（用户二次纠正）：单图 / 多图完全隔离，绝不跨页读——
# 单图页只读单图关键字，多图 / 文案页只读选题正文分镜；本页空就返回空让上层 toast 提示
ok('推荐读源完全隔离：单图页绝不读左侧正文分镜，多图页绝不读单图关键字',
   "if (src === 'single' || window.currentNav === 'single') return {text: s, from: 'single'};" in _html
   and "return {text: m, from: 'multi'};" in _html
   # 旧回退逻辑必须全部消失
   and "return {text: m, from: 'multi'}  : {text: s, from: 'single'}" not in _html
   and "if (s) return {text: s, from: 'single'};" not in _html
   and "if (m) return {text: m, from: 'multi'};" not in _html
   and 'markSrc' not in _html and '_srcLast' not in _html and '_comboSrc' not in _html
   and 'id="crSrc"' not in _html and 'class="cr-src"' not in _html
   and "e.target.closest('.cr-src')" not in _html
   and 'function comboSrcLabel(from)' in _html
   # 用户 2026-11-27：别写「左侧」「读：」，直接显示「正文与分镜（x 条）」
   and "'正文与分镜（' + n + ' 条）'" in _html
   and "return n ? '正文与分镜" in _html
   and "'<span class=\"cr-read\">' + esc(comboSrcLabel(picked.from))" in _html
   and '读：' not in _html and '左侧正文' not in _html)
ok('推荐后同步三张卡、记住这次风格，按钮变「换一组」',
   'state.sel.layout = L;' in _html and 'state.sel.color  = C;' in _html
   and "_comboLastByPage[pageKey] = {layout: L.id, style: S.id, color: C.id};" in _html
   and "btn.textContent = _comboLastByPage[pageKey] ? '换一组' : '按内容推荐';" in _html)
# 2026-11-28：单图「随机一套」——随机主题成套配三张卡，AI 按 catalog 真实图文信息写画面描述
ok('单图有「随机推荐」按钮，且只在单图页显示',
   'id="comboRandomBtn"' in _html and '>随机推荐</button>' in _html
   and "rnd.hidden = (name !== 'single')" in _html
   and "if (window.currentNav && window.currentNav !== 'single')" in _html,
   '多图页读的是选题和分镜，随机主题没有依据，不能在那边露出这个入口')
# 2026-11-28：多图专属「随机出图」——把旧版空手点批量出图的随机示例能力剥成显式按钮
ok('多图有「随机出图」按钮，只在多图页显示且排在按内容推荐前',
   'id="comboRandomMultiBtn"' in _html and '>随机出图</button>' in _html
   and "rndMulti.hidden = (name !== 'multi')" in _html
   and _html.index('comboRandomMultiBtn') < _html.index('id="comboRecBtn"')
   and 'function runRandomMulti()' in _html
   and "if (window.currentNav !== 'multi') return;" in _html
   and 'await runImage({forceDemo:true})' in _html
   and "if ($('#comboRandomMultiBtn')) $('#comboRandomMultiBtn').onclick = runRandomMulti;" in _html,
   '单图页绝不露随机出图；多图页按钮就在按内容推荐前面')
ok('普通批量出图不再偷偷随机编文案，空内容只提示',
   'if (!opts.forceDemo && isBlankStart())' in _html
   and '或点「随机出图」生成一套示例' in _html
   and 'const demoIdea = opts.forceDemo ? fillDemoSample() : null;' in _html
   and 'const demoIdea = isBlankStart() ? fillDemoSample() : null;' not in _html,
   '随机示例已剥离成显式入口，只有点随机出图才fillDemoSample')
ok('多图随机示例提示条切到非多图页就收起，不串到单图',
   "if (name !== 'multi' && window.hideDemoNote) window.hideDemoNote();" in _html
   and "function hideDemoNote()" in _html
   and 'id="demoNote"' in _html,
   'demoNote 挂在共用 DOM，切页必须显式隐藏，否则示例提示跑到单图页')
_rand_fn = _html[_html.index('async function comboRandom'):_html.index("if ($('#comboRandomBtn'))")]
ok('随机推荐点击有按钮动效，且不碰用户参考图',
   "btn.classList.add('busy')" in _rand_fn and "btn.classList.remove('busy')" in _rand_fn
   and 'btn.textContent = \'随机中…\'' in _rand_fn
   and 'cr-random.busy' in _html and '@keyframes crRandomPulse' in _html
   and '_randomSavedRef' not in _rand_fn
   and 'state.ref = null' not in _rand_fn and 'state.ref =' not in _rand_fn,
   '用户有参考图会自己提交，随机全程不碰草稿里那张参考图')
ok('随机推荐本地从卡片说明抽关键词，不调 AI、秒回（不再等 25 秒）',
   'api_random_combo' in _src_app and 'def api_random_combo' in _src_app
   and '/api/random-combo' in _html and 'recommend_mod.TAGS' in _src_app
   and 'pool_mod.chat_once' not in _src_app[_src_app.index('def api_random_combo'):_src_app.index('@app.post("/api/recommend")')]
   and 'def _bits(' in _src_app
   and 'feat_bits = _bits(composer.strip_ref_name(S.get("features", ""), S.get("ref", "")))' in _src_app
   and 'theme_words = list(theme["kw"][:3])' in _src_app
   and 'layout_title + "版式"' in _src_app and 'color_name + "为主色调"' in _src_app,
   '关键词全部从图型/风格/主题色卡片的真实说明文字抽取组合，不能调 AI 干等')
ok('随机推荐只填关键词不预先拼词，右下角 toast 闪一下提示（不搞弹窗）',
   'id="randDoneDlg"' not in _html and 'showRandDone' not in _html
   and '_qsOptimized = false;' in _rand_fn and '_qsFingerprint = \'\';' in _rand_fn
   and 'qsCompose(d.keyword)' not in _rand_fn
   and '已随机配好一套' in _rand_fn and '可直接出图' in _rand_fn
   and '优化提示词' in _rand_fn,
   '像还原示例一样秒出关键词，toast 提示可直接出图或先优化，按钮用现成的')
ok('随机推荐避开上一套主题和卡，连点换不同组合',
   'avoid_theme' in _src_app and 'avoid_layout' in _src_app
   and '_randomLast' in _html,
   '连点两次要换到不同的一套，不能原地打转')
# 2026-11-27：缩微摄影融合默认常开，只有用户自己关过才记住「关」
ok('缩微摄影融合默认常开，用户关过才记住',
   '<input type="checkbox" id="fusion" checked>' in _html
   and "sessionStorage.getItem('iw_fusion_off') === '1'" in _html
   and "sessionStorage.setItem('iw_fusion_off'" in _html
   and "iw_fusion_by_layout" not in _html.split('function syncFusionDefault')[1][:400])

# 2026-11-27：左侧分组导航，热榜 / 文案 / 单图 / 多图 / 历史 / 监控 / 号池 + 设置
ok('左侧分组导航齐全，历史 / 监控 / 号池做成主区页面',
   'id="rail"' in _html and 'id="railSetting"' in _html
   and all(('data-nav="' + k + '"') in _html for k in
           ('hot','copy','single','multi','history','monitor','pool'))
   and "const DLG = {hot:'hotBoardDlg', history:'historyDlg', monitor:'monitorDlg', pool:'configDlg'};" in _html
   and 'dialog.inline-dlg' in _html
   and "$('#openHistory').onclick = ()=> navTo('history');" in _html
   and "$('#openMonitor').onclick = ()=> navTo('monitor');" in _html
   and "$('#openConfig').onclick = ()=> navTo('pool');" in _html)
# 2026-11-27 晚（用户报障）：改单图的图型 / 风格 / 主题色，多图跟着一起变——
# 三张卡是同一份 DOM，但状态必须按页存两份，切页把 state.sel 指过去再重绘
ok('单图与多图选型隔离：sel / 手改指令 / 推荐历史都按页存',
   'selByPage:{single:{style:null, layout:null, color:null},' in _html
   and 'instrCustomByPage:{single:null, content:null}' in _html
   and "const selKey = name === 'single' ? 'single' : 'content';" in _html
   and 'state.sel = selBox;' in _html
   and 'syncPicks(true);   // 静默重绘：切页不算改内容' in _html
   and 'if (!silent) noteContentChanged();' in _html
   and 'sel_single: selIds(state.selByPage.single),' in _html
   and 'sel_content: selIds(state.selByPage.content),' in _html
   and 'const comboPageKey = () => (window.currentNav' in _html
   and '_comboLastByPage[pageKey] = {layout: L.id, style: S.id, color: C.id};' in _html)
# 2026-11-27：单图置顶；排版预览底部只留常驻下载行与一行提示，
# 提示词回显行 / 号池明细行 / 号池说明段全部移除，下载按钮无图时置灰
ok('单图导航放第一位，排版预览底部只留下载与提示',
   _html.index('data-nav="single"') < _html.index('data-nav="hot"')
   and _html.index('data-nav="single"') < _html.index('data-nav="copy"')
   and "main.classList.toggle('single-mode', name === 'single');" in _html
   and 'id="dlRow"' in _html and 'id="downloadBtn"' in _html and 'id="downloadAll"' in _html
   and '.dl-row{display:flex' in _html
   and '号池 = 10 个 ChatGPT 账号' not in _html
   and 'id="poolDetail"' not in _html
   and 'setPoolDetail' not in _html
   and "$('#viewerMeta').textContent = `第" not in _html)
# 四张卡只有一份 DOM：切页时把同一份节点挂到目标页，复制一份就会出现两套 ID、状态必然不同步
ok('配图工坊四张卡共用一份节点，切单图 / 多图时跟随移动',
   "shared.id = 'studioShared'" in _html and 'studio.remove();' in _html
   and "if (name === 'single'){\n      ws.insertBefore(shared, ws.firstChild);" in _html
   and "if (name === 'multi'){\n      wm.insertBefore(shared, wm.firstChild);" in _html
   and "if (!P[name]) name = 'copy';" in _html)
ok('排版预览只在单图 / 多图页常驻，文案页页头只留清空与号池',
   "const work = (name === 'single' || name === 'multi');" in _html
   and 'aside.hidden = !work;' in _html
   and "headActs.style.display = (work || name === 'copy' || name === 'prompt') ? '' : 'none';" in _html
   and "headActs.classList.toggle('copy-mode', name === 'copy');" in _html
   and '.head-acts.copy-mode > :not(#resetAll):not(.pool-chip){display:none}' in _html
   and "if(hbDlg.dataset.inline)" in _html)
# 2026-11-27：热榜整页只放 8 卡 + 榜单，AI 热点 / 推荐话题留在文案页；非工作页不留 440px 空列
ok('热榜分组直接铺满页面，不再重复 AI 热点与推荐话题',
   'main.solo{grid-template-columns:minmax(0,1fr)}' in _html
   and "main.classList.toggle('solo', !work);" in _html
   and 'window.hbOpenHot = function hbOpen(){' in _html
   and "if (name === 'hot' && window.hbOpenHot) window.hbOpenHot();" in _html
   and "if ($('recTopics')) hotPanel.appendChild" not in _html
   and "const b = $('recOpen'); if (b) b.click();" not in _html
   and 'if(recOpen) recOpen.onclick = window.hbOpenHot;' in _html
   and _html.count('id="hotBoardDlg"') == 1)
# 2026-11-27：排版预览卡片悬停（sticky 而非 fixed），只作用于多图 / 文案页；
# 单图页预览保持原生布局不悬停（用户 2026-11-27 晚纠正）；窄屏退回文档流
ok('排版预览卡片悬停仅限多图 / 文案页，单图页原生布局',
   'main:not(.single-mode) aside.panel.right{position:sticky;top:calc(var(--hot-top,69px) + 14px);align-self:start;'
   in _html
   and 'max-height:calc(100vh - var(--hot-top,69px) - 28px);overflow-y:auto;' in _html
   and 'main:not(.single-mode) aside.panel.right > .phone{flex:1 1 auto' in _html
   and 'main:not(.single-mode) aside.panel.right > *{flex:0 0 auto}' in _html
   and 'position:static;max-height:none;overflow:visible' in _html
   and 'fitHot();\n  window.addEventListener(\'resize\', fitHot);' in _html)
# 2026-11-27：单图页右栏与左栏底对齐——右栏 stretch + 手机预览封面区吃掉多余高度
ok('单图页左右两栏底部对齐（右栏拉伸，封面区弹性填充）',
   'main.single-mode aside.panel.right{align-self:stretch;display:flex;flex-direction:column}' in _html
   and 'main.single-mode aside.panel.right > .phone{flex:1 1 auto;min-height:0;display:flex;flex-direction:column}' in _html
   and 'main.single-mode aside.panel.right .phone .body > .cover-wrap{flex:1 1 auto;min-height:220px}' in _html
   and 'main.single-mode aside.panel.right .phone .cover{aspect-ratio:auto;height:100%}' in _html
   # 多图 / 文案页的 sticky 悬停不受影响
   and 'main:not(.single-mode) aside.panel.right{position:sticky' in _html)
# 2026-11-27 晚：监控 / 历史 / 号池页预览漏出——sticky 规则里的 display:flex 压过 UA 的 [hidden]，
# 必须显式兜底 hidden，否则 aside.hidden=true 也不收起来，被挤到页面下方
ok('非单图/多图分组彻底隐藏右侧预览（hidden 覆盖 display:flex）',
   'main:not(.single-mode) aside.panel.right[hidden],' in _html
   and 'main.single-mode aside.panel.right[hidden]{display:none!important}' in _html)
# 2026-11-27：出图中的分组图标加呼吸动效——单图挂 qsWorking，多图挂 setBatchRunning（两条批量路径共用）
ok('左栏分组图标有出图工作态动效',
   '.rail-item.busy{position:relative;color:var(--primary)}' in _html
   and '@keyframes railPulse' in _html and '@keyframes railGlow' in _html
   and "railBusy('single', on);" in _html
   and "function setBatchRunning(on){" in _html
   and "railBusy('multi', on);" in _html
   and _html.count('setBatchRunning(true)') == 2
   and _html.count('setBatchRunning(false)') == 2)
# 2026-11-27：分组页要压过弹窗的 1240px 宽度上限，并在大屏放大卡片 / 榜单字号
ok('热榜独立页宽度铺满主区，卡片与榜单字号放大',
   'dialog.inline-dlg.hb-dlg{width:100%;max-width:none;height:auto;max-height:none;margin:0}' in _html
   and 'dialog.inline-dlg.hb-dlg .inner{height:calc(100vh - 96px);min-height:560px;padding:16px 4px}' in _html
   and 'dialog.inline-dlg.hb-dlg .hb-pname{font-size:15px}' in _html
   and 'dialog.inline-dlg.hb-dlg .hb-pitem{font-size:13px;gap:8px;line-height:1.8}' in _html
   and 'dialog.inline-dlg.hb-dlg .hb-table{font-size:13px}' in _html
   and 'dialog.inline-dlg.hb-dlg .hb-pcard{padding:14px 16px;gap:6px;min-height:180px;border-radius:14px}' in _html)
# 2026-11-27：热榜分组页上下贴边，去掉卡片外框；高度按页头位置动态计算
ok('热榜分组页上下贴边，不再有卡片外框',
   'main.hot-full{padding:0}' in _html
   and 'main.hot-full #pageHot{height:calc(100vh - var(--hot-top,69px))}' in _html
   and 'main.hot-full dialog.inline-dlg.hb-dlg{height:100%;border-radius:0;background:transparent;box-shadow:none}' in _html
   and 'main.hot-full dialog.inline-dlg.hb-dlg .inner{height:100%;min-height:0;padding:3px 16px 0}' in _html
   and "main.classList.toggle('hot-full', name === 'hot');" in _html
   and "header.getBoundingClientRect().height" in _html)
# 2026-11-27：「抓一次热榜」放在工具栏右端，标题行只留关闭（分组页隐藏）
ok('抓一次热榜按钮移到工具栏右侧',
   'id="hbClose" type="button">关闭</button>\n    </div>\n    <div class="hb-toolbar">' in _html
   and '<input id="hbSearch" type="search" placeholder="搜索热榜话题…" aria-label="搜索热榜话题">\n      <button class="btn ghost mini" id="hbRefresh"' in _html
   and 'dialog.inline-dlg.hb-dlg .hb-toolbar input{min-width:240px;flex-basis:320px}' in _html
   and 'if(hbRefresh) hbRefresh.onclick = function(){ hbLoad(1); };' in _html)
# 2026-11-27：搜索框按第二张卡实测坐标对齐，按钮紧跟其后；窄屏退回普通排布
ok('热榜搜索框与第二张卡对齐，按钮紧跟其后',
   'function hbAlignToolbar()' in _html
   and "const c = cards[1] || cards[0];" in _html
   and "const left = Math.round(cr.left - br.left), w = Math.round(cr.width);" in _html
   and "'position:absolute;top:50%;transform:translateY(-50%);left:' + left + 'px;width:' + w + 'px" in _html
   and "(left + w + 12) + 'px'" in _html
   and 'window.addEventListener(\'resize\', hbAlignToolbar);' in _html
   and 'dialog.inline-dlg.hb-dlg .hb-toolbar{font-size:12.5px;gap:12px;position:relative}' in _html)
# 2026-11-27：热榜已独立成页，文案页不再显示 AI 热点 / 推荐话题两张重复卡
ok('历史 / 监控 / 号池三个分组整页铺满右侧',
   'main.full-page{padding:0}' in _html
   and 'main.full-page #pageHistory,main.full-page #pageMonitor,main.full-page #pagePool{' in _html
   and '#pageFeedback' not in _html
   and 'main.full-page #historyDlg,main.full-page #monitorDlg,main.full-page #configDlg{' in _html
   and "|| name === 'prompt');" in _html)
# 2026-11-29：提示词工坊独立分组，整页铺满；拼词走 /api/prompt/*
ok('提示词工坊是独立分组，整页布局',
   "data-nav=\"prompt\"" in _html
   and "'prompt','history','monitor','pool'" in _html
   and "main.full-page #pagePrompt{height:calc(100vh - var(--hot-top,69px))}" in _html
   and "if (name === 'prompt' && window.iwPromptInit) window.iwPromptInit();" in _html
   and "'/api/prompt/build'" in _html
   and 'id="tplPrompt"' in _html
   and '提示词工坊' in _html)
# 2026-11-29 二轮：系列下拉（后续加系列只加数据）+ 张数批量 + 结果区铺满
ok('提示词分组支持多系列、批量出稿',
   'id="pgSeries"' in _html and 'id="pgCount"' in _html
   and "fetch(n > 1 ? '/api/prompt/batch' : '/api/prompt/build'" in _html
   and 'function switchSeries(' in _html
   and 'align-items:stretch' in _html
   and '.pg-item{background:var(--s1);border:1px solid var(--line);border-radius:12px;' in _html
   and '.pg-res.single .pg-item{flex:1 1 auto}' in _html)
# 2026-11-29 三轮：口味下拉只能选一个，选多种时必须在出稿前就摊平「本次出哪几种」，
# 否则用户以为出的是同一口味的 N 张变体
ok('「张数」改讲「种类」，出稿前摊平本次口味且可点换起点',
   'id="pgPlan"' in _html
   and 'id="pgFlavorHint"' in _html
   and 'function planList(' in _html
   and 'function paintPlan(' in _html
   and 'function paintBuildBtn(' in _html
   and "o.textContent = n + ' 种'" in _html
   and "h.textContent = n > 1" in _html
   and 'pick(f);   /* pick 内部会重绘预告条，这里不再重复渲染 */' in _html
   and '.pg-plan-c.on{background:var(--accent-ink)' in _html)
# 2026-11-29 八轮：工坊不再导入多图，点「生成图片」直接提交出图，结果落在自己的预览里
ok('工坊直接出图：提交 /api/generate、自己轮询、不写多图 state',
   "mode: 'image', topic: topic, prompt: it.prompt || ''" in _html
   and "await fetch('/api/jobs/' + ids[i]" in _html
   and 'S.out.push(' in _html
   and 'function paintPv(' in _html
   and 'row.hand = true' not in _html
   and 'pgToMulti' not in _html)
# 2026-11-30：工坊标题下那句「粗描边 + 网点 + 高饱和撞色…」用户看不懂，删掉；
# 「口味」是美食系列的说法，以后换系列就不再是口味，界面统一改叫「主题」
ok('工坊标题不带副标题，界面词用「主题」不用「口味」',
   'id="pgSeriesHint"' not in _html
   and '粗描边 + 网点' not in _html
   and '口味' not in _html
   and '主题 <i id="pgFlavorHint">选一个，参数自动带出</i>' in _html
   and '主题英文名' in _html,
   '系列不一定和食物有关，界面词要能通用')
ok('提示词页第三栏是排版预览，手机壳里显示生成结果',
   'grid-template-columns:372px minmax(0,1fr) 440px' in _html
   and 'id="pgCover"' in _html
   and 'id="pgPvPrev"' in _html
   and 'id="pgPvNext"' in _html
   and 'id="pgGen" type="button" disabled>生成图片<' in _html
   and 'id="pgStop"' in _html)
# 2026-11-30：第三栏必须和多图右栏同宽 440（用户报「预览这么窄 做成和多图完全一样」），
# 两个下载按钮也照抄多图的 .dl-row + btn ghost，不许再整出第三套样式
ok('预览栏宽度跟随多图右栏 440，窄屏也不回落成 268',
   'grid-template-columns:372px minmax(0,1fr) 440px' in _html
   and 'grid-template-columns:344px minmax(0,1fr) 440px' in _html
   and 'minmax(0,1fr) 296px' not in _html
   and 'minmax(0,1fr) 268px' not in _html
   and '.pg-phone{max-width:440px;margin:0 auto}' in _html,
   '第三栏被压窄会让预览不像手机，也与多图页对不上')
ok('预览栏两个下载按钮与多图页同一套结构与尺寸',
   'class="dl-row pg-dl" id="pgDlRow"' in _html
   and 'id="pgDownload" download disabled' in _html
   and 'id="pgDownloadAll" type="button" disabled' in _html
   and '.pg-dl{margin:9px 0 0}' in _html
   and 'el(\'pgDownloadAll\').onclick = downloadAllZip;' in _html
   and "fetch('/api/zip'" in _html
   and 'function paintDl(' in _html,
   '两个下载按钮要和多图页一致：当前图走 history download，全部走 /api/zip')
# 2026-11-30：预览「经常没加载出来」。两个原因叠一起：
# ① 任务先置 done、历史记录几毫秒后才写（写完还要回查号池补账号），前端拿到 done 立刻加载就撞 404；
# ② 旧代码一遇 onerror 就把整个图框换成一行死字，「点一下重试」根本没挂事件，点了没反应。
ok('预览失败不再卡死：先自动退避重试，最后留一个真能点的重新加载',
   'function retryPreview(' in _html
   and "img.setAttribute('data-try'" in _html
   and '450 * n' in _html
   and "'r=' + n" in _html
   and 'box.appendChild(again)' in _html
   and '这张预览没加载出来，点一下重试' not in _html,
   '一次瞬时 404 就把预览框换成死文字，只能翻到别的张再翻回来')
ok('预览图复用同一个 img 节点，轮询不再掐断在途请求',
   "var img = cover.querySelector('img');" in _html
   and "if (!img){" in _html
   and "img.setAttribute('data-want', want)" in _html
   and "img.getAttribute('data-want') !== want" in _html,
   '每 2 秒重建 img 会让同一张图反复重新下载，撞失败的概率翻倍')
# 2026-11-30：中英文都要能手改。英文卡片正文从 <pre> 换成 textarea，改动直接写回
# it.prompt，复制英文 / 生成图片 / 导出用的都是手改后的版本；中文骨架同理，默认取框里的值。
ok('英文提示词卡片就是输入框，改完直接生效',
   "ta.className = 'pg-item-b pg-ta'" in _html
   and 'ta.oninput = function(){' in _html
   and "it.prompt = ta.value.replace(/\\r\\n?/g, '\\n')" in _html
   and 'it.hand = true;' in _html
   and "m.textContent = '已手改';" in _html
   and 'function fitTextarea(' in _html
   and '<pre class="pg-item-b">' not in _html,
   '只能复制出去改再粘回来，等于没支持手改')
ok('中文骨架也是输入框，复制取框里的内容',
   '<textarea class="pg-out pg-ta pg-zh" id="pgZh"' in _html
   and "zh.value = S.items.map(function(it){ return it.prompt_zh || ''; }).join('\\n\\n');" in _html
   and "if (t && t.value) return t.value.replace(/\\r\\n?/g, '\\n');" in _html
   and 'function fitZh(' in _html
   and "el('pgZh').value = '';" in _html,
   '中文骨架还是只读 div，改两个字得先复制到记事本')
ok('有手改内容时重新拼提示词必须先确认',
   "if (S.items.some(function(x){ return x.hand; })" in _html
   and '重新拼提示词会覆盖你手改过的内容' in _html,
   '点一下「生成提示词」就把手改的内容静默覆盖掉')
# 2026-11-30：用户要「手改后能另存 / 自己建系列、往里加提示词」。
# 做成收藏夹（标题 + 成品句子），不做模板编辑器：不碰 build()，
# 所以不存在占位符写坏、三色失效、内置系列被覆盖那一串风险。
ok('我的提示词只存标题和成品，不碰内置模板',
   'def save_items(' in _src_lib
   and 'import prompt_studio' not in _src_lib
   and 'image-workbench' in _src_lib
   and 'prompt-studio' in _src_lib,
   '收藏夹要是也走模板，用户改坏会连带内置四个系列一起坏')
ok('收藏夹落盘走临时文件替换并每日备份',
   'os.replace(tmp, path)' in _src_lib
   and "strftime('%Y%m%d')" in _src_lib
   and 'library-' in _src_lib
   and 'json.tmp' in _src_lib,
   '直接覆盖写，断电或崩溃会留半截 json，整库读不出来')
ok('收藏夹接口齐全：读 / 存 / 改 / 删 / 分组 / 抄内置',
   all(x in _src_app for x in (
       '@app.get("/api/prompt/lib")',
       '@app.post("/api/prompt/lib/save")',
       '@app.post("/api/prompt/lib/item")',
       '@app.post("/api/prompt/lib/drop")',
       '@app.post("/api/prompt/lib/group")',
       '@app.post("/api/prompt/lib/copy")'))
   and 'prompt_studio.build({"series"' in _src_app,
   '抄内置系列得逐条真拼一次，抄模板等于又给用户一个能改坏的入口')
ok('工坊里能存：下拉最后一项是入口，结果区有存起来',
   '＋ 我的提示词…' in _html
   and "lib.value = '__lib__'" in _html
   and 'id="pgSave"' in _html
   and 'id="pLibDlg"' in _html
   and 'id="pSaveDlg"' in _html,
   '存起来的入口要是藏进设置，用户根本找不到')
ok('收藏里调出来的条目走原有出图链路，不另写一套',
   'function libUse(' in _html
   and 'lib: true' in _html
   and "if (it.lib) return '我的提示词'" in _html
   and 'render([{name:' in _html,
   '另写一条出图链路，预览 / 停止 / 下载三样都得再实现一遍')
ok('保存弹窗先弹出再补分组，隐藏的标签行不会留着',
   'if (!dlg.open) dlg.showModal();' in _html
   and 'refreshLibQuiet(function(){ paintSaveGroups(); })' in _html
   and '#pSaveDlg label[hidden]{display:none}' in _html,
   '等接口回来才 showModal 会有一秒像没点上；label{display:block} 会压过 [hidden]')
# 2026-11-30 第二轮：内置系列挪到最上面、分组下能自己加条目、内置条目要能看全prompt
_lib_built_at = _html.find("h1.textContent = '内置系列 · 只读'")
_lib_mine_at = _html.find("h2.textContent = '我的分组'")
ok('内置系列排在「我的分组」上面，自己的分组才是要经营的部分',
   _lib_built_at >= 0 and _lib_mine_at > _lib_built_at,
   '内置系列压在下面，用户先看到的是一排空分组，找不到能抄的东西')
ok('侧栏「我的分组」下面就有新建分组入口，输入框就地长出来',
   "add.className = 'plib-add'" in _html
   and '＋ 新建分组' in _html
   and 'side.insertBefore(inp, btn)' in _html
   and 'inp.id = \'plibNewInp\'' in _html,
   '入口放在右上角离分组列表十几厘米，建完还得回头找；用原生 prompt 又会挡页面')
ok('分组里能自己新增一条：只要标题 + 提示词，Ctrl+Enter 也能存',
   'function libAddItem(' in _html
   and "art.id = 'plibEditCard'" in _html
   and 'libPost(\'/api/prompt/lib/save\'' in _html
   and "ev.ctrlKey || ev.metaKey" in _html,
   '自己想写一条得先假装生成再存，等于绕两圈')
ok('新增一条的输入区给足高度，不是三行小框',
   '.plib-edit textarea{min-height:280px' in _html,
   '提示词动辄上百词，三行框写起来只能盲滚')
ok('内置条目能看完整中英提示词，点开才拼、拼过就缓存',
   '@app.get("/api/prompt/lib/builtin")' in _src_app
   and 'function getBuiltin(' in _html
   and 'LIB.built[sid] = map' in _html
   and '英文提示词 · 直接可出图' in _html
   and '中文骨架' in _html,
   '只给一个标题等于让用户闭着眼选，抄不到也改不了')
ok('内置条目存一份会先弹框选分组，不再静默落进未分组',
   'function builtinSave(' in _html
   and 'openSaveOne({' in _html
   and 'function openSaveOne(' in _html
   and 'LIB.pending = o;' in _html,
   '存完找不着，也换不了组，用户以为收藏夹只有未分组')
ok('编辑卡的分组下拉钉住宽度与内边距，字不会被裁成一条缝',
   '.plib-edit-row select{flex:0 0 auto;min-width:118px' in _html
   and 'padding:0 8px;font-size:11.5px' in _html,
   '全局 select 有 padding:9px 11px，叠 27px 高后内容区只剩 7px，文字被横向切掉')
ok('列表卡片钉住 flex-shrink，展开后正文不被压回收起高度',
   '.plib-list>.plib-it{flex:0 0 auto}' in _html,
   'flex 列里的 overflow:hidden 卡片 min-height 会算成 0，展开也只显示前几行')
# 2026-11-30 第九轮：条目要能改正文、能挪组；未分组只当临时落点
ok('条目上的「编辑」能改标题、改正文、换分组，不用删了重存',
   "function libEditItem(" in _html
   and "miniBtn('编辑'" in _html
   and 'plib-edit-box' in _html
   and '{group: gid, id: it.id, title: title, prompt: prompt, to_group: to,' in _html
   and 'prompt_zh: taZh.value.trim()' in _html,
   '从内置存过来或自己写错的条目全被锁死，只能删掉重来')
ok('点编辑是原地变身，不在下面再长一份副本',
   "art.classList.add('editing')" in _html
   and "art.classList.remove('editing')" in _html
   and '.plib-it.editing .plib-it-h,.plib-it.editing .plib-it-b,' in _html
   and '.plib-it.editing .plib-it-zh{display:none}' in _html,
   '上下两份标题和正文，用户分不清哪个是真的，看着像 bug')
ok('中文骨架跟着存：库和接口都带 prompt_zh',
   '"prompt_zh": _clean_prompt' in _src_lib
   and 'prompt_zh=None' in _src_lib
   and 'prompt_zh: str = ""' in _src_app
   and 'prompt_zh: str | None = None' in _src_app
   and '"prompt_zh": it.prompt_zh' in _src_app,
   '只存英文，中文骨架存完就没了，回来还得自己重敲一遍')
ok('三个保存入口都把中文骨架传上去',
   'prompt_zh: taZh.value.trim()' in _html          # 手写一条
   and 'prompt_zh: pend.prompt_zh' in _html         # 内置另存一份
   and 'prompt_zh: one ? zhNow : (it.prompt_zh' in _html   # 工坊存起来
   and 'prompt_zh: zhOfItems()' in _html,           # 更新这条
   '入口漏一个，那条路存出来的就还是半截数据')
ok('载入工坊时把中文骨架一起带回去',
   "prompt_zh: it.prompt_zh || ''" in _html
   and "prompt_zh: one.prompt_zh || ''" in _html,
   '载入后中文框显示「还没有内容」，用户以为收藏时丢了')
ok('切系列绝不丢右侧提示词和预览，无论是否出图，也不打断提交循环',
   'var items = S.items.slice();' in _html
   and 'for (var i = 0; i < items.length; i++)' in _html
   and "if (!S.gen) resetOut();" not in _html
   and "say(S.gen ? '已切换系列，正在出的图和右侧提示词都保留' : '已切换系列，右侧提示词和预览已保留');" in _html,
   '切一下系列就把攒好的提示词和预览清空；或出图到一半换系列把图打断')
ok('内置条目点标题行任意位置都能展开提示词，按钮不会连开两次',
   "art.className = 'plib-it plib-builtin';" in _html
   and "e.target.closest('button')" in _html
   and '.plib-builtin>.plib-it-h{cursor:pointer}' in _html,
   '只给粗体标题绑了点击，后面那串英文名和配色点了没反应')
ok('内置条目正文底下的带走按钮说清去向：载入生图 / 存进我的提示词',
   "miniBtn('载入生图'" in _html
   and "miniBtn('存进我的提示词'" in _html,
   '叫「载入到工坊」分不清是载进提示词工坊还是载进生图区')
ok('存档接口把新条目的 id 带回来，工坊才知道下次该更新哪几条',
   '"items": [{"id": x["id"], "title": x["title"]} for x in clean]' in _src_lib
   and 'res.items.length === srcIdx.length' in _html
   and "if (it) it.ref = {kind: 'mine', gid: gid, id: saved.id," in _html,
   '生成 3 条存一次、改完再存，没有落点就又叠出 3 条')
ok('内置载入存过一次也不改来源，下回还是另存，内置原件永远不动',
   "if (!pend && !(ref && ref.kind === 'builtin')" in _html,
   '内置载入存一次就被当成自己的条目，用户以为改的是内置原件')
ok('整组载入后「存起来」= 整组写回原条目，不再叠加新的',
   "if (allMine){ saveMineGroup(); return; }" in _html
   and 'function saveMineGroup()' in _html
   and "return '更新这组';" in _html
   and "x.ref && x.ref.kind === 'mine'" in _html,
   '改完一存又多出 N 条重复的，收藏夹越攒越乱')
ok('内置条目永远走「另存」，整组更新这条路碰不到内置原件',
   "ref.kind === 'builtin'" in _html
   and "x.ref && x.ref.kind === 'mine'" in _html,
   '内置模板被覆盖就毁了所有用户的可复用件')
ok('分组工具条上有「整组载入」，把这一组一次铺成多条，效果同一次生成 N 条',
   'id="plibUseAll"' in _html
   and 'function libUseGroup(g, items)' in _html
   and 'render(rows,' in _html
   and 'LIB.shown = items;' in _html
   and 'el(\'plibUseAll\').onclick' in _html,
   '一条条点「载入」太慢；整组载入载的不是眼前这份列表，搜完再点会多带一批')
ok('整组载入在「内置系列」里不出现，只在我的分组上给',
   'if (useAll) useAll.hidden = true;' in _html
   and 'useAll.hidden = false;' in _html,
   '内置 14 条一键铺开会一口气堆出 14 张卡')
ok('点右侧区域就把滚轮交给条目列表，滚动条跟着走',
   'id="plibMain"' in _html
   and 'id="plibList" tabindex="-1"' in _html
   and 'function libWheel(e)' in _html
   and "addEventListener('wheel', libWheel, {passive: false})" in _html
   and 'LIB.wheelGrab = true;' in _html
   and 'if (!inMain && (inSide || !LIB.wheelGrab)) return;' in _html,
   '嵌入面板里鼠标停在滚动条或标题行时，原生滚轮不带动右侧列表')
ok('左栏分组栏不被右侧滚轮抢走，输入框里照旧自己滚',
   "t.closest('input, select, textarea, pre')" in _html
   and 'LIB.wheelGrab = false;' in _html,
   '点右之后左边分组栏也滚不动，或输入框里滚不动，就过头了')
ok('收起态的提示词框不给小滚动条，展开后才允许内部滚',
   'outline:none;background:transparent;overflow:hidden}' in _html
   and '.pg-item.open .pg-item-b.pg-ta{overflow:auto}' in _html,
   '四条提示词四条小滚动条，看着像四个坏掉的框')
ok('整组载入默认展开每一条，整列只留一条滚动条',
   "card.className = 'pg-item' + (it.hand ? ' edited' : '') + (it.open ? ' open' : '')" in _html
   and "tbtn.textContent = it.open ? '收起' : '展开';" in _html
   and 'shot: S.shot, tone: S.tone, size: \'2:3\', lib: true, open: true,' in _html,
   '整组载入为了看全部提示词，不该让人再一条条点展开')
ok('条目卡上面英文、下面中文骨架，两段分开显示',
   "zhLab.textContent = '中文骨架'" in _html
   and 'plib-it-zh' in _html
   and '.plib-it.open .plib-it-zh p{max-height:none' in _html,
   '两段糊成一片，分不清哪句是哪个语言；或者折叠后中文看不到')
ok('提示词页排版预览标题下有一句说明，跟多图页那句一模一样',
   '<p class="hint pg-pv-hint">排版预览，实时查看发布之后移动端排版效果。</p>' in _html
   and '.pg-card.prev .pg-pv-hint{font-size:11px' in _html,
   '多图页有这句、提示词页没有，两栏看着不是一个功能')
ok('提示词页出图进度写到顶栏状态走马灯，用完 20 秒自动收掉',
   'function topStatus(txt, cls)' in _html
   and "topStatus('提示词页 · 等待出图…', 'run')" in _html
   and "topStatus('提示词页 · 生成中 '" in _html
   and "topStatus('提示词页 · 正在提交…', 'run')" in _html
   and 'topStatusClear(endTxt)' in _html
   and 'id="imageStatusWrap"' in _html
   and ':not(#imageStatusWrap){display:none}' in _html
   and '.head-acts.prompt-mode .status-marquee{max-width:230px}' in _html,
   '出图进度只写在按钮和预览栏，顶栏那块一直空着；或写了但提示词页把走马灯藏了，红框还是空的')
ok('提示词页有会话快照：左侧参数 + 右侧提示词和出的图都存进 localStorage',
   "var PS_KEY = 'iw_prompt_session'" in _html
   and 'function savePromptSession()' in _html
   and 'function loadPromptSession()' in _html
   and 'function restorePromptSession(d)' in _html
   and 'localStorage.setItem(PS_KEY, JSON.stringify(snap))' in _html
   and 'items: S.items || [], out: S.out || [], pvIdx: S.pvIdx || 0' in _html,
   '刷新页面攒好的提示词和出的图全没了，单图多图却都在')
ok('快照在目录加载后恢复，且清空时一并抹掉快照，避免刷新又冒回来',
   'var snap = loadPromptSession();' in _html
   and 'if (snap) restorePromptSession(snap);' in _html
   and 'localStorage.removeItem(PS_KEY)' in _html,
   '恢复太早控件还没建好；或清空后刷新又恢复回来')
# 2026-11-30 第十二轮：灵感组合弹窗（六维自由组合 + 锁定重抽 + 四路输出 + 载入生图）
ok('提示词工坊标题旁有「灵感组合」按钮，点开独立弹窗，不塞满主界面',
   'id="btnInspire"' in _html
   and '💡 灵感组合' in _html
   and 'id="icDlg" class="wide ic"' in _html
   and 'if (el(\'btnInspire\')) el(\'btnInspire\').onclick = openIC;' in _html
   and 'function openIC()' in _html
   and 'dlg.showModal();' in _html,
   '把六维控件直接铺在工坊页上太挤，用户要的是「一个按钮 + 弹窗」')
ok('灵感组合六维数据齐全，每维 10 条中英双语，6 个预设，且六维卡片全走语义变量无颜色字面量',
   'var IC_DATA = {' in _html
   and _html.count("['") >= 60
   and 'var IC_KEYS = [\'subject\',\'action\',\'environment\',\'camera\',\'light\',\'visual\']' in _html
   and 'var IC_PRESETS = [' in _html
   and "name:'鹤背行云'" in _html
   and 'var IC_BASE_EN = ' in _html,
   '选项太少凑不出组合，或颜色写死在样式里跟着换肤就乱套')
ok('灵感组合有锁定重抽、四路输出（中文/英文/GPT/MJ）、质量检查，纯前端拼装不碰后端',
   'function icRandomOne(k)' in _html
   and 'function icRandomize()' in _html
   and 'if (!IC.locks[k]) IC.v[k] = icRandomOne(k);' in _html
   and "return {zh: z.join('\\n'), en: e.join('\\n'), gpt: gpt, mj: mj};" in _html
   and "IC.tab = b.getAttribute('data-tab');" in _html
   and 'function icChecks()' in _html
   and '/api/prompt/combine' not in _html,
   '重抽会连抽同一个、四路少一路、或为纯前端组合加了后端接口，都违背「简单快速」')
ok('灵感组合「载入生图」复用原 render()+generate 链路，不动系列和提示词库',
   'function icLoadToStudio()' in _html
   and 'render([{name:\'灵感组合 · \'' in _html
   and 'prompt: all.en, prompt_zh: all.zh' in _html
   and "size: IC.ratio, lib: true, ref: null}]" in _html
   and 'if (el(\'icLoad\')) el(\'icLoad\').onclick = icLoadToStudio;' in _html,
   '另写一套出图链路会让预览、下载、停止、存起来全失效')
# 2026-11-30 第十三轮：弹窗 label 不折行、默认 3:4、批量生成 + 整批载入
ok('灵感组合工具栏 label 不折行，「预设 / 画幅」两字不被挤成上下两行',
   'white-space:nowrap;flex:0 0 auto}' in _html
   and 'class="ic-count">一次出' in _html,
   '红框里「预设」「画幅」被压成竖排两行，看不清是啥')
ok('灵感组合默认画幅 3:4，HTML 选中态 / 初始状态 / 首个预设三处一致',
   '<option value="3:4" selected>3:4 竖版</option>' in _html
   and "ratio:'3:4', notes:'', tab:'zh', preset:'', batch:[]" in _html
   and "name:'鹤背行云', values:[0,0,0,0,0,0], ratio:'3:4'" in _html,
   '默认画幅三处不一致，打开弹窗显示的还是 2:3 或 9:16')
ok('灵感组合支持一次出 N 条批量生成，整批一次载入工坊（复用 render 多卡）',
   'function icBatchGenerate()' in _html
   and 'function icPromptsOf(v, ratio, notes)' in _html
   and "if (n > 1){ icBatchGenerate(); return; }" in _html
   and 'var rows = IC.batch.map(function(b, i)' in _html
   and 'render(rows, \'灵感组合已载入 \'' in _html
   and 'id="icCount"' in _html,
   '只能一条条生成再载入，用户要的一次 N 条做不到')
# 2026-11-30 第十四轮：题库去雾灰，六维默认档通透，质量基线加通透硬约束
ok('灵感组合题库去雾灰：默认档通透、光线与色彩档清除薄雾散射/青灰烟白，质量基线带通透约束',
   'low-angle golden side backlight in crystal-clear air' in _html
   and 'cinematic Chinese mythology with warm gold, vermilion and ivory white' in _html
   and 'colossal Chinese mythological stone palaces under a clear bright sky' in _html
   and 'realistic fog scattering' not in _html
   and 'slate blue-gray, ochre gold and mist white' not in _html
   and 'atmospheric perspective' not in _html
   and 'no gray haze' not in _html
   and 'vivid clean color, luminous directional light' in _html
   and '色彩清透饱和，空气层次分明' in _html,
   '灵感组合默认出图蒙一层雾、偏灰暗压抑——主因是光线档薄雾散射+色彩档青灰烟白同时命中，质量基线还带空气透视')
# 2026-11-30 第十五轮：画质档——默认高清写实，四路输出末尾追加画质词，en 真实影响出图
ok('灵感组合画质档：默认高清写实、四档可选、画质词追加到 zh/en/gpt/mj 四路末尾（en 影响出图）',
   'id="icQuality"' in _html
   and '<option value="hd" selected>高清写实</option>' in _html
   and 'var IC_QUALITY = {' in _html
   and "sharp focus, high detail, crisp textures, 8k resolution, professional photography, lifelike clarity" in _html
   and "quality:'hd'" in _html
   and "var q = IC_QUALITY[IC.quality] || IC_QUALITY.hd;" in _html
   and "if (q.zh) z.push('', '【画质】', q.zh);" in _html
   and "if (q.en) e.push('', 'IMAGE QUALITY', q.en);" in _html
   and "(q.en ? ', ' + q.en : '')" in _html
   and "el('icQuality').onchange" in _html,
   '灵感组合出图偏软不够高清——缺清晰度锚点词，波普美食少女那种高清感来自 sharp focus/8k 这类画质词')
# 2026-12-01 第十三轮：参考图控制（上传参考图 → 本地提特征 → 文本 AI 挑六维）
ok('灵感组合参考图控制：单图上传区，用户只传一张照片，AI 后台自动识别五官/动作/光影/环境拆六维，不再手选四维',
   'id="icRefOpen"' in _html
   and 'class="ic-side-ref" id="icRefOpen"' in _html
   and 'id="icRefThumb"' in _html and 'id="icRefSideSub"' in _html
   and 'function icrSyncSide()' in _html
   and 'id="icRefDlg" class="wide icr-auto"' in _html
   and 'if (el(\'icRefOpen\')) el(\'icRefOpen\').onclick = openICRef;' in _html
   and 'id="icrDrop"' in _html and 'id="icrFile"' in _html
   and 'id="icrPreview"' in _html and 'id="icrRecog"' in _html
   and '上传一张照片，点「提示词匹配」自动拆解六维提示词' in _html
   and 'userTouched:false, suggestion:null, matched:false' in _html
   and 'icrGrid' not in _html and 'icrScope' not in _html,
   '让用户手选四维传四张图是反人类设计，普通用户根本不知道该把自拍放哪个维度')
ok('参考图缩略图用 480px 高清单独出图，不再拿 72px 分析小图给人看（放大不糊）',
   'Math.min(480 / iw, 480 / ih, 1)' in _html
   and "tc.toDataURL('image/jpeg', 0.86)" in _html
   and 'function shrinkForPreview(dataUrl)' in _html
   and 'resolve({url: tc.toDataURL' in _html
   and 'function localColorFeature(img)' in _html,
   '缩略图直接用 72px 分析图，放大全是马赛克看着很 low')
ok('参考图预览框按图片真实比例竖着放，默认 3:4，不再被网格拉成横条裁掉人像上下',
   'grid-template-columns:minmax(0,390px) minmax(0,1fr)' in _html
   and 'aspect-ratio:var(--icr-ar, 3 / 4)' in _html
   and 'var ar = Math.min(1.35, Math.max(0.75, ih / iw))' in _html
   and "drop.style.setProperty('--icr-ar', '1 / '" in _html
   and "drop.style.removeProperty('--icr-ar')" in _html,
   '3:4 竖图塞进横向框被 cover 裁掉上下，等于换了一张图')
# 2026-12-01 第十六轮：参考图接入图生图（edits）一比一还原，解决「一点也不像」
ok('参考图上传后自动存服务器拿 ref_id 当图生图底图，不弹窗让用户选',
   "fetch('/api/ref'" in _html
   and 'function icrUploadRef(dataUrl)' in _html
   and 'if (d && d.id) ICR.refId = d.id;' in _html
   and 'icrUploadRef(prev.url);' in _html
   and 'icrUploadRef(prev.url);' in _html
   and '存底图照旧自动做；拆六维改成用户点按钮才启动' in _html,
   '参考图只是本地挑词、像素没喂给生图模型，出图永远不像参考图')
ok('灵感组合载入生图自动带 ref_id + full 一比一还原，走 /v1/images/edits；没传图不影响普通出图',
   'var IREF = {id:\'\', mode:\'full\'}' in _html
   and 'window.iwSetRef = function(id, mode)' in _html
   and 'window.iwClearRef = function()' in _html
   and 'ref_id: IREF.id || null, ref_mode: IREF.mode || \'full\'' in _html
   and "if (ICR.refId) window.iwSetRef(ICR.refId, 'full');" in _html
   and 'window.iwClearRef();' in _html,
   '参考图没接进图生图，载入生图后还是按预设词画，不可能像参考图')
ok('参考图整张图发给能看图的 AI 拆解六维（像素上传是看懂图的前提），AI 失败回退本地颜色规则',
   "fetch('/api/ic/vision-decompose'" in _html
   and 'function icrDecompose(dataUrl)' in _html
   and 'function icrLocalMatchFallback()' in _html
   and 'ctx.getImageData' in _html
   and 'icrApplyMatches' in _html
   and 'function showRecognition(matches, fromAI, preview, applied)' in _html
   and 'AI 看图识别结果' in _html,
   'AI 挂了没有兜底就成了死键；用户也看不到 AI 到底看懂了什么')
ok('AI 看图拆的六维填回时锁住的维度保持不变，用户手动锁的不会被覆盖',
   'if (IC.locks[k]){ locked++; continue; }' in _html
   and 'function icrApplyMatches(matches, note)' in _html
   and 'IC.v[k] = matches[k]; changed++;' in _html,
   '用户手动锁的维度被自动结果覆盖，白锁')
# 2026-12-01 第十七轮：传图后组合「没变化」= AI 通道超时挂死 + split 只动 2 维 + 要手点第二次
ok('点「提示词匹配」才启动双阶段拆解：本地规则先填一版，AI 拆完回来再覆盖，60 秒竞速防卡死',
   'icrDecompose(ICR.thumb || ICR.image);' in _html
   and 'var IC_VISION_TIMEOUT = 60000' in _html
   and 'function icrDecompose(dataUrl)' in _html
   and 'if (ICR.busy){ say(\'正在识别上一张，稍等一下\'); return; }' in _html
   and 'var quick = icrLocalMatchFallback();' in _html
   and "icrApplyMatches(quick);" in _html
   and 'AI 正在看图拆解六维（约需 20 秒），完成会自动更新' in _html
   and '快速预览（AI 正在拆解六维…）' in _html
   and '看图拆解只用 480px 缩略图' in _html
   and 'icrStatus(msg, \'\');  /* 降级不是错误，别标红吓人' in _html
   and '可点「重新匹配」再试' in _html
   and 'var timer = setTimeout(function(){ finish(icrLocalMatchFallback(), false); }, IC_VISION_TIMEOUT);' in _html
   and 'clearTimeout(timer);' in _html
   and 'var aiDone = false;' in _html,
   'AI 看图 16~25 秒静默等待，用户传图后以为组合根本没变化')
ok('后端 /api/ic/vision-decompose：把整张图 base64 发给能看图的号池模型，看图挑六维编号，脏输出回退，限时防拖死',
   '@app.post("/api/ic/vision-decompose")' in _src_app
   and 'class IcVisionBody(BaseModel)' in _src_app
   and 'def _ic_vision_prompt(' in _src_app
   and 'pool_mod.chat_vision(prompt, b64, mime=mime' in _src_app
   and 'def _ic_parse_matches(' in _src_app
   and    'timeout=42)' in _src_app
   and    'timeout=38)' in _src_app,
   '不把图发给模型看，AI 只能数颜色，永远拆不出五官/动作/环境')
# 2026-12-01 第十八轮：迟到识别不覆盖手动选择 + full 不再压死提示词 + 男性候选
ok('看图任务带代次：关弹窗 / 手动改六维 / 换图 / 清空都让旧结果作废，绝不迟到覆盖',
   'abort:null,' in _html
   and 'userTouched:false, suggestion:null, matched:false' in _html
   and 'function markIcTouched(){ ICR.userTouched = true; }' in _html
   and 'function icrCancel(reason){' in _html
   and 'var myGen = ++ICR.gen;' in _html
   and 'if (aiDone || myGen !== ICR.gen) return;' in _html
   and 'if (ctrl) init.signal = ctrl.signal;' in _html
   and "refDlg.addEventListener('close'" in _html
   and 'if (ICR.busy) icrCancel(' in _html
   and 'markIcTouched();' in _html
   and 'ICR.userTouched = false; ICR.suggestion = null;' in _html
   and 'AI 已看完图，但你已手动调整，未覆盖你的选择' in _html,
   '用户关弹窗手选后，二十秒后的 AI 结果又把他选的六维覆盖了')
ok('用户手动接管后 AI 只展示建议不写回六维，并标明未覆盖',
   'var touched = !!ICR.userTouched;' in _html
   and 'var res = touched ? {changed:0, locked:0} : icrApplyMatches(matches);' in _html
   and 'if (touched) ICR.suggestion = matches;' in _html
   and 'showRecognition(matches, fromAI, false, !touched);' in _html
   and '本次识别未覆盖，仅作参考' in _html)
ok('画面主体候选补男性，看图提示词硬性先判性别，男性照片不再被识别成女性',
   "['当代中国青年男性'" in _html
   and "['素颜中国青年男性'" in _html
   and '先判断人物性别：男性照片必须在候选里挑男性项' in _src_app
   and '人物性别优先于画面氛围，不要把男性识别成女性。' in _src_app)
# 2026-12-01 第二十四轮：性别硬纠错——光靠提示词求模型不描边，后端按 AI 自报 gender 硬校正 subject
ok('性别硬纠错：AI 把男性挑成女性主体时，后端按 gender 强制换到语义最贴近的同性候选',
   'def _ic_enforce_gender(matches, options, gender)' in _src_app
   and 'def _ic_gender_of(raw)' in _src_app
   and 'def _ic_cand_gender(text)' in _src_app
   and 'matches, fixed = _ic_enforce_gender(matches, options, gender)' in _src_app
   and '"gender": gender, "gender_fixed": fixed' in _src_app
   and '必须额外输出一个 gender 字段' in _src_app
   and "tag = ' [男]' if g == 'male'" in _src_app
   and '性别已校正' in _html)
# 真实函数级验证：男性图被误挑女性项，纠正后必须落到男性候选，且语义贴近
_mopt = {'subject': [['中国古典仙女', 'a'], ['当代中国街头女孩', 'b'], ['清冷东方女剑客', 'c'],
                     ['素颜中国青年女性', 'd'], ['当代中国青年男性', 'e'], ['素颜中国青年男性', 'f'],
                     ['东方古典男性剑客', 'g']]}
_gm, _gf = app._ic_enforce_gender({'subject': 3}, _mopt, 'male')
ok('性别纠错函数：素颜中国青年女性→素颜中国青年男性（同性别且语义最近）',
   _gm['subject'] == 5 and _gf and _gf['gender'] == 'male',
   '男性参考图仍停在女性候选，性别没纠正')
_gf2 = app._ic_enforce_gender({'subject': 3}, _mopt, 'none')
ok('性别纠错不误伤：gender 为 none 或空时原样返回，不乱改主体',
   _gf2[0]['subject'] == 3 and _gf2[1] is None
   and app._ic_enforce_gender({'subject': 3}, _mopt, '')[0]['subject'] == 3)
ok('性别识别：仙女/女孩/少女判女，男性/少年判男，旅人/抚琴者判中性',
   app._ic_cand_gender('中国古典仙女') == 'female'
   and app._ic_cand_gender('中式校服少年') == 'male'
   and app._ic_cand_gender('宋代山居中的抚琴者') == 'neutral')
ok('性别二次判定：前端裁人脸特写上传，后端串行先判性别再带入主拆解（并发会串扰）',
   'gender_image: str = ' in _src_app
   and 'ICR.genderImage = prev.genderImage' in _html
   and "gender_image: ICR.genderImage || ''" in _html
   and 'gc.width = Math.max(1, Math.round(iw * 0.60))' in _html
   and 'gc.height = Math.max(1, Math.round(ih * 0.55))' in _html
   and 'gender_hint = await _ic_detect_gender(body.gender_image, options)' in _src_app
   and 'prompt = _ic_vision_prompt(options, current, gender_hint=gender_hint)' in _src_app
   and 'gender = gender_hint or _ic_gender_of(str(raw))' in _src_app
   and 'async def _ic_detect_gender(image_data_uri, options=None)' in _src_app
   and 'prompt = _ic_vision_prompt(options or {}, {}, gender_hint=\'\')' in _src_app
   and '已确认：图中人物是' in _src_app)
# 2026-12-01 第二十五/二十七轮：号池页顶部「当前出图接口」状态牌——三态单行，不堆说明文字
ok('状态牌单行三态（内置/本机外部/第三方）：类型+接口名+地址+切换段钮，无说明段落与重复按钮',
   'id="poolSource"' in _html
   and 'id="psKind"' in _html
   and 'function poolSourceState(cfg)' in _html
   and "return (m && m[1] === '38651') ? 'builtin' : 'external';" in _html
   and "builtin: '内置号池', external: '本机外部号池', third: '第三方接口'" in _html
   and 'function renderPoolSource(cfg)' in _html
   and 'function loadPoolSource()' in _html
   and "fetch('/api/config', {cache: 'no-store'})" in _html
   and 'id="psLocal"' in _html
   and 'id="psThird"' in _html
   and 'function bindPoolSource()' in _html
   and 'loadPoolSource();' in _html
   and "'/api/pool/use-builtin'" in _html
   and 'async function switchToBuiltin(btnEl)' in _html
   and 'window.openSettings) window.openSettings(\'iface\')' in _html
   and 'id="psTip"' not in _html.split('id="poolSource"')[1].split('pool-col')[0]
   and 'id="psToBuiltin"' not in _html
   and 'id="pUseBuiltin"' not in _html,
   '状态牌堆说明文字和按钮，跟下方面板大量重复，越看越迷糊')
ok('本机外部号池语义正确：独立号池不算内置，归属说明收进悬浮 title，回程入口只有「内置号池」段钮',
   '本机独立号池：自行运行与管理，本工作台只调用' in _html
   and "if (local) local.classList.toggle('on', st === 'builtin');" in _html
   and "if (poolSourceState(lastCfgView) === 'builtin'){ toast('当前已经是内置号池（38651）'); return; }" in _html
   and '"pool_base_url": "http://127.0.0.1:38651/v1"' in _src_pool
   and '本机独立号池：本工作台只调用，不代管' in _src_pool_service,
   '外部号池被标成内置号池，用户以为能管它的账号，实际管不了')
ok('段钮按「内置 vs 非内置」二分点亮：本机外部号池亮右段（改名 本机外部/第三方接口），选中态不落空',
   'id="psThird" data-src="third">本机外部/第三方接口</button>' in _html
   and "if (third) third.classList.toggle('on', st !== 'builtin');" in _html
   and '段钮按「内置 vs 非内置」二分' in _html
   and "local.title = (st === 'builtin') ? '当前正在使用的号池' : '切换到当前号池';" in _html
   and "third.title = (st !== 'builtin') ? '当前正在使用的号池' : '切换到当前号池';" in _html,
   '外部号池态两段都不亮，用户看不出当前选中哪个')
ok('流量归属写清楚：在线行/账号标题按态标注当前出图接口，顶部徽标非内置态标「自带号池（备用）」，密钥块虚线区隔',
   "on ? (stBuiltin ? '内置号池在线' : '当前出图接口在线')" in _html
   and "· 当前出图接口的" in _html
   and "内置号池（38651）密钥 · 备用" in _html
   and '#pbKeyWrap{display:flex;flex-direction:column;gap:9px;' in _html
   and 'border:1px dashed var(--line-strong)' in _html
   and 'const poolLabel = egBuiltin' in _client_src
   and "'自带号池（备用）'" in _client_src
   and 'egress' in _host_src,
   '满屏都是号池数字但不写归属，用户分不清流量到底用的哪套')
ok('内置态点「本机外部/第三方接口」：先自动停掉内置池（写 STOP 标记防守护拉起），再弹接口配置',
   "if (st === 'builtin'){" in _html
   and "fetch('/api/pool/service/stop', {method: 'POST'})" in _html
   and '用户手动停会写 STOP 标记，守护不会再拉起' in _html
   and 'if (st === \'third\'){ toast(\'当前已经是第三方接口\'); return; }' in _html,
   '切走后内置池还在空跑，白占资源还让人以为流量还在走内置池')
ok('API 配置引导小字收在状态牌框内第二行（不外飘、不占网格格），点击直达接口配置',
   '<p class="ps-cfg-hint">' in _html.split('id="poolSource"')[1].split('pool-col')[0]
   and '.ps-cfg-hint{margin:7px 2px 0;' in _html
   and '具体API配置到' in _html
   and 'id="psCfgLink"' in _html
   and 'cfgLink.onclick = ()=> openIfaceSettings();' in _html,
   '引导小字必须在 poolSource 框内，外飘会被当成独立块挤坏两列网格')
ok('点「用这个号池出图」：写配置并同步档案后，作废接口配置缓存并直接弹出接口配置弹窗',
   "if (window.invalidateIfaceCache) window.invalidateIfaceCache();" in _html.split("$('#pApply').onclick")[1].split('};')[0]
   and "if (window.openSettings) window.openSettings('iface');" in _html.split("$('#pApply').onclick")[1].split('};')[0]
   and "if (d.active_profile_id) PROF.active = d.active_profile_id;" in _html.split("$('#pApply').onclick")[1].split('};')[0],
   '点了没弹窗也不作废缓存，用户看不出密钥已填好、已是当前使用中')
ok('管理块按态显隐：接口地址/API Key/用这个号池出图/号池目录/掉线自动拉起只在内置号池态显示，外部/第三方态整块隐藏',
   '<div id="pManage">' in _html
   and "if (manage) manage.hidden = !/:38651(\\D|$)/.test(d.base_url || '');" in _html
   and '管理块（自动拉起/接口地址/API Key/用这个号池出图/号池目录）只在内置号池态显示' in _html,
   '外部号池态还摆着内置池的管理件，跟状态牌重复、看着迷糊')
# 2026-12-01 第二十九轮：内置号池密钥入口（用户指出误区：内置池启用必须先有用户 Key，不能随态藏掉）
ok('内置号池密钥块常驻号池页：固定读 38651 自带池，接口地址与 Key 一并显示，与当前出图接口无关',
   '<div id="pbKeyWrap">' in _html
   and 'id="pbBase"' in _html
   and 'data-copy="pbBase"' in _html
   and 'id="pbKeyNew"' in _html
   and 'data-copy="pbKey"' in _html
   and '/api/pool/builtin-key' in _html
   and '/api/pool/builtin-key' in _src_app
   and '"base_url": "http://127.0.0.1:38651/v1"' in _src_app
   and '内置号池密钥' in _html,
   '内置号池启用需要地址加用户 Key，入口不能随当前出图接口被藏掉')
ok('内置密钥块内置池态自动隐藏（管理块已显示同一把 Key），且密钥数据与 panel（跟随当前接口）分离',
   "wrap.hidden = poolSourceState(lastCfgView) === 'builtin';" in _html
   and "fetch('/api/pool/builtin-key'" in _html
   and '与 /api/pool/panel（跟随当前出图接口）彻底分开' in _html,
   '内置池态下两处显示同一把 Key 会造成重复，用户看着迷糊')
ok('use-builtin 不再拿 admin key 顶替用户 Key：内置池没 Key 时启动后补签真正可出图的用户 Key',
   'admin key 只管 /api 管理接口，拿去打' in _src_app
   and 'kres = await pool_admin.ensure_key(cfg=bcfg)' in _src_app
   and 'ensure_key(force_new=bool(body.get("new")),' in _src_app,
   'admin key 打 /v1 出图必 401，切回内置池等于没启用')
ok('状态牌切回内置池后同步接口配置弹窗：active 标记跟着换 + 作废首次缓存，弹窗不再停留旧接口',
   'if (window.invalidateIfaceCache) window.invalidateIfaceCache();' in _html
   and 'if (d.config.active_profile_id) PROF.active = d.config.active_profile_id;' in _html
   and 'window.invalidateIfaceCache = function(){ ifaceLoaded = false; };' in _html,
   '切回内置池后设置弹窗的「当前使用中」还挂在切之前的接口上，两边对不上')
ok('use-builtin 同步改显示名：切到内置池后 provider_name 不再残留外部池旧名（如 ChatGPT2API号池）',
   'cfg["provider_name"] = "内置号池"' in _src_app
   and '容易和本机外部号池混为一谈' in _src_app
   and '("本机外部号池" if port == "38650" else "内置号池")' in _src_app,
   '切到内置池后界面上还叫 ChatGPT2API号池，和本机外部号池混为一谈')
ok('pApplyHint 空引用已修：号池页没有这个元素时切换不再静默报错',
   "const hint = $('#pApplyHint'); /* hint 元素可缺省：状态牌接管了提示 */" in _html
   and "if (hint) hint.textContent = '保存中…';" in _html
   and "if (hint) hint.textContent = '已切到这个号池';" in _html)
# 2026-12-01 第二十轮：底部「提示词匹配」按钮，手动触发 + 不关弹窗 + 转圈呼吸反馈
ok('参考图弹窗底部有「提示词匹配」按钮：无图禁用、匹配中转圈呼吸、跑完自动收起且可重新匹配',
   'id="icrMatch"' in _html
   and 'class="btn primary mini icr-match-btn"' in _html
   and 'if (el(\'icrMatch\')) el(\'icrMatch\').onclick = icrMatch;' in _html
   and 'function icrSyncMatchBtn()' in _html
   and 'b.disabled = ICR.busy || !ICR.image;' in _html
   and "b.textContent = ICR.busy ? '匹配中…' : (ICR.matched ? '重新匹配' : '提示词匹配');" in _html
   and '.icr-match-btn.busy::before' in _html
   and '.icr-match-btn.busy:disabled{opacity:1;cursor:progress}' in _html
   and 'animation:icrSpin .75s linear infinite' in _html
   and 'animation:icrPulse 1.3s ease-in-out infinite' in _html
   and 'ICR.matched = true; icrSyncMatchBtn();' in _html
   and 'if (!touched){' in _html
   and "if (dlg && dlg.open) dlg.close();" in _html
   and '用户中途手动接管过则留着，让人继续选六维。再点开时所有状态都在 ICR 里，效果原样保留' in _html,
   '按钮只是摆设，或者点了把弹窗关掉，用户看不到后台在匹配')
ok('换一张参考图 = 上一张识别结果作废，按钮回到初始态；再次点开弹窗保留上次的匹配效果',
   'if (oldRecog){ oldRecog.hidden = true; oldRecog.innerHTML = \'\'; }' in _html
   and 'ICR.userTouched = false; ICR.suggestion = null; ICR.matched = false;' in _html
   and 'function openICRef()' in _html
   and 'if (!dlg.open) dlg.showModal();' in _html,
   '换了图还挂着旧识别结果，或者再点开弹窗匹配效果没了')
ok('点匹配视为授权覆盖手选，上传图本身不再偷偷启动后台拆解',
   'ICR.userTouched = false; ICR.suggestion = null;\n    icrSyncMatchBtn();' in _html
   and 'icrDecompose(ICR.thumb || ICR.image);' in _html
   and 'icrDecompose(dataUrl);' not in _html,
   '传完图后台自己算，算完又盖掉用户手选')
ok('后端 /api/ic/match：收文字特征不收图片、号池 AI 挑编号、脏输出回退、scope 两态，限时防拖死',
   '@app.post("/api/ic/match")' in _src_app
   and 'class IcRefMatchBody(BaseModel)' in _src_app
   and '_IC_REF_MAP = {' in _src_app
   and 'def _ic_match_prompt(' in _src_app
   and 'def _ic_parse_matches(' in _src_app
   and 'pool_mod.chat_once(prompt, max_tokens=240, temperature=0.2, timeout=12)' in _src_app
   and 'asyncio.wait_for(' in _src_app
   and 'scope = body.scope if body.scope in ("split", "all") else "all"' in _src_app,
   '后端收图片像素会拖垮号池且违背截图承诺；AI 回文带 ``` 或多余文字时不能让整条匹配崩掉')
ok('新建分组框填了名字直接点「存起来」也要建组，不能只认回车',
   'function doSaveInto(gid)' in _html
   and 'if (!nm) return doSaveInto(el(\'psGroup\').value);' in _html
   and 'paintSaveGroups(res.group);' in _html,
   '名字被静默丢掉，存进原来那组，用户以为新建没生效')
ok('后端改条目会回传最终所在分组，前端才能说清「已挪到 X」',
   '"group_name": final_g.get("name", "")' in _src_lib,
   '挪完组只回一个 moved_to，界面只能含糊说保存成功')
ok('「未分组」标成临时并排在最后，不当正式货架',
   "isTemp ? '临时' : ''" in _html
   and "g.id === 'g-default' ? '未分组（临时）'" in _html
   and '_gs.filter(function(g){ return g.id !== \'g-default\'; })' in _html,
   '用户以为未分组是正经分组，于是一直往里堆、也不知道能挪走')
ok('存档默认避开未分组，并记住上次存到哪个组',
   "if (want === 'g-default' && mine.length && !saved) want = mine[0].id;" in _html
   and 'iw_lib_save_to' in _html
   and 'libSaveToSet(gid);' in _html,
   '存十次十条全落临时组，刷新后也不记得刚才选过谁')
# 2026-11-30 第十一轮：左栏标题字号 + 改删下放到分组行
ok('左栏两个分组标题不再是 10.5px 的灰字',
   '.plib-side h5{margin:9px 6px 4px;font-size:12px' in _html,
   '「内置系列」「我的分组」是左栏的分区标题，比条目还小就分不出层级')
ok('分组的改 / 删挂在行上，工具条只剩新增一条',
   "ren.textContent = '改'" in _html
   and "del.textContent = '删'" in _html
   and "ops.className = 'plib-g-ops'" in _html
   and 'id="plibRename"' not in _html
   and 'id="plibDrop"' not in _html,
   '右上角一排按钮看不出管的是左栏，还和「新增一条」抢位置')
ok('改 / 删浮在行尾不参与排版，长分组名不会被压成省略号',
   '.plib-g-ops{position:absolute;right:4px' in _html
   and '.plib-g.has-ops:hover>i' in _html,
   '按钮挤进布局流后，名字一长就被压缩截断')
ok('分组改名就地长在那一行里，不飞到工具条',
   "row.replaceChild(inp, main)" in _html
   and '.plib-g-input{flex:1 1 auto' in _html
   and 'function askInline(' not in _html,
   '点分组上的「改」，输入框跑到右上角，视线得横跨整个弹窗')
# 2026-11-30 第三轮：「存起来」按来源分三种，不能一律新增
ok('收藏条目载入时带来源标记，内置和自建分开记',
   "{kind: 'mine', gid: gid, id: it.id" in _html
   and "{kind: 'builtin', series: s.id, flavor: f.id" in _html
   and 'ref: ref || null' in _html,
   '不记来源就分不清「改回原来那条」和「另存一份」')
ok('按钮上先说清楚这一下会做什么：存起来 / 更新这条 / 另存一份',
   "function saveLabel()" in _html
   and "ref.kind === 'mine') return '更新这条'" in _html
   and "ref.kind === 'builtin') return '另存一份'" in _html
   and "el('pgSave').textContent = saveLabel();" in _html
   and "el('pgSave').textContent = '存起来';" in _html,
   '按钮永远写「存起来」，用户不知道是新增还是覆盖')
ok('自己的条目载入后点保存 = 原地更新，不新建副本',
   "if (ref && ref.kind === 'mine'){ saveMine(ref); return; }" in _html
   and "{group: ref.gid, id: ref.id, prompt: prompt, prompt_zh: zhOfItems()}" in _html,
   '改一次多一条，收藏夹很快堆成一串近义条目，还得自己删')
ok('内置条目载入后只能另存，弹窗要写明原件不能改',
   '这是内置系列的成品句，原件不能改，会另存成你的一条新提示词（英文和中文骨架一起存）。' in _html,
   '内置模板被覆盖，四个系列就全废了')
ok('改条目时分组对不上会全局兜底找一次，不莫名其妙报「没这个分组」',
   '没这条，可能已经被删掉了' in _src_lib
   and 'for gg in data["groups"]:' in _src_lib,
   '用户把条目挪过组，载入时记的 gid 就失效了')
ok('大图弹窗加载失败也会自动重取两次，不留在裂图上',
   "img.dataset.try = '0';" in _html
   and 'if (n <= 2 && src)' in _html
   and '这张图没加载出来，关掉重开试试' in _html,
   '大图失败后只剩一个裂图，用户不知道是图没了还是没加载完')
ok('后端在历史记录未落盘时用内存任务兜底出预览 / 成品 / 下载',
   'def _source_image(' in _src_app
   and 'img != f"{job_id}.png"' in _src_app
   and _src_app.count('_source_image(job_id)') >= 3
   and 'def _job_meta(' in _src_app,
   '状态已 done 但历史还没写，这一两秒里的预览请求会 404')
# 2026-11-30：预览栏一进来就写「生成中 / 正在出图…」——根因是 build() 拼提示词时借用了
# S.busy，render() 顺手 paintPv()，于是把「正在出图」焊死在没出图的状态上，且 finally 后不重绘。
# 现在忙碌态只认 S.gen（真在轮询这批 job），拼提示词不影响预览。
ok('预览栏初始不假装在出图，忙碌态只认 S.gen',
   'id="pgPvMeta"></span>' in _html
   and '<div class="pg-cover" id="pgCover"></div>' in _html
   and '.pg-cover:empty::after' in _html
   and 'S.busy ?' not in _html
   and 'cover.textContent = S.gen' in _html
   and 'if (meta) meta.textContent = S.gen' in _html
   and 'S.gen = true' in _html
   and 'S.gen = false' in _html
   and '等待生成' not in _html.split('id="tplPrompt"')[1].split('</template>')[0],
   '拼提示词复用出图状态位，会让预览栏一直挂着「生成中」')
ok('点「生成图片」按钮有转圈动效，且不被禁用态洗白',
   '#pgGen.loading::before' in _html
   and 'animation:iwSpin .68s linear infinite' in _html
   and '#pgGen.loading:disabled{opacity:1;cursor:progress}' in _html
   and '@keyframes pgBreathe' in _html
   and "btn.classList.add('loading')" in _html
   and "btn.classList.remove('loading')" in _html
   and "btn.textContent = '生成中 ' + finished + '/' + ids.length" in _html,
   '点了没反馈，用户会以为没点上')
# 2026-11-30：提示词页页头只露「一键清空 / 停止生图 / 号池」，两个按钮都只作用本页
ok('提示词页页头只留清空·停止·号池·状态，且只作用本页',
   '.head-acts.prompt-mode > :not(#resetAll):not(#stopGen):not(.pool-chip):not(#imageStatusWrap){display:none}' in _html
   and "(work || name === 'copy' || name === 'prompt')" in _html
   and "headActs.classList.toggle('prompt-mode', name === 'prompt')" in _html
   and "if (window.currentNav === 'prompt'){ if (window.iwPromptReset) window.iwPromptReset(); return; }" in _html
   and "if (window.currentNav === 'prompt' && window.iwPromptStop) return window.iwPromptStop();" in _html
   and 'window.iwPromptReset = resetPage;' in _html
   and 'window.iwPromptStop = stopPage;' in _html
   and 'window.iwPromptSync = syncStopBtn;' in _html
   and "if (_sg2 && window.currentNav !== 'prompt')" in _html
   and 'function resetPage(' in _html
   and 'function stopPage(' in _html,
   '两个按钮共用页头，不分流就会清掉别的分组 / 停掉别页的任务')
# 2026-11-30：工坊点图必须走和多图一样的站内大图查看器，不许 window.open 甩到浏览器新标签
ok('工坊点图走站内大图查看器，左右可翻且小预览跟着走',
   'img.onclick = function(){ openBig(S.pvIdx); };' in _html
   and 'window.openViewerFor = function(list, idx, onStep)' in _html
   and "if (cur.url) window.open(cur.url, '_blank', 'noopener');" not in _html
   and "VIEW.kind = 'prompt';" in _html
   and "S.pvIdx = i; paintPv();" in _html
   and "if (VIEW.kind === 'result'){ setCurIndex(VIEW.i); selectResult(VIEW.i); }" in _html
   and "else if (prompt && VIEW.onStep) VIEW.onStep(VIEW.i);" in _html,
   '用浏览器新标签打开大图会丢掉整批图片的翻页和下载')
# 2026-11-29 四轮回归：给 #pagePrompt 写裸 display:flex 会把 hidden 压死
# （[hidden] 是 (0,1,0)，ID 选择器是 (1,0,0)），切到多图后工坊照样显示、把右栏挤成竖条
ok('提示词页的 display 挂 :not([hidden])，切别组不残留',
   '#pagePrompt:not([hidden]){display:flex;flex-direction:column}' in _html
   and '#pagePrompt:not([hidden]){display:block}' in _html
   and '#pagePrompt{padding:12px 14px 16px;overflow:auto;min-height:0}' in _html
   and '.page[hidden]{display:none!important}' in _html,
   '裸 display 写在 #pagePrompt 上会让 hidden 失效')
ok('文案页去掉 AI 热点与推荐话题两张卡',
   "const aihot = left.querySelector('.aihot');\n  if (aihot) aihot.remove();" in _html
   and "const recTopics = $('recTopics');\n  if (recTopics) recTopics.remove();" in _html
   and "const saveHint = left.querySelector('.save-hint > span');\n  if (saveHint) saveHint.remove();" in _html
   and 'if ($(\'recTopics\')) hotPanel.appendChild' not in _html)
# 2026-11-27：文案页左右分栏，草稿箱常驻左栏，点草稿直接载入右侧编辑
ok('文案页草稿箱常驻左栏，点草稿直接载入右侧编辑',
   '.copy-split{display:grid;grid-template-columns:330px minmax(0,1fr);gap:14px;height:100%;align-items:stretch}' in _html
   and "draftsDlg.dataset.inline = '1'; draftsDlg.classList.add('inline-dlg');" in _html
   and 'copySplit.appendChild(draftsDlg);' in _html
   and 'copySplit.appendChild(left);' in _html
   and "if (!$('#draftsDlg').dataset.inline && !$('#draftsDlg').open) $('#draftsDlg').showModal();" in _html
   and "if (!$('#draftsDlg').dataset.inline) $('#draftsDlg').close();\n        else openDrafts();" in _html
   and "if (name === 'copy' && window.openDrafts) openDrafts();" in _html
   and 'if ($(\'#draftsDlg\').dataset.inline) openDrafts();' in _html
   and 'if ($(\'#draftsDlg\').dataset.inline) openDrafts();   // 自动存出新草稿' in _html)
# 2026-11-27 下午：文案页草稿箱标题不折行、两栏等高贴底、生成动效、右上角只清右侧
ok('多图页隐藏更多功能，左侧分组已覆盖历史监控号池',
   '.head-acts.multi-mode #moreMenu{display:none}' in _html
   and "headActs.classList.toggle('multi-mode', name === 'multi');" in _html)
ok('文案页草稿箱标题不折行，两栏等高贴底各自滚动',
   'dialog.inline-dlg#draftsDlg .dlg-head h3{font-size:13px;flex:none;white-space:nowrap}' in _html
   and 'dialog.inline-dlg#draftsDlg #draftHint{display:none}' in _html
   and '#pageCopy{height:calc(100vh - var(--hot-top,69px) - 28px);min-height:0}' in _html
   and 'dialog.inline-dlg#draftsDlg .draft-list{flex:1 1 auto;min-height:0;max-height:none}' in _html
   and '.copy-split .panel.left{min-width:0;min-height:0;height:100%;overflow-y:auto}' in _html
   and 'fitHot();   // 文案页整页高度按页头实测值算，两栏才能贴着窗口底' in _html)
ok('AI 生成文章点下就有转圈动效，任务结束才恢复',
   '#genText.busy{position:relative;padding-left:38px;pointer-events:none;opacity:.88}' in _html
   and '@keyframes iwSpin{to{transform:rotate(360deg)}}' in _html
   and "btn.textContent = '生成中…';" in _html
   and 'await poll(job_id, statusEl, mode, waitTxt);   // 等任务真正结束再收按钮动效' in _html)
# 2026-11-27：文案页一键清空断言并入上方「按分组拆分」一组，旧断言删除
# 2026-11-27：拆成分镜缩小，与 AI 润色 / 复制 / 标题编号同一行
ok('拆成分镜按钮与 AI 生成文章同尺寸并并入底部操作行',
   '<div class="row doc-actions" style="margin-top:8px">' in _html
   and '<button class="btn primary" id="splitToItems" type="button">拆成分镜 →</button>' in _html
   and '<button class="btn ghost" id="polishText">AI 润色</button>' in _html
   and '<button class="btn ghost" id="copyText">复制</button>' in _html
   and '.doc-actions .btn.ghost{border:0;box-shadow:inset 0 0 0 1px var(--line)}' in _html
   and 'class="btn primary full" id="splitToItems"' not in _html)
# 2026-11-27：拆分在文案页发生时 DOM 未挂载，正文不能被压成 2px；scene 同步回填
ok('拆分后正文不被压扁，中层小辅助图自动回填',
   'function fitBody(el){\n  if (!el || !el.isConnected) return;' in _html
   and 'function refitItems(){' in _html
   and "if (name === 'multi' && window.refitItems) refitItems();" in _html
   and _html.count('fillScenes();            //') == 3
   and "window.navTo('multi'); fillScenes(); return;" in _html)
# 2026-11-27：拆成分镜成功就跳多图并同步左侧导航，失败 / 取消不跳
ok('拆成分镜成功即跳多图，左侧分组同步定位',
   _html.count("window.navTo('multi');   // 拆完直接去多图看清单，左侧分组同步定位") == 2
   and "window.navTo('multi');   // 小说拆完一样落到多图，别让用户回到文案页找清单" in _html
   and "window.navTo('multi');   // 清单早就拆好了，直接送过去看，别把人留在文案页" in _html
   and "if (!items.length){ toast('没拆出内容'); return; }" in _html
   and "if (dirty && !confirm('小说会重新拆成 ' + items.length + ' 张卡片，当前清单（含已改过的提示词）会被替换，继续？')) return;" in _html)
# 2026-11-27：换一组之后，多图侧自动拼过的提示词要按新组合重拼，手改的保留
ok('换组合后自动重拼提示词，手改条目保留',
   'async function recomposeAllQuiet(){' in _html
   and 'if (it.hand) return;                                               // 手写的保留' in _html
   and 'state.items[i].hand = true;' in _html
   and 'state.items[i].hand = false;   // 确认覆盖后就是自动拼的版本，换组合要跟着走' in _html
   and 'state.items[i].hand = false;   // 手动重拼确认过覆盖，回到自动版本' in _html
   and 'recomposeAllQuiet();' in _html
   and '提示词（可手改；手改后换组合不自动覆盖这条）' in _html)
# 2026-11-27：画幅 / 情绪设置块初始就挂进 DOM，否则文案页读写草稿会找不到元素
ok('设置块初始挂载，草稿载入不缺元素',
   'wm.appendChild(gen);   // 初始就挂进 DOM' in _html
   and "const rsel = $('#ratio');\n  rsel.value" in _html)

# 2026-11-27：设置弹窗三分组（工作台设置 / 接口配置 / 检查更新），接口配置缓存
ok('设置弹窗三分组：工作台设置 / 接口配置 / 检查更新',
   '<dialog id="settingsDlg">' in _html
   and 'data-set="ws">工作台设置</button>' in _html
   and 'data-set="iface">接口配置</button>' in _html
   and 'data-set="update">检查更新<span class="dot-new" id="setUpdateDot" hidden></span></button>' in _html
   and 'id="setPaneWs"' in _html and 'id="setPaneIface"' in _html and 'id="setPaneUpdate"' in _html
   and '<div class="set-foot"><span id="cfgResult"></span></div>' in _html)
ok('左下角设置打开弹窗而不是切到号池整页（亮红点直达检查更新）',
   "gear.onclick = function(e){" in _html
   and "openSettings(dot && !dot.hidden ? 'update' : 'ws');" in _html
   and 'window.openSettings = openSettings;' in _html
   and "note.onclick = function(){ if (window.openSettings) window.openSettings('update'); else openPanel(); };" in _html
   and 'window.prepUpgradePanel = prepPanel;' in _html
   and 'if (window.prepUpgradePanel) window.prepUpgradePanel();' in _html)
ok('检查更新版本卡每次检查后回填，失败不卡在「检查中…」',
   "if (fromEl) fromEl.textContent = curVer ? 'v' + curVer : '—';" in _html
   and 'if (d && d.current) curVer = d.current;' in _html
   and 'if (d && d.has_new && d.latest) latestVer = d.latest;' in _html
   and 'else if (d && d.current) latestVer = d.current;' in _html
   and "if (!d){ setCheckMsg('检查失败：服务没返回结果，稍后再试'); return; }" in _html
   and "function check(){\n    /* 已经有一轮在飞就别再发请求：状态行由在飞的那轮收尾时更新，不会卡死在「检查中…」 */" in _html
   and 'if (window.prepUpgradePanel) window.prepUpgradePanel();   // 先把当前版本卡填上，不等网络' in _html)

# 2026-11-27：号池分组整页只显示本地号池，接口配置留在设置弹窗
ok('号池分组整页只显示本地号池内容',
   '#configDlg.pool-only .cfg-tabs,#configDlg.pool-only #tabIface,#configDlg.pool-only #cfgFoot{display:none}' in _html
   and "dlg.classList.add('pool-only');   // 号池分组只显示本地号池，不带页签和接口配置" in _html
   and "if (name === 'pool') dlg.classList.remove('pool-only');" in _html
   and "if (window.showCfgTab) showCfgTab('pool');" in _html
   and "if (window.currentNav === 'pool' && window.showCfgTab) showCfgTab('pool');" in _html
   and '#configDlg.pool-only #tabPool{flex:1 1 auto;height:auto}' in _html)
ok('接口配置表单常驻设置弹窗，首次打开才查询',
   'let ifaceLoaded = false;' in _html
   and "if (!ifaceLoaded){\n        ifaceLoaded = true;   // 接口配置只在首次打开时读一次，之后看缓存，点「刷新」才重查\n        window.loadConfigPage();\n      } else if (window.pFocusActive){" in _html
   and '接口配置只在首次打开时读一次，之后看缓存，点「刷新」才重查' in _html
   and "if (window.loadPoolPanel) loadPoolPanel(true);   // 号池整页只需要号池状态，接口配置留给设置弹窗按需加载" in _html
   and '<dialog id="upDlg">' not in _html
   and '#settingsDlg .up-step' in _html
   and '#settingsDlg .up-ver-row' in _html)
ok('打开接口配置默认定位到当前使用中的档案：缓存打开也重置选中并滚动到位，编辑中不打断',
   'window.pFocusActive = function(){' in _html
   and 'if (PROF.mode === \'create\' || PROF.dirty) return;' in _html
   and 'on.scrollIntoView({block:\'nearest\'})' in _html
   and '上次随手点过的项不该在重开时继续顶着选中位误导' in _html,
   '重开弹窗还停在上次随手点的档案上，用户找不到当前用的是哪个')
ok('每次加载档案列表都落回当前使用中：首次/刷新/作废缓存后的回程路径全覆盖，编辑中不打断',
   "if (PROF.mode !== 'create' && !PROF.dirty && PROF.active && pFind(PROF.active)){" in _html
   and 'PROF.sel = PROF.active; PROF.mode = \'view\';' in _html
   and '上次随手点过的项不该在重新加载后继续顶着选中位误导' in _html,
   '作废缓存后的首次加载路径不重置选中，「用这个号池出图」弹窗还停在上次的旧档案上')
ok('单条出图点击即反馈：按钮立刻变「出图中…」并禁用，状态栏同步，任何退出路径都复位',
   'let oneRunning = -1;' in _html
   and 'function setOneGenBtn(i, running){' in _html
   and "(oneRunning === i ? ' disabled' : '')" in _html
   and "oneRunning === i ? '出图中…' : '出图'" in _html
   and 'statusEl.textContent = \'第 \' + (i + 1) + \' 张准备出图…\';' in _html
   and 'oneRunning = -1;\n    setOneGenBtn(i, false);' in _html,
   '点单条出图没反馈，用户以为没点上，反复点导致重复出图')
ok('号池页在线状态行在右列账号上方（与账号额度是同一套数据），不再压在左列管理块顶上',
   '<div class="pool-col pool-right">\n        <!-- 在线状态 + 账号额度是一套数据' in _html
   and 'id="pReload"' in _html
   and _html.index('id="pReload"') < _html.index('id="pAccList"')
   and _html.index('id="pReload"') > _html.index('pool-col pool-right'),
   '在线行与账号列表分在两列，数字对不上还挤占管理区')
ok('第三方接口态左列号池管理整块置灰：密钥/出口代理/导入账号对第三方无意义',
   '.pool-col.pool-left.disabled{opacity:.42;pointer-events:none;filter:grayscale(.5)}' in _html
   and "leftCol.classList.toggle('disabled', st === 'third')" in _html
   and "window.poolSourceState(lastCfgView) === 'third'" in _html,
   '第三方态还摆着可点的导入账号/代理表单，点了也没用还让人误操作')

# 接口配置的 API Key：粘进去只剩一串圆点，用户没法确认粘的是哪把钥匙（2026-11-28 反馈）。
# 现在框下提示写头 6 尾 4 加位数，右边给「显示 / 隐藏」；默认仍是 password，不外露。
ok('API Key 粘完能看头尾，右侧可摊开',
   all(x in _html for x in ('class="pw-eye"', 'function pMaskKey', '将保存 ',
                            ".slice(0, 6) + '***'", 'data-def')),
   '没有头尾和位数，粘错整段也看不出来')
ok('点「显示完整」才载入已存密钥（唯一明文出口）',
   'api_config_profile_key' in _src_app and '/api-key' in _src_html
   and '已载入完整密钥' in _src_html and '绝不回明文' in _src_app,
   '输入框平时只摆掩码，真值只有点「显示完整」时才取；查看态必须仍然只给脱敏值')
ok('API Key 栏独占整行、按钮不压明文（35 位密钥看得清）',
   "pField('API Key','api_key','',{req:true,pw:true,full:true" in _src_html
   and '.prof-f .pw-box{display:flex' in _src_html
   and '.prof-f .pw-box input[type="text"]{font-family:ui-monospace' in _src_html
   and 'position:absolute;right:3px' not in _src_html,
   '两列半宽约 240px 装不下 35 位明文，按钮压在字符上会看不清；改成整行 + 并排按钮 + 等宽字体')
ok('编辑态输入框直接回显掩码，但保存时按留空沿用（掩码不写回配置）',
   'data-mask="1" data-maskval=' in _src_html
   and "n === 'api_key' && e.getAttribute('data-mask') === '1') return ''" in _src_html
   and '显示完整' in _src_html and '已保存的密钥 · 不修改则原样沿用' in _src_html,
   '掩码若被当成真值提交，服务端「非空即覆盖」会把 sk-GDa***wtwh 写进配置，密钥直接毁掉')
ok('编辑档案输入框回显掩码（不是真值、不是空占位符）',
   'const shown = masked ? opt.mask : val' in _src_html
   and "mask:isCreate?'':(d.api_key_masked||'')" in _html
   and 'data-mask="1" data-maskval=' in _src_html,
   '以前输入框是空的只写 sk-... 占位，既不专业也看不出粘的是哪把钥匙；现在直接露头尾掩码')

# ---- 启动过渡态友好提示（升级后拉起时的乱码 + code=0 误报）----
_src_client = (pathlib.Path(app.__file__).resolve().parent.parent / 'client.js').read_text(encoding='utf-8')
ok('Python 后端日志强制 UTF-8 写入，Windows 不再产出 GBK 中文',
   "PYTHONIOENCODING: 'utf-8'" in _host_src and "PYTHONUTF8: '1'" in _host_src,
   '简体中文 Windows 上 Python 默认按 GBK 写 stderr，utf8 读就是满屏菱形问号')
ok('日志尾部按字节解码，UTF-8 出现替换符时回退 GBK 重解',
   'function decodeLogBytes(buf)' in _host_src
   and "new TextDecoder('utf-8')" in _host_src
   and "new TextDecoder('gbk')" in _host_src
   and 'decodeLogBytes(readFileSync(file))' in _host_src
   and "replace(/\\x1b\\[[0-9;]*[A-Za-z]/g" in _host_src,
   '历史日志是 GBK 写的，光改写入端救不了旧文件；读的时候双解码 + 抹控制字符')
ok('code=0 正常退出不当错误，只有非 0 退出与 spawn 异常才记故障',
   "child.once('exit', code => forget(code === 0 ? '' : '工作台进程退出 code=' + code))" in _host_src
   and "child.once('error', error => forget('工作台启动失败：' + error.message))" in _host_src,
   '升级重启必然产生 code=0，写进 lastError 就会被前端渲染成红色故障框')
ok('status 上报 starting 过渡态，供面板区分「正在启动」与「挂了」',
   'starting: Boolean(state.serverChild) && !running && !state.lastServerStart' in _host_src
   and 'status.starting' in _src_client,
   '进程拉起但端口还没通的几秒空窗，需要一个明确信号让前端给友好提示')
ok('面板过渡态用蓝色提示 + 转圈，真故障才红框且日志默认折叠',
   'iw-booting' in _src_client and 'iw-spin' in _src_client
   and "booting ? '工作台正在启动' : '工作台暂时没连上'" in _src_client
   and "const booting = Boolean(status && !status.running && !failure)" in _src_client
   and "h('details', { className: 'iw-log' }" in _src_client
   and "'展开启动日志（排障用）'" in _src_client,
   '以前一张口就是「后端未运行」+ 红框 + 摊开的乱码日志，用户以为程序挂了')
ok('点「立即启动并重试」后不再立刻弹红色「后端仍未就绪」',
   "if (!data.running && action === 'start') setError('')" in _src_client
   and '后端仍未就绪，可查看日志' not in _src_client,
   '启动本来就要一两分钟，点一下就报错是误导')

_src_relax = (ROOT.parent / 'scripts' / 'relax-release-age.mjs').read_text(encoding='utf-8')
_src_install = (ROOT.parent / 'install.mjs').read_text(encoding='utf-8')
ok('按包名安装默认最新版：host 启动时关闭 pnpm 新版本保护期',
   'relaxAll' in _src_host
   and 'minimumReleaseAge: 0' in _src_relax
   and "from 'node:fs'" in _src_relax
   and 'readdirSync' in _src_relax,
   'pnpm 11 会拦下 24 小时内的新版本，按包名安装会退回旧版；host 启动时要关掉它')
ok('按包名安装默认最新版：install.mjs 也写入保护期配置',
   "from './scripts/relax-release-age.mjs'" in _src_install
   and 'relaxAll' in _src_install,
   '手动安装脚本也要生效，否则两条安装路径行为不一致')
ok('关闭保护期是幂等的，只替换 minimumReleaseAge 而不重建整个文件',
   "return 'already'" in _src_relax
   and 'minimumReleaseAge\\s*:' in _src_relax
   and 'writeFileSync' in _src_relax
   and 'minimumReleaseAge: 0\\n' in _src_relax,
   '重复启动不应反复写文件，也不应抹掉 DSH 已有的白名单等配置')

# 2026-11-29：顶栏是一条整体——logo 在最左（图标+全名横排），标题/提示/按钮同栏；
# 侧栏从顶栏下方开始（--hot-top 挂 root），改名同步 logo + 浏览器标签
ok('logo 并入顶栏成整体，侧栏下移到顶栏下方',
   '<header>' in _html
   and _html.index('class="iw-logo"') > _html.index('<header>')
   and _html.index('class="iw-logo"') < _html.index('<div class="iw-head-main">')
   and _html.index('<nav class="rail"') < _html.index('class="iw-logo"')
   and '.iw-logo{flex:none;display:flex;align-items:center;gap:10px;height:48px' in _html
   and 'margin-left:-78px;width:calc(100% + 78px)' in _html
   and '.rail{position:fixed;left:0;top:var(--hot-top,69px)' in _html,
   '顶栏要横跨全宽，logo 在顶栏最左成横排块，侧栏 top 跟顶栏高度走')
ok('--hot-top 同时挂 main 和 root，侧栏能读到顶栏实高',
   "main.style.setProperty('--hot-top', h);" in _html
   and "document.documentElement.style.setProperty('--hot-top', h)" in _html
   and "header.getBoundingClientRect().height" in _html,
   '侧栏在 main 外，只能从 root 读 --hot-top，resize 时也要重算')
ok('logo 名字沿用 #appName，改名同步 logo 与浏览器标签、header 不重复标题',
   '<span id="appName">Bluxe手绘工坊 · 生图工作台</span>' in _html
   and _html.count('id="appName"') == 1
   and "const el = $('#appName'); if (el) el.textContent = n;" in _html
   and 'document.title = n;' in _html
   and '<h1><a class="gh-link"' in _html
   and '<span id="appName">' not in _html.split('<h1>')[1].split('</h1>')[0],
   '改名逻辑读 #appName，logo 移走后不能让改名失效或在 header 重复显示')
ok('顶栏删掉流程小字，公众号标题旁加 GitHub 主页链接',
   '选题和文案 → 拆分镜 → handraw-style 配图' not in _html
   and 'class="sub"' not in _html
   and 'href="https://github.com/guohwa/dsh-plugin-image-workbench"' in _html
   and 'class="gh-repo"' in _html
   and 'header .gh-repo{' in _html,
   '流程小字整行删掉不留空 div；GitHub 链接走标题胶囊样式，四套主题通用')
ok('logo 可点回单图，长名字单行省略不撑破顶栏，移动端顶栏复原',
   "document.querySelector('#railLogo')" in _html
   and "railLogo.onclick = ()=> navTo('single');" in _html
   and 'white-space:nowrap;max-width:300px;overflow:hidden;text-overflow:ellipsis' in _html
   and 'header{margin-left:0;width:100%;flex-wrap:wrap' in _html,
   '横排 logo 长名字要单行省略，小屏顶栏不能留负 margin')
ok('常见宽度顶栏收成一条整体，按钮不换行',
   '@media (max-width:1180px)' in _html
   and 'header{flex-wrap:wrap;row-gap:8px}' in _html
   and _html.count('@media (max-width:1520px)') == 0,
   '加了 logo 后换行断点要下调，1440 宽度下按钮应留在顶栏同一行')
ok('logo 胶囊有可见描边和浅底，颜色走主题变量',
   'border:1px solid var(--line-strong);border-radius:999px' in _html
   and 'background:var(--s1);box-shadow:0 1px 0 var(--line-strong)' in _html
   and "color:var(--ink);white-space:nowrap;max-width:300px" in _html
   and 'header{display:flex;align-items:center;gap:12px;padding:10px 18px' in _html
   and '.iw-logo-mark{width:38px;height:38px;flex:none}' in _html,
   '只靠右侧分隔线看不出胶囊，描边和底色也要跟着四套主题走；加高后顶栏要收内边距，不能把页面顶下去')
ok('DSH 面板顶栏保留小字，不在工作台流程小字处误删',
   "h('div', { className: 'iw-title' },\n            h('small', null, '主体轻量安装 · 运行环境按需准备')" in _src_client
   and _src_client.count("label: () => 'Bluxe手绘工坊 · 生图工作台'") == 1,
   '面板小字与页面流程小字是两处，删页面那处不能连带删面板这处')

# 2026-11-29：按包名全新安装 / 卸载后残留旧版本，都必须能读到正确版本并升级。
# 旧实现只读运行时根 package.json，而宿主只拷 server/，版本成了 unknown，
# api_upgrade 对 unknown 直接 has_new=false，用户永远看不到升级入口。
ok('后端版本兜底：运行时无 package.json 时读已安装包',
   'def _plugin_pkg_dirs()' in _src_app
   and 'def _plugin_version(runtime_dir' in _src_app
   and 'package_dirs if package_dirs is not None else _plugin_pkg_dirs()' in _src_app,
   '全新安装只有 server/ 副本，不能再把版本读成 unknown')
with tempfile.TemporaryDirectory() as _td:
    _rt = pathlib.Path(_td) / 'runtime'
    _srv = _rt / 'server'
    _srv.mkdir(parents=True)
    _pkg = pathlib.Path(_td) / 'pkg'
    _pkg.mkdir()
    (_pkg / 'package.json').write_text(json.dumps({'version': '1.1.132'}), encoding='utf-8')
    _got_fresh = app._plugin_version(runtime_dir=_srv, package_dirs=[_pkg])
    (_rt / 'package.json').write_text(json.dumps({'version': '1.1.121'}), encoding='utf-8')
    _got_stale = app._plugin_version(runtime_dir=_srv, package_dirs=[_pkg])
    (_rt / 'package.json').write_text(json.dumps({'version': '1.1.140'}), encoding='utf-8')
    _got_newer = app._plugin_version(runtime_dir=_srv, package_dirs=[_pkg])
ok('版本兜底实测：新装 / 残留旧版 / 运行时更新三种情况都取对版本',
   _got_fresh == '1.1.132' and _got_stale == '1.1.132' and _got_newer == '1.1.140',
   f'fresh={_got_fresh} stale={_got_stale} newer={_got_newer}')
_latest_ver = json.loads((ROOT / 'changelog.json').read_text(encoding='utf-8'))[0]['version']
ok('任何历史中间版本都能判出有更新',
   all(app._ver_key(v) < app._ver_key(_latest_ver)
       for v in ('1.1.118', '1.1.121', '1.1.124', '1.1.126', '1.1.128', '1.1.130', '1.1.131'))
   and app._ver_key('1.1.9') < app._ver_key('1.1.10'),
   f'以 changelog 顶部 {_latest_ver} 为最新版，数字段按整数比')
ok('宿主把运行时版本对齐到插件包，但保留更新后的运行时版本',
   "copyFileSync(join(PLUGIN_DIR, 'package.json'), join(RUNTIME_DIR, 'package.json'))" in _host_src
   and 'verKey(pkgVer) > verKey(runVer)' in _host_src
   and 'if (verKey(runVer) > verKey(pkgVer))' in _host_src,
   '新装补齐版本，残留旧版升到当前包版本；工作台内升级后的高版本不能被包覆盖')

client.close()
print(f'\n结果：{passed} 通过 / {failed} 失败')
sys.exit(0 if failed == 0 else 1)

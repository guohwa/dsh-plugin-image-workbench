/**
 * DSH Client 插件：把 127.0.0.1:8092 的生图工作台嵌进侧栏面板。
 * 页面本体是 image-local/static/index.html，浏览器直连与插件内看到的是同一个工作台。
 * 号池是工作台自带的进程，所以侧栏只注册这一个面板，不再有独立号池入口。
 */
window.__ModuleLoader__.load({
  id: 'dsh-plugin-image-workbench',
  factory(require) {
    const { createElement: h, useState, useEffect, useCallback } = require('react');
    const PANEL = 'image-workbench';
    const STATUS_API = '/api/image-workbench.status';

    /**
     * DSH 可能被反代在子路径下（fnOS 就是 /app/<id>/）：面板 iframe 必须带同一前缀，
     * 否则同源代理 /wb/ 会落到反代的 SPA 兜底上，iframe 里看到的就不是工作台。
     * 前缀从加载本 bundle 的 <script src>（形如 <前缀>/plugins/<id>/client.js）反推，
     * 根路径部署时是空串；拿不到脚本元素时退回页面自身路径。
     */
    const detectAppBase = () => {
      const strip = p => String(p || '').replace(/\/+$/, '');
      const fromPath = p => {
        const m = /^(.*?)\/plugins\//.exec(String(p || ''));
        return m ? strip(m[1]) : null;
      };
      try {
        const src = document.currentScript && document.currentScript.src;
        if (src) {
          const base = fromPath(new URL(src, document.baseURI || location.href).pathname);
          if (base !== null) return base;
        }
      } catch { /* 不是浏览器环境 */ }
      try {
        for (const el of document.querySelectorAll('script[src]')) {
          const base = fromPath(new URL(el.src, document.baseURI || location.href).pathname);
          if (base !== null) return base;
        }
      } catch { /* 极简 DOM 没有完整查询能力 */ }
      try {
        // fnOS 把 DSH 挂在 /app/<应用名>/ 下：页面可能已经进了子路由，
        // 从路径里直接认前缀，避免 iframe 落到反代的 SPA 兜底上
        const m = /^(\/app\/[^/]+)(?:\/|$)/.exec(String(location.pathname || ''));
        if (m) return strip(m[1]);
      } catch { /* 无 location */ }
      try {
        const p = new URL(document.baseURI || location.href).pathname;
        if (p.endsWith('/')) return strip(p);
      } catch { /* 无 document.baseURI */ }
      return '';
    };
    const APP_BASE = detectAppBase();
    /** 站内根绝对路径补应用前缀；外部 URL、协议相对、blob:/data: 原样返回。 */
    const absAppPath = (u) => {
      const s = String(u == null ? '' : u);
      if (!s || s[0] !== '/' || s[1] === '/') return s;
      if (!APP_BASE || s === APP_BASE || s.indexOf(APP_BASE + '/') === 0) return s;
      return APP_BASE + s;
    };
    /** 面板 iframe 地址：优先宿主挂的同源代理，没有才退回直连端口。 */
    const workbenchUrl = (status) => {
      if (status && status.framePath) return absAppPath(status.framePath);
      return (status && status.url) || 'http://127.0.0.1:8092/';
    };
    const CSS = `
.iw-root{display:flex;flex-direction:column;height:100%;min-height:0;width:100%;background:#e7eaee;color:#1c1e21;font:14px/1.5 "PingFang SC","Microsoft YaHei",system-ui,sans-serif;box-sizing:border-box}
.iw-root *{box-sizing:border-box}
.iw-bar{display:flex;align-items:center;justify-content:flex-start;gap:12px;flex:none;padding:10px 18px;background:#fff;border-bottom:1px solid #dee3e9;flex-wrap:wrap}
.iw-title{display:flex;align-items:center;gap:10px;font-size:14px;font-weight:600;color:#0a1317;flex-wrap:wrap}
.iw-title small{font-weight:400;color:#8595a4;font-size:12px}
.iw-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-left:auto}
.iw-btn{border:1px solid #d7dde5;background:#fff;color:#1c1e21;border-radius:7px;padding:5px 11px;font-size:12px;cursor:pointer;text-decoration:none;font-family:inherit;line-height:1.5}
.iw-btn:hover{border-color:#0064e0;color:#0064e0}
.iw-btn.primary{background:#0064e0;border-color:#0064e0;color:#fff}
.iw-btn.primary:hover{background:#0053bb;color:#fff}
.iw-btn:disabled{opacity:.5;cursor:default}
.iw-chip{display:inline-flex;align-items:center;gap:6px;border-radius:99px;padding:3px 10px;font-size:11px;background:#eef1f5;color:#5d6c7b}
.iw-chip.on{background:#e6f6ec;color:#1d7a3c}
.iw-chip.off{background:#fff0ed;color:#b3402f}
.iw-chip.warn{background:#fff5e2;color:#9a6700}
.iw-dot{width:7px;height:7px;border-radius:50%;background:currentColor}
.iw-frame{flex:1;min-height:0;width:100%;border:0;background:#e7eaee;display:block}
.iw-empty{flex:1;min-height:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;padding:32px;text-align:center;color:#5d6c7b}
.iw-empty h2{margin:0;font-size:18px;color:#1c1e21}
.iw-empty p{margin:0;max-width:560px;font-size:13px;line-height:1.8}
.iw-empty code{background:#dfe4ea;padding:2px 6px;border-radius:4px;font-size:12px}
.iw-error{margin:8px 18px 0;padding:9px 12px;border-radius:7px;background:#fff3ef;border:1px solid #f3cfc4;color:#a13c28;font-size:12px;flex:none}
.iw-empty .iw-why{margin:0;max-width:560px;padding:9px 12px;border-radius:7px;background:#fff3ef;
  border:1px solid #f3cfc4;color:#a13c28;font-size:12.5px;line-height:1.7;text-align:left}
/* 启动/重启过渡态：用中性蓝框，别用红色把它说成故障 */
.iw-empty .iw-booting{margin:0;max-width:560px;padding:10px 14px;border-radius:7px;background:#eef4ff;
  border:1px solid #cddffb;color:#1b4d8f;font-size:13px;line-height:1.8;text-align:left}
.iw-empty .iw-booting .iw-spin{display:inline-block;width:12px;height:12px;margin-right:7px;vertical-align:-2px;
  border:2px solid #bcd4f7;border-top-color:#1b6ed9;border-radius:50%;animation:iw-spin .9s linear infinite}
@keyframes iw-spin{to{transform:rotate(360deg)}}
/* 运行时按需下载：主体已装好，只把缺少的运行时单独列出来，别让面板像报错 */
.iw-empty .iw-runtime{margin:4px 0 0;max-width:560px;padding:14px 16px;border-radius:9px;
  background:#f4f8ff;border:1px solid #cddffb;color:#1b4d8f;font-size:13px;line-height:1.75;text-align:left}
.iw-empty .iw-runtime b{display:block;font-size:14px;color:#123e78;margin-bottom:3px}
.iw-empty .iw-runtime p{margin:0 0 10px;max-width:none;font-size:12.5px;color:#3c6191}
.iw-empty .iw-runtime .iw-bar2{display:flex;align-items:center;gap:9px;flex-wrap:wrap}
.iw-empty .iw-runtime .iw-err2{margin-top:8px;color:#a13c28;font-size:12px;word-break:break-all}
.iw-empty details.iw-log{margin:8px 0 0;max-width:560px;text-align:left;font-size:12px}
.iw-empty details.iw-log summary{cursor:pointer;color:#4a6a8f;user-select:none;line-height:1.7}
.iw-empty .iw-why .iw-tail{margin:6px 0 0;padding:8px;max-height:150px;overflow:auto;background:#fff;
  border:1px solid #f0d8d1;border-radius:5px;color:#6b3a30;font-size:11.5px;line-height:1.55;
  white-space:pre-wrap;word-break:break-all;font-family:ui-monospace,Consolas,monospace}
.iw-note{flex:0 1 auto;min-width:0;max-width:min(420px,38vw);padding:4px 10px;border-radius:7px;
  font-size:12px;line-height:1.55;background:#eef4ff;border:1px solid #cddffb;color:#1b4d8f;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.iw-note.bad{background:#fff3ef;border-color:#f3cfc4;color:#a13c28}
/* 窄一点先把次要的自述说明收起来，优先保证提示条和按钮不换行 */
@media(max-width:1180px){.iw-title small{display:none}}
@media(max-width:820px){.iw-bar{padding:8px 12px}}
`;

    function Button(label, onClick, opts = {}) {
      return h('button', { type: 'button', className: 'iw-btn' + (opts.primary ? ' primary' : ''), onClick, disabled: !!opts.disabled, ...(opts.extra || {}) }, label);
    }

    function Workbench() {
      const [status, setStatus] = useState(null);
      const [error, setError] = useState('');
      const [notice, setNotice] = useState(null);
      const [busy, setBusy] = useState('');
      const [nonce, setNonce] = useState(0);

      // silent=true 用于自动轮询：不点亮按钮的「检查中…」，免得每几秒闪一次
      const call = useCallback(async (action, opts = {}) => {
        if (!opts.silent) setBusy(action || '刷新');
        setError('');
        try {
          const response = action
            ? await fetch(STATUS_API, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action }) })
            : await fetch(STATUS_API, { cache: 'no-store' });
          if (!response.ok) throw new Error('宿主接口返回 HTTP ' + response.status);
          const data = await response.json();
          setStatus(data);
          if (data.running && action === 'start') setNonce(n => n + 1);
          // 点了「启动」但后端还没通：多半是还在初始化，不算错误，别弹红色报错吓人。
          // 真正启动失败会有 lastError，由下面的过渡态/故障态分支显示。
          if (!data.running && action === 'start') setError('');

          // 每个动作都要能看见结果：以前点了像没反应，就是因为什么都不回显
          // 文案压短，完整信息放 hint（渲染成 title），否则窄一点就把按钮挤到第二行
          if (action === 'open') {
            const done = data.lastAction || {};
            setNotice(done.ok
              ? { ok: true, text: '已用系统浏览器打开', hint: '已在系统默认浏览器打开 ' + (data.url || '') }
              : { ok: false, text: '打开浏览器失败', hint: '原因：' + (done.error || '未知') + '。也可以手动访问 ' + (data.url || '') });
          } else if (action === 'refresh') {
            setNotice(data.running
              ? { ok: true, text: '后端正常 · 端口 ' + (data.port || 8092), hint: '已检查：工作台后端在跑，端口正常响应' }
              : { ok: false, text: '端口 ' + (data.port || 8092) + ' 无响应', hint: '已检查：后端没在跑，点「启动后端」' });
          }
        } catch (e) {
          setError(e.message || '状态查询失败');
        } finally {
          setBusy('');
        }
      }, []);

      // 提示条自动消失，避免一直占着页面顶部
      useEffect(() => {
        if (!notice) return undefined;
        const timer = setTimeout(() => setNotice(null), notice.ok ? 6000 : 10000);
        return () => clearTimeout(timer);
      }, [notice]);

      const copyUrl = useCallback(async () => {
        let url = workbenchUrl(status);
        try { url = new URL(url, location.href).toString(); } catch { /* 手工拼的地址照原样复制 */ }
        try {
          await navigator.clipboard.writeText(url);
          setNotice({ ok: true, text: '地址已复制', hint: '已复制到剪贴板，可直接粘到浏览器打开：' + url });
        } catch {
          setNotice({ ok: false, text: '复制失败', hint: '复制被环境拦下了，手动复制这个地址：' + url });
        }
      }, [status]);

      // 不做定时轮询：iframe 一旦重载，正在编辑的工程会被打断。
      useEffect(() => { call(); }, [call]);

      // 后端没起来时（首次装环境、刚被拉起）轻量轮询，起来就自动切成 iframe。
      // 只在没有 iframe 的时候轮询，所以不会打断正在编辑的内容；最多盯 2 分钟。
      useEffect(() => {
        if (Boolean(status?.running)) return undefined;
        let tick = 0;
        const timer = setInterval(() => {
          tick += 1;
          if (tick > 40) { clearInterval(timer); return; }
          void call();
        }, 3000);
        return () => clearInterval(timer);
      }, [status?.running, call]);

      // 后端在跑但号池没读到（读取中 / 未就绪）时，每 5 秒静默自动重查，就绪即停；
      // 其余情况不自动刷，「刷新状态」只做用户主动点击的那一次
      useEffect(() => {
        if (!status?.running || status?.pool?.online) return undefined;
        const timer = setInterval(() => { void call(null, { silent: true }); }, 5000);
        return () => clearInterval(timer);
      }, [status?.running, status?.pool?.online, call]);

      // 后端起不来时，把真实原因复制出来，不用让用户去翻日志文件
      const copyDiag = useCallback(async () => {
        const d = {
          time: new Date().toISOString(),
          running: status?.running, port: status?.port,
          serverDir: status?.serverDir, python: status?.python,
          venv: status?.venv, lastError: status?.lastError,
          watchdog: status?.watchdog, log: status?.log,
        };
        try {
          await navigator.clipboard.writeText(JSON.stringify(d, null, 2));
          setNotice({ ok: true, text: '诊断信息已复制', hint: '已复制到剪贴板，可直接发给作者' });
        } catch {
          setNotice({ ok: false, text: '复制失败', hint: JSON.stringify(d) });
        }
      }, [status]);

      const running = Boolean(status?.running);
      // 主体已装好但缺运行时：单独给下载卡片，不当成插件故障
      const needRuntime = Boolean(status?.runtime?.needDownload);
      // 过渡态判定：只有明确的错误文案才算故障。code=0 的正常退出、正在拉起、
      // 首次初始化环境都归为「启动中」，给友好提示而不是红色故障框。
      const failure = status && !status.running
        ? (status.lastError || (status.venv?.error ? (status.venv.message || status.venv.error) : ''))
        : '';
      // 只要没有明确故障，后端没在跑就一律算「启动中/准备中」（含进程刚退出的空窗期），
      // 这样升级重启的每几秒空窗不会再闪一个吓人的故障页。
      // status.starting 是后端精确报的「进程已拉起、端口还没通」，用它决定转圈文案。
      const booting = Boolean(status && !status.running && !failure);
      const reallyStarting = Boolean(status?.starting);
      const appUrl = workbenchUrl(status);
      const guard = status?.watchdog;
      const guardText = !status ? '检查中'
        : !guard ? '守护未加载 · 需重启 DSH'
          : !guard.enabled ? '守护已关闭'
            : '守护已开' + (guard.restarts ? ' · 已自动拉起 ' + guard.restarts + ' 次' : '')
              + (guard.consecutiveFailures ? ' · 拉起失败 ' + guard.consecutiveFailures + ' 次' : '');
      const guardClass = !status ? '' : !guard ? 'warn' : guard.enabled && !guard.consecutiveFailures ? 'on' : 'off';
      // 号池是工作台自带的第二个进程，状态由后端上报；不再有独立号池插件
      const bp = status?.pool;
      const poolText = !status ? '' : !bp ? '内置号池读取中 · 自动重试'
        : bp.online ? `内置号池 ${bp.active}/${bp.total} · 剩 ${bp.quota} 次`
          : '内置号池未就绪 · 自动重试';
      const poolClass = !bp ? 'warn' : bp.online ? 'on' : 'off';

      return h('div', { className: 'iw-root' },
        h('style', null, CSS),
        h('header', { className: 'iw-bar' },
          h('div', { className: 'iw-title' },
            'Bluxe手绘工坊 · 生图工作台',
            h('small', null, '主体轻量安装 · 运行环境按需准备'),
            h('span', { className: 'iw-chip ' + guardClass, title: '后端端口掉线时由 DSH 宿主自动拉起；修改插件后需重启 DSH 才会加载新代码' },
              h('span', { className: 'iw-dot' }), guardText),
            h('span', { className: 'iw-chip ' + poolClass, title: '内置号池随插件自带；第三方号池可直接在设置里填接口。没有内置号池运行时不影响工作台启动' },
              h('span', { className: 'iw-dot' }), poolText)),
          // 提示放在标题右侧、按钮左侧这条空档里，不额外占一行高度
          notice && h('div', { className: 'iw-note' + (notice.ok ? '' : ' bad'), role: 'status', title: notice.hint || notice.text }, notice.text),
          h('div', { className: 'iw-actions' },
            Button(busy === 'refresh' ? '检查中…' : '刷新状态', () => call('refresh'), { disabled: !!busy }),
            // 只有在没跑的时候才给「启动后端」，跑着的时候这个按钮点了也没意义
            !running && Button(busy === 'start' ? '启动中…' : '启动后端', () => call('start'), { disabled: !!busy, primary: true }),
            Button(busy === 'open' ? '正在打开…' : '用系统浏览器打开', () => call('open'), { disabled: !!busy }),
            // 原来的「新窗口打开」是 <a target="_blank">，DSH 里既开不了新窗口又会静默失败，换成复制地址
            Button('复制地址', copyUrl))),
        error && h('div', { className: 'iw-error', role: 'alert' }, error),
        running
          ? h('iframe', {
              key: 'frame-' + nonce,
              className: 'iw-frame',
              src: appUrl + (appUrl.includes('?') ? '&' : '?') + 'dsh=' + nonce,
              title: '生图工作台（图文 / 摄影）',
              allow: 'clipboard-read; clipboard-write; fullscreen',
            })
          : h('div', { className: 'iw-empty' },
              h('h2', null, !status ? '正在连接工作台' : booting ? '工作台正在启动' : '工作台暂时没连上'),
              h('p', null,
                booting
                  ? '工作台正在本机启动，第一次或刚升级完需要初始化，一般一两分钟。页面会自动刷新，不用手动操作。'
                  : '插件会拉起本机工作台（uvicorn，端口 ' + String(status?.port || 8092) + '）。可点「立即启动并重试」，或用系统浏览器直接访问。'),
              status?.serverDir && !booting && h('p', null, '后端目录：', h('code', null, status.serverDir)),
              // 缺运行时优先展示下载卡片；真错误才用红框；启动/重启过渡态一律中性蓝框
              needRuntime
                ? h('div', { className: 'iw-runtime' },
                    h('b', null, '首次使用需下载运行环境'),
                    h('p', null, '工作台主体已经装好。运行环境约 12 MB，只下载一次；装好后会自动继续初始化，不用再管。'),
                    h('div', { className: 'iw-bar2' },
                      Button(busy === 'install-runtime'
                        ? '下载中 ' + (status?.runtime?.progress || 0) + '%'
                        : status?.runtime?.downloading ? '下载中…' : '下载并安装',
                        () => call('install-runtime'),
                        { primary: true, disabled: !!busy || Boolean(status?.runtime?.downloading) }),
                      h('span', null, '已有 Python 3.10+ 的机器不需要下载，会自动用系统环境。')),
                    status?.runtime?.error
                      ? h('div', { className: 'iw-err2' }, '上次下载失败：' + status.runtime.error)
                      : null)
                : failure
                ? h('div', { className: 'iw-why' },
                    h('div', null, '原因：' + failure),
                    status?.backendTail
                      ? h('details', { className: 'iw-log' },
                          h('summary', null, '展开启动日志（排障用）'),
                          h('pre', { className: 'iw-tail' }, status.backendTail))
                      : null)
                : booting
                  ? h('div', { className: 'iw-booting' },
                      h('span', { className: 'iw-spin' }),
                      status.venv?.tried && !status.venv?.ready
                        ? '正在初始化运行环境（首次启动约 1 分钟），装好后这里会自动刷新。'
                        : reallyStarting
                          ? '正在拉起工作台服务，稍等片刻即可自动进入。'
                          : '工作台准备就绪中，马上就好。')
                  : null,
              h('div', { style: { display: 'flex', gap: '8px', flexWrap: 'wrap', marginTop: '4px' } },
                Button(busy ? '正在处理' : '立即启动并重试', () => call('start'), { primary: true, disabled: !!busy }),
                Button('复制诊断信息', copyDiag),
                status?.venv?.log && h('span', {
                  style: { fontSize: '12px', color: '#6b7280', alignSelf: 'center' },
                  title: status.venv.log,
                }, '日志：' + status.venv.log)),
            ),
      );
    }

    function HeaderIcon({ size = 20 }) {
      return h('svg', { width: size, height: size, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 1.7, 'aria-hidden': true },
        h('rect', { x: 3, y: 3, width: 18, height: 18, rx: 2 }),
        h('circle', { cx: 9, cy: 9, r: 2.2 }),
        h('path', { d: 'M21 15l-5-5L5 21' }));
    }

    function apply(ctx) {
      const slots = ctx?.slots;
      if (!slots?.inject) return;
      const register = () => {
        const disposers = [];
        disposers.push(slots.inject('sidebar.panellist', () => slots.register(
          { name: 'sidebar.panellist', id: PANEL, order: 73, label: () => 'Bluxe手绘工坊 · 生图工作台' },
          HeaderIcon)));
        disposers.push(slots.inject('main', () => slots.register(
          { name: 'main', key: PANEL },
          Workbench)));
        return () => { for (const fn of disposers.reverse()) if (typeof fn === 'function') fn(); };
      };
      if (typeof ctx.effect === 'function') ctx.effect(register, 'image-workbench: panel registrations');
      else register();
    }

    return { name: PANEL, inject: ['slots'], apply };
  },
});

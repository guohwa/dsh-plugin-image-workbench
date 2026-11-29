/**
 * 把生图工作台（默认 127.0.0.1:8092）挂到 DSH 自己的 HTTP 源下。
 *
 * 为什么需要：fnOS 把 DSH 反代在 `/app/<app>/` 子路径下，页面是 https；
 * 而工作台只监听本机回环。浏览器里 iframe 写 127.0.0.1:8092 指向用户自己的电脑，
 * https 页面再嵌 http iframe 还会被混合内容拦掉。把请求经 DSH 宿主转一道之后，
 * iframe 变成同源同协议的 `<前缀>/wb/`，局域网、反代、远程都能用，
 * 也不需要把 8092 暴露到网络上。
 *
 * 转发时把 HTML 里的根绝对路径（'/api/…'、'/img/…'）改成文档相对路径，
 * 这样页面挂在前缀下也能正确请求；JSON / 图片 / 流式响应原样透传。
 */
import http from 'node:http';

export const PROXY_PATH = '/wb';

/** 需要从「根绝对」改成「文档相对」的路径前缀。 */
const ROOT_PATHS = /(['"`])\/(api|img|refs|files|health|access)(?=[/'"?`])/g;

const HOP_BY_HOP = ['connection', 'keep-alive', 'transfer-encoding', 'upgrade',
                    'proxy-connection', 'te', 'trailer'];
const FRAME_BLOCKERS = ['x-frame-options', 'content-security-policy',
                        'content-security-policy-report-only'];

/** 文本里的站内根绝对路径 → 文档相对路径（HTML 与 JSON 都要改）。 */
export function rewriteText(text) {
  return String(text).replace(ROOT_PATHS, '$1$2');
}

/** 静态页面里的根绝对路径 → 相对路径（页面本身可能被挂在任意前缀下）。 */
export function rewriteHtml(html) {
  let out = rewriteText(html);
  // fnOS 网关还会给经过它的 HTML 塞一条 <base href="<网关前缀>/">，那会把我们的
  // 相对路径指到 DSH 根上（丢掉 /wb）。这里先放一条自己的 <base href=".">：
  // 网关只在没有 base 或 base 恰为 "./" 时才替换，所以不会被它覆盖掉。
  out = out.replace(/<base\b[^>]*>/gi, '');
  // 兜底脚本：万一网关把 base 换成了它自己的前缀，这里在解析期再钉一次，
  // 保证相对路径始终相对本页目录（/wb/）解析。
  const guard = "<script>try{var b=document.querySelector('base');"
    + "if(!b){b=document.createElement('base');document.head.insertBefore(b,document.head.firstChild);}"
    + "b.href=new URL('.',location.href).href;}catch(e){}</script>";
  const base = '<base href=".">' + guard;
  out = /<head\b[^>]*>/i.test(out)
    ? out.replace(/(<head\b[^>]*>)/i, '$1' + base)
    : base + out;
  return out;
}

function cleanHeaders(headers) {
  const out = { ...headers };
  for (const k of HOP_BY_HOP) delete out[k];
  for (const k of FRAME_BLOCKERS) delete out[k];
  return out;
}

/**
 * 生成 DSH `webServer.register({ kind: 'prefix', path: PROXY_PATH })` 用的处理器。
 * 处理器拿到的是 DSH 源上的原始 req/res，url 形如 `/wb/api/catalog?x=1`。
 */
export function createWorkbenchProxy({ port = 8092, host = '127.0.0.1',
                                      path = PROXY_PATH } = {}) {
  const prefix = path.endsWith('/') ? path.slice(0, -1) : path;

  return function workbenchProxy(req, res) {
    const raw = String(req.url || '/');
    const q = raw.indexOf('?');
    const pathname = q === -1 ? raw : raw.slice(0, q);
    const search = q === -1 ? '' : raw.slice(q);

    if (pathname === prefix) {
      res.writeHead(308, { Location: prefix + '/' + search });
      res.end();
      return;
    }
    if (!pathname.startsWith(prefix + '/')) {
      res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('not found');
      return;
    }

    const target = pathname.slice(prefix.length) + search;
    const headers = cleanHeaders(req.headers);
    // 后端开了 uvicorn 的 proxy-headers，会把 X-Forwarded-For 当成真实客户端；
    // 这里是本机回环转发，必须清掉这些头并打上自己的标记，否则后端会把
    // 远程客户端当成本地直连的来源，回环守卫会误伤面板请求。
    for (const h of ['x-forwarded-for', 'x-forwarded-host', 'x-forwarded-proto',
                     'x-forwarded-port', 'x-real-ip', 'forwarded', 'cf-connecting-ip']) {
      delete headers[h];
    }
    headers['x-wb-proxy'] = '1';
    headers.host = host + ':' + port;
    // HTML 要在本地改写，上游一旦 gzip 就没法按文本处理；统一要 identity
    headers['accept-encoding'] = 'identity';

    const upstream = http.request({ host, port, method: req.method, path: target, headers },
      (up) => {
        const out = cleanHeaders(up.headers);
        const location = out.location;
        // 后端自己发的跳转（如 /access?expired=1）要留在前缀里
        if (typeof location === 'string' && location.startsWith('/')
            && !location.startsWith(prefix + '/') && location !== prefix) {
          out.location = prefix + location;
        }
        const type = String(up.headers['content-type'] || '');
        // 接口返回里也带根绝对地址（如 /files/…、/api/history/…/thumb），
        // 页面挂在 /wb/ 下时必须一并改成相对地址，否则图片全 404
        if (/application\/(?:[\w.+-]+\+)?json/i.test(type)) {
          const chunks = [];
          up.on('data', (chunk) => chunks.push(chunk));
          up.on('end', () => {
            const body = Buffer.from(rewriteText(Buffer.concat(chunks).toString('utf8')), 'utf8');
            delete out['content-encoding'];
            out['content-length'] = String(body.length);
            res.writeHead(up.statusCode || 502, out);
            res.end(body);
          });
          return;
        }
        if (/text\/html/i.test(type)) {
          const chunks = [];
          up.on('data', (chunk) => chunks.push(chunk));
          up.on('end', () => {
            try {
              const body = Buffer.from(rewriteHtml(Buffer.concat(chunks).toString('utf8')), 'utf8');
              delete out['content-encoding'];
              out['content-length'] = String(body.length);
              res.writeHead(up.statusCode || 502, out);
              res.end(body);
            } catch (error) {
              if (!res.headersSent) res.writeHead(502, { 'Content-Type': 'text/plain; charset=utf-8' });
              res.end('工作台页面改写失败：' + error.message);
            }
          });
          return;
        }
        delete out['content-encoding'];
        res.writeHead(up.statusCode || 502, out);
        up.pipe(res);
      });

    upstream.on('error', (error) => {
      if (!res.headersSent) {
        res.writeHead(502, { 'Content-Type': 'text/plain; charset=utf-8' });
      }
      res.end('工作台后端 127.0.0.1:' + port + ' 不可达：' + error.message);
    });

    req.pipe(upstream);
  };
}
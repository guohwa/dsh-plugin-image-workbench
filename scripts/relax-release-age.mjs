/**
 * 让 DSH 这个 profile 里的 pnpm 默认装最新版。
 *
 * 背景：DSH 用 pnpm 11 的 `pnpm add <包名>` 安装插件。pnpm 11 默认开了
 * `minimumReleaseAge`（约 24 小时），刚发布的版本会被判为「太新」而跳过，
 * 于是按包名安装时装到上一个旧版；DSH 市场安装甚至会因为 `expected`
 * 校验不通过而回滚，表现为「一直在安装」。关掉保护期后，裸包名安装就能
 * 拿到 npm 的 latest，显式指定 `@版本号` 仍然照常生效。
 *
 * 只写一个字段：`minimumReleaseAge: 0`。不动已有白名单、nodeLinker、
 * allowBuilds 等其他配置；文件不存在就不创建（全新 profile 由 DSH 自己生成）。
 * 幂等：已经是 0 时一个字节都不写。失败只记录，不影响插件启动。
 */
import { existsSync, readFileSync, readdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { homedir } from 'node:os';

/** 所有可能的 profile 目录：默认 ~/.dsh/profiles/*，也认 DSH_HOME。 */
export function profileDirs() {
  const home = process.env.DSH_HOME || join(homedir(), '.dsh');
  const base = join(home, 'profiles');
  const out = [];
  try {
    if (existsSync(base)) {
      for (const name of readdirSync(base)) {
        const dir = join(base, name);
        if (existsSync(join(dir, 'package.json'))) out.push(dir);
      }
    }
  } catch { /* 没有 profile 目录就算了 */ }
  return out;
}

/**
 * 把一个 profile 的 pnpm-workspace.yaml 设成允许装最新版。
 * @returns {'ok'|'already'|'skip'|'fail'}
 */
export function relaxOne(dir, log = () => {}) {
  const file = join(dir, 'pnpm-workspace.yaml');
  if (!existsSync(file)) { log('无 pnpm-workspace.yaml，跳过：' + file); return 'skip'; }
  let text;
  try { text = readFileSync(file, 'utf8'); }
  catch (e) { log('读 pnpm-workspace.yaml 失败：' + e.message); return 'fail'; }

  // 已有顶层 minimumReleaseAge: 0（允许前面空格，允许 0/minutes 写法里的 0）
  if (/^\s*minimumReleaseAge\s*:\s*0\s*(?:#.*)?$/m.test(text)) return 'already';

  let next = text;
  if (/^\s*minimumReleaseAge\s*:/m.test(next)) {
    // 已有别的值：替换成 0，保留行尾注释与换行风格
    next = next.replace(/^([ \t]*)minimumReleaseAge\s*:\s*[^\r\n#]*(#[^\r\n]*)?/m, '$1minimumReleaseAge: 0$2');
  } else if (/^\s*packages\s*:/m.test(next)) {
    // 插到 packages 段之后、其他段之前的空白处，减少对其他字段的干扰
    next = next.replace(/^([\s\S]*?)(^\s{2,}-[^\r\n]*[\r\n]?)+/m,
      (all) => all + (/[\r\n]$/.test(all) ? '' : '\n') + 'minimumReleaseAge: 0\n');
  } else {
    next = (text && !/[\r\n]$/.test(text) ? text + '\n' : text) + 'minimumReleaseAge: 0\n';
  }
  if (next === text) return 'already';

  try {
    writeFileSync(file, next, 'utf8');
    log('已关闭新版本保护期：' + file);
  } catch (e) {
    log('写 pnpm-workspace.yaml 失败：' + e.message);
    return 'fail';
  }
  return next.includes('minimumReleaseAge: 0') ? 'ok' : 'fail';
}

/** 对所有已存在的 profile 生效；返回简报，供调用方写日志。 */
export function relaxAll(log = () => {}) {
  const dirs = profileDirs();
  const done = { changed: 0, already: 0, skip: 0, fail: 0, dirs: dirs.length };
  for (const dir of dirs) {
    const r = relaxOne(dir, log);
    if (r === 'ok') done.changed++;
    else if (r === 'already') done.already++;
    else if (r === 'skip') done.skip++;
    else done.fail++;
  }
  return done;
}

/** 命令行入口：node scripts/relax-release-age.mjs */
import { fileURLToPath } from 'node:url';
import { resolve } from 'node:path';
if (process.argv[1] && resolve(process.argv[1]) === resolve(fileURLToPath(import.meta.url))) {
  const r = relaxAll(m => console.log(m));
  console.log(`处理完成：${r.dirs} 个 profile，改动 ${r.changed}，已是目标 ${r.already}，跳过 ${r.skip}，失败 ${r.fail}`);
}

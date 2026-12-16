'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createHash } = require('node:crypto');

const home = path.resolve(process.env.GROK_HOME || path.join(os.homedir(), '.grok'));
const dir = process.env.GROK_PLUGIN_SESSION_DIR;
const file = dir && path.join(dir, 'hindsight.json');

// 钩子与 MCP 使用宿主提供的会话 ID 配对，文件名不包含用户输入。
const hash = value => createHash('sha256').update(value).digest('hex');
const pendingFile = sessionId => path.join(home, 'hindsight-pending', `${hash(sessionId)}.json`);

// 连接信息和全局总开关每次从用户配置读取，MCP 不缓存密钥。
function configuration() {
  return JSON.parse(fs.readFileSync(path.join(home, 'hindsight.json'), 'utf8'));
}

// 会话只覆盖三项开关，已有配置默认允许同库跨项目检索。
function settings() {
  const config = configuration();
  const overrides = file && fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, 'utf8')) : {};
  return {
    config, overrides,
    recall: overrides.recall ?? (config.autoRecall !== false),
    retain: overrides.retain ?? (config.autoRetain !== false),
    cross: overrides.cross ?? (config.crossProject?.enabled !== false),
  };
}

// 原子替换，钩子只能读到完整的旧值或新值。
function save({ recall, retain, cross }) {
  const temp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(temp, JSON.stringify({ recall, retain, cross }), { mode: 0o600 });
  fs.renameSync(temp, file);
}

// 仅允许显式状态查询读取库配置，禁止重定向转送凭据或会话内容。
async function request(config, route, payload) {
  const base = config.apiUrl.replace(/\/+$/, '');
  const bank = encodeURIComponent(config.bankId || 'coding');
  // 服务冷启动后的首次向量检索可能超过 3 秒；状态检查和异步保存沿用短超时。
  const timeoutMs = route === '/memories/recall' ? 5000 : 2500;
  const res = await fetch(`${base}/v1/default/banks/${bank}${route}`, {
    method: payload ? 'POST' : 'GET', redirect: 'error', signal: AbortSignal.timeout(timeoutMs),
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${config.apiKey}` },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

module.exports = { hash, pendingFile, configuration, settings, save, request };

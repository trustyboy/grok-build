'use strict';

const fs = require('node:fs');
const { settings, save, request } = require('../session.cjs');
const { deviceName } = require('../recall.cjs');

const usage = '用法：/hindsight [on|off|status] 或 /hindsight <recall|retain|cross> <on|off>';
const label = enabled => enabled ? '开启' : '关闭';

// 召回暂停时保留跨项目偏好，恢复召回后继续使用。
function summary(recall, retain, cross, config) {
  const mode = !cross ? '关闭' : !recall ? '暂停（召回已关闭）'
    : config.crossProject?.autoRecall === false ? '开启（仅主动搜索）' : '开启';
  return `当前会话：召回${label(recall)}，保存${label(retain)}，跨项目${mode}。`;
}

// 只返回连接结果，不显示服务响应、地址或凭据。
async function connection(config) {
  try {
    await request(config, '/config');
    return '正常';
  } catch (error) {
    if (/^HTTP \d+$/.test(error.message)) return `失败（${error.message}）`;
    return error.name === 'TimeoutError' ? '超时' : '失败';
  }
}

// 单项开关保留其余设置，总开关暂停或恢复召回和保存。
async function main() {
  const event = JSON.parse(fs.readFileSync(0, 'utf8'));
  const args = event.arguments.trim().toLowerCase().replace(/\s+/g, ' ');
  if (args && !/^(?:status|(?:(?:recall|retain|cross) )?(?:on|off))$/.test(args)) return usage;
  const { config, overrides, recall, retain, cross } = settings();
  const identity = `Hindsight · 记忆库：${config.bankId || 'coding'} · 当前设备：${deviceName(config)}`;
  if (config.enabled === false) return `${identity} · 全局已禁用，召回、保存和跨项目检索均关闭，连接未检查。`;
  if (!config.apiUrl || !config.apiKey) return 'Hindsight：请在 hindsight.json 中填写 apiUrl 和 apiKey。';
  if (args === 'status') {
    return `${identity} · 连接：${await connection(config)}\n${summary(recall, retain, cross, config)}召回开关控制自动召回和主动搜索，保存开关控制自动保存和模型写入。`;
  }
  if (!process.env.GROK_PLUGIN_SESSION_DIR) return 'Hindsight：当前会话目录不可用。';
  const [action, value] = args.split(' ');
  if (value) {
    overrides[action] = value === 'on';
  } else {
    const enabled = action ? action === 'on' : !(recall || retain);
    overrides.recall = overrides.retain = enabled;
  }
  save(overrides);
  const state = summary(overrides.recall ?? recall, overrides.retain ?? retain, overrides.cross ?? cross, config);
  return `Hindsight · ${state}下一轮生效。`;
}

main().then(text => process.stdout.write(text)).catch(() => {
  process.stdout.write('Hindsight：请检查 hindsight.json 配置和会话目录权限。');
});

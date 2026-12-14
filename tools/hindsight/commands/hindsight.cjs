'use strict';

const fs = require('node:fs');
const { settings, save, request } = require('../session.cjs');

const usage = '用法：/hindsight [on|off|status] 或 /hindsight <recall|retain> <on|off>';
const label = enabled => enabled ? '开启' : '关闭';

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

// 单独修改一项时，另一项继续沿用已有覆盖或用户配置。
async function main() {
  const event = JSON.parse(fs.readFileSync(0, 'utf8'));
  const args = event.arguments.trim().toLowerCase().replace(/\s+/g, ' ');
  if (args && !/^(?:status|(?:(?:recall|retain) )?(?:on|off))$/.test(args)) return usage;
  const { config, overrides, recall, retain } = settings();
  const bank = config.bankId || 'coding';
  if (config.enabled === false) return `Hindsight · 记忆库：${bank} · 全局已禁用，召回和保存均关闭，连接未检查。`;
  if (!config.apiUrl || !config.apiKey) return 'Hindsight：请在 hindsight.json 中填写 apiUrl 和 apiKey。';
  if (args === 'status') {
    return `Hindsight · 记忆库：${bank} · 连接：${await connection(config)}\n当前会话：召回${label(recall)}，保存${label(retain)}。`;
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
  return `Hindsight · 当前会话：召回${label(overrides.recall ?? recall)}，保存${label(overrides.retain ?? retain)}。下一轮生效。`;
}

main().then(text => process.stdout.write(text)).catch(() => {
  process.stdout.write('Hindsight：请检查 hindsight.json 配置和会话目录权限。');
});

'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { settings, request, pendingFile, hash } = require('../session.cjs');
const { clean, deviceName, deviceTag, recall } = require('../recall.cjs');
const { execFileSync } = require('node:child_process');

// 仓库使用去掉协议和用户信息的远端标识，兼容 SSH、HTTPS 和不同机器的克隆。
function projectInfo(root) {
  let identity = path.resolve(root);
  try {
    const remote = execFileSync('git', ['-C', root, 'config', '--get', 'remote.origin.url'], {
      encoding: 'utf8', timeout: 500, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'],
    }).trim();
    if (remote) {
      identity = remote.replace(/^[\w+.-]+:\/\//, '').replace(/^[^/]*@/, '')
        .replace(/^([^/:]+):(?=[^/\d])/, '$1/').replace(/[?#].*$/, '').replace(/\/$/, '').replace(/\.git$/, '');
    }
  } catch { /* 无远端时按工作区绝对路径隔离。 */ }
  // 名称仅用于显示来源，项目身份继续使用原有哈希，不发送路径或仓库地址。
  return { tag: `project:${hash(identity).slice(0, 24)}`, name: clean(path.basename(identity)).slice(0, 80) };
}

// 只读取本轮新增的有限字节，工具名去重；不转发参数、文件内容和工具结果。
function toolNames(file, start) {
  if (!file || start == null) return [];
  const names = new Set();
  let fd;
  try {
    fd = fs.openSync(file, 'r');
    const length = Math.min(1024 * 1024, fs.fstatSync(fd).size - start);
    if (length <= 0) return [];
    const data = Buffer.alloc(length);
    fs.readSync(fd, data, 0, length, start);
    for (const line of data.toString('utf8').split('\n')) {
      if (!line.includes('"tool_calls"')) continue;
      try {
        const entry = JSON.parse(line);
        if (entry.type !== 'assistant') continue;
        for (const call of entry.tool_calls || []) {
          if (typeof call.name === 'string' && /^[\w.-]{1,96}$/.test(call.name)) names.add(call.name);
        }
      } catch { /* 跳过尚未完整写入的行。 */ }
    }
  } catch { /* 会话未开启本地持久化时仍可保存问答。 */ }
  finally { if (fd !== undefined) fs.closeSync(fd); }
  return [...names].slice(0, 24);
}

// 使用稳定的逐轮文档 ID，旧版服务端也无需接收完整历史。
async function retain(config, turn, reply, tools) {
  const messages = [{ role: 'user', content: turn.prompt }];
  if (tools.length) messages.push({ role: 'action', content: tools.join(', ') });
  messages.push({ role: 'assistant', content: reply });
  await request(config, '/memories', { async: true, items: [{
    document_id: `grok-${turn.id}`, content: JSON.stringify(messages),
    context: 'Grok Build 编程对话；user 为用户原话，assistant 为助手回复，action 仅记录工具名称。',
    tags: [turn.tag, deviceTag(turn.device)], observation_scopes: 'combined',
    metadata: { source: 'grok-build', project_name: turn.name, device_name: turn.device },
  }] });
}

// 每个会话只保留一条待配对输入，并使用 promptId 隔离取消、重试和后台唤醒。
async function main() {
  const event = JSON.parse(fs.readFileSync(0, 'utf8'));
  if (!event.sessionId || !event.promptId || event.subagentType) return;
  const file = pendingFile(event.sessionId);
  const id = hash(JSON.stringify([event.sessionId, event.promptId]));
  const history = event.transcriptPath && path.join(path.dirname(event.transcriptPath), 'chat_history.jsonl');
  if (event.hookEventName === 'user_prompt_submit') {
    if (!event.isHumanPrompt) return;
    // 先清理上轮残留，配置失效或关闭时也不能复用之前的项目授权。
    if (fs.existsSync(file)) fs.unlinkSync(file);
    const { config, recall: canRecall, retain: canRetain, cross } = settings();
    if (config.enabled === false || !config.apiKey || !config.apiUrl || !(canRecall || canRetain)) return;
    const prompt = clean(event.prompt);
    if (!prompt) return;
    const { tag, name } = projectInfo(event.workspaceRoot || event.cwd);
    // 自动召回、MCP 和保存共用发言时的设备与项目。关闭保存时不落盘用户文字。
    const pending = { id, tag, device: deviceName(config), recall: canRecall, retain: canRetain, cross: canRecall && cross };
    if (canRetain) {
      pending.name = name;
      pending.prompt = prompt;
      pending.start = history ? fs.statSync(history, { throwIfNoEntry: false })?.size ?? 0 : 0;
    }
    fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
    fs.writeFileSync(file, JSON.stringify(pending), { mode: 0o600 });
    if (canRecall) {
      const scope = cross && config.crossProject?.autoRecall !== false ? 'all' : 'current';
      const additionalContext = await recall(config, prompt, pending, scope);
      if (additionalContext) {
        process.stdout.write(JSON.stringify({ hookSpecificOutput: { hookEventName: 'UserPromptSubmit', additionalContext } }));
      }
    }
    return;
  }
  if (!fs.existsSync(file)) return;
  const pending = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (pending.id !== id) return;
  fs.unlinkSync(file);
  // 显式操作由 MCP 独立处理，避免整轮自动保存重复记录或重新写入已删除的事实。
  if (event.hookEventName !== 'stop' || !pending.prompt || pending.managed) return;
  const { config, retain: canRetain } = settings();
  if (config.enabled === false || !config.apiKey || !config.apiUrl || !canRetain) return;
  // 单独的来源行仅复述旧事实，避免下一轮又将其提取为新决定。
  const reply = clean(event.lastAssistantMessage).replace(/^>\s*🧠 来自历史记忆[：:].*$/gmu, '').trim();
  if (reply) await retain(config, pending, reply, toolNames(history, pending.start));
}

main().catch(error => {
  // 故障时放行，诊断只记录异常类别或 HTTP 状态。
  const label = /^HTTP \d+$/.test(error.message) ? error.message : error.name;
  process.stderr.write(`[hindsight] ${label}\n`);
});

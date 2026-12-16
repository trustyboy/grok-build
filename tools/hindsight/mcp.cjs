'use strict';

const fs = require('node:fs');
const readline = require('node:readline');
const { version } = require('./plugin.json');
const { configuration, pendingFile } = require('./session.cjs');
const { clean, recall } = require('./recall.cjs');

// 握手提示独立于自动召回结果，首次查询未命中时模型仍能发现工具。
const instructions = '需要核实历史决定、偏好或排障细节时，使用 hindsight_recall 按关键词检索。优先查询当前项目，需参考其他项目经验时用 scope=others 或 all。仅提供必要关键词，避免发送凭据、源码和工具输出。';
const tool = {
  name: 'hindsight_recall',
  description: '只读检索 Hindsight 项目记忆。优先当前项目，同项目优先本机。引用其他项目时标注来源，其他或未知设备的环境信息需在本机核实。',
  annotations: { readOnlyHint: true },
  inputSchema: {
    type: 'object', additionalProperties: false, required: ['query'],
    properties: {
      query: { type: 'string', minLength: 1, maxLength: 3000, description: '项目相关的具体问题或关键词' },
      scope: { type: 'string', enum: ['current', 'others', 'all'], default: 'current',
        description: 'current 仅当前项目，others 仅其他项目，all 同库项目且当前项目优先。跨项目需会话已开启。' },
      budget: { type: 'string', enum: ['low', 'mid', 'high'], default: 'mid', description: '检索深度' },
      max_tokens: { type: 'integer', minimum: 1, maximum: 4096, default: 3000, description: '返回事实的 token 预算' },
    },
  },
};

// 只返回可展示的错误，避免透出服务地址、请求头或服务端响应正文。
function output(text, isError = false) {
  return { content: [{ type: 'text', text }], isError };
}

// 宿主为每个 stdio 服务绑定会话 ID。项目与会话开关仅由本轮钩子提供。
async function search(args) {
  const schema = tool.inputSchema.properties;
  if (!args || typeof args.query !== 'string' || args.query.length > schema.query.maxLength
      || Object.keys(args).some(key => !Object.hasOwn(schema, key))) {
    return output('请提供 query，可选参数为 scope、budget 和 max_tokens。', true);
  }
  const query = clean(args.query);
  const { scope = schema.scope.default, budget = schema.budget.default, max_tokens = schema.max_tokens.default } = args;
  if (!query || !schema.scope.enum.includes(scope) || !schema.budget.enum.includes(budget) || !Number.isInteger(max_tokens)
      || max_tokens < schema.max_tokens.minimum || max_tokens > schema.max_tokens.maximum) {
    return output('请检查搜索词、范围、检索深度和 token 预算。', true);
  }
  try {
    const config = configuration();
    const session = process.env.GROK_SESSION_ID;
    const file = session && pendingFile(session);
    if (config.enabled === false || !file || !fs.existsSync(file)) {
      return output('Hindsight 召回已关闭或当前没有可检索的用户轮次。', true);
    }
    const turn = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (turn.recall !== true || typeof turn.tag !== 'string' || !/^project:[a-f0-9]{24}$/.test(turn.tag)
        || typeof turn.device !== 'string' || !turn.device) {
      return output('本轮未开启项目记忆召回。', true);
    }
    if (!config.apiUrl || !config.apiKey) return output('请检查 Hindsight 连接配置。', true);
    if (scope !== 'current' && turn.cross !== true) return output('本轮跨项目检索已关闭。', true);
    const notes = await recall(config, query, turn, scope, { budget, max_tokens });
    return output(notes || '所选范围内没有匹配的历史记忆。');
  } catch (error) {
    const reason = /^HTTP \d+$/.test(error.message) ? error.message
      : error.name === 'TimeoutError' ? '请求超时' : '请检查配置和服务连接';
    return output(`Hindsight 检索失败（${reason}）。`, true);
  }
}

// stdio 上每行一条 JSON-RPC 消息，通知没有响应，日志不得写入标准输出。
async function handle(line) {
  const send = message => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...message }) + '\n');
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    return send({ id: null, error: { code: -32700, message: 'JSON 解析失败' } });
  }
  if (message?.jsonrpc !== '2.0' || typeof message.method !== 'string') {
    return send({ id: null, error: { code: -32600, message: '无效的 JSON-RPC 请求' } });
  }
  const { id, method, params } = message;
  if (id === undefined) return;
  switch (method) {
    case 'initialize': {
      const versions = ['2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05'];
      return send({ id, result: {
        protocolVersion: versions.includes(params?.protocolVersion) ? params.protocolVersion : versions[0],
        capabilities: { tools: {} }, serverInfo: { name: 'hindsight', version }, instructions,
      } });
    }
    case 'ping': return send({ id, result: {} });
    case 'tools/list': return send({ id, result: { tools: [tool] } });
    case 'tools/call':
      if (params?.name !== tool.name) return send({ id, error: { code: -32602, message: '未知工具' } });
      return send({ id, result: await search(params.arguments) });
    default: return send({ id, error: { code: -32601, message: '未知方法' } });
  }
}

readline.createInterface({ input: process.stdin, crlfDelay: Infinity }).on('line', handle);

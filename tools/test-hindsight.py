"""使用隔离配置和真实 Release 后端验证 Hindsight 自动召回、主动检索与会话开关。"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# 复用已有的 ACP 客户端和无工具调用的模型上游，固定回答为 ok。
sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location("fast_fixture", Path(__file__).with_name("test-fast-mode.py"))
FAST = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FAST)
API_KEY = "test-hindsight"
PATH = "/v1/default/banks/coding/memories"
CONFIG_PATH = "/v1/default/banks/coding/config"
# 临时插件验证通用机制，包含异常退出和输出超限。
FIXTURE_SCRIPT = """'use strict';
// 读取统一标准输入，校验会话字段后原样回显文字参数。
const fs = require('node:fs');
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => { input += chunk; });
process.stdin.on('end', () => {
  const event = JSON.parse(input);
  if (!event.sessionId || event.command !== 'fixture-echo' || !event.cwd
      || !fs.statSync(event.cwd).isDirectory()) {
    console.error('fixture-echo: missing fields');
    process.exit(2);
  }
  if (event.arguments === 'fail') process.exit(3);
  if (event.arguments === 'dir') return process.stdout.write(process.env.GROK_PLUGIN_SESSION_DIR);
  process.stdout.write(event.arguments === 'large' ? 'x'.repeat(65537) : 'fixture-echo:' + event.arguments);
});
"""


def write_fixture_plugin(root):
    """写入只依赖 Node 标准输入的临时脚本命令插件。"""
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(json.dumps({
        "name": "fixture-echo",
        "version": "1.0.0",
        "description": "脚本命令回归插件",
        "scriptCommands": [{
            "name": "fixture-echo",
            "description": "回显参数验证脚本命令",
            "command": "node",
            "args": ["${GROK_PLUGIN_ROOT}/echo.cjs"],
        }, {"name": "retry", "description": "保留名冲突", "command": "node"},
            {"name": "same-name", "description": "重复一", "command": "node"},
            {"name": "same-name", "description": "重复二", "command": "node"}],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (root / "echo.cjs").write_text(FIXTURE_SCRIPT, encoding="utf-8")


class Model(FAST.Upstream):
    """按指定顺序发起工具调用，其余轮次沿用固定回复。"""

    def do_POST(self):
        if not self.server.calls:
            return super().do_POST()
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append((self.path, payload))
        name, arguments = self.server.calls.pop(0)
        call = {"index": 0, "id": f"call_{self.server.turn}_{len(self.server.requests)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)}}
        chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": payload["model"],
                 "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [call]},
                              "finish_reason": "tool_calls"}]}
        self.respond(("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode(), "text/event-stream")


def device_tag(name):
    """依据独立的设备名计算预期标签，不复用插件的实现。"""
    return "device:" + hashlib.sha256(name.lower().encode()).hexdigest()[:24]


class Hindsight(BaseHTTPRequestHandler):
    """模拟 Hindsight 的读写通道，并单独记录状态命令的配置读取。"""

    def log_message(self, *_args):
        pass

    def respond(self, status, payload):
        """统一写入带长度的 JSON 响应。"""
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        """只有状态命令读取记忆库配置，其余路径不会被误当成成功。"""
        self.server.gets.append((self.path, self.headers.get("Authorization")))
        if self.path != CONFIG_PATH:
            self.send_error(404)
            return
        self.respond(self.server.config_status, {"bank_id": "coding"})

    def do_POST(self):
        """召回与保存共用一条通道，按路径区分并保留鉴权。"""
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        auth = self.headers.get("Authorization")
        if self.path == PATH + "/recall" and "tag_groups" in payload:
            # 每个项目范围分别记录本机和其他设备的请求，忽略并发到达顺序。
            project, device = payload["tag_groups"]
            cross = "not" in project
            if "not" in device:
                self.server.remote_requests.append((auth, payload))
                items = self.server.other_memories if cross else self.server.remote_memories
            elif cross:
                self.server.cross_requests.append((auth, payload))
                items = self.server.cross_local if self.server.other_memories is not None else None
            else:
                self.send_error(400)
                return
            if items is None:
                self.respond(503, {"detail": "fixture cross unavailable"})
            else:
                self.respond(200, {"results": items})
            return
        self.server.requests.append((self.path, auth, payload))
        if self.path == PATH + "/recall":
            if payload["query"].startswith("主动搜索"):
                fact = "ACTIVE_FIRST" if "线索" in payload["query"] else "ACTIVE_SECOND"
                self.respond(200, {"results": [{"text": fact + " password=server-secret", "tags": payload["tags"]}] * 2})
                return
            if self.server.memory is None:
                self.respond(503, {"detail": "fixture recall unavailable"})
                return
            if self.server.memory == "HINDSIGHT_RECALL_COLD":
                # 模拟服务重启后实测约 3.3 秒的首次召回，覆盖旧的 2.5 秒超时。
                time.sleep(3.3)
            self.respond(200, {"results": [{"text": self.server.memory, "tags": payload["tags"]}] if self.server.memory else []})
        elif self.path == PATH:
            self.respond(200, {"success": True})
        else:
            self.send_error(404)


def run_checks(exe, root, model, hindsight):
    """按原有记忆回归、命令开关、会话隔离和临时插件逐项核对。"""
    home, cwd = root / "home", root / "work"
    home.mkdir()
    cwd.mkdir()
    plugin = Path(__file__).resolve().parent / "hindsight"
    shutil.copytree(plugin, home / "plugins" / "hindsight")
    write_fixture_plugin(home / "plugins" / "fixture-echo")
    config = (FAST.make_config(model.server_port)
              + '\n[plugins]\nenabled = ["hindsight", "fixture-echo"]\n')
    (home / "config.toml").write_text(config, encoding="utf-8")
    (home / "hindsight.json").write_text(json.dumps({
        "apiUrl": f"http://127.0.0.1:{hindsight.server_port}", "apiKey": API_KEY, "bankId": "coding",
    }), encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GROK_", "XAI_"))}
    env.update(GROK_HOME=str(home), HOME=str(root), USERPROFILE=str(root),
               APPDATA=str(root / "AppData" / "Roaming"), LOCALAPPDATA=str(root / "AppData" / "Local"),
               XAI_API_KEY="fixture-global-unused", GROK_TURN_SUMMARY="false",
               GROK_TELEMETRY_ENABLED="false", GROK_TRACE_UPLOAD="false")
    with (root / "stderr.log").open("w+", encoding="utf-8") as stderr:
        process = subprocess.Popen([str(exe), "agent", "--no-leader", "stdio"], cwd=cwd, env=env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                                   text=True, encoding="utf-8")
        try:
            rpc = FAST.FIXTURE.Rpc(process)
            rpc.call("initialize", {"protocolVersion": 1, "clientCapabilities": {"fs": {}, "terminal": False},
                                   "_meta": {"clientType": "grok-pager", "startupHints": {
                                       "nonInteractive": True, "skipGitStatus": True, "skipProjectLayout": True}}})
            rpc.call("authenticate", {"methodId": "xai.api_key", "_meta": {"headless": True}})

            def new_session(directory):
                return rpc.call("session/new", {"cwd": str(directory), "mcpServers": [],
                                                "_meta": {"modelId": "chat", "yoloMode": True}})["sessionId"]

            seen = set()
            hostname = socket.gethostname()
            local_device = device_tag(hostname)

            def check_devices():
                """核对每个范围的另一半预算和过滤条件，包括只查本项目或关闭召回的轮次。"""
                pending = list(hindsight.remote_requests)
                for route, auth, query in hindsight.requests:
                    if route != PATH + "/recall":
                        continue
                    project, device = query["tags"]
                    filters = [{"tags": [project], "match": "all_strict"},
                               {"not": {"tags": [device], "match": "any_strict"}}]
                    expected = {k: v for k, v in query.items() if k not in ("tags", "tags_match")}
                    pending.remove((auth, {**expected, "tag_groups": filters}))
                for auth, query in hindsight.cross_requests:
                    project, device = query["tag_groups"]
                    filters = [project, {"not": {"tags": device["tags"], "match": "any_strict"}}]
                    pending.remove((auth, {**query, "tag_groups": filters}))
                assert not pending, pending

            def check_cross(tags):
                """所有补充查询必须由服务端先排除当前项目，使用相同的认证和事实范围。"""
                for auth, query in hindsight.cross_requests:
                    assert auth == f"Bearer {API_KEY}"
                    assert query["tag_groups"] == [{"not": {"tags": tags, "match": "any_strict"}},
                                                   {"tags": [local_device], "match": "all_strict"}], query
                    assert "tags" not in query and "tags_match" not in query, query
                    assert query["types"] == ["world", "experience", "observation"]
                    assert "fixture-private" not in query["query"] and "client-secret" not in query["query"]

            def turn(session, prompt, memory, recall=True, retain=True, cross=True):
                """普通轮次按当前开关核对模型本轮内容及实际记忆读写。"""
                model.requests.clear()
                hindsight.requests.clear()
                hindsight.cross_requests.clear()
                hindsight.remote_requests.clear()
                hindsight.memory = memory
                result = rpc.call("session/prompt", {"sessionId": session, "prompt": [
                    {"type": "text", "text": prompt + " api_key=fixture-private"}]})
                assert result["stopReason"] == "end_turn", result
                requests = [body for _, body in model.requests if body.get("model") == "chat-wire"]
                assert requests, "模型未收到用户消息"
                messages = requests[0]["messages"]
                conversation = json.dumps([m for m in messages if m["role"] in ("user", "assistant")],
                                          ensure_ascii=False)
                assert "/hindsight status" not in conversation and "Hindsight ·" not in conversation, \
                    "插件命令或输出进入了模型上下文"
                last_reply = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=-1)
                current = json.dumps(messages[last_reply + 1:], ensure_ascii=False)
                assert prompt in current and API_KEY not in current
                assert current.count("HINDSIGHT_RECALL_") == int(bool(memory) and recall), "本轮提醒数量不符"
                for marker in ("<hindsight_memory>", "</hindsight_memory>", "🧠 来自历史记忆："):
                    assert current.count(marker) == int(bool(memory) and recall), f"记忆注入标记异常：{marker}"
                if recall:
                    assert not memory or memory in current, "首个模型请求缺少本轮召回"
                expected = ([PATH + "/recall"] if recall else []) + ([PATH] if retain else [])
                assert [path for path, _, _ in hindsight.requests] == expected, hindsight.requests
                assert all(auth == f"Bearer {API_KEY}" for _, auth, _ in hindsight.requests)
                query = hindsight.requests[0][2] if recall else None
                if recall:
                    assert prompt in query["query"] and query["tags_match"] == "all_strict"
                    for secret in ("fixture-private", "HINDSIGHT_RECALL_", API_KEY):
                        assert secret not in json.dumps(query), f"召回出现额外内容：{secret}"
                check_devices()
                assert len(hindsight.cross_requests) == int(recall and cross), hindsight.cross_requests
                if recall and cross:
                    check_cross(query["tags"][:1])
                    extra = hindsight.cross_requests[0][1]
                    assert extra["query"] == query["query"] and extra["budget"] == "low" and extra["max_tokens"] == 250
                if not retain:
                    return None
                save = hindsight.requests[-1][2]
                assert save["async"] is True and len(save["items"]) == 1
                item = save["items"][0]
                assert len(item["tags"]) == 2 and item["tags"][1] == local_device, item
                assert item["metadata"]["device_name"].lower() == hostname.lower(), item
                assert item["observation_scopes"] == "combined"
                assert item["metadata"]["project_name"] in ("work", "other"), item["metadata"]
                assert not recall or item["tags"] == query["tags"]
                assert item["document_id"] not in seen
                seen.add(item["document_id"])
                turns = json.loads(item["content"])
                assert [t["role"] for t in turns] == ["user", "assistant"]
                assert prompt in turns[0]["content"] and turns[1]["content"] == "ok"
                for secret in ("fixture-private", "HINDSIGHT_RECALL_", "<hindsight_memory>", "来自历史记忆", API_KEY):
                    assert secret not in json.dumps(save, ensure_ascii=False), f"保存出现额外内容：{secret}"
                return item["tags"][:1]

            def command_output(session):
                """只收集会话直接推送的文本块，命令输出不经过模型。"""
                texts = []
                for message in rpc.notifications:
                    params = message.get("params") or {}
                    update = params.get("update") or {}
                    if message.get("method") != "session/update" or params.get("sessionId") != session:
                        continue
                    content = update.get("content") or {}
                    if update.get("sessionUpdate") == "agent_message_chunk" and content.get("type") == "text":
                        texts.append(content.get("text", ""))
                return "".join(texts)

            first = new_session(cwd)

            def command(text, expect_config=False):
                """命令轮次直接输出，不得请求模型或触发召回与保存。"""
                model.requests.clear()
                hindsight.requests.clear()
                hindsight.cross_requests.clear()
                hindsight.remote_requests.clear()
                hindsight.gets.clear()
                rpc.notifications.clear()
                result = rpc.call("session/prompt", {"sessionId": first, "prompt": [{"type": "text", "text": text}]})
                assert result["stopReason"] == "end_turn", (text, result)
                assert not model.requests, ("命令不应请求模型", text)
                assert not hindsight.requests and not hindsight.cross_requests and not hindsight.remote_requests, text
                assert len(hindsight.gets) == int(expect_config), (text, hindsight.gets)
                if expect_config:
                    path, auth = hindsight.gets[0]
                    assert path == CONFIG_PATH, hindsight.gets
                    assert auth == f"Bearer {API_KEY}", hindsight.gets
                output = command_output(first)
                assert output.strip(), ("命令没有直接输出", text)
                assert API_KEY not in output, text
                return output

            tag = turn(first, "请用中文回答", "HINDSIGHT_RECALL_COLD")
            print("PASS: 首轮延迟 3.3 秒后仍向模型注入记忆及引用提示", flush=True)
            assert tag == turn(first, "记得上次的设置吗", "HINDSIGHT_RECALL_TWO")
            assert tag == turn(first, "召回返回 503 时继续", None)
            other = root / "other"
            other.mkdir()
            second = new_session(other)
            second_tag = turn(second, "另一项目没有记忆", "")
            assert tag != second_tag
            print("PASS: 原有逐轮召回、保存、脱敏、503 放行及项目隔离", flush=True)

            def search_turn(session, queries, memory=""):
                """经过真实工具发现与调用，检查下一次推理实际拿到的工具结果。"""
                model.requests.clear()
                hindsight.requests.clear()
                hindsight.cross_requests.clear()
                hindsight.remote_requests.clear()
                hindsight.memory = memory
                model.turn += 1
                model.calls = [("search_tool", {"query": "hindsight_recall"})] + [
                    ("use_tool", {"tool_name": "hindsight__hindsight_recall", "tool_input": query})
                    for query in queries]
                result = rpc.call("session/prompt", {"sessionId": session, "prompt": [
                    {"type": "text", "text": "查一下之前的方案"}]})
                assert result["stopReason"] == "end_turn" and not model.calls, result
                requests = [body for _, body in model.requests if body.get("model") == "chat-wire"]
                assert len(requests) == len(queries) + 2, len(requests)
                tools = [m["content"] for m in requests[-1]["messages"] if m["role"] == "tool"]
                discovery, *answers = tools[-(len(queries) + 1):]
                assert all(key in discovery for key in ("hindsight__hindsight_recall", "max_tokens", "scope")), discovery
                assert all(auth == f"Bearer {API_KEY}" for _, auth, _ in hindsight.requests)
                assert not any(secret in str(answers) for secret in (API_KEY, "server-secret")), answers
                check_devices()
                return answers

            queries = [{"query": "主动搜索线索 token=client-secret"},
                       {"query": "主动搜索细节", "budget": "high", "max_tokens": 1800}]
            answers = search_turn(first, queries)
            for answer, fact in zip(answers, ("ACTIVE_FIRST", "ACTIVE_SECOND"), strict=True):
                assert answer.count(fact) == 1 and "<hindsight_memory>" in answer, answer
            assert [path for path, _, _ in hindsight.requests] == [PATH + "/recall"] * 3 + [PATH], hindsight.requests
            for (_, _, query), (budget, tokens) in zip(hindsight.requests, [("low", 1000), ("mid", 3000), ("high", 1800)]):
                assert query["tags"] == tag + [local_device] and query["tags_match"] == "all_strict", query
                assert query["types"] == ["world", "experience", "observation"]
                assert query["budget"] == budget and query["max_tokens"] * 2 == tokens
                assert "client-secret" not in query["query"]
            saved = json.dumps(hindsight.requests[-1][2], ensure_ascii=False)
            assert not any(text in saved for text in ("ACTIVE_", "主动搜索", "client-secret", "server-secret")), saved
            print("PASS: 自动未命中后发现工具、连续主动搜索、预算、去重、脱敏及避免工具正文入库", flush=True)

            # 先把重复、越界和无来源记录混入结果，验证过滤后再按当前项目优先去重、限条。
            hindsight.other_memories = [
                {"text": "BAD_CURRENT", "tags": tag}, {"text": "BAD_UNTAGGED"},
                {"text": "BAD_MIXED", "tags": tag + second_tag}, {"text": "BAD_SCOPE", "tags": ["unrelated"]},
                {"text": "HINDSIGHT_RECALL_COLD", "tags": second_tag},
                {"text": "CROSS_ONE password=server-secret", "tags": second_tag, "metadata": {"project_name": "other"}},
                {"text": "CROSS_ONE password=server-secret", "tags": second_tag},
                {"text": "CROSS_TWO", "tags": second_tag}, {"text": "CROSS_THREE", "tags": second_tag},
                {"text": "CROSS_FOUR", "tags": second_tag},
            ]
            scopes = [{"query": "主动搜索线索", "scope": scope} for scope in ("current", "others", "all")]
            local, others, both = search_turn(first, scopes, "HINDSIGHT_RECALL_COLD")
            messages = model.requests[0][1]["messages"]
            last = max(i for i, message in enumerate(messages) if message["role"] == "assistant")
            notes = json.dumps(messages[last + 1:], ensure_ascii=False)
            assert notes.index("<current_project>") < notes.index("<other_projects>")
            assert notes.count("HINDSIGHT_RECALL_COLD") == notes.count("CROSS_ONE") == 1, notes
            assert "[other] CROSS_ONE" in notes and f"[项目 {second_tag[0][8:16]}] CROSS_TWO" in notes
            assert "CROSS_THREE" in notes and "CROSS_FOUR" not in notes and "server-secret" not in notes
            assert "ACTIVE_FIRST" in local and "CROSS_" not in local
            assert "ACTIVE_FIRST" not in others and "CROSS_FOUR" in others
            assert both.index("ACTIVE_FIRST") < both.index("CROSS_ONE") and "BAD_" not in notes + others + both
            check_cross(tag)
            assert [query["max_tokens"] for _, query in hindsight.cross_requests] == [250, 1500, 500]
            assert [query["max_tokens"] for route, _, query in hindsight.requests if route.endswith("/recall")] == [500, 1500, 1000]
            item = hindsight.requests[-1][2]["items"][0]
            assert item["tags"] == tag + [local_device] and item["metadata"]["project_name"] == "work" and "CROSS_" not in str(item)
            assert "跨项目关闭" in command("/hindsight cross off")
            local, *blocked = search_turn(first, scopes)
            assert "ACTIVE_FIRST" in local and all("跨项目检索已关闭" in answer for answer in blocked)
            assert not hindsight.cross_requests and len(hindsight.requests) == 3
            hindsight.other_memories = []
            turn(second, "另一会话继续跨项目", "HINDSIGHT_RECALL_OTHER")
            assert "跨项目开启" in command("/hindsight cross on")
            hindsight.other_memories = None
            partial = search_turn(first, scopes[2:])[0]
            assert "ACTIVE_FIRST" in partial and "其他项目检索失败" in partial and "fixture cross unavailable" not in partial
            hindsight.other_memories = []
            print("PASS: 默认跨项目、当前项目优先、来源与去重、三种范围、独立开关、单路故障和写入归属", flush=True)

            # 模拟同一库里的两台设备和两个项目。旧记录、错误归属和重复项均混入服务端结果。
            config_path = home / "hindsight.json"
            original = config_path.read_text(encoding="utf-8")
            config_path.write_text(json.dumps({**json.loads(original), "device": {"name": "  Dev-A  "}}), encoding="utf-8")
            assert "当前设备：Dev-A" in command("/hindsight status", expect_config=True)
            alias = device_tag("dev-a")
            remote = device_tag("dev-b")
            hindsight.remote_memories = [
                {"text": "BAD_LOCAL", "tags": tag + [alias]}, {"text": "BAD_PROJECT", "tags": second_tag + [remote]},
                {"text": "DEVICE_LOCAL", "tags": tag + [remote]},
                {"text": "THERE", "tags": tag + [remote], "metadata": {"device_name": "Dev-B"}},
                {"text": "LEGACY", "tags": tag, "metadata": {"device_name": "Dev-A"}},
            ]
            hindsight.cross_local = [
                {"text": "THERE", "tags": second_tag + [alias]},
                {"text": "NEAR", "tags": second_tag + [alias], "metadata": {"project_name": "other"}},
            ]
            hindsight.other_memories = [
                {"text": "FAR", "tags": second_tag + [remote], "metadata": {"device_name": "dev-b", "project_name": "other"}},
                {"text": "OLD", "tags": second_tag}, {"text": "OVER_LIMIT", "tags": second_tag},
            ]
            both = search_turn(first, scopes[2:], "DEVICE_LOCAL")[0]
            messages = model.requests[0][1]["messages"]
            last = max(i for i, message in enumerate(messages) if message["role"] == "assistant")
            notes = json.dumps(messages[last + 1:], ensure_ascii=False)
            for text, fact in ((notes, "DEVICE_LOCAL"), (both, "ACTIVE_FIRST")):
                labels = [f"[本机] {fact}", "[其他设备 Dev-B] THERE", "[未知设备] LEGACY",
                          "[本机] [other] NEAR", "[其他设备 dev-b] [other] FAR", "[未知设备] [项目"]
                positions = [text.index(label) for label in labels]
                assert positions == sorted(positions) and "当前设备：Dev-A" in text, text
                assert "BAD_" not in text and text.count("THERE") == 1, text
            assert notes.count("DEVICE_LOCAL") == 1 and "OVER_LIMIT" not in notes and "OVER_LIMIT" in both, notes
            assert all(query["tags"] == tag + [alias] for route, _, query in hindsight.requests if route.endswith("/recall"))
            item = hindsight.requests[-1][2]["items"][0]
            assert item["tags"] == tag + [alias] and item["metadata"]["device_name"] == "Dev-A", item
            assert not any(word in str(item) for word in ("THERE", "LEGACY", "Dev-B", "NEAR")), item
            hindsight.remote_memories = None
            partial = search_turn(first, scopes[:1])[0]
            assert "[本机] ACTIVE_FIRST" in partial and "其他设备检索失败" in partial, partial
            hindsight.remote_memories = hindsight.cross_local = hindsight.other_memories = []
            config_path.write_text(original, encoding="utf-8")
            print("PASS: 设备别名、同项目跨设备、四级排序、共享限额、旧记忆和单设备查询故障", flush=True)

            # 空结果可继续换词，服务失败只能给出脱敏错误。模型不能覆盖项目标签。
            answers = search_turn(second, [{"query": "空结果"}, {"query": "尝试跨项目", "tags": tag}])
            assert "没有匹配" in answers[0] and "ACTIVE_" not in answers[1], answers
            assert [route for route, _, _ in hindsight.requests] == [PATH + "/recall"] * 2 + [PATH]
            failure = search_turn(second, [{"query": "服务故障"}], None)[0]
            assert "HTTP 503" in failure and "fixture recall unavailable" not in failure, failure
            config_path.write_text(json.dumps({**json.loads(original), "crossProject": {"autoRecall": False}}), encoding="utf-8")
            search_turn(first, scopes[1:2])
            assert len(hindsight.cross_requests) == 1 and hindsight.cross_requests[0][1]["query"] == "主动搜索线索"
            config_path.write_text(json.dumps({**json.loads(original), "crossProject": {"enabled": False}}), encoding="utf-8")
            turn(second, "默认只搜本项目", "HINDSIGHT_RECALL_LOCAL", cross=False)
            config_path.write_text(json.dumps({**json.loads(original), "enabled": False}), encoding="utf-8")
            denied = search_turn(first, queries[:1])
            assert "已关闭" in denied[0] and not hindsight.requests and not hindsight.cross_requests, denied
            config_path.write_text(original, encoding="utf-8")
            print("PASS: 主动搜索空结果、拒绝自定义标签、503 脱敏、跨项目配置和全局禁用", flush=True)

            status = command("/hindsight status", expect_config=True)
            assert all(word in status for word in ("coding", "连接：正常", "召回开启", "保存开启")), status
            hindsight.config_status = 503
            assert "HTTP 503" in command("/hindsight status", expect_config=True)
            hindsight.config_status = 200
            assert "召回关闭，保存关闭" in command("/hindsight")
            assert "用法" in command("/hindsight bogus")
            assert "召回开启，保存开启" in command("/hindsight")
            command("/hindsight off")
            turn(first, "关闭后不再召回或保存", "HINDSIGHT_RECALL_OFF", recall=False, retain=False)
            turn(new_session(cwd), "新会话默认开启", "HINDSIGHT_RECALL_FRESH")
            command("/hindsight on")
            turn(first, "恢复后继续逐轮记忆", "HINDSIGHT_RECALL_ON")
            command("/hindsight recall off")
            turn(first, "关闭召回仍保存", "HINDSIGHT_RECALL_PAUSED", recall=False, retain=True)
            denied = search_turn(first, queries[:1])
            assert "未开启" in denied[0] and [path for path, _, _ in hindsight.requests] == [PATH], denied
            assert "ACTIVE_FIRST" in search_turn(second, queries[:1])[0]
            assert hindsight.requests[1][2]["tags"] == second_tag + [local_device], hindsight.requests
            command("/hindsight recall on")
            command("/hindsight retain off")
            turn(first, "关闭保存仍召回", "HINDSIGHT_RECALL_KEPT", recall=True, retain=False)
            assert "ACTIVE_FIRST" in search_turn(first, queries[:1], "HINDSIGHT_RECALL_BOTH")[0]
            assert [path for path, _, _ in hindsight.requests] == [PATH + "/recall"] * 2, hindsight.requests
            assert not list((home / "hindsight-pending").glob("*.json"))
            assert "保存开启" in command("/hindsight retain on")
            command("/hindsight on")
            print("PASS: Hindsight 命令直接输出、开关、部分开关及会话隔离", flush=True)

            # commands/list 直接返回命令清单，没有普通扩展的 result 包装。
            catalog = rpc.call("_x.ai/commands/list", {"cwd": str(cwd)})
            assert "hindsight" in {item["name"] for item in catalog["commands"]}
            catalog = rpc.call("_x.ai/commands/list", {"sessionId": first})
            descriptions = {item["name"]: item.get("description", "") for item in catalog["commands"]}
            assert "fixture-echo" in descriptions, catalog
            assert "hindsight" in descriptions and "same-name" not in descriptions
            assert "保留名冲突" not in descriptions.values()
            assert "回显" in descriptions["fixture-echo"], descriptions["fixture-echo"]
            argument = '参数 保留 "引号" $HOME'
            output = command("/fixture-echo " + argument)
            assert output == "fixture-echo:" + argument, output
            assert "执行失败" in command("/fixture-echo fail")
            assert "64 KiB" in command("/fixture-echo large")
            session_dir = Path(command("/fixture-echo dir"))
            assert session_dir.is_dir()
            print("PASS: 脚本命令菜单、stdin 字段、参数原样传递及 stdout 直接输出", flush=True)
            for action in ("disable", "enable"):
                outcome = rpc.ext("x.ai/plugins/action", {"sessionId": first, "action": {
                    "type": action, "plugin_id": "hindsight"}})
                catalog = rpc.call("_x.ai/commands/list", {"sessionId": first})
                names = {item["name"] for item in catalog["commands"]}
                assert ("hindsight" in names) == (action == "enable"), outcome
                assert "fixture-echo" in names
            print("PASS: 停用和重新启用插件时命令同步更新", flush=True)
            assert Path(command("/fixture-echo dir")) == session_dir
            closed = rpc.ext("x.ai/session/close", {"sessionId": first})
            assert closed["outcome"] == "closed", closed
            deadline = time.monotonic() + 5
            while session_dir.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not session_dir.exists(), "会话关闭后插件临时目录仍存在"
            print("PASS: 插件重载沿用会话目录，关闭后回收", flush=True)
        except Exception:
            stderr.seek(0)
            print(stderr.read()[-5000:])
            raise
        finally:
            process.terminate()
            process.wait(timeout=10)


def main():
    """只启动已构建的 Release 程序和两个本地假服务。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", default="target/release/xai-grok-pager.exe")
    exe = Path(parser.parse_args().exe).resolve()
    if not exe.is_file() or "debug" in (part.lower() for part in exe.parts):
        parser.error("请指定已构建的 Release 程序")
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model, \
            ThreadingHTTPServer(("127.0.0.1", 0), Hindsight) as hindsight:
        for server in (model, hindsight):
            server.requests = []
            threading.Thread(target=server.serve_forever, daemon=True).start()
        model.calls = []
        model.turn = 0
        hindsight.cross_requests = []
        hindsight.remote_requests = []
        hindsight.remote_memories = []
        hindsight.cross_local = []
        hindsight.other_memories = []
        hindsight.gets = []
        hindsight.config_status = 200
        try:
            with tempfile.TemporaryDirectory(prefix="grok-hindsight-") as root:
                run_checks(exe, Path(root), model, hindsight)
        finally:
            model.shutdown()
            hindsight.shutdown()


if __name__ == "__main__":
    main()

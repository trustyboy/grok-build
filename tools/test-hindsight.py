"""用隔离配置和真实 Release 后端检查 Hindsight 的逐轮召回、保存及失败放行。"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# 复用已有的 ACP 客户端和无工具调用的模型上游，固定回答为 ok。
sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location("fast_fixture", Path(__file__).with_name("test-fast-mode.py"))
FAST = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FAST)
API_KEY = "test-hindsight"
PATH = "/v1/default/banks/coding/memories"


class Hindsight(BaseHTTPRequestHandler):
    """模拟 Hindsight 的响应，并保留两条通道的实际请求。"""

    def log_message(self, *_args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, self.headers.get("Authorization"), payload))
        status = 200
        if self.path == PATH + "/recall":
            text = self.server.memory
            if text is None:
                status = 503
            result = {"results": [{"text": text}] if text else []}
        elif self.path == PATH:
            result = {"success": True}
        else:
            self.send_error(404)
            return
        body = json.dumps(result, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run_checks(exe, root, model, hindsight):
    """按一次提交一次保存核对注入时机、内容、鉴权和项目作用域。"""
    home, cwd = root / "home", root / "work"
    home.mkdir()
    cwd.mkdir()
    plugin = Path(__file__).resolve().parent / "hindsight"
    shutil.copytree(plugin, home / "plugins" / "hindsight")
    config = FAST.make_config(model.server_port) + '\n[plugins]\nenabled = ["hindsight"]\n'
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
                                                "_meta": {"modelId": "chat"}})["sessionId"]

            seen = set()

            def check_turn(session, prompt, memory):
                """历史提醒可以留在消息前缀，当前轮只能增加本次召回。"""
                model.requests.clear()
                hindsight.requests.clear()
                hindsight.memory = memory
                result = rpc.call("session/prompt", {"sessionId": session, "prompt": [
                    {"type": "text", "text": prompt + " api_key=fixture-private"}]})
                assert result["stopReason"] == "end_turn", result
                requests = [body for _, body in model.requests if body.get("model") == "chat-wire"]
                assert requests, "模型未收到用户消息"
                messages = requests[0]["messages"]
                last_reply = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=-1)
                current = json.dumps(messages[last_reply + 1:], ensure_ascii=False)
                assert prompt in current and API_KEY not in current
                assert current.count("HINDSIGHT_RECALL_") == int(bool(memory)), "新增提醒数量不符"
                assert not memory or memory in current, "首个模型请求缺少本轮召回"
                assert [r[0] for r in hindsight.requests] == [PATH + "/recall", PATH], hindsight.requests
                assert all(auth == f"Bearer {API_KEY}" for _, auth, _ in hindsight.requests)
                query, save = [r[2] for r in hindsight.requests]
                assert prompt in query["query"] and query["tags_match"] == "all_strict"
                assert save["async"] is True and len(save["items"]) == 1
                item = save["items"][0]
                assert item["tags"] == query["tags"] and len(item["tags"]) == 1
                assert item["document_id"] not in seen
                seen.add(item["document_id"])
                turns = json.loads(item["content"])
                assert [t["role"] for t in turns] == ["user", "assistant"]
                assert prompt in turns[0]["content"] and turns[1]["content"] == "ok"
                for secret in ("fixture-private", "HINDSIGHT_RECALL_", API_KEY):
                    assert secret not in json.dumps([query, save]), f"出现额外内容：{secret}"
                return item["tags"]

            first = new_session(cwd)
            tag = check_turn(first, "请用中文回答", "HINDSIGHT_RECALL_ONE")
            assert tag == check_turn(first, "记得上次的设置吗", "HINDSIGHT_RECALL_TWO")
            assert tag == check_turn(first, "召回返回 503 时继续", None)
            other = root / "other"
            other.mkdir()
            assert tag != check_turn(new_session(other), "另一项目没有记忆", "")
            print("PASS: Hindsight 纯聊天首次推理、逐轮保存、脱敏、503 放行及项目隔离")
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
    with ThreadingHTTPServer(("127.0.0.1", 0), FAST.Upstream) as model, \
            ThreadingHTTPServer(("127.0.0.1", 0), Hindsight) as hindsight:
        for server in (model, hindsight):
            server.requests = []
            threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(prefix="grok-hindsight-") as root:
                run_checks(exe, Path(root), model, hindsight)
        finally:
            model.shutdown()
            hindsight.shutdown()


if __name__ == "__main__":
    main()

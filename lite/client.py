#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bing-cn-lite 客户端 — 命令行搜索，供人类直接使用

  python client.py search 关键词 [-n 条数] [-o 偏移]
  python client.py crawl 网址 [网址...]
  python client.py --http=http://127.0.0.1:8765/mcp search 关键词
  python client.py --stdio search 关键词       # 走 MCP stdio 协议（会多起一个进程）

默认本地模式直接在本进程内调用 server，不额外启动服务端进程，内存占用最低。
"""

import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "server.py")

USAGE = """用法:
  python client.py search 关键词 [-n 条数] [-o 偏移]
  python client.py crawl 网址 [网址...]
  加 --http=http://host:port/mcp 可连远端服务器
  加 --stdio 可改用 MCP stdio 子进程传输"""


class Direct:
    def __init__(self):
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import server
        self.s = server

    def request(self, method, params):
        return self.s.handle({"jsonrpc": "2.0", "id": 1,
                              "method": method, "params": params}) or {}

    def notify(self, method, params):
        pass

    def close(self):
        pass


class Stdio:
    def __init__(self):
        import subprocess
        self.p = subprocess.Popen(
            [sys.executable, "-u", SERVER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1)
        self.n = 0

    def _write(self, obj):
        self.p.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.p.stdin.flush()

    def request(self, method, params):
        self.n += 1
        self._write({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("服务器已退出")
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("id") == self.n:
                return msg

    def notify(self, method, params):
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def close(self):
        for fn in (self.p.stdin.close, self.p.terminate):
            try:
                fn()
            except Exception:
                pass


class Http:
    def __init__(self, url):
        self.url = url
        self.n = 0

    def _post(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url, data=body, headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream"})
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.read().decode("utf-8")

    def request(self, method, params):
        self.n += 1
        return json.loads(self._post(
            {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}))

    def notify(self, method, params):
        self._post({"jsonrpc": "2.0", "method": method, "params": params})

    def close(self):
        pass


def main(argv):
    http = None
    use_stdio = False
    args = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--stdio":
            use_stdio = True
            i += 1
            continue
        if a == "--http":
            http = argv[i + 1]
            i += 2
            continue
        if a.startswith("--http="):
            http = a.split("=", 1)[1]
            i += 1
            continue
        args.append(a)
        i += 1

    if not args or args[0] in ("-h", "--help"):
        print(USAGE)
        return 0 if args else 2

    cmd = args[0]
    count, offset, pos = 10, 0, []
    j = 1
    while j < len(args):
        a = args[j]
        if a in ("-n", "--count") and j + 1 < len(args):
            count = int(args[j + 1])
            j += 2
            continue
        if a in ("-o", "--offset") and j + 1 < len(args):
            offset = int(args[j + 1])
            j += 2
            continue
        pos.append(a)
        j += 1

    t = Http(http) if http else (Stdio() if use_stdio else Direct())
    try:
        t.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "bing-cli", "version": "1.0"}})
        t.notify("notifications/initialized", {})
        if cmd == "search":
            q = " ".join(pos).strip()
            if not q:
                print("缺少搜索关键词")
                return 2
            resp = t.request("tools/call", {"name": "bing_search",
                                            "arguments": {"query": q, "count": count, "offset": offset}})
        elif cmd == "crawl":
            if not pos:
                print("缺少网址")
                return 2
            resp = t.request("tools/call", {"name": "crawl_webpage", "arguments": {"urls": pos}})
        else:
            print(USAGE)
            return 2
    finally:
        t.close()

    if "error" in resp:
        print("协议错误: %s" % resp["error"].get("message"))
        return 1
    res = resp.get("result") or {}
    for c in res.get("content") or []:
        if c.get("type") == "text":
            print(c.get("text", ""))
    return 1 if res.get("isError") else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
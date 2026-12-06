#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bing-cn-lite — 必应中文搜索 MCP 服务器（纯标准库，零第三方依赖）

  python server.py                  stdio 传输（本地 MCP 客户端 / Claude Desktop）
  python server.py --http           streamable HTTP，无状态 JSON 响应（云端部署）
  python server.py --http --port=8080 --host=0.0.0.0
"""

import base64
import gzip
import html as _html
import ipaddress
import json
import os
import re
import socket
import sys
import urllib.parse
import urllib.request
import zlib

PROTO_VERSIONS = ("2025-06-18", "2024-11-05")
SERVER_INFO = {"name": "bing-cn-lite", "version": "1.0.0"}
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

BING_URL = "https://cn.bing.com/search"
TIMEOUT = 15
MAX_HTML = 640 * 1024
MAX_CRAWL = 512 * 1024
MAX_BODY_CHARS = 3000

BLACKLIST = (
    "zhihu.com", "zhuanlan.zhihu.com",
    "xiaohongshu.com", "xhs.com",
    "weibo.com",
    "weixin.qq.com", "mp.weixin.qq.com",
    "douyin.com", "tiktok.com",
    "bilibili.com",
    "csdn.net",
)

PRIVATE = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16", "224.0.0.0/4",
    "::1/128", "fc00::/7", "fe80::/10",
))

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile("[ \t\r\n\f\v\u00a0\u2002\u2003\u3000]+")
_DROP = re.compile(r"<(script|style|nav|footer|header|iframe|noscript|svg|form|aside)"
                   r"[^>]*>.*?</\1>", re.S | re.I)
_ITEM = re.compile(r'<li[^>]*class="b_algo')
_H2A = re.compile(r"<h2[^>]*>.*?<a[^>]*href=\"(.*?)\"[^>]*>(.*?)</a>", re.S)
_P = re.compile(r"<p[^>]*>(.*?)</p>", re.S)
_CITE = re.compile(r"<cite[^>]*>(.*?)</cite>", re.S)
_SB = re.compile(r'class="sb_count"[^>]*>(.*?)</', re.S)
_CHARSET = re.compile(r"charset=([^\s;]+)", re.I)


def _plain(s):
    return _WS.sub(" ", _html.unescape(_TAG.sub(" ", s))).strip()


class _Guard(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _safe_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_Guard())


def _safe_url(u):
    p = urllib.parse.urlparse(u)
    if p.scheme not in ("http", "https"):
        raise ValueError("仅支持 http/https 链接")
    host = (p.hostname or "").lower()
    if not host:
        raise ValueError("链接缺少主机名")
    if host in BLACKLIST or any(host.endswith("." + b) for b in BLACKLIST):
        raise ValueError("该站点禁止抓取: " + host)
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise ValueError("无法解析主机名: " + host)
    for fam, _, _, _, sa in infos:
        try:
            ip = ipaddress.ip_address(sa[0].split("%")[0])
        except ValueError:
            continue
        for n in PRIVATE:
            try:
                if ip in n:
                    raise ValueError("禁止访问内网地址: " + str(ip))
            except TypeError:
                continue


def _get(url, timeout=TIMEOUT, max_bytes=MAX_HTML):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "close",
    })
    with _OPENER.open(req, timeout=timeout) as r:
        enc = (r.headers.get("Content-Encoding") or "").lower()
        ctype = (r.headers.get("Content-Type") or "").lower()
        raw = r.read(max_bytes)
    if enc == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    elif enc == "deflate":
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            try:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                pass
    m = _CHARSET.search(ctype)
    cs = m.group(1).strip("\"'") if m else "utf-8"
    try:
        text = raw.decode(cs, "replace")
    except LookupError:
        text = raw.decode("utf-8", "replace")
    del raw
    return text, ctype


def _unwrap(u):
    u = _html.unescape(u or "").strip()
    if u.startswith("//"):
        u = "https:" + u
    if "/ck/a" in u:
        for kv in urllib.parse.urlparse(u).query.split("&"):
            if kv.startswith("u="):
                v = kv[2:]
                if v.startswith("a1"):
                    v = v[2:]
                try:
                    real = base64.urlsafe_b64decode(
                        v + "=" * (-len(v) % 4)).decode("utf-8", "replace")
                    if real.startswith("http"):
                        return real
                except Exception:
                    pass
                break
    return u


def _parse_bing(text):
    total = None
    m = _SB.search(text)
    if m:
        d = re.sub(r"[^\d]", "", _plain(m.group(1)))
        if d:
            total = int(d)
    starts = [m.start() for m in _ITEM.finditer(text)]
    out = []
    for i, s in enumerate(starts):
        chunk = text[s:starts[i + 1] if i + 1 < len(starts) else len(text)]
        a = _H2A.search(chunk)
        if not a:
            continue
        title = _plain(a.group(2))
        url = _unwrap(a.group(1))
        if not title or not url:
            continue
        p = _P.search(chunk)
        snippet = _plain(p.group(1)) if p else ""
        c = _CITE.search(chunk)
        out.append({
            "title": title,
            "url": url,
            "snippet": snippet,
            "displayUrl": _plain(c.group(1)) if c else url,
        })
    return total, out


def _search(query, count, offset):
    url = BING_URL + "?" + urllib.parse.urlencode({"q": query, "first": offset + 1})
    text, _ = _get(url)
    total, items = _parse_bing(text)
    return total, items[:count]


def _html_to_text(s):
    s = _DROP.sub(" ", s)
    s = _TAG.sub(" ", s)
    s = _html.unescape(s)
    return _WS.sub(" ", s).strip()


def _crawl(url):
    _safe_url(url)
    text, ctype = _get(url, timeout=20, max_bytes=MAX_CRAWL)
    if "html" not in ctype and "text" not in ctype:
        raise ValueError("不是文本页面: " + ctype)
    body = _html_to_text(text)
    if len(body) < 50:
        raise ValueError("正文内容过少，可能被反爬或需要登录")
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS] + " …"
    return body


def _clamp(v, lo, hi, default):
    try:
        i = int(v)
    except (TypeError, ValueError):
        return default
    return lo if i < lo else (hi if i > hi else i)


def _fmt_search(query, total, items, offset):
    buf = ["搜索: " + query]
    if total:
        buf.append("共约 %d 条结果" % total)
    buf.append("")
    if not items:
        buf.append("未解析到结果，可能被限流或页面结构变化。")
        return "\n".join(buf)
    for i, r in enumerate(items):
        buf.append("[%d] %s" % (offset + i + 1, r["title"]))
        buf.append("    " + r["url"])
        if r["snippet"]:
            buf.append("    " + r["snippet"])
        buf.append("")
    return "\n".join(buf)


TOOLS = [
    {
        "name": "bing_search",
        "title": "必应中文搜索",
        "description": "用必应中文搜索引擎检索网页，返回标题、链接和摘要。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "description": "搜索关键词，例如：人工智能"},
                "count": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10, "description": "返回条数，默认 10"},
                "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "跳过前 N 条，用于翻页"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "crawl_webpage",
        "title": "抓取网页正文",
        "description": "抓取指定网页并提取正文纯文本（去除脚本/导航/页脚，正文截断到约 3000 字）。仅接受公网 http/https 地址；知乎、微博、微信、小红书、抖音、B站、CSDN 等站点被屏蔽。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 5,
                    "description": "要抓取的网址列表，最多 5 个",
                }
            },
            "required": ["urls"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
]


def _err(msg):
    return {"content": [{"type": "text", "text": msg}], "isError": True}


def _call_tool(name, args):
    if name == "bing_search":
        q = args.get("query")
        if not isinstance(q, str) or not q.strip():
            return _err("参数 query 必须是非空字符串")
        q = q.strip()
        count = _clamp(args.get("count"), 1, 50, 10)
        offset = _clamp(args.get("offset"), 0, 1000, 0)
        try:
            total, items = _search(q, count, offset)
        except Exception as e:
            return _err("搜索失败: %s" % e)
        return {
            "content": [{"type": "text", "text": _fmt_search(q, total, items, offset)}],
            "structuredContent": {"query": q, "totalResults": total, "results": items},
        }
    if name == "crawl_webpage":
        urls = args.get("urls")
        if not isinstance(urls, list) or not urls:
            return _err("参数 urls 必须是至少包含一个网址的数组")
        parts = []
        for u in [x for x in urls if isinstance(x, str)][:5]:
            try:
                parts.append("【%s】\n%s" % (u, _crawl(u)))
            except Exception as e:
                parts.append("【%s】\n抓取失败: %s" % (u, e))
        if not parts:
            return _err("参数 urls 中没有有效的网址")
        return {"content": [{"type": "text", "text": "\n\n".join(parts)}]}
    return _err("未知工具: %s" % name)


def _result(mid, res):
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def _rpc_err(mid, code, msg):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": msg}}


def handle(msg):
    if not isinstance(msg, dict):
        return _rpc_err(None, -32600, "Invalid Request")
    mid = msg.get("id")
    method = msg.get("method")
    if method is None:
        return None
    params = msg.get("params") or {}
    if mid is None:
        return None
    if method == "initialize":
        want = params.get("protocolVersion")
        pv = want if want in PROTO_VERSIONS else PROTO_VERSIONS[0]
        return _result(mid, {
            "protocolVersion": pv,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": "先用 bing_search 找链接，再用 crawl_webpage 读正文。",
        })
    if method == "ping":
        return _result(mid, {})
    if method == "tools/list":
        return _result(mid, {"tools": TOOLS})
    if method == "tools/call":
        return _result(mid, _call_tool(params.get("name"), params.get("arguments") or {}))
    if method == "resources/list":
        return _result(mid, {"resources": []})
    if method == "prompts/list":
        return _result(mid, {"prompts": []})
    return _rpc_err(mid, -32601, "Method not found: " + str(method))


def _dumps(o):
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"))


def serve_stdio():
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:
        pass
    out = sys.stdout
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            out.write(_dumps(_rpc_err(None, -32700, "Parse error")) + "\n")
            out.flush()
            continue
        resp = handle(msg)
        if resp is not None:
            out.write(_dumps(resp) + "\n")
            out.flush()


def serve_http(host, port):
    import threading

    reason = {200: "OK", 202: "Accepted", 400: "Bad Request",
              404: "Not Found", 405: "Method Not Allowed"}

    def send(conn, code, obj):
        body = _dumps(obj).encode("utf-8")
        head = ("HTTP/1.1 %d %s\r\nContent-Type: application/json; charset=utf-8\r\n"
                "Content-Length: %d\r\nConnection: close\r\n\r\n"
                % (code, reason.get(code, "OK"), len(body)))
        conn.sendall(head.encode("latin-1") + body)

    def handle_conn(conn):
        try:
            conn.settimeout(60)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(8192)
                if not chunk:
                    return
                data += chunk
                if len(data) > 65536:
                    send(conn, 400, {"error": "请求头过大"})
                    return
            head, _, rest = data.partition(b"\r\n\r\n")
            lines = head.split(b"\r\n")
            parts = lines[0].split(b" ")
            if len(parts) < 2:
                send(conn, 400, {"error": "非法请求行"})
                return
            method, path = parts[0], parts[1].split(b"?")[0].decode("latin-1")
            hdrs = {}
            for ln in lines[1:]:
                k, _, v = ln.partition(b":")
                hdrs[k.strip().lower()] = v.strip()
            if method == b"GET":
                if path in ("/health", "/healthz"):
                    send(conn, 200, {"status": "ok", "name": SERVER_INFO["name"]})
                else:
                    send(conn, 405, {"error": "只支持 POST /mcp"})
                return
            if method != b"POST":
                send(conn, 405, {"error": "只支持 POST /mcp"})
                return
            if path not in ("/mcp", "/"):
                send(conn, 404, {"error": "not found"})
                return
            try:
                n = int(hdrs.get(b"content-length", b"0"))
            except ValueError:
                n = 0
            if n <= 0 or n > 1048576:
                send(conn, 400, {"error": "请求体缺失或过大"})
                return
            body = rest
            while len(body) < n:
                chunk = conn.recv(n - len(body))
                if not chunk:
                    return
                body += chunk
            try:
                msg = json.loads(body)
            except ValueError:
                send(conn, 400, _rpc_err(None, -32700, "Parse error"))
                return
            if isinstance(msg, list):
                send(conn, 200, [r for r in (handle(m) for m in msg) if r is not None])
                return
            resp = handle(msg)
            if resp is None:
                conn.sendall(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n"
                             b"Connection: close\r\n\r\n")
                return
            send(conn, 200, resp)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(32)
    sys.stderr.write("bing-cn-lite listening on http://%s:%d/mcp\n" % (host, port))
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle_conn, args=(conn,), daemon=True).start()


def main(argv):
    if "--http" in argv:
        host = "0.0.0.0"
        try:
            port = int(os.environ.get("PORT") or 8765)
        except ValueError:
            port = 8765
        for a in argv:
            if a.startswith("--port="):
                port = int(a.split("=", 1)[1])
            elif a.startswith("--host="):
                host = a.split("=", 1)[1]
        serve_http(host, port)
    else:
        serve_stdio()


if __name__ == "__main__":
    main(sys.argv[1:])
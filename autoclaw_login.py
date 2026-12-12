#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🐾 AutoClaw 短信登录工具
------------------------------------------------------------
输入手机号 → 发送验证码 → 输入验证码 → 直接拿到 token 对。

用法:
  python autoclaw_login.py                      # 交互式登录
  python autoclaw_login.py PHONE                # 指定手机号
  python autoclaw_login.py PHONE CODE           # 指定手机号和验证码
  python autoclaw_login.py --note 主号          # 指定备注名（写进账号行）
  python autoclaw_login.py --verify             # 登录后校验 token 可用性
  python autoclaw_login.py --browser            # 打开本机网页，在网页里填手机号和验证码
  python autoclaw_login.py --browser --save-secret          # 登录成功后直接写进本仓库的 Secret AUTOCLAW_TOKENS
  python autoclaw_login.py --browser --save-secret 用户名/仓库名
                                           # 多账号：登录成功后在页面里点「继续添加下一个账号」

输出（直接作为 AUTOCLAW_TOKENS 的一行）:
  备注|token|refresh_token|device_id

仅依赖 requests。
"""
import hashlib
import os
import re
import sys
import time
import uuid

import requests

import urllib3
urllib3.disable_warnings()

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

CN_BASE = "https://autoglm-acceleration-api.zhipuai.cn"
SEND_CODE_PATH = "/userapi/v1/agent-send-code"
LOGIN_PATH = "/userapi/v1/agent-login"
TASK_LIST_PATH = "/autoclaw-proxy/proxy/autoclaw-task-list"

APP_ID = "100003"
APP_KEY = "38d2391985e2369a5fb8227d8e6cd5e5"
CLIENT_VERSION = "1.18.5"
AUTH_EXPIRED_CODES = (410000, 400000, 401001)


def log(msg):
    print("%s %s" % (time.strftime("[%H:%M:%S]"), msg), flush=True)


def mask_phone(phone):
    phone = str(phone or "")
    return phone[:3] + "****" + phone[-4:] if len(phone) >= 7 else phone


def normalize_phone(raw):
    text = re.sub(r"[\s\-]", "", str(raw or "").strip())
    if text.startswith("+86"):
        text = text[3:]
    elif text.startswith("86") and len(text) == 13:
        text = text[2:]
    if not re.fullmatch(r"1[3-9]\d{9}", text):
        raise ValueError("手机号格式不对，需要 11 位中国大陆号码")
    return text


def normalize_code(raw):
    text = str(raw or "").strip()
    if not re.fullmatch(r"\d{6}", text):
        raise ValueError("验证码格式不对，需要 6 位数字")
    return int(text)


def strip_bearer(token):
    token = str(token or "").strip()
    return token[7:].strip() if token.lower().startswith("bearer ") else token


def signed_headers(token=""):
    timestamp = str(int(time.time()))
    sign = hashlib.md5(("%s&%s&%s" % (APP_ID, timestamp, APP_KEY)).encode("utf-8")).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "X-Version": CLIENT_VERSION,
        "X-Product": "autoclaw",
        "X-Client-Type": "pc",
        "X-Harness-Type": "zcode",
        # 平台标识只认官方桌面端的 win / mac
        "X-Tm": "mac" if sys.platform == "darwin" else "win",
        "X-Lang": "zh-CN",
        "X-Channel": "official",
        "X-Auth-Appid": APP_ID,
        "X-Auth-TimeStamp": timestamp,
        "X-Auth-Sign": sign,
        "X-Trace-Id": uuid.uuid4().hex,
    }
    if token:
        headers["authorization"] = "Bearer %s" % token
    return headers


def request(method, url, headers=None, body=None, timeout=20, retries=2):
    last = None
    for attempt in range(retries):
        try:
            session = requests.Session()
            session.trust_env = False
            return session.request(method, url, headers=headers or {},
                                   json=body if body is not None else None,
                                   timeout=timeout, verify=False)
        except Exception as error:
            last = error
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("请求失败: %s" % last)


def json_of(response):
    try:
        return response.json()
    except Exception:
        return {}


def first_text(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def send_code(phone):
    log("📤 发送短信验证码到 %s ..." % mask_phone(phone))
    device_id = os.urandom(32).hex()
    response = request("POST", CN_BASE + SEND_CODE_PATH, headers=signed_headers(),
                       body={"phone": phone, "source_id": "autoclaw", "device_id": device_id})
    payload = json_of(response)
    code = payload.get("code")
    if code != 0:
        raise RuntimeError("发码失败（code=%s）：%s" % (
            code, first_text(payload.get("msg"), payload.get("message")) or "HTTP %s" % response.status_code))
    delivered = (payload.get("data") or {}).get("result") is True
    if not delivered:
        raise RuntimeError("发码失败：上游返回 result=false")
    log("✅ 验证码已发送")
    return device_id


def login_with_code(phone, code, device_id):
    log("🔐 提交验证码登录 ...")
    response = request("POST", CN_BASE + LOGIN_PATH, headers=signed_headers(),
                       body={"phone": phone, "code": code, "platform": "win",
                             "source_id": "autoclaw", "device_id": device_id})
    payload = json_of(response)
    status = payload.get("code")
    if status != 0:
        raise RuntimeError("登录失败（code=%s）：%s" % (
            status, first_text(payload.get("msg"), payload.get("message")) or "HTTP %s" % response.status_code))
    data = payload.get("data") or {}
    token = strip_bearer(first_text(data.get("access_token"), data.get("accessToken")))
    if not token:
        raise RuntimeError("登录成功但响应缺少 access_token")
    return {
        "token": token,
        "refresh_token": strip_bearer(first_text(data.get("refresh_token"), data.get("refreshToken"))),
        "device_id": device_id,
    }


def verify(token):
    log("🔎 校验 token ...")
    try:
        response = request("GET", CN_BASE + TASK_LIST_PATH, headers=signed_headers(token))
        payload = json_of(response)
        code = payload.get("code")
        if response.status_code == 200 and code == 0:
            log("✅ token 可用")
            return True
        if code in AUTH_EXPIRED_CODES or response.status_code == 401:
            log("⚠️ token 不被接受（登录态失效）")
        else:
            log("⚠️ 校验返回 HTTP %s / code=%s" % (response.status_code, code))
    except Exception as error:
        log("⚠️ 校验异常：%s" % error)
    return False


def run_browser_flow(save=None):
    """--browser：打开一个本机网页让用户填手机号和验证码，页面提交后由本工具完成登录。
    可以连续登录多个账号：每登录成功一个就调用 save(账号行) 保存，然后页面提示继续添加下一个。
    save 返回给页面看的提示文字；save 为 None 时只在终端输出。
    返回本次登录成功的账号行列表；一个都没登录成功时返回空列表。页面只监听 127.0.0.1。"""
    import html
    import threading
    import urllib.parse
    import webbrowser
    from http.server import BaseHTTPRequestHandler, HTTPServer

    state = {"device_id": "", "lines": [], "last_request": time.time(), "finished": False}
    # 保存动作放在主线程里做（GitHub 写入要几秒钟）。页面线程把账号行放进 pending，
    # 主线程取走并保存，结果按账号行放进 results；页面线程等到自己那一行的结果再响应。
    pending, results = [], {}

    def page(message="", with_code=False, phone="", is_error=False):
        body = PAGE_TEMPLATE
        if with_code:
            body = body.replace("<!--CODE_FORM-->", CODE_FORM)
        return (body.replace("{{MESSAGE}}", html.escape(message))
                    .replace("{{MESSAGE_CLASS}}", "err" if is_error else "msg")
                    .replace("{{PHONE}}", html.escape(phone)))

    def done_page(message):
        return (DONE_PAGE.replace("{{COUNT}}", str(len(state["lines"])))
                        .replace("{{MESSAGE}}", html.escape(message)))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send(self, body):
            state["last_request"] = time.time()
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.startswith("/next"):
                state["device_id"] = ""          # 下一个账号要重新获取验证码
                self._send(page())
            elif self.path.startswith("/finish"):
                state["finished"] = True         # 用户点了「全部完成」
                self._send(FINISH_PAGE)
            else:
                self._send(page())

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
            action = (form.get("action") or [""])[0]
            phone_hint = (form.get("phone") or [""])[0]
            has_code = bool(state.get("device_id"))
            try:
                if action == "send":
                    phone = normalize_phone(phone_hint)
                    state["device_id"] = send_code(phone)
                    self._send(page("验证码已发送，请查看手机短信。", with_code=True, phone=phone))
                elif action == "login":
                    phone = normalize_phone(phone_hint)
                    code = normalize_code((form.get("code") or [""])[0])
                    if not has_code:
                        raise ValueError("请先获取验证码")
                    credentials = login_with_code(phone, code, state.get("device_id", ""))
                    note = (form.get("note") or [""])[0].strip()
                    line = "|".join([note or mask_phone(phone), credentials["token"],
                                     credentials["refresh_token"], credentials["device_id"]])
                    state["lines"].append(line)
                    state["device_id"] = ""
                    pending.append(line)
                    for _wait in range(300):            # 最多等 60 秒
                        if line in results:
                            break
                        time.sleep(0.2)
                    self._send(done_page(results.get(line, "保存还没完成，请回到对话窗口查看。")))
                else:
                    self._send(page())
            except ValueError as error:
                self._send(page(str(error), with_code=has_code, phone=phone_hint, is_error=True))
            except Exception as error:
                state["error"] = str(error)
                self._send(page("登录没有成功：%s" % error, with_code=has_code,
                                phone=phone_hint, is_error=True))

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    url = "http://127.0.0.1:%d/" % server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print("👉 已打开登录页面（本机 %s）。请在页面里输入手机号和短信验证码。" % url)
    print("   有多个账号时，登录成功后在页面里点「继续添加下一个账号」。")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    try:
        while True:
            time.sleep(0.2)
            if pending:
                # 一笔新登录：由主线程保存，结果回传给页面
                line = pending.pop(0)
                message = "凭据已经交给登录工具保存。"
                if save is not None:
                    try:
                        message = save(line) or message
                    except Exception as error:
                        message = "保存时出了问题：%s" % error
                log("✅ 第 %d 个账号登录成功：%s" % (len(state["lines"]), line.split("|")[0]))
                results[line] = message
                state["last_request"] = time.time()
            elif state.get("finished") or time.time() - state["last_request"] > (90 if state["lines"] else 600):
                break                   # 点了「全部完成」就结束；否则登录过一个账号后页面 90 秒没动静、或一直没登录满 10 分钟时结束
    finally:
        server.shutdown()
        server.server_close()           # 释放监听端口
    return list(state["lines"])


PAGE_TEMPLATE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AutoClaw 登录</title>
<style>
body{font-family:system-ui,"Microsoft YaHei",sans-serif;background:#f6f7f9;margin:0;padding:48px 16px;color:#222}
.card{max-width:420px;margin:0 auto;background:#fff;border-radius:12px;padding:28px 28px 24px;
box-shadow:0 2px 12px rgba(0,0,0,.08)}h1{font-size:20px;margin:0 0 6px}
p{color:#666;font-size:14px;margin:0 0 18px;line-height:1.6}
label{display:block;font-size:13px;color:#555;margin:14px 0 6px}
input{width:100%;box-sizing:border-box;font-size:16px;padding:10px 12px;border:1px solid #ccc;border-radius:8px}
button{margin-top:20px;width:100%;font-size:16px;padding:12px;border:0;border-radius:8px;background:#2f6fed;color:#fff;cursor:pointer}
.msg{margin-top:14px;font-size:14px;color:#2e7d32}.err{color:#c62828}
</style></head><body><div class="card">
<h1>🐾 AutoClaw 登录</h1>
<p>输入手机号并获取短信验证码。登录成功后，凭据会自动保存到你的 GitHub 仓库，这个页面不会显示它。</p>
<form method="post" action="/">
<input type="hidden" name="action" value="send">
<label>手机号</label><input name="phone" value="{{PHONE}}" placeholder="11 位手机号" autocomplete="tel" required>
<button type="submit">获取验证码</button></form>
<!--CODE_FORM-->
<div class="msg {{MESSAGE_CLASS}}">{{MESSAGE}}</div>
</div></body></html>"""

CODE_FORM = """<form method="post" action="/">
<input type="hidden" name="action" value="login">
<input type="hidden" name="phone" value="{{PHONE}}">
<label>短信验证码</label><input name="code" inputmode="numeric" maxlength="6" placeholder="6 位数字" autocomplete="one-time-code" required>
<label>备注（可选，方便区分账号）</label><input name="note" placeholder="例如：主号">
<button type="submit">登录</button></form>"""

DONE_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AutoClaw 登录成功</title>
<style>body{font-family:system-ui,"Microsoft YaHei",sans-serif;background:#f6f7f9;margin:0;padding:48px 16px;color:#222}
.card{max-width:420px;margin:0 auto;background:#fff;border-radius:12px;padding:32px;box-shadow:0 2px 12px rgba(0,0,0,.08);text-align:center}
h1{font-size:20px;margin:0 0 10px}p{color:#666;font-size:14px;line-height:1.7}
.actions{display:flex;gap:12px;margin-top:22px}
button{flex:1;font-size:16px;padding:12px;border:0;border-radius:8px;cursor:pointer}
.primary{background:#2f6fed;color:#fff}.secondary{background:#eef1f5;color:#222}</style></head>
<body><div class="card" id="card"><h1>✅ AutoClaw 登录成功</h1>
<p>本次已登录 {{COUNT}} 个账号。{{MESSAGE}}</p>
<div class="actions">
<button class="primary" onclick="location.href='/next'">继续添加下一个账号</button>
<button class="secondary" onclick="location.href='/finish'">全部完成</button>
</div></div></body></html>"""

FINISH_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AutoClaw 登录完成</title>
<style>body{font-family:system-ui,"Microsoft YaHei",sans-serif;background:#f6f7f9;margin:0;padding:60px 16px;color:#222}
p{text-align:center;color:#666;font-size:15px}</style></head>
<body><p>✅ 登录工具已经结束。可以关闭这个页面，回到对话窗口继续。</p></body></html>"""


def main():
    args = sys.argv[1:]
    do_verify = "--verify" in args
    note = ""
    if "--note" in args:
        try:
            note = args[args.index("--note") + 1]
        except Exception:
            note = ""
    positional = []
    skip_next = False
    for item in args:
        if skip_next:
            skip_next = False
            continue
        if item == "--note":
            skip_next = True
            continue
        if item.startswith("--"):
            continue
        positional.append(item)

    print("╔══════════════════════════════════════════╗")
    print("║ 🐾 AutoClaw 短信登录                      ║")
    print("╚══════════════════════════════════════════╝")

    if "--browser" in args:
        # --save-secret [仓库]：每登录成功一个账号，就把它写进仓库的 Secret，不在终端显示凭据
        save_repo = None
        if "--save-secret" in args:
            save_repo = ""
            try:
                candidate = args[args.index("--save-secret") + 1].strip()
                if candidate and not candidate.startswith("--"):
                    save_repo = candidate
            except Exception:
                pass

        def save(line):
            if save_repo is None:
                # 没有指定 --save-secret：只把账号行输出到终端，由用户自己填写
                print("-" * 50)
                print(line)
                print("-" * 50)
                return "账号凭据已在终端输出。"
            import save_secret
            if save_secret.save_or_print("AUTOCLAW_TOKENS", line, save_repo, default_note=None):
                return "凭据已写入 GitHub 仓库的 Secret「AUTOCLAW_TOKENS」。"
            return "写入 Secret 失败，账号凭据已在终端输出，需要手动填写。"

        lines = run_browser_flow(save)
        if not lines:
            print("❌ 没有完成登录（页面超时或被关闭）")
            return 1
        print("✅ 本次共登录成功 %d 个账号" % len(lines))
        return 0

    phone = normalize_phone(positional[0]) if positional else ""
    code = positional[1] if len(positional) > 1 else ""
    if not phone:
        phone = normalize_phone(input("📱 请输入手机号: ").strip())
    device_id = send_code(phone)
    code = normalize_code(code) if code else normalize_code(input("📩 请输入收到的验证码: ").strip())

    credentials = login_with_code(phone, code, device_id)
    log("✅ 登录成功")
    if do_verify:
        verify(credentials["token"])

    env_line = "|".join([note or mask_phone(phone), credentials["token"],
                         credentials["refresh_token"], credentials["device_id"]])
    print("\n" + "-" * 50)
    print("✅ 将下面这行作为 AUTOCLAW_TOKENS 的内容（多账号每行一条）")
    print("-" * 50)
    print(env_line)
    print("-" * 50)
    if not credentials["refresh_token"]:
        print("ℹ️ 上游没有返回 refresh_token，token 过期后需要重新登录")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消")
        sys.exit(130)
    except Exception as error:
        print("❌ %s" % error)
        sys.exit(1)

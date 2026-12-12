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

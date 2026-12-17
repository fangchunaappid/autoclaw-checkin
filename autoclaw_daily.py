#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🐾 AutoClaw 每日签到（国内版）· GitHub Actions 单文件脚本
------------------------------------------------------------
原理：
  自 2026-12-17 起，上游下线了旧的通用任务接口
  （/autoclaw-proxy/proxy/autoclaw-task-list 与 -task-complete 均返回 404），
  签到改走 AutoClaw 2.6 客户端的「连续签到」卡片：
    GET  {host}/asset-operation/api/v1/checkin/card   读卡片（连签天数 / 领取状态）
    POST {host}/asset-operation/api/v1/checkin/claim  领取当天奖励 {"client_request_id": ...}
  card 路由不可用时仍回落到旧任务接口，兼容上游回滚。
  token 过期（code 400000 / 410000）时，用 refresh_token 自动续期后重试。
  续期会轮换 token，新值写回本地状态文件；Actions 上用加密缓存跨运行保存。

🔑 环境变量
  AUTOCLAW_TOKENS       【必填】多账号用换行或 & 分隔，每条：
       备注|token|refresh_token|device_id        （autoclaw_login.py 输出的写法）
       token|refresh_token|device_id
       token
     备注里不要写 | 。token 带不带 "Bearer " 前缀都可以。
  AUTOCLAW_FORCE_PUSH    【可选】=1 时即使全部「今日已签」也推送（手动自测用）

  推送通道（均可选）：FEISHU_WEBHOOK / PUSHPLUS_TOKEN / BARK_URL /
                     WECOM_WEBHOOK / DINGTALK_WEBHOOK / DINGTALK_SECRET

⌨️ 命令
  python autoclaw_daily.py                正常签到
  python autoclaw_daily.py --refresh-only 只续期并保存
  python autoclaw_daily.py --only 2       只跑第 2 个账号
  python autoclaw_daily.py --no-notify    不推送

📄 依赖：requests
"""
import base64
import datetime
import hashlib
import hmac
import json
import os
import platform as host_platform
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

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
USERAPI = "https://autoglm-acceleration-api.zhipuai.cn"
# 2.6 签到卡片：国内 release 先走加速域名，autoglm-api.zhipuai.cn 作为备用（两条路由都在）
CHECKIN_HOSTS = ("https://autoglm-acceleration-api.zhipuai.cn", "https://autoglm-api.zhipuai.cn")
CHECKIN_CARD_PATH = "/asset-operation/api/v1/checkin/card"
CHECKIN_CLAIM_PATH = "/asset-operation/api/v1/checkin/claim"
TASK_COMPLETE_PATH = "/autoclaw-proxy/proxy/autoclaw-task-complete"
TASK_LIST_PATH = "/autoclaw-proxy/proxy/autoclaw-task-list"
REFRESH_PATH = "/userapi/v1/refresh"
REFRESH_FALLBACK_PATH = "/userapi/v1/agent-refresh"
USER_INFO_PATH = "/userapi/v1/user-info"
LEDGERS_PATH = ("/agent-assetmgr/api/v1/ledgers_std?asset_type=point&wallet_type=all"
                "&cursor=&page_size=50&flow_direction=income")
TASK_ID = "daily_signin"

APP_ID = "100003"
APP_KEY = "38d2391985e2369a5fb8227d8e6cd5e5"
CLIENT_VERSION = "1.18.5"
# 签到卡片的 2.6 客户端指纹（官方 2.6.0 国内包；UA 缺了会被 WAF 拒绝）
CHECKIN_VERSION = "2.6.0"
CHECKIN_CHROME = "152.0.7977.130"
CHECKIN_ELECTRON = "44.7.0"
AUTH_EXPIRED_CODES = (410000, 400000, 401001)
STORE_FILE = os.path.join(SCRIPT_DIR, "autoclaw_tokens.json")

# 活动福利：没有领取接口，由服务端在客户端登录时自动入账。
# 真实流水里：签到活动奖励的 activity_id 是 autoclaw_checkin_daily（另带 checkin_date），
# 新用户 1~7 天奖励的 activity_id 是 autoclaw_new_user_day_1_to_7_bonus…，event_type 形如
# autoclaw_new_user_day_2_active。它们的 grant_date 是活动配置日期（2026-09-22），不是入账日期，
# 不能用它判断「今天到没到账」；入账时间在 occurred_at / event_time 里。
# 判据：入账时间是今天（北京时间），且 activity_id 或 event_type 带有活动前缀。
ACTIVE_EVENT_TYPE_PREFIXES = ("autoclaw_user_active", "autoclaw_user_signup_day", "autoclaw_new_user_day")
ACTIVE_ACTIVITY_PREFIXES = ("autoclaw_user_active_reward", "autoclaw_user_active_bonus",
                            "autoclaw_new_user_day_1_to_7_bonus", "autoclaw_checkin_daily")
PROMOTION_SETTLE_SECONDS = 1.5

CN_TZ = datetime.timezone(datetime.timedelta(hours=8))
ONLY = None
REFRESH_ONLY = False
NO_NOTIFY = False


def log(msg):
    print("%s %s" % (datetime.datetime.now(CN_TZ).strftime("[%H:%M:%S]"), msg), flush=True)


def mask(text, keep=6):
    text = str(text or "")
    if len(text) <= keep + 4:
        return text
    return text[:keep] + "****" + text[-4:]


def strip_bearer(token):
    token = (token or "").strip()
    if token.lower().startswith("bearer "):
        return token[7:].strip()
    return token


def split_accounts(raw):
    out = []
    for chunk in (raw or "").replace("&", "\n").splitlines():
        chunk = chunk.strip().strip('"\'')
        if chunk and not chunk.startswith("#"):
            out.append(chunk)
    return out


def looks_like_token(value):
    value = (value or "").strip()
    return (value.lower().startswith(("eyj", "bearer ")) or value.count(".") >= 2
            or len(value) > 80)


def first_text(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
    return ""


def request(method, url, headers=None, body=None, timeout=20, retries=3):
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


def signed_headers(token):
    """与官方桌面端一致的公共请求头（含 AppId + 时间戳 + MD5 签名）。"""
    timestamp = str(int(time.time()))
    sign = hashlib.md5(("%s&%s&%s" % (APP_ID, timestamp, APP_KEY)).encode("utf-8")).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "X-Version": CLIENT_VERSION,
        "X-Product": "autoclaw",
        "X-Client-Type": "pc",
        "X-Harness-Type": "zcode",
        # 平台标识只认官方桌面端的 win / mac；Linux（Actions 容器）回落 win，发 linux 会被部分账号 403
        "X-Tm": "mac" if host_platform.system().lower() == "darwin" else "win",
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


def checkin_platform():
    """X-Tm 与 Chromium UA 的平台段：官方桌面端 darwin=mac、win32=win、其余 linux。"""
    system = host_platform.system().lower()
    if system == "darwin":
        return "mac", "Macintosh; Intel Mac OS X 10_15_7"
    if system == "windows":
        return "win", "Windows NT 10.0; Win64; x64"
    return "linux", "X11; Linux x86_64"


def checkin_headers(token):
    """AutoClaw 2.6 客户端访问签到卡片的请求头（zwork/Chromium UA + 同一套 MD5 签名）。"""
    timestamp = str(int(time.time()))
    sign = hashlib.md5(("%s&%s&%s" % (APP_ID, timestamp, APP_KEY)).encode("utf-8")).hexdigest()
    tm, ua_os = checkin_platform()
    user_agent = ("Mozilla/5.0 (%s) AppleWebKit/537.36 (KHTML, like Gecko) zwork/%s "
                  "Chrome/%s Electron/%s Safari/537.36"
                  % (ua_os, CHECKIN_VERSION, CHECKIN_CHROME, CHECKIN_ELECTRON))
    headers = {
        "Accept": "application/json",
        "User-Agent": user_agent,
        "X-Version": CHECKIN_VERSION,
        "X-Tm": tm,
        "X-Product": "autoclaw",
        "X-Auth-Appid": APP_ID,
        "X-Auth-TimeStamp": timestamp,
        "X-Auth-Sign": sign,
        "X-Lang": "zh-CN",
        "X-Channel": "official",
        "X-Request-ID": str(uuid.uuid4()),
        "x-trace-id": str(uuid.uuid4()),
    }
    if token:
        headers["Authorization"] = "Bearer %s" % token
    return headers


class AuthExpired(RuntimeError):
    """签到卡片接口明确返回登录态失效，需要续期后重试。"""


# ---------- token 存储与续期（续期会轮换 token，必须落盘才能二次运行） ----------

def token_fp(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def load_store():
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_store(store):
    try:
        with open(STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump(store, handle, ensure_ascii=False, indent=2)
    except Exception as error:
        log("⚠️ token 存储写入失败: %s" % error)


def apply_store(account):
    """用状态文件里轮换后的最新 token 覆盖 Secret 里的旧值。"""
    store = load_store()
    keys = [token_fp(account["refresh"])] if account.get("refresh") else []
    keys.append(token_fp(account["access"]))
    for key in keys:
        saved = store.get(key)
        if isinstance(saved, dict) and saved.get("access"):
            account["access"] = saved["access"]
            account["refresh"] = saved.get("refresh") or account.get("refresh", "")
            account["device_id"] = saved.get("device_id") or account.get("device_id", "")
            return True
    return False


def persist(account):
    store = load_store()
    # 同时登记「原始 Secret 值」与「当前值」的指纹：下次运行无论从哪个值起步都能命中
    keys = [token_fp(account.get("seed_refresh"))] if account.get("seed_refresh") else []
    keys.append(token_fp(account["seed_access"]))
    if account.get("refresh"):
        keys.append(token_fp(account["refresh"]))
    keys.append(token_fp(account["access"]))
    value = {"access": account["access"], "refresh": account.get("refresh", ""),
             "device_id": account.get("device_id", ""), "note": account.get("note", ""),
             "at": int(time.time())}
    for key in keys:
        store[key] = value
    save_store(store)


def refresh_account(account):
    refresh = account.get("refresh", "")
    if not refresh:
        raise RuntimeError("账号没有 refresh_token，无法续期")
    for path in (REFRESH_PATH, REFRESH_FALLBACK_PATH):
        body = {"refresh_token": refresh, "source_id": "autoclaw"}
        if account.get("device_id"):
            body["device_id"] = account["device_id"]
        response = request("POST", USERAPI + path, headers=signed_headers(account["access"]), body=body)
        payload = json_of(response)
        code = payload.get("code")
        if code == 400002 and path == REFRESH_PATH:
            continue                     # 签名校验失败 → 降级 agent-refresh
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        access = strip_bearer(first_text(data.get("access_token"), data.get("accessToken"),
                                         data.get("token")))
        if response.status_code == 200 and code == 0 and access:
            account["access"] = access
            new_refresh = strip_bearer(first_text(data.get("refresh_token"), data.get("refreshToken")))
            if new_refresh:
                account["refresh"] = new_refresh
            persist(account)
            log("   🔄 token 已续期并保存")
            return True
        message = first_text(payload.get("msg"), payload.get("message")) or ("HTTP %s" % response.status_code)
        raise RuntimeError("续期失败 code=%s msg=%s" % (code, message))
    raise RuntimeError("续期失败：refresh 与 agent-refresh 均未通过")


# ---------- 上游协议 ----------

def call_task_complete(account):
    return request("POST", USERAPI + TASK_COMPLETE_PATH,
                   headers=signed_headers(account["access"]), body={"task_id": TASK_ID})


def task_list_hint(account):
    """只读任务清单：签到接口结果模糊时，用来确认「今日已完成」。"""
    try:
        response = request("GET", USERAPI + TASK_LIST_PATH, headers=signed_headers(account["access"]))
        payload = json_of(response)
        if payload.get("code") not in (0, None):
            return ""
        rows = payload.get("data")
        if not isinstance(rows, list):
            return ""
        for row in rows:
            if isinstance(row, dict) and row.get("task_id") == TASK_ID and row.get("completed") is True:
                return "任务清单显示今日已完成"
    except Exception:
        pass
    return ""


def auth_expired(payload, response):
    """登录态失效：业务码 400000 / 410000 / 401001，或 HTTP 401。"""
    if response.status_code == 401:
        return True
    return payload.get("code") in AUTH_EXPIRED_CODES


def _points_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0


def card_streak(value):
    """连签天数：卡片与领取结果里可能是数字，也可能是对象。"""
    if isinstance(value, dict):
        for key in ("projected_current_streak_days", "current_streak_days", "streak_days", "days"):
            if value.get(key) is not None:
                return _points_int(value[key])
        return 0
    return _points_int(value)


def _claimed_message(prefix, amount, streak):
    text = prefix
    if prefix == "今天已签到" and amount > 0:
        text += "，今日到账 %d 积分" % amount
    elif amount > 0:
        text += "，获得 %d 积分" % amount
    if streak > 0:
        text += "（连签 %d 天）" % streak
    return text


def checkin_via_card(account):
    """AutoClaw 2.6 的连续签到卡片。

    返回 (是否本次新签到, 是否无异常, 说明文字)；
    所有 host 都没有这条路由时返回 None，交给旧任务接口兜底。
    """
    last_error = ""
    for host in CHECKIN_HOSTS:
        try:
            response = request("GET", host + CHECKIN_CARD_PATH, headers=checkin_headers(account["access"]))
        except Exception as error:
            last_error = str(error)
            continue
        payload = json_of(response)
        if auth_expired(payload, response):
            raise AuthExpired()
        code = payload.get("code")
        if not isinstance(code, int) or response.status_code >= 500:
            last_error = "card HTTP %s" % response.status_code
            continue
        if code != 0:
            last_error = "card code=%s %s" % (code, first_text(payload.get("msg"), payload.get("message")))
            continue
        card = payload.get("data") if isinstance(payload.get("data"), dict) else None
        if card is None:
            last_error = "card 无 data"
            continue
        if card.get("card_visible") is not True:
            return False, True, "当前没有可领取的签到奖励（卡片未开放）"

        daily = card.get("daily") if isinstance(card.get("daily"), dict) else {}
        streak = card_streak(daily.get("streak"))
        amount = _points_int(card.get("claimed_amount"))
        status = str(card.get("claim_status") or "")
        if status == "claimed":
            return False, True, _claimed_message("今天已签到", amount, streak)
        if status == "processing":
            return False, False, "签到奖励发放中，稍后再查"

        try:
            claimed_response = request("POST", host + CHECKIN_CLAIM_PATH,
                                       headers=checkin_headers(account["access"]),
                                       body={"client_request_id": str(uuid.uuid4())})
        except Exception as error:
            return False, False, "签到领取请求失败：%s" % error
        claimed = json_of(claimed_response)
        claimed_code = claimed.get("code")
        if auth_expired(claimed, claimed_response):
            raise AuthExpired()
        if claimed_response.status_code != 200:
            return False, False, "签到领取接口返回 HTTP %s" % claimed_response.status_code
        if claimed_code != 0:
            message = first_text(claimed.get("msg"), claimed.get("message")) or "签到领取失败"
            if claimed_code == 650304:
                return False, True, _claimed_message("今天已签到", amount, streak)
            if claimed_code == 650301:
                return False, True, "当前没有可参与的签到活动"
            if claimed_code == 650302:
                return False, False, "签到奖励发放中，稍后再查"
            if claimed_code == 650303:
                return False, False, "签到身份校验不可用，稍后重试"
            return False, False, "签到领取失败 code=%s %s" % (claimed_code, message)

        data = claimed.get("data") if isinstance(claimed.get("data"), dict) else {}
        amount = _points_int(data.get("claimed_amount")) or amount
        streak = card_streak(data.get("streak")) or streak
        result = str(data.get("result") or "")
        items = data.get("items") if isinstance(data.get("items"), list) else []
        replayed = bool(items) and all(
            isinstance(item, dict) and item.get("replayed") is True for item in items)
        if result == "partial_success":
            return True, False, _claimed_message("签到部分到账", amount, streak) + "，其余稍后重试"
        if result and result != "success":
            return False, False, "签到领取失败（%s）" % result
        if replayed:
            return False, True, _claimed_message("今天已签到", amount, streak)
        return True, True, _claimed_message("签到成功", amount, streak)

    if last_error:
        log("   ⚠️ 签到卡片接口不可用（%s），尝试旧任务接口" % last_error)
    return None


def do_checkin(account):
    """先走 2.6 签到卡片；路由不存在时回落到旧任务接口。"""
    for attempt in (0, 1):
        try:
            result = checkin_via_card(account)
        except AuthExpired:
            if attempt == 0 and account.get("refresh"):
                try:
                    refresh_account(account)
                    continue
                except Exception as error:
                    return False, False, "登录态已过期且续期失败：%s" % error
            return False, False, "登录态已过期，请重新运行 autoclaw_login.py 登录并更新 AUTOCLAW_TOKENS"
        if result is not None:
            return result
        break
    return legacy_task_checkin(account)


def legacy_task_checkin(account):
    """返回 (是否本次新签到, 是否无异常, 说明文字)。"""
    response = call_task_complete(account)
    payload = json_of(response)
    code = payload.get("code")

    if auth_expired(payload, response):
        if account.get("refresh"):
            try:
                refresh_account(account)
                response = call_task_complete(account)
                payload = json_of(response)
                code = payload.get("code")
            except Exception as error:
                return False, False, "登录态已过期且续期失败：%s" % error
        if auth_expired(payload, response):
            return False, False, "登录态已过期，请重新运行 autoclaw_login.py 登录并更新 AUTOCLAW_TOKENS"

    if response.status_code != 200:
        return False, False, "签到接口返回 HTTP %s" % response.status_code
    if code not in (0, None):
        message = first_text(payload.get("msg"), payload.get("message")) or "签到失败"
        return False, False, "签到失败 code=%s %s" % (code, message)

    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    already = data.get("already_completed") is True
    reported = data.get("success") is True
    reward = data.get("reward_points") or 0
    try:
        reward = int(reward)
    except Exception:
        reward = 0

    if reward > 0 or (reported and not already):
        return True, True, "签到成功，获得 %d 积分" % reward
    if already:
        return False, True, "今天已签到"
    hint = task_list_hint(account)
    if hint:
        return False, True, "今天已签到（%s）" % hint
    return False, False, "签到未领取（上游未返回成功标记）"


def today_key():
    return datetime.datetime.now(CN_TZ).strftime("%Y-%m-%d")


def _entry_day(entry):
    """这条流水的入账日期（北京时间），读不出来时返回空串。
    优先用 metadata.event_time（秒级时间戳），其次用 occurred_at（ISO 时间，带 +08:00）。"""
    meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
    stamp = str(meta.get("event_time") or "").strip()
    if stamp.isdigit():
        return datetime.datetime.fromtimestamp(int(stamp), CN_TZ).strftime("%Y-%m-%d")
    text = str(entry.get("occurred_at") or "").strip()
    # 形如 2026-12-13T00:00:08.145+08:00：取前 19 位（去掉小数秒）和末尾的时区，交给 fromisoformat
    head, rest = text[:19], text[19:]
    offset = ""
    for index, char in enumerate(rest):
        if char in "+-":
            offset = rest[index:]
            break
    try:
        moment = datetime.datetime.fromisoformat(head + offset)
    except ValueError:
        return ""
    return moment.astimezone(CN_TZ).strftime("%Y-%m-%d")


def _promotion_entry(entry, today):
    """这条流水是不是今天的活动福利入账；命中返回积分值。"""
    if not isinstance(entry, dict):
        return None
    meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
    if _entry_day(entry) != today:
        return None
    event_type = str(meta.get("event_type") or "")
    activity_id = str(meta.get("activity_id") or "")
    if not (event_type.startswith(ACTIVE_EVENT_TYPE_PREFIXES)
            or activity_id.startswith(ACTIVE_ACTIVITY_PREFIXES)):
        return None
    try:
        return int(entry.get("amount") or 0)
    except Exception:
        return 0


def promotion_status(account):
    """读积分流水，判断今天的活动福利到没到账。失败返回 None（不阻断签到）。"""
    try:
        response = request("GET", USERAPI + LEDGERS_PATH, headers=signed_headers(account["access"]))
        payload = json_of(response)
    except Exception:
        return None
    if response.status_code != 200 or payload.get("code") not in (0, None):
        return None
    entries = ((payload.get("data") or {}).get("entries") or []) if isinstance(payload.get("data"), dict) else []
    matched = [item for item in (_promotion_entry(entry, today_key()) for entry in entries) if item]
    if not matched:
        return {"granted": False}
    return {"granted": True, "points": sum(matched)}


def points_balance(account):
    """当前积分余额：每条流水带所属钱包的入账后余额（wallet_instance_balance_after），
    流水按时间倒序，按钱包各取最新一条相加。读不出来返回 None。"""
    try:
        response = request("GET", USERAPI + LEDGERS_PATH, headers=signed_headers(account["access"]))
        payload = json_of(response)
    except Exception:
        return None
    if response.status_code != 200 or payload.get("code") not in (0, None):
        return None
    entries = ((payload.get("data") or {}).get("entries") or []) if isinstance(payload.get("data"), dict) else []
    latest = {}
    for entry in entries:
        wallet_id = entry.get("wallet_id")
        if not wallet_id or wallet_id in latest:
            continue
        meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        try:
            latest[wallet_id] = int(meta.get("wallet_instance_balance_after"))
        except (TypeError, ValueError):
            pass
    return sum(latest.values()) if latest else None


def balance_note(account):
    """当前积分余额的说明文字：'当前积分余额 N' 或 '积分余额读取失败'。
    返回 (余额或 None, 说明文字)。"""
    balance = points_balance(account)
    if balance is None:
        return None, "积分余额读取失败"
    return balance, "当前积分余额 %d" % balance


def trigger_login_active(account):
    """打一发客户端启动同款的「登录」user-info，触发活动福利发放；失败只记日志。"""
    if not account.get("access"):
        return False
    body = {"source_id": "autoclaw", "device_id": account.get("device_id", "")}
    try:
        response = request("POST", USERAPI + USER_INFO_PATH,
                           headers=signed_headers(account["access"]), body=body)
        payload = json_of(response)
        return response.status_code == 200 and payload.get("code") in (0, None)
    except Exception:
        return False


def with_promotion(account, new, ok, message):
    """在签到结果后附加活动福利状态；未到账则先打一发登录触发再复核。"""
    status = promotion_status(account)
    if status is None:
        return new, ok, message
    if not status.get("granted"):
        if trigger_login_active(account):
            time.sleep(PROMOTION_SETTLE_SECONDS)
            retry = promotion_status(account)
            if retry is not None:
                status = retry
    if status.get("granted"):
        return new, ok, "%s；活动福利 +%s 已到账" % (message, status.get("points") or 0)
    return new, ok, "%s；活动福利今天尚未到账" % message


# ---------- 推送 ----------

def post_json(url, payload, timeout=20):
    session = requests.Session()
    session.trust_env = False
    return session.post(url, json=payload, timeout=timeout, verify=False)


def _env(name):
    return os.environ.get(name, "").strip()


def notify_feishu(title, content):
    webhook = _env("FEISHU_WEBHOOK")
    if not webhook:
        return False
    try:
        payload = json.dumps({"msg_type": "text", "content": {"text": "%s\n%s" % (title, content)}}).encode("utf-8")
        session = requests.Session()
        session.trust_env = False
        answer = session.post(webhook, data=payload, timeout=15, verify=False,
                              headers={"Content-Type": "application/json"})
        return answer.status_code == 200 and json_of(answer).get("code") == 0
    except Exception:
        return False


def notify_pushplus(title, content):
    token = _env("PUSHPLUS_TOKEN")
    if not token:
        return False
    try:
        text = (content[:18000] + "\n...(已截断)") if len(content) > 18000 else content
        answer = post_json("https://www.pushplus.plus/send",
                           {"token": token, "title": title, "content": text, "template": "txt"})
        return str(json_of(answer).get("code")) == "200"
    except Exception:
        return False


def notify_bark(title, content):
    endpoint = _env("BARK_URL").rstrip("/")
    if not endpoint:
        return False
    try:
        answer = post_json(endpoint, {"title": title, "body": content, "group": "AutoClaw"})
        return json_of(answer).get("code") == 200
    except Exception:
        return False


def notify_wecom(title, content):
    hook = _env("WECOM_WEBHOOK")
    if not hook:
        return False
    if not hook.startswith("http"):
        hook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + hook
    try:
        answer = post_json(hook, {"msgtype": "text",
                                  "text": {"content": ("%s\n%s" % (title, content))[:2000]}})
        return json_of(answer).get("errcode") == 0
    except Exception:
        return False


def notify_dingtalk(title, content):
    hook = _env("DINGTALK_WEBHOOK")
    if not hook:
        return False
    try:
        secret = _env("DINGTALK_SECRET")
        if secret:
            stamp = str(int(time.time() * 1000))
            digest = hmac.new(secret.encode(), ("%s\n%s" % (stamp, secret)).encode(),
                              hashlib.sha256).digest()
            hook += ("&" if "?" in hook else "?") + "timestamp=%s&sign=%s" % (
                stamp, requests.utils.quote(base64.b64encode(digest)))
        answer = post_json(hook, {"msgtype": "text",
                                  "text": {"content": "%s\n%s" % (title, content)}})
        return json_of(answer).get("errcode") == 0
    except Exception:
        return False


def notify_all(title, content):
    """逐个渠道推送，并把结果写进日志：推送失败时让人看得见，而不是显示成「未配置」。"""
    handlers = (("飞书", notify_feishu), ("PushPlus", notify_pushplus), ("Bark", notify_bark),
                ("企业微信", notify_wecom), ("钉钉", notify_dingtalk))
    attempted, delivered = [], []
    for name, handler in handlers:
        try:
            if handler(title, content):
                delivered.append(name)
                continue
            # 没有配置该渠道时 handler 直接返回 False；配置了但发送失败也返回 False，
            # 用渠道自己的配置变量把两者区分开
            if _push_channel_configured(name):
                attempted.append(name)
        except Exception as error:
            log("⚠️ %s推送异常：%s" % (name, error))
            attempted.append(name)
    if delivered:
        log("📣 已推送：%s" % "、".join(delivered))
    if attempted:
        log("⚠️ 推送失败：%s（签到结果见上方日志）" % "、".join(attempted))
    if not delivered and not attempted:
        log("（未配置推送渠道，本次只记录日志）")


def _push_channel_configured(name):
    variable = {"飞书": "FEISHU_WEBHOOK", "PushPlus": "PUSHPLUS_TOKEN", "Bark": "BARK_URL",
                "企业微信": "WECOM_WEBHOOK", "钉钉": "DINGTALK_WEBHOOK"}.get(name, "")
    return bool(variable and _env(variable))


# ---------- 账号解析与主流程 ----------

def parse_accounts(raw):
    accounts = []
    for index, line in enumerate(split_accounts(raw), 1):
        parts = [strip_bearer(part) if i > 0 else part.strip()
                 for i, part in enumerate(line.split("|"))]
        note = "账号%d" % index
        token = refresh = device = ""
        if len(parts) >= 4:
            note, token, refresh, device = parts[0], parts[1], parts[2], parts[3]
        elif len(parts) == 3:
            first, second, third = parts
            if looks_like_token(first):
                token, refresh, device = first, second, third
            else:
                note, token, refresh = first, second, third
        elif len(parts) == 2:
            first, second = parts
            if looks_like_token(first) and looks_like_token(second):
                token, refresh = first, second
            elif looks_like_token(second):
                note, token = first, second
            else:
                token, refresh = first, second
        else:
            token = parts[0]
        if token:
            accounts.append({"note": note, "access": token, "refresh": refresh,
                             "seed_access": token, "seed_refresh": refresh, "device_id": device})
    return accounts


def main():
    global ONLY, REFRESH_ONLY, NO_NOTIFY
    args = sys.argv[1:]
    if "--refresh-only" in args:
        REFRESH_ONLY = True
    if "--no-notify" in args:
        NO_NOTIFY = True
    if "--only" in args:
        try:
            ONLY = int(args[args.index("--only") + 1])
        except Exception:
            ONLY = None

    accounts = parse_accounts(os.environ.get("AUTOCLAW_TOKENS", ""))
    if not accounts:
        log("❌ 未配置 AUTOCLAW_TOKENS（多条用换行或 & 分隔；每条: 备注|token|refresh_token|device_id）")
        return 1

    log("╔════════════════════════════════════╗")
    log("║ 🐾 AutoClaw 每日签到                ║")
    log("╚════════════════════════════════════╝")
    log("👥 账号数: %d" % len(accounts))

    force_push = _env("AUTOCLAW_FORCE_PUSH").lower() in ("1", "true", "yes")
    lines, all_ok, any_new, any_account = [], True, False, False
    for index, account in enumerate(accounts, 1):
        if ONLY and index != ONLY:
            continue
        any_account = True
        apply_store(account)
        name = "账号%d %s" % (index, account["note"])
        log("👤 [%d] %s  token=%s" % (index, account["note"], mask(account["access"])))
        if REFRESH_ONLY:
            try:
                refresh_account(account)
                lines.append("✅ %s：token 续期成功" % name)
            except Exception as error:
                lines.append("❌ %s：token 续期失败：%s" % (name, error))
                all_ok = False
            continue
        try:
            new, ok, message = do_checkin(account)
            new, ok, message = with_promotion(account, new, ok, message)
            # 余额只写进报告，不作为推送条件：主触发（00:05）签到后推送，
            # 兜底运行发现「今天已签到」时不再重复推送
            balance, note = balance_note(account)
            message = "%s；%s" % (message, note)
            mark = "✅" if new else ("☑️" if ok else "❌")
            log("   %s %s" % (mark, message))
            lines.append("%s %s：%s" % (mark, name, message))
            all_ok = all_ok and ok
            any_new = any_new or new
        except Exception as error:
            log("   ❌ 异常: %s" % error)
            lines.append("❌ %s：签到异常：%s" % (name, error))
            all_ok = False
        time.sleep(1.5)

    summary_title = "🐾 AutoClaw 每日签到报告"
    summary = "\n".join(lines)
    log("%s\n%s" % (summary_title, summary))
    # 防重复：本次运行没有任何新签到、也没有异常时，不推送
    # （首个触发源已推送过；本运行只是定时兜底的重复触发）
    if not NO_NOTIFY and not REFRESH_ONLY and any_account:
        if any_new or not all_ok or force_push:
            body = "%s\n🗓 %s\n——————————————\n%s" % (
                summary_title, datetime.datetime.now(CN_TZ).strftime("%Y-%m-%d %A"), summary)
            if not all_ok:
                body += "\n⚠️ 存在异常账号，请关注"
            log("---- 推送内容 ----\n%s\n------------------" % body)
            notify_all(summary_title, body)
        else:
            log("所有账号今日均已签到，跳过推送（避免重复）")
    if not all_ok:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

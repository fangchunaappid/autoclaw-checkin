import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import autoclaw_daily
import autoclaw_login


def fake(payload, status_code=200):
    class FakeResponse:
        def __init__(self):
            self._payload = payload
            self.status_code = status_code

        def json(self):
            if isinstance(self._payload, Exception):
                raise self._payload
            return self._payload
    return FakeResponse()


class CheckinFlowTests(unittest.TestCase):
    def setUp(self):
        self.account = {"access": "tok", "refresh": "", "device_id": "", "note": "主号"}

    def test_new_checkin(self):
        with patch.object(autoclaw_daily, "checkin_via_card", return_value=None), \
                patch.object(autoclaw_daily, "call_task_complete", return_value=fake(
                {"code": 0, "data": {"success": True, "reward_points": 20}})), \
                patch.object(autoclaw_daily, "with_promotion", side_effect=lambda a, new, ok, msg: (new, ok, msg)):
            self.assertEqual(autoclaw_daily.do_checkin(self.account), (True, True, "签到成功，获得 20 积分"))

    def test_already_completed(self):
        with patch.object(autoclaw_daily, "checkin_via_card", return_value=None), \
                patch.object(autoclaw_daily, "call_task_complete", return_value=fake(
                {"code": 0, "data": {"already_completed": True, "success": False}})):
            self.assertEqual(autoclaw_daily.do_checkin(self.account), (False, True, "今天已签到"))

    def test_expired_token_refreshes_and_retries(self):
        responses = iter([fake({"code": 410000}), fake({"code": 0, "data": {"success": True, "reward_points": 5}})])
        self.account["refresh"] = "r1"
        with patch.object(autoclaw_daily, "checkin_via_card", return_value=None), \
                patch.object(autoclaw_daily, "call_task_complete", side_effect=lambda *a: next(responses)), \
                patch.object(autoclaw_daily, "refresh_account", return_value=True) as refresh:
            new, ok, _message = autoclaw_daily.do_checkin(self.account)
        self.assertTrue(new and ok)
        refresh.assert_called_once()

    def test_invalid_token_without_refresh_is_reported(self):
        with patch.object(autoclaw_daily, "checkin_via_card", return_value=None), \
                patch.object(autoclaw_daily, "call_task_complete", return_value=fake({"code": 401001}, 401)):
            new, ok, message = autoclaw_daily.do_checkin(self.account)
        self.assertEqual((new, ok), (False, False))
        self.assertIn("autoclaw_login.py", message)

    def test_business_failure_is_reported(self):
        with patch.object(autoclaw_daily, "checkin_via_card", return_value=None), \
                patch.object(autoclaw_daily, "call_task_complete", return_value=fake({"code": 500001, "msg": "busy"})):
            new, ok, message = autoclaw_daily.do_checkin(self.account)
        self.assertEqual((new, ok), (False, False))
        self.assertIn("busy", message)


class CardCheckinTests(unittest.TestCase):
    """2.6 签到卡片：2026-12-17 起 task-list/task-complete 已 404，签到走 card + claim。"""

    def setUp(self):
        self.account = {"access": "tok", "refresh": "", "device_id": "", "note": "主号"}

    def test_claim_success(self):
        card = fake({"code": 0, "data": {"card_visible": True, "claim_status": "pending",
                                         "daily": {"streak": {"projected_current_streak_days": 3}}}})
        claim = fake({"code": 0, "data": {"result": "success", "claimed_amount": 300,
                                          "streak": {"current_streak_days": 3}}})
        with patch.object(autoclaw_daily, "request", side_effect=[card, claim]) as req:
            new, ok, message = autoclaw_daily.checkin_via_card(self.account)
        self.assertEqual((new, ok), (True, True))
        self.assertIn("300", message)
        self.assertIn("连签 3 天", message)
        self.assertIn("/checkin/claim", req.call_args_list[1].args[1])
        self.assertIn("client_request_id", req.call_args_list[1].kwargs["body"])

    def test_already_claimed(self):
        card = fake({"code": 0, "data": {"card_visible": True, "claim_status": "claimed",
                                         "claimed_amount": 600}})
        with patch.object(autoclaw_daily, "request", return_value=card):
            self.assertEqual(autoclaw_daily.checkin_via_card(self.account),
                             (False, True, "今天已签到，今日到账 600 积分"))

    def test_route_missing_falls_back_to_legacy(self):
        missing = fake({"error": "404 page not found"}, 404)
        with patch.object(autoclaw_daily, "request", return_value=missing) as req:
            self.assertIsNone(autoclaw_daily.checkin_via_card(self.account))
        self.assertEqual(req.call_count, len(autoclaw_daily.CHECKIN_HOSTS))

    def test_auth_expired_is_raised_for_refresh(self):
        with patch.object(autoclaw_daily, "request", return_value=fake({"code": 410000}, 200)):
            with self.assertRaises(autoclaw_daily.AuthExpired):
                autoclaw_daily.checkin_via_card(self.account)

    def test_partial_success_is_not_ok(self):
        card = fake({"code": 0, "data": {"card_visible": True, "claim_status": "pending"}})
        claim = fake({"code": 0, "data": {"result": "partial_success", "claimed_amount": 200}})
        with patch.object(autoclaw_daily, "request", side_effect=[card, claim]):
            new, ok, message = autoclaw_daily.checkin_via_card(self.account)
        self.assertEqual((new, ok), (True, False))
        self.assertIn("部分到账", message)

    def test_do_checkin_refreshes_once_then_succeeds(self):
        self.account["refresh"] = "r1"
        with patch.object(autoclaw_daily, "checkin_via_card",
                          side_effect=[autoclaw_daily.AuthExpired(), (False, True, "今天已签到")]), \
                patch.object(autoclaw_daily, "refresh_account", return_value=True) as refresh:
            new, ok, message = autoclaw_daily.do_checkin(self.account)
        self.assertEqual((new, ok), (False, True))
        self.assertIn("今天已签到", message)
        refresh.assert_called_once()


class PromotionTests(unittest.TestCase):
    @staticmethod
    def ledger_entry(amount, metadata, occurred_at="2026-12-13T00:00:08.145+08:00"):
        """按真实流水的字段结构构造一条积分入账。"""
        return {"amount": amount, "source": "campaign", "asset_type": "point", "mutation_type": "credit",
                "occurred_at": occurred_at, "metadata": metadata}

    def test_real_checkin_reward_entry_is_matched(self):
        # 真实流水：签到活动奖励（activity_id = autoclaw_checkin_daily），没有 grant_date
        today = autoclaw_daily.today_key()
        entry = self.ledger_entry(200, {"activity_id": "autoclaw_checkin_daily", "checkin_date": today,
                                        "reward_source": "daily", "week_key": "2026-W50"})
        with patch.object(autoclaw_daily, "_entry_day", return_value=today):
            self.assertEqual(autoclaw_daily._promotion_entry(entry, today), 200)

    def test_new_user_day_reward_is_matched_by_its_posting_time_not_grant_date(self):
        # 真实流水：新用户第 2 天奖励的 grant_date 是活动配置日期 2026-09-22，入账时间在 event_time 里
        today = autoclaw_daily.today_key()
        entry = self.ledger_entry(1500, {"activity_id": "autoclaw_new_user_day_1_to_7_bonus_new_20260922",
                                         "event_type": "autoclaw_new_user_day_2_active",
                                         "grant_date": "2026-09-22", "event_time": "1797091208"})
        self.assertEqual(autoclaw_daily._entry_day(entry), "2026-12-13")
        with patch.object(autoclaw_daily, "_entry_day", return_value=today):
            self.assertEqual(autoclaw_daily._promotion_entry(entry, today), 1500)

    def test_plain_daily_signin_is_not_an_activity_reward(self):
        # 纯「每日签到」入账（没有 activity_id）不算活动福利，否则每次签到都会被说成「福利已到账」
        today = autoclaw_daily.today_key()
        entry = self.ledger_entry(200, {"grant_id": "daily:daily_signin:957051:%s" % today,
                                        "public_wallet_type": "reward"})
        self.assertIsNone(autoclaw_daily._promotion_entry(entry, today))

    def test_postings_of_other_days_are_ignored(self):
        self.assertIsNone(autoclaw_daily._promotion_entry(self.ledger_entry(
            200, {"activity_id": "autoclaw_checkin_daily", "checkin_date": "2026-12-12"},
            occurred_at="2026-12-12T21:14:08.756+08:00"), "2026-12-13"))
        self.assertIsNone(autoclaw_daily._promotion_entry(self.ledger_entry(
            1500, {"activity_id": "autoclaw_new_user_day_1_to_7_bonus_new_20260922",
                   "event_type": "autoclaw_new_user_day_1_active", "event_time": "1797081235"}), "2026-12-13"))

    def test_posting_day_is_read_in_beijing_time(self):
        self.assertEqual(autoclaw_daily._entry_day(
            {"occurred_at": "2026-12-12T17:30:00.000+00:00"}), "2026-12-13")      # UTC 傍晚 = 北京次日
        self.assertEqual(autoclaw_daily._entry_day({"occurred_at": "not a time"}), "")
        self.assertEqual(autoclaw_daily._entry_day({}), "")

    def test_granted_points_are_summed_and_appended(self):
        today = autoclaw_daily.today_key()
        entries = {"entries": [
            self.ledger_entry(1500, {"activity_id": "autoclaw_new_user_day_1_to_7_bonus_new_20260922",
                                     "event_type": "autoclaw_new_user_day_2_active",
                                     "event_time": "1797091208"}),
            self.ledger_entry(200, {"activity_id": "autoclaw_checkin_daily", "checkin_date": today}),
        ]}
        with patch.object(autoclaw_daily, "request", return_value=fake({"code": 0, "data": entries})), \
                patch.object(autoclaw_daily, "_entry_day", return_value=today):
            _new, _ok, message = autoclaw_daily.with_promotion({"access": "tok"}, False, True, "今天已签到")
        self.assertIn("活动福利 +1700 已到账", message)


class BalanceTests(unittest.TestCase):
    @staticmethod
    def wallet_entry(wallet_id, balance_after, amount=100):
        """按真实流水的字段结构构造一条带钱包余额的积分入账。"""
        return {"amount": amount, "wallet_id": wallet_id,
                "metadata": {"wallet_instance_balance_after": balance_after}}

    def test_balance_is_summed_per_wallet_with_the_latest_entry(self):
        # 流水按时间倒序：同一钱包只取最新一条的入账后余额，跨钱包相加
        entries = {"entries": [
            self.wallet_entry("wlt_a", 1500),
            self.wallet_entry("wlt_b", 200),
            self.wallet_entry("wlt_a", 900),      # 更早的 wlt_a 旧余额，不应被采用
            self.wallet_entry("wlt_c", 10000),
        ]}
        with patch.object(autoclaw_daily, "request", return_value=fake({"code": 0, "data": entries})):
            self.assertEqual(autoclaw_daily.points_balance({"access": "tok"}), 11700)

    def test_entries_without_balance_fields_give_unknown_balance(self):
        entries = {"entries": [{"amount": 200, "wallet_id": "wlt_a", "metadata": {}}]}
        with patch.object(autoclaw_daily, "request", return_value=fake({"code": 0, "data": entries})):
            self.assertIsNone(autoclaw_daily.points_balance({"access": "tok"}))

    def test_balance_is_unknown_when_request_fails(self):
        with patch.object(autoclaw_daily, "request", side_effect=RuntimeError("down")):
            self.assertIsNone(autoclaw_daily.points_balance({"access": "tok"}))

    def test_balance_is_unknown_on_business_error(self):
        with patch.object(autoclaw_daily, "request", return_value=fake({"code": 410000}, status_code=200)):
            self.assertIsNone(autoclaw_daily.points_balance({"access": "tok"}))

    def test_balance_note_text(self):
        entries = {"entries": [self.wallet_entry("wlt_a", 12100)]}
        with patch.object(autoclaw_daily, "request", return_value=fake({"code": 0, "data": entries})):
            self.assertEqual(autoclaw_daily.balance_note({"access": "tok"}),
                             (12100, "当前积分余额 12100"))
        with patch.object(autoclaw_daily, "request", side_effect=RuntimeError("down")):
            self.assertEqual(autoclaw_daily.balance_note({"access": "tok"}),
                             (None, "积分余额读取失败"))


class HeaderAndAccountTests(unittest.TestCase):
    def test_signature_is_md5_of_app_id_timestamp_key(self):
        with patch.object(autoclaw_daily.time, "time", return_value=1_700_000_000):
            headers = autoclaw_daily.signed_headers("tok")
        self.assertEqual(headers["X-Auth-TimeStamp"], "1700000000")
        self.assertEqual(headers["X-Auth-Sign"], autoclaw_login.hashlib.md5(
            b"100003&1700000000&38d2391985e2369a5fb8227d8e6cd5e5").hexdigest())
        self.assertEqual(headers["X-Tm"], "win")
        self.assertEqual(headers["authorization"], "Bearer tok")

    def test_account_line_formats(self):
        long = lambda tag: "eyJhbGciOiJIUzI1NiJ9.%s.sig" % tag   # 真实 token 的形态：足够长
        accounts = autoclaw_daily.parse_accounts(
            "主号|%s|r-a|dev-a\n%s|r-b|dev-b\n%s\n" % (long("a" * 40), long("b" * 40), long("c" * 40)))
        self.assertEqual([a["note"] for a in accounts], ["主号", "账号2", "账号3"])
        self.assertEqual(accounts[0]["device_id"], "dev-a")
        self.assertEqual(accounts[1]["refresh"], "r-b")
        self.assertEqual(accounts[2]["refresh"], "")

    def test_phone_normalisation(self):
        # 仅用于本地单元测试的占位号码（请求函数在测试里全部被替换，不会真的发送）
        self.assertEqual(autoclaw_login.normalize_phone("+86 130-0000-0000"), "13000000000")
        for bad in ("12345", "10000000000", "23000000000"):
            with self.assertRaises(ValueError):
                autoclaw_login.normalize_phone(bad)

    def test_login_line_contains_all_four_fields(self):
        printed = []

        def capture(*args, **_kwargs):
            printed.extend(str(item) for item in args)

        with patch.object(sys, "argv", ["autoclaw_login.py", "--note", "主号", "13000000000", "012345"]), \
                patch.object(autoclaw_login, "send_code", return_value="dev-1") as send, \
                patch.object(autoclaw_login, "login_with_code", return_value={
                    "token": "tok", "refresh_token": "r", "device_id": "dev-1"}) as login, \
                patch("builtins.print", capture), patch.object(autoclaw_login, "log"):
            self.assertEqual(autoclaw_login.main(), 0)
        self.assertEqual(send.call_args.args, ("13000000000",))
        self.assertEqual(login.call_args.args, ("13000000000", 12345, "dev-1"))
        self.assertIn("主号|tok|r|dev-1", printed)


class BrowserFlowTests(unittest.TestCase):
    """--browser 页面要能连续登录多个账号：每登录成功一个就保存一次，点「全部完成」后结束。
    发短信、登录、保存三步都被替换成假的，不会访问 AutoClaw 或 GitHub。"""

    @staticmethod
    def _post(base, **form):
        import urllib.parse
        import urllib.request
        request = urllib.request.Request(base, data=urllib.parse.urlencode(form).encode("utf-8"))
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.read().decode("utf-8")

    @staticmethod
    def _get(base, path):
        import urllib.request
        with urllib.request.urlopen(base + path, timeout=10) as response:
            return response.read().decode("utf-8")

    def test_two_accounts_in_a_row_are_each_saved(self):
        import contextlib
        import io
        import re
        import threading
        import time

        saved, result, output = [], {}, io.StringIO()
        devices = iter(("device-1", "device-2"))

        def save(line):
            saved.append(line)
            return "SAVED:%s" % line.split("|")[0]

        def run():
            with contextlib.redirect_stdout(output):
                result["lines"] = autoclaw_login.run_browser_flow(save)

        with patch.object(autoclaw_login, "send_code", side_effect=lambda phone: next(devices)),                 patch.object(autoclaw_login, "login_with_code", side_effect=lambda phone, code, device: {
                    "token": "tok-%s" % phone, "refresh_token": "rt-%s" % phone, "device_id": device}),                 patch("webbrowser.open"):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            base = ""
            for _attempt in range(200):
                time.sleep(0.05)
                found = re.search(r"http://127\.0\.0\.1:\d+", output.getvalue())
                if found:
                    base = found.group(0)
                    break
            self.assertTrue(base, "登录页面没有启动")
            try:
                self.assertNotIn('name="code"', self._get(base, "/"))
                page = self._post(base, action="send", phone="13000000001")
                self.assertIn("验证码已发送", page)
                page = self._post(base, action="login", phone="13000000001", code="012345", note="主号")
                self.assertIn("本次已登录 1 个账号", page)
                self.assertIn("SAVED:主号", page)
                # 下一个账号从空表单开始，必须重新获取验证码
                self.assertNotIn('name="code"', self._get(base, "/next"))
                page = self._post(base, action="login", phone="13000000002", code="012345")
                self.assertIn("请先获取验证码", page)
                self._post(base, action="send", phone="13000000002")
                page = self._post(base, action="login", phone="13000000002", code="012345")
                self.assertIn("本次已登录 2 个账号", page)
                self.assertIn("SAVED:130****0002", page)
                page = self._post(base, action="send", phone="123")
                self.assertIn("手机号格式不对", page)
                self.assertIn("登录工具已经结束", self._get(base, "/finish"))
            finally:
                thread.join(timeout=10)
        self.assertFalse(thread.is_alive(), "点了「全部完成」后登录工具应当结束")
        self.assertEqual(saved, result["lines"])
        self.assertEqual([line.split("|")[0] for line in saved], ["主号", "130****0002"])
        self.assertEqual([line.split("|")[3] for line in saved], ["device-1", "device-2"])


class PushResultTests(unittest.TestCase):
    """推送结果要如实写进日志：发送失败不能显示成「未配置推送渠道」。"""

    def _run(self, module, feishu_result, feishu_configured, others):
        import contextlib
        import io as _io
        output = _io.StringIO()
        with patch.dict(module.os.environ, {"FEISHU_WEBHOOK": "https://example.invalid/hook" if feishu_configured else ""}),                 patch.object(module, "notify_feishu", return_value=feishu_result),                 patch.object(module, "notify_pushplus", return_value=False),                 patch.object(module, "notify_bark", return_value=False),                 patch.object(module, "notify_wecom", return_value=False),                 patch.object(module, "notify_dingtalk", return_value=False),                 patch.object(module, "log", side_effect=lambda message: print(message, file=output)),                 contextlib.redirect_stdout(output):
            module.notify_all("标题", "内容")
        return output.getvalue()

    def test_successful_push_is_reported(self):
        text = self._run(autoclaw_daily, True, True, ())
        self.assertIn("已推送：飞书", text)
        self.assertNotIn("推送失败", text)

    def test_failed_push_is_not_shown_as_unconfigured(self):
        text = self._run(autoclaw_daily, False, True, ())
        self.assertIn("推送失败：飞书", text)
        self.assertNotIn("未配置推送渠道", text)

    def test_no_channel_configured(self):
        text = self._run(autoclaw_daily, False, False, ())
        self.assertIn("未配置推送渠道", text)
        self.assertNotIn("推送失败", text)


if __name__ == "__main__":
    unittest.main()

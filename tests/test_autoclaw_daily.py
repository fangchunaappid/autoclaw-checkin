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
        with patch.object(autoclaw_daily, "call_task_complete", return_value=fake(
                {"code": 0, "data": {"success": True, "reward_points": 20}})), \
                patch.object(autoclaw_daily, "with_promotion", side_effect=lambda a, new, ok, msg: (new, ok, msg)):
            self.assertEqual(autoclaw_daily.do_checkin(self.account), (True, True, "签到成功，获得 20 积分"))

    def test_already_completed(self):
        with patch.object(autoclaw_daily, "call_task_complete", return_value=fake(
                {"code": 0, "data": {"already_completed": True, "success": False}})):
            self.assertEqual(autoclaw_daily.do_checkin(self.account), (False, True, "今天已签到"))

    def test_expired_token_refreshes_and_retries(self):
        responses = iter([fake({"code": 410000}), fake({"code": 0, "data": {"success": True, "reward_points": 5}})])
        self.account["refresh"] = "r1"
        with patch.object(autoclaw_daily, "call_task_complete", side_effect=lambda *a: next(responses)), \
                patch.object(autoclaw_daily, "refresh_account", return_value=True) as refresh:
            new, ok, _message = autoclaw_daily.do_checkin(self.account)
        self.assertTrue(new and ok)
        refresh.assert_called_once()

    def test_invalid_token_without_refresh_is_reported(self):
        with patch.object(autoclaw_daily, "call_task_complete", return_value=fake({"code": 401001}, 401)):
            new, ok, message = autoclaw_daily.do_checkin(self.account)
        self.assertEqual((new, ok), (False, False))
        self.assertIn("autoclaw_login.py", message)

    def test_business_failure_is_reported(self):
        with patch.object(autoclaw_daily, "call_task_complete", return_value=fake({"code": 500001, "msg": "busy"})):
            new, ok, message = autoclaw_daily.do_checkin(self.account)
        self.assertEqual((new, ok), (False, False))
        self.assertIn("busy", message)


class PromotionTests(unittest.TestCase):
    def test_today_active_reward_entry_is_matched(self):
        today = autoclaw_daily.today_key()
        entry = {"amount": 30, "metadata": {"grant_date": today, "event_type": "autoclaw_user_active_reward"}}
        self.assertEqual(autoclaw_daily._promotion_entry(entry, today), 30)

    def test_other_days_or_other_events_are_ignored(self):
        entry = {"amount": 30, "metadata": {"grant_date": "2000-01-01",
                                            "event_type": "autoclaw_user_active_reward"}}
        self.assertIsNone(autoclaw_daily._promotion_entry(entry, autoclaw_daily.today_key()))
        other = {"amount": 30, "metadata": {"grant_date": autoclaw_daily.today_key(),
                                            "event_type": "daily_signin"}}
        self.assertIsNone(autoclaw_daily._promotion_entry(other, autoclaw_daily.today_key()))

    def test_granted_points_are_summed_and_appended(self):
        entries = {"entries": [
            {"amount": 10, "metadata": {"grant_date": autoclaw_daily.today_key(),
                                        "activity_id": "autoclaw_new_user_day_1_to_7_bonus"}},
            {"amount": 5, "metadata": {"grant_date": autoclaw_daily.today_key(),
                                       "event_type": "autoclaw_user_active"}},
        ]}
        with patch.object(autoclaw_daily, "request", return_value=fake({"code": 0, "data": entries})):
            _new, _ok, message = autoclaw_daily.with_promotion({"access": "tok"}, False, True, "今天已签到")
        self.assertIn("活动福利 +15 已到账", message)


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

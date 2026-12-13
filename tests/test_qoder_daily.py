import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import qoder_daily


def fake(payload, status_code=200, text=None):
    class FakeResponse:
        def __init__(self):
            self._payload = payload
            self.status_code = status_code
            self.text = text if text is not None else ""

        def json(self):
            if isinstance(self._payload, Exception):
                raise self._payload
            return self._payload
    return FakeResponse()


def daily_row(status="CLAIMABLE", campaign_id="camp-1", **overrides):
    # endAt 用远期日期：活动窗口必须覆盖「真实运行时间」，否则过了某个时刻
    # （比如 2026-12-13 10:00 北京时间）pick_daily_campaign 按真实时间判定会把行当作已过期
    row = {
        "campaignId": campaign_id,
        "actionType": "CLAIM_BENEFIT",
        "claimStatus": status,
        "startAt": "2026-12-12T02:00:00Z",
        "endAt": "2027-12-31T02:00:00Z",
        "benefit": {"kind": "CREDITS", "amount": 100, "validity": {"days": 30}},
        "placements": [{"type": "POPUP", "content": {"zh": {"title": "每日 Credits"}}}],
    }
    row.update(overrides)
    return row


class CampaignTests(unittest.TestCase):
    def test_daily_row_is_recognised(self):
        self.assertTrue(qoder_daily.campaign_is_daily(daily_row()))

    def test_limited_model_and_sonus_rows_are_skipped(self):
        limited = daily_row(benefit={"kind": "CREDITS", "amount": 100, "validity": {"days": 30},
                                     "modelScope": {"modelSeries": {"key": "GLM-4.6"}}})
        self.assertFalse(qoder_daily.campaign_is_daily(limited))
        sonus = daily_row(placements=[{"type": "POPUP", "content": {"zh": {"title": "每日 Sonus 体验"}}}])
        self.assertFalse(qoder_daily.campaign_is_daily(sonus))

    def test_expired_row_is_not_active(self):
        row = daily_row(endAt="2026-12-12T02:00:00Z")
        self.assertFalse(qoder_daily.campaign_is_active(row, now=1_767_000_000_000))

    def test_claimable_row_wins_over_claimed_row(self):
        target, claimed_only = qoder_daily.pick_daily_campaign(
            [daily_row("CLAIMED"), daily_row("CLAIMABLE", "camp-2")])
        self.assertEqual(qoder_daily.campaign_id_of(target), "camp-2")
        self.assertFalse(claimed_only)

    def test_claimed_row_only_is_reported_as_claimed(self):
        target, claimed_only = qoder_daily.pick_daily_campaign([daily_row("CLAIMED")])
        self.assertIsNotNone(target)
        self.assertTrue(claimed_only)


class ClaimVerdictTests(unittest.TestCase):
    def test_claimed(self):
        self.assertEqual(qoder_daily.claim_response_verdict(fake({"status": "CLAIMED"})),
                         ("claimed", "领取成功"))

    def test_replayed_is_already(self):
        self.assertEqual(qoder_daily.claim_response_verdict(fake({"status": "CLAIMED", "replayed": True}))[0],
                         "already")

    def test_same_person_is_blocked(self):
        verdict, message = qoder_daily.claim_response_verdict(
            fake({"status": "BLOCKED", "failureCode": "SAME_PERSON_ALREADY_CLAIMED"}))
        self.assertEqual(verdict, "blocked")
        self.assertIn("同一设备", message)

    def test_out_of_stock_is_error_not_device_block(self):
        verdict, message = qoder_daily.claim_response_verdict(
            fake({"status": "BLOCKED", "failureCode": "REDEMPTION_CODE_OUT_OF_STOCK"}))
        self.assertEqual(verdict, "error")
        self.assertIn("发完", message)

    def test_blocked_without_failure_code_counts_as_device_block(self):
        verdict, message = qoder_daily.claim_response_verdict(fake({"status": "BLOCKED"}))
        self.assertEqual(verdict, "blocked")
        self.assertIn("同一设备", message)

    def test_http_error_without_body(self):
        verdict, message = qoder_daily.claim_response_verdict(fake({}, status_code=503))
        self.assertEqual(verdict, "error")
        self.assertIn("503", message)


class AuthTests(unittest.TestCase):
    def test_quota_exhausted_403_is_not_auth_death(self):
        response = fake({"code": 112, "pricingUrl": "https://example.invalid"}, status_code=403)
        self.assertFalse(qoder_daily.auth_dead_response(response))
        self.assertEqual(qoder_daily.quota_cooldown(response)[0], "exhausted")

    def test_plain_403_is_auth_death(self):
        self.assertTrue(qoder_daily.auth_dead_response(fake({"message": "forbidden"}, status_code=403)))

    def test_business_code_105_is_auth_death(self):
        self.assertTrue(qoder_daily.auth_dead_response(fake({"code": 105}, status_code=200)))

    def test_quota_403_short_circuits_without_refresh(self):
        account = {"access": "dt-a", "refresh": "drt-a", "uid": "u1"}
        with patch.object(qoder_daily, "risky_sash_headers", return_value=({}, "")), \
                patch.object(qoder_daily, "refresh_account") as refresh, \
                patch.object(qoder_daily, "request", return_value=fake(
                    {"code": 112, "pricingUrl": "x"}, status_code=403)):
            rows, _note, error = qoder_daily.fetch_campaign_rows(account)
        refresh.assert_not_called()
        self.assertEqual(rows, [])
        self.assertIn("额度已耗尽", error)


class CheckinFlowTests(unittest.TestCase):
    def setUp(self):
        self.account = {"access": "dt-a", "refresh": "", "uid": "u1", "note": "主号"}
        patcher = patch.object(qoder_daily, "daily_before_reset", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_claimed_row_is_reconfirmed_by_an_idempotent_claim(self):
        # campaignId 可能跨多日复用：旧的 CLAIMED 行不能直接当作今日已领，
        # 脚本会再发一次幂等领取，由服务端的 replayed 判定。
        with patch.object(qoder_daily, "fetch_campaign_rows",
                          return_value=([daily_row("CLAIMED")], "", "")), \
                patch.object(qoder_daily, "claim_campaign", return_value=fake(
                    {"status": "CLAIMED", "replayed": True})) as claim, \
                patch.object(qoder_daily, "quota_total_remaining", return_value=None):
            self.assertEqual(qoder_daily.do_checkin(self.account), (False, True, "今日已领取"))
        self.assertEqual(claim.call_count, 1)

    def test_successful_claim_reports_quota_delta(self):
        quota = iter([500.0, 600.0])          # quota_total_remaining 返回的是数字：领取前、领取后各读一次
        with patch.object(qoder_daily, "fetch_campaign_rows",
                          return_value=([daily_row()], "", "")), \
                patch.object(qoder_daily, "claim_campaign", return_value=fake({"status": "CLAIMED"})), \
                patch.object(qoder_daily, "quota_total_remaining", side_effect=lambda *a: next(quota)), \
                patch.object(qoder_daily.time, "sleep"):
            new, ok, message = qoder_daily.do_checkin(self.account)
        self.assertTrue(new and ok)
        self.assertIn("+100", message)

    def test_blocked_claim_is_a_reported_failure(self):
        with patch.object(qoder_daily, "fetch_campaign_rows",
                          return_value=([daily_row()], "", "")), \
                patch.object(qoder_daily, "claim_campaign", return_value=fake(
                    {"status": "BLOCKED", "failureCode": "SAME_PERSON_ALREADY_CLAIMED"})), \
                patch.object(qoder_daily, "quota_total_remaining", return_value=None):
            new, ok, message = qoder_daily.do_checkin(self.account)
        self.assertEqual((new, ok), (False, False))
        self.assertIn("同一设备", message)

    def test_before_reset_nothing_is_requested(self):
        with patch.object(qoder_daily, "daily_before_reset", return_value=True), \
                patch.object(qoder_daily, "fetch_campaign_rows") as fetch:
            self.assertEqual(qoder_daily.do_checkin(self.account),
                             (False, True, "今日奖励 10:00（北京时间）才刷新，本次不领取"))
        fetch.assert_not_called()

    def test_free_plan_account_without_daily_campaign_is_not_a_failure(self):
        # 免费版账号本来就没有每日积分活动：算正常，不让任务失败、也不推送告警
        with patch.object(qoder_daily, "daily_window_retry_enabled", return_value=False), \
                patch.object(qoder_daily, "fetch_campaign_rows", return_value=([], "", "")), \
                patch.object(qoder_daily, "account_plan_type", return_value="personal_standard"), \
                patch.object(qoder_daily, "claim_campaign") as claim:
            new, ok, message = qoder_daily.do_checkin(self.account)
        self.assertEqual((new, ok), (False, True))
        self.assertIn("免费版", message)
        claim.assert_not_called()

    def test_other_plan_without_daily_campaign_is_still_a_failure(self):
        with patch.object(qoder_daily, "daily_window_retry_enabled", return_value=False), \
                patch.object(qoder_daily, "fetch_campaign_rows", return_value=([], "", "")), \
                patch.object(qoder_daily, "account_plan_type", return_value="personal_professional_trial"):
            new, ok, message = qoder_daily.do_checkin(self.account)
        self.assertEqual((new, ok), (False, False))
        self.assertIn("下发每日积分活动", message)

    def test_free_plan_account_does_not_wait_in_the_retry_window(self):
        # 免费版账号本来就没有每日积分活动：10:00-12:00 的重试窗口里不等待，
        # 直接报告「免费版无需领取」，避免每轮运行白等十几分钟才出结果
        with patch.object(qoder_daily, "daily_window_retry_enabled", return_value=True), \
                patch.object(qoder_daily, "daily_window_active", return_value=True), \
                patch.object(qoder_daily, "fetch_campaign_rows", return_value=([], "", "")), \
                patch.object(qoder_daily, "account_plan_type", return_value="personal_standard"), \
                patch.object(qoder_daily, "claim_campaign") as claim, \
                patch.object(qoder_daily.time, "sleep") as sleep:
            new, ok, message = qoder_daily.do_checkin(self.account)
        self.assertEqual((new, ok), (False, True))
        self.assertIn("免费版", message)
        claim.assert_not_called()
        sleep.assert_not_called()

    def test_trial_account_without_campaign_still_waits_in_the_window(self):
        # 非免费版账号在窗口内没有活动时仍然等待重试，晚下发的活动才能被等到
        with patch.object(qoder_daily, "daily_window_retry_enabled", return_value=True), \
                patch.object(qoder_daily, "daily_window_active", return_value=True), \
                patch.object(qoder_daily, "fetch_campaign_rows", return_value=([], "", "")), \
                patch.object(qoder_daily, "account_plan_type", return_value="personal_professional_trial"), \
                patch.object(qoder_daily, "claim_campaign") as claim, \
                patch.object(qoder_daily.time, "sleep") as sleep:
            new, ok, message = qoder_daily.do_checkin(self.account)
        sleep.assert_called()
        claim.assert_not_called()
        self.assertEqual((new, ok), (False, False))
        self.assertIn("下发每日积分活动", message)

    def test_plan_type_is_read_from_the_usage_endpoint(self):
        with patch.object(qoder_daily, "request", return_value=fake(
                {"displayMode": "qoder", "qoderUsage": {"userType": "Personal_Standard"}})) as request:
            self.assertEqual(qoder_daily.account_plan_type(self.account), "personal_standard")
        self.assertIn("/sash/api/v2/me/usage", request.call_args[0][1])
        with patch.object(qoder_daily, "request", return_value=fake({"displayMode": "qoder"})):
            self.assertEqual(qoder_daily.account_plan_type(self.account), "")
        with patch.object(qoder_daily, "request", side_effect=RuntimeError("down")):
            self.assertEqual(qoder_daily.account_plan_type(self.account), "")


class QuotaTests(unittest.TestCase):
    def test_all_quota_pools_are_summed(self):
        payload = {"data": {"userQuota": {"remaining": 100}, "addOnQuota": {"remaining": 20},
                           "dedicatedResourcePackages": [{"remaining": 5}, {"remaining": 2.5}],
                           "orgResourcePackage": {"remaining": 0.5}}}
        with patch.object(qoder_daily, "risky_sash_headers", return_value=({}, "")), \
                patch.object(qoder_daily, "request", return_value=fake(payload)):
            self.assertEqual(qoder_daily.quota_total_remaining({"access": "dt-a"}), 128.0)

    def test_unreadable_quota_is_unknown(self):
        with patch.object(qoder_daily, "risky_sash_headers", return_value=({}, "")), \
                patch.object(qoder_daily, "request", return_value=fake({}, 403)):
            self.assertIsNone(qoder_daily.quota_total_remaining({"access": "dt-a"}))


class AccountParsingTests(unittest.TestCase):
    def test_line_formats(self):
        accounts = qoder_daily.parse_accounts(
            "主号|dt-a|drt-a\ndt-b|drt-b\ndt-c\n副号|dt-d|-\n# 注释行\n")
        self.assertEqual([a["note"] for a in accounts], ["主号", "账号2", "账号3", "副号"])
        self.assertEqual(accounts[0]["refresh"], "drt-a")
        self.assertEqual(accounts[2]["refresh"], "")
        self.assertEqual(accounts[3]["access"], "dt-d")
        self.assertEqual(accounts[3]["refresh"], "")

    def test_bearer_prefix_is_removed(self):
        self.assertEqual(qoder_daily.parse_accounts("主号|Bearer dt-a|drt-a")[0]["access"], "dt-a")


class DeviceProfileTests(unittest.TestCase):
    def test_device_line_is_parsed(self):
        with patch.dict(os.environ, {"QODER_DEVICE": "mid|host|token|code|type|0.6.9"}, clear=False):
            qoder_daily.DEVICE_PROFILE = {}
            qoder_daily.load_device_profile()
            self.assertEqual(qoder_daily.DEVICE_PROFILE["hostname"], "host")
            risk, note = qoder_daily.risk_identity({}, "")
        self.assertIsNone(note)
        self.assertEqual(risk, {"machineToken": "token", "machineCode": "code", "machineType": "type"})

    def test_broken_device_line_is_rejected(self):
        with patch.dict(os.environ, {"QODER_DEVICE": "mid|host"}, clear=False):
            qoder_daily.DEVICE_PROFILE = {}
            with self.assertRaises(RuntimeError):
                qoder_daily.load_device_profile()

    def test_machine_os_follows_the_exported_computer(self):
        # Actions 运行在 Linux 上；设备身份来自 Windows 电脑时，系统标识要沿用导出电脑的值
        with patch.dict(os.environ, {"QODER_DEVICE": "mid|host|token|code|type|0.6.9|x86_64_win32"}, clear=False):
            qoder_daily.DEVICE_PROFILE = {}
            qoder_daily.load_device_profile()
            self.assertEqual(qoder_daily.machine_os(), "x86_64_win32")
        qoder_daily.DEVICE_PROFILE = {}
        with patch.object(qoder_daily.platform, "machine", return_value="x86_64"), \
                patch.object(qoder_daily.sys, "platform", "linux"):
            self.assertEqual(qoder_daily.machine_os(), "x86_64_linux")

    def test_window_retry_limit_accepts_up_to_30_attempts(self):
        # 工作流把 QODER_WINDOW_RETRY_MAX 设为 16；上限不应低于它
        with patch.dict(os.environ, {"QODER_WINDOW_RETRY_MAX": "16"}, clear=False):
            self.assertEqual(qoder_daily._int_env("QODER_WINDOW_RETRY_MAX", 6), 16)

    def test_retry_window_covers_the_11_oclock_backup_run(self):
        # GitHub 兜底定时在 10:35 和 11:10；11 点这一小时也要能等待晚下发的活动
        class FakeNow:
            def __init__(self, hour):
                self.hour = hour

        for hour, expected in ((9, False), (10, True), (11, True), (12, False)):
            with patch.object(qoder_daily, "datetime") as fake_datetime:
                fake_datetime.datetime.now.return_value = FakeNow(hour)
                self.assertEqual(qoder_daily.daily_window_active(), expected, "hour=%d" % hour)


class TokenStoreTests(unittest.TestCase):
    def test_rotated_token_is_found_from_the_seed(self):
        with tempfile.TemporaryDirectory() as folder:
            store_file = os.path.join(folder, "store.json")
            account = {"access": "dt-old", "refresh": "drt-old",
                       "seed_access": "dt-old", "seed_refresh": "drt-old"}
            with patch.object(qoder_daily, "STORE_FILE", store_file):
                account["access"], account["refresh"] = "dt-new", "drt-new"
                qoder_daily.persist(account)
                fresh = {"access": "dt-old", "refresh": "drt-old",
                         "seed_access": "dt-old", "seed_refresh": "drt-old"}
                self.assertTrue(qoder_daily.apply_store(fresh))
                self.assertEqual(fresh["access"], "dt-new")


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
        text = self._run(qoder_daily, True, True, ())
        self.assertIn("已推送：飞书", text)
        self.assertNotIn("推送失败", text)

    def test_failed_push_is_not_shown_as_unconfigured(self):
        text = self._run(qoder_daily, False, True, ())
        self.assertIn("推送失败：飞书", text)
        self.assertNotIn("未配置推送渠道", text)

    def test_no_channel_configured(self):
        text = self._run(qoder_daily, False, False, ())
        self.assertIn("未配置推送渠道", text)
        self.assertNotIn("推送失败", text)


if __name__ == "__main__":
    unittest.main()

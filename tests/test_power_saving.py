"""Adapter power-saving switch (Device Manager → Power Management)."""
import logging
import re
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import repairs


def make_logger(name="test.power"):
    logger = logging.getLogger(name)
    logger.handlers = [logging.NullHandler()]
    logger.propagate = False
    return logger


class AdapterPowerSavingTests(unittest.TestCase):
    def setUp(self):
        self.logger = make_logger("test.power.adapter")

    def test_requires_admin(self):
        with patch.object(repairs, "has_admin_privileges", return_value=False), \
             patch.object(repairs, "_run") as run:
            self.assertFalse(repairs.disable_adapter_power_saving(self.logger))
        run.assert_not_called()

    def test_adapter_name_is_passed_through_environment(self):
        captured = {}

        def fake_run(command, logger, timeout=None, env=None):
            captured["command"] = command
            captured["env"] = env
            return SimpleNamespace(stdout="OK:以太网", returncode=0, stderr="")

        hostile = "Ethernet'; calc; '"
        with patch.object(repairs, "has_admin_privileges", return_value=True), \
             patch.object(repairs, "_run", side_effect=fake_run):
            self.assertTrue(repairs.disable_adapter_power_saving(self.logger, hostile))
        script = captured["command"][-1]
        self.assertNotIn("calc", script)
        self.assertIn("$env:NG_ADAPTER_NAME", script)
        self.assertIn("Disable-NetAdapterPowerManagement", script)
        self.assertEqual(captured["env"]["NG_ADAPTER_NAME"], hostile)

    def test_access_denied_is_reported(self):
        with patch.object(repairs, "has_admin_privileges", return_value=True), \
             patch.object(repairs, "_run", return_value=SimpleNamespace(
                 stdout="ERROR:WLAN:Access is denied", returncode=0, stderr="")):
            self.assertFalse(repairs.disable_adapter_power_saving(self.logger))

    def test_no_adapter_is_not_an_error(self):
        with patch.object(repairs, "has_admin_privileges", return_value=True), \
             patch.object(repairs, "_run", return_value=SimpleNamespace(
                 stdout="NO_ADAPTER", returncode=0, stderr="")):
            self.assertFalse(repairs.disable_adapter_power_saving(self.logger))

    # 实物网卡描述五花八门：以下都是真实存在过的命名。
    # 早年按 "Wi-Fi|Wireless|WLAN|802.11|Ethernet|GbE" 过滤时，
    # 其中不少根本匹配不到，于是 NO_ADAPTER，节能一次都没关过。
    COMMON_ADAPTER_DESCRIPTIONS = (
        "Realtek 8922AE WiFi 7 PCI-E NIC",
        "Realtek RTL8822CE 802.11ac PCIe Adapter",
        "Realtek PCIe 2.5GbE Family Controller",
        "Realtek PCIe GbE Family Controller",
        "Realtek PCIe FE Family Controller",
        "Realtek USB GbE Family Controller",
        "Intel(R) Wi-Fi 6 AX201 160MHz",
        "Intel(R) Wi-Fi 6E AX210 160MHz",
        "Intel(R) Ethernet Connection (7) I219-V",
        "Intel(R) I211 Gigabit Network Connection",
        "Intel(R) PRO/1000 MT Network Connection",
        "Broadcom 802.11ac Network Adapter",
        "Broadcom NetXtreme Gigabit Ethernet",
        "Qualcomm Atheros QCA61x4A Wireless Network Adapter",
        "MediaTek Wi-Fi 6 MT7921 Wireless LAN Card",
        "MediaTek MT7922 PCIe Network Adapter",
        "Killer Wi-Fi 6 AX1650i",
        "Killer E3000 2.5 Gigabit Ethernet Controller",
        "Marvell AVASTAR Wireless-AC Network Controller",
        "NVIDIA nForce Networking Controller",
        "ASIX AX88179 USB 3.0 to Gigabit Ethernet Adapter",
        "D-Link DGE-530T Gigabit Desktop Adapter",
    )

    def test_name_based_filtering_would_miss_real_adapters(self):
        """记录为什么不再按网卡描述过滤：这批名字就是漏网的例子。"""
        old = re.compile(r"Wi-?Fi|Wireless|WLAN|802\.11|Ethernet|GbE")
        missed = [name for name in self.COMMON_ADAPTER_DESCRIPTIONS if not old.search(name)]
        self.assertGreaterEqual(len(missed), 5, f"按名字过滤会漏：{missed}")

    def test_targets_every_physical_adapter_not_by_name(self):
        captured = {}

        def fake_run(command, logger, timeout=None, env=None):
            captured["command"] = command
            return SimpleNamespace(stdout="OK:WLAN", returncode=0, stderr="")

        with patch.object(repairs, "has_admin_privileges", return_value=True), \
             patch.object(repairs, "_run", side_effect=fake_run):
            repairs.disable_adapter_power_saving(self.logger)
        script = captured["command"][-1]
        self.assertIn("Get-NetAdapter -Physical", script)
        self.assertNotIn(
            "InterfaceDescription -match",
            script,
            "不能再按网卡描述过滤，否则上面那批真实网卡会被漏掉",
        )


if __name__ == "__main__":
    unittest.main()

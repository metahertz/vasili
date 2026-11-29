"""Regression tests for the intermittent HostAP-on-boot failure.

Root cause (see WifiManager._do_start_hostap / _do_boot_hostap_check):

1. Card enumeration ran exactly once at startup, so the onboard radio
   (brcmfmac) finishing firmware load a few seconds *after* the service
   started was never picked up — and HostAP retries reused the stale list, so
   the AP stayed down until a lucky reboot. Fixed by WifiCardManager.
   refresh_cards(): a *safe incremental* re-enumeration that only adds
   newly-appeared interfaces and never disturbs existing (possibly leased)
   cards, called on every HostAP start attempt.

2. The saved 'enabled' flag is read from MongoDB, which may not be ready at
   boot. A bare read returned {} — indistinguishable from a genuine
   'disabled' — so the AP was silently skipped for the whole boot. Fixed by
   _read_hostap_config() returning a reachability flag so the boot check can
   retry while Mongo is still coming up.
"""

from unittest.mock import MagicMock, patch

import pytest

from vasili import WifiCardManager, WifiManager


@pytest.mark.unit
class TestRefreshCardsIncremental:
    """WifiCardManager.refresh_cards() must add late radios without disturbing
    existing cards (the core boot-race fix)."""

    def test_adds_late_interface_and_preserves_existing(self, mock_subprocess):
        with patch('netifaces.interfaces') as nif:
            # Boot: only wlan0 has enumerated yet.
            nif.return_value = ['lo', 'eth0', 'wlan0']
            mgr = WifiCardManager()
            assert [c.interface for c in mgr.cards] == ['wlan0']

            # Mark the existing card in-use to prove refresh preserves the
            # object and its lease state (scan_for_cards would have wiped it).
            wlan0 = mgr.cards[0]
            wlan0.in_use = True

            # wlan1 (e.g. the onboard radio, or a USB adapter) appears late.
            nif.return_value = ['lo', 'eth0', 'wlan0', 'wlan1']
            added = mgr.refresh_cards()

            assert added == 1
            assert [c.interface for c in mgr.cards] == ['wlan0', 'wlan1']
            assert mgr.cards[0] is wlan0            # same object, not rebuilt
            assert mgr.cards[0].in_use is True      # lease state preserved

    def test_is_idempotent(self, mock_subprocess):
        with patch('netifaces.interfaces') as nif:
            nif.return_value = ['lo', 'eth0', 'wlan0', 'wlan1']
            mgr = WifiCardManager()
            assert len(mgr.cards) == 2
            # Nothing new on the bus -> nothing added, no duplicates.
            assert mgr.refresh_cards() == 0
            assert len(mgr.cards) == 2

    def test_ignores_non_wireless(self, mock_subprocess):
        with patch('netifaces.interfaces') as nif:
            nif.return_value = ['lo', 'eth0', 'wlan0']
            mgr = WifiCardManager()
            # A new *non-wireless* interface shows up — must be ignored.
            nif.return_value = ['lo', 'eth0', 'wlan0', 'eth1']
            assert mgr.refresh_cards() == 0
            assert [c.interface for c in mgr.cards] == ['wlan0']


@pytest.mark.unit
class TestHostapConfigReachability:
    """_read_hostap_config() must distinguish 'Mongo unreachable' from
    'genuinely disabled' so a not-yet-ready DB doesn't skip the AP at boot."""

    def _bare_manager(self):
        # Skip the heavy WifiManager.__init__ — _read_hostap_config uses no
        # instance state beyond get_config()/MongoClient.
        return WifiManager.__new__(WifiManager)

    def test_unreachable_returns_not_reachable(self):
        mgr = self._bare_manager()
        with patch('vasili.MongoClient') as mc:
            mc.side_effect = Exception('connection refused')
            cfg, reachable = mgr._read_hostap_config()
            assert cfg == {}
            assert reachable is False
            # Back-compat wrapper still returns {} on failure.
            assert mgr._load_hostap_config() == {}

    def test_reachable_returns_config_and_flag(self):
        mgr = self._bare_manager()
        client = MagicMock()
        client.admin.command.return_value = {'ok': 1}
        client.__getitem__.return_value.__getitem__.return_value.find_one.return_value = {
            '_id': 'hostap', 'config': {'enabled': True, 'ssid': 'Vasili-AP'},
        }
        with patch('vasili.MongoClient', return_value=client):
            cfg, reachable = mgr._read_hostap_config()
            assert reachable is True
            assert cfg == {'enabled': True, 'ssid': 'Vasili-AP'}

    def test_reachable_but_no_doc_is_reachable_empty(self):
        mgr = self._bare_manager()
        client = MagicMock()
        client.admin.command.return_value = {'ok': 1}
        client.__getitem__.return_value.__getitem__.return_value.find_one.return_value = None
        with patch('vasili.MongoClient', return_value=client):
            cfg, reachable = mgr._read_hostap_config()
            assert reachable is True   # DB answered; there's just no saved doc
            assert cfg == {}

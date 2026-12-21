from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

from aymashtain.ble.manager import BleManager, DeviceState, looks_like_led_controller


def test_looks_like_led_controller():
    assert looks_like_led_controller("MR STAR", "11:22:33:44:55:66")
    assert looks_like_led_controller("Triones-01", "AA:BB:CC:DD:EE:FF")
    assert looks_like_led_controller("AnyName", "41:42:00:00:00:01")
    assert not looks_like_led_controller("Logitech Mouse", "00:11:22:33:44:55")


def test_device_state_connected():
    dev = DeviceState(address="41:42:00:00:00:02", name="Strip 1")
    assert not dev.connected
    mock_client = MagicMock()
    mock_client.is_connected = True
    dev.client = mock_client
    assert dev.connected


def test_connect_deduplication():
    async def _run():
        ble = BleManager()
        ble.track("41:42:00:00:00:02", "Strip 1")

        # Simulate ongoing connection
        ble._connecting_addresses.add("41:42:00:00:00:02")
        ok = await ble.connect("41:42:00:00:00:02", "Strip 1")
        assert not ok
        # Clean up
        ble._connecting_addresses.clear()

    asyncio.run(_run())


def test_parallel_connect():
    """Verify that multiple strips can initiate connection simultaneously without serial lock."""
    async def _run():
        ble = BleManager()
        addr1 = "41:42:00:00:00:02"
        addr2 = "41:42:00:00:00:03"
        ble.track(addr1, "Strip 1")
        ble.track(addr2, "Strip 2")

        active_connections = []

        class MockBleakClient:
            def __init__(self, target, timeout=18.0, disconnected_callback=None):
                self.target = target
                self.services = []
                self.is_connected = False

            async def connect(self):
                active_connections.append(self.target)
                await asyncio.sleep(0.05)
                self.is_connected = True

        with patch("bleak.BleakClient", MockBleakClient):
            t1 = asyncio.create_task(ble.connect(addr1))
            t2 = asyncio.create_task(ble.connect(addr2))
            res1, res2 = await asyncio.gather(t1, t2)
            assert res1 is True
            assert res2 is True
            assert ble.devices[addr1].connected is True
            assert ble.devices[addr2].connected is True
            active_addrs = [getattr(t, "address", t) for t in active_connections]
            assert addr1 in active_addrs
            assert addr2 in active_addrs

        await ble.disconnect_all()

    asyncio.run(_run())


def test_scan_and_stop_scan():
    async def _run():
        ble = BleManager()
        logs = []
        ble.log = lambda kind, msg: logs.append((kind, msg))

        mock_dev1 = MagicMock()
        mock_dev1.address = "41:42:00:00:00:02"
        mock_dev1.name = "GATT--DEMO"

        mock_adv1 = MagicMock()
        mock_adv1.local_name = "GATT--DEMO"
        mock_adv1.rssi = -75
        mock_adv1.service_uuids = []

        class MockScanner:
            def __init__(self, *args, **kwargs):
                self.discovered_devices_and_advertisement_data = {
                    "41:42:00:00:00:02": (mock_dev1, mock_adv1)
                }

            async def start(self):
                pass

            async def stop(self):
                pass

        with patch("bleak.BleakScanner", MockScanner):
            scan_task = asyncio.create_task(ble.scan(seconds=1.0))
            await asyncio.sleep(0.05)
            assert ble.is_scanning is True
            await ble.stop_scan()
            results = await scan_task
            assert ble.is_scanning is False
            assert len(results) == 1
            assert results[0].address == "41:42:00:00:00:02"
            assert "41:42:00:00:00:02" in ble._discovered_devices

    asyncio.run(_run())


def test_reconnect_later_pauses_during_scan():
    async def _run():
        ble = BleManager(auto_reconnect=True)
        addr = "41:42:00:00:00:02"
        state = ble.track(addr, "Strip 1")
        ble.is_scanning = True

        # Call _reconnect_later in background
        task = asyncio.create_task(ble._reconnect_later(addr))
        await asyncio.sleep(0.1)
        # Reconnect should be paused waiting for scan to finish
        assert not state.connected
        # Stop scanning and cancel reconnect task
        ble.is_scanning = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_run())

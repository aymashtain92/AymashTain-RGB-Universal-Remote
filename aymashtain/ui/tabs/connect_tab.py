"""Scan, connect and manage LED controllers."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext

STATUS_COLORS = {"connected": "#10B981", "connecting": "#F59E0B", "disconnected": "#EF4444"}


class ConnectTab(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx

        layout = QVBoxLayout(self)

        controls = QHBoxLayout()
        self.btn_scan = QPushButton("Scan for devices")
        self.btn_scan.setProperty("accent", True)
        self.btn_scan.clicked.connect(self._scan_toggle)
        self.spin_scan = QSpinBox()
        self.spin_scan.setRange(2, 45)
        self.spin_scan.setValue(int(ctx.settings.scan_seconds))
        self.spin_scan.setSuffix(" s")
        self.spin_scan.setToolTip("Scan duration in seconds. Increase to 25-35s if strips are distant or behind obstacles.")
        self.chk_only_candidates = QCheckBox("Only likely LED controllers")
        self.chk_only_candidates.setChecked(True)
        self.chk_only_candidates.stateChanged.connect(self._refresh_scan_table)
        self.chk_auto_reconnect = QCheckBox("Auto-reconnect")
        self.chk_auto_reconnect.setChecked(ctx.settings.auto_reconnect)
        self.chk_auto_reconnect.stateChanged.connect(self._toggle_reconnect)

        controls.addWidget(self.btn_scan)
        controls.addWidget(QLabel("Duration"))
        controls.addWidget(self.spin_scan)
        controls.addWidget(self.chk_only_candidates)
        controls.addWidget(self.chk_auto_reconnect)
        controls.addStretch()
        layout.addLayout(controls)

        scan_box = QGroupBox("Discovered devices")
        scan_layout = QVBoxLayout(scan_box)
        self.table_scan = QTableWidget(0, 4)
        self.table_scan.setHorizontalHeaderLabels(["Name", "Address", "RSSI", "Likely LED"])
        self.table_scan.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table_scan.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table_scan.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table_scan.doubleClicked.connect(self._connect_selected)
        scan_layout.addWidget(self.table_scan)

        scan_actions = QHBoxLayout()
        btn_add = QPushButton("Connect selected")
        btn_add.clicked.connect(self._connect_selected)
        btn_save = QPushButton("Remember selected")
        btn_save.clicked.connect(self._remember_selected)
        scan_actions.addWidget(btn_add)
        scan_actions.addWidget(btn_save)
        scan_actions.addStretch()
        scan_layout.addLayout(scan_actions)
        layout.addWidget(scan_box)

        known_box = QGroupBox("My strips")
        known_layout = QVBoxLayout(known_box)
        self.table_known = QTableWidget(0, 5)
        self.table_known.setHorizontalHeaderLabels(["Name", "Address", "Signal", "Status", "Write char"])
        self.table_known.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table_known.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table_known.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        known_layout.addWidget(self.table_known)

        known_actions = QHBoxLayout()
        for label, slot, accent in (
            ("Connect all", self._connect_all, True),
            ("Connect selected", self._connect_known_selected, False),
            ("Identify (blink)", self._identify_selected, False),
            ("Disconnect all", self._disconnect_all, False),
            ("Forget selected", self._forget_selected, False),
        ):
            button = QPushButton(label)
            button.setProperty("accent", accent)
            button.clicked.connect(slot)
            known_actions.addWidget(button)
        known_actions.addStretch()
        known_layout.addLayout(known_actions)
        layout.addWidget(known_box, stretch=1)

        self._scan_results = []
        self.refresh()

    # --- scanning ---------------------------------------------------------

    def _scan_toggle(self) -> None:
        if self.ctx.ble.is_scanning:
            self.btn_scan.setEnabled(False)
            self.btn_scan.setText("Stopping…")
            self.ctx.run(self._stop_scan_async())
        else:
            self.btn_scan.setText("Stop scan")
            self.btn_scan.setProperty("accent", False)
            self.btn_scan.style().unpolish(self.btn_scan)
            self.btn_scan.style().polish(self.btn_scan)
            self.ctx.settings.scan_seconds = float(self.spin_scan.value())
            self.ctx.run(self._scan_async())

    async def _stop_scan_async(self) -> None:
        try:
            await self.ctx.ble.stop_scan()
        finally:
            self.btn_scan.setEnabled(True)
            self.btn_scan.setText("Scan for devices")
            self.btn_scan.setProperty("accent", True)
            self.btn_scan.style().unpolish(self.btn_scan)
            self.btn_scan.style().polish(self.btn_scan)

    async def _scan_async(self) -> None:
        try:
            self._scan_results = await self.ctx.ble.scan(self.ctx.settings.scan_seconds)
            self._refresh_scan_table()
        finally:
            self.btn_scan.setEnabled(True)
            self.btn_scan.setText("Scan for devices")
            self.btn_scan.setProperty("accent", True)
            self.btn_scan.style().unpolish(self.btn_scan)
            self.btn_scan.style().polish(self.btn_scan)

    def _refresh_scan_table(self) -> None:
        only_candidates = self.chk_only_candidates.isChecked()
        rows = [r for r in self._scan_results if r.is_candidate or not only_candidates]
        self.table_scan.setRowCount(len(rows))
        for row, result in enumerate(rows):
            self.table_scan.setItem(row, 0, QTableWidgetItem(result.name))
            self.table_scan.setItem(row, 1, QTableWidgetItem(result.address))
            self.table_scan.setItem(
                row, 2, QTableWidgetItem("—" if result.rssi is None else f"{result.rssi} dBm")
            )
            self.table_scan.setItem(row, 3, QTableWidgetItem("yes" if result.is_candidate else ""))

    def _selected_scan_rows(self) -> list[tuple[str, str]]:
        out = []
        for index in self.table_scan.selectionModel().selectedRows():
            name = self.table_scan.item(index.row(), 0).text()
            address = self.table_scan.item(index.row(), 1).text()
            out.append((address, name))
        return out

    def _connect_selected(self) -> None:
        rows = self._selected_scan_rows()
        if not rows:
            return
        for address, name in rows:
            self._remember(address, name)
        self.ctx.run(self._connect_selected_scan_async(rows))
        self.refresh()

    async def _connect_selected_scan_async(self, rows: list[tuple[str, str]]) -> None:
        import asyncio
        for index, (address, name) in enumerate(rows, start=1):
            self.ctx.log("ble", f"Connecting strip [{index}/{len(rows)}]: {name}…")
            await self.ctx.ble.connect(address, name)
            await asyncio.sleep(0.6)
        self.refresh()

    def _remember_selected(self) -> None:
        for address, name in self._selected_scan_rows():
            self._remember(address, name)
        self.refresh()

    def _remember(self, address: str, name: str) -> None:
        self.ctx.db.upsert_device(address, name)
        known = {entry["address"] for entry in self.ctx.settings.known_devices}
        if address not in known:
            self.ctx.settings.known_devices.append({"address": address, "name": name})
        self.ctx.ble.track(address, name)

    # --- known devices ----------------------------------------------------

    def refresh(self) -> None:
        for entry in self.ctx.settings.known_devices:
            self.ctx.ble.track(entry["address"], entry.get("name", ""))

        states = list(self.ctx.ble.devices.values())
        if self.table_known.rowCount() != len(states):
            self.table_known.setRowCount(len(states))

        for row, state in enumerate(states):
            item0 = self.table_known.item(row, 0)
            if item0 is None or item0.text() != state.name:
                item0 = QTableWidgetItem(state.name)
                item0.setData(Qt.UserRole, state.address)
                self.table_known.setItem(row, 0, item0)

            item1 = self.table_known.item(row, 1)
            if item1 is None or item1.text() != state.address:
                self.table_known.setItem(row, 1, QTableWidgetItem(state.address))

            item2 = self.table_known.item(row, 2)
            if state.last_rssi is not None:
                rssi = state.last_rssi
                if rssi >= -70:
                    sig_label, sig_color = f"Excellent ({rssi} dBm)", "#10B981"
                elif rssi >= -82:
                    sig_label, sig_color = f"Good ({rssi} dBm)", "#38BDF8"
                else:
                    sig_label, sig_color = f"Weak / Distant ({rssi} dBm)", "#F59E0B"
            else:
                sig_label, sig_color = "—", "#71717A"

            if item2 is None or item2.text() != sig_label:
                item2 = QTableWidgetItem(sig_label)
                item2.setForeground(_brush(sig_color))
                self.table_known.setItem(row, 2, item2)

            item3 = self.table_known.item(row, 3)
            if state.connected:
                status_text = "🟢 Connected"
                color = "#10B981"
            elif state.status == "connecting":
                status_text = "🟡 Connecting…"
                color = "#F59E0B"
            else:
                status_text = (
                    f"🔴 Disconnected ({state.failures} fail)"
                    if state.failures
                    else "🔴 Disconnected"
                )
                color = "#EF4444"

            if item3 is None or item3.text() != status_text:
                item3 = QTableWidgetItem(status_text)
                item3.setToolTip(f"status: {state.status}, failures: {state.failures}")
                item3.setData(Qt.ToolTipRole, state.status)
                item3.setForeground(_brush(color))
                self.table_known.setItem(row, 3, item3)

            item4 = self.table_known.item(row, 4)
            if item4 is None or item4.text() != state.char_uuid:
                self.table_known.setItem(row, 4, QTableWidgetItem(state.char_uuid))

    def _selected_known(self) -> list[str]:
        return [
            self.table_known.item(index.row(), 1).text()
            for index in self.table_known.selectionModel().selectedRows()
        ]

    def _connect_all(self) -> None:
        self.ctx.run(self._connect_all_async())

    async def _connect_all_async(self) -> None:
        import asyncio
        devices_to_connect = [
            (addr, state) for addr, state in self.ctx.ble.devices.items()
            if not state.connected
        ]
        if not devices_to_connect:
            self.ctx.log("ble", "All strips are already connected.")
            return

        self.ctx.log("ble", f"Starting sequential connection for {len(devices_to_connect)} strip(s)…")
        for index, (address, state) in enumerate(devices_to_connect, start=1):
            self.ctx.log("ble", f"Connecting strip [{index}/{len(devices_to_connect)}]: {state.name} ({address})…")
            await self.ctx.ble.connect(address, state.name)
            await asyncio.sleep(0.8)
        self.refresh()

    def _connect_known_selected(self) -> None:
        selected = self._selected_known()
        if not selected:
            return
        self.ctx.run(self._connect_selected_known_async(selected))

    async def _connect_selected_known_async(self, addresses: list[str]) -> None:
        import asyncio
        for index, addr in enumerate(addresses, start=1):
            state = self.ctx.ble.devices.get(addr)
            name = state.name if state else addr
            if state and state.connected:
                continue
            self.ctx.log("ble", f"Connecting strip [{index}/{len(addresses)}]: {name}…")
            await self.ctx.ble.connect(addr, name)
            await asyncio.sleep(0.8)
        self.refresh()

    def _identify_selected(self) -> None:
        for address in self._selected_known():
            self.ctx.run(self.ctx.ble.identify(address))

    def _disconnect_all(self) -> None:
        self.ctx.run(self.ctx.ble.disconnect_all())

    def _forget_selected(self) -> None:
        for address in self._selected_known():
            self.ctx.run(self.ctx.ble.disconnect(address))
            self.ctx.ble.devices.pop(address, None)
            self.ctx.db.forget_device(address)
            self.ctx.settings.known_devices = [
                entry for entry in self.ctx.settings.known_devices if entry["address"] != address
            ]
        self.refresh()

    def _toggle_reconnect(self) -> None:
        enabled = self.chk_auto_reconnect.isChecked()
        self.ctx.settings.auto_reconnect = enabled
        self.ctx.ble.auto_reconnect = enabled


def _brush(color: str):
    from PySide6.QtGui import QBrush, QColor

    return QBrush(QColor(color))

import json
import os
import re
import threading
from datetime import datetime

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QCursor, QFont
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QHeaderView,
    QScrollArea,
    QSizePolicy,
    QWidget,
)

from config import get_all_logs_dirs, get_monthly_logs_dir_for, safe_json_save
from system_logging import SYSTEM_LOGGER
from worker import DailyBackupFetchThread, MonthlyBackupFetchThread

_BACKUP_FILE_LOCK = threading.RLock()


def _merge_backup_records(existing_records, incoming_records):
    merged = {}
    for record in existing_records + incoming_records:
        if not isinstance(record, dict):
            continue
        key = (record.get("job_name"), str(record.get("start_time", "")))
        previous = merged.get(key, {})
        merged[key] = {
            **previous,
            **{
                field: value
                for field, value in record.items()
                if value is not None and value != "" and value != []
            },
        }
    return sorted(
        merged.values(),
        key=lambda record: str(record.get("start_time", "")),
        reverse=True,
    )


def _merge_backup_conflict_files(path):
    """Merge OneDrive device-suffixed backup copies before updating the canonical file."""
    directory = os.path.dirname(path)
    canonical_name = os.path.basename(path)
    stem, extension = os.path.splitext(canonical_name)
    pattern = re.compile(
        rf"^{re.escape(stem)}-.+{re.escape(extension)}$",
        re.IGNORECASE,
    )
    try:
        conflict_paths = [
            os.path.join(directory, name)
            for name in os.listdir(directory)
            if pattern.fullmatch(name)
        ]
    except OSError as exc:
        SYSTEM_LOGGER.error("Could not scan for backup conflict copies in %s: %s", directory, exc)
        return False

    if not conflict_paths:
        return True

    canonical_data = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                canonical_data = json.load(handle) or {}
            if not isinstance(canonical_data, dict):
                raise ValueError("Canonical backup history must contain a JSON object")
        except (OSError, ValueError) as exc:
            SYSTEM_LOGGER.error("Could not read canonical backup history %s: %s", path, exc)
            return False

    processed_paths = []
    has_unprocessed_copy = False
    for conflict_path in conflict_paths:
        try:
            with open(conflict_path, "r", encoding="utf-8") as handle:
                conflict_data = json.load(handle) or {}
            if not isinstance(conflict_data, dict):
                raise ValueError("Conflict backup history must contain a JSON object")
        except (OSError, ValueError) as exc:
            SYSTEM_LOGGER.error("Could not read backup conflict copy %s: %s", conflict_path, exc)
            has_unprocessed_copy = True
            continue

        valid_copy = True
        for key, incoming in conflict_data.items():
            existing = canonical_data.get(key)
            if isinstance(incoming, list):
                if (
                    (existing is not None and not isinstance(existing, list))
                    or any(not isinstance(record, dict) for record in incoming)
                    or (
                        isinstance(existing, list)
                        and any(not isinstance(record, dict) for record in existing)
                    )
                ):
                    SYSTEM_LOGGER.error(
                        "Unexpected backup history format for %s in %s",
                        key,
                        conflict_path,
                    )
                    valid_copy = False
                    break
                canonical_data[key] = _merge_backup_records(existing or [], incoming)
            elif isinstance(incoming, dict):
                if existing is not None and not isinstance(existing, dict):
                    SYSTEM_LOGGER.error(
                        "Unexpected backup metadata format for %s in %s",
                        key,
                        conflict_path,
                    )
                    valid_copy = False
                    break
                merged_metadata = dict(existing or {})
                for metadata_key, metadata_value in incoming.items():
                    if isinstance(metadata_value, dict) and isinstance(
                        merged_metadata.get(metadata_key), dict
                    ):
                        merged_metadata[metadata_key] = {
                            **merged_metadata[metadata_key],
                            **{
                                field: value
                                for field, value in metadata_value.items()
                                if value is not None and value != ""
                            },
                        }
                    elif metadata_key not in merged_metadata or metadata_value not in (
                        None,
                        "",
                    ):
                        merged_metadata[metadata_key] = metadata_value
                canonical_data[key] = merged_metadata
            elif key not in canonical_data:
                canonical_data[key] = incoming
        if valid_copy:
            processed_paths.append(conflict_path)
        else:
            has_unprocessed_copy = True

    if not processed_paths:
        return False
    if not safe_json_save(path, canonical_data):
        SYSTEM_LOGGER.error("Could not save merged backup history to %s", path)
        return False

    all_removed = not has_unprocessed_copy
    for conflict_path in processed_paths:
        try:
            os.remove(conflict_path)
        except OSError as exc:
            all_removed = False
            SYSTEM_LOGGER.error(
                "Merged backup conflict copy but could not remove %s: %s",
                conflict_path,
                exc,
            )
    return all_removed


class BackupManagementWidget(QWidget):
    ACTIVE_BUTTON_STYLE = """
        QPushButton {
            background-color: #0078D4;
            color: white;
            font-weight: bold;
            border: 1px solid #005A9E;
            border-radius: 4px;
            padding: 5px 12px;
        }
    """
    DEFAULT_BUTTON_STYLE = """
        QPushButton {
            background-color: #F3F3F3;
            color: #333333;
            border: 1px solid #CCCCCC;
            border-radius: 4px;
            padding: 5px 12px;
        }
        QPushButton:hover {
            background-color: #E5E5E5;
        }
    """

    def __init__(self, server_configs, credentials_provider, credentials_validated_provider, status_callback=None, parent=None):
        super().__init__(parent)
        self.server_configs = server_configs
        self.credentials_provider = credentials_provider
        self.credentials_validated_provider = credentials_validated_provider
        self.status_callback = status_callback
        self.backup_selected_server = None
        self.backup_fetch_thread = None
        self.backup_fetch_threads = {}
        self.backup_tables = {}
        self.backup_average_labels = {}
        self.backup_weekly_average_labels = {}
        self.backup_monthly_average_labels = {}
        self.backup_running_monthly_records = {}
        self.backup_server_buttons = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        header = QFrame(self)
        header.setObjectName("pageHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(32, 14, 32, 14)
        title = QLabel("Backup Management", header)
        title.setObjectName("pageHeaderTitle")
        title.setFont(QFont("Segoe UI", 18, QFont.Weight.Bold))
        header_layout.addWidget(title)
        header_layout.addStretch()
        layout.addWidget(header)

        divider = QFrame(self)
        divider.setObjectName("pageHeaderDivider")
        divider.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(divider)

        self.content_scroll_area = QScrollArea(self)
        self.content_scroll_area.setWidgetResizable(True)
        self.content_scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.content_scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.content_scroll_area.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(24, 16, 24, 24)
        content_layout.setSpacing(8)
        self.content_scroll_area.setWidget(content)
        layout.addWidget(self.content_scroll_area, stretch=1)
        subtitle = QLabel("Selected systems - averages for the selected month")
        subtitle.setFont(QFont("Segoe UI", 10, QFont.Weight.Normal))
        content_layout.addWidget(subtitle)

        # Control Row containing Server Buttons and Month Selector
        self.server_row = QHBoxLayout()
        self.server_row.addWidget(QLabel("Server:"))
        for server_name in sorted(self.server_configs):
            button = QPushButton(server_name)
            button.setProperty("server_key", server_name)
            button.setMaximumWidth(100)
            button.setCheckable(True)
            button.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            button.setToolTip(f"View backup data for {server_name}")
            button.setStyleSheet(self.DEFAULT_BUTTON_STYLE)
            button.clicked.connect(lambda checked, name=server_name: self.select_server(name))
            self.server_row.addWidget(button)
            self.backup_server_buttons.append(button)
        if not self.backup_server_buttons:
            self.server_row.addWidget(QLabel("No servers configured"))

        self.server_row.addStretch()

        # Month Selector Dropdown
        self.server_row.addWidget(QLabel("Month:"))
        self.month_combo = QComboBox()
        self.month_combo.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._populate_month_selector()
        self.month_combo.currentIndexChanged.connect(self._on_month_changed)
        self.server_row.addWidget(self.month_combo)

        content_layout.addLayout(self.server_row)

        tables_layout = QHBoxLayout()
        tables_layout.setSpacing(16)
        daily_monthly_layout = QVBoxLayout()
        daily_monthly_layout.setSpacing(8)
        daily_monthly_layout.addWidget(
            self._create_backup_panel("Daily/Weekly Backup", "daily"),
            stretch=1,
        )
        daily_monthly_layout.addWidget(
            self._create_backup_panel("Monthly Backup", "monthly", compact=True)
        )
        tables_layout.addLayout(daily_monthly_layout, stretch=1)
        tables_layout.addWidget(self._create_backup_panel("Journal Backup", "journal"), stretch=1)
        content_layout.addLayout(tables_layout, stretch=1)

        self.hourly_timer = QTimer(self)
        self.hourly_timer.setInterval(60 * 60 * 1000)
        self.hourly_timer.timeout.connect(self.fetch_all_backup_data)
        if self.backup_server_buttons:
            self.select_server(self.backup_server_buttons[0].property("server_key"))

    def _populate_month_selector(self):
        selected_month = self.month_combo.currentData()
        self.month_combo.clear()
        found_months = set()

        # Scan monthly archive folders for backup files.
        for logs_dir in get_all_logs_dirs():
            if not os.path.exists(logs_dir):
                continue
            for filename in os.listdir(logs_dir):
                if filename.endswith(".json") and ("_backup_" in filename):
                    parts = filename.rsplit("_backup_", 1)
                    if len(parts) == 2:
                        month_part = parts[1].replace(".json", "")
                        try:
                            datetime.strptime(month_part, "%Y-%m")
                            found_months.add(month_part)
                        except ValueError:
                            pass

        # Always include current month even if no log file has been created yet
        current_month = datetime.now().strftime("%Y-%m")
        found_months.add(current_month)

        # Sort months descending (newest first)
        sorted_months = sorted(found_months, reverse=True)

        # Populate combo box with formatted Month Year string
        for month_str in sorted_months:
            date_obj = datetime.strptime(month_str, "%Y-%m")
            display_str = date_obj.strftime("%B %Y")
            self.month_combo.addItem(display_str, month_str)
        if selected_month:
            selected_index = self.month_combo.findData(selected_month)
            if selected_index >= 0:
                self.month_combo.setCurrentIndex(selected_index)

    def _selected_month_prefix(self):
        return self.month_combo.currentData() or datetime.now().strftime("%Y-%m")

    def _on_month_changed(self):
        if self.backup_selected_server:
            for backup_type in self.backup_tables:
                self._load_backup_json(self.backup_selected_server, backup_type)
            self.fetch_backup_data("monthly")

    def _create_backup_panel(self, title_text, backup_type, compact=False):
        panel = QGroupBox(title_text)
        panel.setMinimumWidth(420)
        panel.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed if compact else QSizePolicy.Policy.Expanding,
        )
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(10, 8, 10, 10)
        panel_layout.setSpacing(4 if compact else 8)

        headers = ["Job ID / Name", "Start Time", "End Time", "Duration", "Status"]
        if backup_type in {"daily", "monthly"}:
            headers.append("Tape")
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setWordWrap(False)
        vertical_header = table.verticalHeader()
        horizontal_header = table.horizontalHeader()
        if vertical_header is not None:
            vertical_header.setVisible(False)
        if horizontal_header is not None:
            horizontal_header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        if compact:
            table.setFixedHeight(76)
            table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        else:
            table.setMinimumHeight(310)
            table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        panel_layout.addWidget(table, stretch=0 if compact else 1)
        average_title = {
            "daily": "Daily Average",
            "journal": "Average",
            "monthly": "Monthly Average",
        }[backup_type]
        average_label = QLabel(f"{average_title}: 00h 00m")
        average_label.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
        average_label.setContentsMargins(6, 0, 0, 0)
        panel_layout.addWidget(average_label)
        weekly_average_label = None
        if backup_type == "daily":
            weekly_average_label = QLabel("Weekly Average: 00h 00m")
            weekly_average_label.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
            weekly_average_label.setContentsMargins(6, 0, 0, 0)
            panel_layout.addWidget(weekly_average_label)
        self.backup_tables[backup_type] = table
        self.backup_average_labels[backup_type] = average_label
        if weekly_average_label is not None:
            self.backup_weekly_average_labels[backup_type] = weekly_average_label
        if backup_type == "monthly":
            self.backup_monthly_average_labels[backup_type] = average_label
        return panel

    def select_server(self, server_name):
        self.backup_selected_server = server_name
        
        # Highlight active server button
        for button in self.backup_server_buttons:
            is_selected = (button.property("server_key") == server_name)
            button.setChecked(is_selected)
            button.setStyleSheet(self.ACTIVE_BUTTON_STYLE if is_selected else self.DEFAULT_BUTTON_STYLE)

        for table in self.backup_tables.values():
            table.setProperty("selected_server", server_name)

        # Refresh months dropdown to pick up newly created monthly logs
        self.month_combo.blockSignals(True)
        self._populate_month_selector()
        self.month_combo.blockSignals(False)

        for backup_type in self.backup_tables:
            self._load_backup_json(server_name, backup_type)
            
        self.fetch_all_backup_data()
        self._set_status(f"Status: Backup data selected for {server_name}.")

    def _job_name_for(self, backup_type, server_name=None):
        target_server = server_name or self.backup_selected_server
        config = self.server_configs.get(target_server, {})

        key = {
            "daily": "daily_backup_name",
            "journal": "journal_backup_name",
            "monthly": "monthly_backup_name",
        }[backup_type]
        val = str(config.get(key, "") or "").strip()

        if backup_type == "monthly":
            return val.upper() if val else "MONTHLYBKU"

        if not val and backup_type == "journal":
            raw_daily = str(config.get("daily_backup_name", "") or "").strip()
            parts = raw_daily.split()
            if len(parts) > 1:
                return parts[1].upper()

        if val:
            parts = val.split()
            if backup_type == "daily":
                return parts[0].upper()
            elif backup_type == "journal":
                return parts[1].upper() if len(parts) > 1 else parts[0].upper()

        return "DAILYSWA" if backup_type == "daily" else "JRNBKUP"

    def _backup_json_path(self, backup_type, month_prefix=None):
        prefix = month_prefix or self._selected_month_prefix()
        logs_dir = get_monthly_logs_dir_for(prefix)
        return os.path.join(logs_dir, f"{backup_type}_backup_{prefix}.json")

    def _load_backup_json(self, server_name, backup_type):
        records = []
        month_prefix = self._selected_month_prefix()
        path = self._backup_json_path(backup_type, month_prefix)
        with _BACKUP_FILE_LOCK:
            if not _merge_backup_conflict_files(path):
                self._set_status(
                    f"Backup conflict copies for {backup_type} could not all be merged."
                )
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as file:
                    all_records = (json.load(file) or {}).get(server_name, [])
                    records.extend(
                        record
                        for record in all_records
                        if str(record.get("start_time", "")).startswith(month_prefix)
                    )
        except (OSError, ValueError):
            pass
        if (
            backup_type == "monthly"
            and month_prefix == datetime.now().strftime("%Y-%m")
        ):
            running_monthly = self.backup_running_monthly_records.get(server_name)
            if running_monthly is not None:
                existing_starts = {str(record.get("start_time", "")) for record in records}
                for record in running_monthly:
                    if str(record.get("start_time", "")) not in existing_starts:
                        records.append(record)
        records.sort(key=lambda record: str(record.get("start_time", "")), reverse=True)
        if backup_type == "monthly":
            records = records[:1]
        self._populate_backup_table(self.backup_tables[backup_type], records)

    def _populate_backup_table(self, table, records):
        backup_type = next(
            (kind for kind, backup_table in self.backup_tables.items() if backup_table is table),
            None,
        )
        if backup_type == "monthly":
            records = sorted(
                records,
                key=lambda record: str(record.get("start_time", "")),
                reverse=True,
            )[:1]
        table.setRowCount(len(records))
        for row_index, record in enumerate(records):
            start_time = record.get("start_time", "")
            end_time = record.get("end_time", "")
            job_name = record.get("job_name", "")
            backup_status = record.get("backup_status", "")
            if not backup_status and start_time and not end_time:
                backup_status = "RUNNING"
            elif (
                not backup_status
                and backup_type == "monthly"
                and self._backup_duration_seconds(start_time, end_time) is not None
            ):
                backup_status = (
                    "COMPLETED WITH ERRORS"
                    if record.get("has_completion_errors")
                    else "COMPLETED"
                )
            values = [
                job_name,
                start_time,
                end_time,
                self._backup_duration(start_time, end_time),
                backup_status,
            ]
            if backup_type in {"daily", "monthly"}:
                tape_volumes = record.get("tape_volumes", [])
                if isinstance(tape_volumes, str):
                    tape_volumes = [tape_volumes] if tape_volumes else []
                values.append(", ".join(str(volume) for volume in tape_volumes) or "Not reported")
            for column_index, value in enumerate(values):
                table.setItem(row_index, column_index, QTableWidgetItem(str(value or "")))
        if backup_type is not None:
            self.backup_average_labels[backup_type].setText(
                f"{'Daily Average' if backup_type == 'daily' else 'Monthly Average' if backup_type == 'monthly' else 'Average'}: "
                f"{self._average_backup_duration(self._weekday_records(records) if backup_type == 'daily' else records)}"
            )
            if backup_type == "daily":
                self.backup_weekly_average_labels[backup_type].setText(
                    f"Weekly Average: {self._average_backup_duration(self._sunday_records(records))}"
                )

    @staticmethod
    def _record_start_date(record):
        value = record.get("start_time", "")
        try:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed.date()
        except (TypeError, ValueError):
            return None

    @classmethod
    def _record_month_prefix(cls, record):
        start_date = cls._record_start_date(record)
        return start_date.strftime("%Y-%m") if start_date else datetime.now().strftime("%Y-%m")

    @classmethod
    def _weekday_records(cls, records):
        return [record for record in records if (start_date := cls._record_start_date(record)) is not None and start_date.weekday() < 6]

    @classmethod
    def _sunday_records(cls, records):
        return [record for record in records if (start_date := cls._record_start_date(record)) is not None and start_date.weekday() == 6]

    @classmethod
    def _average_backup_duration(cls, records):
        durations = []
        for record in records:
            seconds = cls._backup_duration_seconds(
                record.get("start_time", ""), record.get("end_time", "")
            )
            if seconds is not None:
                durations.append(seconds)
        if not durations:
            return "00h 00m"
        average_seconds = round(sum(durations) / len(durations))
        hours, remainder = divmod(average_seconds, 3600)
        minutes = remainder // 60
        return f"{hours:02d}h {minutes:02d}m"

    @staticmethod
    def _backup_duration_seconds(start_time, end_time):
        if not start_time or not end_time:
            return None
        try:
            start = start_time if isinstance(start_time, datetime) else datetime.fromisoformat(str(start_time).replace("Z", "+00:00"))
            end = end_time if isinstance(end_time, datetime) else datetime.fromisoformat(str(end_time).replace("Z", "+00:00"))
            return max(0, int((end - start).total_seconds()))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _backup_duration(start_time, end_time):
        seconds = BackupManagementWidget._backup_duration_seconds(start_time, end_time)
        if not start_time:
            return ""
        if not end_time:
            return "RUNNING"
        if seconds is None:
            return ""
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}h {minutes:02d}m {seconds:02d}s"

    def fetch_selected_daily_backup(self):
        self.fetch_backup_data("daily")

    def fetch_all_backup_data(self):
        self.fetch_backup_data("daily")
        self.fetch_backup_data("journal")
        self.fetch_backup_data("monthly")

    def fetch_backup_data(self, backup_type):
        if not self.backup_selected_server or not self.credentials_validated_provider():
            return
        thread = self.backup_fetch_threads.get(backup_type)
        if thread is not None and thread.isRunning():
            return
        config = self.server_configs.get(self.backup_selected_server, {})
        host = config.get("host", "") if isinstance(config, dict) else str(config)
        db = config.get("db", "*LOCAL") if isinstance(config, dict) else "*LOCAL"
        username, password = self.credentials_provider()
        job_name = self._job_name_for(backup_type, self.backup_selected_server)
        if backup_type == "monthly":
            year, month = map(int, self._selected_month_prefix().split("-"))
            month_start = datetime(year, month, 1)
            next_month = datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
            thread = MonthlyBackupFetchThread(
                self.backup_selected_server,
                host,
                db,
                username,
                password,
                job_name,
                month_start,
                next_month,
            )
        else:
            thread = DailyBackupFetchThread(
                self.backup_selected_server, host, db, username, password, job_name
            )
        self.backup_fetch_threads[backup_type] = thread
        thread.data_ready.connect(
            lambda server_name, records, kind=backup_type: self._handle_backup_data(kind, server_name, records)
        )
        thread.host_name_ready.connect(self._handle_host_name)
        thread.error.connect(
            lambda server_name, message, kind=backup_type: self._handle_backup_error(kind, server_name, message)
        )
        thread.start()

    def _handle_host_name(self, server_name, host_name):
        for button in self.backup_server_buttons:
            if button.property("server_key") == server_name:
                button.setText(host_name)
                button.setToolTip(f"View backup data for {host_name} ({server_name})")
                break

        self.backup_server_buttons.sort(key=lambda btn: btn.text())

        for button in self.backup_server_buttons:
            self.server_row.removeWidget(button)

        for i in range(len(self.backup_server_buttons)):
            self.server_row.insertWidget(i + 1, self.backup_server_buttons[i])

    def _handle_backup_data(self, backup_type, server_name, records):
        if backup_type == "monthly":
            self.backup_running_monthly_records[server_name] = [
                record
                for record in records
                if isinstance(record, dict)
                and record.get("start_time")
                and not record.get("end_time")
            ]

        records_by_month = {}
        for record in records:
            if not isinstance(record, dict):
                continue
            month_prefix = self._record_month_prefix(record)
            records_by_month.setdefault(month_prefix, []).append(record)

        with _BACKUP_FILE_LOCK:
            for month_prefix, month_records in records_by_month.items():
                path = self._backup_json_path(backup_type, month_prefix)
                if not _merge_backup_conflict_files(path):
                    self._handle_backup_error(
                        backup_type,
                        server_name,
                        "Could not merge backup conflict copies; the new history was not saved.",
                    )
                    return
                data = self._read_backup_file(path)
                existing_records = data.get(server_name, [])

                data[server_name] = _merge_backup_records(
                    existing_records,
                    month_records,
                )

                if not safe_json_save(path, data):
                    self._handle_backup_error(
                        backup_type,
                        server_name,
                        "Could not save backup history; the destination is unavailable.",
                    )
                    return

        selected_month = self._selected_month_prefix()
        self.month_combo.blockSignals(True)
        self._populate_month_selector()
        selected_index = self.month_combo.findData(selected_month)
        if selected_index >= 0:
            self.month_combo.setCurrentIndex(selected_index)
        self.month_combo.blockSignals(False)
        if server_name == self.backup_selected_server:
            self._load_backup_json(server_name, backup_type)

    def _handle_backup_error(self, backup_type, server_name, message):
        current_month = datetime.now().strftime("%Y-%m")
        path = self._backup_json_path(backup_type, current_month)
        with _BACKUP_FILE_LOCK:
            if not _merge_backup_conflict_files(path):
                self._set_status(
                    f"Backup conflict copies for {backup_type} could not all be merged."
                )
                return
            data = self._read_backup_file(path)
            data.setdefault(server_name, [])
            data.setdefault("_errors", {})[server_name] = {
                "message": message,
                "timestamp": datetime.now().isoformat(timespec="seconds"),
            }
            safe_json_save(path, data)
        self._set_status(f"Backup error for {server_name}: {message}")

    @staticmethod
    def _read_backup_file(path):
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as file:
                    data = json.load(file) or {}
                    return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            pass
        return {}

    def _set_status(self, message):
        if self.status_callback is not None:
            self.status_callback(message)

    def start_hourly_refresh(self):
        self.hourly_timer.start()
        self.fetch_all_backup_data()

    def stop_refresh(self):
        self.hourly_timer.stop()
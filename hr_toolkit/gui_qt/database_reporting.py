"""Desktop state for attendance connection settings and on-demand scope queries."""
from __future__ import annotations

import threading
from datetime import date, timedelta
from time import monotonic

from hr_toolkit import attendance_db as database
from hr_toolkit import attendance_db_queries as queries
from hr_toolkit import runlog
from .compat import QFileDialog, QObject, Property, QSettings, Signal, Slot


_FILTER_DEFAULTS = {
    "company": "", "dept": "", "all_departments": False, "children": False,
    "grain": "auto", "units": "legacy", "rest_unit": "days", "hours": 7,
    "valid_months": 3, "remark_unit": "day", "out": False, "trip": False, "confirm": "all", "wage": "all",
}
_DATE_OVERRIDES = ("day_start", "day_end", "week_start", "week_end", "month_start", "month_end", "as_of")
_COVERAGE_FILTERS = {"month", "day_start", "day_end", "grain", "confirm", "wage"}


def _default_month():
    return (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


class DatabaseReporting(QObject):
    sourceChanged = Signal()
    connectionsChanged = Signal()
    activeConnectionChanged = Signal()
    stateChanged = Signal()
    scopeChanged = Signal()
    coverageChanged = Signal()
    configSaved = Signal(str, str)
    valuesRestored = Signal()
    logMessage = Signal(str, str)
    _finished = Signal(object, str, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._preferences = QSettings("HRToolkit", "AttendanceReports")
        self._direct = self._preferences.value("source", "files") == "database"
        self._values = dict(_FILTER_DEFAULTS, month=_default_month(), opening_mode="auto")
        self._connections = []
        self._organisations = []
        self._baseline = ""
        self._busy = False
        self._profile_id = ""
        self._profile_revision = ""
        self._message = ""
        self._message_level = "info"
        self._coverage_state = "pending"
        self._finished.connect(self._on_finished)

    @Property(bool, notify=sourceChanged)
    def direct(self):
        return self._direct

    @Slot(bool)
    def setDirect(self, value):
        if self._direct != value:
            self._direct = value
            self._preferences.setValue("source", "database" if value else "files")
            self.sourceChanged.emit()
        if value:
            self.activate()

    @Property(bool, notify=stateChanged)
    def busy(self):
        return self._busy

    @Property(str, notify=stateChanged)
    def message(self):
        return self._message

    @Property(str, notify=stateChanged)
    def messageLevel(self):
        return self._message_level

    @Property(str, notify=stateChanged)
    def baseline(self):
        return self._baseline

    @Property("QVariantList", notify=scopeChanged)
    def organisations(self):
        return self._organisations

    @Property(str, notify=coverageChanged)
    def coverageState(self):
        return self._coverage_state

    @Property("QVariantList", notify=connectionsChanged)
    def connections(self):
        return self._connections

    @Property(int, notify=connectionsChanged)
    def activeConnectionIndex(self):
        return next((index for index, item in enumerate(self._connections) if item["id"] == self._profile_id), -1)

    @Slot(result="QVariantMap")
    def settings(self):
        try:
            return database.public_profile(self._profile_id)
        except ValueError:
            return {}

    @Slot(result="QVariantMap")
    def values(self):
        from hr_toolkit.tools.database_statistics import attendance_month
        values = dict(self._values)
        values["custom_day_range"] = bool(values.get("day_start") or values.get("day_end"))
        try:
            first, following = attendance_month(values["month"])
        except ValueError:
            return values
        values["day_start"] = values.get("day_start") or first.isoformat()
        values["day_end"] = values.get("day_end") or (following - timedelta(days=1)).isoformat()
        return values

    @Slot(str, "QVariant")
    def setValue(self, key, value):
        if key in ("day_start", "day_end"):
            from hr_toolkit.tools.database_statistics import attendance_month
            try:
                first, following = attendance_month(self._values["month"])
            except ValueError:
                pass
            else:
                natural = first if key == "day_start" else following - timedelta(days=1)
                if value == natural.isoformat():
                    value = ""
        if value == self._values.get(key, ""):
            return
        self._values[key] = value
        if key == "month":
            self._reset_overrides()
        if self._profile_id and key in _FILTER_DEFAULTS:
            self._preferences.setValue(self._profile_id+"/"+key, value)
        if key in _COVERAGE_FILTERS or key == "children":
            self.valuesRestored.emit()
        if key in _COVERAGE_FILTERS:
            self._query_pending()

    @Slot()
    def resetAttendanceDates(self):
        self._values.pop("day_start", None)
        self._values.pop("day_end", None)
        self.valuesRestored.emit()
        self._query_pending()

    @Slot()
    def resetPeriod(self):
        if self._busy:
            return
        month = _default_month()
        if month != self._values["month"]:
            self.setValue("month", month)
        else:
            self.resetAttendanceDates()

    def _clear_scope(self):
        self._organisations = []
        self._query_pending()
        self.scopeChanged.emit()

    def _reset_overrides(self):
        self._values["opening_mode"] = "auto"
        for field in _DATE_OVERRIDES:
            self._values.pop(field, None)
        self._baseline = ""

    def _adopt_catalog(self, catalog):
        entries = catalog["entries"]
        identifier = catalog["active_id"]
        revision = next((item["revision"] for item in entries if item["id"] == identifier), "")
        changed = (identifier, revision) != (self._profile_id, self._profile_revision)
        entries_changed = entries != self._connections
        self._connections = entries
        if changed:
            self._profile_id, self._profile_revision = identifier, revision
            self._reset_overrides()
            self._values.update(_FILTER_DEFAULTS)
            if identifier:
                for key, default in _FILTER_DEFAULTS.items():
                    setting = identifier + "/" + key
                    if self._preferences.contains(setting):
                        self._values[key] = self._preferences.value(setting, default, type=type(default))
            self._clear_scope()
            self.valuesRestored.emit()
            self.activeConnectionChanged.emit()
        if entries_changed or changed:
            self.connectionsChanged.emit()

    def _use_scope(self, rows):
        self._organisations = rows
        departments = {r["dept"] for r in rows if r["company"] == self._values["company"]}
        if not departments:
            self._values.update(company="", dept="")
        elif self._values["dept"] not in departments:
            self._values["dept"] = ""
        self.scopeChanged.emit()

    def _set_coverage_state(self, state):
        if self._coverage_state != state:
            self._coverage_state = state
            self.coverageChanged.emit()

    def _query_pending(self):
        self._set_coverage_state("pending")
        self._feedback("", "info", log=False)

    @Slot()
    def chooseBaseline(self):
        dialog_args = (None, "选择同一环境、同一范围的核验表", "", "Excel (*.xlsx *.xlsm)")
        if self.parent() is not None:
            path, _ = self.parent().presentation.file_dialog(QFileDialog.getOpenFileName, *dialog_args)
        else:
            path, _ = QFileDialog.getOpenFileName(*dialog_args)
        if path:
            self._baseline = path
            self.stateChanged.emit()

    @Slot()
    def clearBaseline(self):
        self._baseline = ""
        self.stateChanged.emit()

    @Slot()
    def activate(self):
        if self._direct and not self._busy and self._load_catalog() and not self._profile_id:
            self._feedback("首次使用请打开「连接设置」，填写内网连接。", "info", log=False)

    def _load_catalog(self):
        try:
            self._adopt_catalog(database.profile_catalog())
        except ValueError as exc:
            self._clear_scope()
            self._feedback(str(exc), "error")
            return False
        return True

    @Slot()
    def query(self):
        from hr_toolkit.tools.database_statistics import attendance_options
        if self._busy or not self._load_catalog():
            return
        if not self._profile_id:
            self._feedback("首次使用请打开「连接设置」，填写内网连接。", "info", log=False)
            return
        try:
            opt = attendance_options(self._values)
        except ValueError as exc:
            self._feedback(str(exc), "error")
            return
        connection = self._profile_id, self._profile_revision

        def work():
            profile = database.load_profile()
            if not profile or (profile["id"], profile["revision"]) != connection:
                raise ValueError("当前连接已变更，请重新查询。")
            opt["staff"] = profile.get("staff", "")
            issue = ""
            with database.session(profile, query_timeout=12) as db:
                rows = database.organisations(db, opt["first"], opt["next"], profile,
                                              day_range=(opt["start"], opt["end"]))
                if not rows:
                    return rows, "当前无可选单位和部门，请核对统计月份和查询权限。", "warning"
                try:
                    rows = queries.attendance_coverage(db, profile, rows, opt)
                except ValueError as exc:
                    issue = f"考勤人数获取失败。\n{exc}"
            companies = {row["company"] for row in rows}
            departments = {(row["company"], row["dept"]) for row in rows}
            message = f"可选 {len(companies)} 个单位、{len(departments)} 个部门。"
            if rows[0].get("flat"):
                message += "\n范围来自所选期间的考勤，按平级部门选择。"
            count_fields = ("company_count", "department_count", "subtree_count")
            if not issue and any(row[key] is None for row in rows for key in count_fields):
                issue = "考勤人数未完整获取，请核对考勤来源或查询权限。"
            if issue:
                message += "\n" + issue
            return rows, message, "warning" if issue else "success"

        self._start_operation("query", "查询", work)

    @Slot(str, result=bool)
    def selectConnection(self, profile_id):
        if self._busy:
            return False
        if profile_id == self._profile_id:
            return True
        try:
            self._adopt_catalog(database.select_profile(profile_id))
        except ValueError as exc:
            self.connectionsChanged.emit()
            self._feedback(str(exc), "error")
            return False
        self._feedback("已切换连接。\n点击「查询」获取单位、部门和人数。", "success")
        return True

    @Slot("QVariantMap", str)
    def testConnection(self, settings, password):
        if self._busy:
            return
        settings = dict(settings)

        def work():
            previous = self._edit_record(settings)
            profile = database.make_profile(settings, password, previous)
            with database.session(profile, password=password or None, query_timeout=12):
                pass
            return None, "测试连接成功。", "success"

        self._start_operation("test", "测试连接", work)

    @Slot("QVariantMap", str)
    def saveConnection(self, settings, password):
        if self._busy:
            return
        settings = dict(settings)

        def work():
            previous = self._edit_record(settings)
            profile = database.make_profile(settings, password, previous)
            catalog = database.save_profile(profile, password=password, previous=previous)
            return catalog, "连接配置已保存。\n点击「查询」获取单位、部门和人数。", "success"

        self._start_operation("save", "保存连接配置", work)

    @staticmethod
    def _edit_record(settings):
        profile_id = str(settings.get("id") or "")
        if not profile_id:
            return {}
        previous = database.load_profile(profile_id)
        if not previous or previous["revision"] != settings.get("revision"):
            raise ValueError("连接配置已更改，请重新打开连接设置。")
        return previous

    def _start_operation(self, action, label, work):
        started = monotonic()
        self._busy = True
        if action == "query":
            self._set_coverage_state("loading")
        self._feedback(f"正在{label}…", "info")

        def run():
            try:
                result, message, level = work()
            except Exception as exc:
                result, level = None, "error"
                detail = str(exc) if isinstance(exc, ValueError) else f"发生 {type(exc).__name__}。"
                message = f"{label}失败。\n{detail}"
            try:
                self._finished.emit(result, f"{message}\n用时 {monotonic() - started:.1f} 秒", action, level)
            except RuntimeError:
                pass  # The application closed during the worker operation.

        try:
            threading.Thread(target=run, name=f"HRToolkit-database-{action}", daemon=True).start()
        except RuntimeError:
            self._on_finished(None, f"无法启动「{label}」，请重试。", action, "error")

    def _feedback(self, message, level, *, log=True):
        self._message = message
        self._message_level = level
        self.stateChanged.emit()
        if log:
            line = f"考勤直连 · {message}"
            runlog.log_line(line)
            self.logMessage.emit(line, level)

    @Slot(object, str, str, str)
    def _on_finished(self, result, message, action, level):
        self._busy = False
        if action == "save" and result:
            self._adopt_catalog(result)
            self.configSaved.emit(self._profile_id, self._profile_revision)
        elif action == "query":
            if result is not None:
                self._use_scope(result)
            self._set_coverage_state("unknown" if result is None else "ready")
        self._feedback(message, level)

    def invocation_values(self):
        if self._busy:
            raise ValueError("请等待当前连接操作完成。")
        if not self._profile_id:
            raise ValueError("请在「连接设置」保存连接配置，再点击「查询」。")
        if not self._organisations:
            raise ValueError("请先点击「查询」，获取可选单位和部门。")
        if not any(r["company"] == self._values["company"] and
                   (self._values.get("all_departments") or r["dept"] == self._values["dept"]) for r in self._organisations):
            raise ValueError("请选择本次统计的单位和部门。")
        return {"database_selection": dict(self._values, profile_id=self._profile_id,
                                           profile_revision=self._profile_revision),
                "database_baseline": self._baseline}

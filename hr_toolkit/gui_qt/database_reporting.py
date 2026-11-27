"""Desktop state for the attendance source selector and its background connection probe."""
from __future__ import annotations

import hmac
import json
import secrets
import threading
from datetime import date, timedelta
from time import monotonic

from hr_toolkit import attendance_db as database
from hr_toolkit import attendance_db_queries as queries
from hr_toolkit import runlog
from .compat import QFileDialog, QObject, Property, QSettings, QTimer, Signal, Slot


_FILTER_DEFAULTS = {
    "company": "", "dept": "", "all_departments": False, "children": False,
    "grain": "auto", "units": "legacy", "rest_unit": "days", "hours": 7,
    "valid_months": 3, "remark_unit": "day", "out": False, "trip": False, "confirm": "all", "wage": "all",
}
_DATE_OVERRIDES = ("day_start", "day_end", "week_start", "week_end", "month_start", "month_end", "as_of")
_COVERAGE_FILTERS = {"month", "day_start", "day_end", "grain", "confirm", "wage"}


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
    _probe_progress = Signal(str)
    _finished = Signal(object, str, str, str)
    _coverage_finished = Signal(object, object, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._preferences = QSettings("HRToolkit", "AttendanceReports")
        self._direct = self._preferences.value("source", "files") == "database"
        last_month = date.today().replace(day=1) - timedelta(days=1)
        self._values = dict(_FILTER_DEFAULTS, month=last_month.strftime("%Y-%m"), opening_mode="auto")
        self._connections = []
        self._organisations = []
        self._scope_loaded = False
        self._baseline = ""
        self._busy = False
        self._profile_id = ""
        self._profile_revision = ""
        self._message = ""
        self._message_level = "info"
        self._coverage_state = "idle"
        self._coverage_message = ""
        self._coverage_cancel = None
        self._coverage_timer = QTimer(self)
        self._coverage_timer.setSingleShot(True)
        self._coverage_timer.setInterval(350)
        self._coverage_timer.timeout.connect(self._load_coverage)
        self._test_key = secrets.token_bytes(32)
        self._tested_scope = None
        self._probe_progress.connect(self._on_probe_progress)
        self._finished.connect(self._on_finished)
        self._coverage_finished.connect(self._on_coverage_finished)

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
        else:
            self._schedule_coverage()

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

    @Property(str, notify=coverageChanged)
    def coverageMessage(self):
        return self._coverage_message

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
            self.stateChanged.emit()
        if self._profile_id and key in _FILTER_DEFAULTS:
            self._preferences.setValue(self._profile_id+"/"+key, value)
        if key in _COVERAGE_FILTERS or key == "children":
            self.valuesRestored.emit()
        if key in _COVERAGE_FILTERS:
            self._schedule_coverage()

    @Slot()
    def resetAttendanceDates(self):
        self._values.pop("day_start", None)
        self._values.pop("day_end", None)
        self.valuesRestored.emit()
        self._schedule_coverage()

    def _clear_scope(self):
        self._organisations = []
        self._scope_loaded = False
        self._schedule_coverage()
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
        self._scope_loaded = True
        departments = {r["dept"] for r in rows if r["company"] == self._values["company"]}
        if not departments:
            self._values.update(company="", dept="")
        elif self._values["dept"] not in departments:
            self._values["dept"] = ""
        self.scopeChanged.emit()

    def _schedule_coverage(self):
        self._coverage_timer.stop()
        if self._coverage_cancel is not None:
            self._coverage_cancel.set()
            self._coverage_cancel = None
        self._coverage_message = ""
        self._coverage_state = "idle"
        if self._direct and self._profile_id and self._scope_loaded:
            self._coverage_state = "loading"
            self._coverage_timer.start()
        self.coverageChanged.emit()

    def _load_coverage(self):
        from hr_toolkit.tools.database_statistics import attendance_options
        try:
            opt = attendance_options(self._values)
        except ValueError as exc:
            self._coverage_state = "unknown"
            self._coverage_message = str(exc)
            self.coverageChanged.emit()
            return
        identifier, revision = self._profile_id, self._profile_revision
        initial_scope = self._organisations
        cancel = threading.Event()
        self._coverage_cancel = cancel

        def work():
            rows, message = None, ""
            try:
                profile = database.load_profile(identifier)
                if not profile or profile["revision"] != revision:
                    raise ValueError("当前连接已变更，请刷新部门。")
                opt["staff"] = profile.get("staff", "")
                with database.session(profile, cancel.is_set, query_timeout=12) as db:
                    scope = initial_scope
                    if not scope or scope[0].get("flat"):
                        scope = database.organisations(db, opt["first"], opt["next"], profile,
                                                       day_range=(opt["start"], opt["end"]))
                    rows = queries.attendance_coverage(db, profile, scope, opt)
                if any(row[key] is None for row in rows for key in ("company_count", "department_count", "subtree_count")):
                    message = "考勤人数未完整获取，请核对考勤来源或查询权限。"
            except InterruptedError:
                return
            except Exception as exc:
                detail = "\n" + str(exc) if isinstance(exc, ValueError) else ""
                message = "考勤人数获取失败。" + detail
            if not cancel.is_set():
                try:
                    self._coverage_finished.emit(cancel, rows, message)
                except RuntimeError:
                    pass

        try:
            threading.Thread(target=work, name="HRToolkit-attendance-coverage", daemon=True).start()
        except RuntimeError:
            self._on_coverage_finished(cancel, None, "考勤人数获取失败。")

    @Slot(object, object, str)
    def _on_coverage_finished(self, cancel, rows, message):
        if cancel is not self._coverage_cancel:
            return
        self._coverage_cancel = None
        self._coverage_state = "unknown" if rows is None else "ready"
        self._coverage_message = message
        if rows is not None:
            self._use_scope(rows)
        self.coverageChanged.emit()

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
        if self._direct:
            self._refresh(automatic=True)
            if self._scope_loaded and self._coverage_state == "idle":
                self._schedule_coverage()

    @Slot()
    def refresh(self):
        self._refresh()

    def _refresh(self, *, automatic=False):
        if self._busy:
            return
        try:
            self._adopt_catalog(database.profile_catalog())
        except ValueError as exc:
            self._clear_scope()
            self._feedback(str(exc), "error")
            return
        if not automatic or not self._scope_loaded:
            self._probe(None, "", automatic=automatic)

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
        self._probe(None, "", automatic=True)
        return True

    @Slot("QVariantMap", str)
    def testConnection(self, settings, password):
        if self._busy:
            return
        self._tested_scope = None
        self._probe(dict(settings), password)

    @Slot()
    def discardConnectionTest(self):
        self._tested_scope = None

    @Slot("QVariantMap", str)
    def saveConnection(self, settings, password):
        if self._busy:
            return
        settings = dict(settings)
        month = self._values["month"]
        tested_scope = self._tested_scope

        def work():
            previous = self._edit_record(settings)
            profile = database.make_profile(settings, password, previous)
            rows = []
            if tested_scope and tested_scope[0] == self._test_signature(profile, password, previous, month):
                rows = tested_scope[1]
            catalog = database.save_profile(profile, password=password, previous=previous)
            next_step = "请选择统计单位和部门。" if rows else "点击「刷新部门」获取单位和部门。"
            return (catalog, rows), f"连接配置已保存。\n{next_step}", "success"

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

    def _test_signature(self, profile, password, previous, month):
        # Cache the scope for the exact tested draft, without retaining the password.
        fields = {key: value for key, value in profile.items()
                  if key not in {"id", "revision", "name", "protected_password", "keychain_id"}}
        payload = json.dumps((fields, password, previous.get("id"), previous.get("revision"), month),
                             ensure_ascii=False, sort_keys=True)
        return hmac.digest(self._test_key, payload.encode("utf-8"), "sha256")

    def _probe(self, settings, password, *, automatic=False):
        from hr_toolkit.tools.database_statistics import attendance_month, attendance_options
        if self._busy:
            return
        testing = settings is not None
        month = self._values["month"]
        try:
            first, following = attendance_month(month)
        except ValueError:
            if not testing:
                self._feedback("统计月份请填写 YYYY-MM，再试一次。", "error", log=not automatic)
                return
            first = following = None
        day_range = None
        if not testing:
            try:
                opt = attendance_options(self._values)
            except ValueError:
                pass  # A refresh can still load the directory while a filter is being corrected.
            else:
                day_range = opt["start"], opt["end"]
        try:
            previous = self._edit_record(settings) if testing else database.load_profile()
        except ValueError as exc:
            self._feedback(str(exc), "error")
            return
        if not testing and not previous:
            self._feedback("首次使用请打开「连接设置」，填写内网连接。", "info", log=not automatic)
            return
        if not testing and (previous["id"], previous["revision"]) != (self._profile_id, self._profile_revision):
            self._clear_scope()
            self._feedback("当前连接已变更，请刷新部门。", "warning")
            return

        def work():
            profile = database.make_profile(settings, password, previous) if testing else previous
            rows, issue = [], ""
            with database.session(profile, password=password or None, query_timeout=12) as db:
                if first is None:
                    issue = "统计月份无效，请填写 YYYY-MM 后刷新部门。"
                else:
                    self._probe_progress.emit("已连接 SQL Server，正在获取单位和部门…")
                    try:
                        rows = database.organisations(db, first, following, profile, day_range=day_range)
                    except ValueError as exc:
                        issue = f"单位和部门查询失败。\n{exc}"
            message = "测试连接成功。" if testing else "数据库连接成功。"
            if issue:
                message += "\n" + issue
            elif not rows:
                message += "\n当前无可选单位和部门，请核对统计月份和查询权限。"
            else:
                companies = {row["company"] for row in rows}
                departments = {(row["company"], row["dept"]) for row in rows}
                message += f"\n可选 {len(companies)} 个单位、{len(departments)} 个部门。"
                if rows[0].get("flat"):
                    message += "\n范围来自所选期间的考勤，按平级部门选择。"
            if testing:
                result = (self._test_signature(profile, password, previous, month), rows) if rows else None
            else:
                result = rows
            return result, message, "success" if rows else "warning"

        if testing:
            self._start_operation("test", "测试连接", work)
        else:
            self._start_operation("refresh", "刷新单位和部门", work)

    def _start_operation(self, action, label, work):
        started = monotonic()
        self._busy = True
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
            self._busy = False
            self._feedback(f"无法启动「{label}」，请重试。", "error")

    def _feedback(self, message, level, *, log=True):
        self._message = message
        self._message_level = level
        self.stateChanged.emit()
        if log:
            line = f"考勤直连 · {message}"
            runlog.log_line(line)
            self.logMessage.emit(line, level)

    @Slot(str)
    def _on_probe_progress(self, message):
        self._feedback(message, "info")

    @Slot(object, str, str, str)
    def _on_finished(self, result, message, action, level):
        self._busy = False
        if action == "test":
            self._tested_scope = result
        elif action == "save" and result:
            catalog, rows = result
            self._adopt_catalog(catalog)
            if rows:
                self._use_scope(rows)
            self._tested_scope = None
            self.configSaved.emit(self._profile_id, self._profile_revision)
        elif action == "refresh":
            if result is None:
                self._clear_scope()
            else:
                self._use_scope(result)
        if action != "test":
            self._schedule_coverage()
        self._feedback(message, level)

    def invocation_values(self):
        if self._busy:
            raise ValueError("请等待当前连接操作完成。")
        if not self._profile_id:
            raise ValueError("请在「连接设置」保存连接配置，再选择单位和部门。")
        if not self._organisations:
            raise ValueError("请先点击「刷新部门」，获取可选单位和部门。")
        if not any(r["company"] == self._values["company"] and
                   (self._values.get("all_departments") or r["dept"] == self._values["dept"]) for r in self._organisations):
            raise ValueError("请选择本次统计的单位和部门。")
        return {"database_selection": dict(self._values, profile_id=self._profile_id,
                                           profile_revision=self._profile_revision),
                "database_baseline": self._baseline}

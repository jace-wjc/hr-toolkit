"""Desktop state for the attendance source selector and its background connection probe."""
from __future__ import annotations

import threading
from datetime import date, timedelta

from hr_toolkit import attendance_db as database
from .compat import QFileDialog, QObject, Property, QSettings, Signal, Slot


class DatabaseReporting(QObject):
    sourceChanged = Signal()
    stateChanged = Signal()
    scopeChanged = Signal()
    configSaved = Signal()
    valuesRestored = Signal()
    _probed = Signal(object, str, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._preferences = QSettings("HRToolkit", "AttendanceReports")
        self._direct = self._preferences.value("source", "files") == "database"
        last_month = date.today().replace(day=1) - timedelta(days=1)
        self._values = {"month": last_month.strftime("%Y-%m"), "grain": "auto", "units": "legacy",
                        "rest_unit": "days", "confirm": "all", "wage": "all", "hours": 7,
                        "valid_months": 3, "remark_unit": "day", "company": "", "dept": ""}
        self._organisations = []
        self._baseline = ""
        self._busy = False
        self._profile_id = ""
        self._message = ""
        self._flat_month = ""
        self._probed.connect(self._on_probe)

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
    def baseline(self):
        return self._baseline

    @Property("QVariantList", notify=scopeChanged)
    def organisations(self):
        return self._organisations

    @Slot(result="QVariantMap")
    def settings(self):
        try:
            return database.public_profile()
        except ValueError:
            return {}

    @Slot(result="QVariantMap")
    def values(self):
        return dict(self._values)

    @Slot(str, "QVariant")
    def setValue(self, key, value):
        new_month = key == "month" and value != self._values["month"]
        self._values[key] = value
        if new_month:
            self._values["opening_mode"] = "auto"
            for field in ("day_start","day_end","week_start","week_end","month_start","month_end","as_of"):
                self._values.pop(field,None)
            self._baseline = ""
            self.stateChanged.emit()
            self.valuesRestored.emit()
        if self._profile_id and key in self._saved_keys():
            self._preferences.setValue(self._profile_id+"/"+key, value)
        if key == "month" and self._flat_month and self._flat_month != value:
            self._clear_scope()
            self.refresh()

    def _clear_scope(self):
        self._organisations = []
        self._values.update(company="", dept="")
        self._flat_month = ""
        self._profile_id = ""
        self.scopeChanged.emit()

    @staticmethod
    def _saved_keys():
        return ("company","dept","all_departments","children","grain","units","rest_unit","hours",
                "valid_months","remark_unit","out","trip","confirm","wage")

    @Slot()
    def chooseBaseline(self):
        path, _ = QFileDialog.getOpenFileName(None, "选择同一环境、同一范围的核验表", "", "Excel (*.xlsx *.xlsm)")
        if path:
            self._baseline = path
            self.stateChanged.emit()

    @Slot()
    def clearBaseline(self):
        self._baseline = ""
        self.stateChanged.emit()

    @Slot()
    def activate(self):
        if self._direct and not self._profile_id and not self._busy:
            self.refresh()

    @Slot()
    def refresh(self):
        self._probe(None, "")

    @Slot("QVariantMap", str)
    def saveAndTest(self, settings, password):
        self._probe(dict(settings), password)

    def _probe(self, settings, password):
        if self._busy:
            return
        try:
            month = self._values["month"]
            first = date.fromisoformat(month + "-01")
            following = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
            try:
                previous = database.load_profile()
            except ValueError:
                if settings is None:
                    raise
                previous = {}
            if settings is None and not previous:
                raise ValueError("首次使用请打开「连接设置」，填写内网连接。")
        except (TypeError, ValueError, OverflowError) as exc:
            self._message = "统计月份请填写 YYYY-MM。" if isinstance(exc, OverflowError) or "isoformat" in str(exc) else str(exc)
            self.stateChanged.emit()
            return
        self._busy = True
        self._message = "正在连接并获取单位和部门…"
        self.stateChanged.emit()

        def work():
            try:
                profile = previous if settings is None else database.make_profile(settings, password, previous)
                with database.session(profile) as db:
                    env = database.environment(db)
                    rows = database.organisations(db, first, following, profile)
                if settings is not None:
                    database.save_profile(profile)
                message = f"已连接 {env['dbname']} · {len(rows)} 个组织"
                if not rows:
                    message += "。当月没有可选部门，请核对月份和组织查询权限。"
                elif rows[0].get("flat"):
                    message += "。范围来自当月考勤，仅支持指定部门。"
                result = (profile["id"], month, rows)
            except Exception as exc:
                result = None
                message = str(exc) if isinstance(exc, ValueError) else "无法完成连接测试，请核对驱动、账号及本机配置。"
            try:
                self._probed.emit(result, message, settings is not None)
            except RuntimeError:
                pass  # The user closed the application while ODBC was connecting.

        threading.Thread(target=work, name="HRToolkit-database-probe", daemon=True).start()

    @Slot(object, str, bool)
    def _on_probe(self, result, message, saving):
        self._busy = False
        self._message = message
        if result:
            profile_id, month, rows = result
            if profile_id != self._profile_id:
                defaults = {"company":"","dept":"","all_departments":False,"children":False,"grain":"auto","units":"legacy",
                            "rest_unit":"days","hours":7,"valid_months":3,"remark_unit":"day","out":False,"trip":False,
                            "confirm":"all","wage":"all","opening_mode":"auto"}
                self._values.update(defaults)
                for key in self._saved_keys():
                    setting = profile_id+"/"+key
                    if self._preferences.contains(setting):
                        self._values[key] = self._preferences.value(setting, defaults[key], type=type(defaults[key]))
                self._baseline = ""
                self.valuesRestored.emit()
            self._profile_id = profile_id
            self._organisations = rows
            self._flat_month = month if not rows or rows[0].get("flat") else ""
            if not any(r["company"] == self._values["company"] and
                       (self._values.get("all_departments") or r["dept"] == self._values["dept"]) for r in rows):
                self._values.update(company="", dept="")
            self.scopeChanged.emit()
            if saving:
                self.configSaved.emit()
        elif not saving:
            self._clear_scope()
        self.stateChanged.emit()

    def invocation_values(self):
        if self._busy:
            raise ValueError("请等待连接测试和部门刷新完成。")
        if not self._profile_id:
            raise ValueError("请先在「连接设置」测试并保存连接，再选择单位和部门。")
        if not any(r["company"] == self._values["company"] and
                   (self._values.get("all_departments") or r["dept"] == self._values["dept"]) for r in self._organisations):
            raise ValueError("请选择本次统计的单位和部门。")
        return {"database_selection": dict(self._values, profile_id=self._profile_id),
                "database_baseline": self._baseline}

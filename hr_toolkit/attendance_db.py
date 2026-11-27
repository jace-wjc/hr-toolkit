"""Local SQL Server connection profile and scoped, read-only report sessions."""
from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from xml.etree import ElementTree

from hr_toolkit.common.paths import user_app_data_dir


VIEWS = ("day_results", "month_results", "directory", "staff", "submissions", "roster", "exceptions", "opening", "rules")
DRIVERS = ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server")
_IDENTIFIER = re.compile(r"^[^\W\d]\w{0,127}$", re.UNICODE)


def profile_path():
    return user_app_data_dir("config") / "HRToolkit" / "attendance-db.json"


def load_profile():
    try:
        record = json.loads(profile_path().read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError
        return record
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise ValueError("无法打开直连配置，请重新保存连接设置。") from exc


def public_profile():
    return {k: v for k, v in load_profile().items() if k != "protected_password"}


def view_name(value):
    parts = value.strip().split(".")
    if len(parts) != 2 or not all(_IDENTIFIER.fullmatch(part) for part in parts):
        raise ValueError("报表对象请填写两段名称，例如 dbo.ReportSubmissions。")
    return ".".join("[" + part + "]" for part in parts)


def make_profile(values, password, old):
    profile = {key: str(values.get(key) or "").strip() for key in ("server", "database", "user", *VIEWS)}
    if not profile["server"] or not profile["database"]:
        raise ValueError("请填写 SQL Server 实例和数据库名称。")
    if any("\0" in v for v in profile.values()) or "\0" in password:
        raise ValueError("连接信息含无效字符。")
    profile["windows_auth"] = bool(values.get("windows_auth", True))
    profile["trust_certificate"] = bool(values.get("trust_certificate", False))
    if profile["windows_auth"]:
        profile["user"] = ""
    for key in VIEWS:
        if profile[key]:
            view_name(profile[key])
    if not profile["windows_auth"]:
        if not profile["user"]:
            raise ValueError("请填写 SQL Server 用户名。")
        if password:
            if os.name != "nt":
                raise ValueError("请在内网 Windows 电脑保存数据库密码。")
            import win32crypt
            protected = win32crypt.CryptProtectData(password.encode("utf-8"), None, None, None, None, 1)
            profile["protected_password"] = base64.b64encode(protected).decode("ascii")
        elif (all(profile[k] == old.get(k) for k in ("server", "database", "user"))
              and old.get("protected_password")):
            profile["protected_password"] = old["protected_password"]
        else:
            raise ValueError("请填写此连接的数据库密码。")
    profile["id"] = uuid.uuid4().hex
    return profile


def save_profile(profile):
    target = profile_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".attendance-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(profile, stream, ensure_ascii=False)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _odbc_value(value):
    return "{" + str(value).replace("}", "}}") + "}"


def _error(exc, stage):
    # Driver messages can contain the server, username or SQL literals.
    state = str(exc.args[0]) if exc.args and re.fullmatch(r"[A-Z0-9]{5}", str(exc.args[0])) else ""
    reason = {"28000": "请核对认证方式和账号。", "08001": "请核对内网、实例、端口和证书。",
              "HYT00": "连接或查询超时。", "HYT01": "连接超时。", "42S02": "对象不存在或不可见。",
              "42S22": "字段与当前报表契约不一致。", "42000": "请核对对象字段及 SELECT 授权。",
              "IM002": "未找到相应位数的 ODBC 驱动。"}
    native_errors = {"102":"查询语法不兼容。","156":"查询关键词不兼容。","207":"来源字段不匹配。",
                     "208":"来源对象不可见。","229":"当前账号缺少查询授权。","446":"字段排序规则冲突。",
                     "468":"关联字段的排序规则不一致。","8115":"数值超出字段范围。"}
    native = next((n for n in re.findall(r"\((\d+)\)",str(exc.args[1:])) if n in native_errors), "")
    code = (state or "ODBC") + ("/"+native if native else "")
    return ValueError(f"{stage}失败（{code}）。{native_errors.get(native) or reason.get(state, '请核对内网连接、字段和报表账号权限。')}")


class ReportSession:
    def __init__(self, connection, driver, cancelled):
        self.connection, self.driver, self.cancelled = connection, driver, cancelled

    def rows(self, sql, params=()):
        if self.cancelled and self.cancelled():
            raise InterruptedError("本次处理已停止。")
        cursor = self.connection.cursor()
        done = threading.Event()

        def cancel_query():
            while not done.wait(0.3):
                if self.cancelled():
                    try:
                        cursor.cancel()
                    except self.driver.Error:
                        pass
                    return

        watcher = None
        if self.cancelled:
            watcher = threading.Thread(target=cancel_query, daemon=True)
            watcher.start()
        try:
            cursor.execute(sql, *params)
            if cursor.description is None:
                return []
            names = [col[0] for col in cursor.description]
            rows = []
            while True:
                if self.cancelled and self.cancelled():
                    raise InterruptedError("本次处理已停止。")
                batch = cursor.fetchmany(512)
                if not batch:
                    return rows
                rows.extend(dict(zip(names, row)) for row in batch)
        except self.driver.Error as exc:
            if self.cancelled and self.cancelled():
                raise InterruptedError("本次处理已停止。") from None
            # A source-specific definition, data or timeout error can be reported separately.
            if str(exc.args[0]) in ("42S02", "42S22", "42000", "22003", "22007", "22018", "HYT00"):
                raise SourceUnavailable(str(_error(exc, "报表查询"))) from None
            raise _error(exc, "报表查询") from None
        finally:
            done.set()
            if watcher:
                watcher.join()
            cursor.close()


class SourceUnavailable(ValueError):
    pass


@contextmanager
def session(profile, cancelled=None):
    try:
        import pyodbc
    except ImportError:
        raise ValueError("此版本缺少 pyodbc。请使用包含直连功能的工具或安装本项目 Windows 依赖。") from None
    driver = next((d for d in DRIVERS if d in pyodbc.drivers()), None)
    if not driver:
        raise ValueError("请在内网电脑安装与工具位数一致的 Microsoft ODBC Driver 17 或 18 for SQL Server。")
    parts = ["DRIVER=" + _odbc_value(driver), "SERVER=" + _odbc_value(profile["server"]),
             "DATABASE=" + _odbc_value(profile["database"]), "Encrypt=yes", "APP=HRToolkit",
             "TrustServerCertificate=" + ("yes" if profile["trust_certificate"] else "no")]
    if profile["windows_auth"]:
        parts.append("Trusted_Connection=yes")
    else:
        import win32crypt
        try:
            password = win32crypt.CryptUnprotectData(base64.b64decode(profile["protected_password"]), None, None, None, 1)[1].decode("utf-8")
        except Exception:
            raise ValueError("请在当前 Windows 账号下重新保存连接密码。") from None
        parts.extend(("UID=" + _odbc_value(profile["user"]), "PWD=" + _odbc_value(password)))
    try:
        connection = pyodbc.connect(";".join(parts), timeout=8, readonly=True, autocommit=False)
        connection.timeout = 90
    except pyodbc.Error as exc:
        raise _error(exc, "连接") from None
    try:
        yield ReportSession(connection, pyodbc, cancelled)
    finally:
        connection.close()


def environment(db):
    return db.rows("SELECT DB_NAME() AS dbname, compatibility_level AS compat, "
                   "snapshot_isolation_state AS snapshot, SYSDATETIME() AS observed "
                   "FROM sys.databases WHERE database_id=DB_ID()")[0]


def organisations(db, first, following, profile):
    directory = view_name(profile.get("directory") or "dbo.Hxr_tDepart")
    try:
        master = db.rows(f"""
        SELECT d.CompanyId AS company, d.DepartId AS dept, d.ParentId AS parent,
               COALESCE(NULLIF(c.DepartName COLLATE DATABASE_DEFAULT,''),d.CompanyId COLLATE DATABASE_DEFAULT) AS company_name,
               COALESCE(NULLIF(d.DepartFullName COLLATE DATABASE_DEFAULT,''),d.DepartName COLLATE DATABASE_DEFAULT,
                        d.DepartId COLLATE DATABASE_DEFAULT) AS dept_name
        FROM {directory} d LEFT JOIN {directory} c ON c.DepartId COLLATE DATABASE_DEFAULT=d.CompanyId COLLATE DATABASE_DEFAULT
        WHERE NULLIF(d.CompanyId,'') IS NOT NULL AND NULLIF(d.DepartId,'') IS NOT NULL
        ORDER BY company_name, dept_name, d.DepartId
        """)
    except SourceUnavailable:
        if profile.get("directory"):
            raise
        master = []
    if master or profile.get("directory"):
        return master
    # A reporting account may have attendance access without the organisation directory.
    observed = {}
    for table, period, args in (
        (view_name(profile.get("day_results") or "dbo.KQ_DayRecord"), "KQWayDate>=? AND KQWayDate<?", (first, following)),
        (view_name(profile.get("month_results") or "dbo.KQ_MonthRecord"), "thisYear=? AND thisMonth=?", (first.year, first.month)),
    ):
        try:
            rows = db.rows(f"""SELECT CompanyId AS company, DepartId AS dept, NULL AS parent,
                MAX(CompanyName) AS company_name, MAX(DepartName) AS dept_name
                FROM {table} WHERE {period} AND CompanyId IS NOT NULL AND DepartId IS NOT NULL
                GROUP BY CompanyId,DepartId""", args)
        except SourceUnavailable:
            continue
        for row in rows:
            row["flat"] = True
            observed.setdefault((row["company"], row["dept"]), row)
    return sorted(observed.values(), key=lambda r: (r["company_name"] or "", r["dept_name"] or ""))


def department_scope(rows, company, dept, descendants, all_departments=False):
    known = {r["dept"]: r for r in rows if r["company"] == company}
    if not known or (not all_departments and dept not in known):
        raise ValueError("该部门当前不可见，请刷新单位和部门。")
    selected = set(known) if all_departments else {dept}
    if descendants and not all_departments:
        if known[dept].get("flat"):
            raise ValueError("当前仅有当月考勤中的部门，没有组织层级。请取消“包含下级部门”。")
        children = {}
        for row in known.values():
            children.setdefault(row["parent"], []).append(row["dept"])
        pending = [dept]
        while pending:
            additions = set(children.get(pending.pop(), ())) - selected
            selected.update(additions)
            pending.extend(additions)
    xml = ElementTree.Element("scope")
    for value in sorted(selected):
        ElementTree.SubElement(xml, "id").text = value
    return ElementTree.tostring(xml, encoding="unicode")


# One bound XML parameter avoids SQL Server's 2100-parameter limit for department trees.
SCOPE = """scope AS (
    SELECT n.id.value('(text())[1]', 'nvarchar(255)') COLLATE DATABASE_DEFAULT AS dept
    FROM (SELECT CAST(CAST(? AS nvarchar(max)) AS xml) AS tree) q
    CROSS APPLY q.tree.nodes('/scope/id') n(id)
)"""


def scoped(alias, department="DepartId"):
    return (f"{alias}.CompanyId COLLATE DATABASE_DEFAULT = ? AND {alias}.{department} COLLATE DATABASE_DEFAULT "
            "IN (SELECT dept FROM scope)")

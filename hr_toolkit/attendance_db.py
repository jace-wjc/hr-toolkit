"""Local SQL Server connection profile and scoped, read-only report sessions."""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from xml.etree import ElementTree

from hr_toolkit.common.paths import user_app_data_dir


VIEWS = ("day_results", "month_results", "directory", "staff", "submissions", "roster", "exceptions", "opening", "rules")
DRIVERS = ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server")
_IDENTIFIER = re.compile(r"^[^\W\d]\w{0,127}$", re.UNICODE)
_KEYCHAIN_SERVICE = b"HRToolkit.Attendance.SQLServer"
_PROFILE_WRITE_LOCK = threading.Lock()


def profile_path():
    return user_app_data_dir("config") / "HRToolkit" / "attendance-db.json"


def _load_store():
    try:
        record = json.loads(profile_path().read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError
        if "profiles" not in record:
            if not record:
                return {"active_id": "", "profiles": {}}
            # The first released format stored a single connection at the root.
            profile_id = record["id"]
            if not isinstance(profile_id, str) or not profile_id:
                raise ValueError
            record = dict(record, name=str(record.get("name") or record.get("database") or "SQL Server"),
                          revision=profile_id)
            return {"active_id": profile_id, "profiles": {profile_id: record}}
        profiles, active = record["profiles"], record["active_id"]
        if (not isinstance(profiles, dict) or not isinstance(active, str)
                or bool(active) != bool(profiles) or (active and active not in profiles)
                or any(not isinstance(profile, dict) or profile.get("id") != key
                       or not all(isinstance(profile.get(field), str) and profile[field] for field in ("name", "revision"))
                       for key, profile in profiles.items())):
            raise ValueError
        return record
    except FileNotFoundError:
        return {"active_id": "", "profiles": {}}
    except (KeyError, ValueError, OSError):
        raise ValueError("无法读取已保存的连接，请检查本机连接配置。") from None


def load_profile(profile_id=None):
    store = _load_store()
    return store["profiles"].get(store["active_id"] if profile_id is None else profile_id, {})


def public_profile(profile_id=None):
    return {k: v for k, v in load_profile(profile_id).items() if k not in {"protected_password", "keychain_id"}}


def _catalog(store):
    return {
        "active_id": store["active_id"],
        "entries": [{key: profile[key] for key in ("id", "name", "revision")}
                    for profile in store["profiles"].values()],
    }


def profile_catalog():
    return _catalog(_load_store())


def _keychain_address(identifier):
    if not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{32}", identifier):
        raise ValueError("钥匙串引用无效，请重新填写数据库密码。")
    account = identifier.encode("ascii")
    return (None, len(_KEYCHAIN_SERVICE), _KEYCHAIN_SERVICE, len(account), account)


def _mac_password(identifier, *, password=None, remove=False):
    """Use the login keychain without passing credentials through a command line."""
    from ctypes import CDLL, POINTER, byref, c_char_p, c_int32, c_uint32, c_void_p, string_at

    address = _keychain_address(identifier)
    try:
        security = CDLL("/System/Library/Frameworks/Security.framework/Security")
        address_types = [c_void_p, c_uint32, c_char_p, c_uint32, c_char_p]
        if password is not None:
            add = security.SecKeychainAddGenericPassword
            add.argtypes = address_types + [c_uint32, c_char_p, POINTER(c_void_p)]
            add.restype = c_int32
            secret = password.encode("utf-8")
            status = add(*address, len(secret), secret, None)
            if status:
                raise ValueError(f"无法将数据库密码保存到 macOS 钥匙串（{status}）。请检查钥匙串是否已解锁。")
            return

        find = security.SecKeychainFindGenericPassword
        find.argtypes = address_types + [POINTER(c_uint32), POINTER(c_void_p), POINTER(c_void_p)]
        find.restype = c_int32
        if remove:
            item = c_void_p()
            if find(*address, None, None, byref(item)) == 0:
                release = CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation").CFRelease
                release.argtypes = [c_void_p]
                release.restype = None
                try:
                    delete = security.SecKeychainItemDelete
                    delete.argtypes = [c_void_p]
                    delete.restype = c_int32
                    delete(item)
                finally:
                    release(item)
            return

        free = security.SecKeychainItemFreeContent
        free.argtypes = [c_void_p, c_void_p]
        free.restype = c_int32
        length, secret = c_uint32(), c_void_p()
        status = find(*address, byref(length), byref(secret), None)
        if status:
            raise ValueError(f"无法从 macOS 钥匙串取得数据库密码（{status}）。请重新填写连接密码。")
        try:
            return string_at(secret, length.value).decode("utf-8")
        finally:
            free(None, secret)
    except (OSError, AttributeError, UnicodeError):
        raise ValueError("macOS 钥匙串暂不可用，请检查登录钥匙串后重试。") from None


def _remove_mac_password(identifier):
    try:
        _mac_password(identifier, remove=True)
    except ValueError:
        pass


def view_name(value):
    parts = value.strip().split(".")
    if len(parts) != 2 or not all(_IDENTIFIER.fullmatch(part) for part in parts):
        raise ValueError("报表对象请填写两段名称，例如 dbo.ReportSubmissions。")
    return ".".join("[" + part + "]" for part in parts)


def make_profile(values, password, old):
    profile = {key: str(values.get(key) or "").strip() for key in ("name", "server", "database", "user", *VIEWS)}
    if not profile["server"] or not profile["database"]:
        raise ValueError("请填写 SQL Server 实例和数据库名称。")
    if any("\0" in v for v in profile.values()) or "\0" in password:
        raise ValueError("连接信息含无效字符。")
    profile["windows_auth"] = bool(values.get("windows_auth", True))
    profile["trust_certificate"] = bool(values.get("trust_certificate", False))
    profile["id"] = old.get("id") or uuid.uuid4().hex
    profile["revision"] = uuid.uuid4().hex
    if profile["windows_auth"]:
        if sys.platform != "win32":
            raise ValueError("请在此电脑选择「SQL Server 账号」并填写用户名和密码。")
        profile["user"] = ""
    for key in VIEWS:
        if profile[key]:
            view_name(profile[key])
    if not profile["windows_auth"]:
        if not profile["user"]:
            raise ValueError("请填写 SQL Server 用户名。")
        if sys.platform == "win32":
            password_field = "protected_password"
        elif sys.platform == "darwin":
            password_field = "keychain_id"
        else:
            raise ValueError("此连接需要 Windows 用户凭据或 macOS 钥匙串以保护数据库密码。")
        if not password:
            if not all(profile[k] == old.get(k) for k in ("server", "database", "user")) or not old.get(password_field):
                raise ValueError("请填写此连接的数据库密码。")
            profile[password_field] = old[password_field]
    return profile


@contextmanager
def _locked_store():
    if not _PROFILE_WRITE_LOCK.acquire(blocking=False):
        raise ValueError("连接配置正在更新，请稍后重试。")
    try:
        path = profile_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.with_suffix(".lock").open("a+b")
        except OSError:
            raise ValueError("无法写入本机连接配置，请检查配置目录的写入权限。") from None
        with handle:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    if not handle.seek(0, os.SEEK_END):
                        handle.write(b"0")
                        handle.flush()
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ValueError("连接配置正在更新，请稍后重试。") from None
            yield _load_store()
    finally:
        _PROFILE_WRITE_LOCK.release()


def _write_store(store):
    target = profile_path()
    temp_path = None
    try:
        fd, temp_path = tempfile.mkstemp(dir=str(target.parent), prefix=".attendance-")
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(store, stream, ensure_ascii=False)
        os.replace(temp_path, target)
    except OSError:
        raise ValueError("无法写入本机连接配置，请检查配置目录的写入权限。") from None
    finally:
        if temp_path:
            try:
                Path(temp_path).unlink(missing_ok=True)
            except OSError:
                pass


def select_profile(profile_id):
    with _locked_store() as store:
        if profile_id not in store["profiles"]:
            raise ValueError("此连接已不可用，请重新选择。")
        if store["active_id"] != profile_id:
            store["active_id"] = profile_id
            _write_store(store)
        return _catalog(store)


def save_profile(profile, *, password="", previous=None):
    name = profile["name"]
    if not name or any(char in name for char in "\r\n"):
        raise ValueError("请输入单行连接名。")
    profile = dict(profile)
    profile_id = profile["id"]
    new_key = None
    if password and not profile["windows_auth"]:
        if sys.platform == "darwin":
            new_key = profile["revision"]
            profile["keychain_id"] = new_key
            _mac_password(new_key, password=password)
        elif sys.platform == "win32":
            try:
                import win32crypt
                protected = win32crypt.CryptProtectData(password.encode("utf-8"), None, None, None, None, 1)
            except Exception:
                raise ValueError("Windows 无法保护数据库密码，请在当前 Windows 账号重新保存。") from None
            profile["protected_password"] = base64.b64encode(protected).decode("ascii")

    try:
        with _locked_store() as store:
            profiles = store["profiles"]
            existing = profiles.get(profile_id, {})
            if existing.get("revision") != (previous or {}).get("revision"):
                raise ValueError("连接配置已更改，请重新打开连接设置。")
            if any(key != profile_id and item["name"].casefold() == name.casefold()
                   for key, item in profiles.items()):
                raise ValueError("连接名已存在，请使用其他名称。")
            profiles[profile_id] = profile
            store["active_id"] = profile_id
            _write_store(store)
            catalog = _catalog(store)
    except BaseException:
        if new_key:
            _remove_mac_password(new_key)
        raise
    older_key = existing.get("keychain_id")
    if sys.platform == "darwin" and older_key and older_key != profile.get("keychain_id"):
        _remove_mac_password(older_key)
    return catalog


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
                     "468":"关联字段的排序规则不一致。","4060":"数据库不存在或账号无权连接此数据库。",
                     "8115":"数值超出字段范围。","18456":"登录失败，请核对认证方式、用户名和密码。"}
    details = str(exc.args[1:])
    native = next((n for n in re.findall(r"\((\d+)\)", details) if n in native_errors), "")
    code = (state or "ODBC") + ("/"+native if native else "")
    message = native_errors.get(native) or reason.get(state, "请核对内网连接、字段和报表账号权限。")
    if stage == "连接":
        details = details.lower()
        if any(marker in details for marker in ("certificate verify failed", "certificate chain", "self-signed certificate", "certificate validation")):
            message = "服务器证书校验失败，请核对内网 SQL Server 证书。"
        elif "can't open lib" in details or "image not found" in details:
            message = "本机无法加载 SQL Server ODBC 驱动，请检查驱动安装和架构。"
    return ValueError(f"{stage}失败（{code}）。{message}")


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
def session(profile, cancelled=None, *, password=None, query_timeout=90):
    if profile["windows_auth"] and sys.platform != "win32":
        raise ValueError("此连接使用 Windows 当前账号，请在连接设置中改用 SQL Server 账号。")
    try:
        import pyodbc
    except ModuleNotFoundError:
        raise ValueError("当前 Python 环境缺少 pyodbc。请在启动工具的同一环境安装项目依赖。") from None
    except ImportError:
        if sys.platform == "darwin":
            raise ValueError("本机无法加载 unixODBC。请安装与 Python 架构一致的 Mac 版 Microsoft ODBC Driver 18。") from None
        raise ValueError("本机无法加载 ODBC 运行库。请安装与当前 Python 架构一致的 SQL Server ODBC 驱动。") from None
    try:
        drivers = pyodbc.drivers()
    except pyodbc.Error as exc:
        raise _error(exc, "检查 ODBC 驱动") from None
    driver = next((d for d in DRIVERS if d in drivers), None)
    if not driver:
        raise ValueError("请在内网电脑安装与工具位数一致的 Microsoft ODBC Driver 17 或 18 for SQL Server。")
    parts = ["DRIVER=" + _odbc_value(driver), "SERVER=" + _odbc_value(profile["server"]),
             "DATABASE=" + _odbc_value(profile["database"]), "Encrypt=yes", "APP=HRToolkit",
             "TrustServerCertificate=" + ("yes" if profile["trust_certificate"] else "no")]
    if profile["windows_auth"]:
        parts.append("Trusted_Connection=yes")
    else:
        if password is None and sys.platform == "darwin":
            password = _mac_password(profile.get("keychain_id"))
        elif password is None:
            try:
                import win32crypt
                protected = base64.b64decode(profile["protected_password"], validate=True)
                password = win32crypt.CryptUnprotectData(protected, None, None, None, 1)[1].decode("utf-8")
            except Exception:
                raise ValueError("请在当前 Windows 账号下重新保存连接密码。") from None
        parts.extend(("UID=" + _odbc_value(profile["user"]), "PWD=" + _odbc_value(password)))
    try:
        connection = pyodbc.connect(";".join(parts), timeout=8, readonly=True, autocommit=False)
    except pyodbc.Error as exc:
        raise _error(exc, "连接") from None
    try:
        try:
            connection.timeout = query_timeout
        except pyodbc.Error as exc:
            raise _error(exc, "设置查询超时") from None
        yield ReportSession(connection, pyodbc, cancelled)
    finally:
        connection.close()


def environment(db):
    return db.rows("SELECT DB_NAME() AS dbname, compatibility_level AS compat, "
                   "snapshot_isolation_state AS snapshot, SYSDATETIME() AS observed "
                   "FROM sys.databases WHERE database_id=DB_ID()")[0]


def organisations(db, first, following, profile, *, day_range=None):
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
    day_start, day_stop = (day_range[0], day_range[1] + timedelta(days=1)) if day_range else (first, following)
    observed = {}
    for table, period, args in (
        (view_name(profile.get("day_results") or "dbo.KQ_DayRecord"), "KQWayDate>=? AND KQWayDate<?", (day_start, day_stop)),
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
        raise ValueError("该部门在当前范围不可用，请点击「查询」后重新选择。")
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

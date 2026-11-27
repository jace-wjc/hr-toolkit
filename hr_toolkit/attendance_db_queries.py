"""Parameterized SQL for the HR reporting objects. Compatible with level 100."""
from __future__ import annotations

from datetime import timedelta
from xml.etree import ElementTree

from hr_toolkit.attendance_db import SCOPE, SourceUnavailable, scoped, view_name


LEAVE = {"MarryLeave": "婚假", "BirthLeave": "产假", "AccompanyLeave": "陪护假",
         "LoseLeave": "丧假", "HomeLeave": "探亲假", "InJuryLeave": "工伤", "YearLeave": "年假"}
TOTALS = ("personal_leave_days", "sick_leave_days", "paid_leave_days", "rest_days", "rest_hours",
          "absence_days", "late_minutes", "early_minutes", "missing_punch_count", "out_minutes",
          "workday_business_trip_days")
# Also expose the verified web-export columns for same-environment reconciliation when available.
AUDIT_FIELDS = {"岗位名称":"PostName", "法定节假日天数":"HoliDays", "中途休息迟到分钟数":"RestBeLateMinute",
    "中途休息迟到次数":"RestBeLateNum", "旷工次数":"WildNum", "保胎假天数":"TocolysisLeave",
    "休息日出差天数":"RestOutDay", "节假日加班计薪时长":"Overtime2", "休息日加班计薪时长":"Overtime3",
    "延时加班计薪时长":"Overtime1", "延时加班计薪天数":"WageOverDay1", "节假日加班计薪天数":"WageOverDay2",
    "休息日加班计薪天数":"WageOverDay3", "迟早<=20分钟":"cz20fzn", "迟早>20分钟":"czc20fz",
    "迟早<=30分钟":"cz30fzn", "迟早>30分钟":"czc30fz", "迟早<=1小时":"cz60fzn", "迟早>1小时":"czc60fz",
    "迟早>4小时":"czc240fz", "人员类别":"PersonTypeName", "人员状态":"PersonStatusName", "入职时间":"RZSJ"}


def _two(expression):
    # Round decimal ties to even, as the file engine does before summing rows.
    n = f"CONVERT(decimal(27,10),({expression}))"
    return f"(ROUND({n},2)-CASE WHEN ABS({n}*100)%2=0.5 THEN SIGN({n})*0.01 ELSE 0 END)"


def _units(value, hours, unit):
    if unit == "days":
        return _two(value), _two(f"{value}*{hours}")
    if unit == "hours":
        return _two(f"{value}/{hours}"), _two(value)
    days = f"CASE WHEN ABS({value})<=1 THEN {value} ELSE {value}/{hours} END"
    time = f"CASE WHEN ABS({value})<=1 THEN {value}*{hours} ELSE {value} END"
    return _two(days), _two(time)


def _people(opt, alias, account="AccountId"):
    if not opt.get("staff"):
        return ""
    table = view_name(opt["staff"])
    return (f" AND EXISTS (SELECT 1 FROM {table} staff WHERE staff.YearMonth=? "
            f"AND staff.CompanyId COLLATE DATABASE_DEFAULT={alias}.CompanyId COLLATE DATABASE_DEFAULT "
            f"AND staff.DepartId COLLATE DATABASE_DEFAULT={alias}.DepartId COLLATE DATABASE_DEFAULT "
            f"AND staff.AccountId COLLATE DATABASE_DEFAULT={alias}.{account} COLLATE DATABASE_DEFAULT)")


def _people_params(opt):
    return [opt["month"]] if opt.get("staff") else []


def attendance_grains(opt):
    if opt["grain"] != "auto":
        return [opt["grain"]]
    if opt["wage"] != "all":
        return ["month"]
    return ["day"] if opt["custom_day_range"] else ["day", "month"]


def attendance_source(profile, grain):
    if grain == "day":
        return profile.get("day_results") or "dbo.KQ_DayRecord"
    return profile.get("month_results") or "dbo.KQ_MonthRecord"


def _attendance_filter(opt, grain):
    if grain == "day":
        where = "r.KQWayDate>=? AND r.KQWayDate<?"
        params = [opt["start"], opt["end"] + timedelta(days=1)]
    else:
        where = "r.thisYear=? AND r.thisMonth=?"
        params = [opt["first"].year, opt["first"].month]
    if opt["confirm"] != "all":
        where += " AND r.IsConfirm=?"
        params.append(int(opt["confirm"]))
    if grain == "month" and opt["wage"] != "all":
        where += " AND r.IsWagequote=?"
        params.append(int(opt["wage"]))
    return where + _people(opt, "r", "UserId"), params + _people_params(opt)


def _attendance_members(db, profile, scope, opt, grain):
    where, params = _attendance_filter(opt, grain)
    return db.rows(f""";WITH orgs AS (
        SELECT n.item.value('(@c)[1]', 'nvarchar(255)') COLLATE DATABASE_DEFAULT AS company,
               n.item.value('(@d)[1]', 'nvarchar(255)') COLLATE DATABASE_DEFAULT AS dept
        FROM (SELECT CAST(CAST(? AS nvarchar(max)) AS xml) AS tree) q
        CROSS APPLY q.tree.nodes('/scope/org') n(item)
    ), members AS (
        SELECT DISTINCT s.company, s.dept,
               CASE WHEN NULLIF(LTRIM(RTRIM(r.UserName)), N'') IS NOT NULL
                    THEN NULLIF(LTRIM(RTRIM(r.UserId)), N'') COLLATE DATABASE_DEFAULT END AS account
        FROM {view_name(attendance_source(profile, grain))} r JOIN orgs s
             ON s.company=r.CompanyId COLLATE DATABASE_DEFAULT AND s.dept=r.DepartId COLLATE DATABASE_DEFAULT
        WHERE {where}
    )
    SELECT company, dept, CASE WHEN account IS NOT NULL
        THEN DENSE_RANK() OVER (PARTITION BY company ORDER BY account) END AS person
    FROM members""", [scope] + params)


def _attendance_groups(members, parents):
    companies, departments, subtrees = {}, {}, {}
    for row in members:
        key = (row["company"], row["dept"])
        departments.setdefault(key, set()).add(row["person"])
    for key, people in departments.items():
        company = key[0]
        companies.setdefault(company, set()).update(people)
        visited = set()
        while key in parents and key not in visited:
            visited.add(key)
            subtrees.setdefault(key, set()).update(people)
            key = (company, parents[key])
    return {"company": companies, "department": departments, "subtree": subtrees}


def _population(groups, level, key):
    unavailable = False
    for group in groups:
        if group is None:
            unavailable = True
            continue
        people = group[level].get(key)
        if people:
            # Keep a missing identifier as a presence marker for auto source selection.
            return len(people) - int(None in people)
    return None if unavailable else 0


def attendance_coverage(db, profile, organisations, opt):
    if not organisations:
        return []
    parents = {(r["company"], r["dept"]): r["parent"] for r in organisations}
    xml = ElementTree.Element("scope")
    for company, dept in parents:
        ElementTree.SubElement(xml, "org", c=company, d=dept)
    scope = ElementTree.tostring(xml, encoding="unicode")
    groups = []
    for grain in attendance_grains(opt):
        try:
            members = _attendance_members(db, profile, scope, opt, grain)
        except SourceUnavailable:
            groups.append(None)
        else:
            groups.append(_attendance_groups(members, parents))
    result = []
    for row in organisations:
        key = row["company"], row["dept"]
        result.append(dict(row, company_count=_population(groups, "company", row["company"]),
                           department_count=_population(groups, "department", key),
                           subtree_count=_population(groups, "subtree", key)))
    return result


def staff(db, scope, opt):
    return db.rows(f""";WITH {SCOPE} SELECT s.CompanyId,s.DepartId,s.AccountId,s.SortOrder
        FROM {view_name(opt["staff"])} s WHERE s.YearMonth=? AND {scoped("s")}
        ORDER BY s.SortOrder,s.DepartId,s.AccountId""",[scope,opt["month"],opt["company"]])


def attendance(db, profile, scope, opt):
    daily = opt["grain"] == "day"
    native = opt["units"] == "native"
    table = view_name(opt["attendance_source"])
    params = [scope, opt["hours"], opt["valid_months"]]
    ctes = [SCOPE, "settings AS (SELECT CAST(? AS int) AS hours, CAST(? AS int) AS valid_months)"]
    rules = profile.get("rules")
    join = ""
    rate = "cfg.hours AS rate, cfg.valid_months AS validity, 1 AS rule_count"
    if rules:
        ctes.append(f"""rules AS (SELECT CompanyId, DepartId, AccountId, COUNT_BIG(*) AS cnt,
                   MIN(HoursPerDay) AS hours, MIN(ValidMonths) AS validity FROM {view_name(rules)} v
                   WHERE YearMonth=? AND {scoped("v")} GROUP BY CompanyId, DepartId, AccountId)""")
        params += [opt["month"], opt["company"]]
        join = """LEFT JOIN rules u ON u.AccountId COLLATE DATABASE_DEFAULT=r.UserId COLLATE DATABASE_DEFAULT
                  AND u.DepartId COLLATE DATABASE_DEFAULT=r.DepartId COLLATE DATABASE_DEFAULT
                  AND u.CompanyId COLLATE DATABASE_DEFAULT=r.CompanyId COLLATE DATABASE_DEFAULT"""
        rate = "u.hours AS rate, u.validity, COALESCE(u.cnt,0) AS rule_count"
    day = "CONVERT(date,r.KQWayDate)" if daily else "CONVERT(date,?,112)"
    if not daily:
        params.append(opt["first"].strftime("%Y%m%d"))
    original = ["MatterLeave", "SickLeave", *LEAVE, "SupplyHour", "OverToRestHire", "OverToRestDay"]
    visible = {r["name"].lower() for r in db.rows("SELECT name FROM sys.columns WHERE object_id=OBJECT_ID(?)", [opt["attendance_source"]])}
    original.extend(field for field in AUDIT_FIELDS.values() if field.lower() in visible)
    if daily:
        original += [name+"Days" for name in ("MatterLeave", "SickLeave", *LEAVE)
                     if native or (name+"Days").lower() in visible]
    raw_cols = ", ".join("r."+n for n in original)
    hours_cols = ("r.ShouldHour, r.ActualHour, r.ClassDay, r.IsAbnormal, r.PlanWorkTime, r.CardRecord, r.MissingCardRecord"
                  if daily else "r.ShouldHours AS ShouldHour, r.ActualHours AS ActualHour, r.wantDays, r.AttendDays, "
                  "r.IsWagequote, N'' AS PlanWorkTime, N'' AS CardRecord, N'' AS MissingCardRecord")
    where, filters = _attendance_filter(opt, opt["grain"])
    params += [opt["company"]] + filters
    ctes.append(f"""raw AS (SELECT r.KeyId, r.UserId, r.PersonNo, r.CompanyId, r.DepartId,
                 r.UserName,r.CompanyName,r.DepartName,{day} AS work_day,r.IsConfirm,{raw_cols},{hours_cols},
                 r.{'WildHour' if daily else 'WildDay'} AS raw_absence, r.BeLateNum, r.LeaveEarlyNum,
                 r.BeLateMinute,r.LeaveEarlyMinute,r.NoCardNum,r.WorkOut,r.TripOut,{rate}
                 FROM {table} r CROSS JOIN settings cfg {join}
                 WHERE {scoped("r")} AND {where})""")
    leave_suffix = "Days" if daily and native else ""
    leave_unit = "days" if native else "legacy"
    personal = _units("COALESCE(MatterLeave"+leave_suffix+",0)", "7.0", leave_unit)[0]
    sick = _units("COALESCE(SickLeave"+leave_suffix+",0)", "7.0", leave_unit)[0]
    rest_days, rest_hours = _units("COALESCE(SupplyHour,0)", "NULLIF(rate,0)", opt["rest_unit"] if native else "legacy")
    ot_days, ot_hours = _units("COALESCE(OverToRestHire,0)", "NULLIF(rate,0)", "hours" if native else "legacy")
    detail = ", ".join(_two(f"COALESCE({name}{leave_suffix},0)") + " AS paid_"+name for name in LEAVE)
    paid_total = " + ".join("paid_"+k for k in LEAVE)
    ctes.append(f"""calculated AS (SELECT raw.*, {personal} AS personal_leave_days, {sick} AS sick_leave_days,
                 {rest_days} AS rest_days,{rest_hours} AS rest_hours,{ot_days} AS overtime_days,{ot_hours} AS overtime_hours,
                 {detail},COALESCE(raw_absence,0) AS absence_days,COALESCE(BeLateMinute,0) AS late_minutes,
                 COALESCE(LeaveEarlyMinute,0) AS early_minutes,COALESCE(NoCardNum,0) AS missing_punch_count,
                 COALESCE(WorkOut,0)*480 AS out_minutes,COALESCE(TripOut,0) AS workday_business_trip_days FROM raw)""")
    ctes.append(f"items AS (SELECT calculated.*, {paid_total} AS paid_leave_days FROM calculated)")
    person = "PARTITION BY CompanyId,DepartId,UserId"
    totals = ", ".join(f"SUM({n}) OVER ({person}) AS total_{n}" for n in TOTALS)
    sql = f""";WITH {', '.join(ctes)}
              SELECT items.*, {totals}, SUM(overtime_days) OVER ({person}) AS month_days,
                     SUM(overtime_hours) OVER ({person}) AS month_hours,
                     COUNT_BIG(*) OVER (PARTITION BY CompanyId,UserId,work_day) AS key_count
              FROM items ORDER BY CompanyId,DepartId,UserId,work_day,KeyId"""
    return db.rows(sql, params)


def history(db, scope, opt):
    # Historic results have no department. Attribute them to employment effective at month-end;
    # explicitly flag ambiguous assignments instead of multiplying accounts by positions.
    directory = view_name(opt["directory"])
    return db.rows(f""";WITH {SCOPE}, job_org AS (
        SELECT DISTINCT u.AccountId, d.CompanyId, d.DepartId, d.DepartName
        FROM dbo.Hxr_tUser u JOIN {directory} d ON u.DepartId COLLATE DATABASE_DEFAULT=d.DepartId COLLATE DATABASE_DEFAULT
        WHERE (u.StartTime IS NULL OR u.StartTime<?) AND (u.EndTime IS NULL OR u.EndTime>=?)
    ), jobs AS (SELECT j.*, COUNT(*) OVER(PARTITION BY AccountId) AS org_count FROM job_org j),
    results AS (SELECT r.KeyId,r.AccountId,r.WeekNot,r.WeekOut,r.MonthNot,r.MonthOut,r.OperateTime,r.Signed,
                      COUNT(*) OVER(PARTITION BY r.AccountId) AS count_per_person
               FROM dbo.Hxr_tWeeklMonthlyReport r WHERE r.YearMonth=?)
    SELECT r.*, j.CompanyId, j.DepartId, a.UserName,
           COALESCE(c.DepartName COLLATE DATABASE_DEFAULT,j.CompanyId COLLATE DATABASE_DEFAULT) AS CompanyName,j.DepartName,j.org_count
    FROM results r JOIN jobs j ON r.AccountId COLLATE DATABASE_DEFAULT=j.AccountId COLLATE DATABASE_DEFAULT
    LEFT JOIN dbo.Hxr_tAccount a ON a.AccountId COLLATE DATABASE_DEFAULT=r.AccountId COLLATE DATABASE_DEFAULT
    LEFT JOIN {directory} c ON c.DepartId COLLATE DATABASE_DEFAULT=j.CompanyId COLLATE DATABASE_DEFAULT
    WHERE {scoped("j")}{_people(opt,"j")} ORDER BY j.DepartName,a.UserName,r.KeyId""",
                   [scope, opt["next"], opt["next"]-timedelta(days=1), opt["month"], opt["company"]]+_people_params(opt))


def report_events(db, profile, scope, opt):
    """One server-side result per expected period, including on-time and missing reports."""
    roster, submissions = view_name(profile["roster"]), view_name(profile["submissions"])
    ws, we = opt["week_range"]
    ms, me = opt["month_range"]
    last_weekly_submit = we + timedelta(days=4)
    return db.rows(f""";WITH {SCOPE}, expected AS (
      SELECT v.CompanyId,v.DepartId,v.AccountId, v.CompanyName,v.DepartName,v.UserName,v.ReportType,
             CONVERT(date,v.DueDate) AS due_day, COUNT(*) OVER(PARTITION BY v.CompanyId,v.AccountId,v.ReportType,CONVERT(date,v.DueDate)) AS copies
      FROM {roster} v WHERE {scoped("v")} AND ((v.ReportType=N'周报' AND v.DueDate>=? AND v.DueDate<?)
                                    OR (v.ReportType=N'月报' AND v.DueDate>=? AND v.DueDate<?)){_people(opt,"v")}
    ), submissions AS (
      SELECT DISTINCT v.CompanyId,v.AccountId,v.ReportType,v.ReportNo,v.SubmitTime,CONVERT(date,v.SubmitTime) AS submit_day
      FROM {submissions} v WHERE EXISTS (SELECT 1 FROM expected e WHERE
          e.CompanyId COLLATE DATABASE_DEFAULT=v.CompanyId COLLATE DATABASE_DEFAULT
          AND e.AccountId COLLATE DATABASE_DEFAULT=v.AccountId COLLATE DATABASE_DEFAULT
          AND e.ReportType COLLATE DATABASE_DEFAULT=v.ReportType COLLATE DATABASE_DEFAULT)
      AND v.SubmitTime<=? AND ((v.ReportType=N'周报' AND v.SubmitTime>=? AND v.SubmitTime<?)
                                    OR (v.ReportType=N'月报' AND v.SubmitTime>=? AND v.SubmitTime<?))
    ), seq AS (
      SELECT s.*,ROW_NUMBER() OVER(PARTITION BY CompanyId,AccountId ORDER BY SubmitTime,ReportNo) AS rn,
             DATEDIFF(day,'19000101',submit_day)%7 AS wd,
             DATEADD(day,-(DATEDIFF(day,'19000101',submit_day)%7),submit_day) AS monday
      FROM submissions s WHERE ReportType=N'周报'
    ), weeks AS (
      SELECT CompanyId,AccountId,rn,ReportNo,SubmitTime,
             CASE WHEN wd>=4 THEN DATEADD(day,7,monday) ELSE monday END AS due_day
      FROM seq WHERE rn=1
      UNION ALL
      SELECT s.CompanyId,s.AccountId,s.rn,s.ReportNo,s.SubmitTime,
        CASE WHEN s.wd>=4 OR (s.wd BETWEEN 1 AND 3 AND w.due_day>=s.monday AND s.monday>=?)
             THEN DATEADD(day,7,s.monday) ELSE s.monday END
      FROM weeks w JOIN seq s ON s.AccountId=w.AccountId AND s.CompanyId=w.CompanyId AND s.rn=w.rn+1
    ), assigned AS (
      SELECT CompanyId,AccountId,N'周报' AS kind,ReportNo,SubmitTime,due_day FROM weeks
      UNION ALL
      SELECT CompanyId,AccountId,N'月报',ReportNo,SubmitTime,CAST(? AS date) FROM submissions WHERE ReportType=N'月报'
    ), ranked AS (
      SELECT a.*,ROW_NUMBER() OVER(PARTITION BY CompanyId,AccountId,kind,due_day ORDER BY SubmitTime,ReportNo) AS pos
      FROM assigned a
    ), events AS (
      SELECT e.*,a.ReportNo,a.SubmitTime,DATEADD(hour,17,CONVERT(datetime,e.due_day)) AS due_time
      FROM expected e LEFT JOIN ranked a ON a.CompanyId COLLATE DATABASE_DEFAULT=e.CompanyId COLLATE DATABASE_DEFAULT
       AND a.AccountId COLLATE DATABASE_DEFAULT=e.AccountId COLLATE DATABASE_DEFAULT AND a.kind=e.ReportType COLLATE DATABASE_DEFAULT
       AND a.due_day=e.due_day AND a.pos=1
    ), classified AS (
      SELECT e.*, CASE WHEN SubmitTime IS NULL AND DATEADD(minute,1,due_time)>? THEN N'待截止'
                       WHEN SubmitTime IS NULL THEN N'未写'+ReportType
                       WHEN SubmitTime>=DATEADD(minute,1,due_time) THEN ReportType+N'超时' ELSE N'' END AS issue
      FROM events e)
    SELECT c.*, {_report_totals("c")} FROM classified c ORDER BY c.DepartName,c.UserName,c.due_time,c.ReportType
    OPTION(MAXRECURSION 0)""", [scope, opt["company"], ws, we+timedelta(days=1),
                                opt["month_due"],opt["month_due"]+timedelta(days=1)] + _people_params(opt) +
                               [opt["as_of"], ws, last_weekly_submit, ms, me+timedelta(days=1), ws,opt["month_due"],opt["as_of"]])


def _report_totals(alias):
    return ", ".join(f"SUM(CASE WHEN {alias}.issue=N'{kind}' THEN 1 ELSE 0 END) "
                     f"OVER(PARTITION BY {alias}.CompanyId,{alias}.DepartId,{alias}.AccountId) AS {key}"
                     for key, kind in (("WeekNot","未写周报"),("WeekOut","周报超时"),("MonthNot","未写月报"),("MonthOut","月报超时")))


def published_exceptions(db, profile, scope, opt):
    view = view_name(profile["exceptions"])
    return db.rows(f""";WITH {SCOPE}, e AS (
      SELECT v.CompanyId,v.DepartId,v.AccountId,v.CompanyName,v.DepartName,v.UserName,v.ReportType,
        CONVERT(date,v.DueTime) AS due_day,CONVERT(datetime2,v.DueTime) AS due_time,
        CONVERT(datetime2,v.SubmitTime) AS SubmitTime,v.ReportNo,v.ExceptionType AS issue,
        COUNT(*) OVER(PARTITION BY v.CompanyId,v.AccountId,v.ReportType,CONVERT(date,v.DueTime)) AS copies
      FROM {view} v WHERE v.YearMonth=? AND {scoped("v")} AND
        ((v.ReportType=N'周报' AND v.DueTime>=? AND v.DueTime<?)
        OR (v.ReportType=N'月报' AND v.DueTime>=? AND v.DueTime<?)){_people(opt,"v")})
      SELECT e.*, {_report_totals("e")} FROM e ORDER BY DepartName,UserName,due_time,ReportType""",
                   [scope,opt["month"],opt["company"],opt["week_range"][0],opt["week_range"][1]+timedelta(days=1),
                    opt["month_due"],opt["month_due"]+timedelta(days=1)]+_people_params(opt))


def opening(db, profile, scope, opt):
    view = view_name(profile["opening"])
    return db.rows(f""";WITH {SCOPE} SELECT v.CompanyId,v.DepartId,v.AccountId,v.UserName,v.CompanyName,v.DepartName,
        v.EarnMonth,v.OpeningHours,v.ValidMonths,v.HoursPerDay FROM {view} v
        WHERE v.YearMonth=? AND {scoped("v")}{_people(opt,"v")} ORDER BY v.DepartId,v.AccountId,v.EarnMonth""",
                   [scope,opt["month"],opt["company"]]+_people_params(opt))


def quota(db, scope, opt):
    directory = view_name(opt["directory"])
    return db.rows(f""";WITH {SCOPE}, people AS (
        SELECT DISTINCT u.AccountId,d.CompanyId,d.DepartId FROM dbo.Hxr_tUser u
        JOIN {directory} d ON d.DepartId COLLATE DATABASE_DEFAULT=u.DepartId COLLATE DATABASE_DEFAULT
        WHERE {scoped("d")} AND (u.StartTime IS NULL OR u.StartTime<?)
              AND (u.EndTime IS NULL OR u.EndTime>=?))
        SELECT q.UserId,q.KeyId,q.thisYear,q.thisMonth,q.LastAmount,q.thisAmout,q.TotalAmout,q.UseAmout,q.laveAmout
        FROM dbo.KQ_TuneRestDay q WHERE q.thisYear=? AND q.thisMonth=? AND EXISTS
        (SELECT 1 FROM people p WHERE p.AccountId COLLATE DATABASE_DEFAULT=q.UserId COLLATE DATABASE_DEFAULT{_people(opt,"p")})
        ORDER BY q.UserId,q.KeyId""",
                   [scope,opt["company"],opt["next"],opt["next"]-timedelta(days=1),opt["first"].year,opt["first"].month]+_people_params(opt))

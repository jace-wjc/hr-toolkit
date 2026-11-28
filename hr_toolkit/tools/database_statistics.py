"""Direct HR reports. Numeric aggregation and reporting-period decisions run in SQL Server."""
from __future__ import annotations

import re
import hashlib
import json
import shutil
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from uuid import uuid4

from hr_toolkit import attendance_db as connection
from hr_toolkit import attendance_db_queries as queries
from hr_toolkit.tools import data_statistics as excel


def _period(value):
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", str(value or "")):
        raise ValueError("统计月份请填 YYYY-MM，例如 2026-04。")
    return date.fromisoformat(value + "-01")


def attendance_month(value):
    first = _period(value)
    try:
        following = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    except OverflowError:
        raise ValueError("统计月份超出可用日期范围。") from None
    return first, following


def attendance_options(values):
    o = dict(values)
    first, following = attendance_month(o.get("month"))
    last = following - timedelta(days=1)
    o.update(first=first, next=following, start=first, end=last)
    for key, allowed, default in (("grain", ("auto", "day", "month"), "auto"),
                                 ("confirm", ("all", "0", "1"), "all"), ("wage", ("all", "0", "1"), "all")):
        o[key] = o.get(key) or default
        if o[key] not in allowed:
            raise ValueError("直连统计条件无效，请重新选择。")
    if o["grain"] != "month":
        o["start"] = excel.parse_report_date(o["day_start"]) if o.get("day_start") else first
        o["end"] = excel.parse_report_date(o["day_end"]) if o.get("day_end") else last
        if o["start"] > o["end"]:
            raise ValueError("考勤开始日期不能晚于结束日期。")
        if o["end"] == date.max:
            raise ValueError("考勤结束日期超出可用范围。")
    o["custom_day_range"] = (o["start"], o["end"]) != (first, last)
    if o["grain"] == "auto" and o["wage"] != "all" and o["custom_day_range"]:
        raise ValueError("薪资引用只适用于月报，自定义日报日期时请将薪资引用选为全部。")
    return o


def options(values):
    o = attendance_options(values)
    first, following = o["first"], o["next"]
    last = following - timedelta(days=1)
    o["month_due"] = following + timedelta(days=1)
    for key, allowed, default in (("units", ("legacy","native"), "legacy"),
                                 ("rest_unit", ("days","hours"), "days"), ("remark_unit", ("day","hour"), "day"),
                                 ("opening_mode", ("auto","zero"), "auto")):
        o[key] = o.get(key) or default
        if o[key] not in allowed:
            raise ValueError("直连统计条件无效，请重新选择。")
    if not o.get("company") or not (o.get("dept") or o.get("all_departments")):
        raise ValueError("请先点击「查询」，再选定单位和部门。")
    o["valid_months"], o["hours"] = excel.AttendanceOvertimeRules._validated(o.get("valid_months",3),o.get("hours",7))
    o["week_range"] = excel.resolve_week_range(o.get("week_start") or None,o.get("week_end") or None) or (first,last)
    o["month_range"] = excel.resolve_month_range(o.get("month_start") or None,o.get("month_end") or None) or (first,o["month_due"])
    if o["month_range"][0].replace(day=1) != first:
        raise ValueError("月报提交窗口的起始月份须与统计月份一致。")
    stamp = str(o.get("as_of") or "").strip()
    if stamp:
        try:
            o["as_of"] = datetime.fromisoformat(stamp)
            if len(stamp) == 10:
                o["as_of"] = o["as_of"].replace(hour=23, minute=59, second=59, microsecond=999999)
            if o["as_of"].tzinfo:
                raise ValueError
        except ValueError:
            raise ValueError("提交截至时间请填写本地日期或 YYYY-MM-DD HH:MM:SS。") from None
    return o


def _text(value):
    return "" if value is None else str(value).strip()


def _person(r):
    return (_text(r["CompanyId"]), _text(r["DepartId"]), _text(r["UserId"] if "UserId" in r else r["AccountId"]))


def _display(r):
    _, dept = excel._company_department_from_text(_text(r["DepartName"]))
    return dict(company=_text(r["CompanyName"]) or excel.DEFAULT_COMPANY, department=dept, name=_text(r["UserName"]))


def _attendance_tables(rows, o, notes, cancelled):
    summaries, details = {}, []
    invalid = {}
    for r in rows:
        key = _person(r)
        if not _text(r["UserId"]) or not _text(r["UserName"]) or r["key_count"] != 1:
            invalid[key] = "人员标识、姓名缺失或同人同日／月有重复"
        elif r["rule_count"] != 1 or r["rate"] not in (7,8) or r["validity"] not in (3,6,12):
            invalid[key] = "人员规则缺失、重复或无效"
    if invalid:
        notes.append(f"有 {len(invalid)} 组人员或组织标识待核，已从成品排除。对应业务键和原因见考勤原始与换算。")
    source = o["attendance_source"]
    for i,r in enumerate(rows):
        if i % 256 == 0:
            excel._check_cancelled(cancelled)
        key = _person(r)
        r["核验状态"] = invalid.get(key,"通过")
        if key in invalid:
            continue
        ident = _display(r)
        if key not in summaries:
            summaries[key] = excel.AttendancePersonSummary(**ident, hours_per_day=int(r["rate"]),
                overtime_valid_months=int(r["validity"]),
                **{n:float(r["total_"+n] or 0) for n in queries.TOTALS if n != "missing_punch_count"},
                missing_punch_count=int(r["total_missing_punch_count"] or 0))
        summary = summaries[key]
        day = r["work_day"]
        summary.month_overtime_days[o["first"].month] = float(r["month_days"])
        summary.month_overtime_hours[o["first"].month] = float(r["month_hours"])
        row = excel.AttendanceSourceRow(**ident, day=day, source_file=source, source_row=_text(r["KeyId"]),
            **{n:float(r[n] or 0) for n in queries.TOTALS if n!="missing_punch_count"},
            paid_leave_details={label:float(r["paid_"+n]) for n,label in queries.LEAVE.items() if r["paid_"+n]},
            overtime_days=float(r["overtime_days"] or 0), overtime_hours=float(r["overtime_hours"] or 0),
            missing_punch_count=int(r["missing_punch_count"] or 0), late_count=int(r["BeLateNum"] or 0),
            early_count=int(r["LeaveEarlyNum"] or 0), expected_hours=float(r["ShouldHour"] or 0),
            actual_hours=float(r["ActualHour"] or 0), plan_time=_text(r["PlanWorkTime"]),
            punch_record=_text(r["CardRecord"]), missing_record=_text(r["MissingCardRecord"]),
            is_summary_row=o["grain"]=="month", hours_per_day=int(r["rate"]))
        # Totals above already came from SQL. Reuse the template's wording and punch-time display.
        labels = excel._attendance_row_remarks(row,o["remark_unit"],o.get("out",False),o.get("trip",False))
        if labels:
            prefix = f"{day.month}.{day.day}" if not row.is_summary_row else f"{day.month}月汇总 "
            summary.remarks.append(prefix+"、".join(labels))
        for kind, value, remark in excel._attendance_row_exceptions(row,o["remark_unit"],o.get("out",False)):
            details.append(excel.AttendanceException(row.name,row.department,day,kind,value,remark,source,row.source_row,row.is_summary_row))
    return summaries, details, invalid


def _apply_opening(summaries, rows, opt, notes):
    """Published opening values are already net of prior use, per occurrence month."""
    buckets, people, seen = {}, {}, set()
    for r in rows:
        key = _person(r)
        try:
            earned = _period(_text(r["EarnMonth"]))
            months, hours = excel.AttendanceOvertimeRules._validated(r["ValidMonths"],r["HoursPerDay"])
            amount = float(r["OpeningHours"])
        except (ValueError,TypeError):
            raise connection.SourceUnavailable("期初的发生月、余额或人员规则无效。") from None
        if (not key[-1] or not _text(r["UserName"]) or (key,earned) in seen or amount < 0 or
                earned > opt["first"] or (earned == opt["first"] and amount != 0)):
            raise connection.SourceUnavailable("期初含重复、负数、缺人员或本期新增额，请核对来源。")
        seen.add((key,earned))
        record = (_display(r),months,hours)
        if key in people and people[key] != record:
            raise connection.SourceUnavailable("同一人员的期初姓名、组织或规则不一致。")
        people[key] = record
        bucket = buckets.setdefault(key,{})
        age = (opt["first"].year-earned.year)*12 + opt["first"].month-earned.month
        if age <= months:
            bucket[(earned.year,earned.month)] = amount
        elif amount:
            notes.append(f'{r["UserName"]} 的 {earned:%Y-%m} 期初余额 {amount:g} 小时已过有效期。')
    if set(summaries) - set(buckets):
        raise connection.SourceUnavailable("期初未覆盖全部当期人员。请为无期初的人员提供明确的零余额行。")
    for key,summary in summaries.items():
        _,months,hours = people[key]
        if (summary.hours_per_day,summary.overtime_valid_months) != (hours,months):
            raise connection.SourceUnavailable("当期与期初视图中的本期人员规则不同，请核对日工时和有效期。")
    for key,bucket in buckets.items():
        identity,months,hours = people[key]
        if key not in summaries and not any(bucket.values()):
            continue
        if key not in summaries:
            summaries[key] = excel.AttendancePersonSummary(**identity,hours_per_day=hours,overtime_valid_months=months)
        summary = summaries[key]
        bucket[(opt["first"].year,opt["first"].month)] = sum(summary.month_overtime_hours.values())
        summary.period_overtime_hours = bucket
        excel._note_overtime_shortfall(summary, summary.rest_hours - sum(bucket.values()),
                                      (opt["first"].year,opt["first"].month),notes)


def _report_tables(rows, mode, opt, cancelled):
    summaries, details = {}, []
    weeks = {d:f"第{excel._chinese_number(i)}周" for i,d in enumerate(excel._mondays_between(*opt["week_range"]),1)}
    # Existing Excel writes weekly remarks before monthly remarks; the detail writer has its own order.
    ordered = rows if mode == "history" else sorted(rows,key=lambda r:(r["ReportType"]=="月报",r["due_time"]))
    for i,r in enumerate(ordered):
        if i%256==0:
            excel._check_cancelled(cancelled)
        if not r["AccountId"] or not _text(r["UserName"]):
            raise connection.SourceUnavailable("汇报结果含缺失的人员标识或姓名。")
        key = r["AccountId"] if mode=="history" else _person(r)
        counts = [r[n] for n in ("WeekNot","WeekOut","MonthNot","MonthOut")]
        if any(n is None or int(n)!=n or n<0 for n in counts):
            raise connection.SourceUnavailable("汇报计数含空值、负值或非整数。")
        if mode=="history":
            if r["count_per_person"]!=1 or r["org_count"]!=1:
                raise connection.SourceUnavailable("同人同月汇总不唯一或月末任职有多个组织，已保留原始核验行。")
        elif r["copies"]!=1:
            raise connection.SourceUnavailable("同一人员、报告类型与截止期存在重复记录。")
        summary = summaries.get(key)
        if summary is None:
            summary = excel.ReportPersonSummary(**_display(r), missing_weekly_count=int(counts[0]),
                late_weekly_count=int(counts[1]),missing_monthly_count=int(counts[2]),late_monthly_count=int(counts[3]))
            summaries[key] = summary
        if mode=="history":
            continue
        kind,issue = r["ReportType"],r["issue"]
        due = r["due_day"]
        if kind=="周报" and due in weeks:
            period = weeks[due]
        elif kind=="月报" and due==opt["month_due"]:
            period = f'{opt["first"].year}年{opt["first"].month}月'
        else:
            raise connection.SourceUnavailable("应报截止日与本次周报范围或业务月不一致。")
        when_due = r["due_time"]
        if (when_due.hour, when_due.minute, when_due.second, when_due.microsecond) != (17,0,0,0):
            raise connection.SourceUnavailable("逐期截止时刻与现行 17:00 口径不符。")
        if mode=="periods" and r["SubmitTime"] is not None and not _text(r["ReportNo"]):
            raise connection.SourceUnavailable("原始提交缺少汇报编号，无法追溯。")
        if mode=="periods" and issue in ("","待截止"):
            continue
        late = issue==kind+"超时"
        if (issue not in ("未写"+kind,kind+"超时") or late != (r["SubmitTime"] is not None)
                or (late and (not _text(r["ReportNo"]) or not excel._is_report_late(r["SubmitTime"],when_due)))):
            raise connection.SourceUnavailable("逐期异常类型、实际提交时间或汇报编号不一致。")
        when = f"（{excel._submit_time_text(r['SubmitTime'],r['due_time'])}提交）" if late else ""
        summary.remarks.append((period if kind=="周报" else "")+issue+when)
        details.append(excel.ReportException(summary.name,summary.department,kind,period,issue,r["due_time"],
            r["SubmitTime"],"汇报记录" if late else "",_text(r["ReportNo"]) if late else None))
    active = [s for s in summaries.values() if excel._report_issue_count(s)]
    active.sort(key=lambda s:(not (s.late_monthly_count+s.missing_monthly_count),s.department,s.name))
    return active, details


def _usable_reports(rows, mode, options, notes, cancelled):
    """An ambiguous account must not suppress the rest of the department's report."""
    try:
        summaries, details = _report_tables(rows,mode,options,cancelled)
        return summaries,details,rows
    except connection.SourceUnavailable:
        pass
    people = {}
    for r in rows:
        people.setdefault(r["AccountId"],[]).append(r)
    accepted, errors = [], {}
    for account,group in people.items():
        try:
            _report_tables(group,mode,options,cancelled)
            accepted.extend(group)
        except connection.SourceUnavailable as exc:
            errors[account] = str(exc)
    for r in rows:
        r["核验状态"] = errors.get(r["AccountId"],"通过")
    if errors:
        notes.append(f"汇报来源有 {len(errors)} 组人员标识或记录待核，成品列出可核人员，原因见相应核验页。")
    summaries, details = _report_tables(accepted,mode,options,cancelled)
    return summaries,details,accepted


def _compare_history(events, history):
    fields = ("WeekNot","WeekOut","MonthNot","MonthOut")
    current = {_person(r): tuple(r[k] for k in fields) for r in events}
    logged = {_person(r): tuple(r[k] for k in fields) for r in history}
    comparison = []
    for key in sorted(current.keys() | logged.keys(), key=str):
        old, new = logged.get(key), current.get(key)
        if old is None:
            status = "仅逐期来源"
        elif new is None:
            status = "仅历史汇总"
        else:
            status = "一致" if old == new else "次数有差异"
        row = dict(zip(("CompanyId","DepartId","AccountId"),key), 核验状态=status)
        for i,field in enumerate(fields):
            row["历史_"+field] = old[i] if old else None
            row["逐期_"+field] = new[i] if new else None
        comparison.append(row)
    return comparison


def _scoped_attendance(db,profile,scope,o,notes):
    requested = o["grain"]
    o["requested_grain"] = requested
    grains = queries.attendance_grains(o)
    last_error = None
    for grain in grains:
        o["grain"] = grain
        o["attendance_source"] = queries.attendance_source(profile, grain)
        try:
            rows = queries.attendance(db,profile,scope,o)
        except connection.SourceUnavailable as exc:
            last_error = exc
            notes.append(o["attendance_source"]+"："+str(exc))
            continue
        if rows or len(grains)==1:
            if requested=="auto" and grain=="month":
                notes.append("本批实际采用考勤月报，异常按月展示。")
            return rows
        notes.append(o["attendance_source"]+" 在本批范围未返回考勤记录。")
    if last_error:
        raise last_error
    return []


def _balance_checks(people, unit, ready):
    checks = []
    for (company, dept, account), person in people.items():
        current = sum(person.month_overtime_hours.values())
        total = sum(person.period_overtime_hours.values()) if person.period_overtime_hours is not None else current
        if unit == "hour":
            value = (Decimal(str(total)) - Decimal(str(person.rest_hours))) / person.hours_per_day
            days = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            credit = (total / person.hours_per_day if person.period_overtime_hours is not None
                      else sum(person.month_overtime_days.values()))
            days = credit - person.rest_days
        checks.append({"单位ID":company,"部门ID":dept,"账号":account,"姓名":person.name,
                       "日工时":person.hours_per_day,"有效月数":person.overtime_valid_months,
                       "可用期初小时":total-current if ready else None,"本期新增小时":current,
                       "本期调休小时":person.rest_hours,"净加班天数":days,
                       "口径":"含已确定期初" if ready else "仅本期发生额"})
    return checks


def generate_database_reports(output_dir, *, selection, baseline_file=None, cancelled=None, progress_callback=None):
    from hr_toolkit.tools.database_validation import write_validation
    o = options(selection)
    profile = connection.load_profile()
    if (not profile or o.get("profile_id") != profile.get("id") or
            o.get("profile_revision", o.get("profile_id")) != profile.get("revision", profile.get("id"))):
        raise ValueError("直连设置已更改，请点击「查询」后重新选择部门。")
    o["connection_name"] = profile.get("name") or profile.get("database", "")
    o["directory"] = profile.get("directory") or "dbo.Hxr_tDepart"
    o["staff"] = profile.get("staff","")
    def progress(step,text):
        excel._check_cancelled(cancelled)
        if progress_callback:
            progress_callback(step,5,text)
    notes, evidence = [], {}
    counts, att, att_detail, reports, report_detail = {}, {}, [], [], []
    balance_ready = False
    invalid = {}
    attendance_status = report_status = detail_status = ""
    progress(0,"正在连接内网报表")
    with connection.session(profile,cancelled) as db:
        env = connection.environment(db)
        endpoint = json.dumps([profile["server"].casefold(), env["dbname"].casefold()],ensure_ascii=False)
        o["environment_key"] = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()
        db.connection.rollback()
        if env["snapshot"]==1:
            db.rows("SET TRANSACTION ISOLATION LEVEL SNAPSHOT")
        else:
            notes.append("当前环境按已提交数据核验。运行期间若有补算或修改，请按同一批次复验。")
        o["as_of"] = min(o.get("as_of") or env["observed"], env["observed"])
        day_range = o["start"], o["end"]
        scope = connection.department_scope(connection.organisations(db,o["first"],o["next"],profile,day_range=day_range),
                                            o["company"],o.get("dept",""),o.get("children",False),o.get("all_departments",False))
        staff_order = {}
        if o["staff"]:
            staff = queries.staff(db,scope,o)
            evidence["本批统计名单"] = staff
            for index,row in enumerate(staff):
                identity = _person(row)
                if not identity[-1] or identity in staff_order:
                    raise ValueError("统计名单存在重复或空人员键，请核对选定期间的名单。")
                staff_order[identity] = index
            if not staff:
                notes.append("本期统计名单为空，四张表按空名单生成。")
        progress(1,"正在生成所选组织的考勤")
        try:
            data = _scoped_attendance(db,profile,scope,o,notes)
            evidence["考勤原始与换算"] = data
            counts["attendance_source_count"] = len(data)
            att,att_detail,invalid = _attendance_tables(data,o,notes,cancelled)
            attendance_status = "当期发生额（未含历史结转）" if att else "所选范围无可用考勤行"
        except connection.SourceUnavailable as exc:
            attendance_status = "考勤来源待核"
            notes.append(str(exc))
        progress(2,"正在核对加班调休来源")
        if not profile.get("rules"):
            notes.append(f'本批统一采用每天 {o["hours"]} 小时、加班有效期 {o["valid_months"]} 个月。存在人员例外时请核对规则。')
        if o["opening_mode"]=="zero":
            if att:
                balance_ready = True
                attendance_status = "本批已选定无期初结转"
        elif profile.get("opening") and attendance_status!="考勤来源待核":
            try:
                opening = queries.opening(db,profile,scope,o)
                evidence["分月期初"] = opening
                if not opening:
                    raise connection.SourceUnavailable("本期未提供期初覆盖记录。")
                _apply_opening(att,[r for r in opening if _person(r) not in invalid],o,notes)
                balance_ready = True
                attendance_status = "含已确认的分月期初"
            except connection.SourceUnavailable as exc:
                notes.append(str(exc))
        if not balance_ready:
            notes.append("加班余额按本期发生额展示。历史期初和以前已扣调休待核。")
        if invalid:
            attendance_status += f" · {len(invalid)} 组人员标识或规则待核"
        attendance_status = ("考勤日报" if o["grain"]=="day" else "考勤月报")+" · "+attendance_status
        evidence["人员加班核验"] = _balance_checks(att,o["remark_unit"],balance_ready)
        progress(3,"正在核对周报、月报与应报范围")
        mode = "history"
        if profile.get("roster") and profile.get("submissions"):
            mode = "periods"
        elif profile.get("exceptions"):
            mode = "published"
        elif profile.get("roster") or profile.get("submissions"):
            notes.append("逐份提交与应报名单须配套。本次仅核对已有历史次数。")
        default_periods = (not selection.get("as_of") and o["week_range"]==(o["first"],o["next"]-timedelta(days=1))
                           and o["month_range"]==(o["first"],o["month_due"]))
        records = []
        event_result_valid = False
        try:
            if mode!="periods" and (selection.get("as_of") or o["month_range"]!=(o["first"],o["month_due"])
                    or (mode=="history" and not default_periods)):
                raise connection.SourceUnavailable("已入账的汇总和已发布异常仅支持原统计期间。重算自定义提交窗口需要逐期名单和提交记录。")
            if mode=="published":
                records = queries.published_exceptions(db,profile,scope,o)
            elif mode=="periods":
                records = queries.report_events(db,profile,scope,o)
            else:
                records = queries.history(db,scope,o)
            evidence["汇报来源记录"] = records
            reports,report_detail,records = _usable_reports(records,mode,o,notes,cancelled)
            event_result_valid = bool(records)
            if mode=="history":
                report_status = "历史导入的四项次数，按月末任职归属" if records else "所选范围未匹配历史汇总"
                detail_status = "未提供逐期提交与应报名单或逐期异常来源"
            elif not records:
                report_status = detail_status = "本期来源未返回记录，覆盖待核"
            else:
                report_status = detail_status = "已按应报周期核对" if mode=="periods" else "来源为已发布逐期异常"
                if mode=="periods" and any(r["issue"]=="待截止" for r in records):
                    notes.append("应报范围含尚未截止的周期，这些周期未计为漏报。")
                    if all(r["issue"]=="待截止" for r in records):
                        report_status = detail_status = "已列出应报人员，本期均待截止"
                if mode=="periods":
                    missing_days = set(excel._mondays_between(*o["week_range"])) - {r["due_day"] for r in records if r["ReportType"]=="周报"}
                    if missing_days or not any(r["ReportType"]=="月报" for r in records):
                        notes.append("部分周期未返回应报人员，请核对是否免报或名单尚未维护。")
                        report_status = detail_status = "已核名单覆盖的周期，其余周期待核"
            if len(evidence["汇报来源记录"]) > len(records):
                report_status += " · 部分人员待核"
                detail_status += " · 部分人员待核"
        except connection.SourceUnavailable as exc:
            notes.append(str(exc))
            report_status = detail_status = "汇报来源或人员归属待核"
        if (mode=="periods" and not event_result_valid and profile.get("exceptions")
                and not selection.get("as_of") and o["month_range"]==(o["first"],o["month_due"])):
            try:
                published = queries.published_exceptions(db,profile,scope,o)
                evidence["已发布汇报异常"] = published
                if published:
                    reports,report_detail,usable = _usable_reports(published,"published",o,notes,cancelled)
                    if usable:
                        records,mode,event_result_valid = usable,"published",True
                        report_status = detail_status = "原始提交或名单待核，采用同期间已发布逐期异常"
            except connection.SourceUnavailable as exc:
                notes.append("已发布逐期异常未能补充。"+str(exc))
        if mode!="history" and default_periods:
            try:
                history = queries.history(db,scope,o)
                evidence["历史汇报次数"] = history
                if history:
                    imported,_,history = _usable_reports(history,"history",o,notes,cancelled)
                    if event_result_valid:
                        evidence["汇报次数对照"] = _compare_history(records,history)
                        gaps = sum(r["核验状态"]!="一致" for r in evidence["汇报次数对照"])
                        if gaps:
                            notes.append(f"逐期来源与历史汇总有 {gaps} 个不同或单侧人员键，详见汇报次数对照。")
                    elif history:
                        reports = imported
                        counts["history_fallback"] = True
                        report_status = "逐期来源待核，已列出同期已入账的四项次数"
                        detail_status = "逐期来源待核，仅取得历史次数"
            except connection.SourceUnavailable as exc:
                notes.append("历史次数未能辅助核验。"+str(exc))
        if mode=="history":
            notes.append("历史四项次数无法还原缺交周期和实际提交时间。")
        o["report_source"] = {"history":"dbo.Hxr_tWeeklMonthlyReport", "published":profile.get("exceptions"),
                              "periods":f'{profile.get("roster") or ""} ＋ {profile.get("submissions") or ""}'}[mode]
        # Native monthly balance is an independent cross-check, not a per-occurrence opening ledger.
        try:
            evidence["调休月额度候选"] = queries.quota(db,scope,o)
        except connection.SourceUnavailable as exc:
            notes.append("月额度候选未就绪。"+str(exc))
    progress(4,"正在写入成品与内网核验明细")
    dest = Path(output_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".hr-direct-",dir=str(dest)))
    bundle = dest / ("直连_"+o["month"]+"_"+uuid4().hex[:10])
    try:
        title = o["month"]+" "
        statuses = {"考勤统计":title+"考勤统计 · "+attendance_status,
                    "考勤异常明细":attendance_status if not att else "本期已核考勤无异常" if not att_detail else "按所选来源的业务日期和记录编号追溯。",
                    "周月报统计":title+"周月报统计 · "+report_status,
                    "周月报异常明细":detail_status if not report_detail else detail_status+" · 按应报周期追溯。"}
        with tempfile.TemporaryDirectory(dir=str(stage)) as tmp:
            people = [att[k] for k in sorted(att,key=lambda k:staff_order.get(k,len(staff_order)))] if staff_order else list(att.values())
            excel._write_output_workbook(stage/excel.OUTPUT_FILENAME,people,att_detail,[],[],reports,report_detail,
                Path(tmp),o["week_range"],o["month_range"],o.get("out",False),o.get("trip",False),
                cancelled, o["remark_unit"],o["month"] if balance_ready and o["opening_mode"]!="zero" else None,
                o["month"],statuses, provisional_balance=not balance_ready, environment_key=o["environment_key"])
        check_file = "直连核验.xlsx"
        differences = write_validation(stage/check_file,stage/excel.OUTPUT_FILENAME,baseline_file,o,env,
                                       statuses,notes,evidence,cancelled)
        excel._check_cancelled(cancelled)
        stage.rename(bundle)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return dict(counts, output_file=str(bundle/excel.OUTPUT_FILENAME), validation_file=str(bundle/check_file),
                attendance_person_count=len(att) if counts.get("attendance_source_count") is not None else None,
                attendance_exception_count=len(att_detail) if att else None,
                report_person_count=len(reports) if event_result_valid or counts.get("history_fallback") else None,
                report_exception_count=(len(report_detail) if mode!="history" and event_result_valid
                                        and "待核" not in detail_status and "待截止" not in detail_status else None),
                database_status=statuses, comparison_differences=differences, warnings=notes)

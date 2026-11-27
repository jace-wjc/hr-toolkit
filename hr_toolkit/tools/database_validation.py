"""Internal-only evidence workbook and optional same-batch Excel reconciliation."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.formula.translate import Translator, TranslatorError
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from hr_toolkit.tools.data_statistics import _check_cancelled
from hr_toolkit.attendance_db_queries import AUDIT_FIELDS


_KEYS = {"考勤统计":("公司","部门（片区）","姓名"), "周月报统计":("公司","部门（片区）","姓名"),
         "考勤异常明细":("部门（片区）","姓名","日期","异常类型"),
         "周月报异常明细":("部门（片区）","姓名","类型","周期","异常类型")}
_RAW = {"工号":"PersonNo","姓名":"UserName","单位名称":"CompanyName","部门名称":"DepartName",
        "日期":"work_day","应出勤小时数":"ShouldHour","实出勤小时数":"ActualHour",
        "应出勤天数":"wantDays","实出勤天数":"AttendDays","漏打卡次数":"NoCardNum",
        "迟到次数":"BeLateNum","早退次数":"LeaveEarlyNum","迟到分钟数":"BeLateMinute","早退分钟数":"LeaveEarlyMinute",
        "旷工天数":"raw_absence","事假":"MatterLeave","事假天数":"MatterLeave","病假天数":"SickLeave",
        "婚假":"MarryLeave","产假天数":"BirthLeave","陪护假":"AccompanyLeave","丧假":"LoseLeave",
        "探亲假":"HomeLeave","工伤":"InJuryLeave","年假天数":"YearLeave","调休":"SupplyHour",
        "调休天数":"SupplyHour","加班计调休时长":"OverToRestHire","加班计调休天数":"OverToRestDay",
        "外出":"WorkOut","工作日出差":"TripOut","计划上下班时间":"PlanWorkTime","当日刷卡记录":"CardRecord",
        "缺卡记录":"MissingCardRecord","应出勤时长":"ShouldHour","实出勤时长":"ActualHour","出差天数":"TripOut",
        "外勤天数":"WorkOut","薪资是否引用":"IsWagequote","婚假天数":"MarryLeave","丧假天数":"LoseLeave",
        "探亲假天数":"HomeLeave","工伤假天数":"InJuryLeave","岗位":"PostName",**AUDIT_FIELDS}


def _append(ws, values, header=False):
    cells = []
    for value in values:
        cell = WriteOnlyCell(ws,value=value)
        if isinstance(value,str):
            cell.data_type = "s"
        if header:
            cell.font = Font(bold=True,color="FFFFFF")
            cell.fill = PatternFill("solid",fgColor="426456")
        cells.append(cell)
    ws.append(cells)


def _sheet(book, title, headers):
    ws = book.create_sheet(title)
    ws.freeze_panes = "A2"
    for i,head in enumerate(headers,1):
        ws.column_dimensions[get_column_letter(i)].width = max(16,min(45,len(head)*2+3))
    _append(ws,headers,True)
    return ws


def _value(value):
    if isinstance(value,datetime):
        return value.date().isoformat() if value.time()==datetime.min.time() else value.isoformat(sep=" ")
    if isinstance(value,date):
        return value.isoformat()
    if isinstance(value,(int,float,Decimal)) and not isinstance(value,bool):
        return str(Decimal(str(value)).normalize()) if value else "0"
    return None if value is None else str(value)


def _result_rows(ws, cancelled):
    header = 1 if ws.title.endswith("明细") else 2
    rows = ws.iter_rows(min_row=header)
    columns = [c.value for c in next(rows)]
    records = defaultdict(list)
    for i,row in enumerate(rows):
        if i%256==0:
            _check_cancelled(cancelled)
        if not isinstance(row[0].value,(int,float)):
            continue
        values = {}
        for head,cell in zip(columns,row):
            if not head or head=="序号":
                continue
            value = cell.value
            if cell.data_type=="f":
                # Ignore changes to physical row numbers caused by sorting.
                try:
                    value = Translator(value,origin=cell.coordinate).translate_formula(cell.column_letter+"3")
                except TranslatorError:
                    pass
            values[head] = _value(value)
        records[tuple(values.get(k) for k in _KEYS[ws.title])].append(values)
    return [c for c in columns if c],records


def _differences(title, left, right, emit, cancelled):
    for i,key in enumerate(sorted(left.keys() | right.keys(),key=str)):
        if i%256==0:
            _check_cancelled(cancelled)
        historic, current = list(left.get(key,())),list(right.get(key,()))
        business_key = " / ".join("" if x is None else str(x) for x in key)
        # Match identical duplicates first. A changed order is not a missing business row.
        for row in historic[:]:
            if row in current:
                historic.remove(row)
                current.remove(row)
        for a,b in zip(historic,current):
            for field in sorted(a.keys() & b.keys()):
                if a[field]!=b[field]:
                    category = "来源标识" if field in ("来源行","来源文件") else "字段差异"
                    emit(title,category,business_key,field,a[field],b[field])
        for _ in range(len(historic)-len(current)):
            emit(title,"仅历史",business_key,"","","")
        for _ in range(len(current)-len(historic)):
            emit(title,"仅直连",business_key,"","","")


def _raw_compare(book, raw, o, emit, cancelled):
    keys = ["工号","日期"] if o["grain"]=="day" else ["工号"]
    matches = []
    for ws in book:
        iterator = ws.values
        for _ in range(30):
            line = next(iterator,())
            columns = [str(x or "").strip() for x in line]
            if all(k in columns for k in keys) and "姓名" in columns and ("日期" in columns)==(o["grain"]=="day"):
                break
        else:
            continue
        matches.append((ws.title,columns,iterator))
    if not matches:
        raise ValueError("未识别为四张成品表或与所选日／月来源相符的原始考勤导出。")
    if not raw:
        emit("原始考勤","直连考勤无可比记录","","","","")
        return
    # Only compare columns common to all matching tabs, then compare their combined row set once.
    available = {n:_RAW[n] for n in matches[0][1] if n in _RAW and _RAW[n] in raw[0]
                 and all(n in cols for _,cols,_ in matches)}
    def normalized(name,value):
        if value is None:
            return None
        if name=="日期" and isinstance(value,str):
            try:
                return datetime.fromisoformat(value.strip().replace("/","-")).date().isoformat()
            except ValueError:
                pass
        if name=="薪资是否引用":
            flag = str(value).strip().lower()
            if flag in {"true","是","已引用","1","1.0"}:
                return "1"
            if flag in {"false","否","未引用","0","0.0"}:
                return "0"
        return str(value).strip() if name=="工号" else _value(value)
    left,right = defaultdict(list),defaultdict(list)
    for _,columns,iterator in matches:
        for i,line in enumerate(iterator):
            if i%256==0:
                _check_cancelled(cancelled)
            vals = dict(zip(columns,line))
            if not vals.get("姓名"):
                continue
            row = {name:normalized(name,vals.get(name)) for name in available}
            left[tuple(row[name] for name in keys)].append(row)
    for source in raw:
        row = {name:normalized(name,source[field]) for name,field in available.items()}
        right[tuple(row[name] for name in keys)].append(row)
    _differences("原始考勤",left,right,emit,cancelled)
    return "、".join(available)+"（工作表 "+"、".join(name for name,_,_ in matches)+"）"


def write_validation(path, product, baseline, o, env, statuses, notes, evidence, cancelled):
    book = Workbook(write_only=True)
    desc = _sheet(book,"核验说明",["核验项","本批结果"])
    desc.column_dimensions["B"].width = 88
    for label,value in [("连接名",o.get("connection_name","")),("环境",env["dbname"]),("数据库时间",env["observed"]),("兼容级别",env["compat"]),
                        ("统计月份",o["month"]),("单位／部门",o["company"]+" / "+("全部部门" if o.get("all_departments") else o["dept"])),
                        ("含下级",str(bool(o.get("children")))),("考勤来源",o["attendance_source"]),
                        ("组织目录",o["directory"]),("汇报来源",o["report_source"]),
                        ("实际考勤起止",str(o["start"])+" ～ "+str(o["end"]) if o["grain"]=="day" else o["month"]),
                        ("确认筛选／薪资引用",o["confirm"]+" / "+(o["wage"] if o["grain"]=="month" else "不适用")),
                        ("单位模式／原生调休单位",o["units"]+" / "+o["rest_unit"]),
                        ("本批默认日工时／有效月数",f'{o["hours"]} / {o["valid_months"]}'),
                        ("周报截止范围"," ～ ".join(map(str,o["week_range"]))),("月报提交范围"," ～ ".join(map(str,o["month_range"]))),
                        ("逐份提交截至",o["as_of"]),*statuses.items()]:
        _append(desc,(label,value))
    for note in notes:
        _append(desc,("说明",note))
    for title,rows in evidence.items():
        _append(desc,(title+"行数",len(rows)))
        if not rows:
            continue
        headers = list(rows[0])
        ws = _sheet(book,title,headers)
        for i,r in enumerate(rows):
            if i%256==0:
                _check_cancelled(cancelled)
            if i and i%1048575==0:
                ws = _sheet(book,title+str(i//1048575+1),headers)
            _append(ws,(r[k] for k in headers))
    n = None
    if baseline:
        diffs = _sheet(book,"同批差异",["工作表","类别","人员或业务键","字段","历史值","直连值"])
        n = 0
        def emit(*values):
            nonlocal n,diffs
            if n and n%1048575==0:
                diffs=_sheet(book,"同批差异"+str(n//1048575+1),["工作表","类别","人员或业务键","字段","历史值","直连值"])
            _append(diffs,values)
            n += 1
        from contextlib import ExitStack, closing
        from zipfile import BadZipFile
        from openpyxl.utils.exceptions import InvalidFileException
        try:
            with ExitStack() as stack:
                old=stack.enter_context(closing(load_workbook(baseline,read_only=True,data_only=False)))
                properties = {item.name:item.value for item in old.custom_doc_props}
                if properties.get("HRToolkitReportEnvironment") not in (None,o["environment_key"]):
                    raise ValueError("对照表来自另一条环境连接，请换用本环境文件。")
                if properties.get("HRToolkitAttendancePeriod") not in (None,o["month"]):
                    raise ValueError("对照表标注的考勤月份与本批不同。")
                is_product = False
                for name, keys in _KEYS.items():
                    if name in old.sheetnames:
                        line = 1 if name.endswith("明细") else 2
                        header = next(old[name].iter_rows(min_row=line,max_row=line,values_only=True), ())
                        if "序号" in header and all(k in header for k in keys):
                            is_product = True
                            break
                if is_product:
                    new=stack.enter_context(closing(load_workbook(product,read_only=True,data_only=False)))
                    for name in _KEYS:
                        if name not in old.sheetnames:
                            emit(name,"历史缺表","","","","")
                            continue
                        a,la=_result_rows(old[name],cancelled)
                        b,lb=_result_rows(new[name],cancelled)
                        if a!=b:
                            emit(name,"表头／顺序","",""," / ".join(a)," / ".join(b))
                        _differences(name,la,lb,emit,cancelled)
                    _append(desc,("比对范围","业务数据行、表头和余额公式。来源标识单列，公式比对表达式。模板页脚及 Excel 缓存值由人事复核。"))
                else:
                    fields=_raw_compare(old,evidence.get("考勤原始与换算",[]),o,emit,cancelled)
                    _append(desc,("原始考勤对照列",fields or "无可比行"))
                if not properties.get("HRToolkitReportEnvironment"):
                    _append(desc,("对照文件环境","原文件没有直连环境标识，请按实际导出环境确认。"))
            _append(desc,("差异条目数",n))
        except (OSError,ValueError,BadZipFile,InvalidFileException) as exc:
            if isinstance(exc,InterruptedError):
                raise
            n=None
            notes.append("对照文件未完成比较："+str(exc))
            _append(desc,("对照待核",notes[-1]))
    book.save(path)
    return n

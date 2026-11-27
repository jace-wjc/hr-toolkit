from __future__ import annotations

import math
import json
import re
import shutil
from contextlib import ExitStack
from hr_toolkit.common.run_temp import temporary_directory
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable

from openpyxl import load_workbook
from openpyxl.comments import Comment
from openpyxl.packaging.custom import StringProperty
from hr_toolkit.common.template_mapping import (
    file_template_source, template_source, source_identity,
    template_tool, choose_sheet, map_sheet, assigned_role, active,
    request_selection, ignored_sheet, request_sheet_selection, current_sheet_choices, unused_sheet_notices, TemplateSelectionRequired,
)
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import from_excel
from openpyxl.worksheet.worksheet import Worksheet

from hr_toolkit.common.resources import open_template_resource
from hr_toolkit.common.excel import (
    SheetGrid,
    apply_row_snapshot,
    cached_style_id,
    cell_text as _cell_text,
    insert_cols,
    insert_rows,
    set_style_ids,
    snapshot_row,
)
from hr_toolkit.common.excel_compat import ensure_xlsx_workbook, is_supported_excel_file
from hr_toolkit.common.inputs import (
    extract_archive_excel_files,
    is_supported_archive_file,
    normalize_input_paths,
)


TOOL_NAME = "需求2-考勤周月报统计"
TEMPLATE_RESOURCE = "data_statistics_template.xlsx"
OUTPUT_FILENAME = "考勤周月报汇总表.xlsx"
STANDARD_HOURS_PER_DAY = 7
DEFAULT_COMPANY = "总部"

# 考勤统计表中加班/调休及其备注的展示单位
REMARK_UNIT_DAY = "day"
REMARK_UNIT_HOUR = "hour"
_VALID_REMARK_UNITS = (REMARK_UNIT_DAY, REMARK_UNIT_HOUR)
_ATTENDANCE_PERIOD_PROPERTY = "HRToolkitAttendancePeriod"
_ATTENDANCE_RULES_PROPERTY = "HRToolkitAttendanceOvertimeRules"
_OVERTIME_REVIEW_PREFIX = "【加班调休待核对】"


class AttendanceOvertimeRules:
    """Explicit defaults and person exceptions; company names do not identify a work location."""

    def __init__(self, valid_months=3, hours_per_day=7, overrides=None):
        self.default = self._validated(valid_months, hours_per_day)
        self.person_rules = {}
        self.overrides = {}
        self.matches = {}
        if overrides is not None and not isinstance(overrides, list):
            raise ValueError("人员例外规则格式有误，请重新设置。")
        for item in overrides or []:
            if not isinstance(item, dict):
                raise ValueError("人员例外规则格式有误，请重新设置。")
            people = {name.strip() for name in re.split(r"[,，、;；\n]+", str(item.get("people") or "")) if name.strip()}
            if not people:
                raise ValueError("请填写例外规则的人员姓名，或删除不用的规则。")
            rule = self._validated(item.get("valid_months"), item.get("hours_per_day"))
            for name in people:
                if name in self.overrides:
                    raise ValueError(f"{name} 设置了多条例外规则，请只保留一条。")
                self.overrides[name] = rule
                self.matches[name] = set()

    @staticmethod
    def _validated(months, hours):
        try:
            if isinstance(months, bool) or isinstance(hours, bool):
                raise ValueError
            months, hours = float(months), float(hours)
            if months not in {3, 6, 12} or hours not in {7, 8}:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("加班有效期请选择 3、6 或 12 个月，每天工时请选择 7 或 8 小时。")
        return int(months), int(hours)

    def for_person(self, key):
        tokens = {key[2], "/".join(key)} & self.overrides.keys()
        if len(tokens) > 1:
            raise ValueError(f"{' / '.join(key)} 匹配了多条例外规则，请只保留一条。")
        if not tokens:
            return self.person_rules.get(key, self.default)
        token = next(iter(tokens))
        self.matches[token].add(key)
        if len(self.matches[token]) > 1:
            raise ValueError(f"例外规则中的“{token}”重名，请按“公司/部门/姓名”指定人员。")
        return self.overrides[token]

    def unused_warnings(self):
        return [f"加班调休例外规则中的“{name}”未匹配本次人员，请核对姓名。"
                for name, matches in self.matches.items() if not matches]


@dataclass
class AttendanceSourceRow:
    source_file: str
    source_row: int
    name: str
    company: str
    department: str
    day: date
    personal_leave_days: float = 0.0
    sick_leave_days: float = 0.0
    paid_leave_days: float = 0.0
    paid_leave_details: dict[str, float] = field(default_factory=dict)
    rest_days: float = 0.0
    overtime_days: float = 0.0
    # 与 rest_days/overtime_days 来自同一单元格，换算为小时后的数值，
    # 供"按小时"统计与备注展示使用（避免从天数反算引入舍入误差）
    rest_hours: float = 0.0
    overtime_hours: float = 0.0
    absence_days: float = 0.0
    late_count: int = 0
    early_count: int = 0
    late_minutes: float = 0.0
    early_minutes: float = 0.0
    out_minutes: float = 0.0
    workday_business_trip_days: float = 0.0
    missing_punch_count: int = 0
    expected_hours: float = 0.0
    actual_hours: float = 0.0
    plan_time: str = ""
    punch_record: str = ""
    missing_record: str = ""
    remark: str = ""
    # 汇总格式的源表（无日期列）会被标记为 True；day 字段此时是"该月1号"占位
    is_summary_row: bool = False
    rest_input_value: float | None = None
    overtime_input_value: float | None = None
    overtime_valid_months: int = 3
    hours_per_day: int = STANDARD_HOURS_PER_DAY
    source_company: str = ""
    work_location: str = ""
    source_sheet: str = ""
    source_identity: str = ""


@dataclass
class AttendancePersonSummary:
    company: str
    department: str
    name: str
    personal_leave_days: float = 0.0
    sick_leave_days: float = 0.0
    paid_leave_days: float = 0.0
    rest_days: float = 0.0
    month_overtime_days: dict[int, float] = field(default_factory=dict)
    absence_days: float = 0.0
    late_early_count: int = 0
    late_minutes: float = 0.0
    early_minutes: float = 0.0
    out_minutes: float = 0.0
    workday_business_trip_days: float = 0.0
    missing_punch_count: int = 0
    remarks: list[str] = field(default_factory=list)
    rest_hours: float = 0.0
    month_overtime_hours: dict[int, float] = field(default_factory=dict)
    # Only historical carryover uses year/month keys; ordinary multi-month statistics retain their layout.
    period_overtime_hours: dict[tuple[int, int], float] | None = None
    overtime_valid_months: int = 3
    hours_per_day: int = STANDARD_HOURS_PER_DAY
    overtime_review_notes: list[str] = field(default_factory=list)
    work_location: str = ""


@dataclass
class AttendanceException:
    name: str
    department: str
    day: date
    exception_type: str
    value: str
    remark: str
    source_file: str
    source_row: int
    # 汇总表行：day 字段是占位（该月1号），展示时改为"—"
    is_summary_row: bool = False


@dataclass
class ReportRecord:
    report_type: str
    report_no: str
    report_time: datetime
    name: str
    company: str
    department: str
    source_file: str
    source_row: int


@dataclass
class ExpectedReporter:
    name: str
    company: str = DEFAULT_COMPANY
    department: str = "未填写"
    source_file: str = ""
    source_row: int | None = None


@dataclass
class ReportPersonSummary:
    company: str
    department: str
    name: str
    missing_weekly_count: int = 0
    late_weekly_count: int = 0
    missing_monthly_count: int = 0
    late_monthly_count: int = 0
    remarks: list[str] = field(default_factory=list)


@dataclass
class ReportException:
    name: str
    department: str
    report_type: str
    period: str
    exception_type: str
    due_time: datetime
    report_time: datetime | None
    source_file: str = ""
    source_row: int | None = None


@dataclass
class DataStatisticsResult:
    input_dir: Path
    output_dir: Path
    output_file: Path | None = None
    dry_run: bool = False
    source_files: list[str] = field(default_factory=list)
    attendance_source_count: int = 0
    attendance_person_count: int = 0
    attendance_exception_count: int = 0
    weekly_record_count: int = 0
    monthly_record_count: int = 0
    report_person_count: int = 0
    report_exception_count: int = 0
    expected_reporter_count: int = 0
    report_staff_path: Path | None = None
    week_range_start: date | None = None
    week_range_end: date | None = None
    month_range_start: date | None = None
    month_range_end: date | None = None
    remark_unit: str = REMARK_UNIT_DAY
    warnings: list[str] = field(default_factory=list)
    existing_summary_path: Path | None = None
    attendance_rule_summary: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": TOOL_NAME,
            "input_dir": str(self.input_dir),
            "output_dir": str(self.output_dir),
            "output_file": None if self.output_file is None else str(self.output_file),
            "dry_run": self.dry_run,
            "source_files": self.source_files,
            "source_file_count": len(self.source_files),
            "attendance_source_count": self.attendance_source_count,
            "attendance_person_count": self.attendance_person_count,
            "attendance_exception_count": self.attendance_exception_count,
            "weekly_record_count": self.weekly_record_count,
            "monthly_record_count": self.monthly_record_count,
            "report_person_count": self.report_person_count,
            "report_exception_count": self.report_exception_count,
            "expected_reporter_count": self.expected_reporter_count,
            "report_staff_path": None if self.report_staff_path is None else str(self.report_staff_path),
            **({"existing_summary_path": str(self.existing_summary_path)} if self.existing_summary_path else {}),
            "week_range_start": None if self.week_range_start is None else self.week_range_start.isoformat(),
            "week_range_end": None if self.week_range_end is None else self.week_range_end.isoformat(),
            "month_range_start": None if self.month_range_start is None else self.month_range_start.isoformat(),
            "month_range_end": None if self.month_range_end is None else self.month_range_end.isoformat(),
            "remark_unit": self.remark_unit,
            "warnings": self.warnings,
            "attendance_rule_summary": self.attendance_rule_summary,
        }


@template_tool("data_statistics")
def generate_data_statistics_reports(
    input_path: str | Path | list[str | Path],
    output_dir: str | Path,
    *,
    report_staff_path: str | Path | None = None,
    existing_summary_path: str | Path | None = None,
    history_period: str | None = None,
    history_rest_mode: str | None = None,
    history_deducted_people: str = "",
    overtime_valid_months: int = 3,
    overtime_hours_per_day: int = STANDARD_HOURS_PER_DAY,
    overtime_rule_overrides: list[dict[str, Any]] | None = None,
    attendance_auto_rules: bool = False,
    attendance_rules_config: dict[str, Any] | None = None,
    attendance_review_rules: bool = False,
    week_start: date | str | None = None,
    week_end: date | str | None = None,
    month_start: date | str | None = None,
    month_end: date | str | None = None,
    remark_unit: str = REMARK_UNIT_DAY,
    include_business_trip: bool = False,
    include_workday_business_trip: bool = False,
    dry_run: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> DataStatisticsResult:
    _check_cancelled(cancelled)
    if remark_unit not in _VALID_REMARK_UNITS:
        raise ValueError("加班/调休单位只支持 day（按天）或 hour（按小时）。")
    overtime_rules = AttendanceOvertimeRules(overtime_valid_months, overtime_hours_per_day, overtime_rule_overrides)
    input_paths = _normalize_input_paths(input_path)
    display_input = input_paths[0] if len(input_paths) == 1 else input_paths[0].parent
    output = Path(output_dir).expanduser().resolve()
    staff_path = Path(report_staff_path).expanduser().resolve() if report_staff_path else None
    history_path = Path(existing_summary_path).expanduser().resolve() if existing_summary_path else None
    week_range = resolve_week_range(week_start, week_end)
    month_range = resolve_month_range(month_start, month_end)
    warnings: list[str] = []

    if history_path is not None:
        if not history_path.is_file() or history_path.suffix.lower() not in {".xlsx", ".xls"}:
            raise ValueError("历史考勤汇总不存在或格式不支持，请选择 .xlsx 或 .xls 考勤汇总表。")
        if history_path == output / OUTPUT_FILENAME:
            raise ValueError("结果位置与历史考勤汇总相同，请更换结果目录，避免覆盖原表。")

    for path in input_paths:
        _check_cancelled(cancelled)
        if not path.exists():
            raise FileNotFoundError(f"考勤、周报、月报文件、压缩包或文件夹不存在：{path}")
    if staff_path is not None:
        if not staff_path.exists() or not staff_path.is_file():
            raise FileNotFoundError(f"应汇报人员名单不存在：{staff_path}")
        if staff_path.suffix.lower() not in {".xlsx", ".xls"}:
            raise ValueError("应汇报人员名单只支持 .xlsx 或 .xls 文件。")

    with temporary_directory(prefix="hr_data_statistics_") as temp_root:
        temp_dir = Path(temp_root)
        files = _find_source_files(input_paths, temp_dir, warnings, excluded_path=history_path)
        _check_cancelled(cancelled)
        if not files:
            raise ValueError("未找到 .xlsx 或 .xls 数据文件。")
        expected_reporters = _read_expected_reporters(staff_path, temp_dir, warnings) if staff_path else []

        attendance_rows: list[AttendanceSourceRow] = []
        weekly_records: list[ReportRecord] = []
        monthly_records: list[ReportRecord] = []
        used_files: list[str] = []
        for file_path in files:
            _check_cancelled(cancelled)
            file_attendance, file_weekly, file_monthly = _read_statistics_file(file_path, warnings)
            if file_attendance or file_weekly or file_monthly:
                used_files.append(str(file_path))
            attendance_rows.extend(file_attendance)
            for row in file_attendance:
                row.source_identity = source_identity(file_path)
            weekly_records.extend(file_weekly)
            monthly_records.extend(file_monthly)

        if not attendance_rows and not weekly_records and not monthly_records:
            message = "未识别到考勤结果、周报记录或月报记录，请确认文件格式。"
            if warnings:
                message += "\n诊断信息：\n- " + "\n- ".join(warnings[-5:])
            raise ValueError(message)

        _check_cancelled(cancelled)
        history_assignments, rule_summary = {}, []
        if attendance_review_rules and not attendance_rows:
            raise ValueError("未找到考勤数据，周月报无需分配加班规则。")
        if attendance_auto_rules and attendance_rows:
            history_assignments, rule_summary = _prepare_attendance_rule_assignments(
                attendance_rows, history_path, temp_dir, overtime_rules, attendance_rules_config,
                review=attendance_review_rules,
                expected_names={person.name for person in expected_reporters} if staff_path else None,
                cancelled=cancelled,
            )
        for row in attendance_rows:
            row.overtime_valid_months, row.hours_per_day = overtime_rules.for_person((row.company, row.department, row.name))
            if row.hours_per_day != STANDARD_HOURS_PER_DAY:
                if row.rest_input_value is not None:
                    row.rest_days = _to_days(row.rest_input_value, row.hours_per_day)
                    row.rest_hours = _to_hours(row.rest_input_value, row.hours_per_day)
                if row.overtime_input_value is not None:
                    row.overtime_days = _to_days(row.overtime_input_value, row.hours_per_day)
                    row.overtime_hours = _to_hours(row.overtime_input_value, row.hours_per_day)
        attendance_summaries, attendance_exceptions = _summarize_attendance(
            attendance_rows,
            remark_unit,
            include_business_trip,
            include_workday_business_trip,
        )
        report_summaries, report_exceptions, report_warnings = _summarize_reports(
            weekly_records,
            monthly_records,
            expected_reporters,
            week_range=week_range,
            month_range=month_range,
        )
        warnings.extend(report_warnings)

        attendance_history_period = None
        if history_path is not None:
            attendance_history_period = _carry_forward_attendance_overtime(
                attendance_summaries, attendance_rows, history_path, temp_dir, warnings,
                expected_names={person.name for person in expected_reporters} if staff_path else None,
                history_period=history_period, rest_mode=history_rest_mode,
                deducted_people=history_deducted_people,
                overtime_rules=overtime_rules,
                history_assignments=history_assignments,
                cancelled=cancelled,
            )
        warnings.extend(overtime_rules.unused_warnings())

        if staff_path is not None:
            # 保留原始记录推断周期及个人统计，仅统一限定汇总和明细的人员范围。
            # 已上传但未识别出人员的名单也不回退为统计所有人。
            expected_names = {reporter.name for reporter in expected_reporters}
            attendance_summaries = [item for item in attendance_summaries if item.name in expected_names]
            attendance_exceptions = [item for item in attendance_exceptions if item.name in expected_names]
            report_summaries = [item for item in report_summaries if item.name in expected_names]
            report_exceptions = [item for item in report_exceptions if item.name in expected_names]

        result = DataStatisticsResult(
            input_dir=display_input,
            output_dir=output,
            dry_run=dry_run,
            source_files=used_files,
            attendance_source_count=len(attendance_rows),
            attendance_person_count=len(attendance_summaries),
            attendance_exception_count=len(attendance_exceptions),
            weekly_record_count=len(weekly_records),
            monthly_record_count=len(monthly_records),
            report_person_count=len(report_summaries),
            report_exception_count=len(report_exceptions),
            expected_reporter_count=len(expected_reporters),
            report_staff_path=staff_path,
            existing_summary_path=history_path,
            week_range_start=None if week_range is None else week_range[0],
            week_range_end=None if week_range is None else week_range[1],
            month_range_start=None if month_range is None else month_range[0],
            month_range_end=None if month_range is None else month_range[1],
            remark_unit=remark_unit,
            warnings=warnings,
            attendance_rule_summary=rule_summary,
        )
        if dry_run:
            return result

        _check_cancelled(cancelled)
        output.mkdir(parents=True, exist_ok=True)
        output_file = output / OUTPUT_FILENAME
        _order_attendance_for_output(attendance_summaries, attendance_exceptions, expected_reporters)
        _write_output_workbook(
            output_file,
            attendance_summaries,
            attendance_exceptions,
            weekly_records,
            monthly_records,
            report_summaries,
            report_exceptions,
            temp_dir,
            week_range=week_range,
            month_range=month_range,
            include_business_trip=include_business_trip,
            include_workday_business_trip=include_workday_business_trip,
            remark_unit=remark_unit,
            attendance_history_period=attendance_history_period,
            attendance_period=(f"{attendance_rows[0].day.year:04d}-{attendance_rows[0].day.month:02d}"
                               if attendance_rows and len({(row.day.year, row.day.month) for row in attendance_rows}) == 1 else None),
            cancelled=cancelled,
        )
        result.output_file = output_file
        return result


def _order_attendance_for_output(
    summaries: list[AttendancePersonSummary],
    exceptions: list[AttendanceException],
    expected_reporters: list[ExpectedReporter],
) -> None:
    """Change presentation order only; keep unmatched rows and per-person order."""
    if not expected_reporters:
        return
    ranks: dict[str, int] = {}
    for reporter in expected_reporters:
        ranks.setdefault(reporter.name, len(ranks))
    unmatched = len(ranks)
    summaries.sort(key=lambda item: ranks.get(item.name, unmatched))
    exceptions.sort(key=lambda item: ranks.get(item.name, unmatched))


def _check_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise RuntimeError("本次处理已停止。")


def _deduct_history_rest_hours(
    overtime_by_month: dict, rest_hours: float,
) -> tuple[dict, float]:
    """Return monthly balances and any shortfall without deciding how to carry debt.

    Inputs must be remaining overtime and rest that has NOT been deducted yet.
    The caller must establish that state before applying this calculation.
    """
    if not math.isfinite(rest_hours) or rest_hours < 0:
        raise ValueError("待抵扣调休必须是非负的有效小时数。")
    balances = dict(overtime_by_month)
    for month, hours in balances.items():
        valid_month = (month in range(1, 13) if isinstance(month, int) else
                       isinstance(month, tuple) and len(month) == 2
                       and isinstance(month[0], int) and 2000 <= month[0] < 2100 and month[1] in range(1, 13))
        if not valid_month or not math.isfinite(hours) or hours < 0:
            raise ValueError("历史各月加班余额必须是非负的有效小时数。")
    remaining = rest_hours
    for month in sorted(balances):
        if remaining <= 0:
            break
        deduction = min(balances[month], remaining)
        balances[month] = round(balances[month] - deduction, 10)
        remaining = round(remaining - deduction, 10)
    return balances, remaining


def _history_number(raw: Any, cached: Any, address: str) -> float:
    if isinstance(raw, str) and raw.startswith("=") and cached is None:
        raise ValueError(f"历史汇总 {address} 的公式无计算结果，请用 Excel 重新计算并保存。")
    if cached is None or (isinstance(cached, str) and not cached.strip()):
        return 0.0
    try:
        number = float(str(cached).replace(",", "").strip())
        if not math.isfinite(number) or isinstance(cached, bool):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(f"历史汇总 {address} 不是有效数字，请先核对。") from None
    if number < 0:
        raise ValueError(f"历史汇总 {address} 为负数，请核对加班或调休数据。")
    return number


def _history_period_value(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(20\d{2})-(0?[1-9]|1[0-2])", value.strip())
    if not match:
        raise ValueError("历史汇总月份请填写为年月，例如 2026-07。")
    return int(match.group(1)), int(match.group(2))


def _resolve_history_period(workbook, supplied: str | None, title: str, filename: str, current_year: int) -> tuple[int, int]:
    recorded = next((item.value for item in workbook.custom_doc_props if item.name == _ATTENDANCE_PERIOD_PROPERTY), None)
    # A month-only title must not hide the explicit year in the filename when carrying across New Year.
    months = set()
    years = set()
    for text in (title, filename):
        months.update(int(value) for value in re.findall(r"(?<!\d)(0?[1-9]|1[0-2])月份?考勤", text))
        years.update(int(value) for value in re.findall(r"(?<!\d)(20\d{2})(?!\d)", text))
    if len(years) > 1 or len(months) > 1:
        raise ValueError("历史汇总表题与文件名的年月不一致，请核对所选文件。")
    selected = _history_period_value(supplied) if supplied else (_history_period_value(str(recorded)) if recorded else None)
    if selected:
        if supplied and recorded and selected != _history_period_value(str(recorded)):
            raise ValueError("填写的历史汇总月份与工具记录不一致，请核对所选文件。")
        if (years and selected[0] not in years) or (months and selected[1] not in months):
            raise ValueError("填写的历史汇总月份与表题或文件名不一致，请核对所选文件。")
        return selected
    if len(months) == 1:
        return next(iter(years), current_year), next(iter(months))
    raise ValueError("无法确认旧表统计月份，请填写“历史汇总月份”，例如 2026-07；不要按最后一列的月份填写。")


def _period_number(period: tuple[int, int]) -> int:
    return period[0] * 12 + period[1] - 1


def _period_from_number(value: int) -> tuple[int, int]:
    year, month = divmod(value, 12)
    return year, month + 1


def _overtime_header(value):
    return re.fullmatch(r"(?:(20\d{2})年)?(\d{1,2})月份加班(天数|小时数)", re.sub(r"\s+", "", str(value or "")))


def _history_headers(ws):
    for row_index, row in enumerate(ws.iter_rows(min_row=1, max_row=30, max_col=min(ws.max_column or 1, 512), values_only=True), 1):
        positions = {_cell_text(value): index for index, value in enumerate(row) if _cell_text(value)}
        if {"公司", "部门（片区）", "姓名"}.issubset(positions):
            return row_index, row, positions
    raise ValueError("历史考勤汇总缺少公司、部门（片区）或姓名列，请核对所选工作表。")


def _select_history_sheet(workbook, filename):
    candidates = []
    for sheet in workbook.worksheets:
        try:
            _, headers, _ = _history_headers(sheet)
        except ValueError:
            continue
        if any(_overtime_header(value) for value in headers):
            candidates.append(sheet)
    default = workbook["考勤统计"] if "考勤统计" in workbook.sheetnames else (candidates[0] if len(candidates) == 1 else None)
    selected = choose_sheet(workbook.worksheets, "attendance_history", default, file=filename)
    if selected is None:
        raise ValueError("无法唯一确定历史考勤汇总页，请选择包含公司、部门（片区）、姓名和各月加班列的工作表。")
    unused_sheet_notices(workbook.worksheets, {selected.title}, filename)
    return selected


def _history_overtime_rules(workbook):
    recorded = next((item.value for item in workbook.custom_doc_props if item.name == _ATTENDANCE_RULES_PROPERTY), None)
    if not recorded:
        return {}
    try:
        records = json.loads(recorded)
        if not isinstance(records, list):
            raise ValueError
        result = {}
        for item in records:
            key = tuple(item["person"])
            if len(key) != 3 or not all(isinstance(part, str) for part in key) or key in result:
                raise ValueError
            months, hours = AttendanceOvertimeRules._validated(item["valid_months"], item["hours_per_day"])
            result[key] = dict(valid_months=months, hours_per_day=hours, location=str(item.get("location") or ""))
        return result
    except (ValueError, TypeError, KeyError):
        raise ValueError("历史汇总记录的加班工时规则无效，请核对所选文件。") from None


def _prepare_attendance_rule_assignments(rows, history_path, temp_dir, overtime_rules, config,
                                        *, review=False, expected_names=None, cancelled=None):
    from hr_toolkit.attendance_rules import clean_config, record_id, resolve_records

    config = clean_config(config)
    records = {}
    row_ids = []
    for row in rows:
        if expected_names is not None and row.name not in expected_names:
            row_ids.append(None)
            continue
        record = dict(source=row.source_identity, file=row.source_file, sheet=row.source_sheet,
                      raw_company=row.source_company, raw_location=row.work_location,
                      name=row.name, department=row.department, kind="current")
        identity = record_id(record)
        records[identity] = record
        row_ids.append(identity)
    if history_path:
        workbook = load_workbook(ensure_xlsx_workbook(history_path, temp_dir), read_only=True, data_only=False)
        try:
            with template_source(history_path):
                ws = _select_history_sheet(workbook, history_path.name)
            header_row, _, positions = _history_headers(ws)
            saved = _history_overtime_rules(workbook)
            for values in ws.iter_rows(min_row=header_row + 1, values_only=True):
                _check_cancelled(cancelled)
                name = _cell_text(values[positions["姓名"]])
                if not name or expected_names is not None and name not in expected_names:
                    continue
                company, department = _cell_text(values[positions["公司"]]), _cell_text(values[positions["部门（片区）"]])
                previous = saved.get((company, department, name))
                record = dict(source=source_identity(history_path), file=history_path.name, sheet=ws.title,
                              raw_company=company, raw_location=(previous or {}).get("location", ""),
                              name=name, department=department, kind="history", saved_rule=previous)
                records[record_id(record)] = record
        finally:
            workbook.close()
    resolved = resolve_records(list(records.values()), config)
    if review and not resolved:
        raise ValueError("没有纳入本次统计的考勤人员，请核对原始资料和人员名单。")
    if resolved and (review or any(item["problem"] for item in resolved)):
        raise TemplateSelectionRequired({
            "tool": "data_statistics", "kind": "attendance_rules",
            "message": "请确认各组资料的公司、驻地和加班规则，可按文件批量指定，也可调整个别人员。",
            "records": list(records.values()), "rows": resolved, "config": config,
        })
    assignments = {item["id"]: item for item in resolved}
    for row, identity in zip(rows, row_ids):
        if identity is None:
            continue
        selected = assignments[identity]
        row.company, row.work_location = selected["company"], selected["location"]
        overtime_rules.person_rules[(row.company, row.department, row.name)] = selected["valid_months"], selected["hours_per_day"]
    history_assignments = {}
    groups = {}
    for item in resolved:
        key = (item["company"], item["department"], item["name"])
        overtime_rules.person_rules[key] = item["valid_months"], item["hours_per_day"]
        if item["kind"] == "history":
            history_assignments[(item["raw_company"], item["department"], item["name"])] = item
        else:
            group = item["company"], item["location"], item["valid_months"], item["hours_per_day"]
            groups.setdefault(group, set()).add(key)
    summary = [f"{company} / {location}：{len(people)} 人，有效期 {months} 个月，{hours} 小时/天"
               for (company, location, months, hours), people in groups.items()]
    return history_assignments, summary


def _expire_overtime(balances, period, valid_months, key, hours_per_day, warnings):
    remaining = {}
    for month, hours in balances.items():
        if _period_number(period) - _period_number(month) <= valid_months:
            remaining[month] = hours
        elif hours > 1e-8:
            warnings.append(f"{' / '.join(key)}：{month[0]}年{month[1]}月剩余加班 {_format_number(hours / hours_per_day)} 天"
                            f"（{_format_number(hours)} 小时）已过 {valid_months} 个月有效期，本次不再结转。")
    return remaining


def _note_overtime_shortfall(target, shortfall, period, warnings):
    if shortfall <= 1e-8:
        return
    note = (f"{_OVERTIME_REVIEW_PREFIX}{period[0]}年{period[1]}月调休超过可用加班，差 "
            f"{_format_number(shortfall / target.hours_per_day)} 天（{_format_number(shortfall)} 小时），"
            "请核对原始记录，未借用后续月份加班")
    if note not in target.overtime_review_notes:
        target.overtime_review_notes.append(note)
    warnings.append(f"{' / '.join((target.company, target.department, target.name))}：{note}")


def _carry_forward_attendance_overtime(
    summaries: list[AttendancePersonSummary],
    source_rows: list[AttendanceSourceRow],
    history_path: Path,
    temp_dir: Path,
    warnings: list[str],
    *,
    expected_names: set[str] | None = None,
    history_period: str | None = None,
    rest_mode: str | None = None,
    deducted_people: str = "",
    overtime_rules: AttendanceOvertimeRules | None = None,
    history_assignments: dict | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> str:
    """Settle the historical period, expire unused hours, then carry balances without debt."""
    if not source_rows:
        raise ValueError("选择历史考勤汇总后，请同时上传本次考勤数据。")
    if rest_mode not in {"pending", "deducted", "mixed"}:
        raise ValueError("请确认历史汇总的各月加班是否已扣调休；仅累计余额减少，仍应选择“尚未抵扣”。")
    rules = overtime_rules or AttendanceOvertimeRules()
    manual_tokens = {value.strip() for value in re.split(r"[,，、;；\n]+", deducted_people) if value.strip()} if rest_mode == "mixed" else set()
    if rest_mode == "mixed" and not manual_tokens:
        raise ValueError("请填写已人工抵扣人员的姓名，用顿号分隔；重名时填写“公司/部门/姓名”。")
    manual_matches: dict[str, set[tuple[str, str, str]]] = {token: set() for token in manual_tokens}
    scoped_rows = [row for row in source_rows if expected_names is None or row.name in expected_names] or source_rows
    periods = {(row.day.year, row.day.month) for row in scoped_rows}
    if len(periods) != 1:
        raise ValueError("结转历史加班时，请每次只上传一个月的考勤数据，其他项目和备注将只显示该月。")
    current_period = next(iter(periods))
    current_year, current_month = current_period
    current = {(item.company, item.department, item.name): item for item in summaries}
    current_names = {item.name for item in summaries}
    for key, target in current.items():
        target.overtime_valid_months, target.hours_per_day = rules.for_person(key)
        target.period_overtime_hours = {current_period: target.month_overtime_hours.get(current_month, 0.0)}
    seen: set[tuple[str, str, str]] = set()
    history_only = 0
    workbook_path = ensure_xlsx_workbook(history_path, temp_dir)
    with ExitStack() as stack:
        raw_book = load_workbook(workbook_path, read_only=True, data_only=False)
        stack.callback(raw_book.close)
        value_book = load_workbook(workbook_path, read_only=True, data_only=True)
        stack.callback(value_book.close)
        with template_source(history_path):
            ws = _select_history_sheet(raw_book, history_path.name)
        values_ws = value_book[ws.title]
        header_row, headers, positions = _history_headers(ws)
        title_text = " ".join(str(value or "") for row in ws.iter_rows(min_row=1, max_row=max(1, header_row - 1), values_only=True) for value in row)
        old_period = _resolve_history_period(raw_book, history_period, title_text, history_path.name, current_year)
        old_year, old_month = old_period
        if old_period > current_period:
            raise ValueError("历史考勤汇总不能晚于本次统计月份；跨年旧表未标注年度时，请填写“历史汇总月份”。")
        same_period = old_period == current_period
        if same_period and rest_mode in {"deducted", "mixed"}:
            raise ValueError("重算同月时，已人工抵扣的旧表无法还原扣前余额，请改用上一期汇总表。")
        if not re.search(r"(?<!\d)20\d{2}(?!\d)", history_path.name + title_text) and not history_period and not any(item.name == _ATTENDANCE_PERIOD_PROPERTY for item in raw_book.custom_doc_props):
            warnings.append(f"历史汇总未标注年度，本次按 {old_year} 年读取；跨年时请填写准确的历史汇总月份。")
        recorded_hours = {key: item["hours_per_day"] for key, item in _history_overtime_rules(raw_book).items()}
        overtime_columns = []
        months_seen = set()
        for column, header in enumerate(headers):
            match = _overtime_header(header)
            if not match:
                continue
            month = int(match.group(2))
            period = (int(match.group(1) or old_year), month)
            if month not in range(1, 13) or period in months_seen:
                raise ValueError("历史考勤汇总的月份加班列无效或重复，请先核对表头。")
            months_seen.add(period)
            overtime_columns.append((column, period, match.group(3) == "小时数"))
        if not overtime_columns:
            raise ValueError("历史考勤汇总未找到月份加班列，请核对所选工作表。")
        rest_columns = []
        for column, header in enumerate(headers):
            normalized = re.sub(r"\s+", "", str(header or "")).replace("（", "(").replace("）", ")")
            if normalized in {"调休(天)", "调休(小时)"}:
                rest_columns.append((column, normalized == "调休(小时)"))
        if not same_period and rest_mode != "deducted" and len(rest_columns) != 1:
            raise ValueError("历史汇总需要唯一的“调休（天）”或“调休（小时）”列，才能抵扣后结转。")
        for row_index, (raw, cached) in enumerate(zip(
            ws.iter_rows(min_row=header_row + 1, values_only=True), values_ws.iter_rows(min_row=header_row + 1, values_only=True),
        ), start=header_row + 1):
            _check_cancelled(cancelled)
            name = _cell_text(raw[positions["姓名"]])
            if not name:
                continue
            original_key = (_cell_text(raw[positions["公司"]]), _cell_text(raw[positions["部门（片区）"]]), name)
            assigned = (history_assignments or {}).get(original_key, {})
            key = (assigned.get("company", original_key[0]), original_key[1], name)
            matching_tokens = manual_tokens.intersection({name, "/".join(key)})
            for token in matching_tokens:
                manual_matches[token].add(key)
            if expected_names is not None and name not in expected_names:
                continue
            if key in seen:
                raise ValueError(f"历史考勤汇总中 {name} 的公司、部门、姓名重复，请先核对。")
            seen.add(key)
            valid_months, hours_per_day = rules.for_person(key)
            old_hours_per_day = recorded_hours.get(original_key, assigned.get("source_hours_per_day") or hours_per_day)
            carried = {}
            for column, period, by_hour in overtime_columns:
                if same_period and period == current_period:
                    continue
                number = _history_number(raw[column], cached[column], f"{get_column_letter(column + 1)}{row_index}")
                if number:
                    if period > old_period:
                        raise ValueError(f"历史汇总 {name} 的 {period[0]}年{period[1]}月加班晚于所选汇总月份，请核对历史汇总月份或给跨年月份列补上年份。")
                    carried[period] = number if by_hour else number * old_hours_per_day
            already_deducted = rest_mode == "deducted" or bool(matching_tokens)
            # Settle August using May's still-valid hours BEFORE expiring them on entry to September.
            carried = _expire_overtime(carried, old_period, valid_months, key, hours_per_day, warnings)
            shortfall = 0.0
            if not same_period and not already_deducted:
                rest_column, rest_by_hour = rest_columns[0]
                rest = _history_number(raw[rest_column], cached[rest_column], f"{get_column_letter(rest_column + 1)}{row_index}")
                carried, shortfall = _deduct_history_rest_hours(carried, rest if rest_by_hour else rest * old_hours_per_day)
            carried = _expire_overtime(carried, current_period, valid_months, key, hours_per_day, warnings)
            notes = []
            if "备注" in positions:
                old_note_prefix = f"{_OVERTIME_REVIEW_PREFIX}{old_year}年{old_month}月"
                notes = [part.strip() for part in re.split(r"[；;\n]", _cell_text(cached[positions["备注"]]))
                         if part.strip().startswith(_OVERTIME_REVIEW_PREFIX)
                         and not ((same_period or not already_deducted) and part.strip().startswith(old_note_prefix))]
            target = current.get(key)
            if target is None:
                if not any(carried.values()) and shortfall <= 1e-8 and not notes:
                    continue
                if name in current_names:
                    raise ValueError(f"{name} 的历史与本次考勤公司或部门不一致，请核对后再合并。")
                target = AttendancePersonSummary(company=key[0], department=key[1], name=name,
                    overtime_valid_months=valid_months, hours_per_day=hours_per_day, period_overtime_hours={},
                    work_location=assigned.get("location", ""))
                summaries.append(target)
                history_only += 1
            target.overtime_review_notes.extend(note for note in notes if note not in target.overtime_review_notes)
            _note_overtime_shortfall(target, shortfall, old_period, warnings)
            for period, hours in carried.items():
                target.period_overtime_hours[period] = hours
                if period[0] == current_year:
                    target.month_overtime_days[period[1]] = hours / hours_per_day
                    target.month_overtime_hours[period[1]] = hours
    for token, matches in manual_matches.items():
        if not matches:
            raise ValueError(f"历史汇总中未找到已抵扣人员“{token}”，请核对姓名。")
        if len(matches) > 1:
            raise ValueError(f"历史汇总中“{token}”重名，请按“公司/部门/姓名”指定已抵扣人员。")
    for target in summaries:
        if expected_names is None or target.name in expected_names:
            _note_overtime_shortfall(target, target.rest_hours - sum(target.period_overtime_hours.values()), current_period, warnings)
    if history_only:
        warnings.append(f"{history_only} 人本次没有考勤数据，已保留其有效历史加班或待核对提示，其他项目留空。")
    if same_period:
        warnings.append("本次为同月重算：保留期初有效余额，旧表该月调休不再抵扣；本月项目使用本次资料。")
    else:
        warnings.append("历史未抵扣的调休已按有效月份从早到晚抵扣；已人工抵扣人员直接结转有效余额。余额不足仍生成结果并高亮待核对，不借用后续月份加班。")
    return f"{current_year:04d}-{current_month:02d}"


def _normalize_input_paths(input_path: str | Path | list[str | Path]) -> list[Path]:
    return normalize_input_paths(input_path, "请选择考勤、周报、月报文件、压缩包或文件夹。")


_RANGE_DATE_PATTERN = re.compile(r"(\d{4})[-/.年]\s*(\d{1,2})[-/.月]\s*(\d{1,2})日?")


def parse_report_date(value: date | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    match = _RANGE_DATE_PATTERN.fullmatch(text)
    if not match:
        raise ValueError(f"日期格式不正确，应填写完整日期，如 2026-06-02：{value}")
    year, month, day = (int(part) for part in match.groups())
    try:
        return date(year, month, day)
    except ValueError as exc:
        raise ValueError(f"日期不存在：{value}") from exc


def resolve_week_range(week_start: date | str | None, week_end: date | str | None) -> tuple[date, date] | None:
    if week_start is None and week_end is None:
        return None
    if week_start is None or week_end is None:
        raise ValueError("周报统计的开始日期和结束日期需要同时填写，或同时留空。")
    start = parse_report_date(week_start)
    end = parse_report_date(week_end)
    if start > end:
        raise ValueError("周报统计的开始日期不能晚于结束日期。")
    return start, end


def resolve_month_range(month_start: date | str | None, month_end: date | str | None) -> tuple[date, date] | None:
    if month_start is None and month_end is None:
        return None
    if month_start is None or month_end is None:
        raise ValueError("月报统计的开始日期和结束日期需要同时填写，或同时留空。")
    start = parse_report_date(month_start)
    end = parse_report_date(month_end)
    if start > end:
        raise ValueError("月报统计的开始日期不能晚于结束日期。")
    return start, end


def _find_source_files(
    input_paths: list[Path], temp_dir: Path, warnings: list[str], *, excluded_path: Path | None = None,
) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for input_path in input_paths:
        for path in _iter_input_files(input_path, temp_dir, warnings):
            if excluded_path is not None and path.resolve() == excluded_path:
                continue
            if _is_non_source_file(path):
                continue
            working_path = ensure_xlsx_workbook(path, temp_dir)
            resolved = working_path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            files.append(working_path)
    return sorted(files)


def _iter_input_files(input_path: Path, temp_dir: Path, warnings: list[str]) -> list[Path]:
    if input_path.is_file():
        if is_supported_excel_file(input_path):
            return [input_path]
        if is_supported_archive_file(input_path):
            return extract_archive_excel_files(input_path, temp_dir, warnings)
        return []
    if not input_path.is_dir():
        raise FileNotFoundError(f"路径不存在：{input_path}")
    files: list[Path] = []
    for path in sorted(input_path.rglob("*")):
        if not path.is_file() or path.name.startswith(("~$", ".~")):
            continue
        if is_supported_excel_file(path):
            files.append(path)
        elif is_supported_archive_file(path):
            files.extend(extract_archive_excel_files(path, temp_dir, warnings))
    return files


def _is_non_source_file(path: Path) -> bool:
    return any(keyword in path.name for keyword in ("模板", "汇总表"))


@file_template_source
def _read_statistics_file(file_path: Path, warnings: list[str]) -> tuple[list[AttendanceSourceRow], list[ReportRecord], list[ReportRecord]]:
    attendance_rows: list[AttendanceSourceRow] = []
    weekly_records: list[ReportRecord] = []
    monthly_records: list[ReportRecord] = []
    workbook = load_workbook(file_path, data_only=True, read_only=True)
    try:
        recognized_sheet = False
        roles = ["attendance", "attendance_summary", "weekly", "monthly"]
        choices = current_sheet_choices(workbook.worksheets, file_path.name)
        explicit = {name: role for role, name in choices.items() if role in roles and name is not None}
        pending, used_sheets, found_roles = [], set(), set()
        for ws in workbook.worksheets:
            # 先读取识别范围；确认用途后顺序读取正文，避免只读表随机访问。
            grid = SheetGrid(ws, max_rows=30)
            if ignored_sheet(grid, file_path.name) and grid.title not in explicit:
                recognized_sheet = True
                continue
            if active():
                try:
                    mapped = _adapt_statistics_grid(grid, file_path.name, role_override=explicit.get(grid.title), source_sheets=workbook.worksheets)
                    if mapped is None:
                        # 缺人员列的业务表不能因旁边还有另一种有效业务页而被静默跳过。
                        headers_seen = {_normalize_header(v) for row in grid._rows[:30] for v in row if v is not None}
                        hint_roles = []
                        if "日期" in headers_seen and {"漏打卡次数", "应出勤小时数"} & headers_seen:
                            hint_roles = ["attendance"]
                        elif set(_SUMMARY_ATTENDANCE_KEY_FIELDS) & headers_seen:
                            hint_roles = ["attendance_summary"]
                        elif {"汇报编号", "汇报时间"} <= headers_seen:
                            report_hint = _report_type_from_name(file_path.name, grid.title)
                            hint_roles = [report_hint] if report_hint else ["weekly", "monthly"]
                        if hint_roles:
                            request_selection([grid], hint_roles, file=file_path.name, message="已找到业务表，请确认缺少的对应列")
                except TemplateSelectionRequired as exc:
                    owner = explicit.get(grid.title)
                    if exc.payload.get("kind") != "worksheets":
                        owner = owner or assigned_role(grid, roles, file=file_path.name, source_sheets=workbook.worksheets)
                    pending.append((owner, exc.payload))
                    continue
                if mapped is None:
                    continue
                grid = mapped
                found_roles.add(getattr(grid, "mapping_role", None))
            header_row = getattr(grid, "header_row", None) or _find_header_row(grid)
            if header_row is None:
                # 候选 sheet 表头（前 20 行内），便于排查「未识别」类问题
                headers_preview = _collect_preview_headers(grid)
                warnings.append(
                    f"{file_path.name} 工作表「{grid.title}」未找到已知表头，已跳过。"
                    + (f" 候选表头：{headers_preview}" if headers_preview else "")
                )
                continue
            headers = _read_headers(grid, header_row)
            grid.materialize()
            if grid.dimension_recovered:
                warnings.append(
                    f"{file_path.name} 工作表「{grid.title}」的导出范围 "
                    f"{grid.declared_dimension or '未知'} 不完整，已自动扫描并恢复为 "
                    f"{grid.actual_dimension}。"
                )
            if _is_attendance_sheet(headers):
                recognized_sheet = True
                used_sheets.add(grid.title)
                attendance_rows.extend(_read_attendance_sheet(grid, headers, header_row, file_path.name, warnings=warnings))
            elif _is_summary_attendance_sheet(headers):
                recognized_sheet = True
                used_sheets.add(grid.title)
                attendance_rows.extend(_read_summary_attendance_sheet(grid, headers, header_row, file_path.name, warnings=warnings))
            elif _is_report_sheet(headers):
                mapped_role = getattr(grid, "mapping_role", None)
                report_type = mapped_role if mapped_role in {"weekly", "monthly"} else _report_type_from_name(file_path.name, grid.title)
                if report_type is None:
                    warnings.append(f"{file_path.name} 未能判断是周报还是月报，已跳过。")
                    continue
                recognized_sheet = True
                used_sheets.add(grid.title)
                records = _read_report_sheet(grid, headers, header_row, file_path.name, report_type)
                if report_type == "weekly":
                    weekly_records.extend(records)
                else:
                    monthly_records.extend(records)
            else:
                # 找到了表头行但三套表头判定都不通过——通常是模板或格式变体
                header_names = sorted(headers.keys())
                warnings.append(
                    f"{file_path.name} 工作表「{grid.title}」表头不在已知考勤/周月报模板内，已跳过。"
                    f" 识别到的表头（{len(header_names)}）：{header_names[:8]}{'...' if len(header_names) > 8 else ''}"
                )
        if active():
            # 检查完所有页再决定是否询问；未知附加页不应打断已找到的业务数据。
            for owner, payload in pending:
                if payload.get("kind") == "worksheets":
                    raise TemplateSelectionRequired(payload)
                requested = [r["key"] for r in payload["roles"] if r["key"] != "_ignore"]
                if owner or len(requested) == 1:
                    raise TemplateSelectionRequired(payload)
                if set(requested) == {"weekly", "monthly"} and not set(requested) & found_roles:
                    request_sheet_selection(workbook.worksheets, requested, file=file_path.name, alternatives=True)
            if not recognized_sheet:
                if len(workbook.worksheets) == 1:
                    if pending:
                        raise TemplateSelectionRequired(pending[0][1])
                    request_selection(workbook.worksheets, roles, file=file_path.name,
                                      message="请确认该工作表的数据类型及对应列", allow_ignore=True)
                request_sheet_selection(workbook.worksheets, roles, file=file_path.name, alternatives=True)
        unused_sheet_notices(workbook.worksheets, used_sheets, file_path.name)
    finally:
        workbook.close()
    if not attendance_rows and not weekly_records and not monthly_records:
        warnings.extend(_missing_formula_cache_warnings(file_path))
    return attendance_rows, weekly_records, monthly_records


def _adapt_statistics_grid(grid, file_name, *, role_override=None, source_sheets=None):
    roles = ["attendance", "attendance_summary", "weekly", "monthly"]
    role = role_override or assigned_role(grid, roles, file=file_name, source_sheets=source_sheets)
    if role:
        mapped = map_sheet(grid, role, file=file_name)
        headers = _read_headers(mapped, mapped.header_row)
        valid = (_is_attendance_sheet(headers) if role == "attendance" else
                 _is_summary_attendance_sheet(headers) if role == "attendance_summary" else _is_report_sheet(headers))
        if not valid:
            request_selection([grid], [role], file=file_name, row=mapped.header_row,
                              message="所选列仍不满足该表用途，请核对日期、应出勤等对应列")
        return mapped
    for candidate in ("attendance", "attendance_summary", "weekly", "monthly"):
        mapped = map_sheet(grid, candidate, required=False, file=file_name)
        if mapped is None:
            continue
        headers = _read_headers(mapped, mapped.header_row)
        if candidate == "attendance" and _is_attendance_sheet(headers):
            return mapped
        if candidate == "attendance_summary" and _is_summary_attendance_sheet(headers):
            return mapped
        if candidate in {"weekly", "monthly"} and _is_report_sheet(headers):
            report_type = _report_type_from_name(file_name, grid.title)
            if report_type is None:
                request_selection([grid], ["weekly", "monthly"], file=file_name, row=mapped.header_row,
                                  message="已找到汇报记录，请确认这是周报还是月报")
            return map_sheet(grid, report_type, file=file_name)
    # 有人员列的表不能因为其他必需列改名而被当作说明页跳过。
    if any(_normalize_header(v) in {"姓名", "汇报人"} for row in grid._rows[:30] for v in row):
        request_selection([grid], roles, file=file_name, message="已找到人员列，但其他必需列未匹配，请选择对应关系", allow_ignore=True)
    return None


def _missing_formula_cache_warnings(file_path: Path) -> list[str]:
    """Best-effort diagnosis for exports whose formulas have no cached values.

    openpyxl does not calculate Excel formulas. With ``data_only=True`` it can only
    read the value cached by the application that created the workbook. Some export
    systems write ``<f>`` without a corresponding cached ``<v>``; in that case the
    required name/date cells look empty even though Excel displays a formula after
    opening the file.
    """
    value_workbook = None
    formula_workbook = None
    diagnostics: list[str] = []
    try:
        value_workbook = load_workbook(file_path, data_only=True, read_only=True)
        formula_workbook = load_workbook(file_path, data_only=False, read_only=True)
        value_sheets = {
            worksheet.title: SheetGrid(worksheet)
            for worksheet in value_workbook.worksheets
        }
        for worksheet in formula_workbook.worksheets:
            value_grid = value_sheets.get(worksheet.title)
            if value_grid is None:
                continue
            formula_grid = SheetGrid(worksheet)
            missing_count = 0
            samples: list[str] = []
            for row_index, row in enumerate(formula_grid.iter_rows(), start=1):
                for col_index, value in enumerate(row, start=1):
                    if not (isinstance(value, str) and value.startswith("=")):
                        continue
                    if value_grid.value(row_index, col_index) is not None:
                        continue
                    missing_count += 1
                    if len(samples) < 5:
                        samples.append(f"{get_column_letter(col_index)}{row_index}")
            if missing_count:
                diagnostics.append(
                    f"{file_path.name} 工作表「{worksheet.title}」有 {missing_count} 个公式单元格"
                    f"缺少缓存结果（如 {', '.join(samples)}）；导出系统未写入可直接读取的显示值。"
                )
    except Exception:
        # 这是失败后的补充诊断，不能用诊断异常覆盖原始的“未识别”错误。
        return []
    finally:
        if formula_workbook is not None:
            formula_workbook.close()
        if value_workbook is not None:
            value_workbook.close()
    return diagnostics


def _collect_preview_headers(grid: SheetGrid) -> str:
    """在前 8 行 × 8 列内收集非空单元格文本，用于未识别表头时的提示。"""
    cells: list[str] = []
    for row_index in range(1, min((grid.max_row or 0), 8) + 1):
        for col_index in range(1, min((grid.max_column or 0), 8) + 1):
            text = _cell_text(grid.value(row_index, col_index))
            if text:
                cells.append(text)
    return "、".join(cells[:10])


# 汇总格式考勤表的识别标记：有"姓名"+应出勤字段(强);有"姓名"+请假字段(弱,需配合其他标志)
_SUMMARY_ATTENDANCE_KEY_FIELDS = ("应出勤天数", "应出勤小时数")
_SUMMARY_ATTENDANCE_LEAVE_FIELDS = (
    "事假", "事假（天）", "事假\n(天)", "事假\n(小时)",
    "病假", "病假（天）", "病假\n(天)",
)

# 预编译正则:避免每行调用时重复解析
_FILENAME_MONTH_PATTERN = re.compile(r"(\d{1,2})\s*月")
_FILE_PERIOD_RANGE_PATTERN = re.compile(
    r"([01]?\d)[.月/-]([0-3]?\d)\s*[-—~至]+\s*([01]?\d)[.月/-]([0-3]?\d)"
)
# 汇总表备注里「M.D迟到/早退/旷工N分钟/天」这种结构化写法
# 例: 5.18迟到11分钟、5.20早退3分钟、5.21补下班卡、5.18旷工0.5天
_SUMMARY_REMARK_ITEM_PATTERN = re.compile(
    r"(\d{1,2})\s*[.\-/月]\s*(\d{1,2})\s*日?\s*"
    r"(迟到|早退|旷工|补卡|漏打卡|缺卡|公出|外出|事假|病假)\s*"
    r"(\d+(?:\.\d+)?)\s*(分钟|次|小时|天)?"
)
_PROJECT_BRACKET_SPLIT_PATTERN = re.compile(r"[/／]")
_WHITESPACE_PATTERN = re.compile(r"\s+")
_TIME_HHMM_PATTERN = re.compile(r"(?<!\d)([0-2]?\d):([0-5]\d)(?::([0-5]\d))?(?!\d)")


def _find_header_row(grid: SheetGrid) -> int | None:
    max_col = min(grid.max_column or 0, 80)
    for row_index in range(1, min(grid.max_row or 0, 20) + 1):
        values = {_normalize_header(grid.value(row_index, col_index)) for col_index in range(1, max_col + 1)}
        if "姓名" in values and ("日期" in values or "汇报时间" in values):
            return row_index
        if "汇报编号" in values and "汇报人" in values:
            return row_index
        # 汇总格式考勤表：有姓名 + 应出勤/应出勤小时数(强信号,优先识别)
        if "姓名" in values and "日期" not in values:
            if any(field in values for field in _SUMMARY_ATTENDANCE_KEY_FIELDS):
                return row_index
    return None


def _read_headers(grid: SheetGrid, header_row: int) -> dict[str, int]:
    headers: dict[str, int] = {}
    max_col = min(grid.max_column or 0, max(120, max(getattr(grid, "changes", {}), default=0)))
    for col_index in range(1, max_col + 1):
        header = _normalize_header(grid.value(header_row, col_index))
        if header:
            headers[header] = col_index
    return headers


def _is_attendance_sheet(headers: dict[str, int]) -> bool:
    return {"姓名", "日期", "漏打卡次数", "应出勤小时数"}.issubset(headers)


def _is_summary_attendance_sheet(headers: dict[str, int]) -> bool:
    """判断是否为汇总格式的考勤表(没有日期列,按人汇总)。

    要求:有"姓名"、无"日期",且必须有应出勤天数/应出勤小时数任一。
    这样可以避免把"姓名+事假"等请假明细误识别为考勤表。
    """
    if "姓名" not in headers:
        return False
    if "日期" in headers:
        return False
    return any(field in headers for field in _SUMMARY_ATTENDANCE_KEY_FIELDS)


def _is_report_sheet(headers: dict[str, int]) -> bool:
    return {"汇报编号", "汇报时间", "汇报人"}.issubset(headers)


def _paid_leave_total_days(
    details: dict[str, float],
    aggregate_value: Any,
    *,
    complete_details: bool,
    warnings: list[str] | None,
    source: str,
) -> float:
    """七类假别均为天数；总计只能作补全，不能与明细重复相加。"""
    subtotal = round(sum(details.values()), 2)
    if aggregate_value is None or _cell_text(aggregate_value) == "":
        return subtotal
    aggregate = round(_number(aggregate_value), 2)
    # 七类列齐全时按明细合计；部分假别缺列时保留源表总计。
    # 总计小于已知明细也属于冲突，不能因此漏计已识别的假别。
    use_details = complete_details or aggregate < subtotal
    if use_details and aggregate != subtotal and warnings is not None:
        warnings.append(
            f"{source}：带薪休假总计为{aggregate:g}天，"
            f"已识别的假别合计为{subtotal:g}天，本次按假别合计填写，请核对原表。"
        )
    return subtotal if use_details else aggregate


def _read_attendance_sheet(
    grid: SheetGrid, headers: dict[str, int], header_row: int, file_name: str,
    *, warnings: list[str] | None = None,
) -> list[AttendanceSourceRow]:
    # 列号外提:循环外一次性解析,循环内只做 grid.cell 访问
    cols = {name: headers.get(_normalize_header(name)) for name in (
        "姓名", "日期", "部门名称",
        "事假", "病假天数", "婚假", "产假天数", "陪护假", "丧假", "探亲假", "工伤", "年假天数",
        "调休", "加班计调休时长", "旷工天数",
        "迟到次数", "早退次数", "漏打卡次数",
        "迟到分钟数", "早退分钟数", "公出", "外出", "工作日出差",
        "应出勤小时数", "实出勤小时数",
        "计划上下班时间", "当日刷卡记录", "缺卡记录",
    )}
    name_col = cols["姓名"]
    day_col = cols["日期"]
    dept_col = cols["部门名称"]
    personal_col = cols["事假"]
    sick_col = cols["病假天数"]
    paid_total_cols = tuple(headers.get(_normalize_header(name)) for name in (
        "带薪休假", "带薪休假（天）", "带薪休假(天)",
    ))
    paid_leave_cols = (
        ("婚假", cols["婚假"]),
        ("产假", cols["产假天数"]),
        ("陪护假", cols["陪护假"]),
        ("丧假", cols["丧假"]),
        ("探亲假", cols["探亲假"]),
        ("工伤", cols["工伤"]),
        ("年假", cols["年假天数"]),
    )
    rest_col = cols["调休"]
    overtime_col = cols["加班计调休时长"]
    absence_col = cols["旷工天数"]
    late_col = cols["迟到次数"]
    early_col = cols["早退次数"]
    missing_col = cols["漏打卡次数"]
    late_minutes_col = cols["迟到分钟数"]
    early_minutes_col = cols["早退分钟数"]
    out_col_candidates = [cols[name] for name in ("公出", "外出") if cols.get(name)]
    workday_business_trip_col = cols["工作日出差"]
    expected_col = cols["应出勤小时数"]
    actual_col = cols["实出勤小时数"]
    plan_col = cols["计划上下班时间"]
    punch_col = cols["当日刷卡记录"]
    missing_record_col = cols["缺卡记录"]

    def _val(row_index: int, col: int | None):
        return grid.value(row_index, col) if col else None

    def _first_out_value(row_index: int, cols: list[int | None]) -> float:
        for col in cols:
            if col is None:
                continue
            v = grid.value(row_index, col)
            if v is None:
                continue
            num = _number(v)
            if num:
                return num
        return 0.0

    def _paid_leave_details(row_index: int) -> dict[str, float]:
        details: dict[str, float] = {}
        for leave_name, col in paid_leave_cols:
            leave_days = round(_number(_val(row_index, col)), 2)
            if leave_days:
                details[leave_name] = leave_days
        return details

    rows: list[AttendanceSourceRow] = []
    for row_index in range(header_row + 1, (grid.max_row or 0) + 1):
        name = _cell_text(_val(row_index, name_col))
        day = _date_from_value(_val(row_index, day_col))
        if not name or day is None:
            continue
        department_text = _cell_text(_val(row_index, dept_col))
        company, department = _company_department_from_text(department_text)
        company_text = _cell_text(_header_value_any(grid, row_index, headers, ("公司", "公司名称", "所属公司", "单位")))
        location_text = _cell_text(_header_value_any(grid, row_index, headers, ("工作地", "驻地", "工作地点", "办公地点", "工作城市")))
        if company_text:
            company = company_text
        rest_raw = _number(_val(row_index, rest_col))
        overtime_raw = _number(_val(row_index, overtime_col))
        paid_details = _paid_leave_details(row_index)
        paid_total = next((
            _val(row_index, col) for col in paid_total_cols
            if _cell_text(_val(row_index, col)) != ""
        ), None)
        rows.append(
            AttendanceSourceRow(
                source_file=file_name,
                source_row=row_index,
                name=name,
                company=company,
                department=department,
                source_company=company_text,
                work_location=location_text,
                source_sheet=grid.title,
                day=day,
                personal_leave_days=_to_days(_number(_val(row_index, personal_col))),
                sick_leave_days=_to_days(_number(_val(row_index, sick_col))),
                paid_leave_days=_paid_leave_total_days(
                    paid_details, paid_total,
                    complete_details=(
                        all(col is not None for _, col in paid_leave_cols)
                        and any(_cell_text(_val(row_index, col)) != "" for _, col in paid_leave_cols)
                    ),
                    warnings=warnings,
                    source=f"{file_name} 工作表「{grid.title}」第{row_index}行",
                ),
                paid_leave_details=paid_details,
                rest_days=_to_days(rest_raw),
                overtime_days=_to_days(overtime_raw),
                rest_input_value=rest_raw,
                overtime_input_value=overtime_raw,
                rest_hours=_to_hours(rest_raw),
                overtime_hours=_to_hours(overtime_raw),
                absence_days=_number(_val(row_index, absence_col)),
                late_count=int(_number(_val(row_index, late_col))),
                early_count=int(_number(_val(row_index, early_col))),
                late_minutes=_number(_val(row_index, late_minutes_col)),
                early_minutes=_number(_val(row_index, early_minutes_col)),
                out_minutes=_first_out_value(row_index, out_col_candidates) * 480,
                workday_business_trip_days=_number(_val(row_index, workday_business_trip_col)),
                missing_punch_count=int(_number(_val(row_index, missing_col))),
                expected_hours=_number(_val(row_index, expected_col)),
                actual_hours=_number(_val(row_index, actual_col)),
                plan_time=_cell_text(_val(row_index, plan_col)),
                punch_record=_cell_text(_val(row_index, punch_col)),
                missing_record=_cell_text(_val(row_index, missing_record_col)),
            )
        )
    return rows


def _read_summary_attendance_sheet(
    grid: SheetGrid, headers: dict[str, int], header_row: int, file_name: str,
    *, warnings: list[str] | None = None,
) -> list[AttendanceSourceRow]:
    """读取汇总格式的考勤表（没有日期列，直接按人汇总）"""
    # 列号外提:把每组 fallback 候选的列号一次性解析,循环内按 fallback 顺序查第一个非 None
    def _cols(*names: str) -> tuple[int | None, ...]:
        return tuple(headers.get(_normalize_header(n)) for n in names)

    name_col = _cols("姓名")[0]
    company_col = _cols("公司")[0]
    dept1_col, dept2_col, dept3_col = _cols("部门（片区）", "部门名称", "部门")

    personal_cols = _cols("事假", "事假（天）", "事假\n(天)", "事假\n(小时)")
    sick_cols = _cols("病假天数", "病假", "病假（天）", "病假\n(天)")
    paid_total_cols = _cols("带薪休假", "带薪休假（天）", "带薪休假(天)")
    paid_leave_cols = (
        ("婚假", _cols("婚假", "婚假天数", "婚假（天）", "婚假\n(天)", "婚嫁（天）")),
        ("产假", _cols("产假", "产假天数", "产假（天）", "产假\n(天)")),
        ("陪护假", _cols("陪护假", "陪护假天数", "陪护假（天）", "陪护假\n(天)")),
        ("丧假", _cols("丧假", "丧假天数", "丧假（天）", "丧假\n(天)")),
        ("探亲假", _cols("探亲假", "探亲假天数", "探亲假（天）", "探亲假\n(天)")),
        ("工伤", _cols("工伤", "工伤天数", "工伤（天）", "工伤\n(天)")),
        ("年假", _cols("年假天数", "年假", "年假\n（天）", "年假\n(天)")),
    )
    rest_cols = _cols("调休", "调休（小时）", "总调休", "总调休\n(小时)", "总调休（小时）")
    overtime_cols = _cols("加班计调休时长", "当月加班时长", "当月加班（小时）")
    absence_cols = _cols("旷工天数", "旷工", "旷工（天）")
    late_cols = _cols("迟到次数", "迟到", "迟到（次）")
    early_cols = _cols("早退次数", "早退", "早退（次）")
    late_minutes_cols = _cols("迟到分钟数", "迟到（分钟）", "迟到时长", "迟到分钟")
    early_minutes_cols = _cols("早退分钟数", "早退（分钟）", "早退时长", "早退分钟")
    out_cols = _cols("公出", "公出（小时）", "公出（分钟）", "公出时长", "外出", "外出（小时）", "外出（分钟）", "外出时长")
    workday_business_trip_cols = _cols("工作日出差")
    missing_cols = _cols("漏打卡次数", "漏打卡", "漏打卡（次）")
    expected_cols = _cols("应出勤小时数", "应出勤天数")
    actual_cols = _cols("实出勤小时数", "实际出勤天数")
    remark_col = _cols("备注", "备注（天）", "备注\n（天）")[0]

    def _val(row_index: int, col: int | None):
        return grid.value(row_index, col) if col else None

    def _first_not_none(row_index: int, cols: tuple[int | None, ...]):
        for col in cols:
            if col is None:
                continue
            v = grid.value(row_index, col)
            if v is not None:
                return v
        return None

    def _paid_leave_details(row_index: int) -> dict[str, float]:
        details: dict[str, float] = {}
        for leave_name, leave_cols in paid_leave_cols:
            leave_days = round(_number(_first_not_none(row_index, leave_cols)), 2)
            if leave_days:
                details[leave_name] = leave_days
        return details

    rows: list[AttendanceSourceRow] = []
    # 从文件名或标题行推断月份
    month = _infer_month_from_filename(file_name)
    default_date = date(date.today().year, month, 1) if month else date.today()
    for row_index in range(header_row + 1, (grid.max_row or 0) + 1):
        name = _cell_text(_val(row_index, name_col))
        if not name:
            continue
        # 跳过表头行（姓名列值为"姓名"等）
        if name in ("姓名", "员工姓名", "人员姓名"):
            continue
        # 获取公司和部门
        company_text = _cell_text(_val(row_index, company_col))
        department_text = _cell_text(_val(row_index, dept1_col))
        if not department_text:
            department_text = _cell_text(_val(row_index, dept2_col))
        if not department_text:
            department_text = _cell_text(_val(row_index, dept3_col))
        company, department = _company_department_from_text(department_text)
        if company_text:
            company = company_text
        rest_raw = _number(_first_not_none(row_index, rest_cols))
        overtime_raw = _number(_first_not_none(row_index, overtime_cols))
        paid_details = _paid_leave_details(row_index)
        paid_total = next((
            _val(row_index, col) for col in paid_total_cols
            if _cell_text(_val(row_index, col)) != ""
        ), None)
        rows.append(
            AttendanceSourceRow(
                source_file=file_name,
                source_row=row_index,
                name=name,
                company=company,
                department=department,
                source_company=company_text,
                work_location=_cell_text(_header_value_any(grid, row_index, headers, ("工作地", "驻地", "工作地点", "办公地点", "工作城市"))),
                source_sheet=grid.title,
                day=default_date,
                is_summary_row=True,
                personal_leave_days=_to_days(_number(_first_not_none(row_index, personal_cols))),
                sick_leave_days=_to_days(_number(_first_not_none(row_index, sick_cols))),
                paid_leave_days=_paid_leave_total_days(
                    paid_details, paid_total,
                    complete_details=(
                        all(any(col is not None for col in leave_cols) for _, leave_cols in paid_leave_cols)
                        and any(_cell_text(_first_not_none(row_index, leave_cols)) != "" for _, leave_cols in paid_leave_cols)
                    ),
                    warnings=warnings,
                    source=f"{file_name} 工作表「{grid.title}」第{row_index}行",
                ),
                paid_leave_details=paid_details,
                rest_days=_to_days(rest_raw),
                overtime_days=_to_days(overtime_raw),
                rest_input_value=rest_raw,
                overtime_input_value=overtime_raw,
                rest_hours=_to_hours(rest_raw),
                overtime_hours=_to_hours(overtime_raw),
                absence_days=_number(_first_not_none(row_index, absence_cols)),
                late_count=int(_number(_first_not_none(row_index, late_cols))),
                early_count=int(_number(_first_not_none(row_index, early_cols))),
                late_minutes=_number(_first_not_none(row_index, late_minutes_cols)),
                early_minutes=_number(_first_not_none(row_index, early_minutes_cols)),
                out_minutes=_number(_first_not_none(row_index, out_cols)) * 480,
                workday_business_trip_days=_number(
                    _first_not_none(row_index, workday_business_trip_cols)
                ),
                missing_punch_count=int(_number(_first_not_none(row_index, missing_cols))),
                expected_hours=_number(_first_not_none(row_index, expected_cols)),
                actual_hours=_number(_first_not_none(row_index, actual_cols)),
                remark=_cell_text(_val(row_index, remark_col)),
            )
        )
        # 备注里的结构化条目补全 day / 迟到分钟 / 早退分钟 等
        _augment_summary_row_from_remark(rows[-1], default_date.year)
    return rows


def _infer_month_from_filename(file_name: str) -> int | None:
    """从文件名推断月份"""
    match = _FILENAME_MONTH_PATTERN.search(file_name)
    if match:
        month = int(match.group(1))
        if 1 <= month <= 12:
            return month
    return None


@dataclass
class _SummaryRemarkItem:
    """从汇总表备注里解析出来的结构化条目。

    示例: 5.18迟到11分钟 → kind=迟到, value=11, unit=分钟, month=5, day=18
    """
    month: int
    day: int
    kind: str  # 迟到/早退/旷工/补卡/漏打卡/缺卡/公出/外出/事假/病假
    value: float
    unit: str  # 分钟/次/小时/天 (默认=次)


def _parse_summary_remark(text: str) -> list[_SummaryRemarkItem]:
    """解析汇总表备注里的结构化异常条目。

    当前支持的写法:
      - 5.18迟到11分钟 / 5月18日迟到11分钟
      - 5.20早退3分钟
      - 5.21补下班卡 / 5.21补卡
      - 5.18漏打卡 / 5.18缺卡
      - 5.18公出2小时 / 5.18外出2小时
      - 5.18旷工0.5天
    没有单位的数字默认按"次"理解。
    """
    items: list[_SummaryRemarkItem] = []
    for match in _SUMMARY_REMARK_ITEM_PATTERN.finditer(text or ""):
        month = int(match.group(1))
        day = int(match.group(2))
        kind = match.group(3)
        value = float(match.group(4))
        unit = match.group(5) or "次"
        items.append(_SummaryRemarkItem(month=month, day=day, kind=kind, value=value, unit=unit))
    return items


def _augment_summary_row_from_remark(row: AttendanceSourceRow, default_year: int) -> bool:
    """根据汇总表行备注里的结构化条目,补全 row.day/late_minutes/early_minutes/out_minutes/missing_punch_count。

    返回 True 表示至少有 1 条结构化条目被应用（day 被更新到最近一次出现的日期）。
    """
    remark_text = row.remark or row.missing_record
    if not remark_text:
        return False
    items = _parse_summary_remark(remark_text)
    if not items:
        return False
    last_day: date | None = None
    for item in items:
        # 用最近一次出现的日期作为该行的 day(便于异常明细仍能看到具体日期)
        last_day = date(default_year, item.month, item.day)
        if item.kind == "迟到":
            if item.unit == "分钟":
                row.late_minutes += item.value
            else:
                row.late_count += int(item.value)
        elif item.kind == "早退":
            if item.unit == "分钟":
                row.early_minutes += item.value
            else:
                row.early_count += int(item.value)
        elif item.kind in ("公出", "外出"):
            # 备注中支持"公出X小时"或"公出X天"，统一转成分钟存到 out_minutes
            if item.unit == "小时":
                row.out_minutes += item.value * 60
            elif item.unit == "天":
                row.out_minutes += item.value * 480
            else:
                # 未带单位时按"天"兜底（与列展示保持一致）
                row.out_minutes += item.value * 480
        elif item.kind == "旷工":
            if item.unit == "天":
                row.absence_days += item.value
            else:
                row.absence_days += item.value  # 当小时也累加（少见）
        elif item.kind in ("补卡", "漏打卡", "缺卡"):
            row.missing_punch_count += int(item.value)
        elif item.kind == "事假":
            row.personal_leave_days += item.value
        elif item.kind == "病假":
            row.sick_leave_days += item.value
    if last_day is not None:
        row.day = last_day
        # 一旦从备注里提取到具体日期，就不再是"汇总行"占位
        row.is_summary_row = False
    return True


def _read_report_sheet(grid: SheetGrid, headers: dict[str, int], header_row: int, file_name: str, report_type: str) -> list[ReportRecord]:
    records: list[ReportRecord] = []
    for row_index in range(header_row + 1, (grid.max_row or 0) + 1):
        name = _cell_text(_header_value(grid, row_index, headers, "汇报人"))
        report_time = _datetime_from_value(_header_value(grid, row_index, headers, "汇报时间"))
        if not name or report_time is None:
            continue
        company, department = _company_department_from_text(_cell_text(_header_value(grid, row_index, headers, "汇报人部门")))
        records.append(
            ReportRecord(
                report_type=report_type,
                report_no=_cell_text(_header_value(grid, row_index, headers, "汇报编号")),
                report_time=report_time,
                name=name,
                company=company,
                department=department,
                source_file=file_name,
                source_row=row_index,
            )
        )
    return records


@file_template_source
def _read_expected_reporters(staff_path: Path, temp_dir: Path, warnings: list[str]) -> list[ExpectedReporter]:
    workbook_path = ensure_xlsx_workbook(staff_path, temp_dir)
    workbook = load_workbook(workbook_path, data_only=True, read_only=True)
    reporters: OrderedDict[str, ExpectedReporter] = OrderedDict()
    try:
        selected = choose_sheet(workbook.worksheets, "staff", required=False, file=staff_path.name)
        candidates = [selected] if selected is not None else workbook.worksheets
        used_sheets = set()
        for ws in candidates:
            grid = SheetGrid(ws, max_rows=30)
            if active():
                grid = map_sheet(grid, "staff", required=selected is not None or len(candidates) == 1, file=staff_path.name)
                if grid is None:
                    continue
            header_row = getattr(grid, "header_row", None) or _find_expected_reporter_header_row(grid)
            if header_row is None:
                continue
            used_sheets.add(grid.title)
            headers = _read_headers(grid, header_row)
            grid.materialize()
            for row_index in range(header_row + 1, grid.max_row + 1):
                name = _cell_text(_header_value_any(grid, row_index, headers, ("姓名", "汇报人", "员工姓名", "人员姓名")))
                if not name:
                    continue
                company = _cell_text(_header_value_any(grid, row_index, headers, ("公司", "所属公司", "单位")))
                department_text = _cell_text(
                    _header_value_any(
                        grid,
                        row_index,
                        headers,
                        ("部门（片区）", "部门片区", "部门", "部门名称", "汇报人部门", "所属部门"),
                    )
                )
                parsed_company, department = _company_department_from_text(department_text)
                reporter = ExpectedReporter(
                    name=name,
                    company=company or parsed_company,
                    department=department,
                    source_file=staff_path.name,
                    source_row=row_index,
                )
                if name not in reporters:
                    reporters[name] = reporter
        if staff_path and not reporters:
            if active():
                request_sheet_selection(workbook.worksheets, ["staff"], file=staff_path.name)
            warnings.append(f"{staff_path.name} 未识别到应汇报人员名单，请确认表头包含“姓名”或“汇报人”。")
        unused_sheet_notices(workbook.worksheets, used_sheets, staff_path.name)
    finally:
        workbook.close()
    return list(reporters.values())


def _find_expected_reporter_header_row(grid: SheetGrid) -> int | None:
    max_col = min(grid.max_column or 0, 80)
    name_headers = {"姓名", "汇报人", "员工姓名", "人员姓名"}
    for row_index in range(1, min(grid.max_row or 0, 20) + 1):
        values = {_normalize_header(grid.value(row_index, col_index)) for col_index in range(1, max_col + 1)}
        if values & name_headers:
            return row_index
    return None


def _summarize_attendance(
    rows: list[AttendanceSourceRow],
    remark_unit: str = REMARK_UNIT_DAY,
    include_business_trip: bool = False,
    include_workday_business_trip: bool = False,
) -> tuple[list[AttendancePersonSummary], list[AttendanceException]]:
    summaries: OrderedDict[tuple[str, str, str], AttendancePersonSummary] = OrderedDict()
    exceptions: list[AttendanceException] = []
    for row in rows:
        key = (row.company, row.department, row.name)
        summary = summaries.setdefault(key, AttendancePersonSummary(company=row.company, department=row.department, name=row.name))
        summary.hours_per_day = row.hours_per_day
        summary.overtime_valid_months = row.overtime_valid_months
        summary.work_location = row.work_location
        summary.personal_leave_days += row.personal_leave_days
        summary.sick_leave_days += row.sick_leave_days
        summary.paid_leave_days += row.paid_leave_days
        summary.rest_days += row.rest_days
        summary.month_overtime_days[row.day.month] = summary.month_overtime_days.get(row.day.month, 0.0) + row.overtime_days
        summary.rest_hours += row.rest_hours
        summary.month_overtime_hours[row.day.month] = summary.month_overtime_hours.get(row.day.month, 0.0) + row.overtime_hours
        summary.absence_days += row.absence_days
        summary.late_early_count += row.late_count + row.early_count
        summary.late_minutes += row.late_minutes
        summary.early_minutes += row.early_minutes
        summary.out_minutes += row.out_minutes
        summary.workday_business_trip_days += row.workday_business_trip_days
        summary.missing_punch_count += row.missing_punch_count

        remarks = _attendance_row_remarks(
            row,
            remark_unit,
            include_business_trip,
            include_workday_business_trip,
        )
        if remarks:
            summary.remarks.append(f"{row.day.month}.{row.day.day}" + "、".join(remarks))
        for exception_type, value, remark in _attendance_row_exceptions(row, remark_unit, include_business_trip):
            exceptions.append(
                AttendanceException(
                    name=row.name,
                    department=row.department,
                    day=row.day,
                    exception_type=exception_type,
                    value=value,
                    remark=remark,
                    source_file=row.source_file,
                    source_row=row.source_row,
                    is_summary_row=row.is_summary_row,
                )
            )
    return list(summaries.values()), exceptions


def _detect_overtime_slot(row: AttendanceSourceRow) -> str:
    """按计调休时长和最后一条打卡记录判断短时加班时段。"""
    if not row.overtime_days or row.overtime_hours > 3.5:
        return ""
    last_punch = _last_time_in_text(row.punch_record)
    if last_punch is None:
        return ""
    if time(8, 30) <= last_punch <= time(15, 29, 59):
        return "上午"
    if time(15, 30) <= last_punch <= time(20, 30):
        return "下午"
    if last_punch >= time(20, 30, 1) or last_punch <= time(3, 30):
        return "晚上"
    return ""


def _detect_leave_slot(
    row: AttendanceSourceRow,
    leave_days: float | None = None,
    leave_hours: float | None = None,
) -> str:
    """推导半天调休/请假的上午或下午；全天记录不添加时段。"""
    days = row.rest_days if leave_days is None else leave_days
    hours = row.rest_hours if leave_hours is None else leave_hours
    is_half_day = (0 < days <= 0.5) or (hours is not None and 0 < hours <= 4.0)
    if not is_half_day:
        return ""

    split_time = time(12, 30)
    punches = _times_in_text(row.punch_record)
    plan_times = _times_in_text(row.plan_time)
    plan_start = plan_times[0] if len(plan_times) >= 2 else None
    plan_end = plan_times[-1] if len(plan_times) >= 2 else None

    if punches:
        if all(value < split_time for value in punches):
            return "下午"
        if all(value >= split_time for value in punches):
            return "上午"

        # 同时存在上午、下午打卡时，比较班次头尾两侧的缺勤量。
        # 例如计划 09:30~00:00、实际 09:30~15:12，缺勤集中在班次尾部，应判为下午。
        if plan_start is not None and plan_end is not None and plan_start != plan_end:
            day_seconds = 24 * 60 * 60
            start_seconds = (
                plan_start.hour * 3600 + plan_start.minute * 60 + plan_start.second
            )
            end_seconds = plan_end.hour * 3600 + plan_end.minute * 60 + plan_end.second
            crosses_midnight = end_seconds < start_seconds
            if crosses_midnight:
                end_seconds += day_seconds

            def _distance_to_shift(candidate: int) -> int:
                if candidate < start_seconds:
                    return start_seconds - candidate
                if candidate > end_seconds:
                    return candidate - end_seconds
                return 0

            def _on_shift_timeline(value: time) -> int:
                seconds = value.hour * 3600 + value.minute * 60 + value.second
                if not crosses_midnight:
                    return seconds
                candidates = (seconds, seconds + day_seconds)
                return min(candidates, key=_distance_to_shift)

            punch_seconds = tuple(_on_shift_timeline(value) for value in punches)
            start_gap = max(0, min(punch_seconds) - start_seconds)
            end_gap = max(0, end_seconds - max(punch_seconds))
            if end_gap > start_gap:
                return "下午"
            if start_gap > end_gap:
                return "上午"

        # 无法形成完整班次比较时，用最后打卡是否早于下午分界辅助判断。
        last_punch = _last_time_in_text(row.punch_record)
        if last_punch is not None and last_punch < time(15, 30):
            return "下午"
        return "上午"

    # 没有打卡时，仅在计划本身明确为不超过 4 小时的半天班时采用计划时段。
    if plan_start is not None and plan_end is not None and plan_start != plan_end:
        start_seconds = plan_start.hour * 3600 + plan_start.minute * 60 + plan_start.second
        end_seconds = plan_end.hour * 3600 + plan_end.minute * 60 + plan_end.second
        if end_seconds < start_seconds:
            end_seconds += 24 * 60 * 60
        if end_seconds - start_seconds <= 4 * 60 * 60:
            if plan_start < split_time and plan_end <= split_time:
                return "上午"
            if plan_start >= split_time:
                return "下午"

    return "上午"


def _attendance_row_remarks(
    row: AttendanceSourceRow,
    remark_unit: str = REMARK_UNIT_DAY,
    include_business_trip: bool = False,
    include_workday_business_trip: bool = False,
) -> list[str]:
    # 加班、调休、公出支持按小时/按天展示；其余备注内容不受单位影响
    by_hour = remark_unit == REMARK_UNIT_HOUR
    remarks: list[str] = []
    if row.overtime_days:
        prefix = _detect_overtime_slot(row)
        if by_hour:
            remarks.append(f"{prefix}加班{_format_number(row.overtime_hours)}小时")
        else:
            remarks.append(f"{prefix}加班{_format_number(row.overtime_days)}天")
    if row.rest_days:
        prefix = _detect_leave_slot(row)
        if by_hour:
            remarks.append(f"{prefix}调休{_format_number(row.rest_hours)}小时")
        else:
            remarks.append(f"{prefix}调休{_format_number(row.rest_days)}天")
    if include_business_trip and row.out_minutes:
        # 公出按 8 小时/天换算成天展示
        out_days = row.out_minutes / 480
        remarks.append(f"公出{_format_number(out_days)}天")
    if include_workday_business_trip and row.workday_business_trip_days:
        remarks.append(f"出差{_format_number(row.workday_business_trip_days)}天")
    if row.personal_leave_days:
        slot = _detect_leave_slot(
            row,
            leave_days=row.personal_leave_days,
            leave_hours=row.personal_leave_days * STANDARD_HOURS_PER_DAY,
        )
        remarks.append(f"事假{slot}{_format_number(row.personal_leave_days)}天")
    if row.sick_leave_days:
        slot = _detect_leave_slot(
            row,
            leave_days=row.sick_leave_days,
            leave_hours=row.sick_leave_days * STANDARD_HOURS_PER_DAY,
        )
        remarks.append(f"病假{slot}{_format_number(row.sick_leave_days)}天")
    for leave_name, leave_days in row.paid_leave_details.items():
        slot = _detect_leave_slot(
            row,
            leave_days=leave_days,
            leave_hours=leave_days * STANDARD_HOURS_PER_DAY,
        )
        remarks.append(f"{leave_name}{slot}{_format_number(leave_days)}天")
    if row.absence_days:
        remarks.append(f"旷工{_format_number(row.absence_days)}天")
    if row.late_minutes:
        remarks.append(f"迟到{_format_number(row.late_minutes)}分钟")
    elif row.late_count:
        remarks.append(f"迟到{row.late_count}次")
    if row.early_minutes:
        remarks.append(f"早退{_format_number(row.early_minutes)}分钟")
    elif row.early_count:
        remarks.append(f"早退{row.early_count}次")
    if row.missing_punch_count:
        remarks.append(_missing_punch_remark(row))
    return remarks


def _attendance_row_exceptions(
    row: AttendanceSourceRow,
    remark_unit: str = REMARK_UNIT_DAY,
    include_business_trip: bool = False,
) -> list[tuple[str, str, str]]:
    exceptions: list[tuple[str, str, str]] = []
    if row.missing_punch_count:
        exceptions.append(("漏打卡", str(row.missing_punch_count), _missing_punch_remark(row)))
    if row.late_minutes:
        exceptions.append((
            "迟到",
            f"{_format_number(row.late_minutes)}分钟",
            f"迟到{_format_number(row.late_minutes)}分钟",
        ))
    elif row.late_count:
        exceptions.append(("迟到", str(row.late_count), f"迟到{row.late_count}次"))
    if row.early_minutes:
        exceptions.append((
            "早退",
            f"{_format_number(row.early_minutes)}分钟",
            f"早退{_format_number(row.early_minutes)}分钟",
        ))
    elif row.early_count:
        exceptions.append(("早退", str(row.early_count), f"早退{row.early_count}次"))
    if row.absence_days:
        exceptions.append(("旷工", _format_number(row.absence_days), f"旷工{_format_number(row.absence_days)}天"))
    if row.personal_leave_days:
        exceptions.append(("事假", _format_number(row.personal_leave_days), f"事假{_format_number(row.personal_leave_days)}天"))
    if row.sick_leave_days:
        exceptions.append(("病假", _format_number(row.sick_leave_days), f"病假{_format_number(row.sick_leave_days)}天"))
    if row.rest_days:
        exceptions.append(("调休", _format_number(row.rest_days), f"调休{_format_number(row.rest_days)}天"))
    if row.overtime_days:
        prefix = _detect_overtime_slot(row)
        exceptions.append((
            "加班",
            _format_number(row.overtime_days),
            f"{prefix}加班{_format_number(row.overtime_days)}天",
        ))
    if include_business_trip and row.out_minutes:
        # 公出按 8 小时/天换算成天展示
        out_days = row.out_minutes / 480
        exceptions.append((
            "公出",
            f"{_format_number(out_days)}天",
            f"公出{_format_number(out_days)}天",
        ))
    return exceptions


def _missing_punch_remark(row: AttendanceSourceRow) -> str:
    if row.missing_record:
        return row.missing_record
    if row.missing_punch_count == 1:
        plan_start = _first_time_in_text(row.plan_time)
        plan_end = _last_time_in_text(row.plan_time)
        punches = _times_in_text(row.punch_record)
        punch_sides = _punch_sides_for_shift(plan_start, plan_end, punches)
        if len(punches) > 1:
            uncertain_remark = "漏打卡1次（上班或下班待人工确认）"
            if punch_sides is None:
                return uncertain_remark
            if any(punch_sides) and not all(punch_sides):
                # 两侧已有记录时，补卡可能已写回。集团补卡通常为整十分钟或再加一分钟，
                # 仅在一侧命中特征时推断该侧漏卡；两侧同类时不能按最后一条卡反推。
                makeup_sides = {
                    end_side for punch, end_side in zip(punches, punch_sides)
                    if punch.minute % 10 in (0, 1)
                }
                if len(makeup_sides) == 1:
                    return "下班未打卡" if True in makeup_sides else "上班未打卡"
                return uncertain_remark
        if row.overtime_days:
            return "下班未打卡"
        if len(punches) == 1:
            # 单卡且平台已明确迟到/早退时，优先使用该信号，避免半天班等场景被中点误导。
            has_late = bool(row.late_count or row.late_minutes)
            has_early = bool(row.early_count or row.early_minutes)
            if has_late != has_early:
                return "下班未打卡" if has_late else "上班未打卡"
        # 其余场景按完整班次的前后半段判断；计划不完整时不强猜缺卡方向。
        if punch_sides is not None:
            return "上班未打卡" if any(punch_sides) else "下班未打卡"
        return "漏打卡1次"
    return f"漏打卡{row.missing_punch_count}次"


def _summarize_reports(
    weekly_records: list[ReportRecord],
    monthly_records: list[ReportRecord],
    expected_reporters: list[ExpectedReporter],
    week_range: tuple[date, date] | None = None,
    month_range: tuple[date, date] | None = None,
) -> tuple[list[ReportPersonSummary], list[ReportException], list[str]]:
    warnings: list[str] = []
    people = _build_report_people(weekly_records, monthly_records, expected_reporters)
    if not people:
        return [], [], warnings
    summaries = {
        name: ReportPersonSummary(company=company, department=department, name=name)
        for name, (company, department) in people.items()
    }
    exceptions: list[ReportException] = []

    # 用户指定日期范围时，范围开始前提交的周报（属于上一期）不参与本期统计
    weekly_stats_records = weekly_records
    if week_range is not None:
        weekly_stats_records = [record for record in weekly_records if record.report_time.date() >= week_range[0]]

    # 用户指定月报统计范围时，仅范围内的月报记录参与本期统计
    monthly_stats_records = monthly_records
    if month_range is not None:
        monthly_stats_records = [
            record for record in monthly_records if month_range[0] <= record.report_time.date() <= month_range[1]
        ]

    weekly_due_dates, skipped_due_dates = _weekly_due_dates(weekly_stats_records, week_range)
    weekly_by_due = _group_weekly_records(weekly_stats_records, weekly_due_dates)
    expected_weekly_people = _expected_weekly_people(
        weekly_stats_records,
        weekly_by_due,
        monthly_records,
        expected_reporters,
        skipped_due_dates,
    )
    for due_index, due_date in enumerate(weekly_due_dates, start=1):
        due_time = datetime.combine(due_date, time(17, 0))
        period_text = f"第{_chinese_number(due_index)}周"
        for name in sorted(expected_weekly_people):
            person_records = weekly_by_due.get(due_date, {}).get(name, [])
            if not person_records:
                if due_date in skipped_due_dates:
                    continue
                _add_report_exception(
                    summaries[name],
                    exceptions,
                    report_type="周报",
                    period=period_text,
                    exception_type="未写周报",
                    due_time=due_time,
                    report_time=None,
                )
                continue
            first_report = min(person_records, key=lambda item: item.report_time)
            if _is_report_late(first_report.report_time, due_time):
                _add_report_exception(
                    summaries[name],
                    exceptions,
                    report_type="周报",
                    period=period_text,
                    exception_type="周报超时",
                    due_time=due_time,
                    report_time=first_report.report_time,
                    source_file=first_report.source_file,
                    source_row=first_report.source_row,
                )

    monthly_due = _monthly_due_time(weekly_records, monthly_stats_records, month_range)
    monthly_by_name: dict[str, list[ReportRecord]] = {}
    for record in monthly_stats_records:
        monthly_by_name.setdefault(record.name, []).append(record)
    monthly_period_text = _monthly_period_text(monthly_due)
    for name, summary in summaries.items():
        records = monthly_by_name.get(name, [])
        if not records:
            _add_report_exception(
                summary,
                exceptions,
                report_type="月报",
                period=monthly_period_text,
                exception_type="未写月报",
                due_time=monthly_due,
                report_time=None,
            )
            continue
        first_report = min(records, key=lambda item: item.report_time)
        if _is_report_late(first_report.report_time, monthly_due):
            _add_report_exception(
                summary,
                exceptions,
                report_type="月报",
                period=monthly_period_text,
                exception_type="月报超时",
                due_time=monthly_due,
                report_time=first_report.report_time,
                source_file=first_report.source_file,
                source_row=first_report.source_row,
            )

    if week_range is not None and not weekly_due_dates:
        warnings.append("所选日期范围内没有周一，本期未统计周报。")
    elif weekly_records and not weekly_due_dates:
        warnings.append("未能从周报文件名或汇报时间推断周报截止周期，周报未写统计可能不完整。")
    summaries_with_issues = sorted(
        [summary for summary in summaries.values() if _report_issue_count(summary) > 0],
        key=lambda item: (
            item.missing_monthly_count + item.late_monthly_count == 0,
            item.department,
            item.name,
        ),
    )
    return summaries_with_issues, exceptions, warnings


def _build_report_people(
    weekly_records: list[ReportRecord],
    monthly_records: list[ReportRecord],
    expected_reporters: list[ExpectedReporter],
) -> OrderedDict[str, tuple[str, str]]:
    people: OrderedDict[str, tuple[str, str]] = OrderedDict()
    for reporter in expected_reporters:
        people[reporter.name] = (reporter.company, reporter.department)
    for record in weekly_records + monthly_records:
        if record.name not in people or people[record.name][1] == "未填写":
            people[record.name] = (record.company, record.department)
    return people


def _weekly_due_dates(
    records: list[ReportRecord],
    week_range: tuple[date, date] | None = None,
) -> tuple[list[date], set[date]]:
    if week_range is not None:
        # 用户指定范围时，范围内每个周一都是有效截止日，不做首周跳过
        return _mondays_between(*week_range), set()
    if not records:
        return [], set()
    start, end = _report_range_from_records(records)
    due_dates = _mondays_between(start, end)
    skipped = {due_dates[0]} if due_dates and start.weekday() != 0 else set()
    return due_dates, skipped


def _mondays_between(start: date, end: date) -> list[date]:
    first_monday = start + timedelta(days=(7 - start.weekday()) % 7)
    due_dates: list[date] = []
    current = first_monday
    while current <= end:
        due_dates.append(current)
        current += timedelta(days=7)
    return due_dates


def _report_range_from_records(records: list[ReportRecord]) -> tuple[date, date]:
    for record in records:
        parsed = _range_from_filename(record.source_file, record.report_time.year)
        if parsed:
            return parsed
    min_day = min(record.report_time.date() for record in records)
    max_day = max(record.report_time.date() for record in records)
    month_start = min_day.replace(day=1)
    return month_start, max_day


def _range_from_filename(file_name: str, year: int) -> tuple[date, date] | None:
    match = _FILE_PERIOD_RANGE_PATTERN.search(file_name)
    if not match:
        return None
    start_month, start_day, end_month, end_day = (int(part) for part in match.groups())
    start = date(year, start_month, start_day)
    end_year = year + 1 if end_month < start_month else year
    end = date(end_year, end_month, end_day)
    return start, end


def _group_weekly_records(records: list[ReportRecord], due_dates: list[date]) -> dict[date, dict[str, list[ReportRecord]]]:
    grouped: dict[date, dict[str, list[ReportRecord]]] = {}
    if not due_dates:
        return grouped
    due_date_set = set(due_dates)
    for record in sorted(records, key=lambda item: item.report_time):
        target = _weekly_due_date_for_record(record, grouped)
        # 所属周期不在本次统计范围内的不参与统计，留给相邻周期的统计
        if target in due_date_set:
            grouped.setdefault(target, {}).setdefault(record.name, []).append(record)
    return grouped


def _weekly_due_date_for_record(record: ReportRecord, grouped: dict[date, dict[str, list[ReportRecord]]]) -> date:
    report_day = record.report_time.date()
    weekday = report_day.weekday()
    week_monday = report_day - timedelta(days=weekday)
    if weekday == 0:
        return report_day
    if weekday <= 3:
        # 周二到周四交的算刚过去的周一那期的补交（记超时）；
        # 若那期已有更早的报告，则这份是提前交的，算下一期
        if grouped.get(week_monday, {}).get(record.name):
            return week_monday + timedelta(days=7)
        return week_monday
    # 周五起交的算下周一截止的那期
    return week_monday + timedelta(days=7)


def _expected_weekly_people(
    weekly_records: list[ReportRecord],
    weekly_by_due: dict[date, dict[str, list[ReportRecord]]],
    monthly_records: list[ReportRecord],
    expected_reporters: list[ExpectedReporter],
    skipped_due_dates: set[date],
) -> set[str]:
    if expected_reporters:
        return {reporter.name for reporter in expected_reporters}
    expected = {record.name for record in monthly_records}
    for due_date, records_by_name in weekly_by_due.items():
        if due_date not in skipped_due_dates:
            expected.update(records_by_name)
    return expected or {record.name for record in weekly_records}


def _submit_time_text(report_time: datetime, due_time: datetime) -> str:
    time_text = f"{report_time.hour}:{report_time.minute:02d}"
    if report_time.date() == due_time.date():
        return time_text
    return f"{report_time.month}月{report_time.day}日{time_text}"


def _is_report_late(report_time: datetime, due_time: datetime) -> bool:
    return report_time >= due_time + timedelta(minutes=1)


def _monthly_due_time(
    weekly_records: list[ReportRecord],
    monthly_records: list[ReportRecord],
    month_range: tuple[date, date] | None = None,
) -> datetime:
    # 用户明确指定月报统计范围时，直接用 month_range[0] 推算「次月 2 日 17:00」，
    # 不再从 records 推断——避免范围内记录被过滤后回退到 today 导致截止日错位。
    if month_range is not None:
        start = month_range[0]
        next_month = 1 if start.month == 12 else start.month + 1
        next_year = start.year + 1 if start.month == 12 else start.year
        return datetime(next_year, next_month, 2, 17, 0)
    records = monthly_records or weekly_records
    if not records:
        today = date.today()
        return datetime(today.year, today.month, 2, 17, 0)
    start, _end = _report_range_from_records(records)
    year = start.year
    month = start.month
    next_month = 1 if month == 12 else month + 1
    next_year = year + 1 if month == 12 else year
    return datetime(next_year, next_month, 2, 17, 0)


def _monthly_period_text(monthly_due: datetime) -> str:
    month = monthly_due.month - 1
    year = monthly_due.year
    if month == 0:
        month = 12
        year -= 1
    return f"{year}年{month}月"


def _add_report_exception(
    summary: ReportPersonSummary,
    exceptions: list[ReportException],
    *,
    report_type: str,
    period: str,
    exception_type: str,
    due_time: datetime,
    report_time: datetime | None,
    source_file: str = "",
    source_row: int | None = None,
) -> None:
    if exception_type == "未写周报":
        summary.missing_weekly_count += 1
    elif exception_type == "周报超时":
        summary.late_weekly_count += 1
    elif exception_type == "未写月报":
        summary.missing_monthly_count += 1
    elif exception_type == "月报超时":
        summary.late_monthly_count += 1
    remark = f"{period}{exception_type}" if report_type == "周报" else exception_type
    if exception_type in ("周报超时", "月报超时") and report_time is not None:
        remark += f"（{_submit_time_text(report_time, due_time)}提交）"
    summary.remarks.append(remark)
    exceptions.append(
        ReportException(
            name=summary.name,
            department=summary.department,
            report_type=report_type,
            period=period,
            exception_type=exception_type,
            due_time=due_time,
            report_time=report_time,
            source_file=source_file,
            source_row=source_row,
        )
    )


def _report_issue_count(summary: ReportPersonSummary) -> int:
    return summary.missing_weekly_count + summary.late_weekly_count + summary.missing_monthly_count + summary.late_monthly_count


def _write_output_workbook(
    output_file: Path,
    attendance_summaries: list[AttendancePersonSummary],
    attendance_exceptions: list[AttendanceException],
    weekly_records: list[ReportRecord],
    monthly_records: list[ReportRecord],
    report_summaries: list[ReportPersonSummary],
    report_exceptions: list[ReportException],
    temp_dir: Path,
    week_range: tuple[date, date] | None = None,
    month_range: tuple[date, date] | None = None,
    include_business_trip: bool = False,
    include_workday_business_trip: bool = False,
    cancelled: Callable[[], bool] | None = None,
    remark_unit: str = REMARK_UNIT_DAY,
    attendance_history_period: str | None = None,
    attendance_period: str | None = None,
    source_notes: dict[str, str] | None = None,
    provisional_balance: bool = False,
    environment_key: str | None = None,
) -> None:
    template_path = _copy_template(temp_dir)
    workbook = load_workbook(template_path)
    try:
        attendance_ws = workbook["考勤表模板"]
        attendance_ws.title = "考勤统计"
        report_ws = workbook["周月报模板"]
        report_ws.title = "周月报统计"
        _write_attendance_sheet(
            attendance_ws,
            attendance_summaries,
            include_business_trip=include_business_trip,
            include_workday_business_trip=include_workday_business_trip,
            remark_unit=remark_unit,
            history_period=attendance_history_period,
            cancelled=cancelled,
        )
        _write_report_sheet(
            report_ws,
            report_summaries,
            weekly_records,
            monthly_records,
            week_range,
            month_range,
            cancelled=cancelled,
        )
        _write_attendance_detail_sheet(
            workbook,
            attendance_exceptions,
            cancelled=cancelled,
        )
        _write_report_detail_sheet(
            workbook,
            report_exceptions,
            cancelled=cancelled,
        )
        if source_notes is not None:
            if provisional_balance:
                for cell in attendance_ws[2]:
                    if cell.value == "累计剩余加班天数":
                        cell.value = "本期净加班天数（未含期初）"
                        break
            for sheet_name, note in source_notes.items():
                ws = workbook[sheet_name]
                if sheet_name.endswith("明细"):
                    if ws.cell(2, 1).value is None:
                        ws.cell(2, 1).value = note
                        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=ws.max_column)
                    else:
                        ws.cell(1, 1).comment = Comment(note, "HR Toolkit")
                else:
                    ws["A1"] = note
            # Database strings (including HR names and native record IDs) are data.
            for ws in workbook:
                balance_col = next((c.column for c in ws[2] if c.value in {"累计剩余加班天数", "本期净加班天数（未含期初）"}), None) if ws is attendance_ws else None
                for cells in ws.iter_rows(min_row=2):
                    if type(cells[0].value) is not int:
                        continue
                    for cell in cells:
                        if cell.data_type == "f" and cell.column != balance_col:
                            cell.data_type = "s"
        if attendance_history_period or attendance_period:
            workbook.custom_doc_props.append(StringProperty(name=_ATTENDANCE_PERIOD_PROPERTY, value=attendance_history_period or attendance_period))
        if environment_key:
            workbook.custom_doc_props.append(StringProperty(name="HRToolkitReportEnvironment", value=environment_key))
        if attendance_summaries:
            workbook.custom_doc_props.append(StringProperty(name=_ATTENDANCE_RULES_PROPERTY, value=json.dumps([
                {"person": [item.company, item.department, item.name], "valid_months": item.overtime_valid_months,
                 "hours_per_day": item.hours_per_day, "location": item.work_location} for item in attendance_summaries
            ], ensure_ascii=False)))
        _check_cancelled(cancelled)
        workbook.save(output_file)
    finally:
        workbook.close()


def _copy_template(temp_dir: Path) -> Path:
    target = temp_dir / TEMPLATE_RESOURCE
    with open_template_resource(TEMPLATE_RESOURCE) as source, target.open("wb") as output:
        shutil.copyfileobj(source, output)
    return target


def _write_attendance_sheet(
    ws: Worksheet,
    summaries: list[AttendancePersonSummary],
    include_business_trip: bool = False,
    include_workday_business_trip: bool = False,
    *,
    remark_unit: str = REMARK_UNIT_DAY,
    history_period: str | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> None:
    by_hour = remark_unit == REMARK_UNIT_HOUR
    if history_period:
        current = _history_period_value(history_period)
        last = _period_number(current)
        months = max((item.overtime_valid_months for item in summaries), default=3)
        overtime_periods = [_period_from_number(value) for value in range(last - months, last + 1)]
    else:
        max_month = max([4] + [month for summary in summaries for month in summary.month_overtime_days])
        overtime_periods = [(0, month) for month in range(1, max_month + 1)]
    column_count = len(overtime_periods)
    if column_count > 4:
        insert_cols(ws, 13, column_count - 4)
    stat_start_col = 9 + column_count
    rest_header = "调休（小时）" if by_hour else "调休（天）"
    overtime_unit = "小时数" if by_hour else "天数"
    headers = ["序号", "公司", "部门（片区）", "姓名", "事假（天）", "病假（天）", "带薪休假（天）", rest_header]
    include_year = len({period[0] for period in overtime_periods}) > 1
    headers.extend(f"{str(year) + '年' if include_year else ''}{month}月份加班{overtime_unit}"
                   for year, month in overtime_periods)
    headers.extend(["旷工", "迟到/早退（分钟）", "漏打卡", "累计剩余加班天数", "备注"])
    for col_index, header in enumerate(headers, start=1):
        ws.cell(2, col_index).value = header

    max_col = len(headers)
    template_snapshot = snapshot_row(ws, 3, min(ws.max_column, max_col))
    if len(summaries) > 1:
        insert_rows(ws, 4, len(summaries) - 1)
    # 公出、出差各自独立控制；都勾选时，出差紧跟在公出后面。
    out_col_index: int | None = None
    if include_business_trip:
        insert_cols(ws, 9, 1)
        ws.cell(2, 9).value = "公出（天）"
        out_col_index = 9
        stat_start_col += 1
    workday_business_trip_col_index: int | None = None
    if include_workday_business_trip:
        workday_business_trip_col_index = 10 if out_col_index is not None else 9
        insert_cols(ws, workday_business_trip_col_index, 1)
        ws.cell(2, workday_business_trip_col_index).value = "出差"
        stat_start_col += 1
    first_overtime_col = 9 + int(out_col_index is not None) + int(workday_business_trip_col_index is not None)
    worksheet_max_column = ws.max_column
    for offset, summary in enumerate(summaries):
        if offset % 500 == 0:
            _check_cancelled(cancelled)
        row_index = 3 + offset
        apply_row_snapshot(ws, row_index, template_snapshot, translate_formulas=True)
        for col_index in range(1, worksheet_max_column + 1):
            ws.cell(row_index, col_index).value = None
        ws.cell(row_index, 1).value = offset + 1
        ws.cell(row_index, 2).value = summary.company
        ws.cell(row_index, 3).value = summary.department
        ws.cell(row_index, 4).value = summary.name
        ws.cell(row_index, 5).value = _zero_blank(summary.personal_leave_days)
        ws.cell(row_index, 6).value = _zero_blank(summary.sick_leave_days)
        ws.cell(row_index, 7).value = _zero_blank(summary.paid_leave_days)
        ws.cell(row_index, 8).value = _zero_blank(summary.rest_hours if by_hour else summary.rest_days)
        if out_col_index is not None:
            ws.cell(row_index, out_col_index).value = _zero_blank(summary.out_minutes / 480)
        if workday_business_trip_col_index is not None:
            ws.cell(row_index, workday_business_trip_col_index).value = _zero_blank(
                summary.workday_business_trip_days
            )
        month_overtime = summary.month_overtime_hours if by_hour else summary.month_overtime_days
        for column, period in enumerate(overtime_periods, first_overtime_col):
            if summary.period_overtime_hours is not None:
                hours = summary.period_overtime_hours.get(period, 0.0)
                value = hours if by_hour else hours / summary.hours_per_day
            else:
                value = month_overtime.get(period[1], 0.0)
            ws.cell(row_index, column).value = _zero_blank(value)
        ws.cell(row_index, stat_start_col).value = _zero_blank(summary.absence_days)
        # 迟到/早退以"分钟"展示：源表有分钟数据则写分钟，否则留空（不再把"次"兜底为"分钟"）
        late_early_minutes = summary.late_minutes + summary.early_minutes
        if late_early_minutes > 0:
            ws.cell(row_index, stat_start_col + 1).value = _zero_blank(late_early_minutes)
        else:
            ws.cell(row_index, stat_start_col + 1).value = None
        ws.cell(row_index, stat_start_col + 2).value = summary.missing_punch_count or None
        start_ref = f"{get_column_letter(first_overtime_col)}{row_index}"
        end_ref = f"{get_column_letter(first_overtime_col + column_count - 1)}{row_index}"
        rest_ref = f"{get_column_letter(8)}{row_index}"
        if by_hour:
            balance_formula = f"=ROUND((SUM({start_ref}:{end_ref})-{rest_ref})/{summary.hours_per_day},2)"
        else:
            balance_formula = f"=SUM({start_ref}:{end_ref})-{rest_ref}"
        ws.cell(row_index, stat_start_col + 3).value = balance_formula
        remarks = summary.remarks + summary.overtime_review_notes
        ws.cell(row_index, stat_start_col + 4).value = "；".join(remarks) + ("；" if remarks else "")
        _format_row(ws, row_index, worksheet_max_column)
    if not summaries:
        for col_index in range(1, worksheet_max_column + 1):
            ws.cell(3, col_index).value = None
    _format_table(ws, 2, max(3, 2 + len(summaries)), worksheet_max_column)
    for row_index, summary in enumerate(summaries, 3):
        if summary.overtime_review_notes:
            for cell in ws.iter_rows(min_row=row_index, max_row=row_index, max_col=stat_start_col + 4):
                for item in cell:
                    item.fill = PatternFill("solid", fgColor="FFF2CC")
            ws.column_dimensions[get_column_letter(stat_start_col + 4)].width = 60
            note_text = str(ws.cell(row_index, stat_start_col + 4).value or "")
            ws.row_dimensions[row_index].height = min(409, max(ws.row_dimensions[row_index].height or 20, math.ceil(len(note_text) / 28) * 15))
            ws.cell(row_index, stat_start_col + 4).comment = Comment(
                "本行加班/调休余额需要人工核对。工具未自动改为年假或事假，也未用后续月份加班补历史缺额。"
                "请修正原始资料后重新生成；历史问题已人工核对解决时，可删除备注中对应的【加班调休待核对】提示后再结转。",
                "HR Toolkit",
            )
    ws.freeze_panes = "A3"


def _write_report_sheet(
    ws: Worksheet,
    summaries: list[ReportPersonSummary],
    weekly_records: list[ReportRecord],
    monthly_records: list[ReportRecord],
    week_range: tuple[date, date] | None = None,
    month_range: tuple[date, date] | None = None,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> None:
    period_title = _report_title(weekly_records, monthly_records)
    ws["A1"].value = period_title
    template_snapshot = snapshot_row(ws, 3, 10)
    if len(summaries) > 2:
        insert_rows(ws, 5, len(summaries) - 2)
    for offset, summary in enumerate(summaries):
        if offset % 500 == 0:
            _check_cancelled(cancelled)
        row_index = 3 + offset
        apply_row_snapshot(ws, row_index, template_snapshot, translate_formulas=True)
        for col_index in range(1, 11):
            ws.cell(row_index, col_index).value = None
        ws.cell(row_index, 1).value = offset + 1
        ws.cell(row_index, 2).value = summary.company
        ws.cell(row_index, 3).value = summary.department
        ws.cell(row_index, 4).value = summary.name
        ws.cell(row_index, 5).value = summary.missing_weekly_count or None
        ws.cell(row_index, 6).value = summary.late_weekly_count or None
        ws.cell(row_index, 7).value = summary.missing_monthly_count or None
        ws.cell(row_index, 8).value = summary.late_monthly_count or None
        ws.cell(row_index, 9).value = None
        ws.cell(row_index, 10).value = "；".join(summary.remarks)
        _format_row(ws, row_index, 10)
    for row_index in range(3 + len(summaries), 5):
        for col_index in range(1, 11):
            ws.cell(row_index, col_index).value = None
    total_row = 5 + max(0, len(summaries) - 2)
    ws.cell(total_row, 2).value = _report_total_text(weekly_records, week_range)
    ws.cell(total_row, 9).value = None
    _format_table(ws, 2, total_row, 10, set_column_widths=False)
    _write_report_footer(ws, total_row, weekly_records, monthly_records, week_range, month_range)
    if ws.max_column > 10:
        ws.delete_cols(11, ws.max_column - 10)
    ws.freeze_panes = "A3"


def _write_attendance_detail_sheet(
    workbook,
    exceptions: list[AttendanceException],
    *,
    cancelled: Callable[[], bool] | None = None,
) -> None:
    ws = workbook.create_sheet("考勤异常明细")
    headers = ["序号", "部门（片区）", "姓名", "日期", "异常类型", "数值", "说明", "来源文件", "来源行"]
    _write_headers(ws, headers)
    for index, item in enumerate(exceptions, start=1):
        if index % 500 == 0:
            _check_cancelled(cancelled)
        # 汇总格式的源表：row.day 是占位（该月1号），对异常日期无意义
        day_display: Any = item.day
        if item.is_summary_row:
            day_display = "—"
        values = [index, item.department, item.name, day_display, item.exception_type, item.value, item.remark, item.source_file, item.source_row]
        for col_index, value in enumerate(values, start=1):
            ws.cell(index + 1, col_index).value = value
        if not item.is_summary_row:
            ws.cell(index + 1, 4).number_format = "yyyy/m/d"
    _format_table(ws, 1, max(2, len(exceptions) + 1), len(headers))
    ws.column_dimensions["G"].width = 30
    ws.column_dimensions["H"].width = 36


def _write_report_detail_sheet(
    workbook,
    exceptions: list[ReportException],
    *,
    cancelled: Callable[[], bool] | None = None,
) -> None:
    ws = workbook.create_sheet("周月报异常明细")
    headers = ["序号", "部门（片区）", "姓名", "类型", "周期", "异常类型", "截止时间", "汇报时间", "扣款金额", "来源文件", "来源行"]
    _write_headers(ws, headers)
    sorted_exceptions = sorted(exceptions, key=lambda item: (item.report_type != "月报", item.department, item.name, item.period))
    for index, item in enumerate(sorted_exceptions, start=1):
        if index % 500 == 0:
            _check_cancelled(cancelled)
        values = [
            index,
            item.department,
            item.name,
            item.report_type,
            item.period,
            item.exception_type,
            item.due_time,
            item.report_time,
            None,
            item.source_file,
            item.source_row,
        ]
        for col_index, value in enumerate(values, start=1):
            ws.cell(index + 1, col_index).value = value
        ws.cell(index + 1, 7).number_format = "yyyy/m/d h:mm"
        ws.cell(index + 1, 8).number_format = "yyyy/m/d h:mm"
    _format_table(ws, 1, max(2, len(exceptions) + 1), len(headers))
    ws.column_dimensions["J"].width = 36


def _write_headers(ws: Worksheet, headers: list[str]) -> None:
    for col_index, header in enumerate(headers, start=1):
        ws.cell(1, col_index).value = header


_TABLE_SIDE = Side(style="thin", color="000000")
_TABLE_BORDER = Border(left=_TABLE_SIDE, right=_TABLE_SIDE, top=_TABLE_SIDE, bottom=_TABLE_SIDE)
_TABLE_ALIGNMENT = Alignment(horizontal="center", vertical="center", wrap_text=True)
_TABLE_HEADER_FILL = PatternFill("solid", fgColor="FCE4D6")
_TABLE_HEADER_FONT = Font(name="宋体", size=10, bold=True)
_TABLE_NORMAL_FONT = Font(name="宋体", size=10)


def _format_table(ws: Worksheet, min_row: int, max_row: int, max_col: int, *, set_column_widths: bool = True) -> None:
    # 样式是固定的几种，逐格赋值会让 openpyxl 每格都递归哈希样式对象；
    # 样式表只增不改，下标解析一次即可反复使用。
    border_id = cached_style_id(ws, "border", "table_thin", lambda: _TABLE_BORDER)
    alignment_id = cached_style_id(ws, "alignment", "table_center", lambda: _TABLE_ALIGNMENT)
    header_font_id = cached_style_id(ws, "font", "table_header", lambda: _TABLE_HEADER_FONT)
    normal_font_id = cached_style_id(ws, "font", "table_normal", lambda: _TABLE_NORMAL_FONT)
    header_fill_id = cached_style_id(ws, "fill", "table_header_fill", lambda: _TABLE_HEADER_FILL)
    for row_index in range(min_row, max_row + 1):
        is_header = row_index == min_row
        for col_index in range(1, max_col + 1):
            cell = ws.cell(row_index, col_index)
            set_style_ids(
                cell,
                border_id=border_id,
                alignment_id=alignment_id,
                font_id=header_font_id if is_header else normal_font_id,
                fill_id=header_fill_id if is_header else None,
            )
            if isinstance(cell.value, float):
                cell.number_format = "0.##"
    if set_column_widths:
        for col_index in range(1, max_col + 1):
            ws.column_dimensions[get_column_letter(col_index)].width = 14


def _format_row(ws: Worksheet, row_index: int, max_col: int) -> None:
    border_id = cached_style_id(ws, "border", "table_thin", lambda: _TABLE_BORDER)
    alignment_id = cached_style_id(ws, "alignment", "table_center", lambda: _TABLE_ALIGNMENT)
    for col_index in range(1, max_col + 1):
        cell = ws.cell(row_index, col_index)
        set_style_ids(cell, border_id=border_id, alignment_id=alignment_id)
        if isinstance(cell.value, float):
            cell.number_format = "0.##"


def _write_report_footer(
    ws: Worksheet,
    total_row: int,
    weekly_records: list[ReportRecord],
    monthly_records: list[ReportRecord],
    week_range: tuple[date, date] | None = None,
    month_range: tuple[date, date] | None = None,
) -> None:
    approval_row = total_row + 2
    weekly_rule_row = approval_row + 2
    monthly_rule_row = weekly_rule_row + 1

    for row_index in range(total_row + 1, monthly_rule_row + 1):
        for col_index in range(1, 11):
            cell = ws.cell(row_index, col_index)
            cell.value = None
            cell.border = Border()
            cell.fill = PatternFill(fill_type=None)
            cell.font = Font(name="宋体", size=11)
            cell.alignment = Alignment()

    _merge_report_range(ws, total_row, 2, 8)
    _merge_report_range(ws, approval_row, 1, 10)
    _merge_report_range(ws, weekly_rule_row, 4, 8)
    _merge_report_range(ws, monthly_rule_row, 4, 8)

    ws.row_dimensions[total_row].height = 29
    ws.row_dimensions[total_row + 1].height = 19
    ws.row_dimensions[weekly_rule_row].height = None
    ws.row_dimensions[monthly_rule_row].height = None

    ws.cell(approval_row, 1).value = "   审批：                                审核：                                            制表："
    ws.cell(weekly_rule_row, 3).value = "汇报规则："
    ws.cell(weekly_rule_row, 4).value = _weekly_rule_text(weekly_records, week_range)
    ws.cell(monthly_rule_row, 3).value = "月报规则："
    ws.cell(monthly_rule_row, 4).value = _monthly_rule_text(weekly_records, monthly_records, month_range)

    ws.cell(approval_row, 1).font = Font(name="宋体", size=12)
    ws.cell(approval_row, 1).alignment = Alignment(horizontal="left", vertical="center")

    for row_index in (weekly_rule_row, monthly_rule_row):
        ws.cell(row_index, 3).font = Font(name="宋体", size=12)
        ws.cell(row_index, 3).alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.cell(row_index, 4).font = Font(name="宋体", size=12)
        ws.cell(row_index, 4).alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    _restore_report_column_widths(ws)


def _merge_report_range(ws: Worksheet, row_index: int, start_col: int, end_col: int) -> None:
    start = f"{get_column_letter(start_col)}{row_index}"
    end = f"{get_column_letter(end_col)}{row_index}"
    target = f"{start}:{end}"
    for merged_range in list(ws.merged_cells.ranges):
        if (
            merged_range.min_row <= row_index <= merged_range.max_row
            and not (merged_range.max_col < start_col or merged_range.min_col > end_col)
        ):
            ws.unmerge_cells(str(merged_range))
    ws.merge_cells(target)


def _restore_report_column_widths(ws: Worksheet) -> None:
    widths = {
        "A": 4.82407407407407,
        "B": 6.02777777777778,
        "C": 16.0,
        "D": 14.7777777777778,
        "E": 13.8796296296296,
        "F": 13.2777777777778,
        "G": 13.6388888888889,
        "H": 15.5555555555556,
        "I": 10.5,
        "J": 53.6666666666667,
    }
    for column, width in widths.items():
        ws.column_dimensions[column].width = width


def _report_title(weekly_records: list[ReportRecord], monthly_records: list[ReportRecord]) -> str:
    records = weekly_records or monthly_records
    if not records:
        return "周月报汇总"
    start, _end = _report_range_from_records(records)
    return f"{start.year}年{start.month}月份周月报汇总"


def _report_total_text(weekly_records: list[ReportRecord], week_range: tuple[date, date] | None = None) -> str:
    last_due = _last_effective_weekly_due(weekly_records, week_range)
    if last_due is None:
        return "总计"
    return f"总计（周报截止时间{_format_due_date(last_due)} 17:00）"


def _weekly_rule_text(weekly_records: list[ReportRecord], week_range: tuple[date, date] | None = None) -> str:
    due_dates = _effective_weekly_due_dates(weekly_records, week_range)
    base_rule = "周报截止时间为次周周一17:00"
    tail_rule = "17:00:59前正常，17:01起异常；周二至周四补交的计入上一期并记超时，周五起交的计入下一期。"
    if not due_dates:
        return f"{base_rule}；{tail_rule}"
    due_text = "、".join(_format_due_date(day) for day in due_dates)
    return f"{base_rule}；本期截止日期：{due_text}；{tail_rule}"


def _monthly_rule_text(
    weekly_records: list[ReportRecord],
    monthly_records: list[ReportRecord],
    month_range: tuple[date, date] | None = None,
) -> str:
    base_rule = "月报在每月最后一个工作日结束后即可汇报，截止时间为次月2日17:00"
    if not weekly_records and not monthly_records and month_range is None:
        return base_rule + "；17:00:59前正常，17:01起异常。"
    monthly_due = _monthly_due_time(weekly_records, monthly_records, month_range)
    return f"{base_rule}；本期截止日期：{_format_due_date(monthly_due.date())} 17:00；17:00:59前正常，17:01起异常。"


def _effective_weekly_due_dates(
    weekly_records: list[ReportRecord],
    week_range: tuple[date, date] | None = None,
) -> list[date]:
    due_dates, skipped = _weekly_due_dates(weekly_records, week_range)
    return [due_day for due_day in due_dates if due_day not in skipped]


def _last_effective_weekly_due(
    weekly_records: list[ReportRecord],
    week_range: tuple[date, date] | None = None,
) -> date | None:
    due_dates = _effective_weekly_due_dates(weekly_records, week_range)
    if not due_dates:
        return None
    return due_dates[-1]


def _format_due_date(day: date) -> str:
    return f"{day.year}.{day.month}.{day.day}"


def _report_type_from_name(file_name: str, sheet_name: str) -> str | None:
    text = f"{file_name} {sheet_name}"
    if "周报" in text:
        return "weekly"
    if "月报" in text:
        return "monthly"
    return None


def _company_department_from_text(text: str) -> tuple[str, str]:
    if not text:
        return DEFAULT_COMPANY, "未填写"
    parts = [part.strip() for part in _PROJECT_BRACKET_SPLIT_PATTERN.split(text) if part and part.strip()]
    department = parts[-1] if parts else text
    return DEFAULT_COMPANY, department


def _header_value(grid: SheetGrid, row_index: int, headers: dict[str, int], header: str) -> Any:
    col_index = headers.get(_normalize_header(header))
    if col_index is None:
        return None
    return grid.value(row_index, col_index)


def _header_value_any(grid: SheetGrid, row_index: int, headers: dict[str, int], candidates: tuple[str, ...]) -> Any:
    for header in candidates:
        value = _header_value(grid, row_index, headers, header)
        if value is not None:
            return value
    return None


def _normalize_header(value: Any) -> str:
    return _WHITESPACE_PATTERN.sub("", _cell_text(value))



def _number(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = _cell_text(value).replace(",", "").replace("，", "")
    try:
        return float(text)
    except ValueError:
        return 0.0


def _to_days(value: float, hours_per_day: int = STANDARD_HOURS_PER_DAY) -> float:
    if not value:
        return 0.0
    if abs(value) <= 1:
        return round(value, 2)
    return round(value / hours_per_day, 2)


def _to_hours(value: float, hours_per_day: int = STANDARD_HOURS_PER_DAY) -> float:
    """与 _to_days 相同的启发式：不超过 1 的按天记录换算为小时，其余视为小时原样保留。"""
    if not value:
        return 0.0
    if abs(value) <= 1:
        return round(value * hours_per_day, 2)
    return round(value, 2)


def _date_from_value(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        try:
            return from_excel(value).date()
        except Exception:
            return None
    text = _cell_text(value)
    for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%m.%d"):
        try:
            parsed = datetime.strptime(text, pattern)
            if pattern == "%m.%d":
                parsed = parsed.replace(year=date.today().year)
            return parsed.date()
        except ValueError:
            continue
    return None


def _datetime_from_value(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time())
    if isinstance(value, (int, float)):
        try:
            return from_excel(value)
        except Exception:
            return None
    text = _cell_text(value)
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    return None


def _times_in_text(text: str) -> tuple[time, ...]:
    values: list[time] = []
    for match in _TIME_HHMM_PATTERN.finditer(text):
        hour = int(match.group(1))
        minute = int(match.group(2))
        second = int(match.group(3) or 0)
        if hour <= 23:
            values.append(time(hour, minute, second))
    return tuple(values)


def _first_time_in_text(text: str) -> time | None:
    values = _times_in_text(text)
    return values[0] if values else None


def _last_time_in_text(text: str) -> time | None:
    values = _times_in_text(text)
    return values[-1] if values else None


def _punch_sides_for_shift(
    plan_start: time | None,
    plan_end: time | None,
    punches: tuple[time, ...],
) -> tuple[bool, ...] | None:
    """按原顺序判断每条刷卡是否位于班次后半段；信息不足时返回 None。"""
    if plan_start is None or plan_end is None or plan_start == plan_end:
        return None
    if not punches:
        return None

    day_minutes = 24 * 60
    start_minutes = plan_start.hour * 60 + plan_start.minute
    end_minutes = plan_end.hour * 60 + plan_end.minute
    crosses_midnight = end_minutes < start_minutes
    if crosses_midnight:
        end_minutes += day_minutes

    def _distance_to_shift(candidate: int) -> int:
        if candidate < start_minutes:
            return start_minutes - candidate
        if candidate > end_minutes:
            return candidate - end_minutes
        return 0

    def _on_shift_timeline(value: time) -> int:
        minutes = value.hour * 60 + value.minute
        if not crosses_midnight:
            return minutes
        candidates = (minutes, minutes + day_minutes)
        return min(candidates, key=_distance_to_shift)

    shift_midpoint = start_minutes + (end_minutes - start_minutes) / 2
    return tuple(_on_shift_timeline(value) >= shift_midpoint for value in punches)


def _zero_blank(value: float) -> float | None:
    return round(value, 2) if value else None


def _format_number(value: float) -> str:
    value = round(value, 2)
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _chinese_number(value: int) -> str:
    numbers = {
        1: "一",
        2: "二",
        3: "三",
        4: "四",
        5: "五",
        6: "六",
        7: "七",
        8: "八",
        9: "九",
        10: "十",
    }
    return numbers.get(value, str(value))

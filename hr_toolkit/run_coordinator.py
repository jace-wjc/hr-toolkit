"""Framework-neutral project run coordinator used by desktop front ends."""

from __future__ import annotations

import importlib
import inspect
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from . import runlog
from .background_process import (
    BusinessProcessCancelled,
    BusinessProcessError,
    BusinessProcessStartError,
    run_business_process,
    should_use_process,
)
from .common.template_mapping import ERROR_PREFIX as TEMPLATE_SELECTION_PREFIX
from .common.template_mapping import NAME_CONFIRMATION_PREFIX
from .project_run import (
    call_with_project_inputs,
    context_from_call,
    project_batch_is_closed,
    serializable,
)


Callback = Callable[..., None]
PROGRESS_UI_INTERVAL_SECONDS = 0.1


def _confirmation_summary(tool_id: str, message: str) -> str | None:
    # Direct calls send the marker first. Spawned workers include the original
    # exception type before the same marker. Either payload can include cells.
    if message.startswith((
        TEMPLATE_SELECTION_PREFIX,
        f"TemplateSelectionRequired: {TEMPLATE_SELECTION_PREFIX}",
    )):
        return "等待确认模板或业务规则。"
    if tool_id == "personnel_reconcile" and message.startswith((
        NAME_CONFIRMATION_PREFIX,
        f"ValueError: {NAME_CONFIRMATION_PREFIX}",
    )):
        return "等待确认地市、专业或项目名称。"
    return None


@dataclass(frozen=True)
class RunRequest:
    tool_id: str
    tool_name: str
    group_name: str
    description: str
    function: Callable[..., Any] | None
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    function_module: str = ""
    function_name: str = ""

    def resolved(self) -> "RunRequest":
        """Resolve heavy tool imports in the coordinator's worker thread."""
        if self.function is not None:
            return self
        module = importlib.import_module(self.function_module)
        return replace(self, function=getattr(module, self.function_name))


@dataclass(frozen=True)
class RunCallbacks:
    log: Callback = lambda *_args: None
    progress: Callback = lambda *_args: None
    success: Callback = lambda *_args: None
    error: Callback = lambda *_args: None
    stopped: Callback = lambda *_args: None
    finished: Callback = lambda *_args: None


class ProjectRunCoordinator:
    """Own at most one project run and keep its lifecycle off the UI thread."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._cancel_event: threading.Event | None = None
        self._active_batch_id: str | None = None
        # One controller owns one coordinator for the whole desktop session.
        # Once this machine proves that the frozen worker cannot be launched,
        # remember it instead of paying the same failing CreateProcess cost on
        # every subsequent large batch.
        self._process_isolation_available = True
        self._process_isolation_failure = ""

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def active_batch_id(self) -> str | None:
        with self._lock:
            return self._active_batch_id

    @property
    def process_isolation_available(self) -> bool:
        with self._lock:
            return self._process_isolation_available

    @property
    def process_isolation_failure(self) -> str:
        with self._lock:
            return self._process_isolation_failure

    def note_process_start_failure(self, error: BaseException) -> None:
        """Open the session circuit breaker after a proven launch failure."""

        with self._lock:
            self._process_isolation_available = False
            self._process_isolation_failure = str(error)

    def start(self, store: Any, request: RunRequest, callbacks: RunCallbacks) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            cancel_event = threading.Event()
            worker = threading.Thread(
                target=self._run,
                args=(store, request, callbacks, cancel_event),
                daemon=True,
                name=f"HRToolkit-project-{request.tool_id}",
            )
            self._cancel_event = cancel_event
            self._thread = worker
            self._active_batch_id = None
            worker.start()
            return True

    def cancel(self) -> bool:
        with self._lock:
            event = self._cancel_event
            if event is None:
                return False
            event.set()
            return True

    def wait(self, timeout: float | None = None) -> bool:
        with self._lock:
            worker = self._thread
        if worker is None:
            return True
        worker.join(timeout=timeout)
        return not worker.is_alive()

    @staticmethod
    def _payload(result: Any) -> dict[str, Any]:
        if hasattr(result, "to_dict") and callable(result.to_dict):
            value = result.to_dict()
        elif isinstance(result, dict):
            value = result
        else:
            value = {"result": result}
        return serializable(value)

    def _business_call(
        self,
        request: RunRequest,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        cancel_event: threading.Event,
        callbacks: RunCallbacks,
    ) -> tuple[dict[str, Any], bool]:
        request = request.resolved()
        call_kwargs = dict(kwargs)
        call_kwargs.pop("cancelled", None)
        call_kwargs.pop("progress_callback", None)
        progress_state: dict[str, Any] = {"last": 0.0, "pending": None, "phase": ""}

        def report_progress(current: int, total: int, message: str) -> None:
            payload = (int(current), int(total), str(message))
            progress_state["pending"] = payload
            now = time.monotonic()
            complete = payload[1] > 0 and payload[0] >= payload[1]
            phase = payload[2].partition("】")[0] if payload[2].startswith("【") else ""
            phase_changed = request.tool_id == "material_collector" and phase != progress_state["phase"]
            if (
                not complete
                and not phase_changed
                and now - float(progress_state["last"]) < PROGRESS_UI_INTERVAL_SECONDS
            ):
                return
            progress_state["last"] = now
            progress_state["phase"] = phase
            progress_state["pending"] = None
            callbacks.progress(*payload)

        def flush_progress() -> None:
            payload = progress_state["pending"]
            if payload is not None:
                progress_state["pending"] = None
                callbacks.progress(*payload)

        bound = inspect.signature(request.function).bind_partial(*args, **call_kwargs)
        load_arguments = {
            name: value
            for name, value in bound.arguments.items()
            if name not in {"output_dir", "cancelled", "progress_callback"}
        }
        use_process = (
            self.process_isolation_available
            and should_use_process(request.tool_id, (), load_arguments)
        )
        if use_process:
            try:
                result = run_business_process(
                    module_name=request.function.__module__,
                    function_name=request.function.__name__,
                    args=args,
                    kwargs=call_kwargs,
                    cancel_event=cancel_event,
                    on_progress=report_progress,
                )
            except BusinessProcessStartError as exc:
                self.note_process_start_failure(exc)
                fallback_message = (
                    "独立后台进程不可用，已自动切换兼容后台模式继续处理。"
                )
                callbacks.log(fallback_message)
                runlog.log_line(f"{fallback_message} 原因：{exc}")
            else:
                flush_progress()
                return result.payload, True

        thread_call_kwargs = dict(call_kwargs)
        parameters = inspect.signature(request.function).parameters
        if "cancelled" in parameters:
            thread_call_kwargs["cancelled"] = cancel_event.is_set
        if "progress_callback" in parameters:
            thread_call_kwargs["progress_callback"] = report_progress
        result = request.function(*args, **thread_call_kwargs)
        flush_progress()
        return self._payload(result), False

    def _run(
        self,
        store: Any,
        request: RunRequest,
        callbacks: RunCallbacks,
        cancel_event: threading.Event,
    ) -> None:
        started_at = time.monotonic()
        draft = None
        started = False
        batch_id: str | None = None
        try:
            if cancel_event.is_set():
                raise BusinessProcessCancelled("本次处理已停止。")
            request = request.resolved()
            if cancel_event.is_set():
                raise BusinessProcessCancelled("本次处理已停止。")
            sources, _parameters, _legacy_output = context_from_call(
                request.function,
                request.args,
                request.kwargs,
            )
            draft = store.create_draft(
                group_name=request.group_name,
                tool_id=request.tool_id,
                tool_name=request.tool_name,
                business_description=request.description,
                business_period=time.strftime("%Y-%m-%d"),
                retain_sources=False,
                defer_directories=True,
            )
            batch_id = draft.summary.id
            with self._lock:
                self._active_batch_id = batch_id
            if request.tool_id == "material_collector":
                callbacks.log(f"开始 {request.tool_name}（资料库只读检索，原件保留在原目录）")
            elif request.function_module == "hr_toolkit.tools.database_statistics":
                callbacks.log(f"开始 {request.tool_name}（内网直连，按选定月份和部门生成统计及核验表）")
            else:
                callbacks.log(
                    f"开始 {request.tool_name}（{len(sources)} 个资料来源，仅读取原文件，项目只保存结果）"
                )

            progress_state = {"last": 0.0, "phase": ""}

            def import_progress(event: Any) -> None:
                now = time.monotonic()
                phase = str(getattr(event, "phase", "") or "")
                scanned = int(getattr(event, "files_scanned", 0) or 0)
                completed = int(getattr(event, "files_completed", 0) or 0)
                total = getattr(event, "files_total", None)
                force = phase != progress_state["phase"] or phase == "finalizing"
                if not force and now - float(progress_state["last"]) < 0.25:
                    return
                progress_state["last"] = now
                progress_state["phase"] = phase
                text = f"正在检查原文件：已发现 {scanned} 个文件"
                callbacks.progress(completed, int(total or 0), text)

            # Explicitly selected historical summaries may contain manual edits.
            # All other inputs retain the existing strict reuse checks.
            current_version_roles = frozenset()
            if (request.tool_id == "personnel_change_merge"
                and getattr(request.function, "__module__", "") == "hr_toolkit.tools.personnel_change_merge"
                and getattr(request.function, "__name__", "") == "merge_personnel_changes"):
                current_version_roles = frozenset({"template_path"})
            elif (request.tool_id == "data_statistics"
                  and getattr(request.function, "__module__", "") == "hr_toolkit.tools.data_statistics"
                  and getattr(request.function, "__name__", "") == "generate_data_statistics_reports"):
                current_version_roles = frozenset({"existing_summary_path"})
            elif request.function_module == "hr_toolkit.tools.database_statistics":
                current_version_roles = frozenset({"baseline_file"})
            replacements = store.reference_run_sources(
                batch_id,
                sources,
                cancelled=cancel_event.is_set,
                on_progress=import_progress,
                current_version_roles=current_version_roles,
            )
            if cancel_event.is_set():
                raise BusinessProcessCancelled("本次处理已停止。")
            if current_version_roles and replacements.get("template_path"):
                callbacks.log("已使用当前选择的汇总表，原文件由用户自行保存。")
            if "existing_summary_path" in current_version_roles and replacements.get("existing_summary_path"):
                callbacks.log("已读取当前选择的历史考勤汇总，将按抵扣状态结转余额，原表不会被修改。")
            # Renaming needs a result copy before execution. Reuse its existing
            # read-only preview to validate configuration before making that copy.
            if getattr(request.function, "__module__", "") in {"hr_toolkit.tools.folder_rename", "hr_toolkit.tools.rename_plan"}:
                preview = inspect.signature(request.function).bind(*request.args, **request.kwargs)
                preview.arguments["dry_run"] = True
                preview.arguments["cancelled"] = cancel_event.is_set
                with store.run_temporary_directory():
                    request.function(*preview.args, **preview.kwargs)
                if cancel_event.is_set():
                    raise BusinessProcessCancelled("本次处理已停止。")
            store.start_batch(batch_id)
            started = True
            result_dir = store.result_directory(batch_id)
            call_args, call_kwargs = call_with_project_inputs(
                request.function,
                request.args,
                request.kwargs,
                replacements,
                result_dir,
                store,
                batch_id,
            )
            with store.run_temporary_directory():
                payload, isolated = self._business_call(
                    request, call_args, call_kwargs, cancel_event, callbacks,
                )
            if cancel_event.is_set():
                raise BusinessProcessCancelled("本次处理已停止。")
            store.verify_run_sources(batch_id)
            material_progress = request.tool_id == "material_collector"
            if material_progress:
                callbacks.progress(0, 2, "【登记结果】已完成 0/2 项；正在登记结果文件")
            store.register_results(batch_id, result_dir)
            if material_progress:
                callbacks.progress(1, 2, "【登记结果】已完成 1/2 项；正在保存批次状态")
            if cancel_event.is_set():
                raise BusinessProcessCancelled("本次处理已停止。")
            store.mark_success(batch_id)
            if material_progress:
                callbacks.progress(2, 2, "【登记结果】已完成 2/2 项；结果文件和批次状态均已保存")
            elapsed = time.monotonic() - started_at
            runlog.log_line(
                f"完成 {request.tool_name}，耗时 {elapsed:.1f} 秒"
                + ("（独立进程）" if isolated else "（后台线程）")
            )
            callbacks.success(payload, result_dir, elapsed, isolated)
        except BaseException as exc:
            stopped = cancel_event.is_set() or isinstance(exc, BusinessProcessCancelled)
            message = str(exc)
            confirmation = _confirmation_summary(request.tool_id, message)
            failure_reason = confirmation or message
            finalization_error: BaseException | None = None
            rename_recovery_hint = ""
            if batch_id is not None:
                try:
                    if store.discard_unmaterialized_batch(batch_id):
                        # Template/configuration checks stopped before the tool
                        # created output. There is no failed result batch to keep.
                        batch_id = None
                    elif started:
                        if stopped:
                            store.mark_stopped(batch_id)
                        else:
                            store.mark_failed(batch_id, failure_reason)
                        if getattr(request.function, "__module__", "") == "hr_toolkit.tools.rename_plan":
                            recovery_dir = store.quarantine_dir / batch_id
                            if recovery_dir.is_dir():
                                rename_recovery_hint = f"未完成的改名结果和记录已转存至项目隔离目录，请保留：{recovery_dir}"
                                callbacks.log(rename_recovery_hint)
                    elif draft is not None:
                        store.move_to_trash(batch_id)
                    if batch_id is not None and not project_batch_is_closed(store, batch_id):
                        raise RuntimeError("项目批次仍未进入安全结束状态。")
                except BaseException as project_exc:
                    finalization_error = project_exc
                    if confirmation:
                        # The chained exception would include the confirmation payload.
                        runlog.log_line(f"保存项目批次状态失败：{type(project_exc).__name__}")
                    else:
                        runlog.log_exception("保存项目批次状态失败", project_exc)
            if finalization_error is not None:
                callbacks.error(
                    RuntimeError(
                        f"处理失败，且项目未能安全结案：{failure_reason}；{finalization_error}"
                    )
                )
            elif stopped:
                callbacks.stopped()
            else:
                if confirmation:
                    runlog.log_line(f"{request.tool_name}：{confirmation}")
                else:
                    if isinstance(exc, BusinessProcessError) and exc.remote_traceback:
                        runlog.log_line(exc.remote_traceback)
                    runlog.log_exception(f"{request.tool_name} 失败", exc)
                callbacks.error(RuntimeError(f"{exc}\n{rename_recovery_hint}") if rename_recovery_hint else exc)
        finally:
            if batch_id is not None:
                store.release_run_sources(batch_id)
            with self._lock:
                self._active_batch_id = None
                self._cancel_event = None
                self._thread = None
            callbacks.finished()

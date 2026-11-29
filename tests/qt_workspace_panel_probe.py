"""Exercise production three-column geometry without opening saved projects."""
from __future__ import annotations
import os
from pathlib import Path
import sys
import json
import tempfile
import time
from unittest.mock import patch

os.environ.update(QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software", QT_QUICK_CONTROLS_STYLE="Basic", HR_TOOLKIT_SKIP_UPDATE="1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hr_toolkit.gui_qt.compat import QApplication, QObject, Property, QSettings, Slot, QUrl, QT_MAJOR, Qt
from hr_toolkit.gui_qt.controller import AppController
if QT_MAJOR == 6:
    from PySide6.QtCore import QEventLoop, QPoint, QPointF, QTimer
    from PySide6.QtQml import QQmlApplicationEngine, QQmlEngine, QQmlExpression
    from PySide6.QtQuick import QQuickWindow
    from PySide6.QtTest import QTest
else:
    from PySide2.QtCore import QEventLoop, QPoint, QPointF, QTimer
    from PySide2.QtQml import QQmlApplicationEngine, QQmlEngine, QQmlExpression
    from PySide2.QtQuick import QQuickWindow
    from PySide2.QtTest import QTest

os.environ["QT_QUICK_CONTROLS_STYLE"] = "Default" if QT_MAJOR == 5 else "Basic"


def wait_for_events(milliseconds):
    # PySide2 5.15.2.1 does not expose QTest.qWait. A local event loop keeps
    # animations/timers running on both Qt versions without blocking sleep.
    loop = QEventLoop()
    QTimer.singleShot(milliseconds, loop.quit)
    execute = getattr(loop, "exec", None) or loop.exec_
    execute()


def capture_window(window):
    picture = window.grabWindow()
    if picture.isNull():
        # Qt 5's macOS software backend exposes the window but cannot grab
        # its backing store. Render the same content through the item API.
        grab = window.contentItem().grabToImage()
        assert grab, "Unable to request a rendered content image"
        ready = []
        grab.ready.connect(lambda: ready.append(True))
        deadline = time.monotonic() + 2
        while not ready and time.monotonic() < deadline:
            wait_for_events(10)
        assert ready, "Timed out rendering the content image"
        picture = grab.image()
    assert not picture.isNull(), "Both window and content capture failed"
    return picture


class Controller(AppController):
    @Slot()
    def start(self):
        pass

    @Property(bool, notify=AppController.projectChanged)
    def hasProject(self):
        return True

    @Property(str, notify=AppController.projectChanged)
    def projectName(self):
        return "2026年9月人事月度工作"


def main():
    application = QApplication([])
    output = Path(tempfile.mkdtemp(prefix="hr-workspace-responsive-"))
    # The attendance geometry checks exercise file import regardless of the
    # operator's last selected source.
    attendance_settings = QSettings(str(output / "attendance-reports.ini"), QSettings.IniFormat)
    attendance_settings.setValue("source", "files")
    with patch("hr_toolkit.gui_qt.database_reporting.QSettings", return_value=attendance_settings):
        controller = Controller()
    controller._save_workspace_preferences = lambda: True
    controller.refreshWorkspace = lambda: None
    controller._workspace_generation = 1
    controller._apply_workspace_items(1, [{"path": "/virtual/" + str(i), "name": "项目文件%d.xlsx" % i,
        "isDir": False, "depth": 0, "expanded": False, "hasChildren": False, "detail": "XLSX"} for i in range(100)])
    engine = QQmlApplicationEngine()
    errors = []
    engine.warnings.connect(lambda messages: errors.extend(error.toString() for error in messages))
    engine.rootContext().setContextProperty("controller", controller)
    engine.setInitialProperties({"width": 1400, "height": 820})
    qml = Path(__file__).resolve().parents[1] / "hr_toolkit/gui_qt/qml/Main.qml"
    engine.load(QUrl.fromLocalFile(str(qml)))
    assert engine.rootObjects(), errors
    root = engine.rootObjects()[0]
    panel = root.findChild(QObject, "workspaceDrawer")
    pane = root.findChild(QObject, "mainPane")
    sidebar = root.findChild(QObject, "sidebar")
    scroll = root.findChild(QObject, "mainScroll")
    content = root.findChild(QObject, "contentColumn")
    chrome_button = root.findChild(QObject, "workspaceToggleButton")
    form_scroll = root.findChild(QObject, "formScroll")
    # Qt 5 may apply screen/DPI sizing during creation and start with the
    # sidebar collapsed. The threshold scenarios explicitly require it pinned.
    root.setWidth(1400)
    root.setHeight(820)
    sidebar.setProperty("pinned", True)
    frames = []
    visual_refs = []
    warning_contexts = []
    reported_error_count = 0

    def nodes(item):
        return [item] + [node for child in item.childItems() for node in nodes(child)]

    def check_controls():
        items = nodes(pane)
        # PySide2 can invalidate retained child wrappers when a temporary
        # ancestor wrapper is collected, even while the QML item is alive.
        # Keep the traversed visual hierarchy alive for this isolated probe.
        visual_refs.extend(items)
        for item in items:
            ancestor = item
            in_scrolling_form = False
            while ancestor and ancestor != pane:
                if ancestor == form_scroll and form_scroll.property("needsHorizontalScroll"):
                    in_scrolling_form = True
                    break
                ancestor = ancestor.parentItem()
            if in_scrolling_form:
                column = root.findChild(QObject, "formColumn")
                if item.isVisible() and item.inherits("QQuickControl"):
                    x = item.mapToItem(column, QPointF(0, 0)).x()
                    assert x >= -1 and x + item.width() <= column.width() + 1
                continue  # Offscreen children remain reachable by horizontal scrolling.
            if item.isVisible() and item.inherits("QQuickControl"):
                x = item.mapToItem(pane, QPointF(0, 0)).x()
                assert x >= -1 and x + item.width() <= pane.width() + 1, (
                    controller.currentTool, root.width(), item.metaObject().className(),
                    item.property("text"), x, item.width(), pane.width())
        bottom = 0
        for section in content.childItems():
            if section.isVisible() and section.height() > 0:
                assert section.y() >= bottom - 1, "Content cards overlap vertically"
                assert section.width() <= content.width() + 1
                bottom = section.y() + section.height()
        assert bottom <= content.height() + 1, "Last content card is outside the scrolling extent"

    def sample(duration=230):
        nonlocal reported_error_count
        widths = []
        for _ in range(max(1, duration // 10)):
            wait_for_events(10)
            application.processEvents()
            assert pane.width() >= 0 and panel.width() >= 0
            assert panel.x() >= pane.x() + pane.width() - 1.5, "Right pane overlaps the core"
            assert abs(pane.x() + pane.width() + panel.width() - root.width()) < 2
            assert content.width() <= scroll.property("availableWidth") + 1
            if panel.width() > 1:
                assert pane.width() >= 639, "Right pane squeezed the core below its budget"
            assert chrome_button.x() + chrome_button.width() <= panel.x() + 1
            widths.append(panel.width())
        # Collect warnings across scenarios, then fail at the end. A single
        # old-Qt warning must not hide the next affected tool from the CI log.
        if len(errors) > reported_error_count:
            warning_contexts.append((controller.currentTool, root.width(), root.height(),
                                     errors[reported_error_count:]))
            reported_error_count = len(errors)
        frames.append({"window": root.width(), "center": pane.width(), "right": panel.width(),
                       "opened": panel.property("opened"), "requested": controller.workspaceExpanded,
                       "tool": controller.currentTool})
        return widths

    sample(30)
    assert panel.width() == 0
    # The Windows failure was emitted by this initially hidden dialog. Keep
    # warnings fatal and also exercise its wrapped/scrolling content explicitly.
    update_prompt = root.findChild(QObject, "updatePromptDialog")
    for prompt in (
        {"available": False, "currentVersion": "0.9.7"},
        {"available": True, "version": "0.9.8", "currentVersion": "0.9.7", "notes": ["功能更新", "界面体验优化"]},
        {"available": True, "version": "0.9.8", "currentVersion": "0.9.7", "manual": True,
         "mandatory": True, "notes": ["用于检查更新说明换行及滚动。" * 6] * 80},
        {"available": True, "version": "0.9.8", "currentVersion": "0.9.7",
         "notes": ["用于检查更新说明换行及滚动。" * 6] * 80},
        {"available": True, "version": "0.9.8", "currentVersion": "0.9.7",
         "mandatory": True, "notes": []},
    ):
        update_prompt.showPrompt(prompt)
        for width, window_height in ((760, 600), (760, 820), (1400, 820)):
            root.setWidth(width)
            root.setHeight(window_height)
            sample(50)
            height = update_prompt.property("height")
            assert 0 < height <= min(520 if prompt["available"] else 320, root.height() * 0.84)
            sample(30)
            assert abs(update_prompt.property("height") - height) < 1
            primary = update_prompt.findChild(QObject, "updatePromptPrimary")
            assert primary is not None and primary.isVisible()
            body = update_prompt.property("contentItem")
            footer = update_prompt.property("footer")
            footer_top = footer.mapToScene(QPointF(0, 0)).y()
            for section in body.childItems():
                if section.isVisible():
                    bottom = section.y() + section.height()
                    assert bottom <= body.height() + 1, (
                        "Update prompt content exceeds its body", width, window_height,
                        section.metaObject().className(), bottom, body.height())
                    assert section.mapToScene(QPointF(0, section.height())).y() <= footer_top, (
                        "Update prompt content overlaps its buttons", width, window_height)
        update_prompt.close()
    history = root.findChild(QObject, "releaseNotesDialog")
    history.showNotes({"currentVersion": "0.9.7", "entries": [
        {"version": "0.9.7", "notes": ["很长的更新记录需要正确换行。" * 6] * 80},
        {"version": "0.9.6", "notes": ["短更新说明"]},
    ]})
    for width, window_height in ((760, 600), (760, 820), (1400, 820)):
        root.setWidth(width); root.setHeight(window_height)
        sample(50)
        body = history.property("contentItem")
        footer = history.property("footer")
        assert 0 < history.property("height") <= min(520, root.height() * 0.84)
        for section in body.childItems():
            if section.isVisible():
                assert section.y() + section.height() <= body.height() + 1
                assert section.mapToScene(QPointF(0, section.height())).y() <= footer.mapToScene(QPointF(0, 0)).y()
    history.close()
    sample(30)
    QTest.mouseClick(root, Qt.LeftButton, Qt.NoModifier,
        QPoint(int(chrome_button.x() + chrome_button.width() / 2), int(chrome_button.y() + chrome_button.height() / 2)))
    opening = sample()
    assert 400 <= panel.property("panelWidth") <= 480
    assert any(0 < width < opening[-1] - 1 for width in opening)
    assert all(a <= b + 1 for a, b in zip(opening, opening[1:]))
    root.setWidth(1320); sample()
    assert panel.property("opened")
    root.setWidth(1280); sample()
    assert not panel.property("opened") and not controller.workspaceExpanded
    for width in (1300, 1380, 1320, 1400):
        root.setWidth(width); sample(50)
        assert not panel.property("opened"), "Resize reopened the panel without user input"
    panel.open(); sample()
    assert panel.property("opened")
    root.setWidth(760); root.setHeight(600); sample()
    assert panel.width() == 0 and not controller.workspaceExpanded
    root.setWidth(1400); root.setHeight(820); sample()
    assert not panel.property("opened")
    panel.open(); sample()
    panel.close(); closing = sample()
    assert all(a >= b - 1 for a, b in zip(closing, closing[1:]))
    for width in (760, 1600):
        root.setWidth(width); sample()
        assert panel.width() == 0 and not controller.workspaceExpanded
    root.setWidth(1200); sidebar.setProperty("pinned", False); sample()
    panel.open(); sample()
    assert panel.property("opened")
    sidebar.setProperty("pinned", True); sample()
    assert not panel.property("opened") and not controller.workspaceExpanded
    sidebar.setProperty("pinned", False); sample()
    assert not panel.property("opened")
    panel.open(); sample()
    search = root.findChild(QObject, "workspaceSearchField")
    search.forceActiveFocus(Qt.TabFocusReason)
    QTest.keyClick(root, Qt.Key_Escape); sample()
    assert not controller.workspaceExpanded

    # Core forms use the same responsive width while the panel animates.
    sidebar.setProperty("pinned", True)
    tools = [item["id"] for group in controller.navGroups for item in group["items"]]
    for tool in tools:
        controller.selectTool(tool)
        controller._input_model.set_items([{"name": "待处理的较长文件名%d.xlsx" % i,
            "path": "/virtual/input/%d.xlsx" % i, "kind": "xlsx", "detail": "测试资料"} for i in range(100)])
        controller._log_model.append_batch([{"time": "12:00", "text": "用于检查窄窗口日志换行与滚动区域的长内容。" * 8,
            "level": "info"} for _ in range(5)])
        root.setWidth(1400); sample()
        panel.open()
        for width in (1400, 1240, 760):
            root.setWidth(width); sample()
            check_controls()
            if tool == "data_statistics":
                option_controls = [root.findChild(QObject, name) for name in
                                   ("attendanceUnit", "attendanceBusinessTrip", "attendanceWorkdayTrip")]
                assert all(option is not None and option.isVisible() for option in option_controls), (
                    "File import attendance options are not visible"
                )
                visual_refs.extend(option_controls)
                last = option_controls[-1]
                assert abs(last.x() + last.width() + 40 - last.parentItem().width()) <= 1, "Attendance options lost their right inset"
                for left, right in zip(option_controls, option_controls[1:]):
                    assert left.x() + left.width() <= right.x(), "Attendance options overlap"
                    assert abs(left.y() + left.height() / 2 - right.y() - right.height() / 2) <= 1
                if form_scroll.property("needsHorizontalScroll"):
                    form_scroll.setProperty("contentX", form_scroll.property("contentWidth") - form_scroll.width())
                    sample(50)
                    last = option_controls[-1]
                    x = last.mapToItem(form_scroll, QPointF(0, 0)).x()
                    assert x >= -1 and x + last.width() <= form_scroll.width() + 1, "Last option is unreachable"
                    form_scroll.setProperty("contentX", 0)
            picture = capture_window(root)
            picture.save(str(output / (tool + "-" + str(width) + ".png")))
    controller.selectTool("material_collector")
    for mode in ("person_folder", "flat_ocr"):
        controller.setFieldValue("library_mode", mode)
        for collect_all in (False, True):
            controller.setFieldValue("collect_all", collect_all)
            for width in (760, 1400):
                root.setWidth(width); sample()
                check_controls()
    # Release on Windows Qt 5 exposed a log delegate height loop. Exercise
    # variable-height rows during rapid resize and reuse, not only static logs.
    controller.selectTool("data_statistics")
    log_list = root.findChild(QObject, "logList")
    log_entries = [
        {"time": "12:00:00" if i % 2 else "12:00", "level": ("muted", "info", "warning", "error", "warning_emphasis")[i % 5],
         "text": ("短日志", "需要随宽度换行的长日志。" * 20,
                  "explicit\nline break", "long_unbroken_path_" * 30)[i % 4]}
        for i in range(120)
    ]
    controller._log_model.set_items(log_entries)
    sample(50)
    main_flickable = scroll.property("contentItem")
    main_flickable.setProperty("contentY", max(0, main_flickable.property("contentHeight") - main_flickable.height()))
    sample(50)

    def check_log_rows():
        items = nodes(log_list)
        visual_refs.extend(items)
        # Pooled delegates can retain visible=True and stale coordinates on
        # Qt 6.11. Query the view's active index mapping, not its child pool.
        # Dynamic PySide calls discard this invokable's QQuickItem* return;
        # a QML expression preserves it on both supported Qt bindings.
        expression = QQmlExpression(QQmlEngine.contextForObject(log_list), log_list, "")
        active_rows = []
        for index in range(log_list.property("count")):
            expression.setExpression("itemAtIndex(%d)" % index)
            value, undefined = expression.evaluate()
            assert not expression.hasError() and not undefined
            active_rows.append(value)
        rows = sorted((item for item in active_rows if item is not None), key=lambda item: item.y())
        visual_refs.extend(rows)
        assert rows, ("No instantiated log rows", log_list.property("count"), log_list.property("contentY"))
        previous_bottom = None
        for row in rows:
            text = next(item for item in row.childItems() if item.objectName() == "logText")
            emphasized = row.property("emphasized")
            inset = 6 if emphasized else 0
            assert abs(row.width() - log_list.width()) < 1
            assert text.width() > 0 and abs(text.x() + text.width() + inset - row.width()) < 1
            assert abs(row.height() - max(25, text.property("implicitHeight") + (12 if emphasized else 4))) < 1
            background = next(item for item in row.childItems() if item.objectName() == "logWarningBackground")
            assert background.property("visible") == emphasized
            assert text.y() >= 0 and text.y() + text.height() <= row.height() + 1
            if previous_bottom is not None:
                assert row.y() >= previous_bottom - 1, ("Wrapped log rows overlap", root.width(),
                    log_list.property("contentY"), previous_bottom,
                    [(r.y(), r.height()) for r in rows])
            previous_bottom = row.y() + row.height()
            assert text.property("readOnly") and text.property("selectByMouse")
            assert text.property("selectByKeyboard") and text.property("persistentSelection")
        return rows

    for widths in (range(1400, 759, -40), range(760, 1401, 40)):
        for width in widths:
            root.setWidth(width)
            sample(20)
        for position in ("start", "end"):
            if position == "start":
                log_list.positionViewAtBeginning()
            else:
                log_list.positionViewAtEnd()
            sample(50)
            check_log_rows()
    # Reset/repopulate and append while at the tail exercise recycled text.
    for entries in (log_entries[:1], log_entries):
        controller._log_model.set_items(entries)
        sample(50)
        controller._log_model.append_batch([{"time": "12:34:56", "text": "新增日志\n第二行", "level": "success"}])
        sample(50)
        rows = check_log_rows()
        text = next(item for item in rows[-1].childItems() if item.objectName() == "logText")
        text.selectAll()
        assert text.property("selectedText") == text.property("text")
        text.deselect()
    sample(30)
    assert not errors, warning_contexts or errors
    (output / "geometry.json").write_text(json.dumps(frames, ensure_ascii=False, indent=2), encoding="utf-8")
    print("responsive workspace: non-overlap, animation, explicit reopen, focus and core widths OK", flush=True)
    print(str(output), flush=True)
    controller.close()
    # This isolated process checks layout, not native application shutdown.
    os._exit(0)


if __name__ == "__main__":
    main()

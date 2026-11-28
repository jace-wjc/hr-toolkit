import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15

Card {
    id: panel
    property var backend: controller.databaseReporting
    property bool actionsEnabled: controller.selectionEnabled
    property var saved: backend.values()
    property var companies: []
    property var departments: []
    property bool expanded: false
    property bool allDepartments: !!saved.all_departments
    implicitHeight: fields.implicitHeight + 32
    height: implicitHeight

    function peopleLabel(count) {
        if (backend.coverageState === "pending") return Ui.text("待查询")
        if (backend.coverageState === "loading") return Ui.text("查询中…")
        if (backend.coverageState !== "ready" || count === null || count === undefined) return Ui.text("人数未获取")
        return Ui.text(String(count) + " 人")
    }
    function saveDate(field, key) {
        var parsed = field.parseDate(field.text)
        backend.setValue(key, parsed ? field.dateText(parsed) : field.text.trim())
    }
    function loadScope() {
        var seen = Object.create(null), list = [], state = backend.values()
        var rows = backend.organisations
        for (var i = 0; i < rows.length; i++) {
            var item = rows[i], key = String(item.company)
            if (!seen[key]) {
                seen[key] = true
                list.push({key: key, label: String(item.company_name || key), people: peopleLabel(item.company_count)})
            }
        }
        companies = list
        company.currentIndex = findItem(list, state.company)
        loadDepartments(state.company, state.dept)
    }
    function findItem(list, key) {
        for (var i = 0; i < list.length; i++) if (list[i].key === key) return i
        return -1
    }
    function loadDepartments(unit, selected) {
        var list = [], seen = Object.create(null), rows = backend.organisations
        for (var i = 0; i < rows.length; i++) {
            var r = rows[i], key = String(r.dept)
            if (String(r.company) === unit && !seen[key]) {
                seen[key] = true
                var count = panel.saved.children ? (r.flat ? null : r.subtree_count) : r.department_count
                list.push({key: key, label: String(r.dept_name || key) + "  ·  " + key, people: peopleLabel(count)})
            }
        }
        departments = list
        department.currentIndex = findItem(list, selected)
    }
    Component.onCompleted: {
        loadScope()
        backend.activate()
    }
    Connections {
        target: panel.backend
        function onScopeChanged() { panel.loadScope() }
        function onCoverageChanged() { panel.loadScope() }
        function onValuesRestored() {
            var previousChildren = !!panel.saved.children
            panel.saved = panel.backend.values()
            panel.allDepartments = !!panel.saved.all_departments
            if (previousChildren !== !!panel.saved.children) panel.loadScope()
        }
    }
    Connections {
        target: Ui
        function onLanguageChanged() { panel.loadScope() }
    }
    Column {
        id: fields
        anchors { left: parent.left; right: parent.right; top: parent.top; margins: 16 }
        spacing: 12
        Column {
            width: parent.width
            spacing: 10
            enabled: panel.actionsEnabled && !panel.backend.busy
            RowLayout {
                width: parent.width
                Label { text: Ui.text("统计归属月"); color: Ui.color("text") }
                AppDateField {
                    id: reportingMonth
                    monthOnly: true; updateTextOnPick: false
                    text: panel.saved.month || ""; placeholderText: "YYYY-MM"
                    Layout.preferredWidth: 122; Layout.minimumWidth: 96
                    Accessible.name: Ui.text("统计归属月")
                    onEditingFinished: if (!choosingDate) panel.saveDate(reportingMonth, "month")
                    onDatePicked: function(value) { panel.backend.setValue("month", value) }
                }
                Item { Layout.fillWidth: true }
                AppButton { text: "连接设置"; variant: "link"; onClicked: connectionDialog.showSettings() }
            }
            GridLayout {
                width: parent.width
                columns: width >= 720 ? 2 : 1
                columnSpacing: 24
                rowSpacing: 16
                Column {
                    Layout.fillWidth: true; Layout.minimumWidth: 0; Layout.preferredWidth: 400
                    Layout.alignment: Qt.AlignTop
                    spacing: 8
                    Column {
                        visible: panel.saved.grain !== "month"
                        width: parent.width
                        spacing: 8
                        RowLayout {
                            width: parent.width
                            Label { text: Ui.text("考勤日报日期范围"); color: Ui.color("text") }
                            Item { Layout.fillWidth: true }
                            AppButton {
                                visible: !!panel.saved.custom_day_range
                                text: "恢复自然月"; variant: "link"; implicitHeight: 24
                                onClicked: panel.backend.resetAttendanceDates()
                            }
                        }
                        RowLayout {
                            width: parent.width
                            AppDateField {
                                id: attendanceStart
                                updateTextOnPick: false
                                text: panel.saved.day_start || ""; placeholderText: "YYYY-MM-DD"
                                Layout.fillWidth: true; Layout.minimumWidth: 104
                                Accessible.name: Ui.text("考勤日报开始日期")
                                onEditingFinished: if (!choosingDate) panel.saveDate(attendanceStart, "day_start")
                                onDatePicked: function(value) { panel.backend.setValue("day_start", value) }
                            }
                            Label { text: Ui.text("至"); color: Ui.color("muted") }
                            AppDateField {
                                id: attendanceEnd
                                updateTextOnPick: false
                                text: panel.saved.day_end || ""; placeholderText: "YYYY-MM-DD"
                                Layout.fillWidth: true; Layout.minimumWidth: 104
                                Accessible.name: Ui.text("考勤日报结束日期")
                                onEditingFinished: if (!choosingDate) panel.saveDate(attendanceEnd, "day_end")
                                onDatePicked: function(value) { panel.backend.setValue("day_end", value) }
                            }
                        }
                        Label {
                            width: parent.width; wrapMode: Text.Wrap; color: Ui.color("muted")
                            text: Ui.text("日期可跨月，起止日均包含。范围内的考勤日报计入所选归属月。")
                        }
                    }
                    RowLayout {
                        width: parent.width
                        spacing: 8
                        AppButton {
                            id: queryButton
                            text: panel.backend.coverageState === "loading" ? "查询中…" : "查询"
                            variant: "primary"
                            onClicked: {
                                queryButton.forceActiveFocus()
                                panel.backend.query()
                            }
                        }
                        AppButton { text: "重置"; onClicked: panel.backend.resetPeriod() }
                        Item { Layout.fillWidth: true }
                    }
                    Label {
                        visible: panel.backend.coverageState === "pending" && !panel.backend.message
                        width: parent.width; wrapMode: Text.Wrap; color: Ui.color("muted")
                        text: Ui.text("点击「查询」获取单位、部门和人数。")
                    }
                }
                Column {
                    Layout.fillWidth: true; Layout.minimumWidth: 0; Layout.preferredWidth: 360
                    Layout.alignment: Qt.AlignTop
                    spacing: 8
                    Label { text: Ui.text("单位"); color: Ui.color("text") }
                    AppComboBox {
                        id: company
                        enabled: panel.companies.length > 0
                        width: parent.width; model: panel.companies; textRole: "label"; translateOptions: false
                        trailingTextRole: "people"
                        displayText: currentIndex < 0 ? Ui.text("选择单位") : currentText
                        onActivated: function(index) {
                            var unit = panel.companies[index].key
                            panel.backend.setValue("company", unit)
                            panel.backend.setValue("dept", "")
                            panel.loadDepartments(unit, "")
                        }
                    }
                    RowLayout {
                        width: parent.width
                        Label { text: Ui.text("部门"); color: Ui.color("text") }
                        Item { Layout.fillWidth: true }
                        AppCheckBox {
                            text: "本单位全部部门"; checked: panel.allDepartments
                            onToggled: { panel.allDepartments = checked; panel.backend.setValue("all_departments", checked) }
                        }
                    }
                    AppComboBox {
                        id: department
                        visible: !panel.allDepartments
                        enabled: panel.departments.length > 0
                        width: parent.width; model: panel.departments; textRole: "label"; translateOptions: false
                        trailingTextRole: "people"
                        displayText: currentIndex < 0 ? Ui.text("选择部门") : currentText
                        onActivated: function(index) { panel.backend.setValue("dept", panel.departments[index].key) }
                    }
                    AppCheckBox {
                        visible: !panel.allDepartments
                        text: "包含下级部门"; checked: !!panel.saved.children
                        onToggled: panel.backend.setValue("children", checked)
                    }
                    Label {
                        visible: panel.companies.length > 0 && panel.backend.coverageState === "ready"
                        width: parent.width; wrapMode: Text.Wrap; color: Ui.color("muted")
                        text: Ui.text("人数为当前条件下有考勤记录的员工去重数。0 人表示没有匹配人员。")
                    }
                }
            }
            AppButton {
                text: panel.expanded ? "收起统计条件与历史核验" : "统计条件与历史核验"
                variant: "link"; onClicked: panel.expanded = !panel.expanded
            }
            Column {
                visible: panel.expanded; width: parent.width; spacing: 8
                Repeater {
                    model: [
                        {k:"grain", label:"考勤来源", names:["自动（优先日报）", "考勤日报", "考勤月报"], keys:["auto","day", "month"]},
                        {k:"confirm", label:"考勤确认状态", names:["全部", "未确认", "已确认"], keys:["all", "0", "1"]},
                        {k:"wage", label:"月报工资引用", names:["全部", "未引用", "已引用"], keys:["all", "0", "1"]},
                        {k:"units", label:"字段换算", names:["现行文件口径", "按字段单位"], keys:["legacy", "native"]},
                        {k:"rest_unit", label:"按字段单位时的调休", names:["天", "小时"], keys:["days", "hours"]},
                        {k:"hours", label:"默认日工时", names:["7 小时", "8 小时"], keys:[7,8]},
                        {k:"valid_months", label:"默认加班有效期", names:["3 个月", "6 个月", "12 个月"], keys:[3,6,12]},
                        {k:"opening_mode", label:"加班期初", names:["按已配置的期初来源", "已确认本期无结转"], keys:["auto","zero"]},
                        {k:"remark_unit", label:"异常备注单位", names:["天", "小时"], keys:["day","hour"]}
                    ]
                    RowLayout {
                        width: parent.width
                        property var item: modelData
                        Label { Layout.preferredWidth: 128; text: Ui.text(item.label); color: Ui.color("text") }
                        AppComboBox {
                            Layout.fillWidth: true; model: item.names
                            currentIndex: Math.max(0,item.keys.indexOf(panel.saved[item.k]))
                            onActivated: function(index) { panel.backend.setValue(item.k, item.keys[index]) }
                        }
                    }
                }
                AppCheckBox { text: "备注显示公出"; checked: !!panel.saved.out; onToggled: panel.backend.setValue("out", checked) }
                AppCheckBox { text: "备注显示工作日出差"; checked: !!panel.saved.trip; onToggled: panel.backend.setValue("trip", checked) }
                Label {
                    width: parent.width; wrapMode: Text.Wrap; color: Ui.color("muted")
                    text: Ui.text("周报日期默认按自然月，月报提交窗口默认延至次月 2 日。")
                }
                Repeater {
                    model: [{label:"周报日期", k:"week"}, {label:"月报提交日期", k:"month"}]
                    RowLayout {
                        width: parent.width
                        property string keyName: modelData.k
                        Label { text: Ui.text(modelData.label); color: Ui.color("text") }
                        AppTextField { Layout.fillWidth: true; implicitWidth: 94; placeholderText: Ui.text("起 YYYY-MM-DD"); text: panel.saved[keyName+"_start"] || ""; onEditingFinished: panel.backend.setValue(keyName+"_start",text.trim()) }
                        AppTextField { Layout.fillWidth: true; implicitWidth: 94; placeholderText: Ui.text("止 YYYY-MM-DD"); text: panel.saved[keyName+"_end"] || ""; onEditingFinished: panel.backend.setValue(keyName+"_end",text.trim()) }
                    }
                }
                RowLayout {
                    width: parent.width
                    Label { text: Ui.text("提交截至"); color: Ui.color("text") }
                    AppTextField { Layout.fillWidth: true; placeholderText: Ui.text("默认运行时刻，可填 YYYY-MM-DD HH:MM:SS"); text: panel.saved.as_of || ""; onEditingFinished: panel.backend.setValue("as_of",text.trim()) }
                }
                Flow {
                    width: parent.width; spacing: 8
                    AppButton { text: "选择同环境历史对照表"; onClicked: panel.backend.chooseBaseline() }
                    AppButton { visible: !!panel.backend.baseline; text: "清除对照表"; variant: "link"; onClicked: panel.backend.clearBaseline() }
                }
                Label { visible: !!panel.backend.baseline; width: parent.width; wrapMode: Text.WrapAnywhere; color: Ui.color("text"); text: panel.backend.baseline }
            }
        }
        Label {
            visible: !!text
            width: parent.width
            wrapMode: Text.Wrap
            textFormat: Text.PlainText
            color: panel.backend.messageLevel === "error" ? Ui.color("error") : Ui.color("muted")
            text: Ui.text(panel.backend.message)
        }
    }
    DatabaseConnectionDialog { id: connectionDialog; backend: panel.backend }
}

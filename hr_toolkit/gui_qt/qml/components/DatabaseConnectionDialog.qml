import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15

AppDialog {
    id: dialog
    property var backend
    property var current: ({})
    property bool advanced: false
    property string operation: ""
    readonly property bool windows: Qt.platform.os === "windows"
    readonly property bool useWindowsAuth: windows && method.currentIndex === 0
    parent: Overlay.overlay
    anchors.centerIn: parent
    width: Math.min(520, parent ? parent.width - 32 : 520)
    height: Math.min(advanced ? 720 : 540, parent ? parent.height - 32 : 540)
    title: "内网连接设置"
    showCloseButton: !backend.busy
    closePolicy: backend.busy ? Popup.NoAutoClose : Popup.CloseOnEscape
    function showSettings() {
        loadDraft(backend.settings())
        open()
    }
    function loadDraft(connection) {
        backend.discardConnectionTest()
        current = connection
        connectionName.text = current.name || ""
        host.text = current.server || ""
        catalog.text = current.database || ""
        method.currentIndex = windows && current.windows_auth === false ? 1 : 0
        userField.text = current.user || ""
        password.text = ""
        trust.checked = !!current.trust_certificate
        for (var i = 0; i < views.count; i++) {
            var row = views.itemAt(i)
            if (row)
                row.value = current[row.keyName] || ""
        }
        advanced = false
        operation = ""
    }
    function selectSavedConnection(index) {
        var selected = backend.connections[index]
        if (!selected)
            return
        var changed = index !== backend.activeConnectionIndex
        if (backend.selectConnection(selected.id)) {
            loadDraft(backend.settings())
            if (changed)
                operation = "switch"
        } else {
            operation = "switch"
        }
    }
    function submit(action) {
        var settings = {
            id: current.id || "", revision: current.revision || "", name: connectionName.text,
            server: host.text, database: catalog.text, user: userField.text,
            windows_auth: dialog.useWindowsAuth, trust_certificate: trust.checked
        }
        for (var i = 0; i < views.count; i++) {
            var row = views.itemAt(i)
            if (row)
                settings[row.keyName] = row.value
        }
        operation = action
        if (action === "test")
            backend.testConnection(settings, password.text)
        else
            backend.saveConnection(settings, password.text)
    }
    onClosed: {
        password.clear()
        if (backend)
            backend.discardConnectionTest()
    }
    Connections {
        target: dialog.backend
        function onConfigSaved(profileId, revision) {
            if (dialog.opened) {
                dialog.current = {id: profileId, revision: revision}
                password.clear()
            }
        }
    }
    contentItem: ColumnLayout {
        spacing: 10
        ScrollView {
            id: scroll
            Layout.fillWidth: true; Layout.fillHeight: true; clip: true
            contentWidth: availableWidth
            Column {
                width: scroll.availableWidth; spacing: 8; enabled: !dialog.backend.busy
                Label { text: Ui.text("已保存的连接"); color: Ui.color("text") }
                RowLayout {
                    width: parent.width
                    AppComboBox {
                        objectName: "attendanceConnectionPicker"
                        Layout.fillWidth: true
                        Layout.minimumWidth: 0
                        Accessible.name: Ui.text("已保存的连接")
                        model: dialog.backend.connections
                        textRole: "name"
                        translateOptions: false
                        currentIndex: dialog.current.id ? dialog.backend.activeConnectionIndex : -1
                        displayText: currentIndex < 0 ? Ui.text("选择连接") : currentText
                        enabled: count > 0
                        onActivated: function(index) { dialog.selectSavedConnection(index) }
                    }
                    AppButton {
                        visible: !!dialog.current.id
                        text: "新增连接"
                        variant: "link"
                        onClicked: {
                            dialog.loadDraft({})
                            connectionName.forceActiveFocus()
                        }
                    }
                }
                Label { text: Ui.text("连接名"); color: Ui.color("text") }
                AppTextField {
                    id: connectionName
                    width: parent.width
                    Accessible.name: Ui.text("连接名")
                    placeholderText: Ui.text("例如 测试环境")
                }
                Label { text: Ui.text("SQL Server 实例或地址"); color: Ui.color("text") }
                AppTextField { id: host; width: parent.width; placeholderText: Ui.text("主机名、主机名\\实例 或 地址,端口") }
                Label { text: Ui.text("数据库名称"); color: Ui.color("text") }
                AppTextField { id: catalog; width: parent.width }
                Label { text: Ui.text("身份验证"); color: Ui.color("text") }
                AppComboBox {
                    id: method
                    width: parent.width
                    model: dialog.windows ? ["Windows 当前账号", "SQL Server 账号"] : ["SQL Server 账号"]
                }
                AppTextField { id: userField; visible: !dialog.useWindowsAuth; width: parent.width; placeholderText: Ui.text("用户名") }
                AppTextField {
                    id: password; visible: !dialog.useWindowsAuth; width: parent.width
                    echoMode: TextInput.Password; placeholderText: Ui.text("密码，沿用此连接已保存的密码可留空")
                }
                AppCheckBox { id: trust; text: "信任服务器证书"; }
                AppButton { text: advanced ? "收起可选报表来源" : "配置可选报表来源"; variant: "link"; onClicked: advanced = !advanced }
                Label {
                    width: parent.width; visible: advanced; color: Ui.color("muted"); wrapMode: Text.Wrap
                    text: Ui.text("基础考勤可直接生成。以下仅填写已按字段约定提供的表或视图，例如 dbo.ReportSubmissions。")
                }
                Repeater {
                    id: views
                    model: [{k:"directory",label:"授权组织目录"}, {k:"day_results",label:"考勤日结果"},
                            {k:"month_results",label:"考勤月结果"}, {k:"staff",label:"本期统计人员名单（四张表共用）"},
                            {k:"roster",label:"逐期应报名单"}, {k:"submissions",label:"原始汇报提交"},
                            {k:"exceptions",label:"已发布逐期异常"}, {k:"opening",label:"已抵扣的分月期初余额"},
                            {k:"rules",label:"人员日工时与加班有效期"}]
                    Column {
                        visible: dialog.advanced; width: parent.width; spacing: 4
                        property string keyName: modelData.k
                        property alias value: viewField.text
                        Label { text: Ui.text(modelData.label); color: Ui.color("text") }
                        AppTextField { id: viewField; width: parent.width; placeholderText: Ui.text("架构名.对象名") }
                    }
                }
            }
        }
        Label {
            Layout.fillWidth: true
            visible: !!dialog.operation && !!text
            wrapMode: Text.Wrap
            textFormat: Text.PlainText
            text: Ui.text(dialog.backend.message)
            color: {
                switch (dialog.backend.messageLevel) {
                case "success": return Ui.color("accent")
                case "error": return Ui.color("error")
                case "warning": return Ui.color("warning7")
                default: return Ui.color("text")
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            AppButton { text: "打开运行日志"; variant: "link"; visible: !!dialog.operation; onClicked: controller.openRunLog() }
            Item { Layout.fillWidth: true }
            AppButton { text: "关闭"; enabled: !dialog.backend.busy; onClicked: dialog.close() }
            AppButton {
                text: dialog.backend.busy && dialog.operation === "test" ? "正在测试…" : "测试连接"
                enabled: !dialog.backend.busy
                onClicked: dialog.submit("test")
            }
            AppButton {
                text: dialog.backend.busy && dialog.operation === "save" ? "正在保存…" : "保存"
                variant: "primary"
                enabled: !dialog.backend.busy
                onClicked: dialog.submit("save")
            }
        }
    }
}

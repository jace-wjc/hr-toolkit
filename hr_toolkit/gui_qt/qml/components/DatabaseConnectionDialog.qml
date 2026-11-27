import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15

AppDialog {
    id: dialog
    property var backend
    property var current: ({})
    property bool advanced: false
    parent: Overlay.overlay
    anchors.centerIn: parent
    width: Math.min(520, parent ? parent.width - 32 : 520)
    height: Math.min(advanced ? 720 : 540, parent ? parent.height - 32 : 540)
    title: "内网连接设置"
    showCloseButton: !backend.busy
    closePolicy: backend.busy ? Popup.NoAutoClose : Popup.CloseOnEscape
    function showSettings() {
        current = backend.settings()
        host.text = current.server || ""
        catalog.text = current.database || ""
        method.currentIndex = current.windows_auth === false ? 1 : 0
        userField.text = current.user || ""
        password.text = ""
        trust.checked = !!current.trust_certificate
        for (var i = 0; i < views.count; i++) {
            var row = views.itemAt(i)
            row.value = current[row.keyName] || ""
        }
        advanced = false
        open()
    }
    onClosed: password.clear()
    Connections { target: dialog.backend; function onConfigSaved() { if (dialog.opened) dialog.close() } }
    contentItem: ColumnLayout {
        spacing: 10
        ScrollView {
            id: scroll
            Layout.fillWidth: true; Layout.fillHeight: true; clip: true
            contentWidth: availableWidth
            Column {
                width: scroll.availableWidth; spacing: 8; enabled: !dialog.backend.busy
                Label { text: Ui.text("SQL Server 实例或地址"); color: Ui.color("text") }
                AppTextField { id: host; width: parent.width; placeholderText: "主机名、主机名\\实例 或 地址,端口" }
                Label { text: Ui.text("数据库名称"); color: Ui.color("text") }
                AppTextField { id: catalog; width: parent.width }
                Label { text: Ui.text("身份验证"); color: Ui.color("text") }
                AppComboBox { id: method; width: parent.width; model: ["Windows 当前账号", "SQL Server 账号"] }
                AppTextField { id: userField; visible: method.currentIndex === 1; width: parent.width; placeholderText: "用户名" }
                AppTextField {
                    id: password; visible: method.currentIndex === 1; width: parent.width
                    echoMode: TextInput.Password; placeholderText: "密码，沿用此连接已保存的密码可留空"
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
                        AppTextField { id: viewField; width: parent.width; placeholderText: "架构名.对象名" }
                    }
                }
            }
        }
        Label { Layout.fillWidth: true; wrapMode: Text.Wrap; color: Ui.color("muted"); text: dialog.backend.message }
        RowLayout {
            Layout.fillWidth: true
            Item { Layout.fillWidth: true }
            AppButton { text: "取消"; enabled: !dialog.backend.busy; onClicked: dialog.close() }
            AppButton {
                text: "测试并保存"; variant: "primary"; enabled: !dialog.backend.busy
                onClicked: {
                    var settings = {server:host.text, database:catalog.text, user:userField.text,
                                    windows_auth:method.currentIndex===0, trust_certificate:trust.checked}
                    for (var i = 0; i < views.count; i++) {
                        var row = views.itemAt(i)
                        settings[row.keyName] = row.value
                    }
                    dialog.backend.saveAndTest(settings, password.text)
                    password.clear()
                }
            }
        }
    }
}

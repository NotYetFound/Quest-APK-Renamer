import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Item {
    id: root
    objectName: "inspectorPage"
    property color textPrimary: "#eeeeee"
    property color textSecondary: "#939393"
    property color line: "#2f2f36"
    property color panel: "#1a1a1e"
    property color accent: "#4b90cc"
    property int pageMargin: 30
    property int tabIndex: 0

    Connections {
        target: fileDialogController
        function onFileSelected(purpose, url) {
            if (purpose === "inspectApk")
                inspectorController.inspectApk(url)
        }
        function onSaveSelected(purpose, url) {
            if (purpose === "inspectionExport")
                inspectorController.exportAnalysis(url)
        }
    }

    Connections {
        target: inspectorController
        // A fresh inspection always starts on the Overview tab.
        function onAnalysisChanged() {
            if (!inspectorController.hasAnalysis)
                root.tabIndex = 0
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: root.pageMargin
        anchors.rightMargin: root.pageMargin
        anchors.topMargin: 16
        anchors.bottomMargin: 26
        spacing: 12

        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            Item { Layout.fillWidth: true }
            AppButton {
                text: "Use Dashboard APK"
                enabled: appController.hasBundle
                         && !inspectorController.isBusy
                         && !appController.isBusy
                         && !bulkController.isBusy
                tip: "Inspect the APK currently selected on the Dashboard"
                onClicked: inspectorController.inspectPath(appController.apkPath)
            }
            AppButton {
                text: "Choose APK…"
                primary: !inspectorController.hasAnalysis
                enabled: !inspectorController.isBusy
                         && !appController.isBusy
                         && !bulkController.isBusy
                onClicked: fileDialogController.chooseApk(
                    "inspectApk",
                    "Choose an APK to inspect",
                    inspectorController.apkPath || appController.lastSourceFolder
                )
            }
            AppButton {
                visible: inspectorController.isBusy
                text: "Cancel safely"
                tip: "Stop the inspection at the next safe point"
                onClicked: inspectorController.cancel()
            }
            AppButton {
                visible: inspectorController.hasAnalysis && !inspectorController.isBusy
                text: "Copy summary"
                quiet: true
                tip: "Copy the overview and signing details as text"
                onClicked: inspectorController.copySummary()
            }
            AppButton {
                visible: inspectorController.tone === "error" && !inspectorController.isBusy
                text: "Report a bug"
                quiet: true
                onClicked: appController.reportBug()
            }
            AppButton {
                visible: inspectorController.hasAnalysis && !inspectorController.isBusy
                text: "Export JSON…"
                onClicked: fileDialogController.saveJson(
                    "inspectionExport",
                    "Export " + inspectorController.exportFileName,
                    inspectorController.exportFileName,
                    inspectorController.apkPath
                )
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.fillHeight: true
            radius: 3
            color: inspectorDrop.containsDrag ? "#202025" : root.panel
            border.width: 1
            border.color: inspectorDrop.containsDrag ? root.accent : root.line
            Behavior on color { ColorAnimation { duration: 100 } }

            DropArea {
                id: inspectorDrop
                anchors.fill: parent
                enabled: !inspectorController.isBusy
                onDropped: drop => {
                    if (drop.hasUrls && drop.urls.length > 0)
                        inspectorController.inspectApk(drop.urls[0])
                }
            }

            ColumnLayout {
                anchors.fill: parent
                spacing: 0

                TabBar {
                    id: tabs
                    Layout.fillWidth: true
                    Layout.preferredHeight: 42
                    visible: inspectorController.hasAnalysis
                    background: Rectangle { color: "#17171a" }
                    // One-directional: the page owns tabIndex; the bar follows and reports clicks.
                    Binding { target: tabs; property: "currentIndex"; value: root.tabIndex }
                    onCurrentIndexChanged: if (root.tabIndex !== currentIndex) root.tabIndex = currentIndex

                    Repeater {
                        model: ["Overview", "Signing", "Permissions", "Rename preview"]
                        TabButton {
                            id: tabButton
                            required property string modelData
                            text: modelData
                            contentItem: InspectorText {
                                text: tabButton.text
                                color: tabButton.checked ? root.textPrimary : "#858585"
                                font.pixelSize: 13
                                font.weight: tabButton.checked ? Font.DemiBold : Font.Normal
                                horizontalAlignment: Text.AlignHCenter
                                verticalAlignment: Text.AlignVCenter
                            }
                            background: Rectangle {
                                color: tabButton.checked ? "#202025" : "transparent"
                                Rectangle {
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.bottom: parent.bottom
                                    height: tabButton.checked ? 2 : 0
                                    color: root.accent
                                }
                            }
                        }
                    }
                }

                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: inspectorController.hasAnalysis ? 1 : 0
                    color: root.line
                }

                Item {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    visible: !inspectorController.hasAnalysis
                    Column {
                        anchors.centerIn: parent
                        width: Math.min(parent.width - 80, 470)
                        spacing: 9
                        InspectorText {
                            width: parent.width
                            text: inspectorController.isBusy ? "Inspecting APK…" : "No inspection results yet"
                            color: root.textPrimary
                            font.pixelSize: 17
                            font.weight: Font.DemiBold
                            horizontalAlignment: Text.AlignHCenter
                        }
                        InspectorText {
                            width: parent.width
                            text: inspectorController.status
                                  + (inspectorController.isBusy
                                     ? "  " + Math.round(inspectorController.progress * 100) + "%"
                                     : "")
                            color: inspectorController.tone === "warning" ? "#e3b74a"
                                 : inspectorController.tone === "error" ? "#e5706a"
                                 : root.textSecondary
                            font.pixelSize: 12
                            wrapMode: Text.WordWrap
                            horizontalAlignment: Text.AlignHCenter
                            lineHeight: 1.25
                        }
                    }
                }

                ThinProgress {
                    visible: inspectorController.isBusy
                    Layout.fillWidth: true
                    value: inspectorController.progress
                    fillColor: root.accent
                }

                StackLayout {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    visible: inspectorController.hasAnalysis
                    currentIndex: root.tabIndex

                    PageScroller {
                        id: overviewScroll
                        page: overviewColumn
                        topInset: 0
                        bottomInset: 12
                        ColumnLayout {
                            id: overviewColumn
                            width: overviewScroll.width
                            spacing: 0
                            Repeater {
                                model: inspectorController.overviewRows
                                delegate: InspectorValueRow {
                                    required property var modelData
                                    Layout.fillWidth: true
                                    label: modelData.label
                                    value: modelData.value
                                }
                            }
                            InspectorText {
                                Layout.fillWidth: true
                                Layout.leftMargin: 18
                                Layout.rightMargin: 18
                                Layout.topMargin: 16
                                Layout.bottomMargin: 5
                                text: "FILE HASHES"
                                color: "#aaaaaa"
                                font.pixelSize: 11
                                font.weight: Font.DemiBold
                                font.letterSpacing: 1
                            }
                            Repeater {
                                model: inspectorController.hashRows
                                delegate: InspectorValueRow {
                                    required property var modelData
                                    Layout.fillWidth: true
                                    label: modelData.label
                                    value: modelData.value
                                    monospace: true
                                }
                            }
                        }
                    }

                    PageScroller {
                        id: signingScroll
                        page: signingColumn
                        topInset: 0
                        bottomInset: 12
                        ColumnLayout {
                            id: signingColumn
                            width: signingScroll.width
                            spacing: 0
                            Repeater {
                                model: inspectorController.signingRows
                                delegate: InspectorValueRow {
                                    required property var modelData
                                    Layout.fillWidth: true
                                    label: modelData.label
                                    value: modelData.value
                                    monospace: modelData.label.indexOf("SHA") >= 0
                                }
                            }
                        }
                    }

                    ColumnLayout {
                        spacing: 0
                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: 36
                            color: "#17171a"
                            RowLayout {
                                anchors.fill: parent
                                anchors.leftMargin: 14
                                anchors.rightMargin: 14
                                InspectorText { text: "TYPE"; color: "#aaaaaa"; font.pixelSize: 11; Layout.preferredWidth: 90 }
                                InspectorText { text: "PERMISSION OR FEATURE"; color: "#aaaaaa"; font.pixelSize: 11; Layout.fillWidth: true }
                                InspectorText { text: "REQUIRED"; color: "#aaaaaa"; font.pixelSize: 11; Layout.preferredWidth: 70; horizontalAlignment: Text.AlignRight }
                            }
                        }
                        ListView {
                            pixelAligned: true
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            clip: true
                            reuseItems: true
                            boundsBehavior: Flickable.StopAtBounds
                            ScrollBar.vertical: AppScrollBar {}
                            model: inspectorController.permissionRows
                            delegate: Rectangle {
                                id: permissionRow
                                required property var modelData
                                required property int index
                                width: ListView.view.width
                                height: 40
                                color: index % 2 ? "#1b1b1f" : "#1d1d21"
                                RowLayout {
                                    anchors.fill: parent
                                    anchors.leftMargin: 14
                                    anchors.rightMargin: 14
                                    InspectorText { text: permissionRow.modelData.kind; color: "#aaaaaa"; Layout.preferredWidth: 90 }
                                    InspectorText { text: permissionRow.modelData.name; color: "#eeeeee"; Layout.fillWidth: true; elide: Text.ElideMiddle }
                                    InspectorText { text: permissionRow.modelData.required; color: "#aaaaaa"; Layout.preferredWidth: 70; horizontalAlignment: Text.AlignRight }
                                }
                            }
                        }
                    }

                    ColumnLayout {
                        spacing: 0
                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: Math.max(48, previewSummary.implicitHeight + 24)
                            color: "#17171a"
                            ColumnLayout {
                                id: previewSummary
                                anchors.fill: parent
                                anchors.margins: 12
                                spacing: 3
                                InspectorText {
                                    Layout.fillWidth: true
                                    text: inspectorController.referenceSummary
                                    color: "#dddddd"
                                    wrapMode: Text.WordWrap
                                }
                                InspectorText {
                                    Layout.fillWidth: true
                                    visible: inspectorController.nativeWarning
                                    text: inspectorController.nativeWarning
                                    color: "#e3b74a"
                                    font.pixelSize: 12
                                    wrapMode: Text.WordWrap
                                }
                            }
                        }
                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: 34
                            color: "#1d1d21"
                            RowLayout {
                                anchors.fill: parent
                                anchors.leftMargin: 14
                                anchors.rightMargin: 14
                                InspectorText { text: "ACTION"; color: "#aaaaaa"; font.pixelSize: 11; Layout.preferredWidth: 80 }
                                InspectorText { text: "FILE"; color: "#aaaaaa"; font.pixelSize: 11; Layout.fillWidth: true }
                                InspectorText { text: "REFERENCES"; color: "#aaaaaa"; font.pixelSize: 11; Layout.preferredWidth: 94; horizontalAlignment: Text.AlignRight }
                            }
                        }
                        ListView {
                            pixelAligned: true
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            clip: true
                            reuseItems: true
                            boundsBehavior: Flickable.StopAtBounds
                            ScrollBar.vertical: AppScrollBar {}
                            model: inspectorController.referenceRows
                            delegate: Rectangle {
                                id: referenceRow
                                required property var modelData
                                required property int index
                                width: ListView.view.width
                                height: 40
                                color: index % 2 ? "#1b1b1f" : "#1d1d21"
                                RowLayout {
                                    anchors.fill: parent
                                    anchors.leftMargin: 14
                                    anchors.rightMargin: 14
                                    InspectorText {
                                        text: referenceRow.modelData.action
                                        color: referenceRow.modelData.action === "Update" ? "#70b18f" : "#e3b74a"
                                        font.weight: Font.Medium
                                        Layout.preferredWidth: 80
                                    }
                                    InspectorText { text: referenceRow.modelData.path; color: "#eeeeee"; Layout.fillWidth: true; elide: Text.ElideMiddle }
                                    InspectorText { text: referenceRow.modelData.count; color: "#aaaaaa"; Layout.preferredWidth: 94; horizontalAlignment: Text.AlignRight }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

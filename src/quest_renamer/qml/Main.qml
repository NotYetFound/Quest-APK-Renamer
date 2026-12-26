import QtCore
import QtQuick
import QtQuick.Controls
import QtQuick.Controls.impl
import QtQuick.Layouts

ApplicationWindow {
    id: window
    width: 1160
    height: 800
    minimumWidth: 900
    minimumHeight: 640
    visible: true
    title: "Quest APK Renamer"
    color: "#111113"

    property color textPrimary: "#eeeeee"
    property color textSecondary: "#939393"
    property color line: "#2f2f36"
    property color panel: "#1a1a1e"
    property color panelRaised: "#1f1f24"
    property color accent: "#4b90cc"
    readonly property int pageMargin: 30
    property int pageIndex: 0
    property int requestedPage: 0
    property int tutorialStep: 0
    property bool tutorialToolDetour: false
    readonly property bool tutorialInSettings: pageIndex === 4 && tutorialStep > 0
                                               && (tutorialToolDetour || !toolController.allReady)
    readonly property int tutorialStage: tutorialStep === 0 ? 0
                                         : !appController.hasBundle ? 1
                                         : tutorialStep < 3 ? 2 : tutorialStep
    property bool welcomeShown: false
    property bool thanksAnswered: false
    readonly property Item tutorialTarget: tutorialInSettings ? repairToolsButton
                                          : tutorialStage === 1 ? sourceRow
                                          : tutorialStage === 2 ? packageField
                                          : tutorialStage === 3 ? firmwareTourRow
                                          : tutorialStage === 4 ? (appController.isBuilding || appController.hasBuildResult
                                              ? operationPanel : buildButton)
                                          : tutorialStage === 5 ? deviceChip
                                          : tutorialStage === 6 ? installBuiltButton : null
    readonly property Item tutorialEndTarget: tutorialInSettings ? null
                                             : tutorialStage === 2 ? presetTourRow
                                             : tutorialStage === 3 ? deleteTourRow
                                             : tutorialStage === 5 && deviceMenu.visible ? deviceMenu.contentItem
                                             : null

    function startTutorial() {
        showPage(0)
        tutorialToolDetour = false
        tutorialStep = appController.hasBuildResult ? 4
                     : appController.hasBundle ? 2 : 1
    }

    function positionTutorial() {
        if (tutorialInSettings)
            settingsScroll.ensureVisible(repairToolsButton)
        else if (pageIndex === 0 && tutorialTarget) {
            if (tutorialEndTarget)
                dashboardScroll.ensureVisible(tutorialEndTarget)
            dashboardScroll.ensureVisible(tutorialTarget)
        }
    }

    onTutorialTargetChanged: Qt.callLater(positionTutorial)
    onPageIndexChanged: {
        if (pageIndex === 4 && tutorialStep > 0 && !toolController.allReady)
            tutorialToolDetour = true
        Qt.callLater(positionTutorial)
    }

    Shortcut {
        sequence: "Escape"
        enabled: window.pageIndex === 0 && window.tutorialStep > 0 && !window.dialogActive
        onActivated: window.tutorialStep = 0
    }

    DropArea {
        id: windowDrop
        anchors.fill: parent
        z: 100
        enabled: !window.dialogActive && !appController.isBusy && !bulkController.isBusy && !inspectorController.isBusy
        onDropped: drop => {
            if (drop.hasUrls) {
                desktopActions.drop(drop.urls, window.pageIndex)
                drop.acceptProposedAction()
            }
        }
    }
    Connections {
        target: desktopActions
        function onRouted(mode, urls) {
            if (!windowDrop.enabled || !urls.length)
                return
            if (mode === "inspect") {
                window.showPage(3)
                inspectorController.inspectApk(urls[0])
            } else if (mode === "source") {
                window.showPage(0)
                appController.chooseFolder(urls[0])
            } else {
                window.showPage(2)
                if (mode === "parent")
                    bulkController.scanParent(urls[0])
                else
                    bulkController.addDropped(urls)
            }
        }
    }
    Popup {
        id: idEditor
        property int row: -1

        function edit(row, value) {
            idEditor.row = row
            idInput.text = value
            idError.text = ""
            open()
        }

        function save() {
            idError.text = bulkController.editTarget(row, idInput.text)
            if (!idError.text)
                close()
        }

        parent: Overlay.overlay
        anchors.centerIn: parent
        width: Math.min(430, parent.width - 48)
        modal: true
        focus: true
        padding: 20
        closePolicy: Popup.CloseOnEscape
        onOpened: { idInput.forceActiveFocus(); idInput.selectAll() }
        background: Rectangle {
            radius: 4
            color: "#1f1f24"
            border.width: 1
            border.color: "#43434d"
        }
        contentItem: ColumnLayout {
            spacing: 10
            Text { text: "Edit app ID"; color: "#f0f0f0"; font.pixelSize: 17; font.weight: Font.DemiBold }
            TextField {
                id: idInput
                Layout.fillWidth: true
                Layout.preferredHeight: 38
                Accessible.name: "App ID"
                color: window.textPrimary
                font.pixelSize: 12
                selectByMouse: true
                leftPadding: 11
                rightPadding: 11
                onAccepted: idEditor.save()
                background: Rectangle {
                    radius: 3
                    color: "#131316"
                    border.width: 1
                    border.color: idInput.activeFocus ? window.accent : "#3e3e48"
                }
            }
            Text {
                Layout.fillWidth: true
                text: "Leave blank to use the queue suffix."
                color: "#aaaaaa"
                font.pixelSize: 12
                wrapMode: Text.Wrap
            }
            Text {
                id: idError
                Layout.fillWidth: true
                visible: text.length > 0
                color: "#ed837a"
                font.pixelSize: 12
                wrapMode: Text.Wrap
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                Item { Layout.fillWidth: true }
                AppButton { text: "Cancel"; onClicked: idEditor.close() }
                AppButton { text: "Save"; primary: true; onClicked: idEditor.save() }
            }
        }
    }

    readonly property bool dialogActive: idEditor.visible || quitDialog.visible || pickerFailureDialog.visible
        || libraryImportDialog.visible || libraryDeleteDialog.visible || partialBuildDialog.visible
        || signingBackupCompletedDialog.visible
        || outputConflictDialog.visible || signingRestoreConfirmationDialog.visible
        || packageConflictDialog.visible || uninstallDialog.visible || replaceSourceDialog.visible
        || oldOutputCleanupDialog.visible || bulkConfirmationDialog.visible
        || welcomeDialog.visible || renameThanksDialog.visible || sourceHelpDialog.visible
        || fileDialogController.isPicking

    DecisionDialog {
        id: sourceHelpDialog
        heading: "What can I open?"
        bodyText: "Use a standalone Quest APK, or a game folder with exactly one APK at the top level. A folder without OBB files is fine.\n\nOBBs can sit next to the APK or in a folder named for the original app ID, such as com.studio.game. That folder can sit beside the APK, inside obb, or inside Android/obb. Keep separate app data in data/com.studio.game or Android/data/com.studio.game. Include only one copy of each folder.\n\nA ZIP can contain one APK and its game files. Turn off Rename in place for ZIPs. Split APK sets and bundles such as .apks and .xapk aren’t supported. If your folder has multiple APKs, select the standalone APK directly."
        primaryText: "Got it"
        secondaryText: ""
    }

    Timer {
        interval: 1300
        running: onboardingPromptsEnabled && window.active && !window.dialogActive
                 && window.tutorialStep === 0 && !appController.isBusy && !bulkController.isBusy
                 && ((!window.welcomeShown && appController.showTutorialPrompt)
                     || (!window.thanksAnswered && appController.showRenameThanks
                         && !(window.pageIndex === 2 && bulkController.hasOverview)))
        onTriggered: {
            if (!window.welcomeShown && appController.showTutorialPrompt)
                welcomeDialog.open()
            else
                renameThanksDialog.open()
        }
    }

    DecisionDialog {
        id: welcomeDialog
        heading: "Would you like to do a tutorial?"
        bodyText: "Follow a short walkthrough to build a renamed copy of an app. You can replay it from Settings."
        primaryText: "Yes, show me"
        secondaryText: "Skip"
        onOpened: {
            window.welcomeShown = true
            appController.markTutorialPromptShown()
        }
        onPrimaryChosen: window.startTutorial()
    }

    DecisionDialog {
        id: renameThanksDialog
        heading: "Thanks for using Quest APK Renamer!"
        messageRows: [
            { icon: "../assets/icon-github-star.svg", text: "If you like the app, give it a star on GitHub." },
            { icon: "../assets/icon-github-issue.svg", text: "Found a bug or have an idea? Open an issue and let me know." }
        ]
        primaryText: "Star on GitHub"
        secondaryText: "Dismiss"
        tertiaryText: "Open an issue"
        onPrimaryChosen: Qt.openUrlExternally("https://github.com/NotYetFound/Quest-APK-Renamer")
        onTertiaryChosen: Qt.openUrlExternally("https://github.com/NotYetFound/Quest-APK-Renamer/issues/new/choose")
        onClosed: {
            window.thanksAnswered = true
            appController.dismissRenameThanks()
        }
    }

    DashboardTour {
        objectName: "dashboardTour"
        parent: Overlay.overlay
        anchors.fill: parent
        z: 100
        step: (window.pageIndex === 0 || window.tutorialInSettings) && !window.dialogActive
              ? window.tutorialStage : 0
        target: window.tutorialTarget
        endTarget: window.tutorialEndTarget
        showSourceHelp: step === 1 && !window.tutorialInSettings
        onOpenSourceHelp: sourceHelpDialog.open()
        errorText: window.tutorialInSettings ? (toolController.tone === "error" ? toolController.status : "")
                   : appController.noticeTone === "error" && !appController.isBusy && step >= 1 && step <= 4
                   ? (step === 2 && !appController.tutorialSourceReady ? "Couldn’t read the APK’s app ID.\n" : "")
                     + appController.notice : ""
        showToolsAction: !window.tutorialInSettings && errorText.length > 0 && step === 2 && !toolController.allReady
        advanceEnabled: window.tutorialInSettings ? !toolController.isBusy
                        : step !== 2 || (appController.tutorialSourceReady && !appController.packageError)
        advanceText: window.tutorialInSettings ? (toolController.allReady ? "Back to Dashboard" : "")
                     : step === 6 ? "Finish"
                     : step === 2 || step === 3 || step === 5
                       || (step === 4 && appController.hasBuildResult) ? "Next" : ""
        hint: window.tutorialInSettings
              ? (toolController.isBusy ? "Getting the tools ready…"
                 : toolController.allReady ? "You’re all set. Head back to the dashboard to pick up where you left off."
                 : "Click Repair tools to get what’s missing. When it’s done, head back to the dashboard.")
              : step === 1 ? "Click Browse for a game folder or APK / ZIP for a single file. You can also drop it here or paste its path and press Enter."
              : step === 2 ? (appController.isAnalyzing ? "Reading the app ID from your APK…"
                             : !appController.tutorialSourceReady
                               ? "The app ID isn’t ready. Check the dashboard message or choose another source."
                               : "A different app ID lets this copy sit alongside the original on your Quest. Keep the suggestion, try a preset, or edit the ID yourself.")
              : step === 3 ? "You can leave these as they are. Here’s what each one does:\n\nOlder firmware patch: Helps compatible APKs run on older Quest firmware.\n\nRename in place: Turns your original folder into the renamed copy, which is faster and uses less space. Leave it off to keep both.\n\nDelete installed folder after success: Cleans up the local built folder once the install on your Quest is verified."
              : step === 4 ? (appController.isBuilding ? "Building your copy. You can follow the progress here."
                           : appController.hasBuildResult ? "Your renamed copy is ready. Click Next to see how to install it on your Quest."
                           : "Click Build renamed copy when you’re ready. You don’t need to plug in your Quest yet.")
              : step === 5 ? (deviceMenu.visible
                             ? "This panel shows connected headsets and saved Wi-Fi connections. For USB, plug in your Quest and approve USB debugging in the headset. For Wi-Fi, use Enable over USB while it’s connected, or use Add address if you already know its ADB address."
                             : "Check here to see if your Quest is connected. Click the status to see USB and Wi-Fi options.")
              : "If your Quest is connected, click Install to Quest to sideload this copy. Want to do it later? Click Finish."
        onExitTour: window.tutorialStep = 0
        onAdvance: {
            if (window.tutorialInSettings) {
                window.tutorialToolDetour = false
                window.showPage(0)
            } else if (step === 2)
                window.tutorialStep = appController.isDirectLibraryUpdate ? 4 : 3
            else {
                if (step === 5)
                    deviceMenu.close()
                window.tutorialStep = step === 6 ? 0 : step + 1
            }
        }
        onOpenTools: {
            window.tutorialToolDetour = true
            settingsScroll.contentY = 0
            window.showPage(4)
        }
    }

    // Remember window placement and the last open page between sessions.
    Settings {
        id: windowState
        category: "MainWindow"
        property alias x: window.x
        property alias y: window.y
        property alias width: window.width
        property alias height: window.height
        property alias page: window.pageIndex
    }

    function toneColor(tone, fallback) {
        if (tone === "error") return "#e5706a"
        if (tone === "warning") return "#e3b74a"
        if (tone === "success") return "#70b18f"
        if (tone === "active") return window.accent
        return fallback === undefined ? "#7c7c7c" : fallback
    }

    Shortcut { sequence: "Ctrl+1"; onActivated: window.showPage(0) }
    Shortcut { sequence: "Ctrl+2"; onActivated: window.showPage(1) }
    Shortcut { sequence: "Ctrl+3"; onActivated: window.showPage(2) }
    Shortcut { sequence: "Ctrl+4"; onActivated: window.showPage(3) }
    Shortcut { sequence: "Ctrl+5"; onActivated: window.showPage(4) }
    Shortcut { sequence: "Ctrl+L"; onActivated: logWindow.openWindow() }
    Shortcut { sequences: [StandardKey.Quit, "Ctrl+Q"]; onActivated: window.close() }

    // Quitting mid-transfer would leave a half-copied folder or a half-installed
    // game; ask first while any worker is running.
    onClosing: close => {
        if (appController.isBusy || bulkController.isBusy || libraryController.archiveBusy) {
            close.accepted = false
            quitDialog.open()
        }
    }
    Shortcut {
        sequence: "Ctrl+O"
        onActivated: {
            if (appController.isBusy)
                return
            window.showPage(0)
            fileDialogController.chooseFolder(
                "game", "Choose a Quest game folder",
                appController.folderPath || appController.lastSourceFolder
            )
        }
    }
    Shortcut {
        sequence: "Ctrl+B"
        onActivated: {
            if (window.pageIndex === 0 && appController.canBuild)
                appController.requestBuild()
        }
    }
    Shortcut {
        sequence: "Ctrl+R"
        onActivated: appController.refreshDevice()
    }

    function showPage(index) {
        if (index === pageIndex)
            return
        requestedPage = index
        pageChange.restart()
    }

    SequentialAnimation {
        id: pageChange
        NumberAnimation {
            target: pageHost
            property: "opacity"
            to: 0
            duration: 75
            easing.type: Easing.InQuad
        }
        ScriptAction { script: window.pageIndex = window.requestedPage }
        NumberAnimation {
            target: pageHost
            property: "opacity"
            to: 1
            duration: 140
            easing.type: Easing.OutCubic
        }
    }

    Connections {
        target: fileDialogController
        function onFolderSelected(purpose, url) {
            if (purpose === "game")
                appController.chooseFolder(url)
            else if (purpose === "output")
                appController.chooseOutputParent(url)
            else if (purpose === "install")
                appController.installFinishedFolder(url)
            else if (purpose === "libraryUpdate") {
                appController.chooseLibraryUpdate(url)
                window.showPage(0)
            }
            else if (purpose === "signingBackup")
                appController.backupSigningKey(url)
            else if (purpose === "defaultKeyBackup")
                appController.setDefaultKeyBackupFolder(url)
            else if (purpose === "signingRestore")
                appController.restoreSigningKey(url)
            else if (purpose === "bulkFolder")
                bulkController.addFolder(url)
            else if (purpose === "bulkScan")
                bulkController.scanParent(url)
            else if (purpose === "cleanupOutput")
                appController.requestOldOutputCleanup(url)
        }
        function onFilesSelected(purpose, urls) {
            if (purpose === "bulkApks")
                bulkController.addApks(urls)
        }
        function onFileSelected(purpose, url) {
            if (purpose === "game")
                appController.chooseFolder(url)
            else if (purpose === "libraryUpdate") {
                appController.chooseLibraryUpdate(url)
                window.showPage(0)
            }
            else if (purpose === "libraryImport")
                libraryController.prepareImport(url)
        }
        function onSelectionCancelled(purpose) {
            if (purpose === "libraryUpdate")
                appController.cancelLibraryUpdateSelection()
        }
        function onDialogFailed(detail) {
            pickerFailureDialog.bodyText = detail
            pickerFailureDialog.open()
            appController.recordActivity("File picker failed: " + detail)
        }
        function onSaveSelected(purpose, url) {
            if (purpose === "activityLog")
                appController.exportLog(url)
            else if (purpose === "libraryExportSelected")
                libraryController.exportSelected(url)
            else if (purpose === "libraryExportAll")
                libraryController.exportAll(url)
        }
    }

    DecisionDialog {
        id: quitDialog
        heading: "Quit while work is running?"
        bodyText: "A build, install, or tool download is still running. Quitting now can leave a half-finished folder or a half-installed game on the Quest."
        primaryText: "Keep working"
        secondaryText: "Quit anyway"
        onSecondaryChosen: Qt.quit()
    }

    DecisionDialog {
        id: pickerFailureDialog
        heading: "File picker unavailable"
        bodyText: ""
        primaryText: "Close"
        secondaryText: "Open logs"
        tertiaryText: "Report a bug"
        onSecondaryChosen: logWindow.openWindow()
        onTertiaryChosen: appController.reportBug()
    }

    DecisionDialog {
        id: libraryImportDialog
        heading: "Restore this app's update key?"
        bodyText: ""
        primaryText: "Import"
        secondaryText: "Cancel"
        onPrimaryChosen: libraryController.confirmImport()
        onSecondaryChosen: libraryController.cancelImport()
        onDismissed: libraryController.cancelImport()
    }

    DecisionDialog {
        id: libraryDeleteDialog
        heading: "Remove this app's update key?"
        bodyText: "This removes the QAPKR signing identity from the connected Quest. The app stays installed, but QAPKR cannot rebuild future updates for this renamed app unless you restore the identity."
        primaryText: "Remove from Quest"
        secondaryText: "Cancel"
        destructive: true
        onPrimaryChosen: libraryController.deleteSelected()
    }

    Connections {
        target: libraryController
        function onImportConfirmationRequested(summary) {
            libraryImportDialog.bodyText = summary
            libraryImportDialog.open()
        }
    }

    DecisionDialog {
        id: partialBuildDialog
        property string partialPath: appController.partialOutputFolder
        heading: "Remove the partial build?"
        bodyText: "An interrupted build left temporary files here:\n" + partialPath
                  + (appController.partialBackupFolder
                     ? "\n\nThe original folder was moved here. Keep this backup:\n"
                       + appController.partialBackupFolder : "")
        primaryText: "Remove partial files"
        secondaryText: "Keep them"
        tertiaryText: "Open folder"
        destructive: true
        onPrimaryChosen: appController.discardPartialBuild()
        onSecondaryChosen: appController.keepPartialBuild()
        onTertiaryChosen: appController.openPartialBuild()
        onDismissed: appController.keepPartialBuild()
    }


    DecisionDialog {
        id: signingBackupCompletedDialog
        property string backupPath: ""
        heading: "Signing key backed up"
        bodyText: "Your signing key is still saved automatically with its Library entry. A separate backup was also created here:\n\n" + backupPath
        primaryText: "Done"
        secondaryText: "Open backup"
        onSecondaryChosen: appController.openKeyBackupFolder(backupPath)
    }

    DecisionDialog {
        id: outputConflictDialog
        property string existingPath: ""
        property string alternativePath: ""
        heading: "That save folder already exists"
        bodyText: "Choose a different numbered folder, replace the existing folder, or cancel.\n\nExisting: " + existingPath + "\n\nNumbered copy: " + alternativePath
        primaryText: "Use numbered copy"
        secondaryText: "Cancel"
        tertiaryText: "Replace existing"
        onPrimaryChosen: appController.useNumberedOutput()
        onSecondaryChosen: appController.cancelOutputConflict()
        onTertiaryChosen: appController.replaceExistingOutput()
        onDismissed: appController.cancelOutputConflict()
    }

    DecisionDialog {
        id: signingRestoreConfirmationDialog
        heading: "Replace the current signing identity?"
        bodyText: "The selected backup will become the identity used for future builds. The current identity will be preserved in a recovery folder."
        primaryText: "Restore backup"
        secondaryText: "Cancel"
        destructive: true
        onPrimaryChosen: appController.confirmSigningKeyRestore()
        onSecondaryChosen: appController.cancelSigningKeyRestore()
        onDismissed: appController.cancelSigningKeyRestore()
    }

    DecisionDialog {
        id: packageConflictDialog
        property string packageName: ""
        property string installedVersion: ""
        property string selectedVersion: ""
        destructive: installedVersion !== ""
        heading: destructive ? "Install an older version?" : "This app is already installed"
        bodyText: destructive
            ? packageName + "\nInstalled version: " + installedVersion
              + "\nSelected version: " + selectedVersion
              + "\n\nOlder versions may not read your current saves. Back them up first."
              + " Your Quest may refuse the downgrade. QAPKR won’t uninstall the app."
            : packageName + " is already on the Quest. Updating keeps its existing app data and synchronizes the APK and OBB files.\n\nTo install a separate copy, build it with a different app ID."
        primaryText: destructive ? "Try downgrade" : "Update"
        secondaryText: "Cancel"
        onPrimaryChosen: appController.continuePackageInstall()
        onSecondaryChosen: appController.cancelPackageInstall()
        onDismissed: appController.cancelPackageInstall()
    }

    DecisionDialog {
        id: uninstallDialog
        property string packageName: ""
        property string reason: ""
        heading: "Replace the app on the Quest?"
        bodyText: reason + "\n\nUninstalling " + packageName + " removes its app data and save "
                  + "files from the headset. The finished folder is then installed in its place."
        primaryText: "Uninstall and install"
        secondaryText: "Keep existing app"
        destructive: true
        onPrimaryChosen: appController.confirmUninstallAndReinstall()
        onSecondaryChosen: appController.cancelUninstallAndReinstall()
        onDismissed: appController.cancelUninstallAndReinstall()
    }

    DecisionDialog {
        id: replaceSourceDialog
        heading: "Rename games in place?"
        bodyText: "Your game folder becomes the renamed copy. The new APK is built and verified first, then the OBBs and other game files are moved instead of copied.\n\nOnly the original APK and leftover files go to Trash, so you won't have a complete copy of the original game."
        primaryText: "Rename in place"
        secondaryText: "Cancel"
        destructive: true
        onPrimaryChosen: appController.confirmReplaceSource()
        onSecondaryChosen: appController.cancelReplaceSource()
        onDismissed: appController.cancelReplaceSource()
    }

    DecisionDialog {
        id: oldOutputCleanupDialog
        property string outputPath: ""
        property string outputSize: ""
        property string packageName: ""
        heading: "Move this old output to Trash?"
        bodyText: outputPath + "\n\nPackage: " + packageName + "\nSize: " + outputSize
                  + "\n\nOnly a folder with a valid Quest APK Renamer build report is accepted. It can be restored from your desktop Trash."
        primaryText: "Move to Trash"
        secondaryText: "Cancel"
        destructive: true
        onPrimaryChosen: appController.confirmOldOutputCleanup()
        onSecondaryChosen: appController.cancelOldOutputCleanup()
        onDismissed: appController.cancelOldOutputCleanup()
    }

    DecisionDialog {
        id: bulkConfirmationDialog
        property string operation: ""
        heading: "Start bulk operation?"
        bodyText: ""
        primaryText: operation === "build" ? "Build queue" : "Install queue"
        secondaryText: "Cancel"
        destructive: operation === "build" && bulkController.replaceSources
        onPrimaryChosen: bulkController.confirmOperation()
        onSecondaryChosen: bulkController.cancelConfirmation()
        onDismissed: bulkController.cancelConfirmation()
    }

    Connections {
        target: appController
        function onBundleChanged() {
            if (window.tutorialStep > 1 && !appController.hasBundle)
                window.tutorialStep = 1
        }
        function onReadinessChanged() {
            if (window.tutorialStep >= 5 && !appController.hasBuildResult)
                window.tutorialStep = appController.tutorialSourceReady ? 2 : 1
        }
        function onPartialOutputChanged() {
            if (appController.partialOutputFolder)
                Qt.callLater(() => { if (appController.partialOutputFolder) partialBuildDialog.open() })
        }
        function onSigningBackupCompletedRequested(path) {
            signingBackupCompletedDialog.backupPath = path
            signingBackupCompletedDialog.open()
        }
        function onOutputConflictRequested(existingPath, alternativePath) {
            outputConflictDialog.existingPath = existingPath
            outputConflictDialog.alternativePath = alternativePath
            outputConflictDialog.open()
        }
        function onSigningRestoreConfirmationRequested(path) {
            signingRestoreConfirmationDialog.open()
        }
        function onPackageConflictRequested(packageName) {
            packageConflictDialog.installedVersion = ""
            packageConflictDialog.selectedVersion = ""
            packageConflictDialog.packageName = packageName
            packageConflictDialog.open()
        }
        function onDowngradeRequested(packageName, installed, selected) {
            packageConflictDialog.installedVersion = installed
            packageConflictDialog.selectedVersion = selected
            packageConflictDialog.packageName = packageName
            packageConflictDialog.open()
        }
        function onUninstallSuggested(packageName, reason) {
            uninstallDialog.packageName = packageName
            uninstallDialog.reason = reason
            uninstallDialog.open()
        }
        function onReplaceSourceConfirmationRequested() {
            replaceSourceDialog.open()
        }
        function onOutputCleanupConfirmationRequested(path, size, packageName) {
            oldOutputCleanupDialog.outputPath = path
            oldOutputCleanupDialog.outputSize = size
            oldOutputCleanupDialog.packageName = packageName
            oldOutputCleanupDialog.open()
        }
    }

    Connections {
        target: bulkController
        function onConfirmationRequested(mode, title, body) {
            bulkConfirmationDialog.operation = mode
            bulkConfirmationDialog.heading = title
            bulkConfirmationDialog.bodyText = body
            bulkConfirmationDialog.open()
        }
    }

    LogWindow { id: logWindow }

    Component.onCompleted: {
        if (appController.partialOutputFolder)
            partialBuildDialog.open()
    }

    header: Rectangle {
        implicitHeight: 50
        color: "#161619"

        Rectangle {
            anchors.bottom: parent.bottom
            width: parent.width
            height: 1
            color: window.line
        }

        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 12
            anchors.rightMargin: 20
            spacing: 10

            Rectangle {
                id: deviceChip
                implicitWidth: deviceContent.implicitWidth + 22
                implicitHeight: 32
                radius: 4
                color: deviceMouse.containsMouse || deviceMenu.visible ? "#26262c" : "#1f1f24"
                border.width: 1
                border.color: deviceMenu.visible ? "#52525d"
                            : appController.deviceTone === "error" ? "#65393a"
                            : appController.deviceTone === "warning" ? "#5a4f1c"
                            : appController.deviceTone === "success" ? "#3d6654"
                            : "#3a3a43"
                Row {
                    id: deviceContent
                    anchors.centerIn: parent
                    spacing: 8
                    Rectangle {
                        width: 8
                        height: 8
                        radius: 4
                        anchors.verticalCenter: parent.verticalCenter
                        color: window.toneColor(appController.deviceTone, "#7d7d7d")
                    }
                    Text {
                        text: appController.deviceLabel
                        color: "#d0d0d0"
                        font.pixelSize: 12
                        font.weight: Font.Medium
                        anchors.verticalCenter: parent.verticalCenter
                    }
                    IconImage {
                        width: 12
                        height: 12
                        sourceSize.width: 12
                        sourceSize.height: 12
                        anchors.verticalCenter: parent.verticalCenter
                        anchors.verticalCenterOffset: 1
                        source: Qt.resolvedUrl("../assets/icon-chevron-down.svg")
                        color: deviceMouse.containsMouse || deviceMenu.visible ? "#cfcfcf" : "#8a8a8a"
                        rotation: deviceMenu.visible ? 180 : 0
                        Behavior on rotation { NumberAnimation { duration: 120 } }
                    }
                }
                MouseArea {
                    id: deviceMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: deviceMenu.visible ? deviceMenu.close() : deviceMenu.open()
                }
                Accessible.role: Accessible.Button
                Accessible.name: "Quest status: " + appController.deviceLabel + ". Open device panel."
                ToolTip {
                    visible: deviceMouse.containsMouse && !deviceMenu.visible
                    delay: 600
                    text: "Attached and saved wireless Quests"
                }

                Popup {
                    id: deviceMenu
                    objectName: "deviceMenu"
                    parent: deviceChip
                    x: 0
                    y: deviceChip.height + 6
                    width: 372
                    padding: 0
                    modal: false
                    closePolicy: window.tutorialStage === 5 && window.pageIndex === 0
                                 ? Popup.CloseOnEscape
                                 : Popup.CloseOnEscape | Popup.CloseOnPressOutsideParent
                    enter: Transition {
                        ParallelAnimation {
                            NumberAnimation { property: "opacity"; from: 0; to: 1; duration: 110 }
                            NumberAnimation { property: "y"; from: deviceChip.height; to: deviceChip.height + 6; duration: 120; easing.type: Easing.OutCubic }
                        }
                    }
                    exit: Transition { NumberAnimation { property: "opacity"; from: 1; to: 0; duration: 80 } }
                    background: Rectangle {
                        color: "#1e1e22"
                        border.width: 1
                        border.color: "#40404a"
                        radius: 6
                    }

                    contentItem: ColumnLayout {
                        spacing: 0

                        // Status block
                        RowLayout {
                            Layout.fillWidth: true
                            Layout.margins: 14
                            Layout.bottomMargin: 12
                            spacing: 12
                            Rectangle {
                                Layout.preferredWidth: 34
                                Layout.preferredHeight: 34
                                radius: 17
                                color: appController.deviceTone === "success" ? "#25382f"
                                     : appController.deviceTone === "warning" ? "#312c12"
                                     : appController.deviceTone === "error" ? "#351f1f"
                                     : "#29292f"
                                IconImage {
                                    anchors.centerIn: parent
                                    width: 16
                                    height: 16
                                    sourceSize.width: 16
                                    sourceSize.height: 16
                                    source: Qt.resolvedUrl(appController.isWirelessDevice
                                                           ? "../assets/icon-wifi.svg"
                                                           : "../assets/icon-usb.svg")
                                    color: window.toneColor(appController.deviceTone, "#8a8a8a")
                                }
                            }
                            ColumnLayout {
                                Layout.fillWidth: true
                                spacing: 2
                                Text {
                                    Layout.fillWidth: true
                                    text: appController.deviceLabel
                                    color: "#f0f0f0"
                                    font.pixelSize: 13
                                    font.weight: Font.DemiBold
                                    elide: Text.ElideRight
                                }
                                Text {
                                    Layout.fillWidth: true
                                    text: appController.deviceDetail
                                    color: window.textSecondary
                                    font.pixelSize: 11
                                    wrapMode: Text.WordWrap
                                    maximumLineCount: 2
                                    elide: Text.ElideRight
                                }
                            }
                        }

                        // Attached devices (only when the user has to choose)
                        Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: "#32323a"; visible: attachedColumn.visible }
                        ColumnLayout {
                            id: attachedColumn
                            visible: appController.deviceChoices.length > 0
                            Layout.fillWidth: true
                            Layout.margins: 8
                            spacing: 2
                            SectionLabel {
                                text: "ATTACHED DEVICES"
                                Layout.leftMargin: 6
                                Layout.topMargin: 4
                                Layout.bottomMargin: 4
                            }
                            Repeater {
                                model: appController.deviceChoices
                                delegate: Rectangle {
                                    id: attachedRow
                                    required property var modelData
                                    Layout.fillWidth: true
                                    Layout.preferredHeight: 40
                                    radius: 4
                                    color: attachedHover.hovered ? "#28282e" : "transparent"
                                    HoverHandler { id: attachedHover }
                                    TapHandler { onTapped: { appController.selectDevice(attachedRow.modelData.serial); deviceMenu.close() } }
                                    RowLayout {
                                        anchors.fill: parent
                                        anchors.leftMargin: 8
                                        anchors.rightMargin: 6
                                        spacing: 10
                                        IconImage {
                                            Layout.preferredWidth: 15; Layout.preferredHeight: 15
                                            sourceSize.width: 15; sourceSize.height: 15
                                            source: Qt.resolvedUrl(attachedRow.modelData.serial.indexOf(":") >= 0
                                                                   ? "../assets/icon-wifi.svg" : "../assets/icon-usb.svg")
                                            color: "#a9a9a9"
                                        }
                                        Text {
                                            Layout.fillWidth: true
                                            text: attachedRow.modelData.label
                                            color: "#e6e6e6"
                                            font.pixelSize: 12
                                            elide: Text.ElideMiddle
                                        }
                                        AppButton {
                                            text: "Use"
                                            quiet: true
                                            implicitHeight: 26
                                            leftPadding: 10; rightPadding: 10
                                            font.pixelSize: 11
                                            onClicked: { appController.selectDevice(attachedRow.modelData.serial); deviceMenu.close() }
                                        }
                                    }
                                }
                            }
                        }

                        // Saved wireless Quests
                        Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: "#32323a" }
                        ColumnLayout {
                            Layout.fillWidth: true
                            Layout.margins: 8
                            spacing: 2
                            RowLayout {
                                Layout.fillWidth: true
                                Layout.leftMargin: 6
                                Layout.rightMargin: 6
                                Layout.topMargin: 4
                                Layout.bottomMargin: 4
                                SectionLabel { text: "SAVED WIRELESS QUESTS" }
                                Item { Layout.fillWidth: true }
                                Text {
                                    visible: appController.wirelessBusy
                                    text: "Working…"
                                    color: "#9a9a9a"
                                    font.pixelSize: 10
                                }
                            }
                            Text {
                                visible: appController.savedWirelessDevices.length === 0
                                Layout.fillWidth: true
                                Layout.leftMargin: 6
                                Layout.rightMargin: 6
                                Layout.bottomMargin: 6
                                text: "Nothing saved yet. Enable wireless ADB over USB once, or add an address, and the headset is remembered here."
                                color: "#8f8f8f"
                                font.pixelSize: 11
                                wrapMode: Text.WordWrap
                            }
                            Repeater {
                                model: appController.savedWirelessDevices
                                delegate: Rectangle {
                                    id: savedRowItem
                                    required property var modelData
                                    readonly property bool isCurrent: appController.isWirelessDevice
                                                                       && appController.deviceTone === "success"
                                                                       && appController.deviceLabel.length > 0
                                                                       && appController.currentSerial === modelData.address
                                    Layout.fillWidth: true
                                    Layout.preferredHeight: 46
                                    radius: 4
                                    color: savedHover.hovered && !isCurrent ? "#28282e" : "transparent"
                                    HoverHandler { id: savedHover }
                                    TapHandler {
                                        enabled: !savedRowItem.isCurrent && !appController.wirelessBusy
                                        onTapped: appController.connectWireless(savedRowItem.modelData.address)
                                    }
                                    RowLayout {
                                        anchors.fill: parent
                                        anchors.leftMargin: 8
                                        anchors.rightMargin: 6
                                        spacing: 10
                                        IconImage {
                                            Layout.preferredWidth: 15; Layout.preferredHeight: 15
                                            sourceSize.width: 15; sourceSize.height: 15
                                            source: Qt.resolvedUrl("../assets/icon-wifi.svg")
                                            color: savedRowItem.isCurrent ? "#70b18f" : "#a9a9a9"
                                        }
                                        ColumnLayout {
                                            Layout.fillWidth: true
                                            spacing: 1
                                            Text {
                                                Layout.fillWidth: true
                                                text: savedRowItem.modelData.label || "Quest"
                                                color: "#e6e6e6"
                                                font.pixelSize: 12
                                                font.weight: Font.Medium
                                                elide: Text.ElideRight
                                            }
                                            Text {
                                                Layout.fillWidth: true
                                                text: savedRowItem.modelData.address
                                                color: "#8d8d8d"
                                                font.pixelSize: 10
                                                elide: Text.ElideMiddle
                                            }
                                        }
                                        Text {
                                            visible: savedRowItem.isCurrent
                                            text: "Connected"
                                            color: "#70b18f"
                                            font.pixelSize: 11
                                            font.weight: Font.Medium
                                            rightPadding: 6
                                        }
                                        AppButton {
                                            visible: !savedRowItem.isCurrent
                                            text: "Connect"
                                            quiet: true
                                            implicitHeight: 26
                                            leftPadding: 10; rightPadding: 10
                                            font.pixelSize: 11
                                            enabled: !appController.wirelessBusy
                                            onClicked: appController.connectWireless(savedRowItem.modelData.address)
                                        }
                                    }
                                }
                            }
                        }

                        // Actions
                        Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: "#32323a" }
                        ColumnLayout {
                            Layout.fillWidth: true
                            Layout.margins: 12
                            spacing: 8
                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 8
                                AppButton {
                                    Layout.fillWidth: true
                                    visible: !appController.isWirelessDevice
                                    text: "Enable over USB"
                                    implicitHeight: 30
                                    font.pixelSize: 11
                                    enabled: appController.deviceTone === "success" && !appController.wirelessBusy
                                    tip: "Switch the USB-connected headset to wireless ADB and remember it"
                                    onClicked: appController.enableWirelessOverUsb()
                                }
                                AppButton {
                                    Layout.fillWidth: true
                                    visible: appController.isWirelessDevice
                                    text: "Disconnect"
                                    implicitHeight: 30
                                    font.pixelSize: 11
                                    enabled: !appController.wirelessBusy
                                    onClicked: appController.disconnectWireless()
                                }
                                AppButton {
                                    Layout.fillWidth: true
                                    text: "Add address…"
                                    implicitHeight: 30
                                    font.pixelSize: 11
                                    onClicked: {
                                        deviceMenu.close()
                                        window.showPage(4)
                                        wirelessField.forceActiveFocus()
                                    }
                                }
                            }
                            Text {
                                visible: appController.wirelessStatus.length > 0
                                Layout.fillWidth: true
                                text: appController.wirelessStatus
                                color: appController.wirelessTone === "error" ? "#e88780"
                                     : appController.wirelessTone === "success" ? "#78b894"
                                     : appController.wirelessTone === "warning" ? "#e3b74a"
                                     : window.textSecondary
                                font.pixelSize: 10
                                wrapMode: Text.WordWrap
                                maximumLineCount: 3
                                elide: Text.ElideRight
                            }
                        }
                    }
                }
            }
            // Small refresh control beside the chip; the chip itself opens the device menu.
            AbstractButton {
                id: refreshButton
                implicitWidth: 28
                implicitHeight: 28
                hoverEnabled: true
                focusPolicy: Qt.TabFocus
                Accessible.name: "Refresh Quest status"
                ToolTip.visible: hovered
                ToolTip.delay: 450
                ToolTip.text: "Refresh Quest status (Ctrl+R)"
                onClicked: appController.refreshDevice()
                background: Rectangle {
                    radius: 3
                    color: refreshButton.down ? "#29292f" : refreshButton.hovered ? "#24242a" : "transparent"
                }
                contentItem: Item {
                    IconImage {
                        anchors.centerIn: parent
                        width: 14
                        height: 14
                        sourceSize.width: 14
                        sourceSize.height: 14
                        source: Qt.resolvedUrl("../assets/icon-refresh.svg")
                        color: refreshButton.hovered ? "#d7d7d7" : "#8f8f8f"
                        RotationAnimation on rotation {
                            running: appController.deviceTone === "neutral"
                                     && appController.deviceLabel.indexOf("Checking") === 0
                            loops: Animation.Infinite
                            from: 0
                            to: 360
                            duration: 1100
                        }
                    }
                }
            }
            Item { Layout.fillWidth: true }
            Text {
                text: "v" + appVersion
                color: "#a0a0a6"
                font.pixelSize: 11
                Layout.leftMargin: 4
            }
        }
    }

    RowLayout {
        anchors.fill: parent
        spacing: 0

        Rectangle {
            Layout.preferredWidth: 174
            Layout.fillHeight: true
            color: "#131315"

            Rectangle {
                anchors.right: parent.right
                width: 1
                height: parent.height
                color: window.line
            }

            ColumnLayout {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: 10
                spacing: 0

                Text {
                    text: "WORKSPACE"
                    color: "#707070"
                    font.pixelSize: 9
                    font.weight: Font.DemiBold
                    font.letterSpacing: 1.1
                    Layout.leftMargin: 10
                    Layout.topMargin: 7
                    Layout.bottomMargin: 8
                }
                NavItem {
                    Layout.fillWidth: true
                    label: "Dashboard"
                    iconSource: Qt.resolvedUrl("../assets/nav-dashboard.svg")
                    selected: window.pageIndex === 0
                    onClicked: window.showPage(0)
                }
                NavItem {
                    Layout.fillWidth: true
                    label: "Library"
                    iconSource: Qt.resolvedUrl("../assets/nav-library.svg")
                    selected: window.pageIndex === 1
                    onClicked: window.showPage(1)
                }
                NavItem {
                    Layout.fillWidth: true
                    label: "Bulk queue"
                    iconSource: Qt.resolvedUrl("../assets/nav-bulk.svg")
                    selected: window.pageIndex === 2
                    onClicked: window.showPage(2)
                }
                NavItem {
                    Layout.fillWidth: true
                    label: "APK Inspector"
                    iconSource: Qt.resolvedUrl("../assets/nav-inspector.svg")
                    selected: window.pageIndex === 3
                    onClicked: window.showPage(3)
                }
                NavItem {
                    Layout.fillWidth: true
                    label: "Settings"
                    iconSource: Qt.resolvedUrl("../assets/nav-settings.svg")
                    selected: window.pageIndex === 4
                    onClicked: window.showPage(4)
                }
            }

            Column {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                anchors.leftMargin: 10
                anchors.rightMargin: 10
                anchors.bottomMargin: 20

                AppButton {
                    width: parent.width
                    text: "Open logs"
                    quiet: true
                    onClicked: logWindow.openWindow()
                }
            }
        }

        Item {
            id: pageHost
            Layout.fillWidth: true
            Layout.fillHeight: true

            Rectangle {
                id: updateBanner
                visible: updateController.bannerVisible
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.leftMargin: 30
                anchors.rightMargin: 30
                anchors.topMargin: 12
                height: 42
                radius: 3
                color: "#202b25"
                border.width: 1
                border.color: "#3d5c49"

                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 13
                    anchors.rightMargin: 6
                    spacing: 8
                    Rectangle {
                        Layout.preferredWidth: 7
                        Layout.preferredHeight: 7
                        radius: 4
                        color: "#70b18f"
                    }
                    Text {
                        Layout.fillWidth: true
                        text: "Update available: " + updateController.latestVersion
                        color: "#cfe2d6"
                        font.pixelSize: 11
                        font.weight: Font.Medium
                        elide: Text.ElideRight
                    }
                    AppButton { text: "View release"; quiet: true; onClicked: updateController.openRelease() }
                    AppButton { text: "Dismiss"; quiet: true; onClicked: updateController.dismiss() }
                }
            }

            StackLayout {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: updateBanner.visible ? updateBanner.bottom : parent.top
                anchors.bottom: parent.bottom
                anchors.topMargin: updateBanner.visible ? 6 : 0
                currentIndex: window.pageIndex

                // Dashboard
                Item {
                    PageScroller {
                        id: dashboardScroll
                        anchors.fill: parent
                        page: dashboardColumn

                        ColumnLayout {
                            id: dashboardColumn
                            x: window.pageMargin
                            y: dashboardScroll.topInset
                            width: dashboardScroll.width - 2 * window.pageMargin
                            spacing: 16

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 8
                                Item {
                                    Layout.fillWidth: true
                                }
                                AppButton {
                                    visible: appController.hasBundle
                                    text: "Open"
                                    quiet: true
                                    tip: "Open the source folder in your file manager"
                                    onClicked: appController.openSourceFolder()
                                }
                                AppButton {
                                    visible: appController.hasBundle && !appController.isBusy
                                    text: "Clear"
                                    quiet: true
                                    tip: "Forget the selected source and start over"
                                    onClicked: appController.startOver()
                                }
                                AppButton {
                                    id: installBuiltButton
                                    text: "Install to Quest"
                                    enabled: appController.canInstallBuilt && !appController.canRetryObbs
                                    highlighted: enabled
                                    tip: appController.canRetryObbs ? "Retry the pending files below"
                                       : !appController.hasBuildResult ? "Build a renamed copy first"
                                       : !libraryController.isConnected ? "Connect your Quest first"
                                       : !enabled ? "Wait for the current operation to finish"
                                       : "Install the renamed copy on the connected Quest"
                                    onClicked: {
                                        if (window.tutorialStage === 6)
                                            window.tutorialStep = 0
                                        appController.installBuiltFolder()
                                    }
                                }
                                AppButton {
                                    id: installFolderButton
                                    text: appController.installActionLabel
                                    enabled: appController.canInstallFolder
                                    tip: "Choose a previously built game folder and install it"
                                    onClicked: fileDialogController.chooseFolder(
                                        "install",
                                        "Choose a finished game folder",
                                        appController.outputFolder || appController.lastOutputParent
                                    )
                                }
                            }

                            Panel {
                                Layout.fillWidth: true
                                Layout.preferredHeight: sourceColumn.implicitHeight + 32
                                color: windowDrop.containsDrag ? "#222227" : window.panel
                                border.color: windowDrop.containsDrag ? window.accent : window.line
                                opacity: appController.isBusy ? 0.75 : 1
                                Behavior on color { ColorAnimation { duration: 100 } }


                                ColumnLayout {
                                    id: sourceColumn
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.top: parent.top
                                    anchors.margins: 16
                                    spacing: 7
                                    SectionLabel { text: "SOURCE" }
                                    RowLayout {
                                        id: sourceRow
                                        Layout.fillWidth: true
                                        spacing: 8
                                        TextField {
                                            id: sourceField
                                            objectName: "sourceField"
                                            Layout.fillWidth: true
                                            Layout.preferredHeight: 38
                                            enabled: !appController.isBusy
                                            text: appController.folderPath
                                            placeholderText: "Game folder, APK or ZIP"
                                            placeholderTextColor: "#99a5af"
                                            color: window.textPrimary
                                            font.pixelSize: 12
                                            selectByMouse: true
                                            leftPadding: 11
                                            rightPadding: 11
                                            onEditingFinished: {
                                                if (text && text !== appController.folderPath)
                                                    appController.chooseFolderPath(text)
                                            }
                                            background: Rectangle {
                                                radius: 3
                                                color: "#131316"
                                                border.width: 1
                                                border.color: sourceField.activeFocus ? window.accent : "#3e3e48"
                                            }
                                        }
                                        AppButton {
                                            text: "APK / ZIP…"
                                            enabled: !appController.isBusy
                                            onClicked: fileDialogController.chooseApk(
                                                "game", "Choose a Quest APK or ZIP",
                                                appController.lastSourceFolder
                                            )
                                        }
                                        AppButton {
                                            text: "Browse…"
                                            primary: !appController.hasBundle
                                            enabled: !appController.isBusy
                                            tip: "Choose a game folder (Ctrl+O)"
                                            onClicked: fileDialogController.chooseFolder(
                                                "game", "Choose a Quest game folder",
                                                appController.folderPath || appController.lastSourceFolder
                                            )
                                        }
                                    }
                                    Item {
                                        Layout.fillWidth: true
                                        Layout.preferredHeight: 16
                                        Text {
                                            id: sourceSummary
                                            anchors.left: parent.left
                                            anchors.verticalCenter: parent.verticalCenter
                                            width: Math.min(
                                                       implicitWidth,
                                                       parent.width - (ofpSourceStatus.visible ? 24 : 0)
                                                   )
                                            text: appController.hasBundle
                                                  ? appController.apkName + "  •  " + appController.obbSummary + "  •  " + appController.bundleSize
                                                    + (appController.versionSummary ? "  •  " + appController.versionSummary : "")
                                                    + (appController.libraryMatch ? "  •  " + appController.libraryMatch : "")
                                                  : "Paste a path or drop one APK, ZIP or game folder here."
                                            color: appController.hasBundle ? window.textSecondary : "#8a8a8a"
                                            font.pixelSize: 10
                                            elide: Text.ElideRight
                                            ToolTip.visible: truncated && sourceSummaryHover.hovered
                                            ToolTip.text: text
                                            ToolTip.delay: 400
                                            HoverHandler { id: sourceSummaryHover }
                                        }
                                        Text {
                                            id: ofpSourceStatus
                                            visible: appController.hasBundle
                                            anchors.left: sourceSummary.right
                                            anchors.leftMargin: 7
                                            anchors.verticalCenter: parent.verticalCenter
                                            text: appController.isAnalyzing ? "…"
                                                  : appController.olderFirmwareSupported ? "✓"
                                                  : "×"
                                            color: appController.olderFirmwareSupported ? "#70b18f"
                                                   : "#686868"
                                            font.pixelSize: 12
                                            font.weight: Font.DemiBold
                                            Accessible.name: appController.olderFirmwareEligibility
                                            ToolTip.visible: ofpStatusMouse.containsMouse
                                            ToolTip.text: appController.olderFirmwareEligibility
                                            ToolTip.delay: 300
                                            MouseArea {
                                                id: ofpStatusMouse
                                                anchors.fill: parent
                                                anchors.margins: -5
                                                hoverEnabled: true
                                                acceptedButtons: Qt.NoButton
                                            }
                                        }
                                    }
                                    Text {
                                        Layout.fillWidth: true
                                        visible: text.length > 0
                                        text: appController.libraryUpdateSummary
                                        color: appController.obbSummary === "No OBB files"
                                               ? "#e3b74a" : window.textPrimary
                                        font.pixelSize: 12
                                        wrapMode: Text.WordWrap
                                    }
                                }

                            }

                            RowLayout {
                                id: identityRow
                                Layout.fillWidth: true
                                spacing: 14
                                // Both panels share the taller of the two content heights.
                                readonly property int panelHeight: Math.max(
                                    identityColumn.implicitHeight + 36,
                                    outputColumn.implicitHeight + 28,
                                    250
                                )

                                Panel {
                                    Layout.fillWidth: true
                                    Layout.preferredHeight: identityRow.panelHeight

                                    ColumnLayout {
                                        id: identityColumn
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.top: parent.top
                                        anchors.margins: 18
                                        spacing: 8
                                        RowLayout {
                                            Layout.fillWidth: true
                                            SectionLabel { text: "APP IDENTITY" }
                                            Text {
                                                Layout.fillWidth: true
                                                horizontalAlignment: Text.AlignRight
                                                text: appController.copyMode
                                                color: "#abc9df"
                                                font.pixelSize: 11
                                                elide: Text.ElideRight
                                            }
                                        }
                                        RowLayout {
                                            Layout.fillWidth: true
                                            spacing: 6
                                            Text {
                                                Layout.fillWidth: true
                                                text: appController.hasBundle ? appController.sourcePackage : "Current package appears here"
                                                color: appController.hasBundle ? "#b5b5b5" : "#8a8a8a"
                                                font.pixelSize: 11
                                                elide: Text.ElideMiddle
                                            }
                                            AppButton {
                                                visible: appController.hasBundle
                                                text: "Copy"
                                                quiet: true
                                                implicitHeight: 22
                                                leftPadding: 8
                                                rightPadding: 8
                                                font.pixelSize: 10
                                                tip: "Copy the original package ID"
                                                onClicked: appController.copyText(appController.sourcePackage)
                                            }
                                        }
                                        TextField {
                                            id: packageField
                                            Layout.fillWidth: true
                                            Layout.preferredHeight: 42
                                            enabled: appController.hasBundle
                                                     && !appController.isBuilding
                                                     && !appController.isDirectLibraryUpdate
                                            text: appController.packageId
                                            placeholderText: "com.mr.studio.game"
                                            color: window.textPrimary
                                            placeholderTextColor: "#7b8896"
                                            font.pixelSize: 14
                                            selectByMouse: true
                                            leftPadding: 12
                                            rightPadding: 12
                                            // Debounce validation so preflight does not run per keystroke.
                                            onTextEdited: packageDebounce.restart()
                                            onEditingFinished: {
                                                packageDebounce.stop()
                                                if (text !== appController.packageId)
                                                    appController.setPackageId(text)
                                            }
                                            Timer {
                                                id: packageDebounce
                                                interval: 180
                                                repeat: false
                                                onTriggered: appController.setPackageId(packageField.text)
                                            }
                                            background: Rectangle {
                                                radius: 6
                                                color: "#131316"
                                                border.width: 1
                                                border.color: packageField.activeFocus ? window.accent
                                                              : appController.packageError && appController.hasBundle ? "#7d3d3b"
                                                              : "#3e3e48"
                                            }
                                        }
                                        RowLayout {
                                            id: presetTourRow
                                            spacing: 6
                                            readonly property bool tagsEnabled: appController.hasBundle
                                                                                && !appController.isBuilding
                                                                                && !appController.isDirectLibraryUpdate
                                            AppButton { text: ".mr"; enabled: parent.tagsEnabled; tip: "Use com.mr.studio.game for com.studio.game"; onClicked: appController.applyTag("mr") }
                                            AppButton { text: ".dev"; enabled: parent.tagsEnabled; tip: "Use com.dev.studio.game for com.studio.game"; onClicked: appController.applyTag("dev") }
                                            AppButton { text: ".test"; enabled: parent.tagsEnabled; tip: "Use com.test.studio.game for com.studio.game"; onClicked: appController.applyTag("test") }
                                            AppButton { text: ".qa"; enabled: parent.tagsEnabled; tip: "Use com.qa.studio.game for com.studio.game"; onClicked: appController.applyTag("qa") }
                                            Item { Layout.fillWidth: true }
                                        }
                                        RowLayout {
                                            visible: appController.settings.changeDisplayName
                                            Layout.fillWidth: true
                                            spacing: 8
                                            Text {
                                                text: "Display name"
                                                color: "#9a9a9a"
                                                font.pixelSize: 11
                                            }
                                            TextField {
                                                id: labelField
                                                Layout.fillWidth: true
                                                Layout.preferredHeight: 30
                                                enabled: packageField.enabled
                                                text: appController.appLabel
                                                placeholderText: appController.displayNamePreview
                                                onVisibleChanged: if (!visible && appController.appLabel) appController.setAppLabel("")
                                                color: window.textPrimary
                                                placeholderTextColor: "#7b8896"
                                                font.pixelSize: 12
                                                selectByMouse: true
                                                leftPadding: 10
                                                rightPadding: 10
                                                onEditingFinished: {
                                                    if (text !== appController.appLabel)
                                                        appController.setAppLabel(text)
                                                }
                                                ToolTip.visible: hovered
                                                ToolTip.delay: 600
                                                ToolTip.text: "Experimental: optional launcher name for the renamed copy. Changing it may cause errors in some apps. Leave empty to keep the original (the Settings suffix still applies)."
                                                background: Rectangle {
                                                    radius: 6
                                                    color: "#131316"
                                                    border.width: 1
                                                    border.color: labelField.activeFocus ? window.accent : "#3e3e48"
                                                }
                                            }
                                        }
                                        Text {
                                            Layout.fillWidth: true
                                            readonly property bool labelChange: appController.hasBundle
                                                                                && !appController.packageError
                                                                                && appController.settings.changeDisplayName
                                                                                && (appController.appLabel !== "" || appController.settings.labelSuffix !== "")
                                            visible: text.length > 0
                                            text: !appController.hasBundle ? "A safe suggestion is generated automatically."
                                                  : appController.packageError
                                                    || (labelChange ? "Display name will change — experimental, may cause errors in some apps." : "")
                                            color: appController.packageError && appController.hasBundle ? "#e88780"
                                                   : labelChange ? "#e3b74a" : "#808080"
                                            font.pixelSize: 10
                                            elide: Text.ElideRight
                                        }
                                        Rectangle {
                                            Layout.fillWidth: true
                                            Layout.preferredHeight: 1
                                            color: "#2f2f36"
                                        }
                                        SectionLabel { text: "SIGNING LINEAGE" }
                                        Text {
                                            Layout.fillWidth: true
                                            text: appController.signerLineage
                                            color: appController.hasBundle ? "#a9a9a9" : "#696969"
                                            font.pixelSize: 10
                                            elide: Text.ElideMiddle
                                            ToolTip.visible: lineageMouse.containsMouse && truncated
                                            ToolTip.text: text
                                            MouseArea {
                                                id: lineageMouse
                                                anchors.fill: parent
                                                hoverEnabled: true
                                                acceptedButtons: Qt.NoButton
                                            }
                                        }
                                    }
                                }

                                Panel {
                                    Layout.fillWidth: true
                                    Layout.preferredHeight: identityRow.panelHeight

                                    ColumnLayout {
                                        id: outputColumn
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.top: parent.top
                                        anchors.margins: 14
                                        spacing: 5
                                        SectionLabel {
                                            text: appController.isDirectLibraryUpdate
                                                  ? "QUEST UPDATE" : "OUTPUT"
                                        }
                                        Text {
                                            text: appController.isDirectLibraryUpdate
                                                  ? "Install selected files"
                                                  : appController.settings.replaceSourceAfterBuild
                                                  ? "Folder renamed in place"
                                                  : "Save location"
                                            color: appController.hasBundle ? window.textPrimary : "#6f6f6f"
                                            font.pixelSize: 13
                                            font.weight: Font.Medium
                                        }
                                        RowLayout {
                                            Layout.fillWidth: true
                                            spacing: 6
                                            Rectangle {
                                                Layout.fillWidth: true
                                                Layout.preferredHeight: 30
                                                radius: 3
                                                color: outputMouse.containsMouse ? "#232328" : "#1e1e22"
                                                border.width: 1
                                                border.color: outputMouse.containsMouse ? "#494954" : "#32323a"
                                                Text {
                                                    anchors.left: parent.left
                                                    anchors.right: outputChange.left
                                                    anchors.verticalCenter: parent.verticalCenter
                                                    anchors.leftMargin: 10
                                                    anchors.rightMargin: 8
                                                    text: appController.isDirectLibraryUpdate
                                                          ? appController.deviceTitle + "  •  " + appController.packageId
                                                          : appController.hasBundle
                                                          ? appController.outputFolder
                                                          : "Select a game to choose its save location"
                                                    color: appController.hasBundle ? window.textSecondary : "#8f8f8f"
                                                    font.pixelSize: 10
                                                    elide: Text.ElideMiddle
                                                }
                                                Text {
                                                    id: outputChange
                                                    visible: !appController.isDirectLibraryUpdate
                                                    anchors.right: parent.right
                                                    anchors.verticalCenter: parent.verticalCenter
                                                    anchors.rightMargin: 10
                                                    text: appController.settings.replaceSourceAfterBuild
                                                          ? "Source"
                                                          : "Change…"
                                                    color: appController.hasBundle ? "#b9b9b9" : "#8f8f8f"
                                                    font.pixelSize: 10
                                                    font.weight: Font.Medium
                                                }
                                                MouseArea {
                                                    id: outputMouse
                                                    anchors.fill: parent
                                                    enabled: appController.hasBundle
                                                             && !appController.isBusy
                                                             && !appController.isDirectLibraryUpdate
                                                             && !appController.settings.replaceSourceAfterBuild
                                                    hoverEnabled: true
                                                    cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                                                    onClicked: fileDialogController.chooseFolder(
                                                        "output",
                                                        "Choose where to save the renamed folder",
                                                        appController.outputFolder || appController.lastOutputParent
                                                    )
                                                }
                                            }
                                            AppButton {
                                                visible: appController.hasBundle && !appController.isDirectLibraryUpdate
                                                text: "Open"
                                                quiet: true
                                                implicitHeight: 30
                                                leftPadding: 9
                                                rightPadding: 9
                                                font.pixelSize: 11
                                                tip: "Open the save location (its parent folder until the build exists)"
                                                onClicked: appController.openOutputFolder()
                                            }
                                            AppButton {
                                                visible: appController.hasBundle && !appController.isDirectLibraryUpdate
                                                text: "Copy"
                                                quiet: true
                                                implicitHeight: 30
                                                leftPadding: 9
                                                rightPadding: 9
                                                font.pixelSize: 11
                                                tip: "Copy the save location path"
                                                onClicked: appController.copyText(appController.outputFolder)
                                            }
                                        }
                                        Rectangle {
                                            Layout.fillWidth: true
                                            Layout.preferredHeight: 1
                                            color: "#2f2f36"
                                            Layout.topMargin: 1
                                            Layout.bottomMargin: 1
                                        }
                                        SettingRow {
                                            id: firmwareTourRow
                                            visible: !appController.isDirectLibraryUpdate
                                            Layout.fillWidth: true
                                            compact: true
                                            enabled: !appController.isBusy
                                            title: "Older firmware patch"
                                            detail: appController.olderFirmwareDetail
                                            checked: appController.settings.olderFirmwarePatch
                                            onChanged: value => appController.setSetting("older_firmware_patch", value)
                                        }
                                        SettingRow {
                                            visible: !appController.isDirectLibraryUpdate
                                            Layout.fillWidth: true
                                            compact: true
                                            enabled: !appController.isBusy
                                            title: "Rename in place"
                                            detail: "Faster and uses less space. Changes the original folder"
                                            checked: appController.settings.replaceSourceAfterBuild
                                            onChanged: value => appController.requestReplaceSource(value)
                                        }
                                        SettingRow {
                                            visible: !appController.isDirectLibraryUpdate
                                            Layout.fillWidth: true
                                            compact: true
                                            enabled: !appController.isBusy
                                            title: "Delete installed folder after success"
                                            id: deleteTourRow
                                            detail: "Only after the APK and all game files are verified on Quest"
                                            checked: appController.settings.deleteSourceAfterInstall
                                            onChanged: value => appController.setSetting("delete_source_after_install", value)
                                        }
                                        Text {
                                            visible: appController.isDirectLibraryUpdate
                                            Layout.fillWidth: true
                                            Layout.topMargin: 8
                                            text: "The APK is kept unchanged so Android can verify its existing signature. OBB files are synchronized from the selected folder."
                                            color: window.textSecondary
                                            font.pixelSize: 10
                                            wrapMode: Text.WordWrap
                                        }
                                        Item {
                                            visible: appController.isDirectLibraryUpdate
                                            Layout.fillHeight: true
                                        }
                                    }
                                }
                            }

                            Rectangle {
                                id: operationPanel
                                property bool operationActive: appController.isAnalyzing
                                                               || appController.isBuilding
                                                               || appController.isInstalling
                                property real operationProgress: appController.isInstalling
                                                                 ? appController.installProgress
                                                                 : appController.isBuilding
                                                                 ? appController.buildProgress
                                                                 : appController.analysisProgress
                                property string operationDetail: appController.isInstalling
                                                                  ? "Quest install  •  " + appController.deviceTitle
                                                                  : appController.isBuilding
                                                                  ? "Build output  •  " + appController.packageId
                                                                  : "APK analysis  •  " + appController.apkName
                                Layout.fillWidth: true
                                Layout.preferredHeight: operationActive ? 82 : 54
                                radius: 3
                                color: window.panel
                                border.width: 1
                                border.color: window.line
                                RowLayout {
                                    anchors.fill: parent
                                    anchors.leftMargin: 15
                                    anchors.rightMargin: 8
                                    anchors.bottomMargin: operationPanel.operationActive ? 16 : 0
                                    spacing: 10
                                    Rectangle {
                                        Layout.preferredWidth: 8
                                        Layout.preferredHeight: 8
                                        radius: 4
                                        color: appController.noticeTone === "error" ? "#e5706a"
                                             : appController.noticeTone === "warning" ? "#e3b74a"
                                             : appController.noticeTone === "success" ? "#70b18f"
                                             : "#7c7c7c"
                                        Behavior on color { ColorAnimation { duration: 120 } }
                                    }
                                    BusyIndicator {
                                        visible: appController.isAnalyzing
                                                 || appController.isBuilding
                                                 || appController.isInstalling
                                        running: visible
                                        Layout.preferredWidth: 20
                                        Layout.preferredHeight: 20
                                        Accessible.name: "Operation in progress"
                                    }
                                    ColumnLayout {
                                        Layout.fillWidth: true
                                        spacing: 2
                                        Text {
                                            Layout.fillWidth: true
                                            text: appController.isInstalling
                                                  ? appController.installLabel
                                                  : appController.isBuilding
                                                  ? appController.buildLabel
                                                  : appController.isAnalyzing
                                                  ? appController.analysisLabel
                                                  : appController.notice
                                            color: "#dadada"
                                            font.pixelSize: 12
                                            HoverHandler { id: statusHover }
                                            ToolTip.visible: truncated && statusHover.hovered
                                            ToolTip.text: text
                                            ToolTip.delay: 250
                                            font.weight: operationPanel.operationActive
                                                         ? Font.Medium : Font.Normal
                                            elide: Text.ElideRight
                                        }
                                        Text {
                                            Layout.fillWidth: true
                                            visible: operationPanel.operationActive
                                            text: operationPanel.operationDetail
                                            color: "#7f8a92"
                                            font.pixelSize: 9
                                            elide: Text.ElideMiddle
                                        }
                                    }
                                    Text {
                                        visible: operationPanel.operationActive
                                        text: Math.round(operationPanel.operationProgress * 100) + "%"
                                              + (appController.operationElapsed ? "  •  " + appController.operationElapsed : "")
                                        color: "#d8d8d8"
                                        font.pixelSize: 11
                                        font.weight: Font.DemiBold
                                    }
                                    AppButton {
                                        visible: appController.noticeTone === "error"
                                                 && appController.hasFailureReport
                                                 && !appController.isBusy
                                        text: "Open report"
                                        quiet: true
                                        onClicked: appController.openFailureReport()
                                    }
                                    AppButton {
                                        visible: appController.noticeTone === "error"
                                                 && !appController.isBusy
                                        text: "Open logs"
                                        quiet: true
                                        onClicked: logWindow.openWindow()
                                    }
                                    AppButton {
                                        visible: appController.noticeTone === "error"
                                                 && !appController.isBusy
                                                 && appController.hasBundle
                                                 && !appController.isAnalyzing
                                        text: "Copy error"
                                        quiet: true
                                        tip: "Copy the message above to the clipboard"
                                        onClicked: appController.copyText(appController.notice)
                                    }
                                    AppButton {
                                        visible: appController.noticeTone === "error" && !appController.isBusy
                                        text: "Report a bug"
                                        quiet: true
                                        onClicked: appController.reportBug()
                                    }
                                    AppButton {
                                        visible: appController.canRecheckBuild && !appController.isInstalling
                                        text: "↻"
                                        Accessible.name: "Refresh build checks"
                                        tip: "Check the output folder and build requirements again"
                                        quiet: true
                                        onClicked: appController.recheckBuild()
                                    }
                                    AppButton {
                                        visible: appController.scanningSource
                                        text: "Cancel scan"
                                        onClicked: appController.startOver()
                                    }
                                    AppButton {
                                        id: buildButton
                                        visible: !appController.scanningSource
                                        text: appController.isInstalling ? "Cancel install"
                                              : appController.canRetryObbs ? appController.retryFilesLabel
                                              : appController.buildActionLabel
                                        primary: !appController.isBuilding && !appController.isInstalling
                                        enabled: appController.isInstalling || appController.canRetryObbs
                                                 || appController.isBuilding
                                                 || appController.canBuild
                                                 || appController.hasBuildResult
                                        tip: appController.isInstalling ? "Stop after the current APK or OBB finishes"
                                             : appController.isBuilding ? "Stop the build at the next safe point"
                                             : appController.hasBuildResult ? "Open the finished folder"
                                             : "Build the renamed copy (Ctrl+B)"
                                        onClicked: {
                                            if (appController.isInstalling)
                                                appController.cancelInstall()
                                            else if (appController.canRetryObbs)
                                                appController.retryFailedObbs()
                                            else
                                                appController.requestBuild()
                                        }
                                    }
                                }
                                ThinProgress {
                                    visible: operationPanel.operationActive
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.bottom: parent.bottom
                                    anchors.leftMargin: 15
                                    anchors.rightMargin: 15
                                    anchors.bottomMargin: 8
                                    thickness: 8
                                    value: operationPanel.operationProgress
                                    fillColor: window.accent
                                }
                            }
                        }
                    }
                }

                // Library
                Item {
                    ColumnLayout {
                        anchors.fill: parent
                        anchors.leftMargin: window.pageMargin
                        anchors.rightMargin: window.pageMargin
                        anchors.topMargin: 16
                        anchors.bottomMargin: 24
                        spacing: 12

                        RowLayout {
                            Layout.fillWidth: true
                            Layout.preferredHeight: 42
                            spacing: 10
                            ColumnLayout {
                                Layout.fillWidth: true
                                Layout.minimumWidth: 180
                                spacing: 2
                                Text {
                                    Layout.fillWidth: true
                                    text: libraryController.statusText
                                    color: window.textPrimary
                                    font.pixelSize: 12
                                    font.weight: Font.DemiBold
                                    elide: Text.ElideRight
                                }
                                Text {
                                    Layout.fillWidth: true
                                    text: libraryController.actionText
                                          ? libraryController.actionText
                                          : "Select an installed app, then choose an APK, ZIP or complete game folder."
                                    color: libraryController.actionText ? "#aebdca" : window.textSecondary
                                    font.pixelSize: 10
                                    elide: Text.ElideRight
                                }
                            }
                            Item {
                                Layout.preferredWidth: 88
                                Layout.preferredHeight: 36
                                AppButton {
                                    anchors.fill: parent
                                    text: libraryController.isLoading ? "Refreshing…" : "Refresh"
                                    enabled: libraryController.isConnected
                                             && !libraryController.isLoading
                                             && !appController.isBusy
                                             && !bulkController.isBusy
                                    onClicked: libraryController.refresh()
                                }
                            }
                            AppButton {
                                visible: Boolean(libraryController.errorMessage)
                                         || libraryController.actionFailed
                                         || Boolean(libraryController.selected.identityError)
                                text: "Report a bug"
                                quiet: true
                                onClicked: appController.reportBug()
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 8
                            TextField {
                                objectName: "librarySearchField"
                                placeholderTextColor: "#a7abb5"
                                Layout.fillWidth: true
                                placeholderText: "Search apps by name or package ID"
                                text: libraryController.searchQuery
                                color: window.textPrimary
                                selectByMouse: true
                                onTextEdited: libraryController.setSearchQuery(text)
                                background: Rectangle {
                                    color: "#161619"
                                    radius: 3
                                    border.color: parent.activeFocus ? window.accent : window.line
                                }
                            }
                            AppButton {
                                text: "Clear"
                                quiet: true
                                visible: libraryController.searchQuery.length > 0
                                onClicked: libraryController.setSearchQuery("")
                            }
                        }

                        Rectangle {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            radius: 3
                            color: window.panel
                            border.width: 1
                            border.color: window.line

                            ColumnLayout {
                                visible: libraryController.isEmpty || libraryController.rows.length === 0
                                anchors.centerIn: parent
                                width: Math.min(parent.width - 70, 480)
                                spacing: 12
                                BusyIndicator {
                                    visible: libraryController.isLoading
                                    running: visible
                                    Layout.alignment: Qt.AlignHCenter
                                    Layout.preferredWidth: 30
                                    Layout.preferredHeight: 30
                                }
                                Rectangle {
                                    visible: !libraryController.isLoading
                                    Layout.alignment: Qt.AlignHCenter
                                    Layout.preferredWidth: 34
                                    Layout.preferredHeight: 34
                                    radius: 17
                                    color: "#24242a"
                                    Text {
                                        anchors.centerIn: parent
                                        text: libraryController.isConnected ? "•" : "—"
                                        color: libraryController.errorMessage ? "#e3b74a" : "#777777"
                                        font.pixelSize: 18
                                    }
                                }
                                Text {
                                    Layout.fillWidth: true
                                    text: !libraryController.isEmpty && libraryController.rows.length === 0
                                          ? "No apps match your search" : libraryController.statusText
                                    color: window.textPrimary
                                    font.pixelSize: 12
                                    font.weight: Font.Medium
                                    horizontalAlignment: Text.AlignHCenter
                                    wrapMode: Text.WordWrap
                                }
                                Text {
                                    visible: !libraryController.isLoading && libraryController.isEmpty
                                    Layout.fillWidth: true
                                    text: !libraryController.isConnected
                                          ? "Keep the headset awake and approve USB debugging when prompted."
                                          : libraryController.errorMessage
                                          ? "The rest of the app is still available. Reconnect the headset or try again."
                                          : "Only user-installed apps are shown; system packages are hidden."
                                    color: window.textSecondary
                                    font.pixelSize: 10
                                    horizontalAlignment: Text.AlignHCenter
                                    wrapMode: Text.WordWrap
                                }
                                AppButton {
                                    visible: libraryController.isEmpty && libraryController.isConnected
                                             && !libraryController.isLoading
                                    Layout.alignment: Qt.AlignHCenter
                                    text: "Try again"
                                    primary: Boolean(libraryController.errorMessage)
                                    enabled: !appController.isBusy && !bulkController.isBusy
                                    onClicked: libraryController.refresh()
                                }
                            }

                            ListView {
                                pixelAligned: true
                                id: libraryList
                                objectName: "libraryList"
                                visible: !libraryController.isEmpty
                                anchors.fill: parent
                                anchors.margins: 1
                                clip: true
                                model: libraryController.rows
                                reuseItems: true
                                cacheBuffer: 128
                                interactive: false
                                boundsBehavior: Flickable.StopAtBounds
                                ScrollWheel { viewport: libraryList }
                                ScrollBar.vertical: AppScrollBar {}
                                currentIndex: model.findIndex(row => row.id === libraryController.selectedId)
                                keyNavigationEnabled: true
                                focus: true
                                Keys.onUpPressed: libraryController.selectOffset(-1)
                                Keys.onDownPressed: libraryController.selectOffset(1)
                                delegate: Rectangle {
                                            required property var modelData
                                            width: libraryList.width
                                            height: 64
                                            color: libraryController.selectedId === modelData.id
                                                   ? "#24242a"
                                                   : rowMouse.containsMouse ? "#202025" : "transparent"
                                            Behavior on color { ColorAnimation { duration: 100 } }

                                            Rectangle {
                                                anchors.bottom: parent.bottom
                                                anchors.left: parent.left
                                                anchors.right: parent.right
                                                height: 1
                                                color: window.line
                                            }
                                            RowLayout {
                                                anchors.fill: parent
                                                anchors.leftMargin: 12
                                                anchors.rightMargin: 16
                                                spacing: 10
                                                Rectangle {
                                                    Layout.preferredWidth: 32
                                                    Layout.preferredHeight: 32
                                                    radius: 4
                                                    color: "#2b2b31"
                                                    border.width: 1
                                                    border.color: "#3a3a43"
                                                    clip: true
                                                    Image {
                                                        id: libraryIconImage
                                                        anchors.fill: parent
                                                        anchors.margins: 2
                                                        source: modelData.iconUrl || ""
                                                        fillMode: Image.PreserveAspectFit
                                                        asynchronous: true
                                                        cache: true
                                                        // Decode launcher icons at display size, not 512 px.
                                                        sourceSize: Qt.size(64, 64)
                                                    }
                                                    Text {
                                                        visible: !modelData.iconUrl
                                                        anchors.centerIn: parent
                                                        text: modelData.gameName
                                                              ? modelData.gameName.charAt(0).toUpperCase()
                                                              : "?"
                                                        color: "#999999"
                                                        font.pixelSize: 15
                                                        font.weight: Font.DemiBold
                                                    }
                                                }
                                                ColumnLayout {
                                                    Layout.fillWidth: true
                                                    spacing: 4
                                                    RowLayout {
                                                        Layout.fillWidth: true
                                                        spacing: 8
                                                        Text {
                                                            Layout.fillWidth: true
                                                            text: modelData.gameName
                                                            color: window.textPrimary
                                                            font.pixelSize: 13
                                                            font.weight: Font.DemiBold
                                                            elide: Text.ElideRight
                                                        }
                                                        Text {
                                                            visible: Boolean(modelData.managed)
                                                            text: modelData.status
                                                            color: modelData.keyReady ? "#78b894" : "#e3b74a"
                                                            font.pixelSize: 10
                                                        }
                                                    }
                                                    Text {
                                                        Layout.fillWidth: true
                                                        text: modelData.gameName !== modelData.targetPackage
                                                              ? modelData.targetPackage : modelData.versionText
                                                        color: window.textSecondary
                                                        font.pixelSize: 10
                                                        elide: Text.ElideMiddle
                                                    }
                                                }
                                                ColumnLayout {
                                                    spacing: 4
                                                    Text {
                                                        visible: Boolean(modelData.versionText)
                                                                 && modelData.gameName !== modelData.targetPackage
                                                        Layout.alignment: Qt.AlignRight
                                                        text: modelData.versionText
                                                        color: window.textSecondary
                                                        font.pixelSize: 10
                                                    }
                                                    Text {
                                                        visible: Boolean(modelData.managed)
                                                        Layout.alignment: Qt.AlignRight
                                                        text: modelData.keyStatus
                                                        color: modelData.managed
                                                               ? (modelData.keyReady ? "#78b894" : "#e3b74a")
                                                               : "#888888"
                                                        font.pixelSize: 10
                                                    }
                                                }
                                            }
                                            MouseArea {
                                                id: rowMouse
                                                anchors.fill: parent
                                                enabled: !appController.isBusy
                                                hoverEnabled: true
                                                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                                                onClicked: libraryController.select(modelData.id)
                                            }
                                }
                            }
                        }

                        Rectangle {
                            visible: Boolean(libraryController.selectedId)
                                     && libraryController.isConnected
                            Layout.fillWidth: true
                            Layout.preferredHeight: visible ? 108 : 0
                            radius: 3
                            color: window.panel
                            border.width: 1
                            border.color: window.line
                            RowLayout {
                                anchors.fill: parent
                                anchors.margins: 15
                                spacing: 18
                                ColumnLayout {
                                    Layout.fillWidth: true
                                    spacing: 4
                                    Text {
                                        Layout.fillWidth: true
                                        text: libraryController.selected.gameName || "Selected app"
                                        color: window.textPrimary
                                        font.pixelSize: 12
                                        font.weight: Font.DemiBold
                                        elide: Text.ElideRight
                                    }
                                    Text {
                                        Layout.fillWidth: true
                                        text: libraryController.selected.identityError
                                              || "Choose an APK, ZIP or complete game folder to update this app."
                                        color: libraryController.selected.identityError ? "#e3b74a" : window.textSecondary
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }
                                    Text {
                                        Layout.fillWidth: true
                                        visible: Boolean(libraryController.selected.managed)
                                                 && !libraryController.selected.identityError
                                        text: "Updates reuse this app's saved signing key."
                                        color: window.textSecondary
                                        font.pixelSize: 10
                                        elide: Text.ElideMiddle
                                    }
                                }
                                ColumnLayout {
                                    spacing: 8
                                    RowLayout {
                                        Layout.fillWidth: true
                                        spacing: 7
                                        AppButton {
                                            visible: Boolean(libraryController.selected.storedOnQuest)
                                            text: "Export key…"
                                            implicitHeight: 26
                                            font.pixelSize: 12
                                            quiet: true
                                            enabled: !libraryController.archiveBusy
                                            onClicked: fileDialogController.saveLibraryArchive(
                                                "libraryExportSelected",
                                                "Export this app's update identity",
                                                (libraryController.selected.targetPackage || "QAPKR identity") + ".qarlib",
                                                libraryController.libraryPath
                                            )
                                        }
                                        AppButton {
                                            text: libraryController.selected.storedOnQuest
                                                  ? "Replace key…" : "Restore key…"
                                            implicitHeight: 26
                                            font.pixelSize: 12
                                            quiet: true
                                            enabled: !libraryController.archiveBusy
                                            onClicked: fileDialogController.chooseLibraryArchive(
                                                "libraryImport",
                                                "Restore the selected app's QAPKR identity",
                                                libraryController.libraryPath
                                            )
                                        }
                                        AppButton {
                                            visible: Boolean(libraryController.selected.storedOnQuest)
                                                     || Boolean(libraryController.selected.identityError)
                                            text: "Remove key"
                                            implicitHeight: 26
                                            font.pixelSize: 12
                                            danger: true
                                            enabled: !libraryController.archiveBusy
                                            onClicked: libraryDeleteDialog.open()
                                        }
                                    }
                                    RowLayout {
                                      Layout.fillWidth: true
                                      spacing: 8
                                      AppButton {
                                        text: "Update from APK / ZIP…"
                                        enabled: libraryController.selectedId
                                                 && !appController.isBusy
                                                 && !libraryController.selected.identityError
                                        onClicked: {
                                            appController.prepareLibraryUpdate(libraryController.selectedId)
                                            fileDialogController.chooseApk(
                                                "libraryUpdate",
                                                "Choose an APK or ZIP",
                                                libraryController.selected.sourcePath || ""
                                            )
                                        }
                                    }
                                      AppButton {
                                        text: "Update folder…"
                                        primary: true
                                        enabled: libraryController.selectedId
                                                 && !appController.isBusy
                                                 && !libraryController.selected.identityError
                                        onClicked: {
                                            appController.prepareLibraryUpdate(libraryController.selectedId)
                                            fileDialogController.chooseFolder(
                                                "libraryUpdate",
                                                "Choose a game folder",
                                                libraryController.selected.sourcePath || ""
                                            )
                                        }
                                      }
                                    }
                                }
                            }
                        }
                    }
                }

                // Bulk page
                Item {
                    ColumnLayout {
                        anchors.fill: parent
                        anchors.leftMargin: window.pageMargin
                        anchors.rightMargin: window.pageMargin
                        anchors.topMargin: 16
                        anchors.bottomMargin: 26
                        spacing: 12

                        RowLayout {
                            Layout.fillWidth: true
                            Item { Layout.fillWidth: true }
                            AppButton {
                                text: "Add APKs / ZIPs…"
                                primary: true
                                enabled: !bulkController.isBusy && !appController.isBusy
                                tip: "Add one or more APKs or game ZIPs"
                                onClicked: fileDialogController.chooseApks(
                                    "bulkApks",
                                    "Add Quest APKs or ZIPs",
                                    appController.folderPath || appController.lastSourceFolder
                                )
                            }
                            AppButton {
                                text: "Add folder…"
                                enabled: !bulkController.isBusy && !appController.isBusy
                                tip: "Add one game folder containing an APK and its OBB files"
                                onClicked: fileDialogController.chooseFolder(
                                    "bulkFolder",
                                    "Add a game folder",
                                    appController.folderPath || appController.lastSourceFolder
                                )
                            }
                            AppButton {
                                text: "Scan parent…"
                                enabled: !bulkController.isBusy && !appController.isBusy
                                tip: "Add every game folder found directly inside a parent folder"
                                onClicked: fileDialogController.chooseFolder(
                                    "bulkScan",
                                    "Scan a parent containing game folders",
                                    appController.folderPath || appController.lastSourceFolder
                                )
                            }
                        }

                        Panel {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            Layout.minimumHeight: 220
                            color: windowDrop.containsDrag ? "#202025" : window.panel
                            border.color: windowDrop.containsDrag ? window.accent : window.line
                            Behavior on color { ColorAnimation { duration: 100 } }


                            ListView {
                                pixelAligned: true
                                id: bulkList
                                anchors.fill: parent
                                anchors.margins: 1
                                clip: true
                                spacing: 1
                                model: bulkController.items
                                visible: bulkController.count > 0
                                reuseItems: true
                                boundsBehavior: Flickable.StopAtBounds
                                ScrollBar.vertical: AppScrollBar {}

                                delegate: Rectangle {
                                    id: bulkRow
                                    required property int index
                                    required property string folderName
                                    required property string folderPath
                                    required property string apkName
                                    required property string obbSummary
                                    required property string currentPackage
                                    required property string targetPackage
                                    required property string itemStatus
                                    required property string itemDetail
                                    required property string itemTone
                                    required property real itemProgress
                                    required property bool itemBuilt
                                    required property bool itemInstalled
                                    width: bulkList.width
                                    height: 92
                                    color: index % 2 ? "#1b1b1f" : "#1d1d21"

                                    RowLayout {
                                        anchors.fill: parent
                                        anchors.leftMargin: 16
                                        anchors.rightMargin: 10
                                        spacing: 12
                                        Rectangle {
                                            Layout.preferredWidth: 8
                                            Layout.preferredHeight: 8
                                            radius: 4
                                            color: window.toneColor(bulkRow.itemTone, "#737373")
                                        }
                                        ColumnLayout {
                                            Layout.fillWidth: true
                                            spacing: 3
                                            RowLayout {
                                                Layout.fillWidth: true
                                                Text {
                                                    Layout.maximumWidth: Math.max(120, bulkRow.width * 0.45)
                                                    text: bulkRow.folderName
                                                    color: window.textPrimary
                                                    font.pixelSize: 13
                                                    font.weight: Font.DemiBold
                                                    elide: Text.ElideMiddle
                                                }
                                                Text {
                                                    text: bulkRow.apkName + "  •  " + bulkRow.obbSummary
                                                    color: "#a0a0a6"
                                                    font.pixelSize: 10
                                                    Layout.fillWidth: true
                                                    elide: Text.ElideRight
                                                }
                                            }
                                            Text {
                                                Layout.fillWidth: true
                                                text: bulkRow.currentPackage + "  →  " + bulkRow.targetPackage
                                                color: "#a9a9a9"
                                                font.pixelSize: 11
                                                elide: Text.ElideMiddle
                                            }
                                            Text {
                                                Layout.fillWidth: true
                                                text: bulkRow.itemDetail
                                                color: bulkRow.itemTone === "error" ? "#e88780" : "#a0a0a6"
                                                font.pixelSize: 10
                                                elide: Text.ElideRight
                                                ToolTip.visible: detailHover.containsMouse && truncated
                                                ToolTip.text: bulkRow.itemDetail
                                                ToolTip.delay: 400
                                                MouseArea {
                                                    id: detailHover
                                                    anchors.fill: parent
                                                    hoverEnabled: true
                                                    acceptedButtons: Qt.NoButton
                                                }
                                            }
                                        }
                                        Rectangle {
                                            Layout.preferredWidth: statusText.implicitWidth + 18
                                            Layout.preferredHeight: 26
                                            radius: 13
                                            color: bulkRow.itemTone === "success" ? "#263c32"
                                                 : bulkRow.itemTone === "error" ? "#402424"
                                                 : bulkRow.itemTone === "warning" ? "#3a3418"
                                                 : "#2b2b31"
                                            Text {
                                                id: statusText
                                                anchors.centerIn: parent
                                                text: bulkRow.itemStatus
                                                color: "#d0d0d0"
                                                font.pixelSize: 10
                                                font.weight: Font.Medium
                                            }
                                        }
                                        AppButton {
                                            text: "More…"
                                            quiet: true
                                            enabled: !bulkController.isBusy
                                            onClicked: itemMenu.open()
                                            AppMenu {
                                                id: itemMenu
                                                AppMenuItem {
                                                    text: "Edit app ID…"
                                                    enabled: !bulkRow.itemBuilt && !bulkRow.itemInstalled
                                                    onTriggered: idEditor.edit(bulkRow.index, bulkRow.targetPackage)
                                                }
                                                AppMenuItem { text: "Open output"; enabled: bulkRow.itemBuilt; onTriggered: bulkController.openOutput(bulkRow.index) }
                                                AppMenuItem { text: "Copy error"; enabled: bulkRow.itemTone === "error"; onTriggered: bulkController.copyDetail(bulkRow.index) }
                                                AppMenuItem { text: "Report a bug"; onTriggered: appController.reportBug() }
                                                AppMenuItem { text: "Remove"; onTriggered: bulkController.removeItem(bulkRow.index) }
                                            }
                                        }
                                    }
                                    ThinProgress {
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.bottom: parent.bottom
                                        visible: bulkRow.itemProgress > 0 && bulkRow.itemProgress < 1
                                        value: bulkRow.itemProgress
                                        fillColor: window.accent
                                    }
                                }
                            }

                            Column {
                                anchors.centerIn: parent
                                width: Math.min(parent.width - 80, 430)
                                spacing: 10
                                visible: bulkController.count === 0
                                Text {
                                    width: parent.width
                                    text: "No games in the queue"
                                    color: window.textPrimary
                                    font.pixelSize: 17
                                    font.weight: Font.DemiBold
                                    horizontalAlignment: Text.AlignHCenter
                                }
                                Text {
                                    width: parent.width
                                    text: "Drop several game folders here, select APKs or ZIPs, or scan one parent folder."
                                    color: window.textSecondary
                                    font.pixelSize: 12
                                    wrapMode: Text.WordWrap
                                    horizontalAlignment: Text.AlignHCenter
                                    lineHeight: 1.25
                                }
                            }
                        }

                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: bulkController.hasOverview ? 66 : 0
                            visible: bulkController.hasOverview
                            radius: 3
                            color: "#202722"
                            border.width: 1
                            border.color: "#3d5747"
                            RowLayout {
                                anchors.fill: parent
                                anchors.leftMargin: 14
                                anchors.rightMargin: 8
                                spacing: 10
                                ColumnLayout {
                                    Layout.fillWidth: true
                                    spacing: 2
                                    Text { text: bulkController.overviewTitle; color: "#d8e6dd"; font.pixelSize: 12; font.weight: Font.DemiBold }
                                    Text {
                                        text: bulkController.overviewText.split("\n")[0]
                                        color: "#adc2b6"
                                        font.pixelSize: 11
                                        Layout.fillWidth: true
                                        elide: Text.ElideRight
                                    }
                                }
                                AppButton { visible: bulkController.hasFailedBuilds; text: "Retry builds"; onClicked: bulkController.retryBuilds() }
                                AppButton { visible: bulkController.hasFailedInstalls; text: "Retry installs"; onClicked: bulkController.retryInstalls() }
                                AppButton { text: "Dismiss"; quiet: true; onClicked: bulkController.dismissOverview() }
                            }
                        }

                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: 112
                            radius: 3
                            color: window.panel
                            border.width: 1
                            border.color: window.line
                            RowLayout {
                                anchors.fill: parent
                                anchors.margins: 14
                                spacing: 24
                                ColumnLayout {
                                    Layout.minimumWidth: 200
                                    Layout.preferredWidth: 300
                                    Layout.maximumWidth: 340
                                    Layout.fillHeight: true
                                    spacing: 5
                                    Text { text: "PACKAGE ID SUFFIX"; color: "#a0a0a6"; font.pixelSize: 9; font.weight: Font.DemiBold; font.letterSpacing: 1 }
                                    TextField {
                                        Layout.fillWidth: true
                                        Layout.preferredHeight: 34
                                        text: bulkController.suffix
                                        enabled: bulkController.canEditSuffix
                                        color: window.textPrimary
                                        selectByMouse: true
                                        onTextEdited: bulkController.setSuffix(text)
                                        background: Rectangle { color: "#161619"; border.width: 1; border.color: bulkController.suffixError ? "#6f3835" : "#3a3a43"; radius: 3 }
                                    }
                                    Text {
                                        Layout.fillWidth: true
                                        text: bulkController.suffixError || "Example: com.studio.game + a → com.studio.gamea"
                                        color: bulkController.suffixError ? "#e88780" : "#a0a0a6"
                                        font.pixelSize: 9
                                        elide: Text.ElideRight
                                    }
                                }
                                Rectangle { Layout.preferredWidth: 1; Layout.fillHeight: true; color: window.line }
                                ColumnLayout {
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    spacing: 0
                                    SettingRow {
                                        Layout.fillWidth: true
                                        compact: true
                                        enabled: !bulkController.isBusy
                                        title: "Rename each game in place"
                                        detail: "Faster and uses less space. Changes the original folders"
                                        checked: bulkController.replaceSources
                                        onChanged: value => bulkController.setReplaceSources(value)
                                    }
                                    SettingRow {
                                        Layout.fillWidth: true
                                        compact: true
                                        enabled: !bulkController.isBusy
                                        title: "Delete each installed folder after success"
                                        detail: "App-created outputs only, after APK and OBB verification"
                                        checked: bulkController.cleanupAfterInstall
                                        onChanged: value => bulkController.setCleanupAfterInstall(value)
                                    }
                                }
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            Text {
                                text: bulkController.countLabel + "  •  " + bulkController.status
                                      + (bulkController.isBusy
                                         ? "  •  " + Math.round(bulkController.progress * 100) + "%"
                                         : "")
                                color: "#a8a8a8"
                                font.pixelSize: 11
                                Layout.fillWidth: true
                                elide: Text.ElideRight
                                HoverHandler { id: bulkStatusHover }
                                ToolTip.visible: truncated && bulkStatusHover.hovered
                                ToolTip.text: text
                            }
                            Item { Layout.fillWidth: true }
                            AppButton {
                                text: bulkController.isBusy ? "Cancel safely" : "Build queue"
                                primary: !bulkController.isBusy
                                enabled: bulkController.isBusy
                                         || (bulkController.canBuild && !appController.isBusy)
                                onClicked: bulkController.isBusy ? bulkController.cancel() : bulkController.requestBuild()
                            }
                            AppButton {
                                text: "Install queue"
                                primary: true
                                enabled: !bulkController.isBusy
                                         && !appController.isBusy
                                         && bulkController.canInstall
                                onClicked: bulkController.requestInstall()
                            }
                            AppButton {
                                visible: bulkController.hasInstalled
                                text: "Remove finished"
                                quiet: true
                                enabled: !bulkController.isBusy
                                tip: "Drop installed games from the queue"
                                onClicked: bulkController.removeFinished()
                            }
                            AppButton {
                                text: "Clear"
                                enabled: !bulkController.isBusy && bulkController.count > 0
                                onClicked: bulkController.clear()
                            }
                        }
                        ThinProgress {
                            Layout.fillWidth: true
                            Layout.preferredHeight: bulkController.isBusy ? 2 : 0
                            visible: bulkController.isBusy
                            value: bulkController.progress
                            fillColor: window.accent
                        }
                    }
                }

                // APK Inspector
                InspectorPage {
                    textPrimary: window.textPrimary
                    textSecondary: window.textSecondary
                    line: window.line
                    panel: window.panel
                    accent: window.accent
                    pageMargin: window.pageMargin
                }

                // Settings page
                Item {
                    PageScroller {
                        id: settingsScroll
                        objectName: "settingsScroll"
                        scrollToMouseFocus: false
                        wheelStep: Math.round(Math.min(420, height * 0.5))
                        pixelScrollScale: 3.0
                        anchors.fill: parent
                        page: settingsColumn

                        ColumnLayout {
                            id: settingsColumn
                            x: window.pageMargin
                            y: settingsScroll.topInset
                            width: settingsScroll.width - 2 * window.pageMargin
                            spacing: 18

                            Panel {
                                Layout.fillWidth: true
                                Layout.preferredHeight: toolsColumn.implicitHeight + 36
                                ColumnLayout {
                                    id: toolsColumn
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.top: parent.top
                                    anchors.margins: 18
                                    spacing: 8
                                    RowLayout {
                                        Layout.fillWidth: true
                                        SectionLabel { text: "ANDROID TOOLS" }
                                        Item { Layout.fillWidth: true }
                                        Text {
                                            text: toolController.allReady ? "READY" : "NEEDS ATTENTION"
                                            color: toolController.allReady ? "#78b894" : "#e3b74a"
                                            font.pixelSize: 9
                                            font.weight: Font.DemiBold
                                            font.letterSpacing: 0.6
                                        }
                                    }
                                    Repeater {
                                        model: toolController.toolRows
                                        delegate: RowLayout {
                                            required property var modelData
                                            Layout.fillWidth: true
                                            Layout.preferredHeight: 27
                                            spacing: 9
                                            Rectangle {
                                                Layout.preferredWidth: 7
                                                Layout.preferredHeight: 7
                                                radius: 4
                                                color: modelData.status === "ready" ? "#70b18f"
                                                     : modelData.status === "damaged" ? "#e5706a"
                                                     : "#e3b74a"
                                            }
                                            Text {
                                                Layout.maximumWidth: toolsColumn.width * 0.5
                                                text: modelData.label + " " + modelData.version
                                                color: window.textPrimary
                                                font.pixelSize: 12
                                                font.weight: Font.Medium
                                                elide: Text.ElideRight
                                            }
                                            Item { Layout.fillWidth: true }
                                            Text {
                                                Layout.maximumWidth: toolsColumn.width * 0.5
                                                text: modelData.detail
                                                color: window.textSecondary
                                                font.pixelSize: 11
                                                elide: Text.ElideMiddle
                                                ToolTip.visible: toolDetailHover.containsMouse && truncated
                                                ToolTip.text: modelData.detail
                                                ToolTip.delay: 400
                                                MouseArea {
                                                    id: toolDetailHover
                                                    anchors.fill: parent
                                                    hoverEnabled: true
                                                    acceptedButtons: Qt.NoButton
                                                }
                                            }
                                        }
                                    }
                                    ThinProgress {
                                        Layout.fillWidth: true
                                        thickness: toolController.isBusy ? 2 : 1
                                        value: toolController.isBusy ? toolController.progress : 0
                                        color: "#2d2d34"
                                        fillColor: window.accent
                                    }
                                    RowLayout {
                                        Layout.fillWidth: true
                                        spacing: 12
                                        ColumnLayout {
                                            Layout.fillWidth: true
                                            spacing: 2
                                            Text {
                                                Layout.fillWidth: true
                                                text: toolController.status
                                                      + (toolController.isBusy
                                                         ? "  " + Math.round(toolController.progress * 100) + "%"
                                                         : "")
                                                color: toolController.tone === "error" ? "#e88780"
                                                     : toolController.tone === "success" ? "#78b894"
                                                     : toolController.tone === "warning" ? "#e3b74a"
                                                     : window.textSecondary
                                                font.pixelSize: 11
                                                elide: Text.ElideRight
                                            }
                                            Text {
                                                Layout.fillWidth: true
                                                text: "Downloads only pinned Apktool and signer files; Java and ADB use the packaged or system copies."
                                                color: "#737373"
                                                font.pixelSize: 10
                                                elide: Text.ElideRight
                                            }
                                        }
                                        AppButton {
                                            visible: toolController.tone === "error" && !toolController.isBusy
                                            text: "Report a bug"
                                            quiet: true
                                            onClicked: appController.reportBug()
                                        }
                                        AppButton {
                                            id: repairToolsButton
                                            text: toolController.actionLabel
                                            enabled: !toolController.isBusy
                                            onClicked: toolController.runAction()
                                        }
                                    }
                                }
                            }

                            Panel {
                                Layout.fillWidth: true
                                Layout.preferredHeight: buildDefaultsColumn.implicitHeight + 36
                                ColumnLayout {
                                    id: buildDefaultsColumn
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.top: parent.top
                                    anchors.margins: 18
                                    spacing: 0
                                    SectionLabel {
                                        text: "BUILD DEFAULTS"
                                        Layout.bottomMargin: 8
                                    }
                                    SettingRow {
                                        Layout.fillWidth: true
                                        title: "Copy and rename OBB files"
                                        detail: "Keep expansion data paired with the renamed package"
                                        checked: appController.settings.copyObbs
                                        onChanged: value => appController.setSetting("copy_obbs", value)
                                    }
                                    SettingRow {
                                        Layout.fillWidth: true
                                        title: "Sign completed APKs"
                                        detail: "Use the rename's own key, or the saved key for a Library update"
                                        checked: appController.settings.signApks
                                        onChanged: value => appController.setSetting("sign_apks", value)
                                    }
                                    SettingRow {
                                        Layout.fillWidth: true
                                        title: "Also rename Java packages (legacy)"
                                        detail: "Move code namespaces too. Refused automatically for apps whose native libraries bind to their Java classes"
                                        checked: appController.settings.renameJavaPackages
                                        onChanged: value => appController.setSetting("rename_java_packages", value)
                                    }
                                    SettingRow {
                                        Layout.fillWidth: true
                                        title: "Change display name of renamed copies (experimental)"
                                        detail: "May cause errors in some apps. Adds a Display name field to the Dashboard and a default suffix below"
                                        checked: appController.settings.changeDisplayName
                                        onChanged: value => appController.setSetting("change_display_name", value)
                                    }
                                    RowLayout {
                                        visible: appController.settings.changeDisplayName
                                        Layout.fillWidth: true
                                        Layout.minimumHeight: 64
                                        Layout.preferredHeight: Math.max(64, implicitHeight + 12)
                                        spacing: 10
                                        ColumnLayout {
                                            Layout.fillWidth: true
                                            spacing: 3
                                            Text {
                                                text: "Display-name suffix"
                                                color: "#e2e2e2"
                                                font.pixelSize: 13
                                                font.weight: Font.Medium
                                            }
                                            Text {
                                                Layout.fillWidth: true
                                                text: appController.settings.labelSuffix
                                                      ? "Copies appear as “Game " + appController.settings.labelSuffix + "” — may cause errors in some apps"
                                                      : "No suffix: copies keep the original name unless a Display name is typed on the Dashboard"
                                                color: appController.settings.labelSuffix ? "#e3b74a" : "#8a8a8a"
                                                font.pixelSize: 11
                                                wrapMode: Text.WordWrap
                                            }
                                        }
                                        Repeater {
                                            model: ["(Dev)", "(Test)", "2"]
                                            delegate: AppButton {
                                                required property string modelData
                                                text: modelData
                                                implicitHeight: 30
                                                leftPadding: 9
                                                rightPadding: 9
                                                font.pixelSize: 11
                                                primary: appController.settings.labelSuffix === modelData
                                                onClicked: appController.setLabelSuffix(
                                                    appController.settings.labelSuffix === modelData ? "" : modelData)
                                            }
                                        }
                                        TextField {
                                            id: labelSuffixField
                                            Layout.preferredWidth: 110
                                            Layout.preferredHeight: 30
                                            text: appController.settings.labelSuffix
                                            placeholderText: "none"
                                            color: window.textPrimary
                                            font.pixelSize: 12
                                            selectByMouse: true
                                            leftPadding: 9
                                            rightPadding: 9
                                            onEditingFinished: {
                                                if (text !== appController.settings.labelSuffix)
                                                    appController.setLabelSuffix(text)
                                            }
                                            background: Rectangle {
                                                radius: 3
                                                color: "#131316"
                                                border.width: 1
                                                border.color: labelSuffixField.activeFocus ? window.accent : "#3e3e48"
                                            }
                                        }
                                    }
                                    RowLayout {
                                        Layout.fillWidth: true
                                        Layout.preferredHeight: 64
                                        spacing: 10
                                        ColumnLayout {
                                            Layout.fillWidth: true
                                            spacing: 3
                                            Text {
                                                text: "Default app ID tag"
                                                color: "#e2e2e2"
                                                font.pixelSize: 13
                                                font.weight: Font.Medium
                                            }
                                            Text {
                                                Layout.fillWidth: true
                                                text: "Tag inserted into newly selected package IDs, e.g. com."
                                                      + appController.settings.defaultTag + ".studio.game"
                                                color: "#848484"
                                                font.pixelSize: 11
                                                elide: Text.ElideRight
                                            }
                                        }
                                        Repeater {
                                            model: ["mr", "dev", "test", "qa"]
                                            delegate: AppButton {
                                                required property string modelData
                                                text: "." + modelData
                                                implicitHeight: 30
                                                leftPadding: 9
                                                rightPadding: 9
                                                font.pixelSize: 11
                                                primary: appController.settings.defaultTag === modelData
                                                onClicked: appController.setDefaultTag(modelData)
                                            }
                                        }
                                        TextField {
                                            id: defaultTagField
                                            Layout.preferredWidth: 110
                                            Layout.preferredHeight: 30
                                            text: appController.settings.defaultTag
                                            placeholderText: "custom"
                                            color: window.textPrimary
                                            font.pixelSize: 12
                                            selectByMouse: true
                                            leftPadding: 9
                                            rightPadding: 9
                                            onEditingFinished: {
                                                if (text !== appController.settings.defaultTag)
                                                    appController.setDefaultTag(text)
                                            }
                                            background: Rectangle {
                                                radius: 3
                                                color: "#131316"
                                                border.width: 1
                                                border.color: defaultTagField.activeFocus ? window.accent : "#3e3e48"
                                            }
                                        }
                                    }
                                }
                            }

                            Panel {
                                Layout.fillWidth: true
                                Layout.preferredHeight: cleanupRow.implicitHeight + 36
                                RowLayout {
                                    id: cleanupRow
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.top: parent.top
                                    anchors.margins: 18
                                    spacing: 16
                                    ColumnLayout {
                                        Layout.fillWidth: true
                                        spacing: 4
                                        SectionLabel { text: "OLD OUTPUT CLEANUP" }
                                        Text {
                                            Layout.fillWidth: true
                                            text: "Move a finished folder created by this app to Trash after a report safety check."
                                            color: window.textSecondary
                                            font.pixelSize: 11
                                            wrapMode: Text.WordWrap
                                        }
                                    }
                                    AppButton {
                                        text: "Choose old output…"
                                        enabled: !appController.isBusy
                                        onClicked: fileDialogController.chooseFolder(
                                            "cleanupOutput",
                                            "Choose an old Quest APK Renamer output",
                                            appController.outputFolder
                                        )
                                    }
                                }
                            }

                            Panel {
                                Layout.fillWidth: true
                                Layout.preferredHeight: appColumn.implicitHeight + 36
                                ColumnLayout {
                                    id: appColumn
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.top: parent.top
                                    anchors.margins: 18
                                    spacing: 0
                                    SectionLabel {
                                        text: "APP"
                                        Layout.bottomMargin: 8
                                    }
                                    SettingRow {
                                        Layout.fillWidth: true
                                        title: "Check for updates"
                                        detail: "Include stable and preview releases"
                                        checked: appController.settings.checkUpdates
                                        onChanged: value => appController.setSetting("check_updates", value)
                                    }
                                    RowLayout {
                                        Layout.fillWidth: true
                                        Layout.preferredHeight: 54
                                        Layout.topMargin: 4
                                        Layout.bottomMargin: 4
                                        spacing: 14
                                        Text {
                                            Layout.fillWidth: true
                                            text: updateController.status
                                            color: updateController.tone === "success" ? "#78b894"
                                                 : updateController.tone === "warning" ? "#e3b74a"
                                                 : window.textSecondary
                                            font.pixelSize: 11
                                            elide: Text.ElideRight
                                        }
                                        AppButton {
                                            text: updateController.isBusy ? "Checking…" : "Check now"
                                            Layout.preferredWidth: 108
                                            Layout.preferredHeight: 36
                                            enabled: !updateController.isBusy
                                            onClicked: updateController.checkNow()
                                        }
                                    }
                                    SettingRow {
                                        Layout.fillWidth: true
                                        title: "Desktop notifications"
                                        detail: "Let me know when a build, install or queue finishes while I’m away."
                                        checked: appController.settings.desktopNotifications
                                        onChanged: value => appController.setSetting("desktop_notifications", value)
                                    }
                                    RowLayout {
                                        Layout.fillWidth: true
                                        Layout.topMargin: 14
                                        spacing: 8
                                        Text {
                                            Layout.fillWidth: true
                                            wrapMode: Text.Wrap
                                            font.pixelSize: 12
                                            color: window.textSecondary
                                            text: desktopActions.status
                                        }
                                        AppButton {
                                            text: "Check size"
                                            enabled: !desktopActions.running && !appController.isBusy && !bulkController.isBusy
                                            onClicked: desktopActions.scan(false)
                                        }
                                        AppButton {
                                            text: "Clear temporary files"
                                            enabled: desktopActions.available && !desktopActions.running && !appController.isBusy && !bulkController.isBusy
                                            onClicked: desktopActions.scan(true)
                                        }
                                    }
                                }
                            }

                            Panel {
                                visible: false
                                Layout.fillWidth: true
                                Layout.preferredHeight: signingColumn.implicitHeight + 36
                                ColumnLayout {
                                    id: signingColumn
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.top: parent.top
                                    anchors.margins: 18
                                    spacing: 8
                                    SectionLabel { text: "SIGNING IDENTITY" }
                                    Text {
                                        Layout.fillWidth: true
                                        text: appController.signingStatus
                                        color: "#a5a5a5"
                                        font.pixelSize: 12
                                        wrapMode: Text.WordWrap
                                    }
                                    SectionLabel {
                                        text: "DEFAULT BACKUP LOCATION"
                                        Layout.topMargin: 3
                                    }
                                    RowLayout {
                                        Layout.fillWidth: true
                                        spacing: 8
                                        Rectangle {
                                            Layout.fillWidth: true
                                            Layout.preferredHeight: 32
                                            radius: 3
                                            color: defaultBackupMouse.containsMouse ? "#232328" : "#1e1e22"
                                            border.width: 1
                                            border.color: defaultBackupMouse.containsMouse ? "#494954" : "#32323a"
                                            Text {
                                                anchors.left: parent.left
                                                anchors.right: parent.right
                                                anchors.verticalCenter: parent.verticalCenter
                                                anchors.margins: 10
                                                text: appController.settings.keyBackupFolder
                                                      || "Not set — ask after the first signed build"
                                                color: appController.settings.keyBackupFolder
                                                       ? window.textSecondary : "#a0a0a6"
                                                font.pixelSize: 10
                                                elide: Text.ElideMiddle
                                            }
                                            MouseArea {
                                                id: defaultBackupMouse
                                                anchors.fill: parent
                                                enabled: !appController.isBusy
                                                hoverEnabled: true
                                                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                                                onClicked: fileDialogController.chooseFolder(
                                                    "defaultKeyBackup",
                                                    "Choose the default signing-key backup location",
                                                    appController.settings.keyBackupFolder
                                                    || appController.folderPath
                                                )
                                            }
                                        }
                                        AppButton {
                                            text: appController.settings.keyBackupFolder ? "Change…" : "Choose…"
                                            enabled: !appController.isBusy
                                            onClicked: fileDialogController.chooseFolder(
                                                "defaultKeyBackup",
                                                "Choose the default signing-key backup location",
                                                appController.settings.keyBackupFolder
                                                || appController.folderPath
                                            )
                                        }
                                        AppButton {
                                            visible: Boolean(appController.settings.keyBackupFolder)
                                            text: "Clear"
                                            quiet: true
                                            enabled: !appController.isBusy
                                            onClicked: appController.clearDefaultKeyBackupFolder()
                                        }
                                    }
                                    RowLayout {
                                        Layout.fillWidth: true
                                        spacing: 8
                                        AppButton {
                                            text: "Back up key…"
                                            enabled: appController.canBackupSigningKey
                                            onClicked: fileDialogController.chooseFolder(
                                                "signingBackup",
                                                "Choose where to save the private signing-key backup",
                                                appController.folderPath
                                            )
                                        }
                                        AppButton {
                                            text: "Restore backup…"
                                            enabled: appController.canRestoreSigningKey
                                            onClicked: fileDialogController.chooseFolder(
                                                "signingRestore",
                                                "Choose a signing-key backup folder",
                                                appController.folderPath
                                            )
                                        }
                                        Item { Layout.fillWidth: true }
                                    }
                                }
                            }

                            Panel {
                                visible: appController.wirelessSupported
                                Layout.fillWidth: true
                                Layout.preferredHeight: wirelessColumn.implicitHeight + 36
                                ColumnLayout {
                                    id: wirelessColumn
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.top: parent.top
                                    anchors.margins: 18
                                    spacing: 10
                                    RowLayout {
                                        Layout.fillWidth: true
                                        SectionLabel { text: "WIRELESS ADB" }
                                        Item { Layout.fillWidth: true }
                                        Text {
                                            text: appController.isWirelessDevice ? "CONNECTED OVER WI-FI"
                                                : appController.wirelessBusy ? "WORKING…" : ""
                                            color: appController.isWirelessDevice ? "#78b894" : "#9a9a9a"
                                            font.pixelSize: 9
                                            font.weight: Font.DemiBold
                                            font.letterSpacing: 0.6
                                        }
                                    }
                                    Text {
                                        Layout.fillWidth: true
                                        text: "Connect the headset by USB once and press Enable over USB, or enter the "
                                              + "address shown in the headset's Wireless debugging settings. The Quest "
                                              + "must be on the same Wi-Fi network and stays reachable until it reboots. "
                                              + "Every successful connection is saved below."
                                        color: window.textSecondary
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }
                                    RowLayout {
                                        Layout.fillWidth: true
                                        spacing: 8
                                        TextField {
                                            id: wirelessField
                                            Layout.fillWidth: true
                                            Layout.preferredHeight: 34
                                            text: appController.settings.lastWirelessAddress
                                            placeholderText: "192.168.1.20:5555  (or paste an adb connect line)"
                                            color: window.textPrimary
                                            font.pixelSize: 12
                                            selectByMouse: true
                                            leftPadding: 10
                                            rightPadding: 10
                                            enabled: !appController.wirelessBusy
                                            onAccepted: appController.connectWireless(text)
                                            background: Rectangle {
                                                radius: 3
                                                color: "#131316"
                                                border.width: 1
                                                border.color: wirelessField.activeFocus ? window.accent : "#3e3e48"
                                            }
                                        }
                                        AppButton {
                                            text: "Connect"
                                            primary: true
                                            enabled: !appController.wirelessBusy && wirelessField.text.trim().length > 0
                                            tip: "adb connect to this address and remember it"
                                            onClicked: appController.connectWireless(wirelessField.text)
                                        }
                                        AppButton {
                                            text: "Enable over USB"
                                            enabled: !appController.wirelessBusy
                                                     && appController.deviceTone === "success"
                                                     && !appController.isWirelessDevice
                                            tip: "Switch the USB-connected headset to TCP/IP ADB on port 5555, connect, and remember it"
                                            onClicked: appController.enableWirelessOverUsb()
                                        }
                                    }

                                    // Saved Quests widget
                                    Rectangle {
                                        Layout.fillWidth: true
                                        Layout.topMargin: 4
                                        Layout.preferredHeight: savedColumn.implicitHeight + 2
                                        radius: 4
                                        color: "#151518"
                                        border.width: 1
                                        border.color: "#2f2f36"
                                        ColumnLayout {
                                            id: savedColumn
                                            anchors.left: parent.left
                                            anchors.right: parent.right
                                            anchors.top: parent.top
                                            anchors.margins: 1
                                            spacing: 0
                                            RowLayout {
                                                Layout.fillWidth: true
                                                Layout.preferredHeight: 36
                                                Layout.leftMargin: 12
                                                Layout.rightMargin: 8
                                                spacing: 8
                                                SectionLabel {
                                                    text: "SAVED QUESTS  •  " + appController.savedWirelessDevices.length
                                                }
                                                Item { Layout.fillWidth: true }
                                                AppButton {
                                                    visible: appController.isWirelessDevice || appController.savedWirelessDevices.length > 0
                                                    text: "Disconnect all"
                                                    quiet: true
                                                    implicitHeight: 26
                                                    leftPadding: 9; rightPadding: 9
                                                    font.pixelSize: 11
                                                    enabled: !appController.wirelessBusy
                                                    tip: "adb disconnect — drops every wireless ADB session"
                                                    onClicked: appController.disconnectAllWireless()
                                                }
                                                AppButton {
                                                    visible: appController.savedWirelessDevices.length > 0
                                                    text: "Forget all"
                                                    quiet: true
                                                    danger: false
                                                    implicitHeight: 26
                                                    leftPadding: 9; rightPadding: 9
                                                    font.pixelSize: 11
                                                    enabled: !appController.wirelessBusy
                                                    onClicked: appController.forgetAllWirelessDevices()
                                                }
                                            }
                                            Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: "#2a2a30" }
                                            Text {
                                                visible: appController.savedWirelessDevices.length === 0
                                                Layout.fillWidth: true
                                                Layout.margins: 14
                                                text: "No saved Quests yet. Connect once — over USB with Enable over USB, or by address — and it appears here with its name, address, and last connection time."
                                                color: "#8f8f8f"
                                                font.pixelSize: 11
                                                wrapMode: Text.WordWrap
                                            }
                                            Repeater {
                                                model: appController.savedWirelessDevices
                                                delegate: Rectangle {
                                                    id: savedRow
                                                    required property var modelData
                                                    required property int index
                                                    readonly property bool isCurrent: appController.isWirelessDevice
                                                                                       && appController.currentSerial === modelData.address
                                                    Layout.fillWidth: true
                                                    Layout.preferredHeight: 56
                                                    color: index % 2 ? "#17171a" : "transparent"
                                                    RowLayout {
                                                        anchors.fill: parent
                                                        anchors.leftMargin: 12
                                                        anchors.rightMargin: 8
                                                        spacing: 10
                                                        Rectangle {
                                                            Layout.preferredWidth: 30
                                                            Layout.preferredHeight: 30
                                                            radius: 15
                                                            color: savedRow.isCurrent ? "#25382f" : "#25252b"
                                                            IconImage {
                                                                anchors.centerIn: parent
                                                                width: 14; height: 14
                                                                sourceSize.width: 14; sourceSize.height: 14
                                                                source: Qt.resolvedUrl("../assets/icon-wifi.svg")
                                                                color: savedRow.isCurrent ? "#70b18f" : "#9a9a9a"
                                                            }
                                                        }
                                                        ColumnLayout {
                                                            Layout.fillWidth: true
                                                            spacing: 2
                                                            RowLayout {
                                                                Layout.fillWidth: true
                                                                spacing: 8
                                                                TextField {
                                                                    id: savedLabel
                                                                    Layout.preferredWidth: 200
                                                                    Layout.preferredHeight: 26
                                                                    text: savedRow.modelData.label
                                                                    placeholderText: "Quest"
                                                                    color: window.textPrimary
                                                                    font.pixelSize: 12
                                                                    font.weight: Font.Medium
                                                                    selectByMouse: true
                                                                    leftPadding: 6
                                                                    rightPadding: 6
                                                                    onEditingFinished: {
                                                                        if (text !== savedRow.modelData.label)
                                                                            appController.renameWirelessDevice(savedRow.modelData.address, text)
                                                                    }
                                                                    background: Rectangle {
                                                                        radius: 3
                                                                        color: savedLabel.activeFocus || savedLabel.hovered ? "#131316" : "transparent"
                                                                        border.width: 1
                                                                        border.color: savedLabel.activeFocus ? window.accent
                                                                                    : savedLabel.hovered ? "#34343c" : "transparent"
                                                                    }
                                                                    ToolTip.visible: hovered && !activeFocus
                                                                    ToolTip.delay: 600
                                                                    ToolTip.text: "Click to rename"
                                                                }
                                                                Rectangle {
                                                                    visible: savedRow.isCurrent
                                                                    implicitWidth: connectedTag.implicitWidth + 14
                                                                    implicitHeight: 18
                                                                    radius: 9
                                                                    color: "#263b32"
                                                                    Text {
                                                                        id: connectedTag
                                                                        anchors.centerIn: parent
                                                                        text: "Connected"
                                                                        color: "#78b894"
                                                                        font.pixelSize: 9
                                                                        font.weight: Font.DemiBold
                                                                    }
                                                                }
                                                                Item { Layout.fillWidth: true }
                                                            }
                                                            Text {
                                                                Layout.fillWidth: true
                                                                Layout.leftMargin: 6
                                                                text: savedRow.modelData.address
                                                                      + (savedRow.modelData.last_connected
                                                                         ? "  •  last connected " + savedRow.modelData.last_connected
                                                                         : "")
                                                                color: "#8d8d8d"
                                                                font.pixelSize: 10
                                                                elide: Text.ElideMiddle
                                                            }
                                                        }
                                                        AppButton {
                                                            visible: !savedRow.isCurrent
                                                            text: "Connect"
                                                            implicitHeight: 28
                                                            leftPadding: 10; rightPadding: 10
                                                            font.pixelSize: 11
                                                            enabled: !appController.wirelessBusy
                                                            onClicked: appController.connectWireless(savedRow.modelData.address)
                                                        }
                                                        AppButton {
                                                            visible: savedRow.isCurrent
                                                            text: "Disconnect"
                                                            implicitHeight: 28
                                                            leftPadding: 10; rightPadding: 10
                                                            font.pixelSize: 11
                                                            enabled: !appController.wirelessBusy
                                                            onClicked: appController.disconnectWirelessAddress(savedRow.modelData.address)
                                                        }
                                                        AppButton {
                                                            text: "Copy"
                                                            quiet: true
                                                            implicitHeight: 28
                                                            leftPadding: 9; rightPadding: 9
                                                            font.pixelSize: 11
                                                            tip: "Copy an adb connect command for this Quest"
                                                            onClicked: appController.copyWirelessCommand(savedRow.modelData.address)
                                                        }
                                                        AppButton {
                                                            text: "Forget"
                                                            quiet: true
                                                            implicitHeight: 28
                                                            leftPadding: 9; rightPadding: 9
                                                            font.pixelSize: 11
                                                            enabled: !appController.wirelessBusy
                                                            onClicked: appController.forgetWirelessDevice(savedRow.modelData.address)
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                    Text {
                                        Layout.fillWidth: true
                                        visible: appController.wirelessStatus.length > 0
                                        text: appController.wirelessStatus
                                        color: appController.wirelessTone === "error" ? "#e88780"
                                             : appController.wirelessTone === "success" ? "#78b894"
                                             : appController.wirelessTone === "warning" ? "#e3b74a"
                                             : window.textSecondary
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }
                                    AppButton {
                                        visible: appController.wirelessTone === "error"
                                        text: "Report a bug"
                                        quiet: true
                                        onClicked: appController.reportBug()
                                    }
                                }
                            }

                            RowLayout {
                                Layout.fillWidth: true
                                Text { text: "Quest APK Renamer  •  v" + appVersion; color: "#747474"; font.pixelSize: 10 }
                                Item { Layout.fillWidth: true }
                                AppButton {
                                    text: "Replay tutorial"
                                    quiet: true
                                    enabled: !appController.isBusy && !bulkController.isBusy
                                    onClicked: window.startTutorial()
                                }
                                AppButton { text: "Copy support info"; onClicked: appController.copySupportInformation() }
                                AppButton { text: "Open data folder"; onClicked: appController.openDataFolder() }
                            }
                            RowLayout {
                                Layout.fillWidth: true
                                visible: appController.noticeTone === "error" && !appController.isBusy
                                Text {
                                    Layout.fillWidth: true
                                    text: appController.notice
                                    color: "#e88780"
                                    wrapMode: Text.Wrap
                                }
                                AppButton { text: "Report a bug"; quiet: true; onClicked: appController.reportBug() }
                            }
                        }
                    }
                }
            }
        }
    }
}

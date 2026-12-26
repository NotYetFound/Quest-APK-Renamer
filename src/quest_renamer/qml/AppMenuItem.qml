import QtQuick
import QtQuick.Controls

MenuItem {
    id: item
    implicitHeight: 34
    leftPadding: 11
    rightPadding: 11
    font.pixelSize: 13

    contentItem: Text {
        text: item.text
        font: item.font
        color: item.enabled ? "#e3e3e3" : "#777777"
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
    }

    background: Rectangle {
        radius: 3
        color: item.highlighted && item.enabled ? "#2d2d34" : "transparent"
    }
}

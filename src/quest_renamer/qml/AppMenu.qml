import QtQuick
import QtQuick.Controls

Menu {
    id: menu
    implicitWidth: 190
    padding: 5
    // Stay inside the window when opened from a button near its edge.
    margins: 8

    background: Rectangle {
        radius: 4
        color: "#1f1f24"
        border.width: 1
        border.color: "#43434d"
    }
}

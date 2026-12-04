import QtQuick
import QtQuick.Controls

// Inspector tables use small, unscaled desktop text. Native rendering and full
// hinting keep it aligned to the device pixels, including at fractional DPI.
Label {
    font.pixelSize: 12
    font.hintingPreference: Font.PreferFullHinting
    renderType: Text.NativeRendering
    textFormat: Text.PlainText
}

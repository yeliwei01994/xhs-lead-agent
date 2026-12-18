import Foundation
import CoreGraphics

let args = CommandLine.arguments
if args.count == 4 && args[1] == "click",
   let x = Double(args[2]), let y = Double(args[3]) {
    let point = CGPoint(x: x, y: y)
    guard CGDisplayBounds(CGMainDisplayID()).contains(point),
          let down = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown,
                             mouseCursorPosition: point, mouseButton: .left),
          let up = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp,
                           mouseCursorPosition: point, mouseButton: .left) else { exit(2) }
    down.post(tap: .cghidEventTap)
    up.post(tap: .cghidEventTap)
} else if args.count == 3 && args[1] == "scroll", let dy = Int32(args[2]),
          let event = CGEvent(scrollWheelEvent2Source: nil, units: .line,
                              wheelCount: 1, wheel1: dy, wheel2: 0, wheel3: 0) {
    event.post(tap: .cghidEventTap)
} else {
    exit(2)
}

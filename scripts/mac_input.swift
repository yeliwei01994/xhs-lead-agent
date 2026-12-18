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
} else if (args.count == 3 || args.count == 5) && args[1] == "scroll", let dy = Int32(args[2]),
          let event = CGEvent(scrollWheelEvent2Source: nil, units: .line,
                              wheelCount: 1, wheel1: dy, wheel2: 0, wheel3: 0) {
    if args.count == 5 {
        guard let rawX = Double(args[3]), let rawY = Double(args[4]) else { exit(2) }
        let bounds = CGDisplayBounds(CGMainDisplayID())
        let clampedX = min(max(rawX, bounds.minX + 1), bounds.maxX - 1)
        let clampedY = min(max(rawY, bounds.minY + 1), bounds.maxY - 1)
        let point = CGPoint(x: clampedX, y: clampedY)
        guard let move = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved,
                                 mouseCursorPosition: point, mouseButton: .left) else { exit(2) }
        move.post(tap: .cghidEventTap)
        event.location = point
    }
    event.post(tap: .cghidEventTap)
} else {
    exit(2)
}

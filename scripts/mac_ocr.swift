import Foundation
import Vision
import CoreGraphics
import ImageIO

guard CommandLine.arguments.count == 2,
      let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: CommandLine.arguments[1]) as CFURL, nil),
      let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else { exit(2) }
let request = VNRecognizeTextRequest()
request.recognitionLanguages = ["zh-Hans", "en-US"]
request.recognitionLevel = .accurate
try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
let width = CGFloat(image.width)
let height = CGFloat(image.height)
let rows: [[String: Any]] = (request.results ?? []).compactMap { observation in
    guard let candidate = observation.topCandidates(1).first else { return nil }
    let box = observation.boundingBox
    return ["text": candidate.string, "confidence": candidate.confidence,
            "x": box.minX * width, "y": (1 - box.maxY) * height,
            "w": box.width * width, "h": box.height * height]
}
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: rows))

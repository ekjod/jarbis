// Jarbis: read the text in an image with macOS's own Vision text recognition (offline; 30 Nov 2026).
// Usage: jarbis-ocr IMAGE_PATH  -> the text, one line per recognised line, on stdout.
import Foundation
import Vision
import AppKit

let args = CommandLine.arguments
guard args.count > 1, let img = NSImage(contentsOfFile: args[1]),
      let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    FileHandle.standardError.write("could not open the image\n".data(using: .utf8)!)
    exit(2)
}
let req = VNRecognizeTextRequest()
req.recognitionLevel = .accurate
req.usesLanguageCorrection = true
req.recognitionLanguages = ["en-US", "en-GB"]
do {
    try VNImageRequestHandler(cgImage: cg, options: [:]).perform([req])
} catch {
    FileHandle.standardError.write("text recognition failed: \(error)\n".data(using: .utf8)!)
    exit(3)
}
// top to bottom, then left to right
let lines = (req.results ?? []).compactMap { obs -> (CGRect, String)? in
    guard let t = obs.topCandidates(1).first?.string else { return nil }
    return (obs.boundingBox, t)
}.sorted { a, b in
    abs(a.0.midY - b.0.midY) > 0.01 ? a.0.midY > b.0.midY : a.0.minX < b.0.minX
}
print(lines.map { $0.1 }.joined(separator: "\n"))

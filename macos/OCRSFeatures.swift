import Foundation
import Vision
import ImageIO
import CoreGraphics

struct OCRSTimings {
    let enabled: Bool
    var stages: [String: UInt64] = [:]

    func stamp() -> UInt64 {
        enabled ? DispatchTime.now().uptimeNanoseconds : 0
    }

    mutating func finish(_ name: String, _ started: UInt64) {
        if enabled {
            stages[name] = stamp() - started
        }
    }

    func emit(frame: Int, status: String) {
        guard enabled,
              var payload = try? JSONSerialization.data(withJSONObject: [
                  "ocr_s_timing": ["frame": frame, "status": status, "stage_ns": stages] as [String: Any]
              ]) else { return }
        payload.append(10)
        FileHandle.standardError.write(payload)
    }
}

func old(_ im:CGImage, _ timings: inout OCRSTimings) throws -> [[String:Any]] {
    let req=VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.recognitionLanguages=["en-US","ru-RU"]
    req.usesLanguageCorrection=true
    let performStart = timings.stamp()
    try VNImageRequestHandler(cgImage:im,orientation:.up).perform([req])
    timings.finish("ordinary_perform", performStart)
    let mapStart = timings.stamp()
    defer { timings.finish("ordinary_map", mapStart) }
    return (req.results ?? []).compactMap { ob in
        guard let c=ob.topCandidates(1).first else { return nil }
        let b=ob.boundingBox
        return ["text":c.string,"confidence":c.confidence,"box":[b.minX,b.minY,b.width,b.height]]
    }
}
func doc(_ im:CGImage, _ timings: inout OCRSTimings) async throws -> [[String:Any]] {
    var req=RecognizeDocumentsRequest(.revision1)
    req.textRecognitionOptions.recognitionLanguages = [.init(identifier:"en-US"),.init(identifier:"ru-RU")]
    req.textRecognitionOptions.useLanguageCorrection = true
    let performStart = timings.stamp()
    let results = try await req.perform(on:im)
    timings.finish("document_await", performStart)
    let mapStart = timings.stamp()
    defer { timings.finish("document_map", mapStart) }
    return results.map { ob in
        let d=ob.document
        return ["text":d.text.transcript,
                "lists":d.lists.map{ $0.items.map{ $0.itemString } },
                // The selector only counts tables and cells. Keep the nested wire shape.
                "table":d.tables.map { table in
                    table.rows.map { Array(repeating: [String: Any](), count: $0.count) }
                },
                "barcodes":d.barcodes.compactMap{$0.payloadString}]
    }
}

let visual = VNGenerateImageFeaturePrintRequest()
visual.revision = VNGenerateImageFeaturePrintRequestRevision2
visual.usesCPUOnly = true
let diagnostics = ProcessInfo.processInfo.environment["VCE_OCR_S_TIMINGS"] == "1"
var frame = 0
while let line = readLine() {
    frame += 1
    var timings = OCRSTimings(enabled: diagnostics)
    var status = "ok"
    let output: Data
    do {
        let inputStart = timings.stamp()
        guard let path = try JSONSerialization.jsonObject(with: Data(line.utf8), options: [.fragmentsAllowed]) as? String else {
            throw NSError(domain: "invalid path", code: 1)
        }
        timings.finish("input_parse", inputStart)
        let url = URL(fileURLWithPath: path)
        let decodeStart = timings.stamp()
        guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
              let im = CGImageSourceCreateImageAtIndex(src, 0, nil) else { throw NSError(domain: "decode", code: 1) }
        timings.finish("decode", decodeStart)
        let featureStart = timings.stamp()
        try VNImageRequestHandler(url: url, orientation: .up, options: [:]).perform([visual])
        timings.finish("feature_perform", featureStart)
        let featureMapStart = timings.stamp()
        guard let ob = visual.results?.first, ob.elementType == .float,
              ob.elementCount == 768, ob.data.count == 3072 else { throw NSError(domain: "invalid feature print", code: 1) }
        timings.finish("feature_map", featureMapStart)
        let ascending = url.lastPathComponent.utf8.reduce(0) { $0 + Int($1) } % 2 == 0
        let ordinary: [[String: Any]]
        let document: [[String: Any]]
        if ascending {
            ordinary = try old(im, &timings)
            document = try await doc(im, &timings)
        } else {
            document = try await doc(im, &timings)
            ordinary = try old(im, &timings)
        }
        let jsonStart = timings.stamp()
        output = try JSONSerialization.data(withJSONObject: ["old": ordinary, "document": document, "visual": ob.data.base64EncodedString()])
        timings.finish("json", jsonStart)
    } catch {
        status = "error"
        let jsonStart = timings.stamp()
        output = try! JSONSerialization.data(withJSONObject: ["error": String(describing: error)])
        timings.finish("json", jsonStart)
    }
    let writeStart = timings.stamp()
    print(String(decoding: output, as: UTF8.self))
    fflush(stdout)
    timings.finish("write", writeStart)
    timings.emit(frame: frame, status: status)
}

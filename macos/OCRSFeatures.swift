import Foundation
import Vision
import ImageIO
import CoreGraphics

func old(_ im:CGImage) throws -> [[String:Any]] {
    let req=VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.recognitionLanguages=["en-US","ru-RU"]
    req.usesLanguageCorrection=true
    try VNImageRequestHandler(cgImage:im,orientation:.up).perform([req])
    return (req.results ?? []).compactMap { ob in
        guard let c=ob.topCandidates(1).first else { return nil }
        let b=ob.boundingBox
        return ["text":c.string,"confidence":c.confidence,"box":[b.minX,b.minY,b.width,b.height]]
    }
}
func doc(_ im:CGImage) async throws -> [[String:Any]] {
    var req=RecognizeDocumentsRequest(.revision1)
    req.textRecognitionOptions.recognitionLanguages = [.init(identifier:"en-US"),.init(identifier:"ru-RU")]
    req.textRecognitionOptions.useLanguageCorrection = true
    return try await req.perform(on:im).map { ob in
        let d=ob.document
        return ["text":d.text.transcript,
                "lists":d.lists.map{ $0.items.map{ $0.itemString } },
                "table":d.tables.map { t in t.rows.map { row in row.map { c in [
                    "text":c.content.text.transcript,
                    "row":[c.rowRange.lowerBound,c.rowRange.upperBound],
                    "col":[c.columnRange.lowerBound,c.columnRange.upperBound]
                ] as [String:Any] } } },
                "barcodes":d.barcodes.compactMap{$0.payloadString}]
    }
}

let visual = VNGenerateImageFeaturePrintRequest()
visual.revision = VNGenerateImageFeaturePrintRequestRevision2
visual.usesCPUOnly = true
while let line = readLine() {
    do {
        guard let path = try JSONSerialization.jsonObject(with: Data(line.utf8), options: [.fragmentsAllowed]) as? String else {
            throw NSError(domain: "invalid path", code: 1)
        }
        let url = URL(fileURLWithPath: path)
        guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
              let im = CGImageSourceCreateImageAtIndex(src, 0, nil) else { throw NSError(domain: "decode", code: 1) }
        try VNImageRequestHandler(url: url, orientation: .up, options: [:]).perform([visual])
        guard let ob = visual.results?.first, ob.elementType == .float,
              ob.elementCount == 768, ob.data.count == 3072 else { throw NSError(domain: "invalid feature print", code: 1) }
        let ascending = url.lastPathComponent.utf8.reduce(0) { $0 + Int($1) } % 2 == 0
        let ordinary: [[String: Any]]
        let document: [[String: Any]]
        if ascending {
            ordinary = try old(im)
            document = try await doc(im)
        } else {
            document = try await doc(im)
            ordinary = try old(im)
        }
        let json = try JSONSerialization.data(withJSONObject: ["old": ordinary, "document": document, "visual": ob.data.base64EncodedString()])
        print(String(decoding: json, as: UTF8.self))
    } catch {
        let json = try! JSONSerialization.data(withJSONObject: ["error": String(describing: error)])
        print(String(decoding: json, as: UTF8.self))
    }
    fflush(stdout)
}

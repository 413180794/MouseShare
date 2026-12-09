// Record only the area around the stationary pointer. The signed helper runs separately from the input-sharing app.
import AppKit
import AVFoundation
import ScreenCaptureKit

struct CaptureFailure: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}

final class Frames: NSObject, SCStreamOutput {
    let writer: AVAssetWriter
    let input: AVAssetWriterInput
    let pixels: AVAssetWriterInputPixelBufferAdaptor
    let clockOffset = Date().timeIntervalSince1970 - CMClockGetTime(CMClockGetHostTimeClock()).seconds
    var start: CMTime?
    var rows = ["frame,video_ms,unix_ms"]
    var dropped = 0

    init(folder: URL, width: Int, height: Int) throws {
        writer = try AVAssetWriter(outputURL: folder.appendingPathComponent("pointer.mov"), fileType: .mov)
        input = AVAssetWriterInput(mediaType: .video, outputSettings: [
            AVVideoCodecKey: AVVideoCodecType.h264, AVVideoWidthKey: width, AVVideoHeightKey: height,
            AVVideoCompressionPropertiesKey: [AVVideoAverageBitRateKey: 4_000_000,
                                               AVVideoAllowFrameReorderingKey: false]])
        input.expectsMediaDataInRealTime = true
        pixels = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: input, sourcePixelBufferAttributes: nil)
        writer.add(input)
        guard writer.startWriting() else { throw writer.error ?? CaptureFailure("录像文件无法写入") }
        writer.startSession(atSourceTime: .zero)
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        guard let image = sample.imageBuffer,
              let meta = (CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
                          as? [[SCStreamFrameInfo: Any]])?.first,
              meta[.status] as? Int == SCFrameStatus.complete.rawValue else { return }
        let hostPTS = sample.presentationTimeStamp
        if start == nil { start = hostPTS }
        let pts = CMTimeSubtract(hostPTS, start!)
        if input.isReadyForMoreMediaData && pixels.append(image, withPresentationTime: pts) {
            rows.append(String(format: "%d,%.3f,%.3f", rows.count - 1, pts.seconds * 1000,
                               (hostPTS.seconds + clockOffset) * 1000))
        } else { dropped += 1 }
    }
}

@main struct Capture {
    static func main() async {
        do { try await record() }
        catch {
            FileHandle.standardError.write(Data(("\(error.localizedDescription)\n").utf8))
            if CommandLine.arguments.count == 1 {
                await MainActor.run {
                    let alert = NSAlert()
                    alert.messageText = "MouseShare 指针采集"
                    alert.informativeText = error.localizedDescription
                    alert.runModal()
                }
            }
            exit(1)
        }
    }

    static func record() async throws {
        umask(0o077)
        let base = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/MouseShare/PointerSamples")
        let folder = CommandLine.arguments.count >= 2
            ? URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
            : base.appendingPathComponent(UUID().uuidString, isDirectory: true)
        guard CGPreflightScreenCaptureAccess() || CGRequestScreenCaptureAccess() else {
            throw CaptureFailure("请在系统设置的「屏幕与系统录音」中允许启动采集的应用，重新打开后再采集。")
        }

        if CommandLine.arguments.contains("--preflight") {
            print("屏幕录制权限已就绪")
            return
        }
        let app = Process()
        app.executableURL = URL(fileURLWithPath: "/Applications/MouseShare.app/Contents/MacOS/MouseShare")
        app.arguments = ["--minimized", "--pointer-trace"]
        try app.run()
        // Arm before the operator focuses the test input. Give them time to park
        // the Windows pointer; a later local keyboard press leaves it in place.
        let health = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/MouseShare/input-health.json")
        let deadline = Date().addingTimeInterval(180)
        var settled: Date?
        var lastPoint: CGPoint?
        while true {
            let data = try? Data(contentsOf: health)
            let state = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            let front = NSWorkspace.shared.frontmostApplication?.localizedName ?? ""
            let point = CGEvent(source: nil)?.location
            let fresh = Date().timeIntervalSince1970 - (state?["sampled_at"] as? Double ?? 0) < 5
            if fresh && state?["state"] as? String == "receiving" && front == "Persona" && point == lastPoint {
                if settled == nil { settled = Date() }
                if Date().timeIntervalSince(settled!) >= 2 { break }
            } else { settled = nil }
            guard Date() < deadline else {
                throw CaptureFailure("三分钟内未检测到 Windows 正在控制 Mac、Persona 在前台且指针已停稳。")
            }
            lastPoint = point
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        let sharing = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        let point = CGEvent(source: nil)!.location
        guard let display = sharing.displays.first(where: { CGDisplayBounds($0.displayID).contains(point) })
        else { throw CaptureFailure("无法确定指针所在的屏幕") }
        let bounds = CGDisplayBounds(display.displayID)
        let rect = CGRect(x: max(0, min(bounds.width - 128, point.x - bounds.minX - 64)),
                          y: max(0, min(bounds.height - 128, point.y - bounds.minY - 64)), width: 128, height: 128)
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let config = SCStreamConfiguration()
        config.sourceRect = rect
        let scale = CGFloat(CGDisplayCopyDisplayMode(display.displayID)?.pixelWidth ?? display.width) / bounds.width
        config.width = max(2, Int(64 * scale) * 2)
        config.height = config.width
        config.showsCursor = true
        config.capturesAudio = false
        config.pixelFormat = kCVPixelFormatType_32BGRA
        config.minimumFrameInterval = CMTime(value: 1, timescale: 60)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true,
                                                    attributes: [.posixPermissions: 0o700])
        let frames = try Frames(folder: folder, width: config.width, height: config.height)
        let stream = SCStream(filter: filter, configuration: config, delegate: nil)
        let queue = DispatchQueue(label: "pointer.frames")
        try stream.addStreamOutput(frames, type: .screen, sampleHandlerQueue: queue)
        let started = Date().timeIntervalSince1970 * 1000
        try await stream.startCapture()
        print("开始采集，请用 Mac 键盘打字 20 秒。")
        fflush(stdout)
        NSSound.beep()
        try await Task.sleep(nanoseconds: 20_000_000_000)
        let ended = Date().timeIntervalSince1970 * 1000
        try await stream.stopCapture()
        queue.sync { frames.input.markAsFinished() }
        await frames.writer.finishWriting()
        try (frames.rows.joined(separator: "\n") + "\n").write(
            to: folder.appendingPathComponent("frames.csv"), atomically: true, encoding: .utf8)
        guard frames.writer.status == .completed, frames.rows.count > 1 else {
            throw frames.writer.error ?? CaptureFailure("没有收到可用的桌面帧")
        }
        let manifest: [String: Any] = [
            "start_ms": started, "end_ms": ended, "request_hz": 60,
            "encoded_frames": frames.rows.count - 1, "encoder_drops": frames.dropped,
            "screen_origin": [bounds.minX, bounds.minY], "crop": [rect.minX, rect.minY, rect.width, rect.height],
            "width_pixels": config.width, "height_pixels": config.height, "shows_cursor": true]
        try JSONSerialization.data(withJSONObject: manifest, options: [.prettyPrinted])
            .write(to: folder.appendingPathComponent("capture.json"), options: .atomic)
        if let helper = Bundle.main.url(forResource: "collect-pointer-sample", withExtension: "py") {
            let collect = Process()
            collect.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            collect.arguments = [helper.path, folder.path]
            try collect.run()
            collect.waitUntilExit()
            guard collect.terminationStatus == 0 else { throw CaptureFailure("录像已保存，日志归档失败。") }
        }
        if CommandLine.arguments.count == 1 {
            NSWorkspace.shared.activateFileViewerSelecting([folder])
        }
        print("已保存 \(frames.rows.count - 1) 帧，编码时跳过 \(frames.dropped) 帧。取景区域 \(rect)。")
    }
}

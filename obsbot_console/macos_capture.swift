import AVFoundation
import CoreImage
import Foundation

// Usage: macos_capture --unique-id <id> --width <w> --height <h> --fps <fps> --jpeg-quality <0.1..1.0>
var uniqueID = ""
var targetW: Int32 = 1280
var targetH: Int32 = 720
var targetFPS: Double = 60.0
var jpegQuality: CGFloat = 0.82
var emitFrameTimes = false

var idx = 1
let args = CommandLine.arguments
while idx < args.count {
    switch args[idx] {
    case "--frame-times":
        emitFrameTimes = true
        idx += 1
    case "--unique-id":
        if idx + 1 < args.count { uniqueID = args[idx + 1]; idx += 2 } else { idx += 1 }
    case "--width":
        if idx + 1 < args.count { targetW = Int32(args[idx + 1]) ?? targetW; idx += 2 } else { idx += 1 }
    case "--height":
        if idx + 1 < args.count { targetH = Int32(args[idx + 1]) ?? targetH; idx += 2 } else { idx += 1 }
    case "--fps":
        if idx + 1 < args.count { targetFPS = Double(args[idx + 1]) ?? targetFPS; idx += 2 } else { idx += 1 }
    case "--jpeg-quality":
        if idx + 1 < args.count { jpegQuality = CGFloat(Double(args[idx + 1]) ?? 0.82); idx += 2 } else { idx += 1 }
    default:
        idx += 1
    }
}

guard !uniqueID.isEmpty else {
    fputs("error: --unique-id is required\n", stderr)
    exit(2)
}

// Verify macOS Camera TCC permission before opening AVCaptureSession; otherwise AVFoundation
// silently delivers 0 frames with no error when launched from an unapproved terminal app.
let authStatus = AVCaptureDevice.authorizationStatus(for: .video)
if authStatus == .notDetermined {
    let sem = DispatchSemaphore(value: 0)
    var granted = false
    AVCaptureDevice.requestAccess(for: .video) { ok in
        granted = ok
        sem.signal()
    }
    _ = sem.wait(timeout: .now() + 15.0)
    if !granted {
        fputs("error: macOS Camera permission denied. Enable Camera access for your terminal app in System Settings -> Privacy & Security -> Camera\n", stderr)
        exit(3)
    }
} else if authStatus == .denied || authStatus == .restricted {
    fputs("error: macOS Camera permission denied. Enable Camera access for your terminal app in System Settings -> Privacy & Security -> Camera\n", stderr)
    exit(3)
}

guard let device = AVCaptureDevice(uniqueID: uniqueID) else {
    fputs("error: AVCaptureDevice not found for uniqueID=\(uniqueID)\n", stderr)
    exit(1)
}

// Ignore SIGPIPE so clean exit happens on broken pipe
signal(SIGPIPE, SIG_IGN)
signal(SIGTERM, SIG_IGN)
signal(SIGINT, SIG_IGN)

final class FrameDelegate: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    let ciContext = CIContext(options: [.useSoftwareRenderer: false])
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    let options: [CIImageRepresentationOption: Any]
    let outFD = STDOUT_FILENO
    let emitTimes: Bool

    init(quality: CGFloat, emitTimes: Bool) {
        self.emitTimes = emitTimes
        self.options = [kCGImageDestinationLossyCompressionQuality as CIImageRepresentationOption: quality]
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        autoreleasepool {
            let ciImage = CIImage(cvPixelBuffer: pixelBuffer)
            guard let jpeg = ciContext.jpegRepresentation(of: ciImage, colorSpace: colorSpace, options: options) else { return }
            // Sideband prefix for the local worker only. Leave JPEG bytes intact.
            if emitTimes {
                let pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer).seconds
                let header = "PTS \(pts)\n"
                let n = header.withCString { write(outFD, $0, header.utf8.count) }
                if n != header.utf8.count { exit(0) }
            }
            let ok = jpeg.withUnsafeBytes { rawBuf -> Bool in
                guard let base = rawBuf.baseAddress else { return false }
                var written = 0
                let total = rawBuf.count
                while written < total {
                    let n = write(outFD, base.advanced(by: written), total - written)
                    if n <= 0 { return false }
                    written += n
                }
                return true
            }
            if !ok {
                exit(0)
            }
        }
    }
}

let session = AVCaptureSession()
session.beginConfiguration()

var bestFormat: AVCaptureDevice.Format? = nil
var chosenRange: AVFrameRateRange? = nil

do {
    let input = try AVCaptureDeviceInput(device: device)
    guard session.canAddInput(input) else {
        fputs("error: cannot add AVCaptureDeviceInput for \(uniqueID)\n", stderr)
        exit(1)
    }
    session.addInput(input)

    // Pick best matching format for targetW x targetH @ targetFPS
    var bestScore = Double.greatestFiniteMagnitude
    for fmt in device.formats {
        let dims = CMVideoFormatDescriptionGetDimensions(fmt.formatDescription)
        let dimDiff = abs(Double(dims.width - targetW)) + abs(Double(dims.height - targetH)) * 1.5
        var fpsDiff = 1000.0
        for r in fmt.videoSupportedFrameRateRanges {
            if targetFPS >= r.minFrameRate - 0.5 && targetFPS <= r.maxFrameRate + 0.5 {
                fpsDiff = 0.0
                break
            }
            fpsDiff = min(fpsDiff, abs(r.maxFrameRate - targetFPS))
        }
        let score = dimDiff * 10.0 + fpsDiff
        if score < bestScore {
            bestScore = score
            bestFormat = fmt
        }
    }

    if let fmt = bestFormat {
        var bestFpsDiff = Double.greatestFiniteMagnitude
        for r in fmt.videoSupportedFrameRateRanges {
            let diff = abs(r.maxFrameRate - targetFPS)
            if diff < bestFpsDiff {
                bestFpsDiff = diff
                chosenRange = r
            }
        }
    }
} catch {
    fputs("error: failed to add input for \(uniqueID): \(error)\n", stderr)
    exit(1)
}

let output = AVCaptureVideoDataOutput()
output.alwaysDiscardsLateVideoFrames = true
output.videoSettings = [
    kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32BGRA)
]
let delegate = FrameDelegate(quality: jpegQuality, emitTimes: emitFrameTimes)
let queue = DispatchQueue(label: "obsbot.capture.\(uniqueID)", qos: .userInteractive)
output.setSampleBufferDelegate(delegate, queue: queue)

guard session.canAddOutput(output) else {
    fputs("error: cannot add AVCaptureVideoDataOutput\n", stderr)
    exit(1)
}
session.addOutput(output)
session.commitConfiguration()
session.startRunning()

// On macOS, AVCaptureSession.startRunning() can reset activeFormat to sessionPreset (.high = 30fps);
// lock format & frame duration AFTER startRunning() so 60/100/120fps and exact resolutions stick.
do {
    try device.lockForConfiguration()
    if let fmt = bestFormat {
        device.activeFormat = fmt
        if let r = chosenRange {
            device.activeVideoMinFrameDuration = r.minFrameDuration
            device.activeVideoMaxFrameDuration = r.minFrameDuration
        }
    }
    device.unlockForConfiguration()
} catch {
    fputs("error: failed to configure format/fps for \(uniqueID): \(error)\n", stderr)
    exit(1)
}

// Exit immediately on USB unplug or capture runtime error instead of stalling until watchdog timeout
let disconnectObserver = NotificationCenter.default.addObserver(
    forName: AVCaptureDevice.wasDisconnectedNotification,
    object: device,
    queue: nil
) { _ in
    fputs("error: camera disconnected (\(uniqueID))\n", stderr)
    session.stopRunning()
    exit(4)
}
let runtimeErrObserver = NotificationCenter.default.addObserver(
    forName: AVCaptureSession.runtimeErrorNotification,
    object: session,
    queue: nil
) { note in
    let desc = (note.userInfo?[AVCaptureSessionErrorKey] as? NSError)?.localizedDescription ?? "runtime error"
    fputs("error: capture session runtime error (\(uniqueID)): \(desc)\n", stderr)
    session.stopRunning()
    exit(5)
}
_ = (disconnectObserver, runtimeErrObserver)

let sigQueue = DispatchQueue(label: "obsbot.capture.signals")
let termSrc = DispatchSource.makeSignalSource(signal: SIGTERM, queue: sigQueue)
let intSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: sigQueue)
let handleExit: () -> Void = {
    session.stopRunning()
    exit(0)
}
termSrc.setEventHandler(handler: handleExit)
intSrc.setEventHandler(handler: handleExit)
termSrc.resume()
intSrc.resume()

dispatchMain()

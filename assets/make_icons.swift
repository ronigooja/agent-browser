// Generates every Agent Browser icon from one drawing. Run from the repository root:
//   swift assets/make_icons.swift
// Outputs: chrome-background/extension/icon-{16,32,48,128}.png, the same files in safari-background/Web, and
//          safari-background/Host/Assets.xcassets/AppIcon.appiconset/*.png
import AppKit

func render(size: Int, inset: CGFloat) -> Data {
    let s = CGFloat(size)
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: size, pixelsHigh: size, bitsPerSample: 8,
                               samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
                               bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    let ctx = NSGraphicsContext.current!.cgContext
    ctx.translateBy(x: 0, y: s)
    ctx.scaleBy(x: 1, y: -1)  // y-down drawing space

    let body = CGRect(x: s * inset, y: s * inset, width: s * (1 - 2 * inset), height: s * (1 - 2 * inset))
    let b = body.width
    func pt(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: body.minX + x * b, y: body.minY + y * b) }
    let small = size <= 32

    // Background: indigo gradient squircle.
    let bg = NSBezierPath(roundedRect: body, xRadius: b * 0.2237, yRadius: b * 0.2237)
    ctx.saveGState()
    bg.addClip()
    let space = CGColorSpaceCreateDeviceRGB()
    let gradient = CGGradient(colorsSpace: space, colors: [
        CGColor(red: 0x3B / 255, green: 0x4F / 255, blue: 0xD8 / 255, alpha: 1),
        CGColor(red: 0x1E / 255, green: 0x2A / 255, blue: 0x5A / 255, alpha: 1)] as CFArray, locations: [0, 1])!
    ctx.drawLinearGradient(gradient, start: CGPoint(x: body.minX, y: body.minY),
                           end: CGPoint(x: body.maxX, y: body.maxY), options: [])
    ctx.restoreGState()

    // Browser window outline.
    let white = NSColor.white
    let stroke = b * (small ? 0.075 : 0.036)
    let win = CGRect(origin: pt(0.18, 0.21), size: CGSize(width: b * 0.64, height: b * 0.54))
    let frame = NSBezierPath(roundedRect: win, xRadius: b * 0.07, yRadius: b * 0.07)
    frame.lineWidth = stroke
    white.setStroke()
    frame.stroke()
    let bar = NSBezierPath()
    bar.move(to: CGPoint(x: win.minX, y: win.minY + b * 0.13))
    bar.line(to: CGPoint(x: win.maxX, y: win.minY + b * 0.13))
    bar.lineWidth = stroke
    bar.stroke()
    if !small {
        for i in 0..<3 {
            let c = CGPoint(x: win.minX + b * (0.065 + 0.052 * CGFloat(i)), y: win.minY + b * 0.065)
            let r = b * 0.0175
            white.setFill()
            NSBezierPath(ovalIn: CGRect(x: c.x - r, y: c.y - r, width: r * 2, height: r * 2)).fill()
        }
    }

    // Agent cursor.
    let k = b * (small ? 0.42 : 0.34)
    let tip = pt(small ? 0.44 : 0.50, small ? 0.38 : 0.41)
    let unit: [(CGFloat, CGFloat)] = [(0, 0), (0, 0.85), (0.2, 0.68), (0.33, 0.98), (0.46, 0.92), (0.33, 0.63), (0.6, 0.63)]
    let cursor = NSBezierPath()
    for (i, p) in unit.enumerated() {
        let q = CGPoint(x: tip.x + p.0 * k, y: tip.y + p.1 * k)
        i == 0 ? cursor.move(to: q) : cursor.line(to: q)
    }
    cursor.close()
    cursor.lineJoinStyle = .round
    cursor.lineWidth = b * (small ? 0.05 : 0.04)
    NSColor(red: 0x1E / 255, green: 0x2A / 255, blue: 0x5A / 255, alpha: 1).setStroke()
    cursor.stroke()
    NSColor(red: 0x2D / 255, green: 0xE2 / 255, blue: 0xC5 / 255, alpha: 1).setFill()
    cursor.fill()

    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])!
}

func write(_ data: Data, _ path: String) throws {
    try FileManager.default.createDirectory(atPath: (path as NSString).deletingLastPathComponent,
                                            withIntermediateDirectories: true)
    try data.write(to: URL(fileURLWithPath: path))
}

for size in [16, 32, 48, 128] {
    let data = render(size: size, inset: 0.02)
    try write(data, "chrome-background/extension/icon-\(size).png")
    try write(data, "safari-background/Web/icon-\(size).png")
}

// macOS app icon: 824/1024 body with the standard transparent margin.
let set = "safari-background/Host/Assets.xcassets/AppIcon.appiconset"
var images: [String] = []
for base in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let name = "icon_\(base)x\(base)\(scale == 2 ? "@2x" : "").png"
        try write(render(size: base * scale, inset: 0.0977), "\(set)/\(name)")
        images.append("""
            {"filename": "\(name)", "idiom": "mac", "scale": "\(scale)x", "size": "\(base)x\(base)"}
        """)
    }
}
try write(Data("{\"images\": [\n\(images.joined(separator: ",\n"))\n], \"info\": {\"author\": \"xcode\", \"version\": 1}}\n".utf8),
          "\(set)/Contents.json")
try write(Data("{\"info\": {\"author\": \"xcode\", \"version\": 1}}\n".utf8),
          "safari-background/Host/Assets.xcassets/Contents.json")

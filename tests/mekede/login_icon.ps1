# Rebuild the small screen-and-equalizer mark used by the Product Studio dashboard.
param([Parameter(Mandatory)][string]$Path)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
function New-RoundedScreen([single]$X, [single]$Y, [single]$Width, [single]$Height, [single]$Radius) {
    $shape = [System.Drawing.Drawing2D.GraphicsPath]::new()
    $diameter = 2 * $Radius
    $shape.AddArc($X, $Y, $diameter, $diameter, 180, 90)
    $shape.AddArc(($X + $Width - $diameter), $Y, $diameter, $diameter, 270, 90)
    $shape.AddArc(($X + $Width - $diameter), ($Y + $Height - $diameter), $diameter, $diameter, 0, 90)
    $shape.AddArc($X, ($Y + $Height - $diameter), $diameter, $diameter, 90, 90)
    $shape.CloseFigure()
    return $shape
}
$sizes = 16, 24, 32, 48, 64, 128, 256
$file = [System.IO.BinaryWriter]::new([System.IO.File]::Open($Path, [System.IO.FileMode]::CreateNew))
try {
    $file.Write([uint16]0)
    $file.Write([uint16]1)
    $file.Write([uint16]$sizes.Length)
    $offset = 6 + 16 * $sizes.Length
    $images = [System.Collections.Generic.List[byte[]]]::new()
    foreach ($size in $sizes) {
        $bitmap = [System.Drawing.Bitmap]::new($size, $size)
        $canvas = [System.Drawing.Graphics]::FromImage($bitmap)
        $canvas.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
        $canvas.ScaleTransform(($size / 48.0), ($size / 48.0))
        $background = [System.Drawing.SolidBrush]::new([System.Drawing.ColorTranslator]::FromHtml('#193d35'))
        $line = [System.Drawing.Pen]::new([System.Drawing.ColorTranslator]::FromHtml('#c6f391'), 2.4)
        $line.StartCap = $line.EndCap = [System.Drawing.Drawing2D.LineCap]::Round
        $tile = New-RoundedScreen 0 0 48 48 11
        $screen = New-RoundedScreen 7 11 34 23 4
        $canvas.FillPath($background, $tile)
        $canvas.DrawPath($line, $screen)
        $canvas.DrawLine($line, 19, 38, 29, 38)
        $x = 14
        foreach ($sizeY in (3, 5, 2, 7, 3)) {
            $canvas.DrawLine($line, $x, (22 - $sizeY), $x, (22 + $sizeY))
            $x += 5
        }
        $memory = [System.IO.MemoryStream]::new()
        $bitmap.Save($memory, [System.Drawing.Imaging.ImageFormat]::Png)
        $bytes = $memory.ToArray()
        $images.Add($bytes)
        $file.Write([byte]($size % 256))
        $file.Write([byte]($size % 256))
        $file.Write([uint16]0)
        $file.Write([uint16]1)
        $file.Write([uint16]32)
        $file.Write([uint32]$bytes.Length)
        $file.Write([uint32]$offset)
        $offset += $bytes.Length
        foreach ($object in @($tile, $screen, $line, $background, $memory, $canvas, $bitmap)) {
            $object.Dispose()
        }
    }
    foreach ($data in $images) { $file.Write([byte[]]$data) }
} finally {
    $file.Dispose()
}

<#
    NICO read-only UI Automation probe.

    One-shot: reads a window's accessibility tree and prints a single JSON
    object. It cannot click, type, move the pointer, watch keys or change a
    window — that is deliberate. Later phases add a separate controller.

        powershell -NoProfile -File uia_probe.ps1 -Action fg
        powershell -NoProfile -File uia_probe.ps1 -Action list -Handle 12345
        powershell -NoProfile -File uia_probe.ps1 -Action at -X 640 -Y 480

    All coordinates are physical screen pixels: the process declares itself
    per-monitor DPI aware before anything is measured.
#>
param(
    [ValidateSet('list', 'fg', 'at')]
    [string]$Action = 'list',
    [int64]$Handle = 0,
    [int]$X = -1,
    [int]$Y = -1,
    [int]$IgnorePid = 0,
    [int]$Max = 150,
    [int]$MaxDepth = 18,
    [int]$BudgetMs = 1200
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

if ($Max -lt 1) { $Max = 1 }
if ($Max -gt 400) { $Max = 400 }
if ($MaxDepth -lt 1) { $MaxDepth = 1 }
if ($MaxDepth -gt 32) { $MaxDepth = 32 }

Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class NicoUia {
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(POINT p);
  [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr h, uint flags);
  [DllImport("user32.dll")] public static extern IntPtr GetWindow(IntPtr h, uint cmd);
  [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr ctx);
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X; public int Y; }
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L; public int T; public int R; public int B; }
  public static string Title(IntPtr h) { var sb = new StringBuilder(1024); GetWindowTextW(h, sb, 1024); return sb.ToString(); }
  public static uint Pid(IntPtr h) { uint p; GetWindowThreadProcessId(h, out p); return p; }
  public static int[] Rect(IntPtr h) { RECT r; if (!GetWindowRect(h, out r)) return null; return new int[] { r.L, r.T, r.R, r.B }; }
  public static IntPtr TopWindowAt(int x, int y, uint ignorePid) {
    POINT p; p.X = x; p.Y = y;
    IntPtr h = WindowFromPoint(p);
    if (h == IntPtr.Zero) return h;
    h = GetAncestor(h, 2);
    int guard = 0;
    while (h != IntPtr.Zero && guard++ < 512) {
      if (IsWindowVisible(h) && Pid(h) != ignorePid) {
        RECT r;
        if (GetWindowRect(h, out r) && x >= r.L && x < r.R && y >= r.T && y < r.B) return h;
      }
      h = GetWindow(h, 2);
    }
    return IntPtr.Zero;
  }
}
"@

try { [void][NicoUia]::SetProcessDpiAwarenessContext([IntPtr](-4)) } catch {
    try { [void][NicoUia]::SetProcessDPIAware() } catch { }
}

Add-Type -AssemblyName WindowsBase
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$AE = [System.Windows.Automation.AutomationElement]
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker

# Controls a person can act on. Containers are descended, never reported.
$Interactive = @{
    'Button' = 1; 'MenuItem' = 1; 'TabItem' = 1; 'Hyperlink' = 1; 'Edit' = 1;
    'ComboBox' = 1; 'CheckBox' = 1; 'RadioButton' = 1; 'ListItem' = 1;
    'TreeItem' = 1; 'Slider' = 1; 'SplitButton' = 1; 'Spinner' = 1;
    'DataItem' = 1; 'Document' = 0; 'MenuBar' = 0; 'Menu' = 0; 'Pane' = 0
}

function Out-Json($obj) {
    $json = ConvertTo-Json -InputObject $obj -Compress -Depth 8
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
}

function Get-TypeName($el) {
    try {
        $n = $el.Current.ControlType.ProgrammaticName
        if ($n -like 'ControlType.*') { return $n.Substring(12) }
        return $n
    } catch { return '' }
}

function Get-Rect($el) {
    try {
        $r = $el.Current.BoundingRectangle
        if ($r.IsEmpty -or $r.Width -le 0 -or $r.Height -le 0) { return $null }
        if ([double]::IsInfinity($r.X) -or [double]::IsInfinity($r.Y)) { return $null }
        return @{
            x = [int][math]::Round($r.X); y = [int][math]::Round($r.Y)
            w = [int][math]::Round($r.Width); h = [int][math]::Round($r.Height)
        }
    } catch { return $null }
}

function Get-WindowInfo($h) {
    if ($h -eq 0 -or $h -eq [IntPtr]::Zero) { return $null }
    $procId = [int][NicoUia]::Pid([IntPtr]$h)
    $proc = ''; $exe = ''
    try {
        $p = Get-Process -Id $procId -ErrorAction Stop
        $proc = $p.ProcessName
        try { $exe = $p.Path } catch { }
    } catch { }
    $r = [NicoUia]::Rect([IntPtr]$h)
    $rect = $null
    if ($r) { $rect = @{ x = $r[0]; y = $r[1]; w = ($r[2] - $r[0]); h = ($r[3] - $r[1]) } }
    return @{
        hwnd = [int64]$h; title = [NicoUia]::Title([IntPtr]$h)
        process = $proc; exe = $exe; pid = $procId; rect = $rect
    }
}

# The window the user is working in, skipping our own windows if asked.
function Get-Foreground($ignore) {
    $h = [NicoUia]::GetForegroundWindow()
    if ($ignore -and $h -ne [IntPtr]::Zero -and [NicoUia]::Pid($h) -eq [uint32]$ignore) {
        $n = [NicoUia]::GetWindow($h, 2)
        $guard = 0
        while ($n -ne [IntPtr]::Zero -and $guard++ -lt 512) {
            if ([NicoUia]::IsWindowVisible($n) -and [NicoUia]::Pid($n) -ne [uint32]$ignore) {
                $t = [NicoUia]::Title($n)
                $rr = [NicoUia]::Rect($n)
                if ($t -and $rr -and ($rr[2] - $rr[0]) -gt 120 -and ($rr[3] - $rr[1]) -gt 80) {
                    $h = $n
                    break
                }
            }
            $n = [NicoUia]::GetWindow($n, 2)
        }
        if ($n -eq [IntPtr]::Zero -or $guard -ge 512) { return $null }
    }
    if ($h -eq [IntPtr]::Zero) { return $null }
    return Get-WindowInfo ([int64]$h)
}

# Depth-first walk of the control view, bounded by count, depth and time.
function Walk-Controls($hwnd, $limit, $budget, $depthLimit) {
    $root = $AE::FromHandle([IntPtr][int64]$hwnd)
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $out = New-Object System.Collections.ArrayList
    $stack = New-Object System.Collections.Stack
    $truncated = $false
    $visited = 0
    $first = $null
    try { $first = $walker.GetFirstChild($root) } catch { $first = $null }
    if ($first) { $stack.Push(@($first, 1)) }
    while ($stack.Count -gt 0) {
        if ($out.Count -ge $limit -or $sw.ElapsedMilliseconds -gt $budget) {
            $truncated = $true
            break
        }
        $item = $stack.Pop()
        $el = $item[0]
        $depth = [int]$item[1]
        $visited++
        $sib = $null
        try { $sib = $walker.GetNextSibling($el) } catch { $sib = $null }
        if ($sib) { $stack.Push(@($sib, $depth)) }
        $off = $false
        try { $off = [bool]$el.Current.IsOffscreen } catch { }
        $type = Get-TypeName $el
        if (-not $off -and $Interactive.ContainsKey($type) -and $Interactive[$type] -eq 1) {
            $rect = Get-Rect $el
            if ($rect) {
                $name = ''; $auto = ''
                try { $name = [string]$el.Current.Name } catch { }
                try { $auto = [string]$el.Current.AutomationId } catch { }
                $enabled = $true
                try { $enabled = [bool]$el.Current.IsEnabled } catch { }
                [void]$out.Add(@{
                    id = ($out.Count + 1); name = $name; type = $type
                    automationId = $auto; rect = $rect; enabled = $enabled
                })
            }
        }
        if ($depth -lt $depthLimit -and -not $off) {
            $child = $null
            try { $child = $walker.GetFirstChild($el) } catch { $child = $null }
            if ($child) { $stack.Push(@($child, $depth + 1)) }
        }
    }
    return @{
        elements = @($out.ToArray()); truncated = $truncated
        visited = $visited; ms = [int]$sw.ElapsedMilliseconds
    }
}

function Find-At($x, $y, $ignore) {
    $h = [NicoUia]::TopWindowAt($x, $y, [uint32]$ignore)
    if ($h -eq [IntPtr]::Zero) { return $null }
    $walk = Walk-Controls ([int64]$h) 400 900 24
    $best = $null
    $bestArea = [double]::MaxValue
    foreach ($e in $walk.elements) {
        $rc = $e.rect
        if ($rc -and $x -ge $rc.x -and $x -lt ($rc.x + $rc.w) -and $y -ge $rc.y -and $y -lt ($rc.y + $rc.h)) {
            $area = [double]$rc.w * [double]$rc.h
            if ($area -lt $bestArea) { $best = $e; $bestArea = $area }
        }
    }
    if (-not $best) {
        try {
            $pt = New-Object System.Windows.Point ([double]$x), ([double]$y)
            $el = $AE::FromPoint($pt)
            if ($el) {
                $rc = Get-Rect $el
                if ($rc) {
                    $name = ''; $auto = ''
                    try { $name = [string]$el.Current.Name } catch { }
                    try { $auto = [string]$el.Current.AutomationId } catch { }
                    $best = @{
                        id = 0; name = $name; type = (Get-TypeName $el)
                        automationId = $auto; rect = $rc; enabled = $true; fallback = $true
                    }
                }
            }
        } catch { }
    }
    return @{
        window = (Get-WindowInfo ([int64]$h)); element = $best
        searched = $walk.elements.Count; truncated = $walk.truncated; ms = $walk.ms
    }
}

$payload = $null
try {
    switch ($Action) {
        'fg' {
            $payload = @{ ok = $true; action = 'fg'; window = (Get-Foreground $IgnorePid) }
        }
        'list' {
            $h = [int64]$Handle
            $fgSkipped = $false
            if ($h -eq 0) {
                $fg = Get-Foreground $IgnorePid
                if ($fg) { $h = [int64]$fg.hwnd } else { $fgSkipped = $true }
            }
            if ($h -eq 0) {
                $payload = @{
                    ok = $false; action = 'list'
                    error = 'No foreground window to read.'
                    behindSelf = $fgSkipped
                }
            } else {
                $walk = Walk-Controls $h $Max $BudgetMs $MaxDepth
                $payload = @{
                    ok = $true; action = 'list'; window = (Get-WindowInfo $h)
                    elements = @($walk.elements); truncated = [bool]$walk.truncated
                    visited = [int]$walk.visited; ms = [int]$walk.ms
                }
            }
        }
        'at' {
            if ($X -lt 0 -or $Y -lt 0) {
                $payload = @{ ok = $false; action = 'at'; error = 'at needs -X and -Y.' }
            } else {
                $hit = Find-At $X $Y $IgnorePid
                if (-not $hit) {
                    $payload = @{
                        ok = $false; action = 'at'
                        error = 'No window under that point.'
                        x = $X; y = $Y
                    }
                } else {
                    $payload = @{
                        ok = $true; action = 'at'; x = $X; y = $Y
                        window = $hit.window; element = $hit.element
                        searched = [int]$hit.searched; truncated = [bool]$hit.truncated
                        ms = [int]$hit.ms
                    }
                }
            }
        }
    }
} catch {
    $payload = @{ ok = $false; action = $Action; error = [string]$_.Exception.Message }
}

if (-not $payload) {
    $payload = @{ ok = $false; action = $Action; error = 'The probe produced no result.' }
}

Out-Json $payload
if (-not $payload.ok) { exit 2 }

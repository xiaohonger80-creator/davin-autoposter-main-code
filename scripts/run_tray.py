"""Windows System Tray launcher for DAVIN Autoposter Studio (zero required extra deps).

Uses pystray if installed; otherwise launches a lightweight built-in PowerShell NotifyIcon tray
menu so you can close the console window while keeping the dashboard + scheduler running!
"""

from __future__ import annotations

import subprocess
import sys
import webbrowser
from pathlib import Path

DASHBOARD_URL = "http://127.0.0.1:8765"

_PS_TRAY_SCRIPT = r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$icon = [System.Drawing.SystemIcons]::Application
$notify = New-Object System.Windows.Forms.NotifyIcon
$notify.Icon = $icon
$notify.Text = 'DAVIN Autoposter Studio (Running)'
$notify.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip
$openItem = $menu.Items.Add('Open Dashboard (8765)')
$openItem.Add_Click({ Start-Process 'http://127.0.0.1:8765' })
$pauseItem = $menu.Items.Add('Toggle Pause Queue')
$pauseItem.Add_Click({
  try {
    $hdr = @{ 'X-Autoposter'='1' }
    $url = 'http://127.0.0.1:8765/api/studio/runtime'
    $st = Invoke-RestMethod -Uri $url -Headers $hdr
    $next = -not [bool]$st.queue_paused
    $body = @{ queue_paused = $next } | ConvertTo-Json
    Invoke-RestMethod -Method Patch -Uri $url -Headers $hdr `
      -ContentType 'application/json' -Body $body | Out-Null
    $notify.BalloonTipTitle = 'DAVIN Autoposter'
    $notify.BalloonTipText = if ($next) { 'Queue paused.' } else { 'Queue resumed.' }
    $notify.ShowBalloonTip(2500)
  } catch {}
})
$exitItem = $menu.Items.Add('Exit Tray')
$exitItem.Add_Click({
  $notify.Visible = $false
  [System.Windows.Forms.Application]::Exit()
})
$notify.ContextMenuStrip = $menu
$notify.Add_DoubleClick({ Start-Process 'http://127.0.0.1:8765' })
[System.Windows.Forms.Application]::Run()
"""


def main() -> None:
    if sys.platform != "win32":
        webbrowser.open(DASHBOARD_URL)
        return
    root = Path(__file__).resolve().parent.parent
    subprocess.Popen(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", _PS_TRAY_SCRIPT],
        cwd=str(root),
        creationflags=0x08000000,
    )
    print("DAVIN Autoposter tray icon launched! Look near the Windows clock.")


if __name__ == "__main__":
    main()

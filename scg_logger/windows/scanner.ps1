param(
    [Parameter(Mandatory=$true)][ValidateSet('check','start','stop','export','channels')][string]$Action,
    [int]$ScannerId = 0,
    [string]$Folder = ''
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -ReferencedAssemblies UIAutomationClient,UIAutomationTypes -TypeDefinition @'
using System;
using System.Text;
using System.Threading;
using System.Runtime.InteropServices;
using System.Windows.Automation;
public static class ScannerWindow {
    public delegate bool Callback(IntPtr h, IntPtr l);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] public static extern bool IsWindowEnabled(IntPtr h);
    [DllImport("user32.dll")] public static extern bool ShowWindowAsync(IntPtr h, int n);
    [DllImport("user32.dll")] static extern bool EnumWindows(Callback cb, IntPtr l);
    [DllImport("user32.dll")] static extern bool EnumChildWindows(IntPtr h, Callback cb, IntPtr l);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out int pid);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] static extern int GetDlgCtrlID(IntPtr h);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern int GetClassName(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
    [DllImport("user32.dll", EntryPoint="SendMessageTimeoutW")] static extern IntPtr ReadControl(IntPtr h, uint m, IntPtr w, IntPtr l, uint flags, uint timeout, out IntPtr result);
    public static void InvokeAsync(AutomationElement element) {
        var thread = new Thread(() => { try { ((InvokePattern)element.GetCurrentPattern(InvokePattern.Pattern)).Invoke(); } catch {} });
        thread.IsBackground = true;
        thread.Start();
    }
    public static IntPtr Window(int pid, string title, string cls) {
        IntPtr found=IntPtr.Zero; int count=0;
        EnumWindows((h,l) => {int p; GetWindowThreadProcessId(h,out p);
            var t=new StringBuilder(512); var c=new StringBuilder(128);
            GetWindowText(h,t,512); GetClassName(h,c,128);
            if(p==pid && IsWindowVisible(h) && (String.IsNullOrEmpty(title) || t.ToString()==title) && (String.IsNullOrEmpty(cls) || c.ToString()==cls)) {found=h;count++;}
            return true;},IntPtr.Zero);
        return count==1 ? found : IntPtr.Zero;
    }
    public static IntPtr MainWindow(int pid) {
        IntPtr found=IntPtr.Zero; int count=0;
        EnumWindows((h,l) => {int p; GetWindowThreadProcessId(h,out p);
            if(p!=pid || !IsWindowVisible(h)) return true;
            var title=new StringBuilder(512); var cls=new StringBuilder(128);
            GetWindowText(h,title,title.Capacity); GetClassName(h,cls,cls.Capacity);
            if(title.ToString().StartsWith("VCM Scanner") && cls.ToString().StartsWith("WindowsForms10.Window")) {found=h;count++;}
            return true;},IntPtr.Zero);
        return count==1 ? found : IntPtr.Zero;
    }
    public static bool SaveFile(IntPtr dialog, string path) {
        IntPtr edit=IntPtr.Zero, button=IntPtr.Zero;
        EnumChildWindows(dialog,(h,l)=>{var c=new StringBuilder(128);GetClassName(h,c,128);int id=GetDlgCtrlID(h);
            if(c.ToString()=="Edit" && (id==1001 || id==1148)) edit=h;
            if(c.ToString()=="Button" && id==1) button=h; return true;},IntPtr.Zero);
        if(edit==IntPtr.Zero || button==IntPtr.Zero) return false;
        // WM_CHAR sends the edit notifications required by modern common dialogs.
        // WM_SETTEXT alone can display the new name while saving the old one.
        PostMessage(edit,177,IntPtr.Zero,(IntPtr)(-1));
        foreach(char c in path) PostMessage(edit,258,(IntPtr)(int)c,(IntPtr)1);
        PostMessage(edit,256,(IntPtr)13,IntPtr.Zero);
        PostMessage(edit,257,(IntPtr)13,IntPtr.Zero);
        return true;
    }
    public static bool ExportOptions(IntPtr exporter) {
        IntPtr csv=IntPtr.Zero, entire=IntPtr.Zero, export=IntPtr.Zero, interpolate=IntPtr.Zero;
        EnumChildWindows(exporter,(h,l)=>{var s=new StringBuilder(256);GetWindowText(h,s,256);
            if(s.ToString()=="Comma Separated Text (.csv)")csv=h;
            if(s.ToString()=="Entire Log")entire=h;
            if(s.ToString()=="Export")export=h;
            if(s.ToString()=="Interpolate Data Gaps")interpolate=h; return true;},IntPtr.Zero);
        if(csv==IntPtr.Zero || entire==IntPtr.Zero || export==IntPtr.Zero || interpolate==IntPtr.Zero) return false;
        PostMessage(csv,245,IntPtr.Zero,IntPtr.Zero);
        PostMessage(entire,245,IntPtr.Zero,IntPtr.Zero);
        if(interpolate!=IntPtr.Zero) {
            IntPtr check;
            if(ReadControl(interpolate,240,IntPtr.Zero,IntPtr.Zero,2,2000,out check)==IntPtr.Zero)
                throw new Exception("Scanner interpolation control timed out.");
            if(check!=IntPtr.Zero) PostMessage(interpolate,245,IntPtr.Zero,IntPtr.Zero);
        }
        PostMessage(export,245,IntPtr.Zero,IntPtr.Zero);
        return true;
    }
}
'@
$script:deadline = [DateTime]::UtcNow.AddSeconds(75)
function Wait-For([scriptblock]$Test, [string]$Description) {
    do {
        $result = & $Test
        if ($result) { return $result }
        Start-Sleep -Milliseconds 100
    } while ([DateTime]::UtcNow -lt $script:deadline)
    throw "Timed out waiting for $Description. Finish saving in VCM Scanner manually."
}
function Find-Control($Root, [string]$Name) {
    $condition = New-Object System.Windows.Automation.PropertyCondition ([System.Windows.Automation.AutomationElement]::NameProperty),$Name
    return $Root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condition)
}
function Invoke-Control($Control) {
    if (!$Control -or !$Control.Current.IsEnabled) { throw 'Expected Scanner control is unavailable.' }
    [ScannerWindow]::InvokeAsync($Control)
}
function Menu-Items([string]$Name) {
    Wait-For {
        try {
            $script:root = [System.Windows.Automation.AutomationElement]::FromHandle($script:handle)
            $script:menu = Find-Control $script:root $Name
            if (!$script:menu) { return }
            $script:menu.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern).Expand()
            # WinForms exposes the open dropdown beneath the main window.
            $script:root
        } catch {
            # Menu elements can be replaced while Scanner changes recording state.
            # Retry discovery under the same action deadline.
            return
        }
    } "Scanner menu: $Name"
}
function Collapse-Menu {
    $script:menu.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern).Collapse()
}
function Scanner-State {
    # Scanner rebuilds its menus when acquisition starts or stops. The dropdown
    # can exist before its children become accessible; rediscover the whole state.
    Wait-For {
        try {
            $r = Menu-Items 'Vehicle'
            $start = Find-Control $r 'Start Scanning'
            $stop = Find-Control $r 'Stop Scanning'
            $disconnect = Find-Control $r 'Disconnect'
            if (!$start -or !$stop -or !$disconnect) { return }
            $state = @{ connected=$disconnect.Current.IsEnabled; recording=$stop.Current.IsEnabled; can_start=$start.Current.IsEnabled }
            Collapse-Menu
            $state
        } catch {
            if ([DateTime]::UtcNow -ge $script:deadline) { throw }
            return
        }
    } 'Scanner recording controls'
}
function File-Dialog([string]$Path) {
    $dialog = Wait-For {
        $h = [ScannerWindow]::Window($script:process.Id,'Save As','#32770')
        if ($h -ne [IntPtr]::Zero) { $h }
    } 'Scanner save dialog'
    [void](Wait-For { [ScannerWindow]::SaveFile($dialog,$Path) } 'Scanner file-name controls')
    [void](Wait-For {
        if ((Test-Path -LiteralPath $Path) -and (Get-Item -LiteralPath $Path).Length -gt 0 -and
            [ScannerWindow]::Window($script:process.Id,$null,'#32770') -eq [IntPtr]::Zero) { $true }
    } 'saved log file and closed save dialog')
}

function Channel-Snapshot {
    # GridPattern exposes all configured rows, including rows below the viewport.
    # Values can legitimately remain zero/No; no timestamp is exposed for them.
    $panes = @($script:root.FindAll([System.Windows.Automation.TreeScope]::Descendants,
        [System.Windows.Automation.Condition]::TrueCondition) | Where-Object {
        $_.Current.Name -match '^Channels(?::.*)?$' -and
        $_.Current.ControlType -eq [System.Windows.Automation.ControlType]::Window
    })
    if ($panes.Count -ne 1) { throw 'Cannot identify the configured Channels pane.' }
    $condition = New-Object System.Windows.Automation.PropertyCondition `
        ([System.Windows.Automation.AutomationElement]::ControlTypeProperty), `
        ([System.Windows.Automation.ControlType]::DataGrid)
    $grids = $panes[0].FindAll([System.Windows.Automation.TreeScope]::Descendants,$condition)
    if ($grids.Count -ne 1) { throw 'Cannot identify the channel grid.' }
    $grid = $grids[0].GetCurrentPattern([System.Windows.Automation.GridPattern]::Pattern)
    $count = $grid.Current.RowCount
    if ($count -lt 1 -or $count -gt 512 -or $grid.Current.ColumnCount -ne 3) {
        throw 'Unsupported or empty VCM channel grid.'
    }
    $rows = @(for ($i=0; $i -lt $count; $i++) {
        $name = $grid.GetItem($i,1).GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value
        $value = $grid.GetItem($i,2).GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value
        if ([string]::IsNullOrWhiteSpace($name)) { throw 'A configured channel has no readable name.' }
        @{ name=$name; value=$value; row=$i }
    })
    return $rows
}

try {
    $invoked = $null
    $processes = @(Get-Process -Name 'VCM Scanner' -ErrorAction SilentlyContinue)
    if ($ScannerId) { $processes = @($processes | Where-Object Id -eq $ScannerId) }
    if ($processes.Count -ne 1) { throw 'Open exactly one VCM Scanner window. The original Scanner process must stay open for the session.' }
    $script:process = $processes[0]
    # Process.MainWindowHandle can identify a menu shadow while a dropdown is open.
    $script:handle = [ScannerWindow]::MainWindow($script:process.Id)
    if ($script:handle -eq [IntPtr]::Zero) { throw 'VCM Scanner has no unique main window.' }
    if ($Action -ne 'channels' -and [ScannerWindow]::IsIconic($script:handle)) {
        [void][ScannerWindow]::ShowWindowAsync($script:handle,9)
    }
    if (![ScannerWindow]::IsWindowEnabled($script:handle)) {
        throw 'Close the open VCM Scanner dialog, then try again.'
    }
    $script:root = [System.Windows.Automation.AutomationElement]::FromHandle($script:handle)
    if ($Action -eq 'channels') {
        # Read-only: never open menus, start/stop, switch profiles, or export here.
        $rows = @(Channel-Snapshot)
        @{scanner_action=$Action; ok=$true; scanner_pid=$script:process.Id;
          channels=$rows; acknowledged_utc=[DateTime]::UtcNow.ToString('o')} |
          ConvertTo-Json -Depth 5 -Compress
        exit 0
    }
    [void](Wait-For { Find-Control $script:root 'Vehicle' } 'Scanner menus')
    $state = Scanner-State
    switch ($Action) {
        'check' {
            if ($state.recording) { throw 'Scanner is already recording. Stop and save that log first.' }
            if (!$state.connected -or !$state.can_start) { throw 'Connect VCM Scanner to the vehicle first, then use Start both.' }
            $r = Menu-Items 'Log File'
            $close = Find-Control $r 'Close Log File'
            $hasLog = $close -and $close.Current.IsEnabled
            Collapse-Menu
            if ($hasLog) { throw 'Save and close the existing Scanner log before starting a paired session.' }
            $rows = @(Channel-Snapshot)
            $script:channelNames = @($rows | ForEach-Object { $_.name })
        }
        'start' {
            if ($state.recording -or !$state.connected -or !$state.can_start) { throw 'Scanner is not ready to start. No start command was sent.' }
            $r = Menu-Items 'Vehicle'
            $invoked = [DateTime]::UtcNow.ToString('o')
            Invoke-Control (Find-Control $r 'Start Scanning')
            [void](Wait-For { $s = Scanner-State; if ($s.recording) { $true } } 'Scanner recording state')
        }
        'stop' {
            if ($state.recording) {
                $r = Menu-Items 'Vehicle'
                $invoked = [DateTime]::UtcNow.ToString('o')
                Invoke-Control (Find-Control $r 'Stop Scanning')
                [void](Wait-For { $s = Scanner-State; if (!$s.recording) { $true } } 'Scanner stop')
            }
        }
        'export' {
            if ($state.recording) { throw 'Stop Scanner before exporting.' }
            if (!$Folder -or !(Test-Path -LiteralPath $Folder -PathType Container)) { throw 'Session folder is unavailable.' }
            $native = Join-Path $Folder 'vcm.hpl'
            $csv = Join-Path $Folder 'vcm.csv'
            # Never accept overwrite prompts, even when retrying a partial export.
            if (!(Test-Path -LiteralPath $native)) {
                $r = Menu-Items 'Log File'
                Invoke-Control (Find-Control $r 'Save Log File As')
                File-Dialog $native
            }
            if (!(Test-Path -LiteralPath $csv)) {
                $r = Menu-Items 'Log File'
                Invoke-Control (Find-Control $r 'Export Log File')
                $exporter = Wait-For {
                    $h = [ScannerWindow]::Window($script:process.Id,'File Exporter',$null)
                    if ($h -ne [IntPtr]::Zero) { $h }
                } 'File Exporter'
                [void](Wait-For { [ScannerWindow]::ExportOptions($exporter) } 'Scanner export controls')
                File-Dialog $csv
            }
            if ((Get-Item -LiteralPath $native).Length -eq 0 -or (Get-Item -LiteralPath $csv).Length -eq 0) { throw 'A Scanner output file is empty.' }
        }
    }
    @{ scanner_action=$Action; ok=$true; scanner_pid=$script:process.Id; invoked_utc=$invoked; channel_names=$script:channelNames; acknowledged_utc=[DateTime]::UtcNow.ToString('o') } | ConvertTo-Json -Depth 5 -Compress
} catch {
    @{ scanner_action=$Action; ok=$false; detail=$_.Exception.Message; invoked_utc=$invoked; acknowledged_utc=[DateTime]::UtcNow.ToString('o') } | ConvertTo-Json -Compress
    exit 1
}

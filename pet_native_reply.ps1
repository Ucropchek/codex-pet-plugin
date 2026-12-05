param([int]$Window, [int]$Owner, [switch]$MeasureSprite)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Windows.Forms
Add-Type @'
using System;
using System.Runtime.InteropServices;
public class PetPointer {
    [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
}
'@
[void][PetPointer]::SetThreadDpiAwarenessContext([IntPtr](-4))
$ae = [Windows.Automation.AutomationElement]
$root = $ae::FromHandle([IntPtr]$Window)
if ($root.Current.ProcessId -ne $Owner) { exit 1 }
if ($MeasureSprite) {
    $condition = New-Object Windows.Automation.PropertyCondition($ae::ControlTypeProperty, [Windows.Automation.ControlType]::Image)
    $images = @($root.FindAll([Windows.Automation.TreeScope]::Descendants, $condition) | Where-Object {
        $_.Current.ClassName -like '*avatar-button*' -and !$_.Current.IsOffscreen
    })
    if ($images.Count -ne 1) { exit 2 }
    $r = $images[0].Current.BoundingRectangle
    if ($r.IsEmpty -or $r.Width -le 0 -or $r.Height -le 0) { exit 2 }
    Write-Output ("{0} {1} {2} {3}" -f [int]$r.Left,[int]$r.Top,[int]$r.Right,[int]$r.Bottom)
    exit 0
}
$title = $env:PET_BUBBLE_REPLY_TITLE
if (!$title) { exit 1 }
function Nodes($type) {
    $condition = New-Object Windows.Automation.PropertyCondition($ae::ControlTypeProperty, $type)
    $root.FindAll([Windows.Automation.TreeScope]::Descendants, $condition)
}
function MatchReply($buttons) {
    $buttons | Where-Object {
        $_.Current.Name -ceq "Ответить на «$title»" -or $_.Current.Name -ceq "Reply to $title"
    }
}
function HoverCard($buttons) {
    $cards = @($buttons | Where-Object {
        !$_.Current.IsOffscreen -and $_.Current.Name.StartsWith("$title.", [StringComparison]::Ordinal) -and
        $_.Current.Name -match '(Открыть уведомление|Open notification)$'
    })
    if ($cards.Count -ne 1) { return $false }
    $r = $cards[0].Current.BoundingRectangle
    if ($r.IsEmpty) { return $false }
    $script:hover = New-Object Drawing.Point([int]($r.Left+$r.Width/2),[int]($r.Top+$r.Height/2))
    [Windows.Forms.Cursor]::Position = $script:hover
    return $true
}
function FocusReplyEditor {
    $editor = @(Nodes ([Windows.Automation.ControlType]::Edit) | Where-Object {
        !$_.Current.IsOffscreen -and ($_.Current.Name -ceq "Продолжить обсуждение: $title" -or
            $_.Current.Name -ceq "Follow up on $title")
    })
    if ($editor.Count -ne 1) { return $false }
    $field = $editor[0]
    $field.SetFocus()
    if ($env:PET_BUBBLE_SEND_TEXT) {
        $value = $field.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern)
        if ($value.Current.IsReadOnly -or $value.Current.Value) { exit 5 }
        $value.SetValue($env:PET_BUBBLE_SEND_TEXT)
        if ($value.Current.Value -cne $env:PET_BUBBLE_SEND_TEXT -or
            !$field.Equals($ae::FocusedElement)) { exit 5 }
        [Windows.Forms.SendKeys]::SendWait("{ENTER}")
    }
    return $true
}
function WaitReply {
    $overCard = $false
    for ($i=0; $i -lt 8; $i++) {
        $buttons = @(Nodes ([Windows.Automation.ControlType]::Button))
        $found = @(MatchReply $buttons)
        if ($found.Count) { return $found }
        if (!$overCard) { $overCard = HoverCard $buttons }
        Start-Sleep -Milliseconds 120
    }
}
function InvokeButton($button) {
    $button.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
    Start-Sleep -Milliseconds 350
}
$cursor = [Windows.Forms.Cursor]::Position
$hover = $null
try {
    if (FocusReplyEditor) { exit 0 }
    $buttons = @(Nodes ([Windows.Automation.ControlType]::Button))
    $reply = @(MatchReply $buttons)
    if (!$reply.Count -and (HoverCard $buttons)) { $reply = @(WaitReply) }
    if (!$reply.Count) {
        $pet = @(Nodes ([Windows.Automation.ControlType]::Image) | Where-Object {
            $_.Current.ClassName -like '*avatar-button*'
        })
        for ($i=0; !$pet.Count -and $i -lt 10; $i++) {
            Start-Sleep -Milliseconds 150
            $pet = @(Nodes ([Windows.Automation.ControlType]::Image) | Where-Object {
                $_.Current.ClassName -like '*avatar-button*'
            })
        }
        if ($pet.Count -ne 1) { exit 2 }
        $r = $pet[0].Current.BoundingRectangle
        if ($r.IsEmpty) { exit 1 }
        $hover = New-Object Drawing.Point([int]($r.Left+$r.Width/2),[int]($r.Top+$r.Height/2))
        [Windows.Forms.Cursor]::Position = $hover
        for ($i=0; $i -le 6; $i++) {
            $buttons = @(Nodes ([Windows.Automation.ControlType]::Button))
            $show = @($buttons | Where-Object { $_.Current.Name -match '^(Показать активность|Show activity),' })
            $hide = @($buttons | Where-Object { $_.Current.Name -in @('Скрыть активность','Hide activity') })
            if ($show.Count -or $hide.Count -or $i -eq 6) { break }
            Start-Sleep -Milliseconds 75
        }
        # When activity is already visible, refresh its badge to obtain the
        # count before invoking a card: a lone card opens the main application.
        if (!$show.Count) {
            if ($hide.Count -eq 1) {
                InvokeButton $hide[0]
                $show = @(Nodes ([Windows.Automation.ControlType]::Button) | Where-Object {
                    $_.Current.Name -match '^(Показать активность|Show activity),'
                })
            }
        }
        $itemCount = 0
        if ($show.Count -eq 1) {
            if ($show[0].Current.Name -match '\d+') { $itemCount = [int]$Matches[0] }
            InvokeButton $show[0]
        }
        $reply = @(WaitReply)
        if (!$reply.Count) {
            $buttons = @(Nodes ([Windows.Automation.ControlType]::Button))
            $expand = @($buttons | Where-Object { $_.Current.Name -match '^(Развернуть группу уведомлений|Expand activity stack)' })
            # A collapsed stack with multiple items exposes its first card as Open notification.
            if (!$expand.Count -and $itemCount -gt 1) {
                $expand = @($buttons | Where-Object { $_.Current.Name -match '(Открыть уведомление|Open notification)$' })
            }
            if ($expand.Count -eq 1) {
                InvokeButton $expand[0]
                $reply = @(WaitReply)
            }
        }
    }
    if ($reply.Count -ne 1) { exit 3 }
    $toggle = $reply[0].GetCurrentPattern([Windows.Automation.TogglePattern]::Pattern)
    if ($toggle.Current.ToggleState -eq 'Off') { $toggle.Toggle() }
    for ($attempt=0; $attempt -lt 8; $attempt++) {
        if (FocusReplyEditor) { exit 0 }
        Start-Sleep -Milliseconds 100
    }
    exit 4
} finally {
    if ($hover -and [Windows.Forms.Cursor]::Position -eq $hover) { [Windows.Forms.Cursor]::Position = $cursor }
}

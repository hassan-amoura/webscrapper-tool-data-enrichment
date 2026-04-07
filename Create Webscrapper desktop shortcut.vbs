' Creates a Desktop shortcut named "Webscrapper" that launches the Streamlit app.
' Double-click this file once (after placing icons\Webscrapper.ico if you have a custom icon).

Option Explicit

Dim fso, shell, projectRoot, batPath, iconPath, desktop, shortcutPath, sc

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

' Folder containing this .vbs file = project root
projectRoot = fso.GetParentFolderName(WScript.ScriptFullName)

batPath = projectRoot & "\Run HubSpot Enrichment App.bat"
iconPath = projectRoot & "\icons\Webscrapper.ico"

If Not fso.FileExists(batPath) Then
    MsgBox "Could not find: " & batPath, vbCritical, "Webscrapper"
    WScript.Quit 1
End If

desktop = shell.SpecialFolders("Desktop")
shortcutPath = desktop & "\Webscrapper.lnk"

Set sc = shell.CreateShortcut(shortcutPath)
sc.TargetPath = batPath
sc.WorkingDirectory = projectRoot
sc.WindowStyle = 1
sc.Description = "HubSpot contact enrichment (Streamlit)"

If fso.FileExists(iconPath) Then
    sc.IconLocation = iconPath & ",0"
Else
    ' Generic document icon if custom .ico not present yet
    sc.IconLocation = "%SystemRoot%\System32\imageres.dll,2"
End If

sc.Save

If fso.FileExists(iconPath) Then
    MsgBox "Desktop shortcut ""Webscrapper"" was created with your custom icon.", vbInformation, "Webscrapper"
Else
    MsgBox "Desktop shortcut ""Webscrapper"" was created." & vbCrLf & vbCrLf & _
           "To use your own icon: save it as icons\Webscrapper.ico and run this script again.", _
           vbInformation, "Webscrapper"
End If

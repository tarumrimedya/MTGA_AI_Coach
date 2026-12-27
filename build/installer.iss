; MTG Arena AI Koc - Inno Setup kurulum scripti (admin gerektirmeyen kullanici bazli kurulum)
[Setup]
AppName=MTG Arena AI Koç
AppVersion=1.0.0
AppPublisher=MTG Arena AI Koc
DefaultDirName={localappdata}\Programs\MTGA_AI_Koc
DefaultGroupName=MTG Arena AI Koç
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=MTGA_AI_Koc_Setup
SetupIconFile=icon.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes

[Tasks]
Name: "desktopicon"; Description: "Masaüstü kısayolu oluştur"; GroupDescription: "Kısayollar:"

[Files]
Source: "..\dist\MTGA_AI_Koc\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\MTG Arena AI Koç"; Filename: "{app}\MTGA_AI_Koc.exe"
Name: "{autodesktop}\MTG Arena AI Koç"; Filename: "{app}\MTGA_AI_Koc.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\MTGA_AI_Koc.exe"; Description: "MTG Arena AI Koç'u başlat"; Flags: nowait postinstall skipifsilent

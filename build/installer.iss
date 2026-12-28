; MTG Arena AI Coach - Inno Setup kurulum scripti (admin gerektirmeyen kullanici bazli kurulum)
[Setup]
AppName=MTG Arena AI Coach
AppVersion=0.1.3
AppPublisher=MTG Arena AI Coach
DefaultDirName={localappdata}\Programs\MTGA_AI_Coach
DefaultGroupName=MTG Arena AI Coach
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=MTGA_AI_Coach_Setup
SetupIconFile=icon.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes

[Tasks]
Name: "desktopicon"; Description: "Masaüstü kısayolu oluştur"; GroupDescription: "Kısayollar:"

[Files]
Source: "..\dist\MTGA_AI_Coach\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\MTG Arena AI Coach"; Filename: "{app}\MTGA_AI_Coach.exe"
Name: "{autodesktop}\MTG Arena AI Coach"; Filename: "{app}\MTGA_AI_Coach.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\MTGA_AI_Coach.exe"; Description: "MTG Arena AI Coach'u başlat"; Flags: nowait postinstall skipifsilent

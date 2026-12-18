#define MyAppName "Project Neunggureongi"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "Project Neunggureongi"

[Setup]
AppId={{8C8E17C5-64D1-4A22-B8A6-E09320DA570E}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\Project Neunggureongi
DefaultGroupName=Project Neunggureongi
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=output
OutputBaseFilename=Project-Neunggureongi-Setup-1.0.0-Offline-x64
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName=Project Neunggureongi
SetupLogging=yes
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"

[Files]
Source: "build\staging\*"; DestDir: "{app}"; Excludes: "layers.csv,config.json"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "build\staging\layers.csv"; DestDir: "{app}"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "build\staging\config.json"; DestDir: "{app}"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "build\runtime\*"; DestDir: "{app}\runtime"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "first_run.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion

[Dirs]
Name: "{app}\data\uploads"
Name: "{app}\results"
Name: "{app}\cache\rendered"

[Icons]
Name: "{group}\서버 시작"; Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\start_server.ps1"""; WorkingDir: "{app}"
Name: "{group}\서버 종료"; Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\stop_server.ps1"""; WorkingDir: "{app}"
Name: "{group}\관리자 화면"; Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\installer\first_run.ps1"""; WorkingDir: "{app}"
Name: "{group}\서버 매뉴얼"; Filename: "{app}\Project_Neunggureongi_서버_매뉴얼.docx"
Name: "{autodesktop}\Project Neunggureongi 서버"; Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\start_server.ps1"""; WorkingDir: "{app}"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "바탕화면에 서버 시작 바로가기 만들기"; GroupDescription: "추가 바로가기:"; Flags: unchecked

[Run]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\installer\first_run.ps1"""; Description: "서버 시작 및 관리자 계정 설정 열기"; Flags: postinstall nowait skipifsilent unchecked

[UninstallRun]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\stop_server.ps1"""; Flags: runhidden waituntilterminated skipifdoesntexist

[UninstallDelete]
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\cache"
Type: filesandordirs; Name: "{app}\results"
Type: files; Name: "{app}\server.pid"
Type: files; Name: "{app}\server.port"

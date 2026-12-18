# Project Neunggureongi 오프라인 설치파일

## 완성된 설치파일

`output/Project-Neunggureongi-Setup-1.0.0-Offline-x64.exe`

Windows x64용 Python 3.11.9 임베디드 런타임과 `requirements.txt`의 모든 패키지가 포함됩니다. 대상 PC에서는 인터넷이나 기존 Python 설치가 필요하지 않습니다.

기본 설치 위치:

```text
%LOCALAPPDATA%\Programs\Project Neunggureongi
```

설치 후 시작 메뉴에서 서버 시작·종료, 관리자 화면, 서버 매뉴얼을 실행할 수 있습니다. 최초 실행 시 관리자 계정을 생성합니다. PostGIS 사용에는 Docker Desktop이 별도로 필요합니다.

## 다시 빌드하기

빌드 PC에는 Python 3.11과 Inno Setup 6이 필요합니다.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\installer\build_offline_installer.ps1 -PythonPath "C:\path\to\python.exe"
```

첫 빌드는 공식 Python 임베디드 ZIP과 Windows x64 wheel을 다운로드합니다. 이후에는 `installer/build` 캐시를 사용해 다시 빌드할 수 있습니다.

배포에 포함하지 않는 항목:

- 관리자 암호화 키 및 자격증명
- 저장된 PostGIS 비밀번호
- 사용자가 업로드한 파일
- 현재 PC의 사용자 정의 `layers.csv`
- 서버 PID, 포트, 캐시 및 임시 결과

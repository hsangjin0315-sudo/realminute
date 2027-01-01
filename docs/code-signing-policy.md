# 코드 서명 정책

## 지금 상태

- 공개한 설치 파일은 아직 없습니다. 이 정책은 Windows 10·11 x64 설치본만 다루며 macOS·iOS·Android 설치 파일이나 패키지는 제공하지 않습니다.
- 설치 파일과 그 안의 RealMinute 빌드에는 코드 서명이 없습니다.
- 서명 방식과 서명 제공자는 아직 정하지 않았습니다.

## 서명하지 않은 설치 파일을 받을 때

- 릴리스 페이지에 적힌 SHA-256과 받은 파일의 값이 같은지 확인하세요. PowerShell에서 `Get-FileHash .\<받은 파일>`을 실행합니다.
- 처음 실행하면 「Windows의 PC 보호」 창이 뜰 수 있습니다. 값을 확인한 뒤 **추가 정보**를 누르고 **실행**을 고릅니다.
- 회사나 학교 PC, 스마트 앱 컨트롤이 켜진 PC에서는 실행이 아예 막힐 수 있습니다.

## 빌드

설치 파일은 [`windows-installer.yml`](../.github/workflows/windows-installer.yml)로 GitHub 제공 실행기에서 만들 수 있습니다. 이 워크플로는 아직 실행해 본 적이 없습니다. whisper.cpp, FFmpeg, rhwp는 저장소의 [빌드 스크립트](../scripts)로 따로 만든 파일을 받아 쓰고, 빌드 스크립트가 SHA-256을 대조합니다.

## 역할과 승인

- 작성자·검토자: 미정
- 릴리스 승인자: 미정

## 개인정보

어떤 자료가 어디로 가는지는 [README의 Before you deploy](../README.md#before-you-deploy)에 있습니다. Windows 앱 개인용에서는 녹음과 받아쓰기가 기본으로 PC에 남고, 외부 전송 기능은 사용자가 켜기 전에는 꺼져 있습니다.

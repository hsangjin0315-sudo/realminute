# iPhone 앱 직접 서명하고 빌드하기

iOS 앱(`apps/ios`)은 실험적 지원으로 소스만 제공합니다. 설치 파일이나 App Store 배포본은 없으므로, 각자 자기 Apple 계정으로 서명해 자기 iPhone에 설치합니다. 이 저장소에서는 Xcode 27.3에서 서명 없이 컴파일하는 범위까지만 확인했으며, 실제 iPhone 설치·녹음이나 iOS Safari 동작은 확인하지 않았습니다. Android 앱은 [소스와 빌드 안내](../apps/android/README.md)를 제공합니다. iOS·Android 앱의 설치 파일 배포와 공식 지원은 추후 진행합니다.

## 준비물

- Mac과 Xcode. Xcode 27.3에서 확인했습니다.
- iOS 15 이상 iPhone. 다른 앱 소리를 마이크와 함께 녹음하는 기능은 iOS 27 이상에서만 됩니다.
- Apple 계정. 무료 계정으로도 내 기기에 설치할 수 있지만, 설치한 앱은 7일 뒤 다시 빌드해 설치해야 합니다.

## 서명 값 넣기

팀 식별자(Team ID)와 번들 식별자(Bundle ID)는 사람마다 다릅니다. 저장소에는 자리표시자만 있습니다. 저장소 루트에서 예시 파일을 복사합니다.

```bash
cp apps/ios/Config/Local.xcconfig.example apps/ios/Config/Local.xcconfig
```

복사한 `Local.xcconfig`의 두 줄을 내 값으로 바꿉니다.

| 항목 | 넣을 값 |
|---|---|
| `DEVELOPMENT_TEAM` | 내 Team ID(영문·숫자 10자리) |
| `PRODUCT_BUNDLE_IDENTIFIER` | 나만 쓰는 이름. 예: `example.hong.realminute`의 `hong`을 내 것으로 |

`Local.xcconfig`는 git에서 제외되어 커밋되지 않습니다.

Team ID를 찾는 방법은 이렇습니다.

- 유료 개발자 계정: <https://developer.apple.com/account>의 Membership details에서 확인합니다.
- 무료 계정: Xcode의 **Settings → Accounts**에 계정을 추가합니다. 프로젝트를 열고 **Signing & Capabilities**에서 내 팀을 한 번 고르면 `project.pbxproj`에 `DEVELOPMENT_TEAM` 줄이 생깁니다. `git diff`로 값을 확인해 `Local.xcconfig`에 옮긴 뒤, `git checkout -- apps/ios/Minute.xcodeproj/project.pbxproj`로 되돌립니다.

## 설치하기

1. iPhone을 Mac에 연결하고, iPhone의 **설정 → 개인정보 보호 및 보안 → 개발자 모드**를 켭니다(iOS 16 이상).
2. `apps/ios/Minute.xcodeproj`를 Xcode로 엽니다.
3. 위쪽의 실행 대상에서 내 iPhone을 고르고 실행(▶) 버튼을 누릅니다.
4. iPhone에서 개발자를 신뢰하라는 안내가 나오면 **설정 → 일반 → VPN 및 기기 관리**에서 신뢰합니다.

## 서명 없이 빌드만 확인하기

계정 없이 컴파일되는지만 볼 때 씁니다. 결과물은 iPhone에 설치할 수 없습니다.

```bash
xcodebuild -project apps/ios/Minute.xcodeproj -target MinuteShell -sdk iphoneos CODE_SIGNING_ALLOWED=NO SYMROOT=/tmp/realminute-ios OBJROOT=/tmp/realminute-ios/obj build
```

## 앱 연결

- **팀 서버**: 앱에서 내 서버의 `https://` 주소를 입력합니다. 서버 설치는 [self-hosting.md](self-hosting.md)를 보세요.
- **개인 PC**: Windows 개인용 앱의 [휴대폰 연결](local-server.md#휴대폰-연결-windows-개인용) QR 코드를 읽습니다.

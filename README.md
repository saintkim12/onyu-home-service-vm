# service-vm

홈 서비스 묶음을 실행하는 VM입니다 (Alpine Linux, Docker). 스택은 Portainer에서 git 기반으로 배포합니다.

## 실행 중인 스택

| 디렉터리 | 설명 |
|---|---|
| `watchtower` | 컨테이너 이미지 자동 갱신. TZ `Asia/Seoul`, 이전 이미지 정리(`WATCHTOWER_CLEANUP=true`) 켜짐 |
| `portainer` | Portainer. 실행 인스턴스는 `/opt/setup` 아래에 있고 수동으로 동기화합니다. 이 compose는 참고용 사본입니다. |
| `dozzle` | 컨테이너 로그 웹 뷰어 |
| `tailscale` | 원격 접속 |
| `dynu-updater` | Dynu DDNS 갱신 |
| `ntfy` | 알림 서버 |
| `tinyauth` | kioskalbum 로그인 검사 (NPM `auth_request`). 아래 인증 절 |
| `authentik` | 인증 서버 (Postgres, Redis 포함). 2026-12-11 중지됨: Portainer 스택은 정지 상태로 남기고, 데이터 `/opt/data/authentik`와 DB 덤프 `/opt/backup/authentik`을 보존합니다 |
| `changedetection` | 웹 페이지 변경 감지 |
| `immich-kiosk` | album-vm의 Immich 사진을 화면에 띄우는 키오스크 |
| `lanraragi` | 아카이브 서버 (Caddy 포함) |
| `pairdrop` | 기기 간 파일 전송 |

## 호스트 설정

- `init.sh`: 최초 설치. Docker, rclone 등을 설치하고 deploy 브랜치를 `/opt/setup/service-vm`에 클론합니다.
- `rclone.start`: 호스트의 `/etc/local.d/rclone.start`로 두고 부팅 시 lanraragi S3 버킷을 VFS 캐시와 함께 마운트합니다. git 밖에서 관리합니다. 설정 예시는 `rclone.conf.sample`을 봅니다.

## Portainer

- 실행 인스턴스는 `/opt/setup` 아래에 있고 수동으로 동기화합니다. 저장소의 compose는 참고용 사본입니다.
- git 스택은 Portainer 컨테이너 안의 `/data/compose/<id>`에서 실행됩니다.
- 데이터는 `/opt/data/portainer`(컨테이너의 `/data`)에 있고 매일 백업됩니다.

## Tailscale

- `network_mode: host`로 실행합니다. 호스트 네트워크 인터페이스를 직접 씁니다.
- `NET_ADMIN`, `NET_RAW` capability와 `/dev/net/tun` 장치가 필요합니다.
- 노드 상태는 `/opt/data/tailscale`(root 전용)에 있고 매일 백업됩니다. 인증 키 `TS_AUTHKEY`는 Portainer 스택 Env에만 둡니다. `TS_AUTH_ONCE=true`이므로 상태가 남아 있으면 키를 다시 쓰지 않습니다 (세부 동작 미검증).
- 확인: `docker exec tailscale tailscale status`로 노드가 보이고 연결 상태가 정상인지 봅니다.

## 인증 (tinyauth)

- 용도: kioskalbum 접속 전에 로그인을 요구합니다. NPM(nginx-lxc)이 `auth_request`로 tinyauth의 `/api/auth/nginx`를 호출합니다. NPM 설정 예시는 `proxmox` 저장소의 `nginx-lxc/config.auth.conf`입니다.
- 접근 정책: 기본 거부(`TINYAUTH_AUTH_ACLS_POLICY=deny`). 허용 도메인은 `TINYAUTH_KIOSK_DOMAIN`, 허용 사용자는 `TINYAUTH_KIOSK_USERS`(쉼표 구분)입니다. 두 값은 Portainer 스택 Env에만 둡니다.
- 데이터: `/opt/data/tinyauth`(컨테이너의 `/data`). 사용자 파일 `users`와 DB `tinyauth.db`가 있습니다. 사용자 파일은 git과 Portainer Env에 두지 않으며, `/opt/data` 백업에 포함됩니다.
- 세션: 1년(`TINYAUTH_SESSION_EXPIRY`, 기본 31536000초). 세션 쿠키는 상위 도메인을 Domain으로 설정하며 Secure, HttpOnly, Max-Age 1년입니다.
- `TINYAUTH_TRUSTED_PROXIES`에는 nginx-lxc의 IP를 넣습니다. 클라이언트 IP와 IP ACL이 이 값에 따라 동작합니다.
- 리다이렉트 헤더 `X-Tinyauth-Location`은 tinyauth v5.0.7 이상에서 제공됩니다 (changelog 기준). 현재 실행 버전은 v5.2.0입니다.
- 사용자 추가:
  1. service-vm에서 `docker run -i -t --rm ghcr.io/tinyauthapp/tinyauth:v5 user create --interactive`를 실행합니다. 대화형으로 입력해 비밀번호가 명령행 기록에 남지 않게 합니다.
  2. 출력된 `사용자명:해시` 한 줄을 `/opt/data/tinyauth/users`에 추가합니다.
  3. Portainer 스택 Env의 `TINYAUTH_KIOSK_USERS`에 사용자명을 추가하고 tinyauth 스택을 재배포합니다.
- 접근 차단:
  1. `/opt/data/tinyauth/users`에서 해당 줄을 지우고 `TINYAUTH_KIOSK_USERS`에서 뺀 뒤 재배포합니다.
  2. 세션 폐기: `/opt/data/tinyauth/tinyauth.db`의 `sessions` 테이블에서 해당 사용자 또는 기기의 행을 삭제합니다. 로그아웃하면 그 세션의 행이 삭제됩니다. DB 파일 전체를 지우면 모든 사용자가 로그아웃됩니다.
- 상태 확인: `docker exec tinyauth tinyauth healthcheck`

## 배포

1. 변경 승인을 받습니다.
2. compose 또는 설정을 수정해 `deploy` 브랜치에 반영합니다.
3. Portainer에서 해당 스택을 git 재배포합니다.
4. 환경변수는 Portainer 스택 Env에서만 바꿉니다.

## 문제가 생기면 먼저 볼 곳

- 컨테이너: Portainer의 스택 상태와 로그
- lanraragi 마운트: rclone 로그 `/var/log/rclone-lanraragi.log`
- 디스크: 루트 디스크 여유 공간 (rclone 캐시 `/mnt/rclone-cache`가 커질 수 있음)
- 백업: `/opt/data`는 storage가 매일 04:00에 수집합니다. [BACKUP.md](https://github.com/saintkim12/onyu-home-storage/blob/deploy/BACKUP.md)

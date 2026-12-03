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
| `authentik` | 인증 서버 (Postgres, Redis 포함) |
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

## 배포

1. 변경 승인을 받습니다.
2. compose 또는 설정을 수정해 `deploy` 브랜치에 반영합니다.
3. Portainer에서 해당 스택을 git 재배포합니다.
4. 환경변수는 Portainer 스택 Env에서만 바꿉니다.

## 문제가 생기면 먼저 볼 곳

- 컨테이너: Portainer의 스택 상태와 로그
- lanraragi 마운트: rclone 로그 `/var/log/rclone-lanraragi.log`
- 디스크: 루트 디스크 여유 공간 (rclone 캐시 `/mnt/rclone-cache`가 커질 수 있음)
- 백업: `/opt/data`는 storage가 매일 04:00에 수집합니다. [BACKUP.md](https://github.com/saintkim12/onyu-home-storage/blob/main/BACKUP.md)

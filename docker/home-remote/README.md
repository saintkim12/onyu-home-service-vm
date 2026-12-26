# home-remote

LAN 전용 홈 서버 관리 페이지. 상태 보기와 몇 가지 제한된 조작(컨테이너 재시작·중지·시작, 로그, Portainer git 재배포, dev-vm 정리, Pi 볼륨 백업)을 제공합니다. 휴대폰이나 Fully Kiosk 태블릿에서 쓰도록 큰 버튼으로 만들었습니다.

- 포트: service-vm `8360` (컨테이너 8080). 접속 주소는 IP 또는 `localhost`만 허용합니다.
- 구성: FastAPI, 단일 HTML 페이지, SQLite, 컨테이너 1개
- 파일: `docker-compose.yaml`, `Dockerfile`, `requirements.txt`, `app/`, `runner.sh`, `README.md` (테스트는 `tests/`)

## 1. 환경변수 (`stack.env`, Portainer 스택 환경변수에 입력)

| 이름 | 설명 |
|------|------|
| `PORTAINER_URL` | Portainer 주소. LAN 주소 사용 (예: `http://192.168.1.13:8100`) |
| `PORTAINER_TOKEN` | Portainer API 토큰 (헤더 `X-API-Key`) |
| `ACTION_PIN` | 조작용 PIN, 숫자 4자리. 형식이 맞지 않으면 조작이 모두 거부됩니다 |
| `SSH_HOSTS` | `이름=사용자@주소:포트,...` 형식. 이름은 `service-vm`, `dev-vm`, `album-vm`, `raspberrypi` 중에서 씁니다 |
| `URL_CHECKS` | `이름=URL,이름=URL` 형식. 쉼표는 URL 안에 쓰지 않습니다 |
| `MINIO_URL` | MinIO 기본 주소 (예: `http://192.168.1.15:9000`). 비우면 표시하지 않음 |
| `NTFY_URL` | ntfy 서버 주소 (인증 없음) |
| `NTFY_TOPIC` | ntfy 토픽. `NTFY_URL`이나 `NTFY_TOPIC`이 비어 있으면 알림이 꺼집니다 |
| `POLL_SECONDS` | 수집 주기, 기본 30 |
| `ALERT_GRACE_SECONDS` | 컨테이너 중단·비정상이 이 시간 이상 이어져야 알림, 기본 120 |

계정 이름, 도메인, 토픽, 토큰은 저장소에 넣지 마세요. 값은 Portainer 스택 환경변수나 `stack.env`에만 둡니다.

## 2. SSH 키 준비 (service-vm, 일반 계정으로 실행)

root가 필요한 곳은 `/opt/data` 아래 디렉터리 하나뿐입니다. 나머지는 모두 일반 계정으로 합니다. `<user>`는 각 호스트의 로그인 계정입니다.

```sh
# 한 번만 root 권한 (service-vm은 Alpine, doas 사용)
doas mkdir -p /opt/data/home-remote/ssh
doas chown "$(id -un)" /opt/data/home-remote/ssh
doas chmod 700 /opt/data/home-remote/ssh

# 일반 계정
ssh-keygen -t ed25519 -N "" -C home-remote -f /opt/data/home-remote/ssh/id_ed25519
ssh-keyscan -t ed25519 192.168.1.13 192.168.1.14 192.168.1.17 192.168.1.15 > /tmp/kh
ssh-keygen -lf /tmp/kh                      # 지문 목록
ssh 192.168.1.14 'ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub'   # 나머지 호스트도 같은 지문인지 확인
mv /tmp/kh /opt/data/home-remote/ssh/known_hosts
```

지문이 다른 줄은 `known_hosts`에서 지우고 다시 확인하세요. 확인하지 않은 키는 넣지 않습니다.

## 3. 호스트마다 runner 설치

runner는 모든 호스트에서 일반 계정의 `~/.local/bin`에 둡니다. root가 필요 없으므로 dev-vm(sudo 없음)과 Pi에서도 같은 방법을 씁니다.

service-vm에서 실행합니다 (`<host>`에는 `192.168.1.13`, `192.168.1.17`, `192.168.1.14`, `192.168.1.15`를 넣어 호스트마다 한 번씩):

```sh
# 1) runner 복사
cat runner.sh | ssh <host> 'mkdir -p ~/.local/bin && cat > ~/.local/bin/home-remote-runner.sh && chmod 755 ~/.local/bin/home-remote-runner.sh'

# 2) 공개키를 강제 명령과 함께 추가 (이미 있는 줄은 건너뛰세요)
(printf '%s ' 'command="/home/<user>/.local/bin/home-remote-runner.sh",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty,no-user-rc'; cat /opt/data/home-remote/ssh/id_ed25519.pub) | ssh <host> 'cat >> ~/.ssh/authorized_keys'
```

`command=`의 경로는 절대 경로여야 하므로 `<user>`를 실제 계정 이름으로 바꿉니다.

확인 (읽기만 함, 모든 호스트에서 `mem_total_mb=` 줄이 나와야 합니다):

```sh
ssh -i /opt/data/home-remote/ssh/id_ed25519 -o IdentitiesOnly=yes -o BatchMode=yes \
    -o UserKnownHostsFile=/opt/data/home-remote/ssh/known_hosts <user>@<host> status
```

- service-vm, album-vm (Alpine): 위 두 단계만 합니다. `doas`는 1절의 `/opt/data` 준비에만 씁니다.
- dev-vm (Debian, sudo 없음): 위 두 단계만 합니다.
- raspberrypi (Raspbian, 백업 cron과 같은 계정): 위 두 단계만 합니다. 백업 스크립트는 같은 계정으로 실행되므로 sudo가 필요 없습니다. 확인 명령으로 `backup-status`를 실행하면 `=== volume running=0`, `=== restic-immich running=0`, `=== s3-sync running=0` 줄이 나옵니다.
- `backup-status`와 `backup-run`은 `/usr/local/bin/docker-volume-backup.sh`가 있는 호스트(raspberrypi)에서만 동작합니다. 다른 호스트에서는 거부됩니다 (rc 2).

sudoers 줄은 필요 없습니다. runner는 `sudo`나 `doas`를 쓰지 않습니다.

## 4. 배포

Portainer에서 git 스택으로 만듭니다. 저장소 `service-vm`, 브랜치 `deploy`, compose 경로 `docker/home-remote/docker-compose.yaml`, 환경변수는 1절에 맞춥니다. 이미지는 `build: .`로 로컬 빌드하며 watchtower 대상에서 제외(`com.centurylinklabs.watchtower.enable=false`)했습니다. 스택 이름은 `home-remote`여야 합니다. 이 이름의 스택과 `home-remote` 컨테이너는 앱에서 중지·재배포할 수 없습니다 (재시작만 가능).

## 5. 동작 요약

- 조작 전에는 PIN이 필요합니다. 틀린 PIN이 연속 5번이면 15분 잠금이며, 잠금이 반복될 때마다 두 배로 늘어납니다 (최대 24시간). 카운터는 SQLite에 있어 재시작해도 초기화되지 않습니다. 잠금은 모든 기기에 함께 적용되고, PIN 없이 온 요청은 거부만 하고 세지 않습니다.
- 맞는 PIN은 그 브라우저 탭에서만 기억하고, 마지막으로 쓴 뒤 30분이 지나거나 `잠그기`를 누르거나 탭을 닫으면 다시 묻습니다. 서버는 요청마다 PIN을 확인합니다.
- 다른 사이트에서 오는 요청은 `Origin`/`Sec-Fetch-Site`로 막습니다. 사용자 지정 헤더와 JSON 형식을 요구하므로 단순 폼으로는 조작할 수 없습니다. `Host` 헤더가 IP 주소나 `localhost`가 아니면 (DNS 재바인딩) 모든 경로가 403입니다.
- 보호 컨테이너: `portainer`, `portainer_agent`, `tailscale`, `home-remote`는 중지 불가. `home-remote` 자체는 재시작만 가능하며, 재시작으로 끊긴 작업은 앱이 다시 뜰 때 컨테이너 시작 시각으로 확인합니다 (재시작 후 기동이 확인되면 `성공`, 아니면 `중단됨`).
- dev-vm 정리는 dangling 이미지와 빌드 캐시만 대상입니다. 볼륨은 건드리지 않습니다.
- 재배포는 Portainer의 기존 env를 그대로 보냅니다. env가 없는 스택에는 env 키를 보내지 않습니다. 배포 상태가 `1`(완료)이 되어야 성공, `4`(오류)면 실패로 기록합니다.
- 작업 중 앱이 재시작되면 해당 작업은 `중단됨`으로 바뀝니다 (자기 재시작은 위 규칙).
- 알림: 컨테이너 중단·비정상이 `ALERT_GRACE_SECONDS` 이상 이어질 때, 디스크 85% 이상(80% 이하로 내려가면 회복 알림), 백업 실패(앱에서 실행한 백업 포함). 열린 사건당 한 번, 회복 시 한 번 보냅니다.
- 앱에서 컨테이너를 **중지에 성공**하면 그 중지는 알리지 않습니다. 시작·재시작·재배포는 성공해도 알림 기준은 그대로이며, 이후 멈추면 `ALERT_GRACE_SECONDS` 뒤에 알립니다. 실패한 작업은 알림 상태를 바꾸지 않습니다. 시작 시 이미 중지된 컨테이너는 알리지 않습니다.
- `열기` 버튼: 실행 중인 컨테이너가 게시한 TCP 포트마다 `SSH_HOSTS`의 주소로 `http://주소:포트/`에 접속합니다. HTTP 응답이 오면 상태 코드가 무엇이든(200·302·401·403·404·500 등) 주소로 붙습니다. 시간 초과, 연결 거부, HTTP가 아닌 답은 주소가 아니므로 붙지 않습니다. 평문 HTTP 요청에 400이 오거나 연결을 끊거나 재설정해 버리면 같은 주소를 https로 한 번 더 확인해 https 주소로 붙입니다 (portainer_agent 9001). 연결 거부와 시간 초과는 https로 다시 시도하지 않습니다. 자체 서명 인증서는 검증하지 않습니다. 코드가 400 이상이면 버튼에 코드가 작게 붙습니다. 설정은 필요 없고 새 컨테이너도 자동으로 잡힙니다. 포트가 여러 개면 `열기 8320`처럼 번호가 붙습니다. 확인은 백그라운드에서 하므로 조회가 느려지지 않으며, 한 번 실패한 링크는 바로 지우지 않고 세 번 연속 실패할 때 지웁니다. 중지된 컨테이너에는 붙지 않습니다. home-remote 자신도 같은 규칙으로 붙습니다.
- `외부` 버튼: `URL_CHECKS`의 이름이 컨테이너 이름과 정확히 같으면 그 URL로 가는 버튼이 붙습니다 (예: `immich_server=https://photos.example/`). http·https 주소만 링크가 되며, 이름이 맞지 않는 항목은 외부 주소 점검에만 쓰입니다. 외부 주소 점검은 응답이 없거나 5xx면 실패이고, 그 밖의 응답(404 등)은 살아 있는 것으로 봅니다. 실패는 `관리` 탭과 `홈`의 문제 목록에 나타납니다. 이 점검은 ntfy 알림을 보내지 않습니다.
- `바로가기`: 컨테이너가 아닌 LAN 주소(Proxmox, NPM, MinIO 등)는 `app/config.py`의 `SHORTCUTS`에 있으며 환경변수로 받지 않습니다. 응답하는 주소만 보이고, 코드 표시는 `열기`와 같습니다.
- 탭: `홈`(문제 목록, 호스트 4대, 바로가기), `서비스`(VM 필터, 컨테이너 카드), `백업`(백업 상태, 지금 볼륨 백업, MinIO), `관리`(스택 재배포, 외부 주소, dev-vm 정리, 작업 기록). 서비스 카드는 문제 → 정상 → `기타`(주소가 없는 컨테이너) 순서이며, 카드 이름 옆에 VM 이름이 작게 붙습니다(같은 이름이 여러 VM에 있을 때 구분용). 이름을 누르면 시작·재시작·중지·로그 버튼이 펼쳐집니다. 주소 버튼을 눌러도 카드는 접히지 않습니다. 마지막 탭과 VM 필터는 브라우저에 남고, 뒤로가기는 이전 탭으로 갑니다. 10초마다 갱신하지만 펼친 카드·포커스·스크롤은 그대로입니다.
- 문제(빨간 숫자): 호스트 연결 실패, 디스크 85% 이상, unhealthy 컨테이너, 실행 중 확인됐다가 죽은 뒤 앱에서 정지하지 않은 컨테이너, Portainer 연결 실패, 백업 실패, MinIO 실패, 외부 주소 실패. 한 번도 실행을 본 적 없이 멈춘 컨테이너, 앱에서 정지한 컨테이너, 재시작 정책이 `no`(또는 없음)인 컨테이너가 실행을 마치고 종료 코드 0으로 끝나면(일회성 실행) 문제가 아닙니다. 0이 아닌 코드로 끝나면 문제입니다. 알림은 이 규칙과 관계없이 전과 같이 갑니다. 탭의 숫자는 그 탭의 문제 수이고, `홈`은 전체 수입니다.
- 페이지에서 흐리게 보이거나 `오래됨`/`마지막 값`으로 표시된 항목은 최신 값이 아닙니다. 앱에 연결되지 않으면 상단에 경고가 뜹니다.

## 6. 롤백

1. Portainer에서 `home-remote` 스택을 삭제합니다 (이미지와 컨테이너가 함께 제거됨).
2. service-vm에서 `doas rm -r /opt/data/home-remote`로 SQLite 기록과 SSH 키를 지웁니다.
3. 각 호스트에서 `~/.ssh/authorized_keys`의 `home-remote` 줄을 지우고 `~/.local/bin/home-remote-runner.sh`를 삭제합니다.

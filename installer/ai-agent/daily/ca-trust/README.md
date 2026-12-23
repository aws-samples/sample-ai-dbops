# daily/ca-trust/ — SQL Server 사설 CA (빌드 시 OS 신뢰 저장소 등록용)

[FullScan3x F4] adapters.py 는 SQL Server TLS 를 `Encrypt=yes;TrustServerCertificate=no`(체인·호스트명 검증)로
연결하고, CA 번들을 ODBC `ServerCertificate` 로 넣지 않는다(그 옵션은 '인증서 파일 정확 일치'이지 CA 체인
검증이 아니기 때문). 따라서 사설 CA 로 서명된 SQL Server(RDS 사설 CA, 자체 호스팅 등) 인증서를 검증하려면
CA 가 **이미지의 OS 신뢰 저장소**에 설치돼 있어야 한다.

## 사용법
1. 운영자가 승인한 사설 CA(PEM)를 이 디렉터리에 둔다. 예: `daily/ca-trust/private-ca.pem`
2. 빌드 시 지정:
   docker build -f ai-agent/daily/Dockerfile \
       --build-arg WITH_SQLSERVER=true \
       --build-arg TLS_CA_FILE=private-ca.pem \
       -t <repo>:<tag> ai-agent
   → Dockerfile 2.5단계가 `/usr/local/share/ca-certificates/dbops-private-ca.crt` 로 설치 후 `update-ca-certificates` 실행.
3. 빌드 후 실제 SQL Server(Driver 18)로 인증서·호스트명·만료·연결실패 동작을 1회 검증한다.

## 주의
- 공개 CA(예: Amazon RDS 글로벌 번들)로 검증되는 대상만 쓸 경우 TLS_CA_FILE 지정이 불필요하다.
- config 로 런타임 마운트되는 `tls_ca_bundle` 경로는 '신뢰 등록'이 아니다(비루트·읽기전용). 경로 존재가 검증 가능성을 보장하지 않는다.
- TLS 검증 해제(TrustServerCertificate=yes 등)는 해법이 아니다.
- PEM 파일 자체는 비밀이 아니나(공개 인증서), 조직 정책에 따라 커밋 여부를 판단한다. `.gitkeep` 만 두고 빌드 머신에서 주입해도 된다.

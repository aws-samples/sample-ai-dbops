# 네트워크 연결 가이드

EKS 모니터링 클러스터에서 기존 데이터베이스로의 네트워크 연결을 설정하는 방법을 설명합니다.

## 목차

1. [시나리오별 설정 방법](#시나리오별-설정-방법)
2. [시나리오 1: 동일 VPC](#시나리오-1-동일-vpc)
3. [시나리오 2: 다른 VPC (동일 계정)](#시나리오-2-다른-vpc-동일-계정)
4. [시나리오 3: 다른 계정](#시나리오-3-다른-계정)
5. [연결 체크리스트](#연결-체크리스트)
6. [트러블슈팅](#트러블슈팅)

---

## 시나리오별 설정 방법

| 구분 | 필요 작업 | 복잡도 | 비용 |
|------|-----------|--------|------|
| 동일 VPC | 보안 그룹 규칙만 추가 | ⭐ | 없음 |
| 다른 VPC (동일 계정) | VPC Peering 또는 Transit Gateway | ⭐⭐ | 낮음 |
| 다른 계정 | Transit Gateway + RAM 공유 | ⭐⭐⭐ | 중간 |

---

## 시나리오 1: 동일 VPC

EKS 클러스터와 데이터베이스가 **같은 VPC** 에 있는 가장 간단한 경우입니다.

### 필요 작업

보안 그룹 인바운드 규칙만 추가하면 됩니다:

```bash
# security-group-rules.yaml 배포
aws cloudformation deploy \
  --template-file network/security-group-rules.yaml \
  --stack-name db-monitoring-sg-rules \
  --parameter-overrides \
    EksNodeSecurityGroupId=sg-0123456789abcdef0 \
    MySQLSecurityGroupId=sg-aaaaaaaaaaaaa \
    PostgreSQLSecurityGroupId=sg-bbbbbbbbbbbbb
```

### 확인 사항

- ✅ EKS 노드와 DB가 같은 VPC에 있는지 확인
- ✅ 서브넷 간 라우팅은 로컬 라우트로 자동 처리됨
- ✅ NACL(Network ACL)이 해당 포트를 차단하지 않는지 확인

---

## 시나리오 2: 다른 VPC (동일 계정)

EKS와 데이터베이스가 **같은 AWS 계정의 서로 다른 VPC** 에 있는 경우입니다.

### 옵션 A: VPC Peering (권장 - 1:1 연결)

VPC가 2개뿐이면 VPC Peering이 가장 간단합니다.

```bash
# vpc-peering.yaml 배포
aws cloudformation deploy \
  --template-file network/vpc-peering.yaml \
  --stack-name monitoring-vpc-peering \
  --parameter-overrides \
    EksVpcId=vpc-eks12345 \
    EksVpcCidr=10.0.0.0/16 \
    EksRouteTableIds=rtb-eks1,rtb-eks2 \
    DbVpcId=vpc-db67890 \
    DbVpcCidr=10.1.0.0/16 \
    DbRouteTableIds=rtb-db1,rtb-db2
```

**주의사항:**
- VPC CIDR이 겹치면 Peering을 사용할 수 없습니다
- Peering은 전이적(transitive) 라우팅을 지원하지 않습니다
- DB VPC가 여러 개면 각각 별도 Peering이 필요합니다

### 옵션 B: Transit Gateway (다수 VPC 연결)

DB VPC가 3개 이상이거나 향후 확장이 예상되면 Transit Gateway가 효율적입니다.

```bash
# Transit Gateway 생성
aws ec2 create-transit-gateway \
  --description "DB Monitoring TGW" \
  --options "AutoAcceptSharedAttachments=enable,DefaultRouteTableAssociation=enable"

# 각 VPC를 TGW에 연결
aws ec2 create-transit-gateway-vpc-attachment \
  --transit-gateway-id tgw-0123456789abcdef0 \
  --vpc-id vpc-eks12345 \
  --subnet-ids subnet-eks-a subnet-eks-b

aws ec2 create-transit-gateway-vpc-attachment \
  --transit-gateway-id tgw-0123456789abcdef0 \
  --vpc-id vpc-db67890 \
  --subnet-ids subnet-db-a subnet-db-b
```

**Transit Gateway 비용:**
- 시간당 연결 비용: $0.05/hr per attachment
- 데이터 처리 비용: $0.02/GB

---

## 시나리오 3: 다른 계정

데이터베이스가 **별도의 AWS 계정** 에 있는 경우입니다.

### Transit Gateway + RAM (Resource Access Manager) 공유

```bash
# 1. 모니터링 계정에서 Transit Gateway 생성
aws ec2 create-transit-gateway \
  --description "Cross-account DB Monitoring TGW"

# 2. RAM을 통해 DB 계정과 TGW 공유
aws ram create-resource-share \
  --name "monitoring-tgw-share" \
  --resource-arns arn:aws:ec2:ap-northeast-2:111111111111:transit-gateway/tgw-xxx \
  --principals 222222222222  # DB 계정 ID

# 3. DB 계정에서 공유 수락
aws ram accept-resource-share-invitation \
  --resource-share-invitation-arn arn:aws:ram:ap-northeast-2:111111111111:resource-share-invitation/xxx

# 4. DB 계정에서 TGW에 VPC 연결
aws ec2 create-transit-gateway-vpc-attachment \
  --transit-gateway-id tgw-xxx \
  --vpc-id vpc-db-in-other-account \
  --subnet-ids subnet-db-x subnet-db-y
```

### 추가 고려사항

- **DNS 해석**: Route 53 Resolver 규칙을 통한 프라이빗 DNS 공유가 필요할 수 있습니다
- **보안**: 교차 계정 접근 시 보안 팀 승인 필요
- **비용**: Transit Gateway 비용은 모니터링 계정에 청구됨

---

## 연결 체크리스트

배포 전 아래 항목을 모두 확인하세요:

### ✅ DNS 해석 (DNS Resolution)

```bash
# EKS 노드에서 DB 엔드포인트가 해석되는지 확인
kubectl run dns-test --rm -it --image=busybox --restart=Never -- \
  nslookup mydb.cluster-xxx.ap-northeast-2.rds.amazonaws.com
```

- [ ] RDS/ElastiCache 엔드포인트가 프라이빗 IP로 해석됨
- [ ] VPC Peering 사용 시 `enableDnsHostnames`와 `enableDnsSupport`가 활성화됨
- [ ] 교차 계정 시 Route 53 Resolver 규칙 설정됨

### ✅ 라우팅 (Routing)

```bash
# 라우트 테이블에 대상 VPC CIDR이 있는지 확인
aws ec2 describe-route-tables --route-table-ids rtb-xxx \
  --query "RouteTables[].Routes[?DestinationCidrBlock=='10.1.0.0/16']"
```

- [ ] EKS VPC → DB VPC CIDR로의 라우트 존재
- [ ] DB VPC → EKS VPC CIDR로의 응답 라우트 존재
- [ ] VPC Peering / TGW 연결이 Active 상태

### ✅ 보안 그룹 (Security Groups)

```bash
# DB 보안 그룹의 인바운드 규칙 확인
aws ec2 describe-security-groups --group-ids sg-db-xxx \
  --query "SecurityGroups[].IpPermissions[?FromPort==\`3306\`]"
```

- [ ] DB 보안 그룹: EKS 노드 SG로부터 DB 포트 인바운드 허용
- [ ] EKS 노드 보안 그룹: 아웃바운드 All Traffic 허용 (기본값)

### ✅ 네트워크 ACL (NACLs)

```bash
# 서브넷에 연결된 NACL 확인
aws ec2 describe-network-acls --filters "Name=association.subnet-id,Values=subnet-xxx"
```

- [ ] DB 서브넷 NACL: DB 포트 인바운드 ALLOW
- [ ] DB 서브넷 NACL: Ephemeral 포트 (1024-65535) 아웃바운드 ALLOW
- [ ] EKS 서브넷 NACL: DB 포트 아웃바운드 ALLOW
- [ ] EKS 서브넷 NACL: Ephemeral 포트 인바운드 ALLOW

> ⚠️ 기본 NACL은 모든 트래픽을 허용합니다. 커스텀 NACL을 사용 중인 경우에만 확인하세요.

---

## 트러블슈팅

### 연결 타임아웃

```bash
# EKS 노드에서 DB 포트 연결 테스트
kubectl run net-test --rm -it --image=nicolaka/netshoot --restart=Never -- \
  bash -c "nc -zv mydb.cluster-xxx.rds.amazonaws.com 3306 -w 5"
```

| 증상 | 가능한 원인 | 해결 방법 |
|------|------------|-----------|
| Connection timed out | 보안 그룹 또는 라우팅 문제 | 보안 그룹 인바운드 규칙, 라우트 테이블 확인 |
| Name resolution failed | DNS 해석 실패 | VPC DNS 설정, Resolver 규칙 확인 |
| Connection refused | DB 리스닝 안 함 | DB 상태, 포트 바인딩 확인 |
| No route to host | NACL 차단 | NACL Deny 규칙 확인 |

### VPC Peering 상태 확인

```bash
# Peering 연결 상태 확인
aws ec2 describe-vpc-peering-connections \
  --filters "Name=status-code,Values=active" \
  --query "VpcPeeringConnections[].{Id:VpcPeeringConnectionId,Status:Status.Code,Requester:RequesterVpcInfo.VpcId,Accepter:AccepterVpcInfo.VpcId}"
```

### VPC Flow Logs로 디버깅

트래픽이 차단되는 위치를 정확히 파악하려면 VPC Flow Logs를 활성화하세요:

```bash
# REJECT된 트래픽만 필터링
aws logs filter-log-events \
  --log-group-name /vpc/flow-logs \
  --filter-pattern "REJECT" \
  --start-time $(date -d '10 minutes ago' +%s000)
```

---

## 참고 자료

- [VPC Peering 제한 사항](https://docs.aws.amazon.com/vpc/latest/peering/vpc-peering-basics.html#vpc-peering-limitations)
- [Transit Gateway 사용 설명서](https://docs.aws.amazon.com/vpc/latest/tgw/what-is-transit-gateway.html)
- [VPC Flow Logs](https://docs.aws.amazon.com/vpc/latest/userguide/flow-logs.html)
- [보안 그룹 모범 사례](https://docs.aws.amazon.com/vpc/latest/userguide/security-group-rules.html)

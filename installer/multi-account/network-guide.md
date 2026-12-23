# 멀티 계정/멀티 리전 네트워크 연결 가이드

## 개요

DB 모니터링 플랫폼이 여러 AWS 계정과 리전에 걸쳐 있는 데이터베이스를 모니터링하려면,
EKS 클러스터(Hub)에서 각 데이터베이스 엔드포인트로의 **네트워크 연결**이 필요합니다.

> ⚠️ **중요**: DynamoDB는 CloudWatch API를 통해 모니터링하므로 네트워크 연결이 **불필요**합니다.
> RDS, Aurora, ElastiCache만 직접 네트워크 연결이 필요합니다.

---

## 연결 시나리오별 가이드

### 시나리오 1: 같은 계정, 같은 리전, 같은 VPC

가장 단순한 구성입니다. 보안 그룹 설정만 필요합니다.

```
┌─────────────────────────────────────────────┐
│              VPC (10.0.0.0/16)              │
│                                             │
│  ┌──────────────┐    ┌──────────────────┐  │
│  │  EKS Nodes   │───▶│  DB Instance     │  │
│  │  SG: sg-eks  │    │  SG: sg-db       │  │
│  └──────────────┘    └──────────────────┘  │
│                                             │
└─────────────────────────────────────────────┘
```

**설정 방법:**

1. DB 보안 그룹(sg-db)에 인바운드 규칙 추가:
   ```bash
   aws ec2 authorize-security-group-ingress \
     --group-id sg-db \
     --protocol tcp \
     --port 3306 \
     --source-group sg-eks
   ```

2. 포트별 설정:
   - MySQL/Aurora MySQL: 3306
   - PostgreSQL/Aurora PostgreSQL: 5432
   - SQL Server: 1433
   - Redis: 6379

---

### 시나리오 2: 같은 계정, 같은 리전, 다른 VPC

VPC Peering을 사용합니다.

```
┌──────────────────────┐         ┌──────────────────────┐
│  VPC-A (10.0.0.0/16) │         │  VPC-B (10.1.0.0/16) │
│                      │         │                      │
│  ┌──────────────┐    │  VPC    │    ┌──────────────┐  │
│  │  EKS Nodes   │────┼─Peering─┼───▶│  DB Instance │  │
│  │              │    │  pcx-xx │    │              │  │
│  └──────────────┘    │         │    └──────────────┘  │
│                      │         │                      │
└──────────────────────┘         └──────────────────────┘
```

**설정 방법:**

1. VPC Peering 연결 생성:
   ```bash
   # VPC Peering 생성
   aws ec2 create-vpc-peering-connection \
     --vpc-id vpc-eks \
     --peer-vpc-id vpc-db

   # Peering 수락
   aws ec2 accept-vpc-peering-connection \
     --vpc-peering-connection-id pcx-xxxxx
   ```

2. 라우팅 테이블 업데이트 (양방향):
   ```bash
   # EKS VPC → DB VPC
   aws ec2 create-route \
     --route-table-id rtb-eks \
     --destination-cidr-block 10.1.0.0/16 \
     --vpc-peering-connection-id pcx-xxxxx

   # DB VPC → EKS VPC (응답 트래픽용)
   aws ec2 create-route \
     --route-table-id rtb-db \
     --destination-cidr-block 10.0.0.0/16 \
     --vpc-peering-connection-id pcx-xxxxx
   ```

3. 보안 그룹에 CIDR 기반 인바운드 규칙 추가:
   ```bash
   aws ec2 authorize-security-group-ingress \
     --group-id sg-db \
     --protocol tcp \
     --port 3306 \
     --cidr 10.0.0.0/16
   ```

---

### 시나리오 3: 같은 계정, 다른 리전 (Inter-Region)

Inter-Region VPC Peering 또는 Transit Gateway를 사용합니다.

```
┌─ Region: ap-northeast-2 ─┐         ┌─ Region: us-east-1 ──────┐
│                           │         │                           │
│  ┌──────────────┐         │ Inter-  │         ┌──────────────┐  │
│  │  EKS Nodes   │─────────┼─Region──┼────────▶│  DB Instance │  │
│  │              │         │ Peering │         │              │  │
│  └──────────────┘         │         │         └──────────────┘  │
│                           │         │                           │
└───────────────────────────┘         └───────────────────────────┘
```

**설정 방법 (Inter-Region VPC Peering):**

1. 크로스 리전 VPC Peering 생성:
   ```bash
   aws ec2 create-vpc-peering-connection \
     --vpc-id vpc-eks \
     --peer-vpc-id vpc-db \
     --peer-region us-east-1
   ```

2. 대상 리전에서 수락:
   ```bash
   aws ec2 accept-vpc-peering-connection \
     --vpc-peering-connection-id pcx-xxxxx \
     --region us-east-1
   ```

3. 양쪽 라우팅 테이블 업데이트 (시나리오 2와 동일)

**설정 방법 (Transit Gateway Inter-Region Peering):**

대규모 멀티 리전 환경에서는 Transit Gateway를 권장합니다:
```bash
# 각 리전에 Transit Gateway 생성 후 Inter-Region Peering
aws ec2 create-transit-gateway-peering-attachment \
  --transit-gateway-id tgw-apne2 \
  --peer-transit-gateway-id tgw-use1 \
  --peer-region us-east-1
```

> ⚠️ **지연시간 주의**: 리전 간 네트워크 지연이 존재합니다.
> scrape_timeout을 충분히 설정하세요 (권장: 15초 이상).

---

### 시나리오 4: 다른 계정, 같은 리전

Transit Gateway + AWS RAM (Resource Access Manager) 공유를 사용합니다.

```
┌─ Account: 111111111111 ──┐         ┌─ Account: 222222222222 ──┐
│  (Hub Account)            │         │  (Spoke Account)          │
│                           │         │                           │
│  ┌──────────────┐         │ Transit │         ┌──────────────┐  │
│  │  EKS Nodes   │─────────┼─Gateway─┼────────▶│  DB Instance │  │
│  │              │  VPC-A  │ (RAM    │  VPC-B  │              │  │
│  └──────────────┘  attach │ 공유)   │  attach └──────────────┘  │
│                           │         │                           │
└───────────────────────────┘         └───────────────────────────┘
```

**설정 방법:**

1. Hub 계정에서 Transit Gateway 생성:
   ```bash
   aws ec2 create-transit-gateway \
     --description "DB Monitoring TGW" \
     --options AutoAcceptSharedAttachments=enable
   ```

2. AWS RAM으로 Transit Gateway 공유:
   ```bash
   aws ram create-resource-share \
     --name "db-monitoring-tgw-share" \
     --resource-arns arn:aws:ec2:ap-northeast-2:111111111111:transit-gateway/tgw-xxxxx \
     --principals 222222222222
   ```

3. 양쪽 계정에서 VPC Attachment 생성:
   ```bash
   # Hub 계정
   aws ec2 create-transit-gateway-vpc-attachment \
     --transit-gateway-id tgw-xxxxx \
     --vpc-id vpc-eks \
     --subnet-ids subnet-a subnet-b

   # Spoke 계정 (대상 계정에서 실행)
   aws ec2 create-transit-gateway-vpc-attachment \
     --transit-gateway-id tgw-xxxxx \
     --vpc-id vpc-db \
     --subnet-ids subnet-c subnet-d
   ```

4. Transit Gateway 라우팅 테이블 설정:
   ```bash
   # Hub VPC의 라우팅 테이블
   aws ec2 create-route \
     --route-table-id rtb-eks \
     --destination-cidr-block 10.1.0.0/16 \
     --transit-gateway-id tgw-xxxxx

   # Spoke VPC의 라우팅 테이블 (대상 계정에서 실행)
   aws ec2 create-route \
     --route-table-id rtb-db \
     --destination-cidr-block 10.0.0.0/16 \
     --transit-gateway-id tgw-xxxxx
   ```

5. 보안 그룹 설정 (대상 계정에서):
   ```bash
   aws ec2 authorize-security-group-ingress \
     --group-id sg-db \
     --protocol tcp \
     --port 3306 \
     --cidr 10.0.0.0/16 \
     --description "Allow from Hub EKS nodes"
   ```

---

### 시나리오 5: 다른 계정, 다른 리전

Transit Gateway Inter-Region Peering을 사용합니다 (가장 복잡한 구성).

```
┌─ Account 111... / ap-northeast-2 ─┐    ┌─ Account 222... / us-east-1 ─────┐
│                                     │    │                                    │
│  ┌──────────────┐   ┌───────────┐  │    │  ┌───────────┐   ┌──────────────┐ │
│  │  EKS Nodes   │──▶│  TGW-A    │──┼────┼─▶│  TGW-B    │──▶│  DB Instance │ │
│  │              │   │ (ap-ne-2) │  │ IR │  │ (us-e-1)  │   │              │ │
│  └──────────────┘   └───────────┘  │Peer│  └───────────┘   └──────────────┘ │
│                                     │    │                                    │
└─────────────────────────────────────┘    └────────────────────────────────────┘
```

**설정 방법:**

1. 각 리전에 Transit Gateway 생성 (없는 경우)
2. Transit Gateway Inter-Region Peering Attachment 생성:
   ```bash
   # Hub 리전에서 실행
   aws ec2 create-transit-gateway-peering-attachment \
     --transit-gateway-id tgw-apne2 \
     --peer-transit-gateway-id tgw-use1 \
     --peer-account-id 222222222222 \
     --peer-region us-east-1
   ```

3. 대상 리전에서 Peering 수락:
   ```bash
   aws ec2 accept-transit-gateway-peering-attachment \
     --transit-gateway-attachment-id tgw-attach-xxxxx \
     --region us-east-1
   ```

4. 양쪽 Transit Gateway 라우팅 테이블에 정적 경로 추가
5. VPC 라우팅 테이블 및 보안 그룹 설정

> ⚠️ **비용 주의**: Inter-Region 데이터 전송 비용이 발생합니다.
> 메트릭 수집 트래픽은 소량이지만, 리전 간 전송 비용을 고려하세요.

---

### 시나리오 6: DynamoDB (네트워크 불필요)

DynamoDB는 CloudWatch API를 통해 모니터링하므로 VPC/네트워크 연결이 불필요합니다.

```
┌─ Any Account / Any Region ────────────────────────────────┐
│                                                            │
│  ┌──────────────┐    CloudWatch API     ┌──────────────┐  │
│  │  ADOT        │ ──── (HTTPS/443) ───▶ │  CloudWatch  │  │
│  │  Collector   │    (IAM 인증)         │  Service     │  │
│  └──────────────┘                       └──────┬───────┘  │
│                                                 │          │
│                                         ┌──────▼───────┐  │
│                                         │  DynamoDB    │  │
│                                         │  Tables      │  │
│                                         └──────────────┘  │
└────────────────────────────────────────────────────────────┘
```

**필요한 것:**
- IAM 권한만 필요 (sts:AssumeRole → cloudwatch:GetMetricData)
- VPC Endpoint (선택): 프라이빗 서브넷에서 CloudWatch API 호출 시

```bash
# CloudWatch VPC Endpoint 생성 (선택적, 프라이빗 서브넷용)
aws ec2 create-vpc-endpoint \
  --vpc-id vpc-eks \
  --service-name com.amazonaws.ap-northeast-2.monitoring \
  --vpc-endpoint-type Interface \
  --subnet-ids subnet-a subnet-b \
  --security-group-ids sg-vpce
```

---

## 네트워크 연결 체크리스트

각 시나리오에 대해 다음을 확인하세요:

| 항목 | 확인 사항 |
|------|----------|
| ✅ 라우팅 | EKS VPC → DB VPC 경로가 존재하는가? |
| ✅ 보안 그룹 | DB SG에 EKS CIDR/SG 인바운드 규칙이 있는가? |
| ✅ NACL | Network ACL이 트래픽을 차단하지 않는가? |
| ✅ DNS 해석 | EKS에서 DB 엔드포인트 DNS가 해석되는가? |
| ✅ 포트 | DB 포트가 올바르게 열려있는가? |
| ✅ TLS | ElastiCache in-transit encryption 설정 확인 |

---

## 연결 테스트 방법

EKS 클러스터에서 네트워크 연결을 테스트하려면:

```bash
# 테스트 Pod 생성
kubectl run nettest --image=busybox -it --rm --restart=Never -- sh

# DNS 해석 확인
nslookup my-cluster.cluster-xxxxx.ap-northeast-2.rds.amazonaws.com

# TCP 연결 확인
nc -zv my-cluster.cluster-xxxxx.ap-northeast-2.rds.amazonaws.com 3306

# 또는 한 줄로 실행
kubectl run nettest --image=busybox --rm -it --restart=Never -- \
  nc -zv my-cluster.cluster-xxxxx.ap-northeast-2.rds.amazonaws.com 3306
```

---

## 비용 최적화 팁

1. **같은 AZ 사용**: EKS 노드와 DB가 같은 AZ에 있으면 데이터 전송 비용 무료
2. **VPC Endpoint 활용**: CloudWatch, Secrets Manager API 호출에 VPC Endpoint 사용
3. **메트릭 수집 빈도 조정**: 크로스 리전 DB는 scrape_interval을 늘려 비용 절감
4. **Transit Gateway 연결 최소화**: 필요한 VPC만 연결하여 attachment 비용 최적화
5. **PrivateLink 고려**: 특정 서비스에 대해 PrivateLink 사용 검토

---

## 문제 해결 (Troubleshooting)

### Exporter가 메트릭을 수집하지 못하는 경우

1. Pod 로그 확인:
   ```bash
   kubectl logs -l db-instance=<identifier> -n observability
   ```

2. 네트워크 연결 테스트:
   ```bash
   kubectl exec -it <exporter-pod> -n observability -- \
     nc -zv <db-endpoint> <port>
   ```

3. DNS 해석 확인:
   ```bash
   kubectl exec -it <exporter-pod> -n observability -- \
     nslookup <db-endpoint>
   ```

4. 보안 그룹 확인:
   ```bash
   aws ec2 describe-security-groups --group-ids <sg-id> \
     --query 'SecurityGroups[].IpPermissions'
   ```

### 크로스 계정 AssumeRole 실패

1. Trust Policy 확인 (대상 계정):
   ```bash
   aws iam get-role --role-name DBMonitoringTargetRole \
     --query 'Role.AssumeRolePolicyDocument'
   ```

2. Hub Role에 sts:AssumeRole 권한 확인:
   ```bash
   aws iam simulate-principal-policy \
     --policy-source-arn arn:aws:iam::111111111111:role/db-discovery-role \
     --action-names sts:AssumeRole \
     --resource-arns arn:aws:iam::222222222222:role/DBMonitoringTargetRole
   ```

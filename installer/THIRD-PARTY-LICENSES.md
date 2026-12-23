# Third-Party Licenses / 제3자 라이선스

This project deploys and references a number of open-source components as
**container images**. These images are **pulled at deploy time from their
respective public registries** (Docker Hub, Quay, GitHub Container Registry,
Amazon ECR Public, etc.) and are **not bundled, redistributed, or vendored as
source in this repository**. This file documents the provenance and licensing
of those third-party components. PyMySQL is installed on hosts and load
generator containers; it is not a container image. The pinned Python slim
base image contains operating-system components under their own licenses;
we do not modify or redistribute that image in this repository, and the batch
client links only PyMySQL and Python's standard library.

이 프로젝트는 다수의 오픈소스 구성요소를 **컨테이너 이미지**로 배포·참조합니다.
해당 이미지들은 **배포 시점에 각 공개 레지스트리(Docker Hub, Quay, GitHub
Container Registry, Amazon ECR Public 등)에서 pull** 되며, 본 저장소에
**소스로 번들·재배포·벤더링되지 않습니다.** 이 파일은 제3자 구성요소의
출처(provenance)와 라이선스를 문서화합니다. PyMySQL은 이미지가 아니라
배포 호스트와 부하 컨테이너에 설치하는 MIT 라이브러리입니다. digest로 고정한 Python
slim 베이스 이미지의 운영체제 구성요소는 각각 고유한 라이선스가 있으며, 이 저장소에서는
그 이미지를 수정·재배포하지 않습니다. 배치 클라이언트는 Python 표준 라이브러리와 PyMySQL만 사용합니다.

> **Note / 참고**: Container images are pulled at deploy time and are **not
> redistributed in this repository**. The licenses below apply to the upstream
> projects. When redistributing binaries or images of Apache-2.0 components,
> retain their `LICENSE` and `NOTICE` files as required by the Apache License 2.0.
>
> 컨테이너 이미지는 배포 시점에 pull 되며 **본 저장소에서 재배포되지 않습니다.**
> 아래 라이선스는 각 상위(upstream) 프로젝트에 적용됩니다. Apache-2.0 구성요소의
> 바이너리/이미지를 재배포할 경우, Apache License 2.0의 요구사항에 따라 해당
> 프로젝트의 `LICENSE` 및 `NOTICE` 파일을 유지해야 합니다.

---

## Components / 구성요소

| Component / 구성요소 | Image / 이미지 | License / 라이선스 | Project URL / 프로젝트 URL |
|---|---|---|---|
| Python slim load-generator base | `public.ecr.aws/docker/library/python:3.12.12-slim-bookworm` (manifest digest in `workshop-scenarios/load-generator/load-generator.yaml`) | Python PSF; OS packages have their own licenses | https://hub.docker.com/_/python |
| PyMySQL (batch client) | `PyMySQL==1.2.3` (wheel SHA-256 in `scripts/requirements-mysql.txt`) | MIT | https://github.com/PyMySQL/PyMySQL |
| mysqld_exporter | `prom/mysqld-exporter:v0.15.1`, `prometheus/mysqld-exporter:v0.16.0` | Apache-2.0 | https://github.com/prometheus/mysqld_exporter |
| postgres_exporter | `prometheuscommunity/postgres-exporter:v0.15.0` / `:v0.16.0` | Apache-2.0 | https://github.com/prometheus-community/postgres_exporter |
| redis_exporter | `oliver006/redis_exporter:v1.58.0` / `:v1.62.0` | MIT | https://github.com/oliver006/redis_exporter |
| prometheus-mssql-exporter | `awaragi/prometheus-mssql-exporter:0.7.1` | MIT | https://github.com/awaragi/prometheus-mssql-exporter |
| oracledb_exporter | `ghcr.io/iamseth/oracledb_exporter` (if Oracle monitoring is enabled) | MIT | https://github.com/iamseth/oracledb_exporter |
| prometheus | `prom/prometheus:v2.53.0` | Apache-2.0 | https://github.com/prometheus/prometheus |
| configmap-reload | `jimmidyson/configmap-reload:v0.12.0` | Apache-2.0 | https://github.com/jimmidyson/configmap-reload |
| YACE (Yet Another CloudWatch Exporter) | `ghcr.io/nerdswords/yet-another-cloudwatch-exporter:v0.55.0` / `:v0.61.0` | Apache-2.0 | https://github.com/nerdswords/yet-another-cloudwatch-exporter |

---

## License Texts / 라이선스 원문

- **Apache License 2.0**: https://www.apache.org/licenses/LICENSE-2.0
- **MIT License**: https://opensource.org/license/mit

For Apache-2.0 components, the upstream `NOTICE` files (where present) are
available in each project's source repository linked above.

Apache-2.0 구성요소의 경우, 각 상위 프로젝트 저장소(위 링크)에서 `NOTICE`
파일(존재하는 경우)을 확인할 수 있습니다.

---

*This repository itself is licensed under MIT-0 (MIT No Attribution). See the `LICENSE` file.*
*본 저장소 자체는 MIT-0 (MIT No Attribution)로 배포됩니다. `LICENSE` 파일을 참고하세요.*

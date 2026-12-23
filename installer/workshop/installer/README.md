# EKS DB 모니터링 설치 워크샵

CloudFormation으로 CloudFront 설치 콘솔을 만들고, 웹에서 VPC·서브넷·DB를 골라 EKS에 모니터링을 배포하는 실습입니다.

단독 설치 콘솔만 다루는 예전 실습입니다. 공개 워크샵 주소에는 지금 [통합 콘솔 워크샵](https://d31cbprld1nms3.cloudfront.net/)(소스: [`unified-console/workshop/`](../../../unified-console/workshop/README.md))이 게시돼 있고, 이 폴더의 본문은 그 주소에 게시돼 있지 않습니다. 아래 본문은 저장소에서 읽거나 직접 빌드해서 봅니다.

- [준비와 실습 목표](pages/00-start.md)
- [CloudFormation으로 설치 콘솔 만들기](pages/01-cloudformation.md)
- [웹에서 설치할 환경 선택하기](pages/02-wizard.md)
- [검증·배포·결과 확인](pages/03-deploy.md)
- [접속 문제 해결과 정리](pages/04-cleanup.md)

이미지의 빨간 박스는 클릭하거나 확인할 위치입니다. 예시 계정 ID와 주소는 가려져 있습니다. 자신의 계정에서 조회된 값을 선택하세요.

## 웹 페이지 만들기

```bash
python3 -m venv /tmp/installer-workshop-venv
/tmp/installer-workshop-venv/bin/pip install -r workshop/installer/requirements.txt
/tmp/installer-workshop-venv/bin/python workshop/installer/build.py \
  --release-manifest /path/to/published-release/manifest.json
python3 -m http.server 8808 --directory workshop/installer/site
```

브라우저에서 `http://localhost:8808`을 엽니다. 원본은 `pages/`, 주석을 넣은 실제 캡처는 `assets/`, 게시 파일은 `site/`에 있습니다. 원본 캡처와 계정별 배포 상태는 게시하지 않습니다.

## 웹 워크샵 갱신

내용이나 이미지를 고친 뒤 위의 `build.py`를 다시 실행합니다. 게시 계정의 `release-hosting.yaml` 출력값을 사용해 다음 명령을 실행합니다.

```bash
/tmp/installer-workshop-venv/bin/python workshop/installer/publish.py \
  --profile PUBLISHER_PROFILE --expected-account PUBLISHER_ACCOUNT_ID \
  --region ap-northeast-2 \
  --bucket RELEASE_BUCKET --distribution RELEASE_DISTRIBUTION_ID
```

게시 후 출력된 HTTPS 주소에서 문서·이미지 확대·템플릿 다운로드를 확인합니다. 설치 코드까지 바뀌었다면 먼저 새 설치 릴리스를 게시하고 그 `manifest.json`으로 워크샵을 빌드합니다.

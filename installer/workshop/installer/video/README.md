# 설치 안내 영상 제작

`storyboard.json`에 단계·시간·한국어 자막을 작성하고 `render.py`로 1080p MP4를 만든다. 워크샵의 실제 캡처에서 자격 증명·계정 정보가 가려진 이미지를 사용한다. 화면은 실제 캡처의 확대·이동 편집이며, 연속 녹화나 실시간 재배포 영상으로 표현하지 않는다.

필요 도구: FFmpeg, Python Pillow, macOS Apple SD Gothic Neo 글꼴.

```bash
python3 workshop/installer/video/render.py --output /path/to/output
```

MP4에 자막을 직접 넣으므로 별도 자막 설정 없이 볼 수 있다. 수정용 SRT·원고, HTML 재생 화면, 포스터, 챕터와 SHA256 메타데이터도 함께 만든다. 재생 화면은 영상과 같은 폴더에서 연다.

일부 장면만 고친 경우 `--only 3,5,22`처럼 0부터 시작하는 장면 번호를 지정할 수 있다. 지정하지 않은 장면의 기존 MP4가 출력 폴더의 `render/`에 있어야 한다.

게시된 설치 프로그램이나 AWS 리소스를 변경하지 않는다. 영상 원본과 자막은 이 폴더에서 관리하고 최종 MP4는 작업 공간의 artifacts에 저장한다.

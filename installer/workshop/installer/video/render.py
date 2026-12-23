#!/usr/bin/env python3
"""Build a 1080p captioned video from the workshop's real, redacted screenshots."""
import argparse
import concurrent.futures
import html
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
WORKSHOP = HERE.parent
FONT = "/System/Library/Fonts/AppleSDGothicNeo.ttc"
W, H, FPS = 1920, 1080, 30
VIEW = (72, 154, 1776, 704)
NAVY, ORANGE = "#12243b", "#ffad33"


def font(size, bold=False):
    return ImageFont.truetype(FONT, size, index=6 if bold else 0)


def centered(draw, y, text, size, fill, bold=False):
    f = font(size, bold)
    length = draw.textlength(text, font=f)
    if length > W - 150:
        raise ValueError(f"Text too long: {text}")
    draw.text(((W - length) / 2, y), text, font=f, fill=fill)


def canvas(scene, index, total, chapters):
    image = Image.new("RGB", (W, H), "#edf2f8")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, W, 118), fill=NAVY)
    draw.text((66, 15), f"{scene['chapter']:02d}  {chapters[scene['chapter']]}",
              font=font(21, True), fill=ORANGE)
    draw.text((64, 48), scene["title"], font=font(38, True), fill="white")
    draw.text((1748, 51), f"{index+1:02d} / {total:02d}", font=font(26), fill="#b4c7df")
    draw.rectangle((64, 104, W - 64, 109), fill="#375069")
    draw.rectangle((64, 104, 64 + (W - 128) * (index + 1) / total, 109), fill=ORANGE)
    draw.rounded_rectangle((53, 139, 1867, 880), radius=15, fill="#d6e0ec")
    draw.rounded_rectangle((56, 136, 1864, 874), radius=15, fill="white")
    draw.rectangle((0, 904, W, H), fill=NAVY)
    draw.rectangle((0, 904, W, 908), fill=ORANGE)
    draw.text((66, 922), "진행 안내", font=font(20, True), fill=ORANGE)
    lines = scene["caption"].splitlines()
    assert len(lines) <= 2
    for row, text in enumerate(lines):
        centered(draw, 949 + row * 49, text, 36, "white")
    return image


def card(name):
    image = Image.new("RGB", (1776, 704), "white")
    draw = ImageDraw.Draw(image)
    if name in ("intro", "outro"):
        draw.text((80, 55), "EKS DB 모니터링", font=font(60, True), fill=NAVY)
        draw.text((84, 139), "웹 설치 콘솔로 따라 하는 설치 과정", font=font(33), fill="#49627c")
        if name == "intro":
            items = [("01", "콘솔 만들기", "CloudFormation → CloudFront"),
                     ("02", "환경 선택", "VPC · 서브넷 · 기존 DB"),
                     ("03", "검증과 배포", "EKS · Prometheus · Grafana")]
            for i, (num, title, detail) in enumerate(items):
                x = 80 + i * 544
                draw.rounded_rectangle((x, 259, x + 510, 479), radius=18, fill="#edf3fa")
                draw.text((x+28, 280), num, font=font(31, True), fill="#0967b2")
                draw.text((x+28, 332), title, font=font(38, True), fill=NAVY)
                draw.text((x+28, 404), detail, font=font(25), fill="#49627c")
            draw.text((84, 568), "실제 설치 화면 캡처 편집 · 한국어 자막 · 생성 대기 구간 요약",
                      font=font(26), fill="#536c87")
            draw.text((84, 617), "빨간 박스가 클릭하거나 확인할 위치입니다.", font=font(26), fill="#536c87")
        else:
            for i, line in enumerate(["EKS 클러스터  ACTIVE", "선택한 DB의 수집기  Running",
                                      "DB 연결·scrape 오류 없음", "선택한 DB의 최신 지표 수집"]):
                y = 245 + i * 86
                draw.ellipse((87, y+10, 118, y+41), fill="#078351")
                draw.text((145, y), line, font=font(36, True), fill=NAVY)
    elif name in ("cf-wait", "deploy-wait"):
        heading = "스택 전체의 완료 상태를 확인합니다" if name == "cf-wait" else "설치 서버가 순서대로 배포합니다"
        draw.text((90, 72), heading, font=font(48, True), fill=NAVY)
        steps = (["CREATE_IN_PROGRESS", "이벤트 탭에서 생성 진행 확인", "CREATE_COMPLETE → 출력 → ConsoleUrl"]
                 if name == "cf-wait" else ["EKS 클러스터와 노드 준비", "DB 네트워크·AWS 접근 권한 구성",
                                            "Prometheus · Grafana · exporter 설치", "규칙·대시보드·지표 수집 검증"])
        for i, text in enumerate(steps):
            y = 201 + i * 92
            draw.rounded_rectangle((92, y, 1518, y+69), radius=12, fill="#edf3fa")
            draw.text((118, y+13), f"{i+1:02d}   {text}", font=font(32, True), fill=NAVY)
        draw.text((96, 617), "설명 화면 · 실제 생성 대기 시간은 영상에서 생략했습니다.",
                  font=font(26), fill="#536c87")
    elif name == "failure":
        draw.text((60, 40), "작업 상태와 마지막 로그를 함께 읽습니다", font=font(37, True), fill=NAVY)
        for file, y in [("20-failed-job.png", 158), ("21-db-connection-error.png", 428)]:
            screen = Image.open(WORKSHOP / "assets" / file).convert("RGB")
            screen.thumbnail((1656, 240), Image.Resampling.LANCZOS)
            image.paste(screen, (60, y))
    return image


def make_scene(scene, index, total, chapters, scratch):
    base = canvas(scene, index, total, chapters)
    background = scratch / f"{index:02d}-frame.png"
    base.save(background)
    if "card" in scene:
        screen = card(scene["card"])
    else:
        original = Image.open(WORKSHOP / scene["image"]).convert("RGB")
        scale = VIEW[2] / original.width
        if scene.get("fit"):
            scale = min(scale, VIEW[3] / original.height)
        width, height = round(original.width * scale), round(original.height * scale)
        screen = original.resize((width, height), Image.Resampling.LANCZOS)
        if height < VIEW[3] or width < VIEW[2]:
            padded = Image.new("RGB", (VIEW[2], VIEW[3]), "white")
            padded.paste(screen, ((VIEW[2]-width)//2, (VIEW[3]-height)//2))
            screen = padded
    screen_file = scratch / f"{index:02d}-screen.png"
    screen.save(screen_file)
    max_y = screen.height - VIEW[3]
    start, end = scene.get("pan", [0, 0])
    sy, ey = round(max_y * start), round(max_y * end)
    duration = scene["duration"]
    # Pause briefly at both ends; easing keeps a tall screenshot readable.
    travel = max(1, duration-3)
    y = f"{sy}+({ey-sy})*(1-cos(PI*min(1,max(0,(t-1.5)/{travel}))))/2"
    graph = (f"[1:v]crop={VIEW[2]}:{VIEW[3]}:0:'{y}':exact=1[screen];"
             f"[0:v][screen]overlay={VIEW[0]}:{VIEW[1]}:shortest=1,format=yuv420p[v]")
    clip = scratch / f"{index:02d}.mp4"
    ffmpeg_args = ["-hide_banner", "-loglevel", "error", "-y",
                   "-loop", "1", "-framerate", str(FPS), "-i", str(background),
                   "-loop", "1", "-framerate", str(FPS), "-i", str(screen_file),
                   "-filter_complex_threads", "1", "-filter_complex", graph, "-map", "[v]",
                   "-t", str(duration), "-r", str(FPS), "-an", "-c:v", "libx264",
                   "-preset", "veryfast", "-crf", "20", "-threads", "2", "-pix_fmt", "yuv420p",
                   "-movflags", "+faststart", str(clip)]
    subprocess.run(["ffmpeg", *ffmpeg_args], check=True)
    # Representative frame for human QA without re-encoding or changing pixels.
    base.paste(screen.crop((0, round((sy+ey)/2), VIEW[2], round((sy+ey)/2)+VIEW[3])),
               VIEW[:2])
    base.save(scratch / f"{index:02d}-preview.jpg", quality=90)
    print(f"[{index+1:02d}/{total}] {scene['title']}", flush=True)
    return clip


def timestamp(seconds, comma=False):
    hours, remainder = divmod(int(seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{',' if comma else '.'}000"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--only", help="Comma-separated zero-based scene indexes to rerender")
    args = parser.parse_args()
    if not shutil.which("ffmpeg"):
        raise SystemExit("ffmpeg is required")
    data = json.loads((HERE / "storyboard.json").read_text())
    scenes = data["scenes"]
    args.output.mkdir(parents=True, exist_ok=True)
    scratch = args.output / "render"
    scratch.mkdir(exist_ok=True)
    selected = set(map(int, args.only.split(","))) if args.only else set(range(len(scenes)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(make_scene, scene, i, len(scenes), data["chapters"], scratch)
                   for i, scene in enumerate(scenes) if i in selected]
        for future in futures:
            future.result()
    clips = [scratch / f"{i:02d}.mp4" for i in range(len(scenes))]
    assert all(clip.is_file() for clip in clips), "Render missing clips before concatenating"
    concat = scratch / "concat.txt"
    concat.write_text("".join(f"file '{path.as_posix()}'\n" for path in clips))
    chapter_marks, srt, transcript, cursor = [], [], [], 0
    for i, scene in enumerate(scenes):
        if not chapter_marks or chapter_marks[-1]["chapter"] != scene["chapter"]:
            chapter_marks.append({"chapter": scene["chapter"], "start": cursor,
                                  "title": data["chapters"][scene["chapter"]]})
        end = cursor + scene["duration"]
        srt.append(f"{i+1}\n{timestamp(cursor,True)} --> {timestamp(end,True)}\n{scene['caption']}\n")
        transcript.append(f"### {timestamp(cursor)[:8]} — {scene['title']}\n\n{scene['caption']}\n")
        cursor = end
    metadata = scratch / "chapters.txt"
    content = ";FFMETADATA1\ntitle=EKS DB 모니터링 설치 안내\ncomment=실제 설치 화면 캡처 편집 · 한국어 자막\n"
    for i, mark in enumerate(chapter_marks):
        end = chapter_marks[i+1]["start"] if i+1 < len(chapter_marks) else cursor
        content += f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={mark['start']*1000}\nEND={end*1000}\ntitle={mark['title']}\n"
    metadata.write_text(content)
    target = args.output / "installer-walkthrough-ko.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat",
                    "-safe", "0", "-i", str(concat), "-i", str(metadata), "-map", "0:v:0",
                    "-map_metadata", "1", "-map_chapters", "1", "-c", "copy",
                    "-movflags", "+faststart", str(target)], check=True)
    (args.output / "installer-walkthrough-ko.srt").write_text("\n".join(srt))
    (args.output / "transcript.md").write_text("# 설치 안내 영상 자막\n\n" + "\n".join(transcript))
    poster = canvas(scenes[0], 0, len(scenes), data["chapters"])
    poster.paste(card("intro"), VIEW[:2])
    poster.save(args.output / "installer-walkthrough-poster.png")
    manifest = {"title": data["title"], "description": data["description"], "width": W, "height": H,
                "fps": FPS, "duration_seconds": cursor, "scenes": len(scenes), "chapters": chapter_marks,
                "burned_in_subtitles": True, "audio": False, "file": target.name,
                "bytes": target.stat().st_size, "sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
    (args.output / "video.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2)+"\n")
    buttons = "".join(
        f'<button type="button" data-time="{mark["start"]}">'
        f'{mark["start"]//60:02d}:{mark["start"]%60:02d} · {html.escape(mark["title"])}</button>'
        for mark in chapter_marks)
    player = f"""<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>설치 안내 영상</title><style>
body{{margin:0;background:#edf2f8;color:#12243b;font:17px/1.7 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo",sans-serif}}
main{{max-width:1280px;margin:auto;padding:30px 24px}}h1{{margin:0 0 8px;font-size:30px}}
p{{margin:8px 0 20px}}video{{width:100%;aspect-ratio:16/9;display:block;background:#12243b;border-radius:10px}}
nav{{display:flex;gap:10px;flex-wrap:wrap;margin:20px 0}}button,a{{font:inherit}}
button{{border:1px solid #c3d1e1;background:white;color:#17496f;border-radius:7px;padding:8px 13px;cursor:pointer}}
a{{color:#0967b2;margin-right:20px}}small{{color:#5e738b}}
</style><main><h1>EKS DB 모니터링 설치 안내</h1>
<p>4분 52초 · 1080p · 하단 한국어 자막</p>
<video controls playsinline preload="metadata" poster="installer-walkthrough-poster.png">
<source src="installer-walkthrough-ko.mp4" type="video/mp4"></video>
<nav aria-label="영상 장">{buttons}</nav>
<p><a href="installer-walkthrough-ko.mp4" download>MP4 다운로드</a>
<a href="installer-walkthrough-ko.srt" download>자막 SRT 다운로드</a>
<a href="transcript.md">자막 원고</a></p>
<small>실제 설치 화면 캡처를 순서대로 편집한 안내 영상입니다. 자막은 화면에 포함되어 있으며 음성은 없습니다.</small>
<script>const v=document.querySelector('video');document.querySelectorAll('[data-time]').forEach(b=>b.onclick=()=>{{v.currentTime=Number(b.dataset.time);v.play()}});</script>
</main></html>"""
    (args.output / "index.html").write_text(player)
    (args.output / "README.md").write_text(
        "# 설치 안내 영상\n\n1920×1080, 30fps, 4분 52초, 한국어 하단 자막 포함, 음성 없음.\n\n"
        "- `installer-walkthrough-ko.mp4`: 최종 영상\n"
        "- `installer-walkthrough-ko.srt`: 수정 가능한 자막\n"
        "- `index.html`: 재생 및 장별 이동 화면\n"
        "- `transcript.md`: 단계별 자막 원고\n"
        "- `video.json`: 영상 규격·챕터·SHA256\n\n"
        "실제 설치 캡처를 확대·이동하며 편집한 영상입니다. 연속 화면 녹화가 아니며, 생성 대기는 설명 화면으로 요약했습니다.\n")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

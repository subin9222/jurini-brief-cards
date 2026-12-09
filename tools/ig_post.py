"""인스타그램 공식 API로 @byeolil.office에 직접 게시한다 (Metricool 대신, 무료).

사용법:
  python3 tools/ig_post.py check  --token <토큰파일>                      # 연결 확인만 (게시 안 함)
  python3 tools/ig_post.py carousel --token <토큰파일> --date YYYY-MM-DD    # 카드 7장 캐러셀 게시
  python3 tools/ig_post.py reel     --token <토큰파일> --date YYYY-MM-DD    # 릴스 게시
  python3 tools/ig_post.py recent   --token <토큰파일>                      # 최근 게시물 3개 보기
  python3 tools/ig_post.py metrics  --token <토큰파일>                      # 최근 게시물 10개의 좋아요·댓글 수 (METRICS.md 기록용)
  (--dry-run 을 붙이면 컨테이너 준비까지만 하고 게시하지 않는다)

- 토큰은 비공개 저장소 subin9222/jurini-secrets 의 ig_token.txt (절대 이 공개 저장소에 넣지 않는다).
- 게시 직전에 토큰이 가리키는 계정 이름이 반드시 'byeolil.office'인지 확인하고, 아니면 멈춘다.
- 카드 이미지는 이 공개 저장소의 raw.githubusercontent.com 주소를 인스타그램이 직접 가져간다(먼저 push 필요).
- 릴스 영상은 기본값(--upload url)으로 GitHub 주소를 인스타그램이 가져간다.
  공식 '재개 가능 업로드'(--upload resumable, rupload.facebook.com)는 2026-12-09 시험에서 세 방식 모두
  ProcessingFailedError — 문서상 'Facebook Login for Business' 앱 전용이라 지금 토큰으로는 안 됨.
  GitHub Actions(.github/workflows/ig-post.yml)에서 돌린다.
- 릴스는 캡션 첫 줄이 같은 VIDEO 가 이미 있으면 스스로 건너뛴다(중복 방지).
- 캡션: cards/<날짜>/caption.txt (캐러셀), reel_caption.txt (릴스). 해시태그 5개 초과면 멈춘다.
- media_publish 가 오류를 돌려줘도 실제로는 게시되는 경우가 있다(2026-11-24 두 번 발생, 403 code 4 / 2207051).
  그래서 게시 오류가 나면 최근 게시물을 조회해 같은 캡션의 새 게시물이 있으면 '게시 확인'으로 처리하고 그 링크를 출력한다.
  없을 때만 오류로 끝난다(그때 한 번만 재시도).
"""
import argparse
import calendar
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://graph.facebook.com/v26.0"   # v21.0은 2027-01-21 만료(공식 버전표) → 2026-12-08 v26.0으로 올림
IG_USER = "17841443507103115"          # @byeolil.office
EXPECTED = "byeolil.office"   # 계정 아이디: jurini.brief → naeil.corp(2026-12-02) → byeolil.office(주식회사 별일, 2026-12-05 확인)
RAW = "https://raw.githubusercontent.com/subin9222/jurini-brief-cards/main/"
REPO = Path(__file__).resolve().parent.parent


class ApiError(SystemExit):
    """API 오류. 잡지 않으면 예전처럼 메시지를 출력하고 종료한다."""


def call(tok, method, path, params=None):
    params = dict(params or {}); params["access_token"] = tok
    data = urllib.parse.urlencode(params).encode()
    url = f"{API}/{path}" + ("" if method == "POST" else "?" + data.decode())
    req = urllib.request.Request(url, data=data if method == "POST" else None, method=method)
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise ApiError(f"API 오류 {e.code} ({path}): {body[:500]}")


def use_instagram_login(tok):
    """'Instagram 로그인' 방식 토큰(IG로 시작)이면 graph.instagram.com 을 쓴다(Facebook 로그인 토큰은 EAA로 시작).
    같은 계정이라도 앱·API 경로가 달라, Facebook 로그인 경로에서 막힌 릴스 게시가 여기선 될 수 있는지 시험하려고 추가(2026-12-09)."""
    global API, IG_USER
    if not tok.startswith("IG"):
        return
    API = "https://graph.instagram.com/v26.0"
    IG_USER = str(call(tok, "GET", "me", {"fields": "user_id"})["user_id"])
    print("Instagram 로그인 방식 토큰 → graph.instagram.com 사용")


def check_account(tok):
    me = call(tok, "GET", IG_USER, {"fields": "username"})
    if me.get("username") != EXPECTED:
        raise SystemExit(f"멈춤: 토큰이 가리키는 계정이 '{me.get('username')}' 입니다. '{EXPECTED}'가 아니면 게시하지 않습니다.")
    lim = call(tok, "GET", f"{IG_USER}/content_publishing_limit", {"fields": "quota_usage,config"})
    d = (lim.get("data") or [{}])[0]
    print(f"계정 확인: @{EXPECTED} · 24시간 게시 사용량 {d.get('quota_usage')}/{d.get('config', {}).get('quota_total')}")


def read_caption(folder, name):
    text = (folder / name).read_text(encoding="utf-8").strip()
    tags = re.findall(r"(?<!\w)#\w+", text)
    if len(tags) > 5:
        raise SystemExit(f"멈춤: {name}의 해시태그가 {len(tags)}개입니다(인스타 상한 5개).")
    if len(text) > 2200:
        raise SystemExit(f"멈춤: {name}이 {len(text)}자입니다(인스타 상한 2200자).")
    return text


def wait_ready(tok, cid, label, timeout=300):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = call(tok, "GET", cid, {"fields": "status_code,status"})
        code = st.get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            raise SystemExit(f"{label} 준비 실패: {st.get('status')}")
        time.sleep(8)
    raise SystemExit(f"{label} 준비가 {timeout}초 안에 끝나지 않았어요.")


def recent_media(tok, limit=3):
    r = call(tok, "GET", f"{IG_USER}/media", {"fields": "timestamp,media_type,permalink,caption", "limit": limit})
    return r.get("data", [])


def find_published(tok, caption, since, tries=4, wait=10):
    """since(유닉스 시각) 이후에 올라온, 캡션 첫 줄이 같은 게시물을 찾는다. 없으면 None."""
    first = caption.strip().splitlines()[0].strip()
    for i in range(tries):
        time.sleep(wait)
        for m in recent_media(tok, 5):
            ts = calendar.timegm(time.strptime(m["timestamp"][:19], "%Y-%m-%dT%H:%M:%S"))
            cap = (m.get("caption") or "").strip().splitlines()
            if ts >= since - 60 and cap and cap[0].strip() == first:
                return m.get("permalink") or m.get("id")
    return None


def reel_already_posted(tok, caption):
    """캡션 첫 줄이 같은 VIDEO(릴스)가 최근 10개 안에 있으면 링크를 출력하고 True (캐러셀은 무시)."""
    first = caption.strip().splitlines()[0].strip()
    for m in recent_media(tok, 10):
        cap = (m.get("caption") or "").strip().splitlines()
        if m.get("media_type") == "VIDEO" and cap and cap[0].strip() == first:
            print(f"이미 올라간 릴스가 있어 건너뛰어요(중복 방지): {m.get('permalink')}")
            return True
    return False


def spec_copy(src):
    """공식 릴스 규격에 맞춘 임시 사본을 만든다. 화면은 그대로 복사(-c:v copy), 바꾸는 건 포장뿐:
    편집 목록 제거(규격: no edit lists), moov 앞쪽(faststart), 오디오 AAC 128kbps(규격 권장)."""
    out = Path(tempfile.mkdtemp()) / "reel_spec.mp4"
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
           "-use_editlist", "0", "-movflags", "+faststart", str(out)]
    try:
        subprocess.run(cmd, check=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as e:
        print(f"규격 사본을 못 만들어 원본을 그대로 보내요({e}).")
        return Path(src)
    return out


def upload_file(tok, uri, path, file_url=None):
    """재개 가능 업로드: 영상 바이트(또는 file_url)를 rupload.facebook.com 으로 보낸다(공식 문서 방식)."""
    if file_url:
        cfg = f'header = "Authorization: OAuth {tok}"\nheader = "file_url: {file_url}"\n'
        p = subprocess.run(["curl", "-sS", "-X", "POST", "--max-time", "600", "-K", "-", "-w", "\n%{http_code}", uri],
                           input=cfg, capture_output=True, text=True)
        body, _, code = p.stdout.rpartition("\n")
        if p.returncode != 0 or code != "200":
            raise ApiError(f"영상 업로드(file_url) 오류 {code}: {(body or p.stderr)[:500]}")
        print(f"영상 업로드(file_url) 응답: {body[:200]}")
        return
    size = Path(path).stat().st_size
    # 공식 문서 예시와 똑같이 curl --data-binary 로 보낸다. 토큰은 명령줄이 아니라 표준입력 설정으로 넘긴다.
    cfg = (f'header = "Authorization: OAuth {tok}"\nheader = "offset: 0"\nheader = "file_size: {size}"\n'
           f'header = "Content-Type: application/octet-stream"\n')
    p = subprocess.run(["curl", "-sS", "-X", "POST", "--max-time", "600", "-K", "-", "--data-binary", f"@{path}",
                        "-w", "\n%{http_code}", uri], input=cfg, capture_output=True, text=True)
    body, _, code = p.stdout.rpartition("\n")
    if p.returncode != 0 or code != "200":
        raise ApiError(f"영상 업로드 오류 {code}: {(body or p.stderr)[:500]}")
    try:
        res = json.loads(body)
    except ValueError:
        raise ApiError(f"영상 업로드 응답을 읽지 못했어요: {body[:300]}")
    if not res.get("success"):
        raise ApiError(f"영상 업로드 실패: {res}")
    print(f"영상 업로드 완료({size / 1e6:.1f}MB)")


def publish(tok, cid, dry, caption):
    if dry:
        print(f"[dry-run] 컨테이너 {cid} 준비 완료 — 게시하지 않음")
        return None
    started = time.time()
    try:
        res = call(tok, "POST", f"{IG_USER}/media_publish", {"creation_id": cid})
    except ApiError as e:
        print(f"게시 요청이 오류를 돌려줬어요: {e}")
        print("실제로 올라갔는지 최근 게시물을 확인할게요…")
        link = find_published(tok, caption, started)
        if link:
            print(f"게시 확인(오류가 났지만 실제로 올라갔어요 — 재시도하지 마세요): {link}")
            return link
        raise ApiError(f"{e}\n→ 최근 게시물에 없어요. 실제로 게시되지 않았으니 한 번만 재시도해도 돼요.")
    mid = res["id"]
    link = call(tok, "GET", mid, {"fields": "permalink"}).get("permalink", "")
    print(f"게시 완료: {link or mid}")
    return link


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["check", "recent", "metrics", "carousel", "reel"])
    ap.add_argument("--token", required=True)
    ap.add_argument("--date")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-duplicate", action="store_true")  # 운영자가 명시적으로 원할 때만(시험 게시 등)
    ap.add_argument("--upload", choices=["resumable", "resumable-original", "resumable-url", "url"], default="url")  # 릴스 영상 전송 방식
    ap.add_argument("--max-items", type=int, default=20)  # 실제로 15~17장 캐러셀이 API로 게시됨(12/3·12/5·12/7·12/9) → 기본 20
    a = ap.parse_args()
    tok = Path(a.token).read_text().strip()
    use_instagram_login(tok)
    check_account(tok)
    if a.action == "check":
        return
    if a.action == "recent":
        for m in recent_media(tok, 3):
            print(m["timestamp"], m["media_type"], m.get("permalink"), (m.get("caption") or "")[:40].replace("\n", " "))
        return
    if a.action == "metrics":  # 좋아요·댓글만 (공유·저장·도달은 앱 권한이 없어 API로 못 가져옴)
        r = call(tok, "GET", f"{IG_USER}/media", {"fields": "timestamp,media_product_type,like_count,comments_count,permalink,caption", "limit": 10})
        for m in r.get("data", []):
            print(m["timestamp"], m.get("media_product_type"), f"좋아요 {m.get('like_count')} 댓글 {m.get('comments_count')}",
                  m.get("permalink"), (m.get("caption") or "")[:30].replace("\n", " "))
        return
    if not a.date:
        raise SystemExit("--date YYYY-MM-DD 가 필요해요")
    folder = REPO / "cards" / a.date
    base = RAW + f"cards/{a.date}/"

    if a.action == "carousel":
        cards = sorted(folder.glob("card_*.jpg"))
        if not 2 <= len(cards) <= a.max_items:
            raise SystemExit(f"카드가 {len(cards)}장이에요(2~{a.max_items}장 필요).")
        caption = read_caption(folder, "caption.txt")
        children = []
        for c in cards:
            r = call(tok, "POST", f"{IG_USER}/media", {"image_url": base + c.name, "is_carousel_item": "true"})
            children.append(r["id"])
        for cid in children:
            wait_ready(tok, cid, "카드 이미지")
        parent = call(tok, "POST", f"{IG_USER}/media", {"media_type": "CAROUSEL", "children": ",".join(children),
                                                        "caption": caption})["id"]
        wait_ready(tok, parent, "캐러셀")
        publish(tok, parent, a.dry_run, caption)

    elif a.action == "reel":
        if not (folder / "reel.mp4").exists():
            raise SystemExit("reel.mp4 가 없어요.")
        caption = read_caption(folder, "reel_caption.txt")
        if a.allow_duplicate:
            print("중복 방지를 끄고 진행해요(운영자 요청).")
        elif reel_already_posted(tok, caption):
            return
        params = {"media_type": "REELS", "caption": caption, "share_to_feed": "true", "thumb_offset": "1500"}
        if a.upload == "url":   # 예전 방식: 인스타그램이 GitHub 주소에서 직접 가져감
            r = call(tok, "POST", f"{IG_USER}/media", dict(params, video_url=base + "reel.mp4"))
        else:                   # 공식 재개 가능 업로드: 영상 파일을 직접 보냄(rupload.facebook.com)
            r = call(tok, "POST", f"{IG_USER}/media", dict(params, upload_type="resumable"))
            if a.upload == "resumable-url":   # rupload 에 파일 대신 공개 주소를 알려 줌(file_url 헤더)
                upload_file(tok, r["uri"], None, file_url=base + "reel.mp4")
            else:
                video = folder / "reel.mp4" if a.upload == "resumable-original" else spec_copy(folder / "reel.mp4")
                upload_file(tok, r["uri"], video)
        wait_ready(tok, r["id"], "릴스", timeout=420)
        publish(tok, r["id"], a.dry_run, caption)


if __name__ == "__main__":
    main()

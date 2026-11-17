"""영상 분석 사이드카 (포트 8003) — Python 3.10 venv 구동.

업로드된 운동 영상을 받아 원본 파이프라인(pose_pipeline.analyze_video:
YOLO 크롭 + MediaPipe + 모델/룰 + 이벤트 점수)으로 분석하고,
프론트(FeedbackDetail)가 쓰는 JSON(점수·카테고리·오류별 스크린샷)을 반환한다.

실행:  .venv310/Scripts/python.exe -m uvicorn video_service:app --port 8003
"""
import os
import base64
import bisect
import logging
import warnings

warnings.filterwarnings("ignore")

import cv2
import numpy as np
from fastapi import FastAPI
from pydantic import BaseModel
from PIL import Image, ImageDraw

import pose_pipeline as pp
from app.database import SessionLocal, engine
from app.models.form_judgment import FormJudgment
from app.services import claude_ai
from app.services.claude_ai import ClaudeError
from app.services.form_judgments import find_judgment, save_judgment, video_fingerprint

logger = logging.getLogger(__name__)

# 메인 백엔드보다 사이드카가 먼저 떠도 판정 저장 테이블이 있도록 한다.
FormJudgment.__table__.create(bind=engine, checkfirst=True)

app = FastAPI()

# 속도 위해 frame_skip 상향(원본 기본 3 → 4). YOLO 캐싱과 함께 분석 시간 단축.
FRAME_SKIP = 4
YOLO_CONF = 0.5
PENALTY = 25.0
MIN_DUR = 1.0
# 채점 기준의 '뚜렷이 교정할 문제가 있음' 구간(60~74) 상단.
FLAGGED_AXIS_MAX_SCORE = 74


class AnalyzeReq(BaseModel):
    video_path: str       # 같은 PC의 임시 영상 경로 (메인 백엔드가 저장 후 전달)
    exercise_type: str
    job_id: str = ""      # 진행률 폴링용 (프론트가 생성)


# 진행률 저장소 {job_id: 0.0~1.0}. 분석 중 프레임 콜백이 갱신, /progress가 읽는다.
_PROGRESS = {}


@app.get("/progress")
def progress(job_id: str):
    return {"percent": round(_PROGRESS.get(job_id, 0.0) * 100)}


@app.on_event("startup")
def _warmup():
    # YOLO를 미리 로드해 '첫 분석'의 콜드스타트(~10초)를 제거한다.
    try:
        pp.load_yolo_model()
        print("[video_service] YOLO 예열 완료")
    except Exception as e:
        print("[video_service] YOLO 예열 실패:", e)


@app.get("/health")
def health():
    return {"status": "ok"}


def _nearest_lm_frame(keys, idx):
    if not keys:
        return None
    pos = bisect.bisect_left(keys, idx)
    if pos == 0:
        return keys[0]
    if pos >= len(keys):
        return keys[-1]
    before, after = keys[pos - 1], keys[pos]
    return before if (idx - before) <= (after - idx) else after


def _render_error_screenshot(video_path, result, key):
    """해당 오류의 '가장 오래 지속된' 이벤트 시작 프레임을 뽑아 빨간 원+라벨을 그려 base64로."""
    groups = result["event_groups"].get(key, [])
    if not groups:
        return None
    ev = max(groups, key=lambda e: e.get("duration_sec", 0.0))
    frame_idx = int(ev["start_frame"])

    lbf = result.get("landmarks_by_frame", {})
    lm_frame = _nearest_lm_frame(sorted(lbf.keys()), frame_idx)
    lm_data = lbf.get(lm_frame) if lm_frame is not None else None

    cap = cv2.VideoCapture(video_path)
    cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
    ret, frame = cap.read()
    cap.release()
    if not ret:
        return None

    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    h, w = rgb.shape[:2]
    img = Image.fromarray(rgb)
    draw = ImageDraw.Draw(img, "RGBA")
    radius = max(22, min(w, h) // 18)

    if lm_data:
        landmarks = lm_data["landmarks"]
        bbox = lm_data["crop_bbox"]
        pts = []
        for li in pp.ERROR_BODY_PARTS.get(key, []):
            p = pp._landmark_to_pixel(landmarks, bbox, li)
            if p is not None:
                pts.append(p)
        # spine_neutral 류는 선으로, 나머지는 속 빈 빨간 링 (부위가 보이게)
        if key in ("spine_neutral", "lean_back") and len(pts) >= 4:
            sx = (pts[0][0] + pts[1][0]) // 2; sy = (pts[0][1] + pts[1][1]) // 2
            hx = (pts[2][0] + pts[3][0]) // 2; hy = (pts[2][1] + pts[3][1]) // 2
            draw.line([(sx, sy), (hx, hy)], fill=(255, 60, 60, 255), width=max(4, h // 140))
            for px, py in [(sx, sy), (hx, hy)]:
                draw.ellipse([px - radius // 2, py - radius // 2, px + radius // 2, py + radius // 2],
                             outline=(255, 60, 60, 255), width=4)
        else:
            for px, py in pts:
                draw.ellipse([px - radius, py - radius, px + radius, py + radius],
                             outline=(255, 60, 60, 255), width=5)

    # (상단 중앙 노란 라벨은 제거 — 문제 부위는 빨간 마커로만 표시하고,
    #  텍스트 피드백은 프론트 결과 화면의 진단 카드에서 보여준다.)

    bgr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
    ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 88])
    if not ok:
        return None
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode()


def _sample_keyframes(video_path, n=4, max_side=768):
    """영상에서 균등 간격 대표 프레임 n장을 JPEG 바이트로 추출 (Claude 판정용)."""
    frames = []
    cap = cv2.VideoCapture(video_path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    if total > 0:
        for i in range(n):
            idx = int(total * (i + 0.5) / n)
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ret, frame = cap.read()
            if not ret:
                continue
            h, w = frame.shape[:2]
            scale = max_side / max(h, w)
            if scale < 1:
                frame = cv2.resize(frame, (int(w * scale), int(h * scale)))
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
            if ok:
                frames.append(buf.tobytes())
    cap.release()
    return frames


def _score_caps(significant):
    """센서가 유의미한 오류를 감지한 축의 점수 상한. 같은 오류가 잡힌 영상에 후한 점수가 나가는 것을 막는다.
    오류가 감지되지 않은 축에는 하한을 두지 않는다. 센서가 못 보는 문제를 Claude 가 잡을 수 있어야 한다."""
    flagged = {pp.ERROR_CATEGORY_MAP.get(key) for key in significant}
    return {axis: FLAGGED_AXIS_MAX_SCORE for axis in pp.CATEGORY_ORDER if axis in flagged}


def _judge_with_claude(req, result, score_caps):
    """Claude 의 5축 판정. 쓸 수 없거나 실패하면 None → 로컬 판정을 그대로 쓴다."""
    if not claude_ai.is_available():
        return None

    fingerprint = video_fingerprint(req.video_path)
    with SessionLocal() as db:
        # 같은 영상을 다시 올렸을 때 점수가 달라지지 않도록 이전 판정을 재사용한다.
        previous = find_judgment(db, fingerprint, req.exercise_type)
        if previous:
            return previous
        try:
            judgment = claude_ai.claude_form_judge(
                exercise=req.exercise_type,
                angle_summary=_build_angle_summary(result),
                score_caps=score_caps,
                keyframes=_sample_keyframes(req.video_path),
            )
        except ClaudeError as exc:
            logger.warning("Claude 폼체크 판정 실패, 로컬 판정 사용: %s", exc)
            return None
        save_judgment(db, fingerprint, req.exercise_type, judgment)
        return judgment


def _build_angle_summary(result):
    """MediaPipe 분석 결과를 Claude 판정용 텍스트 요약으로 변환.

    규칙 기반 점수는 넣지 않는다(감점 공식이 거칠어 앵커로 부적합). 사실 신호(반복 수·감지
    이벤트)만 주고, 센서가 오류를 잡은 축에는 _score_caps 로 상한만 건다.
    """
    lines = [
        f"- 반복 횟수: {result.get('rep_count', 0)}회, 분석 프레임: {result.get('analyzed_frames', 0)}",
    ]
    events = result.get("event_groups", {})
    if events:
        for key, evs in events.items():
            dur = sum(e.get("duration_sec", 0.0) for e in evs)
            msg = pp.FEEDBACK_MESSAGES.get(key, key)
            lines.append(f"- 감지 이벤트 [{key}] 누적 {dur:.1f}초: {msg}")
    else:
        lines.append("- 감지된 오류 이벤트 없음")
    return "\n".join(lines)


def _build_cat_details(cat_scores, event_groups):
    """카테고리별 한 줄 피드백 — 90점 이상은 칭찬, 아니면 가장 두드러진 오류 멘트/힌트."""
    cat_to_errors = {}
    for k in event_groups:
        c = pp.ERROR_CATEGORY_MAP.get(k)
        if c:
            cat_to_errors.setdefault(c, []).append(k)
    details = {}
    for cat in pp.CATEGORY_ORDER:
        sc = cat_scores.get(cat, 100.0)
        if sc >= 90:
            details[cat] = pp.CATEGORY_PRAISE.get(cat, "좋습니다.")
        else:
            errs = cat_to_errors.get(cat, [])
            if errs:
                worst = max(errs, key=lambda k: sum(e["duration_sec"] for e in event_groups.get(k, [])))
                details[cat] = pp.FEEDBACK_MESSAGES.get(worst, pp.CATEGORY_HINTS.get(cat, ""))
            else:
                details[cat] = pp.CATEGORY_HINTS.get(cat, "")
    return details


@app.post("/analyze_video")
def analyze_video_ep(req: AnalyzeReq):
    if req.exercise_type not in pp.EXERCISE_PIPELINES:
        return {"exercise_supported": False, "exercise_match": True}

    def _cb(current, total):
        if req.job_id:
            _PROGRESS[req.job_id] = min(current / max(total, 1), 0.99)

    try:
        result = pp.analyze_video(
            req.video_path, req.exercise_type,
            frame_skip=FRAME_SKIP, yolo_conf=YOLO_CONF, progress_cb=_cb,
        )
        if req.job_id:
            _PROGRESS[req.job_id] = 1.0
    finally:
        # 폴링이 100%를 한 번 받도록 약간의 여지 후 정리는 프론트가 응답받으면 끝나므로 즉시 pop
        pass

    # 운동-종류 불일치(예: 벤치에 스쿼트 영상) → 점수 대신 '불일치' 안내
    if not result.get("exercise_match", True):
        _PROGRESS.pop(req.job_id, None)
        return {"exercise_match": False, "exercise_supported": True}

    score, significant, _filtered = pp.compute_score_from_events(
        result["event_groups"], PENALTY, MIN_DUR, result
    )
    cat_scores = pp.compute_category_scores(result["event_groups"], significant, result, PENALTY)
    overall, top_pct = pp.build_overall_review(
        req.exercise_type, score, result["rep_count"], cat_scores, significant, result["event_groups"]
    )
    cat_details = _build_cat_details(cat_scores, result["event_groups"])

    score_caps = _score_caps(significant)
    claude_judged = _judge_with_claude(req, result, score_caps)
    if claude_judged:
        cat_scores = {
            k: min(float(claude_judged["cat_scores"].get(k, cat_scores.get(k, 0))), score_caps.get(k, 100.0))
            for k in pp.CATEGORY_ORDER
        }
        cat_details = {
            k: claude_judged["cat_details"].get(k, cat_details.get(k, ""))
            for k in pp.CATEGORY_ORDER
        }
        overall = claude_judged["overall"]
        # 총점·상위% 를 Claude 축 점수와 일관되게 재산출
        score = sum(cat_scores.values()) / len(cat_scores)
        _, top_pct = pp.build_overall_review(
            req.exercise_type, score, result["rep_count"], cat_scores, significant, result["event_groups"]
        )
        print(f"[video_service] Claude 판정 적용 (총점 {score:.0f})")

    # 유의미 오류의 카테고리별 대표 스크린샷
    error_frames = {}
    for key in significant:
        cat = pp.ERROR_CATEGORY_MAP.get(key)
        if not cat or cat in error_frames:
            continue
        shot = _render_error_screenshot(req.video_path, result, key)
        if shot:
            error_frames[cat] = {"image": shot, "error_key": key}

    _PROGRESS.pop(req.job_id, None)
    return {
        "score": int(round(score)),
        "exercise_match": True,
        "exercise_supported": True,
        "approx": False,
        "rep_count": int(result["rep_count"]),
        "top_pct": top_pct,
        "overall": overall,
        "cat_scores": {k: int(round(v)) for k, v in cat_scores.items()},
        "cat_details": cat_details,
        "error_frames": error_frames,
        "analyzed_frames": int(result["analyzed_frames"]),
    }

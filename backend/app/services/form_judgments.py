import hashlib
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.form_judgment import FormJudgment

_HASH_CHUNK_BYTES = 1024 * 1024


def video_fingerprint(video_path: str) -> str:
    digest = hashlib.sha256()
    with open(video_path, "rb") as f:
        while chunk := f.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def find_judgment(db: Session, fingerprint: str, exercise_type: str) -> Optional[dict]:
    row = (
        db.query(FormJudgment)
        .filter(FormJudgment.video_sha256 == fingerprint, FormJudgment.exercise_type == exercise_type)
        .first()
    )
    return row.judgment if row else None


def save_judgment(db: Session, fingerprint: str, exercise_type: str, judgment: dict) -> None:
    db.add(FormJudgment(video_sha256=fingerprint, exercise_type=exercise_type, judgment=judgment))
    try:
        db.commit()
    except IntegrityError:
        # 같은 영상이 동시에 분석돼 다른 요청이 먼저 저장했다.
        db.rollback()

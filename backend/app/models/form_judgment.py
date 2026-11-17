from datetime import datetime

from sqlalchemy import JSON, Column, DateTime, Integer, String, UniqueConstraint

from app.database import Base


class FormJudgment(Base):
    """영상 1개에 대한 Claude 폼체크 판정.

    같은 영상이라도 호출마다 점수가 조금씩 달라질 수 있어, 영상 내용의 해시로 판정을 보관하고
    같은 영상·같은 운동이 다시 올라오면 그대로 돌려준다. 영상이나 사용자 정보는 담지 않는다.
    """
    __tablename__ = "form_judgments"
    __table_args__ = (UniqueConstraint("video_sha256", "exercise_type"),)

    id = Column(Integer, primary_key=True)
    video_sha256 = Column(String(64), index=True, nullable=False)
    exercise_type = Column(String, nullable=False)
    judgment = Column(JSON, nullable=False)  # {"cat_scores", "cat_details", "overall"} — 상한 적용 전 원본
    created_at = Column(DateTime, default=datetime.now)

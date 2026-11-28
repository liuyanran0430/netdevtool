from datetime import datetime
from enum import Enum

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.device import DeviceType

__all__ = [
    "CandidateStatus",
    "SupplementCandidate",
    "Supplement",
]

class CandidateStatus(str, Enum):
    """生成候选状态。pending=待处理, processing=处理中, successed=成功, failed=失败。"""
    pending = "pending"
    processing = "processing"
    successed = "successed"
    failed = "failed"


class SupplementCandidate(Base):
    """生成候选表：审核页面生成候选，得到目标厂商命令段。"""

    __tablename__ = "supplement_candidates"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    review_item_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("review_items.id"),
        nullable=False,
        index=True,
        comment="来源审核条目 review_items.id",
    )
    request_json: Mapped[str | None] = mapped_column(
        MEDIUMTEXT,
        nullable=True,
        comment="两步生成的提示词与 RAG 检索上下文，便于回放",
    )
    response_json: Mapped[str | None] = mapped_column(
        MEDIUMTEXT,
        nullable=True,
        comment="模型原始返回（含失败原因），便于回放",
    )
    status: Mapped[CandidateStatus] = mapped_column(
        SAEnum(
            CandidateStatus,
            name="candidate_status",
            values_callable=lambda enum: [item.value for item in enum],
        ),
        nullable=False,
        default=CandidateStatus.pending,
        server_default=CandidateStatus.pending.value,
        index=True,
        comment="状态：pending=待处理, processing=处理中, successed=成功, failed=失败",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

class Supplement(Base):
    """补充知识库表"""

    __tablename__ = "supplements"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
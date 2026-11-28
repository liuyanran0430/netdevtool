"""ORM 模型：表结构、约束、索引。

新增模型时继承 Base，并在 app/repositories 中提供对应仓储。
"""

from app.database import Base
from app.models.ai_run import AiRun, AiRunKind, AiRunStatus
from app.models.chat import (
    ChatMessage,
    ChatMessageCitation,
    ChatMessageFeedback,
    ChatMessageRole,
    ChatMessageStatus,
    ChatQuestionMode,
    ChatSession,
)
from app.models.device import Device, DeviceType
from app.models.gap import (
    CandidateStatus,
    Supplement,
    SupplementCandidate,
)
from app.models.knowledge import (
    KnowledgeBase,
    KnowledgeBaseChunkingMode,
    KnowledgeBaseIndexingMode,
    KnowledgeBaseRetrievalMode,
    KnowledgeBaseType,
    KnowledgeDocument,
    KnowledgeDocumentFileType,
    KnowledgeDocumentStage,
    KnowledgeDocumentStatus,
)
from app.models.review import (
    ReviewDecision,
    ReviewItem,
    ReviewItemType,
    ReviewStatus,
)
from app.models.translation import TranslationTask, TranslationTaskStatus
from app.models.user import User, UserStatus

__all__ = [
    "AiRun",
    "AiRunKind",
    "AiRunStatus",
    "Base",
    "ChatMessage",
    "ChatMessageCitation",
    "ChatMessageFeedback",
    "ChatMessageRole",
    "ChatMessageStatus",
    "ChatQuestionMode",
    "ChatSession",
    "Device",
    "DeviceType",
    "KnowledgeBase",
    "KnowledgeBaseType",
    "KnowledgeDocument",
    "KnowledgeDocumentFileType",
    "KnowledgeDocumentStatus",
    "KnowledgeDocumentStage",
    "CandidateStatus",
    "Supplement",
    "SupplementCandidate",
    "KnowledgeBaseChunkingMode",
    "KnowledgeBaseIndexingMode",
    "KnowledgeBaseRetrievalMode",
    "ReviewDecision",
    "ReviewItem",
    "ReviewItemType",
    "ReviewStatus",
    "SupplementCandidate",
    "SupplementCandidateStatus",
    "TranslationTask",
    "TranslationTaskStatus",
    "User",
    "UserStatus",
]

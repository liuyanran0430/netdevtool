"""命令审核路由：条目查询 + 生成候选 + 处置 + 审核记录。"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.database import get_db
from app.models import ReviewStatus, User
from app.schemas import (
    CandidateGenerateIn,
    ReviewDecisionIn,
    ReviewDecisionOut,
    ReviewDecisionsPageOut,
    ReviewItemOut,
    ReviewItemsPageOut,
)
from app.services import candidate_service, review_item_service

router = APIRouter(prefix="/review", tags=["review"])


@router.get(
    "/decisions",
    response_model=ReviewDecisionsPageOut,
    summary="分页读取审核处置留痕（审核记录），按处置时间倒序",
)
def list_review_decisions(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    action: str | None = Query(None, description="accepted/rejected，缺省为全部"),
    keyword: str | None = Query(None, description="匹配条目源命令文本"),
) -> ReviewDecisionsPageOut:
    if action:
        try:
            ReviewStatus(action)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"无效的处置状态：{action}") from exc
    return review_item_service.list_decision_history(
        db,
        user_id=user.id,
        action=action,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


@router.get("/items", response_model=ReviewItemsPageOut, summary="分页读取待审核条目")
def list_review_items(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    target_vendor: str | None = Query(None),
    target_model: str | None = Query(None),
    item_type: str | None = Query(None),
) -> ReviewItemsPageOut:
    return review_item_service.list_items_page(
        db,
        user_id=user.id,
        page=page,
        page_size=page_size,
        target_vendor=target_vendor,
        target_model=target_model,
        item_type=item_type,
    )


@router.get("/items/{item_hash}", response_model=ReviewItemOut, summary="读取单个审核条目")
def get_review_item(
    item_hash: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ReviewItemOut:
    item = review_item_service.get_item(db, user_id=user.id, item_hash=item_hash)
    if item is None:
        raise HTTPException(status_code=404, detail="审核条目不存在")
    return item


@router.post(
    "/items/{item_hash}/decision",
    response_model=ReviewDecisionOut,
    summary="处置审核条目（采纳/拒绝），返回处置后的条目与全局统计",
)
def decide_review_item(
    item_hash: str,
    payload: ReviewDecisionIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ReviewDecisionOut:
    try:
        return review_item_service.decide_item(
            db,
            user_id=user.id,
            item_hash=item_hash,
            action=payload.action,
            source_text=payload.source_text,
            target_text=payload.target_text,
            candidate_id=payload.candidate_id,
            accepted_by=user.username,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post(
    "/items/{item_hash}/revoke",
    response_model=ReviewItemOut,
    summary="撤销审核处置：删除处置留痕、条目回到待审列表，并回滚采纳产生的知识库变更",
)
def revoke_decision(
    item_hash: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ReviewItemOut:
    try:
        return review_item_service.revoke_decision(db, user_id=user.id, item_hash=item_hash)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post(
    "/items/{item_hash}/candidate",
    response_model=ReviewItemOut,
    summary="生成目标厂商候选命令段；可携带页面最新源命令先落库，返回回写后的条目",
)
def generate_candidate(
    item_hash: str,
    payload: CandidateGenerateIn | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ReviewItemOut:
    try:
        candidate_service.generate_candidate(
            db,
            user_id=user.id,
            item_hash=item_hash,
            source_text=payload.source_text if payload else None,
        )
    except candidate_service.CandidateGenerationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    item = review_item_service.get_item(db, user_id=user.id, item_hash=item_hash)
    if item is None:
        raise HTTPException(status_code=404, detail="审核条目不存在")
    return item

"""命令审核路由：条目查询 + 生成候选，处置动作暂未实现。"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.database import get_db
from app.models import User
from app.schemas import (
    ReviewItemOut,
    ReviewItemsPageOut,
)
from app.services import candidate_service, review_item_service

router = APIRouter(prefix="/review", tags=["review"])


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
    "/items/{item_hash}/candidate",
    response_model=ReviewItemOut,
    summary="为审核条目生成目标厂商候选命令段，返回回写后的条目",
)
def generate_candidate(
    item_hash: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ReviewItemOut:
    try:
        candidate_service.generate_candidate(db, user_id=user.id, item_hash=item_hash)
    except candidate_service.CandidateGenerationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    item = review_item_service.get_item(db, user_id=user.id, item_hash=item_hash)
    if item is None:
        raise HTTPException(status_code=404, detail="审核条目不存在")
    return item

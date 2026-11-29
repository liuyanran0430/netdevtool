"""审核条目仓储：review_items 表读写唯一入口。

写入按 (user_id, item_hash) 覆盖；status 不在覆盖列中，
已处置条目的状态以 review_decisions 为唯一事实来源。
"""

from sqlalchemy import String, case, delete, func, select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.orm import Session, aliased

from app.models import (
    Device,
    ReviewDecision,
    ReviewItem,
    ReviewItemType,
    ReviewStatus,
    SupplementCandidate,
)

UPSERT_COLUMNS = (
    "request_id",
    "src_dev_id",
    "dest_dev_id",
    "source_text",
    "target_text",
    "original_tone",
    "type",
    "messages",
    "entities_id",
    "created_at",
)

# error 优先于 warn 展示
_TONE_ORDER = case(
    (ReviewItem.original_tone == "error", 0),
    (ReviewItem.original_tone == "warn", 1),
    else_=2,
)


class ReviewItemRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get_by_hash(self, *, user_id: int, item_hash: str) -> ReviewItem | None:
        """按稳定段标识取单个审核条目。"""
        return self.db.scalar(
            select(ReviewItem).where(
                ReviewItem.user_id == user_id,
                ReviewItem.item_hash == item_hash,
            )
        )

    def upsert_many(self, rows: list[dict]) -> None:
        """按 (user_id, item_hash) 批量覆盖写入，单条 SQL 完成。"""
        if not rows:
            return
        stmt = insert(ReviewItem).values(rows)
        stmt = stmt.on_duplicate_key_update(
            **{column: stmt.inserted[column] for column in UPSERT_COLUMNS}
        )
        self.db.execute(stmt)
        self.db.commit()

    def upsert_decision(
        self,
        *,
        user_id: int,
        item_hash: str,
        action: ReviewStatus,
        src_dev_id: int | None,
        dest_dev_id: int | None,
        src_text: list[str] | None,
        dest_text: list[str] | None,
        candidate_id: int | None,
    ) -> None:
        """按 (user_id, item_hash) 覆盖写入处置留痕；撤销即回写 pending。"""
        stmt = insert(ReviewDecision).values(
            user_id=user_id,
            item_hash=item_hash,
            src_dev_id=src_dev_id,
            dest_dev_id=dest_dev_id,
            action=action,
            src_text=src_text,
            dest_text=dest_text,
            candidate_id=candidate_id,
        )
        stmt = stmt.on_duplicate_key_update(
            src_dev_id=stmt.inserted.src_dev_id,
            dest_dev_id=stmt.inserted.dest_dev_id,
            action=stmt.inserted.action,
            src_text=stmt.inserted.src_text,
            dest_text=stmt.inserted.dest_text,
            candidate_id=stmt.inserted.candidate_id,
            updated_at=func.now(),
        )
        self.db.execute(stmt)
        self.db.commit()

    def delete_decision(self, *, user_id: int, item_hash: str) -> None:
        """撤销处置：删除该条目的处置留痕记录。"""
        self.db.execute(
            delete(ReviewDecision).where(
                ReviewDecision.user_id == user_id,
                ReviewDecision.item_hash == item_hash,
            )
        )
        self.db.commit()

    def reset_item_pending(self, *, user_id: int, item_hash: str) -> bool:
        """撤销处置：条目状态改回 pending（updated_at 由 onupdate 刷新）。"""
        item = self.get_by_hash(user_id=user_id, item_hash=item_hash)
        if item is None:
            return False
        item.status = ReviewStatus.pending
        self.db.commit()
        return True

    # ---------------------------- 审核页查询 ----------------------------

    def _conditions(
        self,
        *,
        user_id: int,
        dest_vendor: str | None,
        dest_model: str | None,
        item_type: str | None,
    ) -> list:
        source_device = aliased(Device)
        target_device = aliased(Device)
        conditions = [
            ReviewItem.user_id == user_id,
            ReviewItem.status == ReviewStatus.pending,
        ]
        if dest_vendor:
            conditions.append(ReviewItem.dest_dev_id == target_device.id)
            conditions.append(target_device.vendor == dest_vendor)
        if dest_model:
            conditions.append(ReviewItem.dest_dev_id == target_device.id)
            conditions.append(target_device.model == dest_model)
        if item_type:
            conditions.append(ReviewItem.type == ReviewItemType(item_type))
        return conditions

    def count(
        self,
        *,
        user_id: int,
        dest_vendor: str | None = None,
        dest_model: str | None = None,
        item_type: str | None = None,
    ) -> int:
        return int(
            self.db.scalar(
                select(func.count())
                .select_from(ReviewItem)
                .where(*self._conditions(
                    user_id=user_id,
                    dest_vendor=dest_vendor,
                    dest_model=dest_model,
                    item_type=item_type,
                ))
            )
            or 0
        )

    def list_page(
        self,
        *,
        user_id: int,
        dest_vendor: str | None,
        dest_model: str | None,
        item_type: str | None,
        offset: int,
        limit: int,
    ) -> list[tuple[ReviewItem, str, str, str, str]]:
        """分页读取待审条目，附带源/目标设备厂商与型号。"""
        source_device = aliased(Device)
        target_device = aliased(Device)
        stmt = (
            select(
                ReviewItem,
                func.coalesce(source_device.vendor, ""),
                func.coalesce(source_device.model, ""),
                func.coalesce(target_device.vendor, ""),
                func.coalesce(target_device.model, ""),
            )
            .outerjoin(source_device, ReviewItem.src_dev_id == source_device.id)
            .outerjoin(target_device, ReviewItem.dest_dev_id == target_device.id)
            .where(*self._conditions(
                user_id=user_id,
                dest_vendor=dest_vendor,
                dest_model=dest_model,
                item_type=item_type,
            ))
            .order_by(_TONE_ORDER, ReviewItem.type, ReviewItem.id)
            .offset(offset)
            .limit(limit)
        )
        return list(self.db.execute(stmt).all())

    def list_decisions(
        self,
        *,
        user_id: int,
        action: ReviewStatus | None = None,
        keyword: str | None = None,
        offset: int,
        limit: int,
    ) -> tuple[list[tuple[ReviewDecision, str, str, str, str]], int]:
        """分页读取处置留痕，关联条目取源/目标设备厂商与型号；按处置时间倒序。

        keyword 匹配条目源命令文本（JSON 列转字符串模糊匹配）。
        设备厂商/型号取处置留痕快照的 src_dev_id/dest_dev_id。
        """
        source_device = aliased(Device)
        target_device = aliased(Device)
        conditions = [ReviewDecision.user_id == user_id]
        if action is not None:
            conditions.append(ReviewDecision.action == action)
        if keyword:
            conditions.append(ReviewItem.source_text.cast(String).like(f"%{keyword}%"))
        stmt = (
            select(
                ReviewDecision,
                func.coalesce(source_device.vendor, ""),
                func.coalesce(source_device.model, ""),
                func.coalesce(target_device.vendor, ""),
                func.coalesce(target_device.model, ""),
            )
            .join(
                ReviewItem,
                (ReviewItem.user_id == ReviewDecision.user_id)
                & (ReviewItem.item_hash == ReviewDecision.item_hash),
            )
            .outerjoin(source_device, ReviewDecision.src_dev_id == source_device.id)
            .outerjoin(target_device, ReviewDecision.dest_dev_id == target_device.id)
            .where(*conditions)
        )
        total = int(
            self.db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        )
        rows = list(
            self.db.execute(
                stmt.order_by(
                    ReviewDecision.updated_at.desc(), ReviewDecision.id.desc()
                ).offset(offset).limit(limit)
            ).all()
        )
        return rows, total

    def latest_candidates(self, item_ids: list[int]) -> dict[int, SupplementCandidate]:
        """按条目取最近一次生成候选的记录（无记录的条目不在返回中）。"""
        if not item_ids:
            return {}
        rows = self.db.scalars(
            select(SupplementCandidate)
            .where(SupplementCandidate.review_item_id.in_(item_ids))
            .order_by(
                SupplementCandidate.created_at.desc(),
                SupplementCandidate.id.desc(),
            )
        ).all()
        latest: dict[int, SupplementCandidate] = {}
        for record in rows:
            if record.review_item_id not in latest:
                latest[record.review_item_id] = record
        return latest

    def stats(self, user_id: int) -> dict[ReviewStatus, int]:
        """按处置状态统计全部条目。"""
        stmt = (
            select(ReviewItem.status, func.count())
            .where(ReviewItem.user_id == user_id)
            .group_by(ReviewItem.status)
        )
        return {status: int(count) for status, count in self.db.execute(stmt).all()}

    def list_target_options(self, user_id: int) -> list[tuple[str, str]]:
        """目的设备筛选项（待审条目涉及的目标设备）。"""
        target_device = aliased(Device)
        stmt = (
            select(target_device.vendor, target_device.model)
            .select_from(ReviewItem)
            .outerjoin(target_device, ReviewItem.dest_dev_id == target_device.id)
            .where(
                ReviewItem.user_id == user_id,
                ReviewItem.status == ReviewStatus.pending,
                target_device.id.is_not(None),
            )
            .distinct()
            .order_by(target_device.vendor, target_device.model)
        )
        return [(row[0], row[1]) for row in self.db.execute(stmt).all()]

    def list_type_options(self, user_id: int) -> list[str]:
        stmt = (
            select(ReviewItem.type)
            .where(
                ReviewItem.user_id == user_id,
                ReviewItem.status == ReviewStatus.pending,
            )
            .distinct()
            .order_by(ReviewItem.type)
        )
        return [row[0].value for row in self.db.execute(stmt).all()]

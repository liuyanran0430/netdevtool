"""重建向量库：删除全部知识库的 Qdrant collection，重置文档状态并重新派发索引任务。

使用场景：更换 embedding 模型或维度后（如本地哈希向量 384 → BAAI/bge-m3 1024），
旧向量与新模型不兼容，必须删除重建。

用法（在 netdevtool-api 目录下，确保 MySQL/Redis/Qdrant 已启动、Celery Worker 已用
新 .env 重启）：
    .venv\\Scripts\\python.exe script\\rebuild_vector_store.py            # 执行重建
    .venv\\Scripts\\python.exe script\\rebuild_vector_store.py --dry-run  # 仅预览，不改动
"""

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from qdrant_client.http.models import (  # noqa: E402
    DeleteAlias,
    DeleteAliasOperation,
)

from app.database import SessionLocal  # noqa: E402
from app.models.knowledge import (  # noqa: E402
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeDocumentStatus,
)
from app.rag.qdrant_store import QdrantStore  # noqa: E402


def delete_kb_collection(store: QdrantStore) -> None:
    """删除知识库对应的 collection 及其别名。"""
    client = store.client

    # 服务端模式先解除指向该 collection 的别名，避免悬空引用
    try:
        aliases = [
            item for item in client.get_aliases().aliases
            if item.collection_name == store.name
        ]
        if aliases:
            client.update_collection_aliases(
                change_aliases_operations=[
                    DeleteAliasOperation(delete_alias=DeleteAlias(alias_name=item.alias_name))
                    for item in aliases
                ]
            )
            print(f"  已解除别名：{[item.alias_name for item in aliases]}")
    except Exception as exc:  # noqa: BLE001  本地嵌入模式无别名能力，忽略
        print(f"  解除别名跳过：{exc}")

    if client.collection_exists(store.name):
        client.delete_collection(store.name)
        print(f"  已删除 collection：{store.name}")
    else:
        print(f"  collection 不存在（跳过删除）：{store.name}")


def reset_documents(db, kb_id: int) -> list[KnowledgeDocument]:
    """把该知识库全部文档重置为 pending，等待重新索引。"""
    documents = (
        db.query(KnowledgeDocument)
        .filter(KnowledgeDocument.kb_id == kb_id)
        .all()
    )
    for doc in documents:
        doc.status = KnowledgeDocumentStatus.pending
        doc.stage = None
        doc.progress = 0
        doc.processed_chunks = 0
        doc.total_chunks = None
        doc.chunk_count = None
        doc.error_message = None
    return documents


def main() -> None:
    parser = argparse.ArgumentParser(description="重建全部知识库向量库（更换 embedding 模型后使用）")
    parser.add_argument("--dry-run", action="store_true", help="仅预览要执行的操作，不做任何改动")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        bases = db.query(KnowledgeBase).all()
        if not bases:
            print("没有知识库，无需重建。")
            return

        mode = "预览" if args.dry_run else "重建"
        print(f"共 {len(bases)} 个知识库，开始{mode}：")
        for base in bases:
            print(f"\n[{base.id}] {base.name}  collection={base.vector_store_name}")

            if args.dry_run:
                count = (
                    db.query(KnowledgeDocument)
                    .filter(KnowledgeDocument.kb_id == base.id)
                    .count()
                )
                print(f"  （预览）将删除 collection 并重置 {count} 篇文档为 pending")
                continue

            delete_kb_collection(QdrantStore(base.vector_store_name))

            documents = reset_documents(db, base.id)
            db.commit()
            print(f"  已重置 {len(documents)} 篇文档为 pending")

            if not documents:
                continue

            # 派发重新索引任务（需 Redis 可用、Celery Worker 已运行）
            from app.tasks.knowledge_index_task import index_knowledge_document

            try:
                for doc in documents:
                    index_knowledge_document.delay(doc.id)
                print(f"  已派发 {len(documents)} 个索引任务")
            except Exception as exc:  # noqa: BLE001
                print(f"  任务派发失败：{exc}")
                print("  文档已重置为 pending，启动 Worker 后可在页面逐篇点击「重试索引」")
        print("\n完成。可在文档管理页面观察状态 pending → processing → indexed。")
    finally:
        db.close()


if __name__ == "__main__":
    main()

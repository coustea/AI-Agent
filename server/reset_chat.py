"""显式重建当前开发库的聊天表并清理 Redis 运行键，保留用户、画像和磁盘文件。"""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy.engine import make_url
from sqlmodel import SQLModel

from app.core.config import settings
from app.core.database import engine
from app.core.redis import close_redis, init_redis, purge_all_run_keys
from app.models import (
    AgentRun,
    Attachment,
    AttachmentAnalysis,
    AttachmentAnalysisItem,
    Conversation,
    Message,
    MessageAttachment,
)


async def reset_chat() -> int:
    """重建聊天、附件发送位置与分析分组表，并同步清空 Redis 运行期事件流与断点键。"""
    tables = [
        Conversation.__table__,
        Message.__table__,
        AgentRun.__table__,
        Attachment.__table__,
        MessageAttachment.__table__,
        AttachmentAnalysis.__table__,
        AttachmentAnalysisItem.__table__,
    ]
    try:
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.drop_all, tables=tables)
            await connection.run_sync(SQLModel.metadata.create_all, tables=tables)
        await init_redis(settings.redis.url)
        return await purge_all_run_keys()
    finally:
        await close_redis()
        await engine.dispose()


def main() -> None:
    """显示目标数据库与 Redis，仅在显式指定 apply 时删除聊天记录与运行键。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="删除并重建聊天表并清理 Redis 运行键")
    args = parser.parse_args()
    url = make_url(settings.db_url)
    print(f"目标：{url.host}:{url.port}/{url.database}；Redis：{settings.redis.url}；保留用户、画像和磁盘文件。")
    if args.apply:
        purged = asyncio.run(reset_chat())
        print(f"聊天表已重建，已清理 Redis 运行键 {purged} 个。")
    else:
        print("未修改数据库与 Redis；执行重建请指定 --apply。")


if __name__ == "__main__":
    main()

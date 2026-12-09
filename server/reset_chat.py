"""显式重建当前开发库的聊天表，保留用户、画像和磁盘文件。"""

import argparse
import asyncio

from sqlalchemy.engine import make_url
from sqlmodel import SQLModel

from app.core.config import settings
from app.core.database import engine
from app.models import (
    AgentRun,
    Attachment,
    AttachmentAnalysis,
    AttachmentAnalysisItem,
    Conversation,
    Message,
    MessageAttachment,
    RunEvent,
)


async def reset_chat() -> None:
    """重建聊天、附件发送位置与分析分组表，按外键依赖顺序删除和创建。"""
    tables = [
        Conversation.__table__,
        Message.__table__,
        AgentRun.__table__,
        RunEvent.__table__,
        Attachment.__table__,
        MessageAttachment.__table__,
        AttachmentAnalysis.__table__,
        AttachmentAnalysisItem.__table__,
    ]
    try:
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.drop_all, tables=tables)
            await connection.run_sync(SQLModel.metadata.create_all, tables=tables)
    finally:
        await engine.dispose()


def main() -> None:
    """显示目标数据库，仅在显式指定 apply 时删除聊天记录。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="删除并重建聊天表")
    args = parser.parse_args()
    url = make_url(settings.db_url)
    print(f"目标：{url.host}:{url.port}/{url.database}；保留用户、画像和磁盘文件。")
    if args.apply:
        asyncio.run(reset_chat())
        print("聊天表已重建。")
    else:
        print("未修改数据库；执行重建请指定 --apply。")


if __name__ == "__main__":
    main()

"""fix equipment lab id index

Revision ID: 71f435c603c0
Revises: 21ea66673db1
Create Date: 2026-12-01 17:42:52.027014

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '71f435c603c0'
down_revision: Union[str, Sequence[str], None] = '21ea66673db1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """补齐旧迁移遗漏的设备实验室索引。"""
    indexes = {item["name"] for item in sa.inspect(op.get_bind()).get_indexes("equipments")}
    if "ix_equipments_lab_id" not in indexes:
        op.create_index(
            "ix_equipments_lab_id",
            "equipments",
            ["lab_id"],
            unique=False,
        )


def downgrade() -> None:
    """恢复旧迁移状态：删除该索引。"""
    indexes = {item["name"] for item in sa.inspect(op.get_bind()).get_indexes("equipments")}
    if "ix_equipments_lab_id" in indexes:
        op.drop_index("ix_equipments_lab_id", table_name="equipments")

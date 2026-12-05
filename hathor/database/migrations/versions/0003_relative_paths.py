"""Relative paths: episode files and podcast locations are keys under the podcast directory

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-05
"""
# pylint: disable=no-member,invalid-name,missing-function-docstring
from logging import getLogger
from pathlib import Path

from alembic import context, op
import sqlalchemy as sa

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None

# (table, column) pairs that hold a path
PATH_COLUMNS = (('podcast', 'file_location'), ('podcast_episode', 'file_path'))


def _settings():
    attributes = context.config.attributes
    root = attributes.get('podcast_directory')
    return (Path(root).resolve() if root else None), attributes.get('logger') or getLogger('hathor')


def _relative(value: str, root: Path) -> str | None:
    '''
    The path relative to root, or None if it is not an absolute path inside it
    '''
    path = Path(value)
    if not path.is_absolute():
        return None
    # The row may have been written through a different spelling of the same directory (a symlink)
    for candidate in (path.resolve(), path):
        try:
            return candidate.relative_to(root).as_posix()
        except ValueError:
            continue
    return None


def _rewrite(convert):
    connection = op.get_bind()
    changed = 0
    for table_name, column_name in PATH_COLUMNS:
        table = sa.table(table_name, sa.column('id'), sa.column(column_name))
        column = table.c[column_name]
        for row_id, value in connection.execute(sa.select(table.c.id, column).where(column.is_not(None))).fetchall():
            converted = convert(value)
            if converted is not None and converted != value:
                connection.execute(sa.update(table).where(table.c.id == row_id).values({column_name: converted}))
                changed += 1
    return changed


def upgrade():
    root, logger = _settings()
    if root is None:
        logger.warning('No podcast_directory set, leaving episode and podcast paths absolute')
        return
    changed = _rewrite(lambda value: _relative(value, root))
    logger.info(f'Made {changed} episode and podcast paths relative to {root}')


def downgrade():
    root, logger = _settings()

    def absolute(value: str) -> str | None:
        if Path(value).is_absolute():
            return None
        if root is None:
            raise RuntimeError('Downgrading past 0003 turns relative paths back into absolute ones, which needs podcast_directory')
        return str(root / value)

    changed = _rewrite(absolute)
    logger.info(f'Made {changed} episode and podcast paths absolute again')

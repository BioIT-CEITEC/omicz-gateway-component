"""run_files: revision and kept, for resolving files that changed after they were sent

Revision ID: o1p2q3r4s5t6
Revises: n1o2p3q4r5s6
Create Date: 2026-12-16
"""
from alembic import op
import sqlalchemy as sa

revision = 'o1p2q3r4s5t6'
down_revision = 'n1o2p3q4r5s6'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('run_files', sa.Column('revision', sa.Integer(), nullable=False, server_default='1'))
    op.add_column('run_files', sa.Column('kept', sa.Boolean(), nullable=False, server_default='false'))


def downgrade():
    op.drop_column('run_files', 'kept')
    op.drop_column('run_files', 'revision')

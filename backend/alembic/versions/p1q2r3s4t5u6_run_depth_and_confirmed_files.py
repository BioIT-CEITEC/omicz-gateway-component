"""sequencers.run_depth; run_files.replaced_sha256 and confirmed

Revision ID: p1q2r3s4t5u6
Revises: o1p2q3r4s5t6
Create Date: 2026-12-16
"""
from alembic import op
import sqlalchemy as sa

revision = 'p1q2r3s4t5u6'
down_revision = 'o1p2q3r4s5t6'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('sequencers', sa.Column('run_depth', sa.Integer(), nullable=False, server_default='1'))
    op.add_column('run_files', sa.Column('replaced_sha256', sa.Text(), nullable=True))
    op.add_column('run_files', sa.Column('confirmed', sa.Boolean(), nullable=False, server_default='false'))


def downgrade():
    op.drop_column('run_files', 'confirmed')
    op.drop_column('run_files', 'replaced_sha256')
    op.drop_column('sequencers', 'run_depth')

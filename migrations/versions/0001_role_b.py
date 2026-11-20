from alembic import op
from sqlalchemy import BigInteger, Column, DateTime, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB

revision = '0001_role_b'
down_revision = None


def upgrade():
    op.create_table('spl_records',
                    Column('kind', String(24), primary_key=True),
                    Column('key', String(180), primary_key=True),
                    Column('body', JSONB, nullable=False),
                    Column('fingerprint', String(64), nullable=False),
                    Column('created_at', DateTime(timezone=True), nullable=False, server_default=text('now()')))
    op.create_index('ix_spl_records_time', 'spl_records', ['kind', 'created_at'])
    op.create_table('spl_nonce', Column('nonce', String(32), primary_key=True),
                    Column('expires', BigInteger, nullable=False))
    op.create_index('ix_spl_nonce_expires', 'spl_nonce', ['expires'])
    op.create_table('spl_audit', Column('sequence', Integer, primary_key=True, autoincrement=False),
                    Column('body', JSONB, nullable=False), Column('digest', String(64), nullable=False))
    op.execute("CREATE FUNCTION spl_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'immutable SPL record'; END; $$")
    op.execute("CREATE TRIGGER spl_audit_immutable BEFORE UPDATE OR DELETE ON spl_audit FOR EACH ROW EXECUTE FUNCTION spl_immutable()")
    op.execute("CREATE TRIGGER spl_profile_immutable BEFORE UPDATE OR DELETE ON spl_records FOR EACH ROW WHEN (OLD.kind = 'profile') EXECUTE FUNCTION spl_immutable()")


def downgrade():
    op.drop_table('spl_audit')
    op.drop_table('spl_nonce')
    op.drop_table('spl_records')
    op.execute('DROP FUNCTION spl_immutable()')

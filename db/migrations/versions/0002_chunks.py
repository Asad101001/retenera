"""Phase 2 – chunks table with pgvector HNSW index."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

UP = [
    """
    create table chunks (
        id uuid primary key default gen_random_uuid(),
        document_id uuid not null references documents(id) on delete cascade,
        seq int not null,
        page_num int not null default 1,
        char_start int not null default 0,
        char_end int not null default 0,
        text text not null,
        embedding vector(384),
        created_at timestamptz not null default now(),
        unique (document_id, seq)
    )
    """,
    # HNSW index for cosine similarity search (pgvector >= 0.5)
    "create index chunks_embedding_hnsw on chunks using hnsw (embedding vector_cosine_ops) "
    "with (m = 16, ef_construction = 64)",
    "create index chunks_document_seq on chunks (document_id, seq)",
    # tsvector column for BM25 / full-text search (Phase 3)
    "alter table chunks add column tsv tsvector generated always as (to_tsvector('english', text)) stored",
    "create index chunks_tsv_gin on chunks using gin(tsv)",
]

DOWN = [
    "drop table chunks",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)

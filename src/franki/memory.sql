-- The three kinds of searchable sources share one local search projection.
PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
BEGIN;
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at REAL NOT NULL, last_active REAL NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('active','dormant','archived')),
    exposure INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS single_active ON conversations(state) WHERE state='active';
CREATE INDEX IF NOT EXISTS expiry ON conversations(state,last_active);
-- Typed tabs can activate any eligible conversation without moving the voice timer.
CREATE TABLE IF NOT EXISTS voice_session (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    last_user_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS exchanges (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
    conversation_id TEXT REFERENCES conversations(id), recording TEXT UNIQUE NOT NULL,
    user_text TEXT NOT NULL, assistant_text TEXT NOT NULL, activity TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, exposure INTEGER NOT NULL,
    origin REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ordered ON exchanges(conversation_id,seq);
CREATE TABLE IF NOT EXISTS images (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('uploads','generated')),
    format TEXT NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
    created_at REAL NOT NULL, engine TEXT, model TEXT, prompt TEXT, seed INTEGER
);
CREATE TABLE IF NOT EXISTS exchange_images (
    recording TEXT NOT NULL REFERENCES exchanges(recording) ON DELETE CASCADE,
    image_id TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('user','assistant')),
    PRIMARY KEY(recording, image_id, role)
);
CREATE INDEX IF NOT EXISTS image_links ON exchange_images(image_id);
-- The request and result live in the original, forgettable exchange.
CREATE TABLE IF NOT EXISTS background_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recording TEXT UNIQUE NOT NULL REFERENCES exchanges(recording) ON DELETE CASCADE,
    status TEXT NOT NULL, configuration TEXT NOT NULL, dispatched INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS forgotten_recordings(recording TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS conversation_summaries (
    id TEXT PRIMARY KEY, conversation_id TEXT UNIQUE NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    first_seq INTEGER NOT NULL REFERENCES exchanges(seq), last_seq INTEGER NOT NULL REFERENCES exchanges(seq),
    purpose TEXT NOT NULL, tasks TEXT NOT NULL, entities TEXT NOT NULL, summary TEXT NOT NULL,
    final INTEGER NOT NULL, updated_at REAL NOT NULL, exposure INTEGER NOT NULL, origin REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS knowledge (
    id TEXT PRIMARY KEY, classification TEXT NOT NULL CHECK(classification IN
        ('fact','preference','relationship','decision','project','commitment')),
    scope TEXT NOT NULL, content TEXT NOT NULL, created_at REAL NOT NULL,
    confirmed_at REAL NOT NULL, exposure INTEGER NOT NULL, origin REAL NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('current','uncertain','superseded'))
);
CREATE TABLE IF NOT EXISTS knowledge_sources (
    knowledge_id TEXT REFERENCES knowledge(id) ON DELETE CASCADE,
    exchange_id TEXT REFERENCES exchanges(id) ON DELETE CASCADE,
    PRIMARY KEY(knowledge_id,exchange_id)
);
CREATE INDEX IF NOT EXISTS supporting ON knowledge_sources(exchange_id);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, topic TEXT NOT NULL, content TEXT NOT NULL,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, exposure INTEGER NOT NULL,
    origin REAL NOT NULL, conversation_id TEXT REFERENCES conversations(id) ON DELETE CASCADE,
    recording TEXT, complete INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS by_conversation ON documents(conversation_id);
CREATE INDEX IF NOT EXISTS by_date ON documents(updated_at);
CREATE VIRTUAL TABLE IF NOT EXISTS documents_search USING fts5(
    topic,content,content='documents',content_rowid='rowid',tokenize='porter unicode61'
);
CREATE TABLE IF NOT EXISTS embedding_indexes (
    id TEXT PRIMARY KEY, provider TEXT NOT NULL, endpoint TEXT NOT NULL,
    model TEXT NOT NULL, version INTEGER NOT NULL, dimensions INTEGER
);
CREATE TABLE IF NOT EXISTS embeddings (
    index_id TEXT REFERENCES embedding_indexes(id) ON DELETE CASCADE,
    source_id TEXT REFERENCES documents(id) ON DELETE CASCADE, vector BLOB NOT NULL,
    PRIMARY KEY(index_id,source_id)
);
CREATE INDEX IF NOT EXISTS vector_source ON embeddings(source_id);
CREATE TABLE IF NOT EXISTS maintenance_jobs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, operation TEXT NOT NULL,
    target TEXT NOT NULL, attempts INTEGER DEFAULT 0, due REAL DEFAULT 0,
    UNIQUE(operation,target)
);
CREATE TRIGGER IF NOT EXISTS document_insert AFTER INSERT ON documents BEGIN
    INSERT INTO documents_search(rowid,topic,content) VALUES(new.rowid,new.topic,new.content);
    INSERT OR IGNORE INTO maintenance_jobs(operation,target) VALUES('index',new.id);
END;
CREATE TRIGGER IF NOT EXISTS retitle AFTER UPDATE OF topic ON documents BEGIN
    INSERT INTO documents_search(documents_search,rowid,topic,content)
        VALUES('delete',old.rowid,old.topic,old.content);
    INSERT INTO documents_search(rowid,topic,content) VALUES(new.rowid,new.topic,new.content);
END;
CREATE TRIGGER IF NOT EXISTS document_delete AFTER DELETE ON documents BEGIN
    INSERT INTO documents_search(documents_search,rowid,topic,content)
        VALUES('delete',old.rowid,old.topic,old.content);
    DELETE FROM maintenance_jobs WHERE target=old.id;
END;
CREATE TRIGGER IF NOT EXISTS exchange_delete AFTER DELETE ON exchanges BEGIN
    DELETE FROM documents WHERE id=old.id;
END;
CREATE TRIGGER IF NOT EXISTS knowledge_delete AFTER DELETE ON knowledge BEGIN
    DELETE FROM documents WHERE id=old.id;
END;
CREATE TRIGGER IF NOT EXISTS summary_delete AFTER DELETE ON conversation_summaries BEGIN
    DELETE FROM documents WHERE id=old.id;
END;
COMMIT;

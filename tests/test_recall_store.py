import json
from types import SimpleNamespace

import pytest

from amplifier_recall import RecallStore
from amplifier_recall.personalization import Personalization


def test_fts_ranks_entire_5000_conversation_library_and_isolates_scopes(tmp_path):
    store=RecallStore(tmp_path/'recall.db')
    try:
        for n in range(5000):
            store.replace({'id':str(n),'title':f'Chat {n}','workspace':'a' if n%2 else 'b'},str(n),n,
                [{'id':f'm{n}','role':'assistant','text':'The old decision was cobalt.' if n==4999 else 'An unrelated note.'}])
        found=store.search('old cobalt',{str(n) for n in range(5000)})
        assert len(found['items'])==1 and found['items'][0]['sessionId']=='4999'
        assert found['items'][0]['reference']['sourceRevision']==4999
        assert not store.search('cobalt',{str(n) for n in range(0,5000,2)})['items']
        assert store.search('" OR *',{str(n) for n in range(5000)})['items']==[]
        assert len(store.search('unrelated',{str(n) for n in range(5000)},limit=20)['items'])==20
        store.prune({'0'})
        assert not store.search('cobalt',{'4999'})['items']
    finally:store.close()


def test_note_receipts_and_rollback_survive_reopen_without_deleted_text(tmp_path):
    path = tmp_path / 'recall.db'
    provenance = {'origin': 'ui', 'sessionId': 'source'}
    create = {'scope': 'workspace', 'target': 'workspace', 'text': 'Use violet.'}
    store = RecallStore(path)
    try:
        saved = store.mutate('memory.create', create, command_id='create', provenance=provenance)
        with pytest.raises(RuntimeError, match='rollback'):
            with store.atomic():
                store.mutate('memory.create', {**create, 'text': 'Discard this note.'},
                             command_id='rolled-back', provenance=provenance)
                raise RuntimeError('rollback')
    finally:
        store.close()

    store = RecallStore(path)
    try:
        assert store.mutate('memory.create', create, command_id='create', provenance=provenance) == {
            **saved, 'duplicate': True}
        assert store.db.execute("SELECT COUNT(*) FROM memory_receipts WHERE id='rolled-back'").fetchone()[0] == 0
        assert [row['id'] for row in store.list_memories(None)['items']] == [saved['id']]
        changed = store.mutate('memory.update', {'id': saved['id'], 'expectedRevision': 1, 'text': 'Use orange.'},
                               command_id='update', provenance=provenance)
        with pytest.raises(ValueError, match='changed'):
            store.mutate('memory.update', {'id': saved['id'], 'expectedRevision': 1, 'text': 'Stale note.'},
                         command_id='stale', provenance=provenance)
        assert [row['text'] for row in store.versions(saved['id'])] == ['Use orange.', 'Use violet.']
        delete = {'id': saved['id'], 'expectedRevision': changed['revision']}
        removed = store.mutate('memory.delete', delete, command_id='delete', provenance=provenance)
    finally:
        store.close()

    store = RecallStore(path)
    try:
        assert store.mutate('memory.delete', delete, command_id='delete', provenance=provenance) == {
            **removed, 'duplicate': True}
        with pytest.raises(ValueError, match='different contents'):
            store.mutate('memory.create', {**create, 'text': 'Different request.'},
                         command_id='create', provenance=provenance)
        assert store.list_memories(None)['items'] == []
        assert store.db.execute('SELECT COUNT(*) FROM memory_versions').fetchone()[0] == 0
        receipts = json.dumps(store.db.execute('SELECT * FROM memory_receipts').fetchall())
        assert all(text not in receipts for text in ('Use violet.', 'Use orange.', 'Discard this note.'))
    finally:
        store.close()


def test_personalization_reopen_retains_settings_and_never_replays_claim(tmp_path, monkeypatch):
    monkeypatch.setattr('amplifier_recall.personalization.time', SimpleNamespace(time=lambda: 1700000000))
    path = tmp_path / 'recall.db'
    args = {'expectedRevision': 0, 'contribute': True, 'use': False, 'maxCallsPerDay': 1}
    provenance = {'origin': 'ui'}
    store = RecallStore(path)
    try:
        personalization = Personalization(store)
        configured = personalization.configure('workspace', args, provenance, 'configure')
        claim = personalization.claim('workspace', 'source', 'revision-one', 1)
        assert claim is not None
    finally:
        store.close()

    store = RecallStore(path)
    try:
        personalization = Personalization(store)
        assert personalization.settings('workspace') == configured
        assert personalization.configure('workspace', args, provenance, 'configure') == {
            **configured, 'duplicate': True}
        attempt, = personalization.attempts('workspace')
        assert attempt['id'] == claim and attempt['sessionId'] == 'source'
        assert attempt['status'] == 'interrupted' and 'not replayed' in attempt['reason']
        assert personalization.claim('workspace', 'source', 'revision-one', 1) is None
        with pytest.raises(ValueError, match='call limit'):
            personalization.claim('workspace', 'source', 'revision-two', 1)
    finally:
        store.close()


def test_legacy_fts_migrates_atomically_preserving_duplicate_identities(tmp_path):
    import sqlite3

    path = tmp_path / 'recall.db'
    legacy = sqlite3.connect(path)
    legacy.executescript('''
        CREATE TABLE sources(id TEXT PRIMARY KEY, signature TEXT, revision TEXT, value TEXT);
        CREATE VIRTUAL TABLE messages USING fts5(text, session_id UNINDEXED, identity UNINDEXED, metadata UNINDEXED, tokenize='unicode61');
        CREATE TABLE memories(id TEXT PRIMARY KEY, scope TEXT, target TEXT, revision INTEGER, value TEXT);
        CREATE TABLE memory_versions(id TEXT, revision INTEGER, value TEXT, PRIMARY KEY(id,revision));
        CREATE TABLE memory_receipts(id TEXT PRIMARY KEY, fingerprint TEXT, result TEXT);
    ''')
    legacy.execute("INSERT INTO sources VALUES ('s1', 'sig1', '1', ?)", (json.dumps({'id': 's1'}),))
    meta = json.dumps({'index': 0, 'messageId': 'dup', 'role': 'user'})
    legacy.execute("INSERT INTO messages VALUES ('first unique cobalt', 's1', 'dup', ?)", (meta,))
    legacy.execute("INSERT INTO messages VALUES ('second unique saffron', 's1', 'dup', ?)", (meta,))
    legacy.commit()
    legacy.close()

    store = RecallStore(path)
    try:
        assert store.source_count() == 1
        assert store.signature('s1') == 'sig1'
        assert len(store.search('cobalt', {'s1'})['items']) == 1
        assert len(store.search('saffron', {'s1'})['items']) == 1
        assert store.message('s1', 'dup')['text'] in {'first unique cobalt', 'second unique saffron'}
        count = store.db.execute("SELECT COUNT(*) FROM message_rows WHERE session_id='s1'").fetchone()[0]
        assert count == 2
        store.replace({'id': 's1'}, 'sig2', 2, [{'id': 'm2', 'role': 'assistant', 'text': 'fresh indexed row'}])
        assert store.search('cobalt', {'s1'})['items'] == []
        assert len(store.search('fresh', {'s1'})['items']) == 1
        assert store.message('s1', 'm2')['text'] == 'fresh indexed row'
        store.delete_sources(['s1'])
        assert store.source_count() == 0
        assert store.search('fresh', {'s1'})['items'] == []
    finally:
        store.close()


def test_legacy_downgrade_writer_cannot_corrupt_message_fts(tmp_path):
    import sqlite3

    path = tmp_path / 'recall.db'
    store = RecallStore(path)
    try:
        store.replace({'id': 's1'}, 'sig1', 1, [{'id': 'm1', 'role': 'assistant', 'text': 'initial cobalt note'}])
        store.replace({'id': 's2'}, 'sig2', 1, [{'id': 'm2', 'role': 'assistant', 'text': 'second emerald note'}])
    finally:
        store.close()

    # Simulate an older binary opening the migrated DB:
    # - its signatures() sees the v2: prefix mismatch so it re-indexes
    # - it recreates standalone `messages`, updates s1, replaces s3 with ZERO
    #   indexable messages, and deletes s2 from `sources`.
    store = RecallStore(path)
    try:
        store.replace({'id': 's3'}, 'sig3', 1, [{'id': 'm3', 'role': 'assistant', 'text': 'stale indigo note'}])
        raw_sig = store.db.execute("SELECT signature FROM sources WHERE id='s1'").fetchone()[0]
        assert raw_sig.startswith('v2:')
        assert store.signature('s1') == 'sig1'
        assert store.signatures()['s1'] == 'sig1'
    finally:
        store.close()

    legacy = sqlite3.connect(path)
    legacy.executescript('''
        CREATE VIRTUAL TABLE IF NOT EXISTS messages USING fts5(
            text, session_id UNINDEXED, identity UNINDEXED, metadata UNINDEXED, tokenize='unicode61');
    ''')
    meta = json.dumps({'index': 0, 'messageId': 'm1', 'role': 'assistant'})
    legacy.execute("DELETE FROM messages WHERE session_id='s1'")
    legacy.execute("INSERT INTO messages VALUES ('legacy amber replacement', 's1', 'm1', ?)", (meta,))
    legacy.execute("INSERT OR REPLACE INTO sources VALUES ('s1', 'sig-legacy', '2', ?)", (json.dumps({'id': 's1'}),))
    # Legacy writer replaces s3 with zero indexable messages (no rows inserted into messages).
    legacy.execute("DELETE FROM messages WHERE session_id='s3'")
    legacy.execute("INSERT OR REPLACE INTO sources VALUES ('s3', 'sig3-empty', '2', ?)", (json.dumps({'id': 's3'}),))
    legacy.execute("DELETE FROM sources WHERE id='s2'")
    legacy.commit()
    legacy.close()

    # Reopening with new RecallStore reconciles cleanly without FTS5 corruption.
    store = RecallStore(path)
    try:
        assert store.search('cobalt', {'s1', 's2', 's3'})['items'] == []
        assert store.search('emerald', {'s1', 's2', 's3'})['items'] == []
        assert store.search('indigo', {'s1', 's2', 's3'})['items'] == []
        found = store.search('amber', {'s1', 's2', 's3'})['items']
        assert len(found) == 1 and found[0]['sessionId'] == 's1'
        assert store.message('s1', 'm1')['text'] == 'legacy amber replacement'
        assert store.signature('s3') == 'sig3-empty'
        assert store.db.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone() is None
    finally:
        store.close()


def test_interleaved_mixed_version_writers_preserve_newer_v2_source_and_reconcile_live_reads(tmp_path):
    """A stale legacy `messages` row must never overwrite a newer v2: source on reopen,
    and an open v2 store must reconcile an interleaved legacy write before serving search/signatures."""
    import sqlite3

    path = tmp_path / 'recall.sqlite3'
    live = RecallStore(path)
    try:
        # 1. v2 writes rev 1 ("original")
        live.replace({'id': 's1', 'title': 'One'}, 'sig-1', 1, [{'id': 'm1', 'role': 'user', 'text': 'original token'}])

        # 2. Concurrent legacy v0.1.0 writer writes rev 2 ("intermediate") while `live` stays open!
        legacy = sqlite3.connect(path)
        try:
            legacy.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS messages USING fts5("
                "text, session_id UNINDEXED, identity UNINDEXED, metadata UNINDEXED, tokenize='unicode61')"
            )
            legacy.execute(
                "INSERT OR REPLACE INTO sources VALUES ('s1', 'sig-2', '2', '{\"id\":\"s1\",\"title\":\"One\"}')"
            )
            legacy.execute(
                "INSERT INTO messages(text, session_id, identity, metadata) VALUES (?, ?, ?, ?)",
                ('intermediate token', 's1', 'm1', json.dumps({'index': 0, 'messageId': 'm1', 'role': 'user'})),
            )
            legacy.commit()
        finally:
            legacy.close()

        # Live reader sees reconciled rev 2 ("intermediate"), NOT stale rev 1 under sig-2!
        assert live.signature('s1') == 'sig-2'
        assert len(live.search('intermediate', {'s1'})['items']) == 1
        assert live.search('original', {'s1'})['items'] == []

        # 3. Now simulate legacy writer leaving stale rows in `messages`, THEN v2 writing rev 3 ("latest")
        #    before reopen — reopen MUST preserve rev 3 ("latest") because raw signature has v2: prefix!
        legacy2 = sqlite3.connect(path)
        try:
            legacy2.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS messages USING fts5("
                "text, session_id UNINDEXED, identity UNINDEXED, metadata UNINDEXED, tokenize='unicode61')"
            )
            legacy2.execute(
                "INSERT INTO messages(text, session_id, identity, metadata) VALUES (?, ?, ?, ?)",
                ('stale intermediate', 's1', 'm1', json.dumps({'index': 0, 'messageId': 'm1', 'role': 'user'})),
            )
            legacy2.commit()
        finally:
            legacy2.close()

        live.replace({'id': 's1', 'title': 'One'}, 'sig-3', 3, [{'id': 'm1', 'role': 'user', 'text': 'latest token'}])
    finally:
        live.close()

    reopened = RecallStore(path)
    try:
        assert reopened.signature('s1') == 'sig-3'
        assert len(reopened.search('latest', {'s1'})['items']) == 1
        assert reopened.search('stale', {'s1'})['items'] == []
        assert reopened.db.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone() is None
    finally:
        reopened.close()


def test_consistent_read_pins_snapshot_and_reconciles_atomically_in_one_tx(tmp_path):
    """_consistent_read pins one WAL snapshot (blocking concurrent legacy writes from tearing
    a read) and reconciles+reads inside one uninterrupted BEGIN IMMEDIATE transaction."""
    import sqlite3

    path = tmp_path / 'recall.sqlite3'
    store = RecallStore(path)
    try:
        store.replace({'id': 's1', 'title': 'One'}, 'sig-1', 1, [{'id': 'm1', 'role': 'user', 'text': 'rev1 token'}])

        def _write_legacy(rev, text):
            legacy = sqlite3.connect(path)
            try:
                legacy.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS messages USING fts5("
                    "text, session_id UNINDEXED, identity UNINDEXED, metadata UNINDEXED, tokenize='unicode61')"
                )
                legacy.execute("DELETE FROM messages WHERE session_id='s1'")
                legacy.execute(
                    "INSERT OR REPLACE INTO sources VALUES ('s1', ?, ?, '{\"id\":\"s1\",\"title\":\"One\"}')",
                    (f'sig-{rev}', str(rev)),
                )
                legacy.execute(
                    "INSERT INTO messages(text, session_id, identity, metadata) VALUES (?, 's1', 'm1', ?)",
                    (text, json.dumps({'index': 0, 'messageId': 'm1', 'role': 'user'})),
                )
                legacy.commit()
            finally:
                legacy.close()

        # 1. Snapshot-pin check: if a legacy writer commits AFTER BEGIN + sqlite_master check,
        #    reader() still sees the consistent rev-1 snapshot (never rev-1 text with rev-2 revision!).
        def _reader_with_concurrent_legacy_commit():
            _write_legacy(2, 'rev2 token')
            return store.db.execute(
                "SELECT message_rows.text, sources.revision FROM message_rows "
                "JOIN sources ON sources.id=message_rows.session_id WHERE message_rows.session_id='s1'"
            ).fetchone()

        text, rev = store._consistent_read(_reader_with_concurrent_legacy_commit)
        assert (text, rev) == ('rev1 token', '1')
        assert not store.db.in_transaction

        # 2. Next read sees legacy `messages`, reconciles and reads in ONE BEGIN IMMEDIATE tx.
        msg = store.message('s1', 'm1')
        assert msg['text'] == 'rev2 token'
        assert msg['sourceRevision'] == 2
        assert not store.db.in_transaction
        assert store.db.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone() is None
    finally:
        store.close()

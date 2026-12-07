PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO schema_version VALUES(1);
CREATE TABLE IF NOT EXISTS companies(id TEXT PRIMARY KEY, body TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, salt TEXT NOT NULL, password_hash TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, locked_until INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS memberships(user_id TEXT REFERENCES users(id), company_id TEXT REFERENCES companies(id), role TEXT NOT NULL CHECK(role IN ('owner','preparer','reviewer','viewer')), PRIMARY KEY(user_id,company_id));
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY,user_id TEXT REFERENCES users(id),csrf TEXT NOT NULL,expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS objects(company_id TEXT NOT NULL REFERENCES companies(id),kind TEXT NOT NULL,id TEXT NOT NULL,revision INTEGER NOT NULL CHECK(revision>0),body TEXT NOT NULL CHECK(json_valid(body)),created_at TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(company_id,kind,id));
CREATE INDEX IF NOT EXISTS objects_company_kind ON objects(company_id,kind);
CREATE INDEX IF NOT EXISTS event_fact_lookup ON objects(company_id,json_extract(body,'$.event_id'),json_extract(body,'$.context_hash')) WHERE kind='event_fact';
CREATE INDEX IF NOT EXISTS source_record_document_lookup ON objects(company_id,json_extract(body,'$.document_id')) WHERE kind='source_record';
CREATE INDEX IF NOT EXISTS settlement_payment_lookup ON objects(company_id,json_extract(body,'$.payment_id')) WHERE kind='event_settlement';
CREATE TABLE IF NOT EXISTS blobs(company_id TEXT NOT NULL REFERENCES companies(id),id TEXT NOT NULL,sha256 TEXT NOT NULL,filename TEXT NOT NULL,mime TEXT NOT NULL,content BLOB NOT NULL,text_content TEXT,extraction_status TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(company_id,id),UNIQUE(company_id,sha256));
CREATE TABLE IF NOT EXISTS external_ids(company_id TEXT NOT NULL REFERENCES companies(id),namespace TEXT NOT NULL,external_id TEXT NOT NULL,body_hash TEXT NOT NULL,object_id TEXT NOT NULL,PRIMARY KEY(company_id,namespace,external_id));
CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY AUTOINCREMENT,company_id TEXT NOT NULL,actor TEXT NOT NULL,action TEXT NOT NULL,entity_id TEXT NOT NULL,at TEXT NOT NULL,detail TEXT NOT NULL,previous_hash TEXT NOT NULL,event_hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_company_seq ON audit(company_id,seq);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT,'AUDIT_APPEND_ONLY'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT,'AUDIT_APPEND_ONLY'); END;
CREATE TRIGGER IF NOT EXISTS posted_journal_no_update BEFORE UPDATE ON objects WHEN OLD.kind='journal' AND json_extract(OLD.body,'$.state')='POSTED' BEGIN SELECT RAISE(ABORT,'POSTED_JOURNAL_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS posted_journal_no_delete BEFORE DELETE ON objects WHEN OLD.kind='journal' AND json_extract(OLD.body,'$.state')='POSTED' BEGIN SELECT RAISE(ABORT,'POSTED_JOURNAL_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS blob_no_update BEFORE UPDATE ON blobs BEGIN SELECT RAISE(ABORT,'EVIDENCE_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS blob_no_delete BEFORE DELETE ON blobs BEGIN SELECT RAISE(ABORT,'EVIDENCE_IMMUTABLE'); END;
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,company_id TEXT NOT NULL REFERENCES companies(id),transaction_id TEXT NOT NULL,input_revision INTEGER NOT NULL,state TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,lease_until INTEGER NOT NULL DEFAULT 0,result TEXT,error TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,UNIQUE(company_id,transaction_id,input_revision));
CREATE TABLE IF NOT EXISTS object_history(company_id TEXT NOT NULL,kind TEXT NOT NULL,id TEXT NOT NULL,revision INTEGER NOT NULL,body TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,archived_at TEXT NOT NULL,PRIMARY KEY(company_id,kind,id,revision));
CREATE TRIGGER IF NOT EXISTS object_revision_archive BEFORE UPDATE ON objects BEGIN INSERT INTO object_history(company_id,kind,id,revision,body,created_at,updated_at,archived_at) VALUES(OLD.company_id,OLD.kind,OLD.id,OLD.revision,OLD.body,OLD.created_at,OLD.updated_at,strftime('%Y-%m-%dT%H:%M:%fZ','now')); END;
CREATE TRIGGER IF NOT EXISTS history_no_update BEFORE UPDATE ON object_history BEGIN SELECT RAISE(ABORT,'HISTORY_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS history_no_delete BEFORE DELETE ON object_history BEGIN SELECT RAISE(ABORT,'HISTORY_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS stock_movement_no_update BEFORE UPDATE ON objects WHEN OLD.kind='stock_movement' BEGIN SELECT RAISE(ABORT,'STOCK_MOVEMENT_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS stock_movement_no_delete BEFORE DELETE ON objects WHEN OLD.kind='stock_movement' BEGIN SELECT RAISE(ABORT,'STOCK_MOVEMENT_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS automation_effect_no_update BEFORE UPDATE ON objects WHEN OLD.kind='automation_effect' BEGIN SELECT RAISE(ABORT,'AUTOMATION_EFFECT_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS automation_effect_no_delete BEFORE DELETE ON objects WHEN OLD.kind='automation_effect' BEGIN SELECT RAISE(ABORT,'AUTOMATION_EFFECT_IMMUTABLE'); END;
CREATE INDEX IF NOT EXISTS automation_effect_grant ON objects(company_id,json_extract(body,'$.grant_id')) WHERE kind='automation_effect';
CREATE UNIQUE INDEX IF NOT EXISTS posted_schedule_entry_unique ON objects(company_id,json_extract(body,'$.book_schedule_id'),json_extract(body,'$.book_schedule_key')) WHERE kind='journal' AND json_extract(body,'$.state')='POSTED' AND json_extract(body,'$.book_schedule_id') IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS posted_stock_entry_unique ON objects(company_id,json_extract(body,'$.inventory_reference')) WHERE kind='journal' AND json_extract(body,'$.state')='POSTED' AND json_extract(body,'$.inventory_reference') IS NOT NULL;

CREATE TABLE IF NOT EXISTS bolta_intents(
    id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL REFERENCES companies(id),
    environment TEXT NOT NULL CHECK(environment IN ('test')),
    crm_workspace_id TEXT NOT NULL,
    business_event_id TEXT NOT NULL,
    management_id TEXT NOT NULL,
    client_reference_id TEXT NOT NULL,
    operation TEXT NOT NULL CHECK(operation IN ('regular','termination','change_supply_cost','double_issuance','return_goods','correction','reverse')),
    state TEXT NOT NULL,
    payload TEXT NOT NULL CHECK(json_valid(payload)),
    original_issuance_key TEXT,
    business_registration_number TEXT NOT NULL,
    business_status TEXT,
    business_status_checked_at TEXT,
    recipient_email_hash TEXT NOT NULL,
    recipient_email_verified INTEGER NOT NULL CHECK(recipient_email_verified IN (0,1)),
    supply_evidence_ids TEXT NOT NULL CHECK(json_valid(supply_evidence_ids)),
    supply_evidence_unambiguous INTEGER NOT NULL CHECK(supply_evidence_unambiguous IN (0,1)),
    supply_total_krw INTEGER NOT NULL,
    clobe_source TEXT NOT NULL CHECK(clobe_source IN ('normalized_fixture','authorized_mcp')),
    clobe_snapshot_fresh INTEGER NOT NULL CHECK(clobe_snapshot_fresh IN (0,1)),
    clobe_coverage_complete INTEGER NOT NULL CHECK(clobe_coverage_complete IN (0,1)),
    clobe_reconciliation_complete INTEGER NOT NULL CHECK(clobe_reconciliation_complete IN (0,1)),
    issuance_eligible INTEGER NOT NULL CHECK(issuance_eligible IN (0,1)),
    dispatch_released INTEGER NOT NULL DEFAULT 0 CHECK(dispatch_released IN (0,1)),
    hold_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(company_id,environment,business_event_id),
    UNIQUE(company_id,environment,management_id),
    UNIQUE(environment,client_reference_id)
);
CREATE TABLE IF NOT EXISTS bolta_outbox(
    intent_id TEXT PRIMARY KEY REFERENCES bolta_intents(id),
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_token TEXT,
    lease_until INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bolta_legs(
    intent_id TEXT NOT NULL REFERENCES bolta_intents(id),
    company_id TEXT NOT NULL REFERENCES companies(id),
    environment TEXT NOT NULL CHECK(environment IN ('test')),
    role TEXT NOT NULL CHECK(role IN ('primary','corrected','cancellation')),
    issuance_key TEXT NOT NULL,
    state TEXT NOT NULL,
    nts_transaction_id TEXT,
    provider_code TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(intent_id,role),
    UNIQUE(environment,issuance_key)
);
CREATE TABLE IF NOT EXISTS bolta_webhook_inbox(
    environment TEXT NOT NULL CHECK(environment IN ('test')),
    event_id TEXT NOT NULL,
    company_id TEXT REFERENCES companies(id),
    event_type TEXT NOT NULL,
    issuance_key TEXT NOT NULL,
    payload TEXT NOT NULL CHECK(json_valid(payload)),
    state TEXT NOT NULL,
    received_at TEXT NOT NULL,
    applied_at TEXT,
    PRIMARY KEY(environment,event_id)
);
CREATE INDEX IF NOT EXISTS bolta_webhook_pending_key ON bolta_webhook_inbox(environment,issuance_key,state);
CREATE TABLE IF NOT EXISTS bolta_notices(
    id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL REFERENCES companies(id),
    intent_id TEXT NOT NULL REFERENCES bolta_intents(id),
    business_event_id TEXT NOT NULL,
    management_id TEXT NOT NULL,
    code TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(intent_id,code)
);

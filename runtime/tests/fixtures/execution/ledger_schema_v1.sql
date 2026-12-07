-- Ledger schema 1 exactly as HERMES-09a created it (test-only fixture for the 1 -> 2 migration).
CREATE TABLE binding (
            only_row INTEGER PRIMARY KEY CHECK (only_row = 1),
            provider TEXT NOT NULL, environment TEXT NOT NULL,
            account_id TEXT NOT NULL, account_alias TEXT, strategy TEXT NOT NULL,
            bound_at TEXT NOT NULL);
CREATE TABLE intents (
            intent_id TEXT PRIMARY KEY,
            client_order_id TEXT NOT NULL UNIQUE,
            request_id TEXT NOT NULL UNIQUE,
            provider TEXT NOT NULL, environment TEXT NOT NULL, account_id TEXT NOT NULL,
            strategy TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
            order_type TEXT NOT NULL, time_in_force TEXT NOT NULL,
            quantity TEXT NOT NULL, limit_price TEXT NOT NULL, notional TEXT NOT NULL,
            research_ticket_id TEXT,
            authorized_by TEXT NOT NULL, authorized_at TEXT NOT NULL,
            policy_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL, market_date TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('PREPARED', 'SUBMITTING', 'SUBMITTED', 'SUBMIT_UNKNOWN', 'ABANDONED')),
            status_at TEXT NOT NULL,
            broker_order_id TEXT,
            detail TEXT);
CREATE TABLE intent_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            intent_id TEXT NOT NULL REFERENCES intents(intent_id),
            at TEXT NOT NULL, kind TEXT NOT NULL,
            from_status TEXT, to_status TEXT, detail TEXT NOT NULL);
CREATE TABLE refusals (
            refusal_id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL, request_id TEXT, request_json TEXT NOT NULL, reasons_json TEXT NOT NULL);
CREATE TRIGGER binding_no_update BEFORE UPDATE ON binding BEGIN SELECT RAISE(ABORT, 'binding is fixed'); END;
CREATE TRIGGER binding_no_delete BEFORE DELETE ON binding BEGIN SELECT RAISE(ABORT, 'binding is fixed'); END;
CREATE TRIGGER intents_insert_bound BEFORE INSERT ON intents
            WHEN NEW.status != 'PREPARED'
              OR NOT EXISTS (SELECT 1 FROM binding WHERE provider = NEW.provider AND environment = NEW.environment
                             AND account_id = NEW.account_id AND strategy = NEW.strategy)
            BEGIN SELECT RAISE(ABORT, 'a new intent must be PREPARED and match the binding'); END;
CREATE TRIGGER intents_no_delete BEFORE DELETE ON intents BEGIN SELECT RAISE(ABORT, 'intents are kept'); END;
CREATE TRIGGER intents_terms_fixed BEFORE UPDATE ON intents WHEN NEW.intent_id IS NOT OLD.intent_id OR NEW.client_order_id IS NOT OLD.client_order_id OR NEW.request_id IS NOT OLD.request_id OR NEW.provider IS NOT OLD.provider OR NEW.environment IS NOT OLD.environment OR NEW.account_id IS NOT OLD.account_id OR NEW.strategy IS NOT OLD.strategy OR NEW.symbol IS NOT OLD.symbol OR NEW.side IS NOT OLD.side OR NEW.order_type IS NOT OLD.order_type OR NEW.time_in_force IS NOT OLD.time_in_force OR NEW.quantity IS NOT OLD.quantity OR NEW.limit_price IS NOT OLD.limit_price OR NEW.notional IS NOT OLD.notional OR NEW.research_ticket_id IS NOT OLD.research_ticket_id OR NEW.authorized_by IS NOT OLD.authorized_by OR NEW.authorized_at IS NOT OLD.authorized_at OR NEW.policy_sha256 IS NOT OLD.policy_sha256 OR NEW.created_at IS NOT OLD.created_at OR NEW.market_date IS NOT OLD.market_date
            BEGIN SELECT RAISE(ABORT, 'intent terms never change'); END;
CREATE TRIGGER intents_transitions BEFORE UPDATE OF status ON intents
            WHEN NEW.status IS NOT OLD.status AND NOT ((OLD.status = 'PREPARED' AND NEW.status = 'ABANDONED') OR (OLD.status = 'PREPARED' AND NEW.status = 'SUBMITTING') OR (OLD.status = 'SUBMITTING' AND NEW.status = 'SUBMITTED') OR (OLD.status = 'SUBMITTING' AND NEW.status = 'SUBMIT_UNKNOWN'))
            BEGIN SELECT RAISE(ABORT, 'transition not allowed'); END;
CREATE TRIGGER intent_events_no_update BEFORE UPDATE ON intent_events BEGIN SELECT RAISE(ABORT, 'intent_events is append-only'); END;
CREATE TRIGGER intent_events_no_delete BEFORE DELETE ON intent_events BEGIN SELECT RAISE(ABORT, 'intent_events is append-only'); END;
CREATE TRIGGER refusals_no_update BEFORE UPDATE ON refusals BEGIN SELECT RAISE(ABORT, 'refusals is append-only'); END;
CREATE TRIGGER refusals_no_delete BEFORE DELETE ON refusals BEGIN SELECT RAISE(ABORT, 'refusals is append-only'); END;

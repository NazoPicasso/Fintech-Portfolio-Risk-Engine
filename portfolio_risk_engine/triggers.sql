-- =====================================================================
-- Fintech Portfolio Risk Engine : triggers
--   1. Ledger integrity: transactions maintain holdings (average cost) and realised P&L
--   2. Alerting: new risk snapshots raise alerts on band changes / score spikes
-- =====================================================================
DROP TRIGGER IF EXISTS trg_txn_sell_check;
DROP TRIGGER IF EXISTS trg_txn_buy;
DROP TRIGGER IF EXISTS trg_txn_sell;
DROP TRIGGER IF EXISTS trg_snapshot_alerts;

-- Reject sells larger than the position
CREATE TRIGGER trg_txn_sell_check
BEFORE INSERT ON transactions
WHEN NEW.side = 'SELL'
 AND COALESCE((SELECT quantity FROM holdings
               WHERE portfolio_id = NEW.portfolio_id AND asset_id = NEW.asset_id), 0)
     < NEW.quantity * (1 - 1e-9)
BEGIN
    SELECT RAISE(ABORT, 'Insufficient holdings for SELL');
END;

-- BUY: upsert holding, recompute weighted-average cost
CREATE TRIGGER trg_txn_buy
AFTER INSERT ON transactions
WHEN NEW.side = 'BUY'
BEGIN
    INSERT INTO holdings (portfolio_id, asset_id, quantity, avg_cost)
    VALUES (NEW.portfolio_id, NEW.asset_id, NEW.quantity, NEW.price)
    ON CONFLICT (portfolio_id, asset_id) DO UPDATE SET
        avg_cost = (quantity * avg_cost + NEW.quantity * NEW.price) / (quantity + NEW.quantity),
        quantity = quantity + NEW.quantity;
END;

-- SELL: book realised P&L at average cost, then reduce the position
CREATE TRIGGER trg_txn_sell
AFTER INSERT ON transactions
WHEN NEW.side = 'SELL'
BEGIN
    INSERT INTO realized_pnl (txn_id, portfolio_id, asset_id, trade_date, quantity, proceeds, cost_basis, pnl)
    SELECT NEW.txn_id, NEW.portfolio_id, NEW.asset_id, NEW.trade_date, NEW.quantity,
           NEW.quantity * NEW.price,
           NEW.quantity * h.avg_cost,
           NEW.quantity * (NEW.price - h.avg_cost)
    FROM holdings h
    WHERE h.portfolio_id = NEW.portfolio_id AND h.asset_id = NEW.asset_id;

    UPDATE holdings
       SET quantity = MAX(0.0, quantity - NEW.quantity)
     WHERE portfolio_id = NEW.portfolio_id AND asset_id = NEW.asset_id;

    DELETE FROM holdings
     WHERE portfolio_id = NEW.portfolio_id AND asset_id = NEW.asset_id AND quantity <= 1e-9;
END;

-- Alerts on each new snapshot, compared with the previous snapshot of the same portfolio
CREATE TRIGGER trg_snapshot_alerts
AFTER INSERT ON risk_snapshots
BEGIN
    -- band worsened
    INSERT INTO risk_alerts (as_of_date, portfolio_id, alert_type, severity, message)
    SELECT NEW.as_of_date, NEW.portfolio_id, 'BAND_UP', 'HIGH',
           'Risk band rose from ' || p.risk_band || ' to ' || NEW.risk_band ||
           ' (score ' || ROUND(p.risk_score, 1) || ' -> ' || ROUND(NEW.risk_score, 1) || ')'
    FROM risk_snapshots p
    WHERE p.portfolio_id = NEW.portfolio_id
      AND p.as_of_date = (SELECT MAX(as_of_date) FROM risk_snapshots
                          WHERE portfolio_id = NEW.portfolio_id AND as_of_date < NEW.as_of_date)
      AND (CASE NEW.risk_band WHEN 'LOW' THEN 1 WHEN 'MODERATE' THEN 2 WHEN 'HIGH' THEN 3 ELSE 4 END)
        > (CASE p.risk_band   WHEN 'LOW' THEN 1 WHEN 'MODERATE' THEN 2 WHEN 'HIGH' THEN 3 ELSE 4 END)
      AND ABS(NEW.risk_score - p.risk_score) >= (SELECT value FROM risk_config WHERE key = 'alert_band_buffer');

    -- band improved
    INSERT INTO risk_alerts (as_of_date, portfolio_id, alert_type, severity, message)
    SELECT NEW.as_of_date, NEW.portfolio_id, 'BAND_DOWN', 'INFO',
           'Risk band fell from ' || p.risk_band || ' to ' || NEW.risk_band ||
           ' (score ' || ROUND(p.risk_score, 1) || ' -> ' || ROUND(NEW.risk_score, 1) || ')'
    FROM risk_snapshots p
    WHERE p.portfolio_id = NEW.portfolio_id
      AND p.as_of_date = (SELECT MAX(as_of_date) FROM risk_snapshots
                          WHERE portfolio_id = NEW.portfolio_id AND as_of_date < NEW.as_of_date)
      AND (CASE NEW.risk_band WHEN 'LOW' THEN 1 WHEN 'MODERATE' THEN 2 WHEN 'HIGH' THEN 3 ELSE 4 END)
        < (CASE p.risk_band   WHEN 'LOW' THEN 1 WHEN 'MODERATE' THEN 2 WHEN 'HIGH' THEN 3 ELSE 4 END)
      AND ABS(NEW.risk_score - p.risk_score) >= (SELECT value FROM risk_config WHERE key = 'alert_band_buffer');

    -- sharp one-period rise in score
    INSERT INTO risk_alerts (as_of_date, portfolio_id, alert_type, severity, message)
    SELECT NEW.as_of_date, NEW.portfolio_id, 'SCORE_SPIKE', 'MEDIUM',
           'Risk score jumped ' || ROUND(NEW.risk_score - p.risk_score, 1) || ' pts (' ||
           ROUND(p.risk_score, 1) || ' -> ' || ROUND(NEW.risk_score, 1) || ')'
    FROM risk_snapshots p
    WHERE p.portfolio_id = NEW.portfolio_id
      AND p.as_of_date = (SELECT MAX(as_of_date) FROM risk_snapshots
                          WHERE portfolio_id = NEW.portfolio_id AND as_of_date < NEW.as_of_date)
      AND NEW.risk_score - p.risk_score >= (SELECT value FROM risk_config WHERE key = 'alert_score_jump');

    -- crossed into the extreme zone
    INSERT INTO risk_alerts (as_of_date, portfolio_id, alert_type, severity, message)
    SELECT NEW.as_of_date, NEW.portfolio_id, 'EXTREME_RISK', 'HIGH',
           'Risk score ' || ROUND(NEW.risk_score, 1) || ' is above the extreme threshold of ' ||
           (SELECT value FROM risk_config WHERE key = 'alert_extreme')
    WHERE NEW.risk_score >= (SELECT value FROM risk_config WHERE key = 'alert_extreme')
      AND COALESCE((SELECT p.risk_score FROM risk_snapshots p
                    WHERE p.portfolio_id = NEW.portfolio_id
                      AND p.as_of_date = (SELECT MAX(as_of_date) FROM risk_snapshots
                                          WHERE portfolio_id = NEW.portfolio_id AND as_of_date < NEW.as_of_date)), 0)
          < (SELECT value FROM risk_config WHERE key = 'alert_extreme');
END;

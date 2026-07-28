pub mod metrics;
use crate::store::metrics::{MetricEvent, StatsFilter, StatsReport};
use rusqlite::{Connection, params};
use std::{
    path::Path,
    sync::{Arc, Mutex},
};

#[derive(Clone)]
pub struct Store {
    conn: Arc<Mutex<Connection>>,
}
impl Store {
    pub fn open(path: &Path) -> Result<Self, String> {
        let c = Connection::open(path).map_err(|_| "persistence unavailable")?;
        c.execute_batch("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000; CREATE TABLE IF NOT EXISTS metric_events (id INTEGER PRIMARY KEY, timestamp INTEGER NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, avoided INTEGER NOT NULL, checkpoint_cost INTEGER NOT NULL, net INTEGER NOT NULL);").map_err(|_|"persistence migration failed")?;
        Ok(Self {
            conn: Arc::new(Mutex::new(c)),
        })
    }
    pub fn memory() -> Self {
        Self::open(Path::new(":memory:")).expect("memory sqlite")
    }
    pub fn record_usage(&self, e: MetricEvent) -> Result<(), String> {
        let c = self.conn.lock().map_err(|_| "persistence unavailable")?;
        c.execute("INSERT INTO metric_events(timestamp,provider,model,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,avoided,checkpoint_cost,net) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",params![e.timestamp,e.provider,e.model,e.input_tokens,e.output_tokens,e.cache_read_tokens,e.cache_write_tokens,e.estimated_avoided_tokens,e.checkpoint_cost_micro_usd,e.estimated_net_savings_micro_usd]).map_err(|_|"persistence write failed")?;
        Ok(())
    }
    pub fn stats(&self, _: StatsFilter) -> Result<StatsReport, String> {
        let c = self.conn.lock().map_err(|_| "persistence unavailable")?;
        c.query_row("SELECT count(*),coalesce(sum(input_tokens),0),coalesce(sum(avoided),0),coalesce(sum(net),0) FROM metric_events",[],|r|Ok(StatsReport{schema_version:1,event_count:r.get(0)?,provider_reported_input_tokens:r.get(1)?,estimated_avoided_tokens:r.get(2)?,estimated_net_savings_micro_usd:r.get(3)?})).map_err(|_|"persistence read failed".to_string())
    }
}

pub mod metrics;
#[derive(Default, Clone)]
pub struct Store {
    pub events: std::sync::Arc<std::sync::Mutex<Vec<metrics::MetricEvent>>>,
}
impl Store {
    pub fn record_usage(&self, event: metrics::MetricEvent) -> Result<(), String> {
        self.events
            .lock()
            .map_err(|_| "persistence unavailable")?
            .push(event);
        Ok(())
    }
}

use std::collections::HashMap;
#[derive(Default)]
pub struct Scheduler {
    deadlines: HashMap<String, (u64, u64)>,
}
impl Scheduler {
    pub fn schedule(&mut self, key: String, generation: u64, deadline_secs: u64) {
        self.deadlines.insert(key, (generation, deadline_secs));
    }
    pub fn due(&self, key: &str, generation: u64, now: u64) -> bool {
        self.deadlines
            .get(key)
            .is_some_and(|(g, d)| *g == generation && now >= *d)
    }
    pub fn cancel(&mut self, key: &str) {
        self.deadlines.remove(key);
    }
}

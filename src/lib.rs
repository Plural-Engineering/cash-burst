#![forbid(unsafe_code)]
//! Cash Burst local daemon primitives. Persistent state deliberately excludes prompts and credentials.
pub mod checkpoint;
pub mod cli;
pub mod config;
pub mod error;
pub mod integrations;
pub mod model;
pub mod provider;
pub mod proxy;
pub mod scheduler;
pub mod service;
pub mod sessions;
pub mod store;

//! Rust port of the predict.fun BTC 15-minute model-taker bot.
//!
//! Scope note: the hot path (feeds -> model -> decision) is Rust. Live order
//! signing stays on the Python `predict-sdk` path for now — the Predict Account
//! is a ZeroDev Kernel smart wallet needing ERC-1271 (`0x01` + ECDSA_VALIDATOR)
//! signatures, which cost real money to get right the first time. This binary
//! is dry-run only until that path is separately ported and validated.

pub mod config;
pub mod decision;
pub mod model;
pub mod venue;

/// Live WebSocket/REST plumbing. Gated so the pricing core stays buildable
/// (and testable) without a system linker toolchain for the async stack.
#[cfg(feature = "live")]
pub mod feeds;

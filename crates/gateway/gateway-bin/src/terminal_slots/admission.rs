//! The controller sends only numerical, applied scheduler settings. Decisions
//! that need a real session (not an asserted client label) are taken by the
//! guest while it owns the claim lock. Never copy a client-supplied policy.
use super::{GatewayDataPlane, HeaderValue, Value};
use scheduler_proto::AnthropicQuotaPolicy;
use serde::Serialize;
use std::collections::BTreeMap;
use vm2_core::routing::capacity;

const TIERS: [&str; 8] = [
    "default",
    "pro",
    "max",
    "max_5x",
    "max_20x",
    "team",
    "team_premium",
    "enterprise",
];

#[derive(Serialize)]
struct Tier {
    turns: u32,
    sessions: u32,
    extra: u32,
    rpm: u32,
    five: f64,
    week: f64,
    daily: u32,
    hourly: u32,
}

#[derive(Serialize)]
struct Policy {
    v: u8,
    day: u64,
    grace: f64,
    new: f64,
    stop: f64,
    tiers: BTreeMap<&'static str, Tier>,
}

// Preserve scheduler-core's support for both ratios and percentages.
fn fraction(value: f64) -> f64 {
    if !value.is_finite() {
        return 1.0;
    }
    (if value > 1.5 { value / 100.0 } else { value }).clamp(0.0, 1.0)
}

fn tier(routing: &Value, applied: &AnthropicQuotaPolicy, name: &str) -> Tier {
    let account = match name {
        "max_20x" => "anthropic_ultra",
        "max" | "max_5x" => "anthropic_max",
        "team_premium" => "anthropic_team_premium",
        _ => "anthropic_pro",
    };
    let row = capacity::row(routing, account);
    let cap = |key: &str, low: u32, high: u32| {
        row[key]
            .as_f64()
            .filter(|v| v.is_finite() && v.fract() == 0.0)
            .map(|v| v as u32)
            .unwrap_or_else(|| capacity::STANDARD[account][key].as_u64().unwrap_or(0) as u32)
            .clamp(low, high)
    };
    let plan = if name == "team_premium" { "team" } else { name };
    let rules = applied.resolve_tier_policy(Some(plan));
    let policy = &applied.quota;
    let gate = &policy.daily_session_gate;
    let daily_tier = AnthropicQuotaPolicy::resolve_daily_session_tier(Some(plan));
    let mut turns = if name == "default" {
        4
    } else {
        cap("max_concurrency", 1, 256)
    };
    if rules.max_concurrency > 0 {
        turns = turns.min(rules.max_concurrency);
    }
    Tier {
        turns,
        sessions: if name == "default" {
            4
        } else {
            cap("session_slots", 1, 20)
        },
        extra: if name == "default" {
            0
        } else {
            cap("sticky_overflow", 0, 20)
        },
        rpm: rules.max_rpm,
        five: if policy.block_on_5h {
            fraction(rules.limit_5h)
        } else {
            0.0
        },
        week: if policy.block_on_7d {
            fraction(rules.limit_7d)
        } else {
            0.0
        },
        daily: if gate.enabled {
            gate.tier_limits.get(daily_tier).copied().unwrap_or(0)
        } else {
            0
        },
        hourly: if gate.enabled {
            gate.hourly_tier_limits
                .get(daily_tier)
                .copied()
                .unwrap_or(0)
        } else {
            0
        },
    }
}

fn encode(routing: &Value, applied: &AnthropicQuotaPolicy, now: u64) -> Option<HeaderValue> {
    let quota = &applied.quota;
    let day = scheduler_core::daily_gate::day_bucket_id(
        now,
        quota.daily_session_gate.reset_timezone.as_str(),
    );
    let policy = Policy {
        v: 1,
        day,
        grace: quota.gate_overshoot.clamp(0.0, 0.10),
        new: if quota.exhaustion_guard {
            fraction(quota.exhaustion_guard_new_session)
        } else {
            0.0
        },
        stop: if quota.exhaustion_guard {
            fraction(quota.exhaustion_guard_stop)
        } else {
            0.0
        },
        tiers: TIERS
            .into_iter()
            .map(|name| (name, tier(routing, applied, name)))
            .collect(),
    };
    let buf = serde_json::to_vec(&policy).ok()?;
    if buf.len() > 3072 {
        return None;
    }
    HeaderValue::from_bytes(&buf).ok()
}

pub(super) fn header(dp: &GatewayDataPlane) -> Option<HeaderValue> {
    let config = dp.engine.config_snapshot();
    let routing = dp.fleet_store.routing();
    let default_policy = AnthropicQuotaPolicy::default();
    let policy = config
        .raw
        .anthropic_quota
        .as_ref()
        .unwrap_or(&default_policy);
    encode(&routing.raw, policy, crate::proxy::current_time_ms())
}

#[cfg(test)]
mod tests;

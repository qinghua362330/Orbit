use super::super::controls;
use super::*;
use serde_json::json;

#[test]
fn guest_contract_matches_the_real_capacities_and_numeric_quota_policy() {
    let raw = encode(
        &json!({}),
        &AnthropicQuotaPolicy::default(),
        20_000 * 86_400_000,
    )
    .unwrap();
    assert!(raw.as_bytes().iter().all(u8::is_ascii_graphic));
    let guest: Value = serde_json::from_str(include_str!(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../terminal/slot/fixtures/admission-v1.json"
    )))
    .unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(raw.as_bytes()).unwrap(),
        guest
    );
    for (plan, kind, rate, seat) in [
        ("pro", "pro", "", ""),
        ("team", "team", "", "team_standard"),
        ("team_premium", "team", "", "team_premium"),
        ("max_5x", "max", "default_claude_max_5x", ""),
        ("max_20x", "max", "default_claude_max_20x", ""),
    ] {
        let vm = json!({"subscription_type":kind, "rate_limit_tier":rate,
            "verified_subscription":{"subscription_type":kind,"seat_tier":seat}});
        let name = capacity::claude_key(&vm, None);
        let row = &capacity::STANDARD[name];
        assert_eq!(
            guest["tiers"][plan]["turns"], row["max_concurrency"],
            "{plan}"
        );
        assert_eq!(guest["tiers"][plan]["sessions"], row["session_slots"]);
        assert_eq!(guest["tiers"][plan]["extra"], row["sticky_overflow"]);
    }
}

#[test]
fn live_tier_override_does_not_raise_a_lower_plan_and_gate_uses_original_day() {
    let route = json!({"capacity_defaults":{"anthropic_max":{
        "max_concurrency":9, "session_slots":7, "sticky_overflow":1
    }}, "extra":"must-not-leave-the-gateway"});
    let mut applied = AnthropicQuotaPolicy::default();
    applied.tiers.max.max_concurrency = 8;
    applied.tiers.max.max_rpm = 23;
    applied.tiers.max.limit_5h = 90.0;
    applied.quota.block_on_7d = false;
    applied.quota.exhaustion_guard = true;
    applied.quota.exhaustion_guard_new_session = 87.0;
    applied.quota.gate_overshoot = 0.75;
    let gate = &mut applied.quota.daily_session_gate;
    gate.enabled = true;
    gate.tier_limits.insert("max_5x".into(), 31);
    gate.hourly_tier_limits.insert("team".into(), 17);
    gate.reset_timezone = "Asia/Shanghai".into();
    let raw = encode(&route, &applied, 4_000_000_000).unwrap();
    assert!(!raw.to_str().unwrap().contains("must-not"));
    let wire: Value = serde_json::from_slice(raw.as_bytes()).unwrap();
    let max = &wire["tiers"]["max_5x"];
    assert_eq!(
        max,
        &json!({"turns":8, "sessions":7, "extra":1, "rpm":23,
        "five":0.9, "week":0.0, "daily":31, "hourly":0})
    );
    assert_eq!(wire["tiers"]["team_premium"]["hourly"], 17);
    assert_eq!(wire["tiers"]["pro"]["rpm"], 0);
    assert_eq!(wire["new"], 0.87);
    assert_eq!(wire["grace"], 0.1);
    assert_eq!(
        wire["day"],
        scheduler_core::daily_gate::day_bucket_id(4_000_000_000, "Asia/Shanghai")
    );
    applied.tiers.max.max_concurrency = 16;
    assert_eq!(tier(&route, &applied, "max").turns, 9);
    assert_eq!(fraction(f64::NAN), 1.0);
}

#[test]
fn cached_projection_is_strict_private_and_does_not_export_account_data() {
    let mut sample = json!({"plan":{"status":"ok","subscription_type":"max","rate_limit_tier":"default_claude_max_20x"},
        "max_turns":12, "quota":{"status":"ok","checked_at_ms":42,"stale":false,
        "five_hour":{"used_percentage":12.5}}});
    let read = |s: &Value| controls::capacity(s.to_string().as_bytes());
    let (cap, view) = read(&sample).unwrap();
    assert_eq!(cap, 12);
    assert_eq!(view["five_hour"]["used_percentage"], 12.5);
    assert!(view.get("plan").is_none());
    assert!(controls::sanitized("capacity", sample.to_string().as_bytes()).is_none());
    assert!(!controls::handles("capacity"));
    sample["plan"] = json!({"status":"busy"});
    assert_eq!(read(&sample).unwrap().0, 4);
    for bad in [json!(0), json!(13), json!(false), json!("12")] {
        sample["max_turns"] = bad;
        assert!(read(&sample).is_none());
    }
    sample["max_turns"] = json!(2);
    sample["plan"]["email"] = json!("untrusted");
    assert!(read(&sample).is_none());
    assert!(controls::capacity(&vec![b' '; controls::MAX_REPLY + 1]).is_none());
}

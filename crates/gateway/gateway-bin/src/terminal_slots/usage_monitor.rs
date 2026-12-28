//! Additional work inside the existing leader's usage-probe job. No independent
//! timer, detached tasks, client keys, account data or inference endpoints.

use super::{Worker, controls, proxy_guard, queue, workers::ReadySlot};
use crate::proxy::current_time_ms;
use bytes::Bytes;
use futures_util::{StreamExt, stream::FuturesUnordered};
use http::{Method, StatusCode};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    sync::{Arc, Weak},
    time::Duration,
};
use tokio::{sync::Mutex, time::Instant};
use vm2_oauth::usage_monitor::{UsageProbeConfig, reset_probe_at};

// Like the original monitor, bound work per pass and back off from 1 to 15 min.
const MAX_BATCH: usize = 64;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Call {
    Runtime,
    Cached,
    Legacy,
    Refresh,
}

impl Call {
    fn request(self, slot: &ReadySlot) -> Option<(Method, String, Bytes)> {
        if Worker::for_id(&slot.id).ok()? != slot.worker {
            return None;
        }
        let path = |action: &str| format!("/{}/v1/{action}", slot.id);
        Some(match self {
            Self::Runtime => (Method::GET, path("runtime"), Bytes::new()),
            Self::Cached => (Method::GET, path("capacity"), Bytes::new()),
            Self::Legacy => (Method::GET, path("quota"), Bytes::new()),
            Self::Refresh => {
                let since = slot.since.filter(|n| (1..1 << 53).contains(n))?;
                let body = json!({
                    "refresh": true, "if_since": since, "if_proxy_id": slot.proxy_id
                });
                (Method::POST, path("quota"), Bytes::from(body.to_string()))
            }
        })
    }
}

#[async_trait::async_trait]
trait Controller: Sync {
    async fn read(&self, slot: &ReadySlot, call: Call) -> Option<(StatusCode, Vec<u8>)>;
}

struct Loopback;

#[async_trait::async_trait]
impl Controller for Loopback {
    async fn read(&self, slot: &ReadySlot, call: Call) -> Option<(StatusCode, Vec<u8>)> {
        let (method, path, body) = call.request(slot)?;
        let mut res = slot
            .worker
            .backend()
            .ok()?
            .send(method, &path, "", None, body)
            .await
            .ok()?;
        if res.status() != StatusCode::OK {
            // Keep the status only. Never copy controller diagnostics.
            return Some((res.status(), Vec::new()));
        }
        if res
            .content_length()
            .is_some_and(|size| size > controls::MAX_REPLY as u64)
        {
            return None;
        }
        let mut buf = Vec::new();
        while let Some(chunk) = res.chunk().await.ok()? {
            if chunk.len() > controls::MAX_REPLY - buf.len() {
                return None;
            }
            buf.extend_from_slice(&chunk);
        }
        Some((StatusCode::OK, buf))
    }
}

// /runtime is served locally without opening a relay. Don't request a session
// listing, login record or detailed subscription just to decide eligibility.
#[derive(Deserialize)]
struct Runtime {
    id: String,
    mode: String,
    state: String,
    active: u64,
    since: u64,
    #[serde(deserialize_with = "Option::deserialize")]
    proxy_id: Option<String>,
}

impl Runtime {
    fn eligible(&self, target: &ReadySlot) -> bool {
        self.id == target.id
            && self.mode == "native"
            && self.state == "ready"
            && self.active == 0
            && Some(self.since) == target.since
            && self.proxy_id == target.proxy_id
    }
}

/// The guest's "stale" display bit uses a fixed five minutes. Use the actual
/// observation time and the administrator's stale interval for scheduling.
fn due(sample: &Value, id: &str, cfg: &UsageProbeConfig, now: u64) -> bool {
    match sample["status"].as_str() {
        Some("ok") => {}
        Some("empty" | "unavailable" | "timeout" | "limited") => return true,
        _ => return false,
    }
    let Some(at) = sample["checked_at_ms"].as_u64() else {
        return false;
    };
    let elapsed = |key: &str| {
        let ms = sample[key]["resets_at"].as_u64()?.checked_mul(1_000)?;
        (at < ms && ms <= now).then_some(ms)
    };
    if let Some(reset) = elapsed("five_hour") {
        let account = json!({"unified":{"headers":{"5h":{"reset":reset}}}});
        return reset_probe_at(Some(&account), &json!({"id":id}), cfg, now as f64)
            .is_none_or(|deadline| deadline <= now as f64);
    }
    now.saturating_sub(at) >= cfg.stale_sec as u64 * 1_000
        || ["seven_day", "seven_day_sonnet", "seven_day_opus"]
            .iter()
            .any(|k| elapsed(k).is_some())
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Outcome {
    Healthy,
    Skip,
    Failed,
}

struct Pass<'a> {
    cfg: &'a UsageProbeConfig,
    guard: &'a proxy_guard::ProxyGuard,
    controller: &'a dyn Controller,
    current: &'a (dyn Fn() -> bool + Sync),
}

impl Pass<'_> {
    async fn check(&self, slot: &Arc<ReadySlot>) -> Option<Outcome> {
        let eligible = || {
            (self.current)() && self.guard.quota_permitted(slot) && !queue::has_traffic(&slot.id)
        };
        if !eligible() {
            return Some(Outcome::Skip);
        }
        let (StatusCode::OK, raw) = self.controller.read(slot, Call::Runtime).await? else {
            return None;
        };
        let row = controls::object::<Runtime>(&raw)?;
        if !row.eligible(slot) || !eligible() {
            return Some(Outcome::Skip);
        }
        let started = Instant::now();
        let cached = match self.controller.read(slot, Call::Cached).await? {
            (StatusCode::OK, raw) => {
                let (turns, quota) = controls::capacity(&raw)?;
                if !eligible() {
                    return Some(Outcome::Skip);
                }
                queue::observe(slot, turns, started);
                quota
            }
            // Old workers and guests only offer the read-only quota view.
            // Never turn an authentication, parsing or transport error into
            // a second request, or infer an approval from an absent reading.
            (StatusCode::NOT_FOUND | StatusCode::METHOD_NOT_ALLOWED, _) if eligible() => {
                let (StatusCode::OK, raw) = self.controller.read(slot, Call::Legacy).await? else {
                    return None;
                };
                controls::sanitized("quota", &raw)?
            }
            _ => return None,
        };
        if !due(&cached, &slot.id, self.cfg, current_time_ms()) {
            return Some(if cached["status"] == "ok" {
                Outcome::Healthy
            } else {
                Outcome::Skip
            });
        }
        if !eligible() {
            return Some(Outcome::Skip);
        }
        // The worker pins the generation, then the guest checks idle state
        // and first-party login immediately before the official get_usage.
        let raw = match self.controller.read(slot, Call::Refresh).await? {
            (StatusCode::OK, raw) => raw,
            // A turn may have won the worker lease after the cached read.
            // Skip this tick without increasing or clearing prior backoff.
            (StatusCode::CONFLICT, _) => return Some(Outcome::Skip),
            _ => return None,
        };
        let value = controls::sanitized("quota", &raw)?;
        Some(match value["status"].as_str() {
            Some("ok") if !due(&value, &slot.id, self.cfg, current_time_ms()) => Outcome::Healthy,
            Some("busy" | "signed_out" | "unsupported") => Outcome::Skip,
            _ => Outcome::Failed,
        })
    }

    async fn timed(&self, slot: Arc<ReadySlot>) -> (Arc<ReadySlot>, Outcome) {
        let timeout = Duration::from_millis(self.cfg.timeout_ms as u64);
        let outcome = tokio::time::timeout(timeout, self.check(&slot))
            .await
            .ok()
            .flatten()
            .unwrap_or(Outcome::Failed);
        (slot, outcome)
    }
}

struct Backoff {
    slot: Weak<ReadySlot>,
    delay: Duration,
    until: Instant,
}

#[derive(Default)]
struct State {
    started: bool,
    cursor: String,
    failures: HashMap<String, Backoff>,
}

impl State {
    fn record(&mut self, slot: &Arc<ReadySlot>, outcome: Outcome) {
        match outcome {
            Outcome::Skip => {}
            Outcome::Healthy => {
                self.failures.remove(&slot.id);
            }
            Outcome::Failed => {
                let delay = self
                    .failures
                    .get(&slot.id)
                    .map_or(Duration::from_secs(60), |old| old.delay * 2)
                    .min(Duration::from_secs(900));
                self.failures.insert(
                    slot.id.clone(),
                    Backoff {
                        slot: Arc::downgrade(slot),
                        delay,
                        until: Instant::now() + delay,
                    },
                );
            }
        }
    }
}

#[derive(Default)]
pub(crate) struct Monitor(Mutex<State>);

impl Monitor {
    pub(crate) fn disabled(&self) {
        if let Ok(mut state) = self.0.try_lock() {
            state.started = false;
        }
    }

    pub(crate) async fn run(&self, cfg: &UsageProbeConfig, current: impl Fn() -> bool + Sync) {
        self.scan(Pass {
            cfg,
            guard: proxy_guard::shared(),
            controller: &Loopback,
            current: &current,
        })
        .await;
    }

    async fn scan(&self, pass: Pass<'_>) {
        let Ok(mut state) = self.0.try_lock() else {
            return;
        };
        if !pass.cfg.enabled || !(pass.current)() {
            return;
        }
        if !std::mem::replace(&mut state.started, true) && !pass.cfg.run_on_start {
            return;
        }
        let mut targets = pass.guard.quota_targets();
        state.failures.retain(|_, old| old.slot.strong_count() > 0);
        let cursor = targets.partition_point(|s| s.id <= state.cursor);
        targets.rotate_left(cursor);
        let mut pending = targets.into_iter();
        let mut running = FuturesUnordered::new();
        let mut budget = MAX_BATCH;
        let end = Instant::now() + Duration::from_secs(pass.cfg.interval_sec as u64);
        let concurrency = pass.cfg.concurrency.clamp(1, 8) as usize;
        while (pass.current)() {
            while running.len() < concurrency && budget > 0 && Instant::now() < end {
                let Some(target) = pending.next() else { break };
                state.cursor.clone_from(&target.id);
                if let Some(old) = state.failures.get(&target.id) {
                    if !old.slot.ptr_eq(&Arc::downgrade(&target)) {
                        state.failures.remove(&target.id);
                    } else if Instant::now() < old.until {
                        continue;
                    }
                }
                budget -= 1;
                running.push(pass.timed(target));
            }
            let Some((slot, outcome)) = running.next().await else {
                break;
            };
            state.record(&slot, outcome);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use futures_util::poll;
    use parking_lot::Mutex as Lock;
    use std::{
        future::ready,
        sync::atomic::{AtomicBool, AtomicUsize, Ordering},
    };
    use tokio::time::{advance, sleep};

    fn config() -> UsageProbeConfig {
        UsageProbeConfig {
            enabled: true,
            ..Default::default()
        }
    }

    fn slot(i: usize) -> ReadySlot {
        ReadySlot {
            worker: Worker::Local,
            id: format!("slot{}", 3600 + i),
            proxy_id: None,
            since: Some(100),
        }
    }

    async fn inventory(guard: &proxy_guard::ProxyGuard, n: usize) -> proxy_guard::Leader<'_> {
        let leader = guard.activate();
        leader.reconcile(
            leader.revision().unwrap(),
            Worker::Local,
            Some(
                (0..n)
                    .map(|i| {
                        let s = slot(i);
                        (s.id.clone(), s)
                    })
                    .collect(),
            ),
        );
        assert!(guard.quota_targets().is_empty());
        while let Some(check) = leader.claim_local() {
            check
                .run(ready(proxy_guard::Entry {
                    ok: true,
                    checked_at: Instant::now(),
                    binding_ms: 0,
                    proxy_ms: None,
                    host_ms: None,
                }))
                .await;
        }
        leader
    }

    fn sample(at: u64) -> Value {
        json!({"status":"ok", "checked_at_ms":at,"stale":false,
            "five_hour":{"used_percentage":37,"resets_at":null}})
    }

    #[derive(Default)]
    struct Fake {
        calls: Lock<Vec<Call>>,
        rejection: Option<(Call, StatusCode)>,
        runtime: Option<Value>,
        cached: Option<Value>,
        latency: Duration,
        completed: AtomicUsize,
        revoke_after_read: bool,
        revoked: AtomicBool,
    }

    #[async_trait::async_trait]
    impl Controller for Fake {
        async fn read(&self, slot: &ReadySlot, call: Call) -> Option<(StatusCode, Vec<u8>)> {
            self.calls.lock().push(call);
            if let Some((action, status)) = self.rejection
                && action == call
            {
                return Some((status, Vec::new()));
            }
            let value = match call {
                Call::Runtime => self.runtime.clone().unwrap_or_else(|| {
                    json!({
                        "id":slot.id, "mode":"native", "state":"ready", "active":0,
                        "since":slot.since, "proxy_id":slot.proxy_id,
                    })
                }),
                Call::Cached | Call::Legacy => {
                    if self.revoke_after_read {
                        self.revoked.store(true, Ordering::SeqCst);
                    }
                    let quota = self
                        .cached
                        .clone()
                        .unwrap_or_else(|| json!({"status":"empty","stale":false}));
                    if call == Call::Legacy {
                        quota
                    } else {
                        json!({"plan":{"status":"unknown"}, "max_turns":4, "quota":quota})
                    }
                }
                Call::Refresh => {
                    sleep(self.latency).await;
                    self.completed.fetch_add(1, Ordering::SeqCst);
                    sample(current_time_ms())
                }
            };
            Some((StatusCode::OK, serde_json::to_vec(&value).ok()?))
        }
    }

    impl Fake {
        async fn run(
            &self,
            monitor: &Monitor,
            guard: &proxy_guard::ProxyGuard,
            cfg: &UsageProbeConfig,
        ) {
            monitor
                .scan(Pass {
                    cfg,
                    guard,
                    controller: self,
                    current: &|| !self.revoked.load(Ordering::SeqCst),
                })
                .await;
        }
    }

    #[test]
    fn only_fixed_internal_endpoints_and_a_complete_generation_are_allowed() {
        let mut target = slot(0);
        for (action, path) in [
            (Call::Runtime, "/slot3600/v1/runtime"),
            (Call::Cached, "/slot3600/v1/capacity"),
            (Call::Legacy, "/slot3600/v1/quota"),
        ] {
            assert_eq!(
                action.request(&target),
                Some((Method::GET, path.to_owned(), Bytes::new()))
            );
        }
        let (method, path, body) = Call::Refresh.request(&target).unwrap();
        assert_eq!(method, Method::POST);
        assert_eq!(path, "/slot3600/v1/quota");
        assert_eq!(
            serde_json::from_slice::<Value>(&body).unwrap(),
            json!({"refresh":true,"if_since":100,"if_proxy_id":null})
        );
        assert!(controls::check_body("quota", &body).is_err());
        target.since = None;
        assert!(Call::Refresh.request(&target).is_none());
        target = slot(0);
        target.worker = Worker::Cluster;
        assert!(Call::Refresh.request(&target).is_none());
        target.worker = Worker::Local;
        target.id = "slot/../messages".into();
        assert!(Call::Cached.request(&target).is_none());
    }

    #[test]
    fn live_staleness_and_reset_delay_override_the_fixed_display_age() {
        let now = 1_800_000_000_000;
        let mut cfg = config();
        let mut value = sample(now - 301_000);
        assert!(due(&value, "slot", &cfg, now));
        cfg.stale_sec = 600;
        value["stale"] = json!(true);
        assert!(!due(&value, "slot", &cfg, now));
        value["five_hour"]["resets_at"] = json!(now / 1000 - 5);
        assert!(due(&value, "slot", &cfg, now));
        cfg.reset_delay_sec = 60;
        cfg.reset_jitter_sec = 10;
        assert!(!due(&value, "slot", &cfg, now));
        assert!(due(&value, "slot", &cfg, now + 70_000));
        value["checked_at_ms"] = json!(now);
        assert!(!due(&value, "slot", &cfg, now + 70_000));
        value["seven_day"] = json!({"resets_at":now/1000+1});
        assert!(due(&value, "slot", &cfg, now + 2_000));
    }

    #[tokio::test(start_paused = true)]
    async fn disabled_cold_start_ambiguous_identity_or_a_changed_config_never_refresh() {
        let guard = proxy_guard::ProxyGuard::default();
        let _leader = inventory(&guard, 1).await;
        let monitor = Monitor::default();
        let fake = Fake::default();
        let mut cfg = UsageProbeConfig::default();
        fake.run(&monitor, &guard, &cfg).await;
        cfg.enabled = true;
        cfg.run_on_start = false;
        fake.run(&monitor, &guard, &cfg).await;
        assert!(fake.calls.lock().is_empty());
        fake.run(&monitor, &guard, &cfg).await;
        assert_eq!(
            *fake.calls.lock(),
            [Call::Runtime, Call::Cached, Call::Refresh]
        );
        monitor.disabled();
        fake.run(&monitor, &guard, &cfg).await;
        assert_eq!(fake.calls.lock().len(), 3);
        for (key, bad) in [
            ("id", json!("slot3601")),
            ("mode", json!("demo")),
            ("mode", json!("deepseek")),
            ("active", json!(1)),
            ("since", json!(99)),
            ("proxy_id", json!("different")),
            ("state", json!("stopped")),
        ] {
            let mut row = json!({"id":"slot3600","mode":"native","state":"ready","active":0,"since":100,"proxy_id":null});
            row[key] = bad;
            let fake = Fake {
                runtime: Some(row),
                ..Default::default()
            };
            fake.run(&monitor, &guard, &cfg).await;
            assert_eq!(*fake.calls.lock(), [Call::Runtime]);
        }
        let fake = Fake {
            revoke_after_read: true,
            ..Default::default()
        };
        fake.run(&monitor, &guard, &cfg).await;
        assert_eq!(*fake.calls.lock(), [Call::Runtime, Call::Cached]);
    }

    #[tokio::test(start_paused = true)]
    async fn only_old_controllers_retry_the_safe_cached_read() {
        let guard = proxy_guard::ProxyGuard::default();
        let _leader = inventory(&guard, 1).await;
        for status in [
            StatusCode::NOT_FOUND,
            StatusCode::METHOD_NOT_ALLOWED,
            StatusCode::FORBIDDEN,
            StatusCode::BAD_GATEWAY,
        ] {
            let fake = Fake {
                cached: Some(sample(current_time_ms())),
                rejection: Some((Call::Cached, status)),
                ..Default::default()
            };
            fake.run(&Monitor::default(), &guard, &config()).await;
            let mut expected = vec![Call::Runtime, Call::Cached];
            if matches!(
                status,
                StatusCode::NOT_FOUND | StatusCode::METHOD_NOT_ALLOWED
            ) {
                expected.push(Call::Legacy);
            }
            assert_eq!(*fake.calls.lock(), expected);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn never_probe_fresh_unsigned_busy_or_untrusted_samples() {
        let guard = proxy_guard::ProxyGuard::default();
        let _leader = inventory(&guard, 1).await;
        for cached in [
            sample(current_time_ms()),
            json!({"status":"signed_out","stale":false}),
            json!({"status":"unsupported","stale":false}),
            json!({"status":"busy","stale":false}),
            json!({"status":"empty","stale":false,"unknown":true}),
        ] {
            let fake = Fake {
                cached: Some(cached),
                ..Default::default()
            };
            fake.run(&Monitor::default(), &guard, &config()).await;
            assert_eq!(*fake.calls.lock(), [Call::Runtime, Call::Cached]);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn only_current_verified_and_visible_generations_are_eligible() {
        let guard = proxy_guard::ProxyGuard::default();
        let leader = inventory(&guard, 1).await;
        let target = guard.quota_targets().pop().unwrap();
        assert!(guard.quota_permitted(&target));
        leader.reconcile(leader.revision().unwrap(), Worker::Local, None);
        assert!(!guard.quota_permitted(&target));
        assert!(guard.quota_targets().is_empty());
        let _new = inventory(&guard, 1).await;
        assert!(!guard.quota_permitted(&target));
        let current = guard.quota_targets().pop().unwrap();
        advance(proxy_guard::TTL).await;
        assert!(!guard.quota_permitted(&current));
        assert!(guard.quota_targets().is_empty());
        guard.stop();
        assert!(!guard.quota_permitted(&current));
    }

    #[tokio::test(start_paused = true)]
    async fn bounded_parallelism_and_cancellation_without_detached_work() {
        let guard = proxy_guard::ProxyGuard::default();
        let _leader = inventory(&guard, 5).await;
        let monitor = Monitor::default();
        let fake = Fake {
            latency: Duration::from_secs(1),
            ..Default::default()
        };
        let cfg = config();
        {
            let task = fake.run(&monitor, &guard, &cfg);
            tokio::pin!(task);
            assert!(poll!(task.as_mut()).is_pending());
            fake.run(&monitor, &guard, &cfg).await;
            assert_eq!(
                fake.calls
                    .lock()
                    .iter()
                    .filter(|&&c| c == Call::Refresh)
                    .count(),
                2
            );
        }
        advance(Duration::from_secs(2)).await;
        assert_eq!(fake.completed.load(Ordering::SeqCst), 0);
        let start = Instant::now();
        fake.run(&monitor, &guard, &cfg).await;
        assert_eq!(fake.completed.load(Ordering::SeqCst), 5);
        assert_eq!(start.elapsed(), Duration::from_secs(3));
    }

    #[tokio::test(start_paused = true)]
    async fn only_scheduled_refresh_conflicts_skip_without_changing_backoff() {
        let guard = proxy_guard::ProxyGuard::default();
        let _leader = inventory(&guard, 1).await;
        let target = guard.quota_targets().pop().unwrap();
        let cfg = config();
        for (call, status, expected) in [
            (Call::Refresh, StatusCode::CONFLICT, Outcome::Skip),
            (Call::Runtime, StatusCode::CONFLICT, Outcome::Failed),
            (Call::Cached, StatusCode::CONFLICT, Outcome::Failed),
            (
                Call::Refresh,
                StatusCode::TOO_MANY_REQUESTS,
                Outcome::Failed,
            ),
            (
                Call::Refresh,
                StatusCode::INTERNAL_SERVER_ERROR,
                Outcome::Failed,
            ),
        ] {
            let fake = Fake {
                rejection: Some((call, status)),
                ..Default::default()
            };
            let pass = Pass {
                cfg: &cfg,
                guard: &guard,
                controller: &fake,
                current: &|| true,
            };
            let (_, outcome) = pass.timed(target.clone()).await;
            assert_eq!(outcome, expected, "{call:?} {status}");
            let mut state = State::default();
            state.record(&target, Outcome::Failed);
            state.record(&target, outcome);
            let delay = if expected == Outcome::Skip { 60 } else { 120 };
            assert_eq!(state.failures[&target.id].delay, Duration::from_secs(delay));
        }
    }

    #[tokio::test(start_paused = true)]
    async fn timeouts_back_off_per_generation_and_clear_on_success() {
        let guard = proxy_guard::ProxyGuard::default();
        let _leader = inventory(&guard, 1).await;
        let monitor = Monitor::default();
        let fake = Fake {
            latency: Duration::from_secs(15),
            ..Default::default()
        };
        let cfg = UsageProbeConfig {
            timeout_ms: 10_000,
            ..config()
        };
        let start = Instant::now();
        fake.run(&monitor, &guard, &cfg).await;
        assert_eq!(start.elapsed(), Duration::from_secs(10));
        fake.run(&monitor, &guard, &cfg).await;
        assert_eq!(fake.calls.lock().len(), 3);
        let old = guard.quota_targets().pop().unwrap();
        {
            let mut state = monitor.0.lock().await;
            for seconds in [120, 240, 480, 900, 900] {
                state.record(&old, Outcome::Failed);
                assert_eq!(state.failures[&old.id].delay, Duration::from_secs(seconds));
            }
        }
        let _next = inventory(&guard, 1).await;
        let fresh = Fake::default();
        fresh.run(&monitor, &guard, &cfg).await;
        assert_eq!(fresh.completed.load(Ordering::SeqCst), 1);
        assert!(monitor.0.lock().await.failures.is_empty());
    }
}

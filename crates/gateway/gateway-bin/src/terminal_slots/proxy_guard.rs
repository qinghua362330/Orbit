//! Slot-scoped egress checks. A successful, authenticated model listing can
//! start a bounded check ahead of the first turn. Inference joins that check
//! or runs it inline. No timer, retry or probe across a binding change.

use std::collections::HashMap;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;
use tokio::sync::{Mutex as AsyncMutex, Semaphore};
use tokio::time::Instant;

const MAX_WARM_CHECKS: usize = 4;

/// A working binding is trusted this long.
pub const TTL: Duration = Duration::from_secs(60);
/// A failing binding is retried only after this pause.
pub const NEGATIVE_TTL: Duration = Duration::from_secs(10);

pub fn shared() -> &'static ProxyGuard {
    static GUARD: OnceLock<ProxyGuard> = OnceLock::new();
    GUARD.get_or_init(ProxyGuard::default)
}

/// One cached verdict for one slot.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Entry {
    pub ok: bool,
    pub egress_ip: Option<String>,
    pub error: Option<String>,
    pub checked_at: Instant,
}

impl Entry {
    pub fn allow(egress_ip: String, now: Instant) -> Self {
        Self {
            ok: true,
            egress_ip: Some(egress_ip),
            error: None,
            checked_at: now,
        }
    }

    /// A slot without a binding: allowed, and never probed.
    pub fn unbound(now: Instant) -> Self {
        Self {
            ok: true,
            egress_ip: None,
            error: None,
            checked_at: now,
        }
    }

    pub fn reject(error: impl Into<String>, now: Instant) -> Self {
        Self {
            ok: false,
            egress_ip: None,
            error: Some(error.into()),
            checked_at: now,
        }
    }
}

/// The window a verdict stays usable. Failure expires sooner.
pub fn fresh(entry: &Entry, now: Instant, ttl: Duration, negative_ttl: Duration) -> bool {
    let age = now.saturating_duration_since(entry.checked_at);
    age < if entry.ok { ttl } else { negative_ttl }
}

/// Compare a measured egress address with what the binding promised.
///
/// `expect` is the proxy row's last known exit address. Without one, the
/// measured address must at least differ from the host's own address, so a
/// broken proxy can never pass by silently leaving directly.
pub fn decide(egress: &str, expect: &str, host: Option<&str>) -> Result<(), String> {
    let egress = egress.trim();
    if egress.is_empty() {
        return Err("未能通过代理取得出口 IP。".to_owned());
    }
    let expect = expect.trim();
    if !expect.is_empty() {
        return if egress == expect {
            Ok(())
        } else {
            Err(format!("出口 IP {egress} 与绑定代理的 {expect} 不一致。"))
        };
    }
    match host.map(str::trim).filter(|h| !h.is_empty()) {
        Some(host) if host == egress => Err(format!("出口 IP 仍是宿主地址 {egress}，代理未生效。")),
        Some(_) => Ok(()),
        None => Err("无法确认宿主出口 IP，已拒绝请求。".to_owned()),
    }
}

// Only canonical terminal IDs, never keys, request bodies or proxy credentials,
// reach the registry. An Arc is one generation. Detaching it invalidates both
// a cached verdict and any checks that are still awaiting the network.
type Generation = Arc<AsyncMutex<Option<Entry>>>;

#[derive(Debug, Default)]
struct Slot {
    generation: Generation,
    changing: usize,
}

pub(super) struct Decision {
    generation: Generation,
    entry: Entry,
}

#[derive(Debug)]
pub struct ProxyGuard {
    ttl: Duration,
    negative_ttl: Duration,
    slots: Mutex<HashMap<String, Slot>>,
    warm_checks: Arc<Semaphore>,
    host: Mutex<Option<(String, Instant)>>,
}

/// Reject dispatch while a binding write is pending. Even a cancelled or
/// unsuccessful write may have changed the controller before the reply.
#[must_use]
pub(super) struct Change<'a> {
    guard: &'a ProxyGuard,
    slot: &'a str,
}

impl Drop for Change<'_> {
    fn drop(&mut self) {
        if let Ok(mut slots) = self.guard.slots.lock()
            && let Some(state) = slots.get_mut(self.slot)
        {
            state.changing -= 1;
            if state.changing == 0 {
                slots.remove(self.slot);
            }
        }
    }
}

impl Default for ProxyGuard {
    fn default() -> Self {
        Self::new(TTL, NEGATIVE_TTL)
    }
}

impl ProxyGuard {
    pub fn new(ttl: Duration, negative_ttl: Duration) -> Self {
        Self {
            ttl,
            negative_ttl,
            slots: Mutex::new(HashMap::new()),
            warm_checks: Arc::new(Semaphore::new(MAX_WARM_CHECKS)),
            host: Mutex::new(None),
        }
    }

    pub(super) fn changing<'a>(&'a self, slot: &'a str) -> Change<'a> {
        if let Ok(mut slots) = self.slots.lock() {
            slots.entry(slot.to_owned()).or_default().changing += 1;
        }
        Change { guard: self, slot }
    }

    fn generation(&self, id: &str) -> Option<Generation> {
        let mut slots = self.slots.lock().ok()?;
        let slot = slots.entry(id.to_owned()).or_default();
        (slot.changing == 0).then(|| slot.generation.clone())
    }

    fn current(&self, id: &str, generation: &Generation) -> bool {
        self.slots.lock().is_ok_and(|slots| {
            slots
                .get(id)
                .is_some_and(|slot| slot.changing == 0 && Arc::ptr_eq(&slot.generation, generation))
        })
    }

    fn valid(&self, entry: &Entry) -> bool {
        fresh(entry, Instant::now(), self.ttl, self.negative_ttl)
    }

    /// Check once more before dispatch if a billing reservation yielded.
    pub(super) fn permits(&self, id: &str, decision: &Decision) -> bool {
        decision.entry.ok && self.valid(&decision.entry) && self.current(id, &decision.generation)
    }

    /// Acquire only this generation's mutex across I/O. Cancellation drops the
    /// mutex, allowing a waiter to check the binding itself. No model request
    /// is sent until this check has completed successfully.
    pub(super) async fn check(
        &self,
        id: &str,
        probe: impl Future<Output = Entry>,
    ) -> Option<Decision> {
        let generation = self.generation(id)?;
        let mut cached = generation.lock().await;
        if !self.current(id, &generation) {
            return None;
        }
        let entry = match cached.as_ref().filter(|entry| self.valid(entry)) {
            Some(entry) => entry.clone(),
            None => {
                let entry = probe.await;
                *cached = Some(entry.clone());
                entry
            }
        };
        drop(cached);
        self.current(id, &generation)
            .then_some(Decision { generation, entry })
    }

    /// Reserve the lock and the global budget *before* spawning, with no queue.
    /// An old task can only write to its detached generation after a rebind.
    pub(super) fn prewarm(
        &self,
        id: &str,
        probe: impl Future<Output = Entry> + Send + 'static,
    ) -> bool {
        let Some(generation) = self.generation(id) else {
            return false;
        };
        let Ok(mut cached) = generation.try_lock_owned() else {
            return false;
        };
        if cached.as_ref().is_some_and(|entry| self.valid(entry)) {
            return false;
        }
        let Ok(permit) = self.warm_checks.clone().try_acquire_owned() else {
            return false;
        };
        tokio::spawn(async move {
            let _permit = permit;
            *cached = Some(probe.await);
        });
        true
    }

    pub fn host_addr(&self, now: Instant) -> Option<String> {
        let cached = self.host.lock().ok()?;
        cached
            .as_ref()
            .filter(|(_, at)| now.saturating_duration_since(*at) < Duration::from_secs(300))
            .map(|(ip, _)| ip.clone())
    }

    pub fn remember_host(&self, ip: String, now: Instant) {
        if let Ok(mut host) = self.host.lock() {
            *host = Some((ip, now));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    fn success() -> Entry {
        Entry::allow("203.0.113.9".to_owned(), Instant::now())
    }

    async fn unexpected() -> Entry {
        panic!("unexpected probe");
    }

    #[tokio::test(start_paused = true)]
    async fn a_fresh_working_verdict_is_reused_without_probing() {
        let guard = ProxyGuard::default();
        let first = guard.check("slot1", async { success() }).await.unwrap();
        assert!(guard.permits("slot1", &first));
        tokio::time::advance(Duration::from_secs(59)).await;
        assert!(!guard.prewarm("slot1", unexpected()));
        let second = guard.check("slot1", unexpected()).await.unwrap();
        assert_eq!(first.entry, second.entry);
        assert!(guard.permits("slot1", &second));
    }

    #[tokio::test(start_paused = true)]
    async fn a_stale_verdict_triggers_exactly_one_new_probe() {
        let guard = ProxyGuard::default();
        let first = guard.check("slot1", async { success() }).await.unwrap();
        tokio::time::advance(TTL).await;
        assert!(!guard.permits("slot1", &first));
        let probes = AtomicUsize::new(0);
        let check = || {
            guard.check("slot1", async {
                probes.fetch_add(1, Ordering::SeqCst);
                tokio::task::yield_now().await;
                success()
            })
        };
        let (a, b, c) = tokio::join!(check(), check(), check());
        for decision in [a, b, c] {
            assert!(guard.permits("slot1", &decision.unwrap()));
        }
        assert_eq!(probes.load(Ordering::SeqCst), 1);
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_probe_is_rejected_and_negative_cached_briefly() {
        let guard = ProxyGuard::default();
        assert!(guard.prewarm("slot1", async {
            Entry::reject("connection refused", Instant::now())
        }));
        let failed = guard.check("slot1", unexpected()).await.unwrap();
        assert!(!guard.permits("slot1", &failed));
        assert_eq!(failed.entry.error.as_deref(), Some("connection refused"));
        tokio::time::advance(NEGATIVE_TTL - Duration::from_millis(1)).await;
        assert!(!guard.prewarm("slot1", unexpected()));
        let cached = guard.check("slot1", unexpected()).await.unwrap();
        assert_eq!(cached.entry, failed.entry);
        tokio::time::advance(Duration::from_millis(1)).await;
        let allowed = guard.check("slot1", async { success() }).await.unwrap();
        assert!(guard.permits("slot1", &allowed));
    }

    #[tokio::test]
    async fn a_matching_probe_becomes_a_passing_verdict_for_that_slot_only() {
        let guard = ProxyGuard::default();
        let first = guard.check("slot1", async { success() }).await.unwrap();
        assert_eq!(first.entry.egress_ip.as_deref(), Some("203.0.113.9"));
        assert!(!guard.permits("slot2", &first));
        let blocked = guard
            .check("slot2", async {
                let error = decide("198.51.100.7", "203.0.113.9", None).unwrap_err();
                Entry::reject(error, Instant::now())
            })
            .await
            .unwrap();
        assert!(!guard.permits("slot2", &blocked));
        assert!(guard.permits("slot1", &first));
    }

    #[tokio::test]
    async fn clearing_a_slot_forgets_its_verdict() {
        let guard = ProxyGuard::default();
        let first = guard.check("slot1", async { success() }).await.unwrap();
        let second = guard.check("slot2", async { success() }).await.unwrap();
        let one = guard.changing("slot1");
        let two = guard.changing("slot1");
        assert!(!guard.permits("slot1", &first));
        assert!(!guard.prewarm("slot1", unexpected()));
        drop(one);
        assert!(guard.check("slot1", unexpected()).await.is_none());
        drop(two);
        let renewed = guard.check("slot1", async { success() }).await.unwrap();
        assert!(guard.permits("slot1", &renewed));
        assert!(!guard.permits("slot1", &first));
        assert!(guard.permits("slot2", &second));
    }

    #[tokio::test]
    async fn stale_probe_and_waiter_are_both_rejected_across_a_binding_change() {
        let guard = ProxyGuard::default();
        let (start, started) = tokio::sync::oneshot::channel();
        let (finish, finished) = tokio::sync::oneshot::channel();
        let old = guard.check("slot1", async {
            start.send(()).unwrap();
            finished.await.unwrap();
            success()
        });
        let waiting = guard.check("slot1", unexpected());
        let rebind = async {
            started.await.unwrap();
            drop(guard.changing("slot1"));
            let fresh = guard
                .check("slot1", async {
                    Entry::reject("new binding failed", Instant::now())
                })
                .await
                .unwrap();
            assert!(!guard.permits("slot1", &fresh));
            finish.send(()).unwrap();
        };
        let (before, waiter, ()) = tokio::join!(biased; old, waiting, rebind);
        assert!(before.is_none() && waiter.is_none());
        let current = guard.check("slot1", unexpected()).await.unwrap();
        assert!(!guard.permits("slot1", &current));
    }

    #[tokio::test]
    async fn catalog_prewarms_only_once_and_does_not_block_other_slots() {
        let guard = ProxyGuard::default();
        let (finish, finished) = tokio::sync::oneshot::channel();
        assert!(guard.prewarm("slot1", async move {
            finished.await.unwrap();
            success()
        }));
        for _ in 0..10 {
            assert!(!guard.prewarm("slot1", unexpected()));
        }
        let other = guard.check("slot2", async { success() }).await.unwrap();
        assert!(guard.permits("slot2", &other));
        finish.send(()).unwrap();
        let joined = guard.check("slot1", unexpected()).await.unwrap();
        assert!(guard.permits("slot1", &joined));
    }

    #[tokio::test]
    async fn warm_budget_is_reserved_before_spawn_and_does_not_queue() {
        let guard = ProxyGuard::default();
        let mut senders = Vec::new();
        for n in 0..MAX_WARM_CHECKS {
            let (tx, rx) = tokio::sync::oneshot::channel();
            assert!(guard.prewarm(&format!("slot{n}"), async move {
                rx.await.unwrap();
                success()
            }));
            senders.push(tx);
        }
        assert!(!guard.prewarm("slot9", unexpected()));
        // Real dispatch is independent of the background budget.
        let real = guard.check("slot9", async { success() }).await.unwrap();
        assert!(guard.permits("slot9", &real));
        for (n, tx) in senders.into_iter().enumerate() {
            tx.send(()).unwrap();
            guard
                .check(&format!("slot{n}"), unexpected())
                .await
                .unwrap();
        }
        assert_eq!(guard.warm_checks.available_permits(), MAX_WARM_CHECKS);
    }

    #[tokio::test]
    async fn a_late_catalog_probe_cannot_overwrite_a_new_binding() {
        let guard = ProxyGuard::default();
        let (finish, finished) = tokio::sync::oneshot::channel();
        let old = guard.generation("slot1").unwrap();
        assert!(guard.prewarm("slot1", async move {
            finished.await.unwrap();
            success()
        }));
        drop(guard.changing("slot1"));
        let reject = guard
            .check("slot1", async {
                Entry::reject("wrong exit", Instant::now())
            })
            .await
            .unwrap();
        finish.send(()).unwrap();
        // Wait for the background write on the retired generation.
        drop(old.lock().await);
        let check = guard.check("slot1", unexpected()).await.unwrap();
        assert_eq!(check.entry, reject.entry);
        assert!(!guard.permits("slot1", &check));
    }

    #[tokio::test]
    async fn a_cancelled_foreground_probe_does_not_poison_the_next_call() {
        let guard = ProxyGuard::default();
        {
            let check = guard.check("slot1", std::future::pending::<Entry>());
            tokio::pin!(check);
            let mut cx = std::task::Context::from_waker(std::task::Waker::noop());
            assert!(check.as_mut().poll(&mut cx).is_pending());
            assert!(!guard.prewarm("slot1", unexpected()));
        }
        let retried = guard.check("slot1", async { success() }).await.unwrap();
        assert!(guard.permits("slot1", &retried));
    }

    #[test]
    fn a_measured_address_must_match_the_expected_one() {
        assert_eq!(decide("203.0.113.9", "203.0.113.9", None), Ok(()));
        assert_eq!(
            decide(" 203.0.113.9\n", "203.0.113.9", Some("198.51.100.1")),
            Ok(())
        );
        let mismatch = decide("198.51.100.7", "203.0.113.9", None).unwrap_err();
        assert!(mismatch.contains("198.51.100.7") && mismatch.contains("203.0.113.9"));
        assert!(decide("  ", "203.0.113.9", None).is_err());
    }

    #[test]
    fn without_a_known_exit_address_the_host_address_must_change() {
        assert_eq!(decide("203.0.113.9", "", Some("198.51.100.1")), Ok(()));
        assert!(decide("198.51.100.1", "", Some("198.51.100.1")).is_err());
        assert!(decide("203.0.113.9", "", None).is_err());
        assert!(decide("203.0.113.9", "  ", Some(" ")).is_err());
    }

    #[test]
    fn the_host_address_is_cached_for_five_minutes() {
        let guard = ProxyGuard::new(TTL, NEGATIVE_TTL);
        let now = Instant::now();
        assert!(guard.host_addr(now).is_none());
        guard.remember_host("198.51.100.1".to_owned(), now);
        assert_eq!(
            guard.host_addr(now + Duration::from_secs(299)).as_deref(),
            Some("198.51.100.1")
        );
        assert!(guard.host_addr(now + Duration::from_secs(300)).is_none());
    }
}

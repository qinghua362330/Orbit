//! The leader's local controller scanner. No per-request work is scheduled
//! here and no guest relay, login, SSH session or model is opened.
use super::{
    EGRESS_TIMEOUT, Instant, Worker, probe_binding,
    proxy_guard::{self, Entry, Leader, ProxyGuard},
    workers::ReadySlot,
};
use futures_util::{StreamExt, stream::FuturesUnordered};
use std::{collections::BTreeMap, sync::Arc, time::Duration};
use tokio::sync::{Mutex, Semaphore};

const MAX_CHECKS: usize = 4;
// No proxy or explicit local egress: still verify the loopback binding,
// even when all internet checks are blocked. Keep both queues bounded.
const MAX_LOCAL_CHECKS: usize = 2;
const SCAN_INTERVAL: Duration = Duration::from_secs(2);
const HOST_TTL: Duration = Duration::from_secs(300);
type Inventory = Option<BTreeMap<String, ReadySlot>>;

pub(super) fn elapsed_ms(start: Instant) -> u64 {
    start.elapsed().as_millis().min(u64::MAX as u128) as u64
}

/// One host check per leader across all slots without a known expected IP.
/// This mutex belongs to the monitor only, never to an inference request.
pub(super) struct HostCache {
    cached: Mutex<Option<(Option<String>, Instant)>>,
    outbound: Semaphore,
}

impl Default for HostCache {
    fn default() -> Self {
        Self {
            cached: Mutex::default(),
            outbound: Semaphore::new(MAX_CHECKS),
        }
    }
}

impl HostCache {
    /// A check with an unknown expected IP may need two network calls.
    /// Count the shared host lookup toward the same outbound limit.
    async fn measure(
        &self,
        probe: impl Future<Output = Result<String, String>>,
    ) -> (Option<String>, Option<u64>) {
        let Ok(_permit) = self.outbound.acquire().await else {
            return (None, None);
        };
        let start = Instant::now();
        (probe.await.ok(), Some(elapsed_ms(start)))
    }

    async fn address(
        &self,
        probe: impl Future<Output = Result<String, String>>,
    ) -> (Option<String>, Option<u64>) {
        let mut cached = self.cached.lock().await;
        if let Some((address, checked)) = &*cached {
            let ttl = if address.is_some() {
                HOST_TTL
            } else {
                proxy_guard::NEGATIVE_TTL
            };
            if checked.elapsed() < ttl {
                return (address.clone(), None);
            }
        }
        let start = Instant::now();
        let (address, ms) = self.measure(probe).await;
        *cached = Some((address.clone(), start));
        (address, ms)
    }

    pub(super) async fn verify(
        &self,
        expect: &str,
        proxy: impl Future<Output = Result<String, String>>,
        host: impl Future<Output = Result<String, String>>,
    ) -> (bool, Option<u64>, Option<u64>) {
        let proxy_check = self.measure(proxy);
        let host_check = async {
            if expect.trim().is_empty() {
                self.address(host).await
            } else {
                (None, None)
            }
        };
        let checks = async { tokio::join!(proxy_check, host_check) };
        let Ok(((egress, proxy_ms), (direct, host_ms))) =
            tokio::time::timeout(EGRESS_TIMEOUT, checks).await
        else {
            return (false, None, None);
        };
        let ok = egress.is_some_and(|ip| proxy_guard::decide(&ip, expect, direct.as_deref()));
        (ok, proxy_ms, host_ms)
    }
}

/// Register synchronously so the first request after activation may wait for
/// discovery even if Tokio has not polled the scanner yet.
pub(crate) fn activate() -> impl Future<Output = ()> {
    let guard = proxy_guard::shared();
    let leader = guard.activate();
    async move {
        let host = HostCache::default();
        let workers: Vec<_> = [Worker::Local, Worker::Cluster]
            .into_iter()
            .filter(|worker| worker.backend().is_ok())
            .collect();
        run(guard, leader, &workers, Worker::ready, |slot| {
            let host = &host;
            async move { probe_binding(&slot, host).await }
        })
        .await;
    }
}

pub(crate) fn stop() {
    proxy_guard::shared().stop();
}

/// Futures stay inside the registered leader task. Aborting that task
/// cancels all scans and checks; a superseded leader cannot publish.
async fn run<S, P>(
    guard: &ProxyGuard,
    leader: Leader<'_>,
    workers: &[Worker],
    scan: impl Fn(Worker) -> S,
    probe: impl Fn(Arc<ReadySlot>) -> P,
) where
    S: Future<Output = Inventory>,
    P: Future<Output = Entry>,
{
    if workers.is_empty() {
        return;
    }
    let mut scans = FuturesUnordered::new();
    let mut checks = FuturesUnordered::new();
    let mut local_checks = FuturesUnordered::new();
    let mut next = Instant::now();
    while leader.revision().is_some() {
        while checks.len() < MAX_CHECKS
            && let Some(check) = leader.claim()
        {
            let task = probe(Arc::clone(&check.target));
            checks.push(check.run(task));
        }
        while local_checks.len() < MAX_LOCAL_CHECKS
            && let Some(check) = leader.claim_local()
        {
            let task = probe(Arc::clone(&check.target));
            local_checks.push(check.run(task));
        }
        let due = leader.next_due(
            checks.len() < MAX_CHECKS,
            local_checks.len() < MAX_LOCAL_CHECKS,
        );
        tokio::select! {
            // An individual retry is independent of the scan interval.
            _ = tokio::time::sleep_until(due.unwrap_or(next)), if due.is_some() => {}
            _ = async {
                tokio::select! {
                    _ = tokio::time::sleep_until(next) => {},
                    _ = guard.wake.notified() => {},
                }
            }, if scans.is_empty() => {
                let Some(revision) = leader.revision() else { return };
                next = Instant::now() + SCAN_INTERVAL;
                for &worker in workers {
                    let inventory = scan(worker);
                    scans.push(async move { (revision, worker, inventory.await) });
                }
            }
            Some((revision, worker, inventory)) = scans.next(), if !scans.is_empty() => {
                leader.reconcile(revision, worker, inventory);
            }
            Some(()) = checks.next(), if !checks.is_empty() => {}
            Some(()) = local_checks.next(), if !local_checks.is_empty() => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::terminal_slots::proxy_guard::Unready;
    use std::future::{pending, ready};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use tokio::time::{advance, sleep};

    async fn synthetic(ms: u64, ip: &str) -> Result<String, String> {
        sleep(Duration::from_millis(ms)).await;
        Ok(ip.into())
    }

    async fn unexpected() -> Result<String, String> {
        panic!("unexpected host check");
    }

    #[tokio::test(start_paused = true)]
    async fn missing_expected_address_checks_in_parallel_shares_host_and_expires_at_five_minutes() {
        let host = HostCache::default();
        let start = Instant::now();
        let (a, b) = tokio::join!(
            biased;
            host.verify(
                "",
                synthetic(800, "203.0.113.11"),
                synthetic(500, "198.51.100.2")
            ),
            host.verify("", synthetic(700, "203.0.113.12"), unexpected())
        );
        assert_eq!(a, (true, Some(800), Some(500)));
        assert_eq!(b, (true, Some(700), None));
        assert_eq!(start.elapsed(), Duration::from_millis(800));
        advance(HOST_TTL - start.elapsed() - Duration::from_millis(1)).await;
        assert_eq!(
            host.address(unexpected()).await,
            (Some("198.51.100.2".into()), None)
        );
        advance(Duration::from_millis(1)).await;
        assert_eq!(
            host.address(synthetic(60, "198.51.100.3")).await,
            (Some("198.51.100.3".into()), Some(60))
        );
    }

    #[tokio::test(start_paused = true)]
    async fn the_shared_host_query_counts_toward_the_four_outbound_requests() {
        let host = HostCache::default();
        let active = AtomicUsize::new(0);
        let peak = AtomicUsize::new(0);
        let calls = AtomicUsize::new(0);
        let probe = |ip: &'static str| {
            let (active, peak, calls) = (&active, &peak, &calls);
            async move {
                calls.fetch_add(1, Ordering::SeqCst);
                let n = active.fetch_add(1, Ordering::SeqCst) + 1;
                peak.fetch_max(n, Ordering::SeqCst);
                let result = synthetic(20, ip).await;
                active.fetch_sub(1, Ordering::SeqCst);
                result
            }
        };
        let start = Instant::now();
        let jobs = (0..4).map(|_| host.verify("", probe("203.0.113.9"), probe("198.51.100.1")));
        let results = futures_util::future::join_all(jobs).await;
        assert!(results.iter().all(|r| r.0 && r.1 == Some(20)));
        assert_eq!(results.iter().filter(|r| r.2 == Some(20)).count(), 1);
        assert_eq!(calls.load(Ordering::SeqCst), 5);
        assert_eq!(peak.load(Ordering::SeqCst), 4);
        assert_eq!(start.elapsed(), Duration::from_millis(40));
    }

    #[tokio::test(start_paused = true)]
    async fn expected_address_never_queries_host_and_stalled_checks_are_bounded() {
        let host = HostCache::default();
        let ok = host
            .verify("203.0.113.9", synthetic(8, "203.0.113.9"), unexpected())
            .await;
        assert_eq!(ok, (true, Some(8), None));
        let start = Instant::now();
        let failed = host.verify("", pending(), pending()).await;
        assert_eq!(failed, (false, None, None));
        assert_eq!(start.elapsed(), EGRESS_TIMEOUT);
        let mismatch = host
            .verify(
                "",
                synthetic(10, "203.0.113.9"),
                synthetic(30, "203.0.113.9"),
            )
            .await;
        assert!(!mismatch.0);
    }

    fn inventory(n: usize) -> Inventory {
        Some(
            (1..=n)
                .map(|i| {
                    let id = if i == 1 {
                        "slot".to_owned()
                    } else {
                        format!("slot{i}")
                    };
                    (
                        id.clone(),
                        ReadySlot {
                            worker: Worker::Local,
                            id,
                            proxy_id: Some("px-1".into()),
                            since: Some(1),
                        },
                    )
                })
                .collect(),
        )
    }

    fn success() -> Entry {
        Entry {
            ok: true,
            checked_at: Instant::now(),
            binding_ms: 1,
            proxy_ms: None,
            host_ms: None,
        }
    }

    #[tokio::test(start_paused = true)]
    async fn immediate_scan_limits_concurrency_serves_every_slot_and_never_probes_for_a_request() {
        let guard = ProxyGuard::default();
        let start = Instant::now();
        let active = AtomicUsize::new(0);
        let calls = AtomicUsize::new(0);
        let highest = AtomicUsize::new(0);
        let n = MAX_CHECKS * 2 + 1;
        let scanner = run(
            &guard,
            guard.activate(),
            &[Worker::Local],
            |_| ready(inventory(n)),
            |_| async {
                calls.fetch_add(1, Ordering::SeqCst);
                let count = active.fetch_add(1, Ordering::SeqCst) + 1;
                highest.fetch_max(count, Ordering::SeqCst);
                sleep(Duration::from_millis(70)).await;
                active.fetch_sub(1, Ordering::SeqCst);
                success()
            },
        );
        let client = async {
            let deadline = start + Duration::from_secs(1);
            for id in inventory(n).unwrap().keys() {
                let d = guard.read(id, deadline).await.unwrap();
                assert!(guard.permits(id, &d));
            }
            assert!(start.elapsed() < SCAN_INTERVAL);
            assert_eq!(highest.load(Ordering::SeqCst), MAX_CHECKS);
            assert_eq!(calls.load(Ordering::SeqCst), n);
            for _ in 0..100 {
                assert!(guard.read("slot", deadline).await.unwrap().cached);
            }
            assert_eq!(calls.load(Ordering::SeqCst), n);
            guard.stop();
        };
        tokio::join!(scanner, client);
        assert!(matches!(
            guard.read("slot", Instant::now()).await,
            Err(Unready::Changed)
        ));
    }

    #[tokio::test(start_paused = true)]
    async fn four_blocked_proxies_cannot_starve_unbound_or_local_binding_checks() {
        let guard = ProxyGuard::default();
        let start = Instant::now();
        let mut rows = inventory(9).unwrap();
        rows.get_mut("slot6").unwrap().proxy_id = None;
        rows.get_mut("slot7").unwrap().proxy_id = Some("px-local".into());
        rows.get_mut("slot8").unwrap().proxy_id = Some("px-local-abc".into());
        rows.get_mut("slot9").unwrap().proxy_id = None;
        #[derive(Default)]
        struct Counts {
            active: AtomicUsize,
            peak: AtomicUsize,
            calls: AtomicUsize,
        }
        let proxies = Counts::default();
        let local = Counts::default();
        let blocked = tokio::sync::Semaphore::new(0);
        let scanner = run(
            &guard,
            guard.activate(),
            &[Worker::Local],
            |_| ready(Some(rows.clone())),
            |slot| {
                let local_only = matches!(slot.id.as_str(), "slot6" | "slot7" | "slot8" | "slot9");
                let counts = if local_only { &local } else { &proxies };
                let blocked = &blocked;
                async move {
                    counts.calls.fetch_add(1, Ordering::SeqCst);
                    let count = counts.active.fetch_add(1, Ordering::SeqCst) + 1;
                    counts.peak.fetch_max(count, Ordering::SeqCst);
                    if local_only {
                        sleep(Duration::from_millis(20)).await;
                    } else {
                        blocked.acquire().await.unwrap().forget();
                    }
                    counts.active.fetch_sub(1, Ordering::SeqCst);
                    // A local-only classification cannot bypass a failed binding.
                    Entry {
                        ok: slot.id != "slot8",
                        ..success()
                    }
                }
            },
        );
        let client = async {
            let deadline = start + Duration::from_millis(100);
            for id in ["slot6", "slot7", "slot8", "slot9"] {
                let d = guard.read(id, deadline).await.unwrap();
                assert_eq!(guard.permits(id, &d), id != "slot8");
            }
            assert_eq!(start.elapsed(), Duration::from_millis(40));
            assert_eq!(local.calls.load(Ordering::SeqCst), 4);
            assert_eq!(local.peak.load(Ordering::SeqCst), 2);
            assert!(matches!(
                guard.read("slot5", deadline).await,
                Err(Unready::Pending)
            ));
            assert_eq!(proxies.active.load(Ordering::SeqCst), 4);
            assert_eq!(proxies.calls.load(Ordering::SeqCst), 4);
            blocked.add_permits(5);
            for id in ["slot", "slot2", "slot3", "slot4", "slot5"] {
                let d = guard
                    .read(id, start + Duration::from_secs(1))
                    .await
                    .unwrap();
                assert!(guard.permits(id, &d));
            }
            assert_eq!(proxies.calls.load(Ordering::SeqCst), 5);
            assert_eq!(proxies.peak.load(Ordering::SeqCst), 4);
            guard.stop();
        };
        tokio::join!(scanner, client);
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_proxy_stays_denied_during_an_on_time_retry_then_recovers() {
        let guard = ProxyGuard::default();
        let start = Instant::now();
        let calls = AtomicUsize::new(0);
        let retry_started = tokio::sync::Notify::new();
        let release = tokio::sync::Notify::new();
        let scanner = run(
            &guard,
            guard.activate(),
            &[Worker::Local],
            |_| ready(inventory(1)),
            |_| async {
                if calls.fetch_add(1, Ordering::SeqCst) == 0 {
                    // Deliberately off the inventory scan boundary.
                    sleep(Duration::from_millis(75)).await;
                    return Entry {
                        ok: false,
                        ..success()
                    };
                }
                retry_started.notify_one();
                release.notified().await;
                success()
            },
        );
        let client = async {
            let deadline = start + Duration::from_secs(15);
            let initial = guard.read("slot", deadline).await.unwrap();
            assert!(!initial.cached && !initial.entry.ok);
            let due = initial.entry.checked_at + proxy_guard::NEGATIVE_TTL;
            tokio::time::sleep_until(due - Duration::from_millis(1)).await;
            assert_eq!(calls.load(Ordering::SeqCst), 1);
            tokio::time::timeout_at(deadline, retry_started.notified())
                .await
                .unwrap();
            assert_eq!(Instant::now(), due);
            for _ in 0..100 {
                let d = guard.read("slot", deadline).await.unwrap();
                assert!(d.cached && !d.entry.ok && !guard.permits("slot", &d));
            }
            assert_eq!(Instant::now(), due);
            assert_eq!(calls.load(Ordering::SeqCst), 2);
            release.notify_one();
            sleep(Duration::from_millis(1)).await;
            let recovered = guard.read("slot", deadline).await.unwrap();
            assert!(guard.permits("slot", &recovered));
            assert!(!guard.permits("slot", &initial));
            guard.stop();
        };
        tokio::join!(scanner, client);
    }

    #[tokio::test(start_paused = true)]
    async fn a_management_change_wakes_the_monitor_and_inflight_checks_are_cancelled_on_stop() {
        let guard = ProxyGuard::default();
        let scans = AtomicUsize::new(0);
        let calls = AtomicUsize::new(0);
        let active = AtomicUsize::new(0);
        struct Release<'a>(&'a AtomicUsize);
        impl Drop for Release<'_> {
            fn drop(&mut self) {
                self.0.fetch_sub(1, Ordering::SeqCst);
            }
        }
        let scanner = run(
            &guard,
            guard.activate(),
            &[Worker::Local],
            |_| {
                scans.fetch_add(1, Ordering::SeqCst);
                ready(inventory(1))
            },
            |_| async {
                if calls.fetch_add(1, Ordering::SeqCst) == 0 {
                    return success();
                }
                active.fetch_add(1, Ordering::SeqCst);
                let _release = Release(&active);
                pending().await
            },
        );
        let client = async {
            let start = Instant::now();
            let initial = guard.read("slot", start + SCAN_INTERVAL).await.unwrap();
            assert!(guard.permits("slot", &initial));
            drop(guard.changing("slot"));
            assert!(!guard.permits("slot", &initial));
            sleep(Duration::from_millis(50)).await;
            assert!(start.elapsed() < SCAN_INTERVAL);
            assert_eq!(scans.load(Ordering::SeqCst), 2);
            assert_eq!(active.load(Ordering::SeqCst), 1);
            guard.stop();
        };
        tokio::join!(scanner, client);
        assert_eq!(active.load(Ordering::SeqCst), 0);
    }
}

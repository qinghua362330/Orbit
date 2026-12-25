//! Lazy egress guard for terminal slots with a bound proxy.
//!
//! There is no timer and no background thread: a request that enters the
//! gateway looks up a cached verdict (one map lookup) and only a stale or
//! missing verdict triggers one short egress probe. A negative verdict is
//! cached for a shorter window so a broken proxy is not hammered, while a
//! working one is not re-probed on every turn.
//!
//! When a proxy is bound the request is rejected unless the egress address
//! matches. Nothing ever falls back to the host's own address.

use std::collections::HashMap;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

/// A working binding is trusted this long.
pub const TTL: Duration = Duration::from_secs(60);
/// A failing binding is retried only after this pause.
pub const NEGATIVE_TTL: Duration = Duration::from_secs(10);

/// The one guard of this process. No timer owns it: a request that needs a
/// verdict looks here first and only a stale entry reaches the network.
pub fn shared() -> &'static ProxyGuard {
    static GUARD: OnceLock<ProxyGuard> = OnceLock::new();
    GUARD.get_or_init(ProxyGuard::default)
}

/// Drop the cached verdict of one slot after its binding changes.
pub fn forget(slot: &str) {
    shared().clear(slot);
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

/// Cache of slot verdicts plus the host's own address.
#[derive(Debug)]
pub struct ProxyGuard {
    ttl: Duration,
    negative_ttl: Duration,
    entries: Mutex<HashMap<String, Entry>>,
    host: Mutex<Option<(String, Instant)>>,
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
            entries: Mutex::new(HashMap::new()),
            host: Mutex::new(None),
        }
    }

    /// The cached verdict, but only while it is still fresh.
    pub fn lookup(&self, slot: &str, now: Instant) -> Option<Entry> {
        let entries = self.entries.lock().ok()?;
        entries
            .get(slot)
            .filter(|entry| fresh(entry, now, self.ttl, self.negative_ttl))
            .cloned()
    }

    pub fn record(&self, slot: &str, entry: Entry) {
        if let Ok(mut entries) = self.entries.lock() {
            entries.insert(slot.to_owned(), entry);
        }
    }

    /// Forget a slot: it no longer has a bound proxy.
    pub fn clear(&self, slot: &str) {
        if let Ok(mut entries) = self.entries.lock() {
            entries.remove(slot);
        }
    }

    /// Store the outcome of one probe (`Ok(egress)` or `Err(reason)`).
    pub fn conclude(&self, slot: &str, now: Instant, outcome: Result<String, String>) -> Entry {
        let entry = match outcome {
            Ok(egress) => Entry::allow(egress, now),
            Err(error) => Entry::reject(error, now),
        };
        self.record(slot, entry.clone());
        entry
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

    /// The request path: reuse a fresh verdict, otherwise probe exactly once.
    fn gate(
        guard: &ProxyGuard,
        slot: &str,
        now: Instant,
        probes: &AtomicUsize,
        measured: impl Fn() -> Result<String, String>,
    ) -> Entry {
        if let Some(entry) = guard.lookup(slot, now) {
            return entry;
        }
        probes.fetch_add(1, Ordering::SeqCst);
        guard.conclude(slot, now, measured())
    }

    #[test]
    fn a_fresh_working_verdict_is_reused_without_probing() {
        let guard = ProxyGuard::new(TTL, NEGATIVE_TTL);
        let start = Instant::now();
        let probes = AtomicUsize::new(0);
        let probe = || Ok("203.0.113.9".to_owned());
        let first = gate(&guard, "slot1", start, &probes, probe);
        assert!(first.ok);
        let second = gate(
            &guard,
            "slot1",
            start + Duration::from_secs(59),
            &probes,
            probe,
        );
        assert_eq!(first, second);
        assert_eq!(probes.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn a_stale_verdict_triggers_exactly_one_new_probe() {
        let guard = ProxyGuard::new(TTL, NEGATIVE_TTL);
        let start = Instant::now();
        let probes = AtomicUsize::new(0);
        let probe = || Ok("203.0.113.9".to_owned());
        gate(&guard, "slot1", start, &probes, probe);
        assert!(
            guard
                .lookup("slot1", start + Duration::from_secs(59))
                .is_some()
        );
        assert!(guard.lookup("slot1", start + TTL).is_none());
        gate(&guard, "slot1", start + TTL, &probes, probe);
        assert_eq!(probes.load(Ordering::SeqCst), 2);
    }

    #[test]
    fn a_failed_probe_is_rejected_and_negative_cached_briefly() {
        let guard = ProxyGuard::new(TTL, NEGATIVE_TTL);
        let start = Instant::now();
        let probes = AtomicUsize::new(0);
        let probe = || Err("connection refused".to_owned());
        let failed = gate(&guard, "slot1", start, &probes, probe);
        assert!(!failed.ok);
        assert_eq!(failed.error.as_deref(), Some("connection refused"));
        // Still negative inside the short window, without another probe.
        let inside = start + NEGATIVE_TTL - Duration::from_millis(1);
        let cached = gate(&guard, "slot1", inside, &probes, probe);
        assert!(!cached.ok);
        assert_eq!(probes.load(Ordering::SeqCst), 1);
        // After the pause the next request probes again.
        assert!(guard.lookup("slot1", start + NEGATIVE_TTL).is_none());
        gate(&guard, "slot1", start + NEGATIVE_TTL, &probes, probe);
        assert_eq!(probes.load(Ordering::SeqCst), 2);
    }

    #[test]
    fn a_matching_probe_becomes_a_passing_verdict_for_that_slot_only() {
        let guard = ProxyGuard::new(TTL, NEGATIVE_TTL);
        let start = Instant::now();
        let probes = AtomicUsize::new(0);
        let entry = gate(&guard, "slot1", start, &probes, || {
            decide("203.0.113.9", "203.0.113.9", None).map(|_| "203.0.113.9".to_owned())
        });
        assert!(entry.ok);
        assert_eq!(entry.egress_ip.as_deref(), Some("203.0.113.9"));
        assert!(guard.lookup("slot2", start).is_none());
        let rejected = gate(&guard, "slot2", start, &probes, || {
            decide("198.51.100.7", "203.0.113.9", None).map(|_| "198.51.100.7".to_owned())
        });
        assert!(!rejected.ok);
        assert!(rejected.error.unwrap().contains("不一致"));
    }

    #[test]
    fn clearing_a_slot_forgets_its_verdict() {
        let guard = ProxyGuard::new(TTL, NEGATIVE_TTL);
        let now = Instant::now();
        guard.record("slot1", Entry::allow("203.0.113.9".to_owned(), now));
        guard.record("slot2", Entry::allow("203.0.113.9".to_owned(), now));
        guard.clear("slot1");
        assert!(guard.lookup("slot1", now).is_none());
        assert!(guard.lookup("slot2", now).is_some());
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

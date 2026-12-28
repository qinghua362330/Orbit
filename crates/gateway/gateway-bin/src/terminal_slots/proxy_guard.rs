//! Only the active leader runs egress checks. Inference never schedules them.
//! A scoped admin recovery can advance the next failed check.
use super::workers::{ReadySlot, Worker};
use parking_lot::Mutex;
use std::collections::{BTreeMap, HashMap};
use std::net::IpAddr;
use std::sync::{Arc, OnceLock};
use std::time::Duration;
use tokio::sync::{Notify, watch};
use tokio::time::Instant;

pub(super) const TTL: Duration = Duration::from_secs(60);
pub(super) const NEGATIVE_TTL: Duration = Duration::from_secs(10);
const REFRESH_AFTER: Duration = Duration::from_secs(45);
const DISCOVERY_WAIT: Duration = Duration::from_secs(4);
const FIRST_CHECK_WAIT: Duration = Duration::from_secs(10);

pub(super) fn shared() -> &'static ProxyGuard {
    static GUARD: OnceLock<ProxyGuard> = OnceLock::new();
    GUARD.get_or_init(ProxyGuard::default)
}

/// No addresses, proxy URLs or diagnostic text are retained in a verdict.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) struct Entry {
    pub ok: bool,
    pub checked_at: Instant,
    pub binding_ms: u64,
    pub proxy_ms: Option<u64>,
    pub host_ms: Option<u64>,
}

impl Entry {
    fn fresh(self, now: Instant) -> bool {
        now.saturating_duration_since(self.checked_at) < if self.ok { TTL } else { NEGATIVE_TTL }
    }
}

/// If the binding has no known address, require evidence that traffic did
/// not simply leave as the host. Neither address is part of a client error.
pub(super) fn decide(egress: &str, expect: &str, host: Option<&str>) -> bool {
    let canonical = |value: &str| {
        value
            .trim()
            .parse::<IpAddr>()
            .ok()
            .map(|ip| ip.to_canonical())
    };
    let Some(egress) = canonical(egress) else {
        return false;
    };
    if expect.trim().is_empty() {
        host.and_then(canonical).is_some_and(|h| h != egress)
    } else {
        canonical(expect) == Some(egress)
    }
}

struct Slot {
    target: Arc<ReadySlot>,
    local_only: bool,
    entry: Option<Entry>,
    due: Instant,
    checking: bool,
    visible: bool,
}

impl Slot {
    fn usable_for_quota(&self, now: Instant) -> bool {
        self.visible
            && self.target.since.is_some_and(|since| since > 0)
            && self.entry.is_some_and(|entry| entry.ok && entry.fresh(now))
    }
}

/// Keep late inventory replies fenced to their controller. A mutation of
/// a local slot must not prevent the cluster inventory from ever publishing.
#[derive(Clone, Copy, Default)]
pub(super) struct Revisions {
    local: u64,
    cluster: u64,
}

impl Revisions {
    fn advance(&mut self, owner: Option<Worker>) {
        // Unknown ownership invalidates both lists, as a safe fallback.
        if owner != Some(Worker::Cluster) {
            self.local = self.local.wrapping_add(1);
        }
        if owner != Some(Worker::Local) {
            self.cluster = self.cluster.wrapping_add(1);
        }
    }

    fn get(self, worker: Worker) -> u64 {
        match worker {
            Worker::Local => self.local,
            Worker::Cluster => self.cluster,
        }
    }
}

#[derive(Default)]
struct Registry {
    epoch: u64,
    active: bool,
    revisions: Revisions,
    changing: HashMap<String, usize>,
    slots: BTreeMap<String, Slot>,
}

pub(super) struct Decision {
    pub(super) target: Arc<ReadySlot>,
    pub entry: Entry,
    pub cached: bool,
}

#[derive(Debug, Eq, PartialEq)]
pub(super) enum Unready {
    Pending,
    Changed,
}

pub(super) struct ProxyGuard {
    registry: Mutex<Registry>,
    updated: watch::Sender<()>,
    pub wake: Notify,
}

impl Default for ProxyGuard {
    fn default() -> Self {
        Self {
            registry: Mutex::default(),
            updated: watch::channel(()).0,
            wake: Notify::new(),
        }
    }
}

/// Dropping a cancelled HTTP write invalidates the old generation too. A
/// scan started before that write must not recreate the previous binding.
#[must_use]
pub(super) struct Change<'a> {
    guard: &'a ProxyGuard,
    id: &'a str,
    owner: Option<Worker>,
}

impl Drop for Change<'_> {
    fn drop(&mut self) {
        let mut registry = self.guard.registry.lock();
        if let Some(count) = registry.changing.get_mut(self.id) {
            *count -= 1;
            if *count == 0 {
                registry.changing.remove(self.id);
            }
        }
        registry.revisions.advance(self.owner);
        drop(registry);
        self.guard.updated.send_replace(());
        self.guard.wake.notify_one();
    }
}

impl ProxyGuard {
    /// Show the most recent verdict for this exact boot and binding only.
    /// This never schedules a lookup, opens a worker connection or exposes an IP.
    pub(super) fn annotate(&self, rows: &mut [serde_json::Value]) {
        for row in rows {
            let Some(fields) = row.as_object_mut() else {
                continue;
            };
            fields.remove("egress_check");
            if fields.get("state").and_then(|v| v.as_str()) != Some("ready") {
                continue;
            }
            let check = || {
                let id = fields.get("id")?.as_str()?;
                let target = self.egress_target(Worker::for_id(id).ok()?, id)?;
                if target.since != fields.get("since").and_then(|v| v.as_u64()) {
                    return None;
                }
                let binding = match fields.get("proxy_id")? {
                    serde_json::Value::Null => None,
                    value => Some(value.as_str()?),
                };
                self.egress_result(&target, binding)
            };
            let status = match check() {
                Some(true) => "ok",
                Some(false) => "failed",
                None => "pending",
            };
            fields.insert("egress_check".into(), status.into());
        }
    }

    /// Pin the visible generation before the panel reads the controller and
    /// pool. This is a snapshot, never a request to start or await a check.
    pub(super) fn egress_target(&self, owner: Worker, id: &str) -> Option<Arc<ReadySlot>> {
        let registry = self.registry.try_lock()?;
        let slot = registry.slots.get(id)?;
        (registry.active
            && slot.visible
            && slot.target.worker == owner
            && slot.target.since.is_some_and(|n| n > 0))
        .then(|| Arc::clone(&slot.target))
    }

    pub(super) fn egress_result(
        &self,
        target: &Arc<ReadySlot>,
        binding_id: Option<&str>,
    ) -> Option<bool> {
        let registry = self.registry.try_lock()?;
        let slot = registry.slots.get(&target.id)?;
        let result = slot.entry?;
        (registry.active
            && slot.visible
            && Arc::ptr_eq(target, &slot.target)
            && target.proxy_id.as_deref() == binding_id
            && result.fresh(Instant::now()))
        .then_some(result.ok)
    }

    /// Let the existing leader repeat a failed check. No change to the
    /// pass/fail verdict, dispatch rules, proxy, credentials or guest state.
    /// The wait is strictly for the operator, never for inference.
    pub(super) async fn recheck(
        &self,
        owner: Worker,
        id: &str,
        since: u64,
        proxy_id: Option<&str>,
    ) -> Result<Option<bool>, Unready> {
        let mut updates = self.updated.subscribe();
        let (target, before) = {
            let mut registry = self.registry.lock();
            if !registry.active || registry.changing.contains_key(id) {
                return Err(Unready::Changed);
            }
            let slot = registry.slots.get_mut(id).ok_or(Unready::Changed)?;
            if !slot.visible
                || slot.target.worker != owner
                || slot.target.since != Some(since)
                || since == 0
                || slot.target.proxy_id.as_deref() != proxy_id
            {
                return Err(Unready::Changed);
            }
            let now = Instant::now();
            // An already fresh pass does not need repairing. A repeated
            // click also cannot force an immediate probe storm.
            if let Some(entry) = slot.entry
                && (entry.ok && entry.fresh(now)
                    || now.saturating_duration_since(entry.checked_at) < Duration::from_secs(2))
            {
                return Ok(Some(entry.ok));
            }
            if !slot.checking && slot.due > now {
                slot.due = now;
            }
            (Arc::clone(&slot.target), slot.entry)
        };
        self.wake.notify_one();
        let deadline = Instant::now() + FIRST_CHECK_WAIT;
        loop {
            {
                let registry = self.registry.lock();
                let slot = registry.slots.get(id).ok_or(Unready::Changed)?;
                if !registry.active || !slot.visible || !Arc::ptr_eq(&target, &slot.target) {
                    return Err(Unready::Changed);
                }
                if let Some(result) = slot.entry
                    && slot.entry != before
                    && result.fresh(Instant::now())
                {
                    return Ok(Some(result.ok));
                }
            }
            if !matches!(
                tokio::time::timeout_at(deadline, updates.changed()).await,
                Ok(Ok(()))
            ) {
                return Ok(None);
            }
        }
    }

    /// Only observe completed checks. Never wake the scanner or wait for an exit.
    pub(super) fn quota_targets(&self) -> Vec<Arc<ReadySlot>> {
        let registry = self.registry.lock();
        let now = Instant::now();
        registry
            .slots
            .values()
            .filter(|slot| slot.usable_for_quota(now))
            .map(|slot| Arc::clone(&slot.target))
            .collect()
    }

    pub(super) fn quota_permitted(&self, target: &Arc<ReadySlot>) -> bool {
        let registry = self.registry.lock();
        registry.active
            && registry.slots.get(&target.id).is_some_and(|slot| {
                Arc::ptr_eq(&slot.target, target) && slot.usable_for_quota(Instant::now())
            })
    }

    pub(super) fn changing<'a>(&'a self, id: &'a str) -> Change<'a> {
        let owner = Worker::for_id(id).ok();
        let mut registry = self.registry.lock();
        *registry.changing.entry(id.to_owned()).or_default() += 1;
        registry.slots.remove(id);
        registry.revisions.advance(owner);
        drop(registry);
        self.updated.send_replace(());
        Change {
            guard: self,
            id,
            owner,
        }
    }

    pub(super) fn activate(&self) -> Leader<'_> {
        let mut registry = self.registry.lock();
        registry.epoch = registry.epoch.wrapping_add(1);
        let epoch = registry.epoch;
        registry.active = true;
        registry.slots.clear();
        drop(registry);
        self.updated.send_replace(());
        Leader { guard: self, epoch }
    }

    pub(super) fn stop(&self) {
        let mut registry = self.registry.lock();
        registry.active = false;
        registry.slots.clear();
        drop(registry);
        self.updated.send_replace(());
        self.wake.notify_one();
    }

    /// Only startup or a missing/expired verdict can wait. Refreshing an
    /// accepted entry never puts a network lock on a request's critical path.
    pub(super) async fn read(&self, id: &str, deadline: Instant) -> Result<Decision, Unready> {
        let start = Instant::now();
        let mut updates = self.updated.subscribe();
        let mut known = None;
        let mut waited = false;
        let mut epoch = None;
        loop {
            let wait_until = {
                let registry = self.registry.lock();
                if !registry.active
                    || registry.changing.contains_key(id)
                    || *epoch.get_or_insert(registry.epoch) != registry.epoch
                {
                    return Err(Unready::Changed);
                }
                if let Some(slot) = registry.slots.get(id) {
                    let target = known.get_or_insert_with(|| Arc::clone(&slot.target));
                    if !Arc::ptr_eq(target, &slot.target) {
                        return Err(Unready::Changed);
                    }
                    // Failure TTL schedules the next check. It never turns a
                    // known denial into a cold wait while that check is busy.
                    if let Some(entry) = slot
                        .entry
                        .filter(|entry| !entry.ok || entry.fresh(Instant::now()))
                    {
                        return Ok(Decision {
                            target: Arc::clone(target),
                            entry,
                            cached: !waited,
                        });
                    }
                    if !slot.visible {
                        return Err(Unready::Pending);
                    }
                    start + FIRST_CHECK_WAIT
                } else if known.is_some() {
                    return Err(Unready::Changed);
                } else {
                    // A slot can become ready between two local inventories.
                    // Only the periodic scanner can make this request ready.
                    start + DISCOVERY_WAIT
                }
            };
            let limit = deadline.min(wait_until);
            if Instant::now() >= limit
                || !matches!(
                    tokio::time::timeout_at(limit, updates.changed()).await,
                    Ok(Ok(()))
                )
            {
                return Err(Unready::Pending);
            }
            waited = true;
        }
    }

    /// Revalidate the latest result after a quota reservation. A negative
    /// refresh must also revoke a previously returned, still-fresh decision.
    pub(super) fn permits(&self, id: &str, decision: &Decision) -> bool {
        let registry = self.registry.lock();
        decision.entry.ok
            && registry.slots.get(id).is_some_and(|slot| {
                Arc::ptr_eq(&slot.target, &decision.target)
                    && slot
                        .entry
                        .is_some_and(|entry| entry.ok && entry.fresh(Instant::now()))
            })
    }
}

pub(super) struct Leader<'a> {
    guard: &'a ProxyGuard,
    epoch: u64,
}

impl Drop for Leader<'_> {
    fn drop(&mut self) {
        let mut registry = self.guard.registry.lock();
        if registry.epoch == self.epoch {
            registry.active = false;
            registry.slots.clear();
            drop(registry);
            self.guard.updated.send_replace(());
        }
    }
}

impl Leader<'_> {
    pub(super) fn revision(&self) -> Option<Revisions> {
        let registry = self.guard.registry.lock();
        (registry.active && self.epoch == registry.epoch).then_some(registry.revisions)
    }

    pub(super) fn reconcile(
        &self,
        revision: Revisions,
        worker: Worker,
        mut ready: Option<BTreeMap<String, ReadySlot>>,
    ) {
        let mut registry = self.guard.registry.lock();
        if !registry.active
            || self.epoch != registry.epoch
            || registry.revisions.get(worker) != revision.get(worker)
        {
            return;
        }
        registry.slots.retain(|id, slot| {
            if slot.target.worker != worker {
                return true;
            }
            let Some(rows) = &mut ready else {
                // A failed listing is not proof of shutdown. Never extend a
                // verdict on its strength; a fresh success keeps its own TTL.
                slot.visible = false;
                return true;
            };
            if rows.get(id) == Some(slot.target.as_ref()) {
                rows.remove(id);
                slot.visible = true;
                return true;
            }
            false
        });
        if let Some(rows) = ready {
            let now = Instant::now();
            for (id, target) in rows {
                if target.worker == worker
                    && id == target.id
                    && !registry.changing.contains_key(&id)
                {
                    registry.slots.entry(id).or_insert_with(|| Slot {
                        // Scheduling only. The binding response must still
                        // match this inventory before taking either path.
                        local_only: target
                            .proxy_id
                            .as_deref()
                            .is_none_or(vm2_slot::naming::is_local_egress_id),
                        target: Arc::new(target),
                        entry: None,
                        due: now,
                        checking: false,
                        visible: true,
                    });
                }
            }
        }
        drop(registry);
        self.guard.updated.send_replace(());
    }

    /// Earliest due first. A new arrival cannot jump an older cold slot,
    /// and a slow or failing slot can occupy at most one permit.
    pub(super) fn claim(&self) -> Option<Check<'_>> {
        self.claim_for(false)
    }

    pub(super) fn claim_local(&self) -> Option<Check<'_>> {
        self.claim_for(true)
    }

    fn claim_for(&self, local_only: bool) -> Option<Check<'_>> {
        let mut registry = self.guard.registry.lock();
        if !registry.active || registry.epoch != self.epoch {
            return None;
        }
        let now = Instant::now();
        let slot = registry
            .slots
            .values_mut()
            .filter(|slot| {
                slot.local_only == local_only && slot.visible && !slot.checking && slot.due <= now
            })
            .min_by_key(|slot| slot.due)?;
        slot.checking = true;
        Some(Check {
            guard: self.guard,
            target: Arc::clone(&slot.target),
        })
    }

    /// Never wake for a full queue. Its next completion will free a permit.
    pub(super) fn next_due(&self, proxy_available: bool, local_available: bool) -> Option<Instant> {
        let registry = self.guard.registry.lock();
        if !registry.active || registry.epoch != self.epoch {
            return None;
        }
        registry
            .slots
            .values()
            .filter(|slot| {
                slot.visible
                    && !slot.checking
                    && if slot.local_only {
                        local_available
                    } else {
                        proxy_available
                    }
            })
            .map(|slot| slot.due)
            .min()
    }
}

/// The monitor owns these futures directly. Dropping a check closes any
/// active HTTP request and makes only the same slot generation eligible.
pub(super) struct Check<'a> {
    guard: &'a ProxyGuard,
    pub target: Arc<ReadySlot>,
}

impl Drop for Check<'_> {
    fn drop(&mut self) {
        let mut registry = self.guard.registry.lock();
        if let Some(slot) = registry.slots.get_mut(&self.target.id)
            && Arc::ptr_eq(&slot.target, &self.target)
        {
            slot.checking = false;
        }
    }
}

impl Check<'_> {
    pub(super) async fn run(self, probe: impl Future<Output = Entry>) {
        let mut updates = self.guard.updated.subscribe();
        tokio::pin!(probe);
        loop {
            let active = self
                .guard
                .registry
                .lock()
                .slots
                .get(&self.target.id)
                .is_some_and(|slot| slot.visible && Arc::ptr_eq(&slot.target, &self.target));
            if !active {
                return;
            }
            tokio::select! {
                biased;
                _ = updates.changed() => continue,
                entry = &mut probe => {
                    let mut registry = self.guard.registry.lock();
                    if let Some(slot) = registry.slots.get_mut(&self.target.id)
                        && slot.visible && Arc::ptr_eq(&slot.target, &self.target)
                    {
                        slot.due = entry.checked_at + if entry.ok { REFRESH_AFTER } else { NEGATIVE_TTL };
                        slot.entry = Some(entry);
                    }
                    drop(registry);
                    self.guard.updated.send_replace(());
                    return;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use futures_util::poll;
    use std::future::{pending, ready};
    use tokio::time::advance;

    fn entry(ok: bool) -> Entry {
        Entry {
            ok,
            checked_at: Instant::now(),
            binding_ms: 2,
            proxy_ms: Some(673),
            host_ms: None,
        }
    }

    fn rows(ids: &[&str]) -> BTreeMap<String, ReadySlot> {
        ids.iter()
            .map(|&id| {
                (
                    id.to_owned(),
                    ReadySlot {
                        worker: Worker::Local,
                        id: id.to_owned(),
                        proxy_id: Some("px-1".into()),
                        since: Some(1),
                    },
                )
            })
            .collect()
    }

    fn inventory(leader: &Leader<'_>, ids: &[&str]) {
        leader.reconcile(leader.revision().unwrap(), Worker::Local, Some(rows(ids)));
    }

    async fn read(guard: &ProxyGuard, id: &str) -> Decision {
        guard
            .read(id, Instant::now() + FIRST_CHECK_WAIT)
            .await
            .unwrap()
    }

    #[tokio::test(start_paused = true)]
    async fn inventory_never_uses_a_stale_exit_or_a_controller_assertion() {
        let guard = ProxyGuard::default();
        let leader = guard.activate();
        inventory(&leader, &["slot42"]);
        let mut rows = vec![
            serde_json::json!({"id":"slot42","state":"ready","since":1,"proxy_id":"px-1","egress_check":"ok"}),
            serde_json::json!({"id":"slot42","state":"ready","since":2,"proxy_id":"px-1"}),
            serde_json::json!({"id":"slot42","state":"ready","since":1,"proxy_id":"px-2"}),
            serde_json::json!({"id":"slot42","state":"stopped","egress_check":"ok"}),
        ];
        guard.annotate(&mut rows);
        assert_eq!(rows[0]["egress_check"], "pending");
        leader.claim().unwrap().run(async { entry(false) }).await;
        guard.annotate(&mut rows);
        assert_eq!(rows[0]["egress_check"], "failed");
        assert_eq!(rows[1]["egress_check"], "pending");
        assert_eq!(rows[2]["egress_check"], "pending");
        assert!(rows[3].get("egress_check").is_none());
        tokio::time::advance(NEGATIVE_TTL).await;
        guard.annotate(&mut rows);
        assert_eq!(rows[0]["egress_check"], "pending");
        leader.claim().unwrap().run(async { entry(true) }).await;
        guard.annotate(&mut rows);
        assert_eq!(rows[0]["egress_check"], "ok");
        guard.stop();
        guard.annotate(&mut rows);
        assert_eq!(rows[0]["egress_check"], "pending");
    }

    #[tokio::test(start_paused = true)]
    async fn recovery_rechecks_the_same_boot_with_the_normal_monitor_only() {
        let guard = ProxyGuard::default();
        let leader = guard.activate();
        inventory(&leader, &["slot42"]);
        leader.claim().unwrap().run(async { entry(false) }).await;
        let retry = || guard.recheck(Worker::Local, "slot42", 1, Some("px-1"));
        assert_eq!(retry().await.unwrap(), Some(false));
        assert!(leader.claim().is_none());
        tokio::time::advance(Duration::from_secs(3)).await;
        assert!(
            guard
                .recheck(Worker::Local, "slot42", 2, Some("px-1"))
                .await
                .is_err()
        );
        assert!(
            guard
                .recheck(Worker::Local, "slot42", 1, None)
                .await
                .is_err()
        );
        assert!(leader.claim().is_none());
        let (a, b, _) = tokio::join!(biased;
            retry(), retry(), async {
                let probe = leader.claim().expect("one monitor attempt");
                assert!(leader.claim().is_none());
                assert!(!read(&guard,"slot42").await.entry.ok);
                probe.run(async { entry(true) }).await;
            }
        );
        assert_eq!(a.unwrap(), Some(true));
        assert_eq!(b.unwrap(), Some(true));
        assert!(read(&guard, "slot42").await.entry.ok);
        assert_eq!(retry().await.unwrap(), Some(true));
        assert!(leader.claim().is_none());
    }

    #[tokio::test(start_paused = true)]
    async fn recovery_reports_pending_without_the_scanner_and_fences_restarts() {
        let guard = ProxyGuard::default();
        let leader = guard.activate();
        inventory(&leader, &["slot42"]);
        let retry = || guard.recheck(Worker::Local, "slot42", 1, Some("px-1"));
        assert_eq!(retry().await.unwrap(), None);
        let (answer, _) = tokio::join!(biased; retry(), async {
            let _change = guard.changing("slot42");
        });
        assert!(answer.is_err());
    }

    #[tokio::test(start_paused = true)]
    async fn egress_diagnostic_only_reads_the_same_live_visible_binding_without_a_wakeup() {
        let guard = ProxyGuard::default();
        let leader = guard.activate();
        inventory(&leader, &["slot"]);
        assert!(guard.egress_target(Worker::Cluster, "slot").is_none());
        let current = || guard.egress_target(Worker::Local, "slot");
        let first = current().unwrap();
        let check = || guard.egress_result(&first, Some("px-1"));
        assert_eq!(check(), None);
        leader.claim().unwrap().run(ready(entry(true))).await;
        assert_eq!(check(), Some(true));
        assert_eq!(guard.egress_result(&first, None), None);
        assert_eq!(guard.egress_result(&first, Some("px-2")), None);
        {
            let _busy = guard.registry.lock();
            assert!(current().is_none());
            assert_eq!(check(), None);
        }
        leader.reconcile(leader.revision().unwrap(), Worker::Local, None);
        assert_eq!(check(), None);
        assert!(current().is_none());
        inventory(&leader, &["slot"]);
        assert_eq!(check(), Some(true));
        advance(TTL).await;
        assert_eq!(check(), None);
        leader.claim().unwrap().run(ready(entry(false))).await;
        assert_eq!(check(), Some(false));
        advance(NEGATIVE_TTL).await;
        assert_eq!(check(), None);
        assert!(poll!(Box::pin(guard.wake.notified())).is_pending());
        let mut newer = rows(&["slot"]);
        newer.get_mut("slot").unwrap().since = Some(2);
        leader.reconcile(leader.revision().unwrap(), Worker::Local, Some(newer));
        leader.claim().unwrap().run(ready(entry(true))).await;
        assert_eq!(check(), None);
        let second = current().unwrap();
        assert_eq!(guard.egress_result(&second, Some("px-1")), Some(true));
        drop(leader);
        assert!(current().is_none());
        assert_eq!(guard.egress_result(&second, Some("px-1")), None);
    }

    #[tokio::test(start_paused = true)]
    async fn first_waiters_share_one_background_verdict_and_a_refresh_never_holds_live_reads() {
        let guard = ProxyGuard::default();
        let leader = guard.activate();
        let mut early = Box::pin(read(&guard, "slot"));
        assert!(poll!(&mut early).is_pending());
        inventory(&leader, &["slot"]);
        let check = leader.claim().unwrap();
        let mut late = Box::pin(read(&guard, "slot"));
        assert!(poll!(&mut late).is_pending());
        assert!(leader.claim().is_none());
        check.run(ready(entry(true))).await;
        for d in [early.await, late.await] {
            assert!(!d.cached && guard.permits("slot", &d));
        }
        advance(REFRESH_AFTER - Duration::from_millis(1)).await;
        assert!(leader.claim().is_none());
        advance(Duration::from_millis(1)).await;
        let refresh = leader.claim().unwrap();
        assert!(leader.claim().is_none());
        let now = Instant::now();
        let direct = read(&guard, "slot").await;
        assert_eq!(Instant::now(), now);
        assert!(direct.cached && guard.permits("slot", &direct));
        assert_eq!(direct.entry.proxy_ms, Some(673));
        assert!(!guard.permits("slot2", &direct));
        refresh.run(ready(entry(false))).await;
        assert!(!guard.permits("slot", &direct));
        assert!(!read(&guard, "slot").await.entry.ok);
        advance(NEGATIVE_TTL - Duration::from_millis(1)).await;
        assert!(leader.claim().is_none());
        advance(Duration::from_millis(1)).await;
        leader.claim().unwrap().run(ready(entry(true))).await;
        assert!(guard.permits("slot", &read(&guard, "slot").await));
    }

    #[tokio::test(start_paused = true)]
    async fn stale_success_is_never_served_and_a_cancelled_probe_can_be_replaced() {
        let guard = ProxyGuard::default();
        let leader = guard.activate();
        inventory(&leader, &["slot"]);
        leader.claim().unwrap().run(ready(entry(true))).await;
        let old = read(&guard, "slot").await;
        advance(REFRESH_AFTER).await;
        let mut probe = Box::pin(leader.claim().unwrap().run(pending()));
        assert!(poll!(&mut probe).is_pending());
        advance(TTL - REFRESH_AFTER).await;
        assert!(!guard.permits("slot", &old));
        let deadline = Instant::now() + Duration::from_millis(32);
        assert!(matches!(
            guard.read("slot", deadline).await,
            Err(Unready::Pending)
        ));
        assert_eq!(Instant::now(), deadline);
        assert!(leader.claim().is_none());
        drop(probe);
        leader.claim().unwrap().run(ready(entry(true))).await;
        assert!(guard.permits("slot", &read(&guard, "slot").await));
    }

    #[tokio::test(start_paused = true)]
    async fn neither_a_late_scan_nor_a_running_check_can_restore_a_rebound_or_stopped_slot() {
        let guard = ProxyGuard::default();
        let leader = guard.activate();
        inventory(&leader, &["slot", "slot2"]);
        let revision = leader.revision().unwrap();
        let mut stale = Box::pin(leader.claim().unwrap().run(pending()));
        assert!(poll!(&mut stale).is_pending());
        let mut waiter = Box::pin(guard.read("slot", Instant::now() + FIRST_CHECK_WAIT));
        assert!(poll!(&mut waiter).is_pending());
        leader.claim().unwrap().run(ready(entry(true))).await;
        let other = read(&guard, "slot2").await;
        let first = guard.changing("slot");
        let second = guard.changing("slot");
        drop(first);
        inventory(&leader, &["slot", "slot2"]);
        assert!(leader.claim().is_none());
        drop(second);
        leader.reconcile(revision, Worker::Local, Some(rows(&["slot"])));
        assert!(leader.claim().is_none());
        assert!(matches!(waiter.await, Err(Unready::Changed)));
        assert!(poll!(&mut stale).is_ready());
        assert!(guard.permits("slot2", &other));

        inventory(&leader, &["slot", "slot2"]);
        let old = leader.claim().unwrap();
        let mut rebound = rows(&["slot", "slot2"]);
        rebound.get_mut("slot").unwrap().proxy_id = Some("px-2".into());
        leader.reconcile(
            leader.revision().unwrap(),
            Worker::Local,
            Some(rebound.clone()),
        );
        old.run(async { panic!("retired job reached the network") })
            .await;
        leader.claim().unwrap().run(ready(entry(true))).await;
        let active = read(&guard, "slot").await;
        rebound.get_mut("slot").unwrap().since = Some(2);
        leader.reconcile(leader.revision().unwrap(), Worker::Local, Some(rebound));
        assert!(!guard.permits("slot", &active));
        let stopped = leader.claim().unwrap();
        inventory(&leader, &["slot2"]);
        stopped.run(ready(entry(true))).await;
        assert!(leader.claim().is_none());
        assert!(guard.permits("slot2", &other));
    }

    #[tokio::test(start_paused = true)]
    async fn repeated_local_changes_fence_only_the_local_inflight_inventory() {
        let guard = ProxyGuard::default();
        let leader = guard.activate();
        for generation in 1..=32 {
            let before = leader.revision().unwrap();
            let change = guard.changing("slot");
            let during = leader.revision().unwrap();
            drop(change);
            for rev in [before, during] {
                leader.reconcile(rev, Worker::Local, Some(rows(&["slot"])));
            }
            assert!(leader.claim().is_none());
            let mut cluster = rows(&["slot5000"]);
            let row = cluster.get_mut("slot5000").unwrap();
            row.worker = Worker::Cluster;
            row.since = Some(generation);
            leader.reconcile(before, Worker::Cluster, Some(cluster));
            let job = leader.claim().unwrap();
            assert_eq!(job.target.id, "slot5000");
            assert_eq!(job.target.since, Some(generation));
            job.run(ready(entry(true))).await;
            assert!(guard.permits("slot5000", &read(&guard, "slot5000").await));
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_controller_scan_never_extends_a_verdict_or_permits_a_new_check() {
        let guard = ProxyGuard::default();
        let leader = guard.activate();
        inventory(&leader, &["slot"]);
        leader.claim().unwrap().run(ready(entry(true))).await;
        let old = read(&guard, "slot").await;
        leader.reconcile(leader.revision().unwrap(), Worker::Local, None);
        advance(REFRESH_AFTER).await;
        assert!(guard.permits("slot", &old));
        assert!(leader.claim().is_none());
        advance(TTL - REFRESH_AFTER).await;
        assert!(!guard.permits("slot", &old));
        assert!(matches!(
            guard.read("slot", Instant::now() + FIRST_CHECK_WAIT).await,
            Err(Unready::Pending)
        ));
        inventory(&leader, &["slot"]);
        assert!(leader.claim().is_some());
    }

    #[tokio::test(start_paused = true)]
    async fn demotion_closes_dispatch_and_a_retired_leader_cannot_touch_a_new_generation() {
        let guard = ProxyGuard::default();
        let old = guard.activate();
        inventory(&old, &["slot"]);
        old.claim().unwrap().run(ready(entry(true))).await;
        let decision = read(&guard, "slot").await;
        guard.stop();
        assert!(!guard.permits("slot", &decision));
        assert!(old.revision().is_none());
        let new = guard.activate();
        inventory(&new, &["slot"]);
        old.reconcile(Revisions::default(), Worker::Local, Some(rows(&[])));
        assert!(old.claim().is_none());
        drop(old);
        new.claim().unwrap().run(ready(entry(true))).await;
        let current = read(&guard, "slot").await;
        assert!(guard.permits("slot", &current));
        assert!(!guard.permits("slot", &decision));
        drop(new);
        assert!(!guard.permits("slot", &current));
    }

    #[test]
    fn a_measured_address_must_match_the_expected_one_or_differ_from_the_host() {
        assert!(decide("203.0.113.9", "203.0.113.9", None));
        assert!(decide(
            " 203.0.113.9\n",
            "203.0.113.9",
            Some("198.51.100.1")
        ));
        assert!(!decide("198.51.100.7", "203.0.113.9", None));
        assert!(!decide("  ", "203.0.113.9", None));
        assert!(decide("203.0.113.9", "", Some("198.51.100.1")));
        assert!(!decide("198.51.100.1", "", Some("198.51.100.1")));
        assert!(!decide("203.0.113.9", "", None));
        assert!(!decide("203.0.113.9", "", Some(" ")));
        assert!(decide("2001:db8::7", "2001:0DB8:0:0:0:0:0:7", None));
        assert!(!decide("2001:db8::7", "", Some("2001:0db8:0:0:0:0:0:7")));
        assert!(!decide("::ffff:192.0.2.1", "", Some("192.0.2.1")));
        assert!(!decide("invalid", "invalid", None));
    }
}

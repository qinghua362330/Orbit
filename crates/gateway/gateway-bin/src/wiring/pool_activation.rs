//! Wait only at the new-pool write boundary. Never delay or replay inference.
//! The topology owner snapshots the batch before it starts the database read.
use std::time::Duration;
use tokio::sync::{mpsc, oneshot};

type Reply = oneshot::Sender<bool>;
const LIMIT: usize = 64;

#[derive(Clone)]
pub(crate) struct Activation(mpsc::Sender<Reply>);
pub(super) struct Queue(mpsc::Receiver<Reply>);

pub(super) fn channel() -> (Activation, Queue) {
    let (tx, rx) = mpsc::channel(LIMIT);
    (Activation(tx), Queue(rx))
}

impl Activation {
    pub(crate) async fn confirm(&self, wake: impl FnOnce()) -> bool {
        let (tx, rx) = oneshot::channel();
        // Register before waking the existing owner. Even a saturated or
        // shutting-down worker still gets the ordinary cache invalidation.
        let queued = self.0.try_send(tx).is_ok();
        wake();
        queued
            && matches!(
                tokio::time::timeout(Duration::from_millis(1500), rx).await,
                Ok(Ok(true))
            )
    }
}

impl Queue {
    pub(super) async fn batch(&mut self) -> Vec<Reply> {
        // Preserve the existing 500ms debounce for ordinary metadata. Only
        // committed pool creations shorten it. Concurrent creates share a read.
        let Ok(Some(first)) = tokio::time::timeout(Duration::from_millis(500), self.0.recv()).await
        else {
            return Vec::new();
        };
        tokio::time::sleep(Duration::from_millis(10)).await;
        let mut batch = vec![first];
        while batch.len() < LIMIT
            && let Ok(next) = self.0.try_recv()
        {
            batch.push(next);
        }
        batch
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;
    use tokio::time::Instant;

    #[tokio::test(start_paused = true)]
    async fn ordinary_metadata_keeps_debounce_and_created_pools_join_one_batch() {
        let (tx, mut queue) = channel();
        let start = Instant::now();
        assert!(queue.batch().await.is_empty());
        assert_eq!(start.elapsed(), Duration::from_millis(500));
        let start = Instant::now();
        let (first, second, ()) = tokio::join!(tx.confirm(|| ()), tx.confirm(|| ()), async {
            let pending = queue.batch().await;
            assert_eq!(pending.len(), 2);
            for receipt in pending {
                receipt.send(true).unwrap();
            }
        });
        assert!(first && second);
        assert_eq!(start.elapsed(), Duration::from_millis(10));
    }

    #[tokio::test(start_paused = true)]
    async fn only_an_applicable_success_can_acknowledge_a_write() {
        let (tx, mut queue) = channel();
        let (a, b, ()) = tokio::join!(
            tx.confirm(|| ()),
            async {
                tokio::time::sleep(Duration::from_millis(15)).await;
                tx.confirm(|| ()).await
            },
            async {
                let mut current = queue.batch().await;
                tokio::time::sleep(Duration::from_millis(20)).await;
                assert_eq!(current.len(), 1);
                current.pop().unwrap().send(true).unwrap();
                queue.batch().await.pop().unwrap().send(false).unwrap();
            }
        );
        assert!(a && !b);
        let start = Instant::now();
        assert!(!tx.confirm(|| ()).await);
        assert_eq!(start.elapsed(), Duration::from_millis(1500));
        assert!(queue.batch().await.pop().unwrap().send(true).is_err());
        drop(queue);
        let mut woken = false;
        assert!(!tx.confirm(|| woken = true).await);
        assert!(woken);
    }
}

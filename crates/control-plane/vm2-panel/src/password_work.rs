//! CPU-intensive password work must not monopolize the gateway's I/O workers.
//! Use the same password implementation, but keep at most two jobs active.
use crate::password::{hash_password, verify_password};
use crate::store::StoreError;
use tokio::sync::Semaphore;

static WORKERS: Semaphore = Semaphore::const_new(2);

async fn run<T: Send + 'static>(
    workers: &'static Semaphore,
    task: impl FnOnce() -> T + Send + 'static,
) -> Result<T, StoreError> {
    let unavailable = || StoreError::Unavailable("panel password worker unavailable".into());
    let permit = workers.acquire().await.map_err(|_| unavailable())?;
    // Cancellation may drop the request while a blocking job is still running.
    // Hold the permit on the worker until that job actually finishes.
    tokio::task::spawn_blocking(move || {
        let _permit = permit;
        task()
    })
    .await
    .map_err(|_| unavailable())
}

pub(crate) async fn hash(password: &str) -> Result<String, StoreError> {
    let password = password.to_owned();
    run(&WORKERS, move || hash_password(&password)).await
}

pub(crate) async fn verify(password: &str, stored: &str) -> Result<bool, StoreError> {
    let password = password.to_owned();
    let stored = stored.to_owned();
    run(&WORKERS, move || verify_password(&password, Some(&stored))).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[tokio::test]
    async fn cancelled_observer_does_not_release_the_running_worker() {
        static ONE: Semaphore = Semaphore::const_new(1);
        let runtime = std::thread::current().id();
        let (started, ready) = tokio::sync::oneshot::channel();
        let (release, finish) = std::sync::mpsc::channel();
        let observer = tokio::spawn(run(&ONE, move || {
            started.send(std::thread::current().id()).unwrap();
            finish.recv_timeout(Duration::from_secs(10)).unwrap();
        }));
        assert_ne!(ready.await.unwrap(), runtime);
        observer.abort();
        assert!(observer.await.unwrap_err().is_cancelled());
        assert_eq!(ONE.available_permits(), 0);
        release.send(()).unwrap();
        let finished = tokio::time::timeout(Duration::from_secs(5), run(&ONE, || 42))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(finished, 42);
        assert_eq!(ONE.available_permits(), 1);
    }

    #[tokio::test]
    async fn unavailable_worker_never_authorizes_or_runs_work() {
        static CLOSED: Semaphore = Semaphore::const_new(1);
        CLOSED.close();
        let result = run(&CLOSED, || true).await;
        assert!(matches!(result, Err(StoreError::Unavailable(_))));
    }
}

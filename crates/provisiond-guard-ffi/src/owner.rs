use crate::wire::{Error, MAX_FRAME_BYTES, MIN_FRAME_BYTES, PROVISIOND_GUARD_OK};
use std::{
    marker::PhantomData,
    ptr::{self, NonNull},
    sync::{
        OnceLock,
        mpsc::{self, Receiver, SyncSender, TrySendError},
    },
    thread,
};
use tokio::sync::oneshot;

const QUEUE: usize = 64;

unsafe extern "C" {
    fn provisiond_guard_start() -> u32;
    fn provisiond_guard_stop();
    fn provisiond_guard_eval(
        input: *const u8,
        len: usize,
        output: *mut *mut u8,
        output_len: *mut usize,
    ) -> u32;
    fn provisiond_guard_free(output: *mut u8);
    #[cfg(feature = "test-controls")]
    fn provisiond_guard_panic_probe() -> u8;
}

/// `!Send` / `!Sync` RAII guard ensuring `provisiond_guard_stop` runs only on the owner thread.
struct Runtime(PhantomData<*const ()>);

impl Drop for Runtime {
    fn drop(&mut self) {
        // SAFETY: only constructed on the owner thread after `provisiond_guard_start` succeeded.
        unsafe { provisiond_guard_stop() };
    }
}

/// RAII wrapper around a buffer allocated by `provisiond_guard_eval`, freed on the owner thread.
struct Buffer(NonNull<u8>);

impl Drop for Buffer {
    fn drop(&mut self) {
        // SAFETY: pointer was allocated by `provisiond_guard_eval` and freed once on the owner.
        unsafe { provisiond_guard_free(self.0.as_ptr()) };
    }
}

enum Reply<T> {
    Sync(SyncSender<Result<T, Error>>),
    Async(oneshot::Sender<Result<T, Error>>),
}

impl<T> Reply<T> {
    fn send(self, value: Result<T, Error>) {
        match self {
            Self::Sync(tx) => {
                let _ = tx.send(value);
            }
            Self::Async(tx) => {
                let _ = tx.send(value);
            }
        }
    }
}

enum Command {
    Eval(Vec<u8>, Reply<Vec<u8>>),
    #[cfg(feature = "test-controls")]
    PanicProbe(SyncSender<Result<u8, Error>>),
}

fn eval_on_owner(input: &[u8]) -> Result<Vec<u8>, Error> {
    let mut output = ptr::null_mut();
    let mut size = 0usize;
    let ptr = if input.is_empty() {
        ptr::null()
    } else {
        input.as_ptr()
    };
    // SAFETY: runs exclusively on the initialized Lean owner thread; all pointers live for the
    // duration of the call and any returned buffer is wrapped in `Buffer` immediately.
    let status = unsafe { provisiond_guard_eval(ptr, input.len(), &mut output, &mut size) };
    let buffer = NonNull::new(output).map(Buffer);
    if status != PROVISIOND_GUARD_OK {
        return Err(Error::Transport(status));
    }
    let buffer = buffer.ok_or(Error::UnexpectedResponse)?;
    if !(MIN_FRAME_BYTES..=MAX_FRAME_BYTES).contains(&size) {
        return Err(Error::UnexpectedResponse);
    }
    // SAFETY: `provisiond_guard_eval` initialized `size` bytes owned by `buffer`, which drops on
    // this thread right after copying into `Vec<u8>`.
    Ok(unsafe { std::slice::from_raw_parts(buffer.0.as_ptr(), size) }.to_vec())
}

fn owner_loop(rx: Receiver<Command>, initialized: SyncSender<Result<(), Error>>) {
    // SAFETY: this thread is the sole process-wide Lean owner.
    let status = unsafe { provisiond_guard_start() };
    if status != PROVISIOND_GUARD_OK {
        let _ = initialized.send(Err(Error::Start(status)));
        return;
    }
    let _runtime = Runtime(PhantomData);
    if initialized.send(Ok(())).is_err() {
        return;
    }
    while let Ok(command) = rx.recv() {
        match command {
            Command::Eval(input, reply) => {
                reply.send(eval_on_owner(&input));
            }
            #[cfg(feature = "test-controls")]
            Command::PanicProbe(reply) => {
                // SAFETY: runs on the initialized Lean owner thread; aborts under
                // `LEAN_ABORT_ON_PANIC=1`.
                let value = unsafe { provisiond_guard_panic_probe() };
                let _ = reply.send(Ok(value));
            }
        }
    }
}

static OWNER: OnceLock<Result<SyncSender<Command>, Error>> = OnceLock::new();

/// The owner's command channel, starting the owner on first use. A cold call blocks its thread
/// until the Lean runtime has initialized.
fn owner_channel() -> Result<SyncSender<Command>, Error> {
    OWNER
        .get_or_init(|| {
            let (tx, rx) = mpsc::sync_channel(QUEUE);
            let (ready_tx, ready_rx) = mpsc::sync_channel(1);
            thread::Builder::new()
                .name("provisiond-lean-owner".into())
                .spawn(move || owner_loop(rx, ready_tx))
                .map_err(|_| Error::OwnerGone)?;
            ready_rx.recv().map_err(|_| Error::OwnerGone)??;
            Ok(tx)
        })
        .clone()
}

/// [`owner_channel`] for async callers: a cold start waits on Tokio's blocking pool, never on a
/// worker.
async fn owner_channel_async() -> Result<SyncSender<Command>, Error> {
    if let Some(owner) = OWNER.get() {
        return owner.clone();
    }
    tokio::task::spawn_blocking(owner_channel)
        .await
        .map_err(|_| Error::OwnerGone)?
}

/// Whether the owner has finished starting, without starting it (test control only).
#[cfg(feature = "test-controls")]
pub fn owner_started() -> bool {
    OWNER.get().is_some()
}

/// Start and verify the process-wide Lean owner thread (including `LEAN_ABORT_ON_PANIC=1`).
pub fn ensure_started() -> Result<(), Error> {
    let _ = owner_channel()?;
    Ok(())
}

/// Synchronously evaluate a wire frame on the dedicated Lean owner thread.
pub fn eval_sync(input: Vec<u8>) -> Result<Vec<u8>, Error> {
    let owner = owner_channel()?;
    let (reply_tx, reply_rx) = mpsc::sync_channel(1);
    owner
        .send(Command::Eval(input, Reply::Sync(reply_tx)))
        .map_err(|_| Error::OwnerGone)?;
    reply_rx.recv().map_err(|_| Error::OwnerGone)?
}

/// Asynchronously evaluate a wire frame on the dedicated Lean owner thread without blocking
/// Tokio worker threads, including while a cold owner starts. Must run inside a Tokio runtime.
pub async fn eval_async(input: Vec<u8>) -> Result<Vec<u8>, Error> {
    let owner = owner_channel_async().await?;
    let (reply_tx, reply_rx) = oneshot::channel();
    let mut cmd = Command::Eval(input, Reply::Async(reply_tx));
    loop {
        match owner.try_send(cmd) {
            Ok(()) => break,
            Err(TrySendError::Full(returned)) => {
                cmd = returned;
                tokio::task::yield_now().await;
            }
            Err(TrySendError::Disconnected(_)) => return Err(Error::OwnerGone),
        }
    }
    reply_rx.await.map_err(|_| Error::OwnerGone)?
}

/// Invoke Lean's deliberate `panic!` probe on the owner thread (test control only).
#[cfg(feature = "test-controls")]
pub fn panic_probe() -> Result<u8, Error> {
    let owner = owner_channel()?;
    let (reply_tx, reply_rx) = mpsc::sync_channel(1);
    owner
        .send(Command::PanicProbe(reply_tx))
        .map_err(|_| Error::OwnerGone)?;
    reply_rx.recv().map_err(|_| Error::OwnerGone)?
}

/// Evaluate raw unvalidated frame bytes through the C shim and Lean decoder (test control only).
#[cfg(feature = "test-controls")]
pub fn eval_raw(input: Vec<u8>) -> Result<Vec<u8>, Error> {
    eval_sync(input)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::wire::{PROVISIOND_GUARD_BOUNDS, PROVISIOND_GUARD_MALFORMED};

    #[test]
    fn c_shim_refuses_null_short_and_oversized_inputs_before_lean() {
        let mut output = ptr::dangling_mut();
        let mut len = 99usize;
        let short = [0u8; 5];
        let oversized = vec![0u8; MAX_FRAME_BYTES + 1];
        // SAFETY: each call triggers a pre-Lean guard check in `provisiond_guard_eval`.
        unsafe {
            assert_eq!(
                provisiond_guard_eval(ptr::null(), 6, &mut output, &mut len),
                PROVISIOND_GUARD_MALFORMED
            );
            assert!(output.is_null() && len == 0);

            output = ptr::dangling_mut();
            len = 99;
            assert_eq!(
                provisiond_guard_eval(short.as_ptr(), 0, &mut output, &mut len),
                PROVISIOND_GUARD_MALFORMED
            );
            assert!(output.is_null() && len == 0);

            output = ptr::dangling_mut();
            len = 99;
            assert_eq!(
                provisiond_guard_eval(short.as_ptr(), short.len(), &mut output, &mut len),
                PROVISIOND_GUARD_MALFORMED
            );
            assert!(output.is_null() && len == 0);

            output = ptr::dangling_mut();
            len = 99;
            assert_eq!(
                provisiond_guard_eval(oversized.as_ptr(), oversized.len(), &mut output, &mut len),
                PROVISIOND_GUARD_BOUNDS
            );
            assert!(output.is_null() && len == 0);

            output = ptr::dangling_mut();
            assert_eq!(
                provisiond_guard_eval(short.as_ptr(), 6, &mut output, ptr::null_mut()),
                PROVISIOND_GUARD_MALFORMED
            );
            assert!(output.is_null());

            len = 99;
            assert_eq!(
                provisiond_guard_eval(short.as_ptr(), 6, ptr::null_mut(), &mut len),
                PROVISIOND_GUARD_MALFORMED
            );
            assert_eq!(len, 0);
        }
    }
}

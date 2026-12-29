//! Running another program with the call on its stdin.
use std::fs::File;
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// A file without a name that holds this text, read from its start.
fn holding(text: &[u8]) -> std::io::Result<File> {
    #[cfg(target_os = "linux")]
    let fd = unsafe { libc::memfd_create(c"siso-hook".as_ptr(), libc::MFD_CLOEXEC) };
    #[cfg(not(target_os = "linux"))]
    let fd = unsafe {
        let stream = libc::tmpfile();
        if stream.is_null() { -1 } else { libc::fcntl(libc::fileno(stream), libc::F_DUPFD_CLOEXEC, 3) }
    };
    if fd < 0 {
        return Err(std::io::Error::last_os_error());
    }
    let mut file = File::from(unsafe { OwnedFd::from_raw_fd(fd) });
    file.write_all(text)?;
    file.seek(SeekFrom::Start(0))?;
    Ok(file)
}

/// Become the hook this stands in for. Same process, so the host's timeout still ends it. Comes back only when it could not start.
pub fn become_hook(command: &str, text: &[u8]) -> std::io::Error {
    match holding(text) {
        Ok(stdin) => Command::new("/bin/sh").arg("-c").arg(format!("exec {command}")).stdin(stdin).exec(),
        Err(e) => e,
    }
}

/// What the program prints, or None when it fails, is too slow or prints too much.
pub fn output(program: &Path, text: &[u8], set: &[(&str, &str)], timeout: Duration, most: usize) -> Option<Vec<u8>> {
    let end = Instant::now() + timeout;
    let mut child = Command::new(program).envs(set.iter().copied()).stdin(holding(text).ok()?).stdout(Stdio::piped()).stderr(Stdio::null()).spawn().ok()?;
    let read = child.stdout.take().and_then(|mut out| {
        let mut said = Vec::new();
        let mut chunk = [0; 16384];
        loop {
            let left = end.saturating_duration_since(Instant::now()).as_millis().min(60_000) as i32;
            let mut poll = libc::pollfd { fd: out.as_raw_fd(), events: libc::POLLIN, revents: 0 };
            if left == 0 || unsafe { libc::poll(&mut poll, 1, left) } <= 0 {
                return None;
            }
            match out.read(&mut chunk) {
                Ok(0) => return Some(said),
                Ok(n) => said.extend_from_slice(&chunk[..n]),
                Err(_) => return None,
            }
            if said.len() > most {
                return None;
            }
        }
    });
    if read.is_none() {
        let _ = child.kill();
    }
    let ended = child.wait().ok()?;
    read.filter(|_| ended.success())
}

//! Shell execution tool.
//!
//! The Python wrapper (``openjarvis.tools.shell_exec``) owns the security
//! contract — approval, capability check, risk classification — and delegates
//! execution here. This backend therefore has to reproduce the wrapper's
//! execution semantics exactly:
//!
//! * a minimal, allowlisted child environment instead of the parent's,
//! * an explicit ``env_passthrough`` list for anything else,
//! * a bounded wall-clock timeout that terminates the process tree,
//! * per-stream output truncation so a chatty child cannot exhaust memory.
//!
//! Anything decided *before* execution (authorization, approvals, audit) stays
//! in Python; nothing here can widen what the gateway allowed.

use crate::traits::BaseTool;
use once_cell::sync::Lazy;
use openjarvis_core::{OpenJarvisError, ToolResult, ToolSpec};
use serde_json::Value;
use std::collections::HashMap;
use std::io::Read;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::thread;
use std::time::{Duration, Instant};

/// Maximum bytes captured per stream, matching the Python fallback.
pub const MAX_OUTPUT_BYTES: usize = 102_400;

/// Default wall-clock timeout, matching the Python fallback.
pub const DEFAULT_TIMEOUT_SECS: u64 = 30;

/// Hard ceiling on a requested timeout, matching the Python fallback.
pub const MAX_TIMEOUT_SECS: u64 = 300;

/// How often the parent checks whether the child has exited.
const POLL_INTERVAL: Duration = Duration::from_millis(10);

/// Bound on waiting for the pipe readers after the child was reaped.
///
/// A descendant that escaped the process tree can keep a pipe open forever.
/// Waiting on it without a bound is exactly the "timeout hangs" failure mode,
/// so the readers are given a grace period and then abandoned.
const READER_GRACE: Duration = Duration::from_secs(5);

/// Environment variables always passed through on every platform.
const PORTABLE_ENV_KEYS: [&str; 5] = ["PATH", "HOME", "USER", "LANG", "TERM"];

/// Windows needs these to bootstrap ordinary child processes: missing
/// ``SystemRoot`` breaks Winsock/DNS initialization, while missing
/// ``LOCALAPPDATA`` can make the Store Python launcher provision a fresh
/// interpreter in the current directory. They stay conditional so a POSIX host
/// that happens to define similarly named variables does not widen the
/// minimal environment.
const WINDOWS_ENV_KEYS: [&str; 9] = [
    "SystemRoot",
    "SystemDrive",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
];

static SPEC: Lazy<ToolSpec> = Lazy::new(|| ToolSpec {
    name: "shell_exec".into(),
    description: "Execute a shell command and return its output. Runs with a minimal environment."
        .into(),
    parameters: serde_json::json!({
        "type": "object",
        "properties": {
            "command": { "type": "string", "description": "Shell command to execute" },
            "cwd": { "type": "string", "description": "Working directory (optional)" },
            "timeout": {
                "type": "integer",
                "description": "Wall-clock timeout in seconds (default 30, max 300)"
            },
            "env_passthrough": {
                "type": "array",
                "items": { "type": "string" },
                "description": "Additional environment variable names to copy from the parent environment"
            }
        },
        "required": ["command"]
    }),
    category: "system".into(),
    cost_estimate: 0.0,
    latency_estimate: 0.0,
    requires_confirmation: true,
    timeout_seconds: 30.0,
    required_capabilities: vec!["code:execute".into()],
    metadata: HashMap::new(),
});

/// Result of one shell execution, with the fields the Python wrapper needs to
/// build its ``ToolResult`` without re-parsing the human-readable content.
#[derive(Debug, Clone, Default)]
pub struct ShellOutput {
    pub stdout: String,
    pub stderr: String,
    pub exit_code: i32,
    pub timed_out: bool,
    pub stdout_truncated: bool,
    pub stderr_truncated: bool,
    pub timeout_secs: u64,
}

impl ShellOutput {
    /// Whether either stream hit the output limit.
    pub fn truncated(&self) -> bool {
        self.stdout_truncated || self.stderr_truncated
    }

    /// Whether the command completed successfully within its timeout.
    pub fn success(&self) -> bool {
        !self.timed_out && self.exit_code == 0
    }

    /// The rendered result, in the format the Python wrapper already consumed.
    ///
    /// A truncation is stated in the text as well as in the structured flags:
    /// whoever reads the content must be able to tell that what they see is not
    /// the whole output.
    pub fn content(&self) -> String {
        let mut stdout = self.stdout.clone();
        if self.stdout_truncated {
            stdout.push_str("\n... (stdout truncated)");
        }
        let mut stderr = self.stderr.clone();
        if self.stderr_truncated {
            stderr.push_str("\n... (stderr truncated)");
        }
        let mut content = format!(
            "Exit code: {}\n--- stdout ---\n{}\n--- stderr ---\n{}",
            self.exit_code, stdout, stderr
        );
        if self.timed_out {
            content.push_str(&format!(
                "\nCommand timed out after {} seconds; the process tree was terminated.",
                self.timeout_secs
            ));
        }
        content
    }
}

#[derive(Debug, Clone, Copy)]
enum Stream {
    Stdout,
    Stderr,
}

pub struct ShellExecTool;

impl ShellExecTool {
    /// Run *params* and return the structured result.
    ///
    /// Errors are returned as plain strings because every one of them is
    /// user-facing content: the Python wrapper turns them into an unsuccessful
    /// ``ToolResult`` and the Rust tool reports them the same way.
    pub fn run(&self, params: &Value) -> Result<ShellOutput, String> {
        let command = params["command"].as_str().unwrap_or("");
        if command.trim().is_empty() {
            return Err("shell_exec requires a non-empty command".into());
        }

        let timeout_secs = resolve_timeout(params);
        let passthrough = parse_env_passthrough(params)?;

        let mut cmd = shell_command(command);
        if let Some(dir) = params["cwd"].as_str().filter(|dir| !dir.is_empty()) {
            cmd.current_dir(dir);
        }
        apply_environment(&mut cmd, &passthrough);
        cmd.stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        #[cfg(unix)]
        {
            // Put the shell in its own process group so a timeout can signal
            // the shell *and* everything it started, not just the shell.
            use std::os::unix::process::CommandExt;
            cmd.process_group(0);
        }

        let mut child = cmd
            .spawn()
            .map_err(|err| format!("Failed to execute: {err}"))?;

        let (sender, receiver) = mpsc::channel();
        if let Some(pipe) = child.stdout.take() {
            let sender = sender.clone();
            thread::spawn(move || {
                let _ = sender.send((Stream::Stdout, read_capped(pipe, MAX_OUTPUT_BYTES)));
            });
        }
        if let Some(pipe) = child.stderr.take() {
            let sender = sender.clone();
            thread::spawn(move || {
                let _ = sender.send((Stream::Stderr, read_capped(pipe, MAX_OUTPUT_BYTES)));
            });
        }
        drop(sender);

        let deadline = Instant::now() + Duration::from_secs(timeout_secs);
        let mut timed_out = false;
        let exit_code: i32;
        loop {
            match child.try_wait() {
                Ok(Some(status)) => {
                    exit_code = status.code().unwrap_or(-1);
                    break;
                }
                Ok(None) => {
                    if Instant::now() >= deadline {
                        timed_out = true;
                        terminate_tree(&mut child);
                        // Report -1 rather than the platform's "terminated"
                        // status: the command did not exit on its own, and the
                        // Python fallback uses -1 for exactly this case.
                        exit_code = -1;
                        break;
                    }
                    thread::sleep(POLL_INTERVAL);
                }
                Err(err) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(format!("Failed to wait for the command: {err}"));
                }
            }
        }

        let (stdout, stdout_truncated, stderr, stderr_truncated) = collect_output(receiver);
        Ok(ShellOutput {
            stdout,
            stderr,
            exit_code,
            timed_out,
            stdout_truncated,
            stderr_truncated,
            timeout_secs,
        })
    }
}

impl BaseTool for ShellExecTool {
    fn tool_id(&self) -> &str {
        "shell_exec"
    }
    fn spec(&self) -> &ToolSpec {
        &SPEC
    }
    fn execute(&self, params: &Value) -> Result<ToolResult, OpenJarvisError> {
        let output = match self.run(params) {
            Ok(output) => output,
            // A command that cannot even start has always been reported as an
            // unsuccessful result rather than a registry error. Keep that.
            Err(message) => return Ok(ToolResult::failure("shell_exec", message)),
        };

        let mut result = if output.success() {
            ToolResult::success("shell_exec", output.content())
        } else {
            ToolResult::failure("shell_exec", output.content())
        };
        result
            .metadata
            .insert("returncode".into(), serde_json::json!(output.exit_code));
        result
            .metadata
            .insert("timed_out".into(), serde_json::json!(output.timed_out));
        result
            .metadata
            .insert("truncated".into(), serde_json::json!(output.truncated()));
        result.metadata.insert(
            "timeout_seconds".into(),
            serde_json::json!(output.timeout_secs),
        );
        Ok(result)
    }
}

/// Build the platform shell invocation without touching its environment.
fn shell_command(command: &str) -> Command {
    if cfg!(windows) {
        let mut cmd = Command::new("cmd");
        cmd.arg("/C");
        // ``cmd`` parses its own command line, so handing it a std-quoted
        // argument rewrites every embedded quote: a command such as
        // ``python -c "print(1)"`` arrives as a syntax error. ``raw_arg``
        // appends the command verbatim, which is what the Python fallback
        // does with ``subprocess(shell=True)`` and what parity requires.
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.raw_arg(command);
        }
        cmd
    } else {
        let mut shell = Command::new("sh");
        shell.args(["-c", command]);
        shell
    }
}

fn baseline_env_keys() -> Vec<&'static str> {
    let mut keys = PORTABLE_ENV_KEYS.to_vec();
    if cfg!(windows) {
        keys.extend_from_slice(&WINDOWS_ENV_KEYS);
    }
    keys
}

/// Replace the inherited environment with the deliberate baseline.
///
/// Isolation comes first: a child must never see the daemon's environment,
/// which can hold API keys, tokens and integration credentials. Passthrough
/// entries only re-expose variables that already exist in the parent
/// environment — they can never inject a value — so a name that is also a
/// baseline key resolves to the same parent value and order cannot change
/// meaning.
fn apply_environment(cmd: &mut Command, passthrough: &[String]) {
    cmd.env_clear();
    for key in baseline_env_keys() {
        if let Ok(value) = std::env::var(key) {
            cmd.env(key, value);
        }
    }
    for key in passthrough {
        if let Ok(value) = std::env::var(key.as_str()) {
            cmd.env(key.as_str(), value);
        }
    }
}

/// Whether *name* is a plausible environment variable name.
fn is_valid_env_name(name: &str) -> bool {
    let mut chars = name.chars();
    match chars.next() {
        Some(first) if first.is_ascii_alphabetic() || first == '_' => {}
        _ => return false,
    }
    chars.all(|ch| ch.is_ascii_alphanumeric() || ch == '_')
}

fn parse_env_passthrough(params: &Value) -> Result<Vec<String>, String> {
    let Some(raw) = params.get("env_passthrough") else {
        return Ok(Vec::new());
    };
    if raw.is_null() {
        return Ok(Vec::new());
    }
    let Some(items) = raw.as_array() else {
        return Err("env_passthrough must be a list of environment variable names".into());
    };
    let mut names = Vec::with_capacity(items.len());
    for (index, item) in items.iter().enumerate() {
        let Some(name) = item.as_str() else {
            return Err(format!("env_passthrough[{index}] must be a string"));
        };
        if !is_valid_env_name(name) {
            // The offending text is not echoed: a caller that confused a
            // secret *value* for a variable name must not have it logged.
            return Err(format!(
                "env_passthrough[{index}] is not a valid environment variable name"
            ));
        }
        names.push(name.to_string());
    }
    Ok(names)
}

fn resolve_timeout(params: &Value) -> u64 {
    let requested = params
        .get("timeout")
        .and_then(|value| {
            value.as_f64().or_else(|| {
                value
                    .as_str()
                    .and_then(|raw| raw.trim().parse::<f64>().ok())
            })
        })
        .unwrap_or(DEFAULT_TIMEOUT_SECS as f64);
    let bounded = requested.clamp(1.0, MAX_TIMEOUT_SECS as f64);
    bounded as u64
}

/// Terminate the child and its descendants, then reap it.
fn terminate_tree(child: &mut Child) {
    let pid = child.id();

    #[cfg(windows)]
    {
        // Child::kill terminates exactly one process; a shell that already
        // started a grandchild would leave it running.
        let _ = Command::new("taskkill")
            .args(["/F", "/T", "/PID", &pid.to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(unix)]
    {
        // The shell leads its own process group (see process_group(0) above),
        // so a negative pid signals the shell and every descendant.
        let _ = Command::new("kill")
            .args(["-KILL", &format!("-{pid}")])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }

    // Backstop for platforms without the helpers above, and for a shell that
    // ignored the group signal. Waiting reaps the child so it cannot linger as
    // a zombie and its pipe handles are released.
    let _ = child.kill();
    let _ = child.wait();
}

/// Read *stream* to EOF, keeping at most *limit* bytes.
///
/// Reading always continues past the limit and simply stops storing, so a
/// child that writes megabytes does not block on a full pipe. That is what
/// keeps simultaneous stdout and stderr traffic deadlock-free: both pipes are
/// drained independently of how much is retained.
fn read_capped<R: Read>(mut stream: R, limit: usize) -> (Vec<u8>, bool) {
    let mut kept: Vec<u8> = Vec::with_capacity(limit.min(8 * 1024));
    let mut truncated = false;
    let mut buffer = [0u8; 8192];
    loop {
        match stream.read(&mut buffer) {
            Ok(0) => break,
            Ok(read) => {
                let room = limit.saturating_sub(kept.len());
                if room == 0 {
                    truncated = true;
                } else if read > room {
                    kept.extend_from_slice(&buffer[..room]);
                    truncated = true;
                } else {
                    kept.extend_from_slice(&buffer[..read]);
                }
            }
            Err(ref err) if err.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
    (kept, truncated)
}

/// Drop a trailing byte sequence that a byte-count cut left incomplete.
fn trim_partial_utf8(bytes: &[u8]) -> &[u8] {
    let mut end = bytes.len();
    // At most three trailing bytes can belong to an unfinished sequence.
    for _ in 0..3 {
        if end == 0 {
            break;
        }
        match std::str::from_utf8(&bytes[..end]) {
            Ok(_) => break,
            Err(err) if err.error_len().is_none() => end -= 1,
            Err(_) => break,
        }
    }
    &bytes[..end]
}

/// Decode captured bytes, keeping the result valid UTF-8 at a cut boundary.
fn decode(bytes: &[u8], truncated: bool) -> String {
    let usable = if truncated {
        trim_partial_utf8(bytes)
    } else {
        bytes
    };
    String::from_utf8_lossy(usable).into_owned()
}

fn collect_output(
    receiver: mpsc::Receiver<(Stream, (Vec<u8>, bool))>,
) -> (String, bool, String, bool) {
    let deadline = Instant::now() + READER_GRACE;
    let mut stdout: Option<(Vec<u8>, bool)> = None;
    let mut stderr: Option<(Vec<u8>, bool)> = None;
    while stdout.is_none() || stderr.is_none() {
        let now = Instant::now();
        if now >= deadline {
            break;
        }
        match receiver.recv_timeout(deadline - now) {
            Ok((Stream::Stdout, payload)) => stdout = Some(payload),
            Ok((Stream::Stderr, payload)) => stderr = Some(payload),
            Err(RecvTimeoutError::Timeout) | Err(RecvTimeoutError::Disconnected) => break,
        }
    }
    let (stdout_bytes, stdout_truncated) = stdout.unwrap_or_default();
    let (stderr_bytes, stderr_truncated) = stderr.unwrap_or_default();
    (
        decode(&stdout_bytes, stdout_truncated),
        stdout_truncated,
        decode(&stderr_bytes, stderr_truncated),
        stderr_truncated,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    fn run(params: serde_json::Value) -> ShellOutput {
        ShellExecTool
            .run(&params)
            .unwrap_or_else(|err| panic!("shell_exec failed: {err}"))
    }

    /// A command that sleeps for ~5 seconds on either platform.
    fn slow_command() -> &'static str {
        if cfg!(windows) {
            "ping -n 6 127.0.0.1 >NUL"
        } else {
            "sleep 5"
        }
    }

    fn echo_var(name: &str) -> String {
        if cfg!(windows) {
            format!("echo %{name}%")
        } else {
            format!("echo ${name}")
        }
    }

    #[test]
    fn command_that_finishes_before_the_deadline_is_not_timed_out() {
        let output = run(serde_json::json!({"command": "echo hello", "timeout": 20}));
        assert!(!output.timed_out);
        assert_eq!(output.exit_code, 0);
        assert!(
            output.stdout.contains("hello"),
            "stdout: {:?}",
            output.stdout
        );
        assert!(output.success());
        assert_eq!(output.timeout_secs, 20);
    }

    #[test]
    fn command_that_exceeds_the_deadline_is_terminated_and_reported() {
        let started = Instant::now();
        let output = run(serde_json::json!({"command": slow_command(), "timeout": 1}));
        let elapsed = started.elapsed();
        assert!(output.timed_out, "the command should have timed out");
        assert_eq!(output.exit_code, -1);
        assert!(!output.success());
        assert!(
            output.content().contains("timed out"),
            "content: {}",
            output.content()
        );
        // The child slept for five seconds; a working timeout returns early.
        assert!(elapsed < Duration::from_secs(4), "timeout took {elapsed:?}");
    }

    #[test]
    fn repeated_timeouts_do_not_accumulate_state() {
        for _ in 0..3 {
            let output = run(serde_json::json!({"command": slow_command(), "timeout": 1}));
            assert!(output.timed_out);
            assert_eq!(output.exit_code, -1);
        }
        // The backend still works normally afterwards.
        let output = run(serde_json::json!({"command": "echo after", "timeout": 10}));
        assert!(!output.timed_out);
        assert!(output.stdout.contains("after"));
    }

    #[test]
    fn timeout_is_clamped_to_the_supported_range() {
        assert_eq!(
            resolve_timeout(&serde_json::json!({"timeout": 0})),
            1,
            "a non-positive timeout is raised to the minimum"
        );
        assert_eq!(
            resolve_timeout(&serde_json::json!({"timeout": 9999})),
            MAX_TIMEOUT_SECS
        );
        assert_eq!(
            resolve_timeout(&serde_json::json!({})),
            DEFAULT_TIMEOUT_SECS
        );
    }

    #[test]
    fn parent_environment_is_not_inherited() {
        let name = "OPENJARVIS_RUST_SHELL_SECRET";
        std::env::set_var(name, "must-not-leak");
        let output = run(serde_json::json!({
            "command": echo_var(name),
            "timeout": 20
        }));
        assert!(
            !output.stdout.contains("must-not-leak"),
            "child inherited the parent environment: {:?}",
            output.stdout
        );
        std::env::remove_var(name);
    }

    #[test]
    fn env_passthrough_exposes_only_the_requested_variable() {
        let allowed = "OPENJARVIS_RUST_SHELL_ALLOWED";
        let other = "OPENJARVIS_RUST_SHELL_OTHER";
        std::env::set_var(allowed, "allowed-value");
        std::env::set_var(other, "other-value");
        let output = run(serde_json::json!({
            "command": echo_var(allowed),
            "timeout": 20,
            "env_passthrough": [allowed]
        }));
        assert!(
            output.stdout.contains("allowed-value"),
            "passthrough did not reach the child: {:?}",
            output.stdout
        );

        let blocked = run(serde_json::json!({
            "command": echo_var(other),
            "timeout": 20
        }));
        assert!(
            !blocked.stdout.contains("other-value"),
            "an unlisted variable leaked: {:?}",
            blocked.stdout
        );
        std::env::remove_var(allowed);
        std::env::remove_var(other);
    }

    #[test]
    fn invalid_passthrough_names_are_rejected() {
        for name in [
            "",
            "1BAD",
            "WITH=EQ",
            "WITH-DASH",
            "WITH SPACE",
            "SEMI;COLON",
        ] {
            let error = ShellExecTool
                .run(&serde_json::json!({
                    "command": "echo hi",
                    "env_passthrough": [name]
                }))
                .expect_err("an invalid name must be rejected");
            assert!(
                !error.contains(name) || name.is_empty(),
                "the rejected value must not be echoed: {error}"
            );
        }
    }

    #[test]
    fn passthrough_must_be_a_list_of_strings() {
        assert!(ShellExecTool
            .run(&serde_json::json!({"command": "echo hi", "env_passthrough": "PATH"}))
            .is_err());
        assert!(ShellExecTool
            .run(&serde_json::json!({"command": "echo hi", "env_passthrough": [42]}))
            .is_err());
    }

    #[test]
    fn empty_command_is_rejected() {
        assert!(ShellExecTool
            .run(&serde_json::json!({"command": "   "}))
            .is_err());
    }

    #[test]
    fn read_capped_keeps_everything_below_the_limit() {
        let data = vec![b'A'; 100];
        let (kept, truncated) = read_capped(Cursor::new(data), 1024);
        assert_eq!(kept.len(), 100);
        assert!(!truncated);
    }

    #[test]
    fn read_capped_keeps_exactly_the_limit_without_truncating() {
        let data = vec![b'A'; 1024];
        let (kept, truncated) = read_capped(Cursor::new(data), 1024);
        assert_eq!(kept.len(), 1024);
        assert!(!truncated);
    }

    #[test]
    fn read_capped_stops_storing_but_drains_past_the_limit() {
        let data = vec![b'A'; 200_000];
        let (kept, truncated) = read_capped(Cursor::new(data), 1024);
        assert_eq!(kept.len(), 1024);
        assert!(truncated);
    }

    #[test]
    fn truncation_keeps_the_output_valid_utf8() {
        // "é" is two bytes; cutting after the first byte must not yield
        // replacement characters.
        let mut data = vec![b'x'];
        data.extend_from_slice("é".as_bytes());
        let cut = &data[..2];
        assert_eq!(decode(cut, true), "x");
        assert_eq!(trim_partial_utf8(cut), b"x".as_slice());
    }

    #[test]
    fn env_names_are_validated_strictly() {
        for good in ["PATH", "_PRIVATE", "OPENJARVIS_TOKEN9", "a"] {
            assert!(is_valid_env_name(good), "{good} should be accepted");
        }
        for bad in ["", "1ABC", "A-B", "A B", "A=B", "A\0B"] {
            assert!(!is_valid_env_name(bad), "{bad} should be rejected");
        }
    }
}

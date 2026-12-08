use std::collections::{HashMap, HashSet};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

pub fn is_hidden(path: &Path) -> bool {
    #[cfg(unix)]
    {
        path.file_name()
            .and_then(|n| n.to_str())
            .map(|n| n.starts_with('.'))
            .unwrap_or(false)
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_HIDDEN: u32 = 0x2;
        fs::metadata(path)
            .map(|meta| meta.file_attributes() & FILE_ATTRIBUTE_HIDDEN != 0)
            .unwrap_or(false)
    }
    #[cfg(not(any(unix, windows)))]
    {
        false
    }
}

/// Move a single file, falling back to copy+remove on cross-device errors (EXDEV).
pub fn safe_move(from: &Path, to: &Path) -> io::Result<()> {
    if fs::rename(from, to).is_ok() {
        return Ok(());
    }
    fs::copy(from, to)?;
    fs::remove_file(from)?;
    Ok(())
}

/// Find a free destination filename (`file.ext`, `file_1.ext`, ..., `file_999.ext`).
pub fn resolve_naming_conflict(path: &Path) -> io::Result<PathBuf> {
    if !path.exists() {
        return Ok(path.to_path_buf());
    }
    let parent = path.parent().unwrap_or_else(|| Path::new("."));
    let stem = path
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("file");
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| format!(".{e}"))
        .unwrap_or_default();

    for i in 1..1000 {
        let candidate = parent.join(format!("{stem}_{i}{ext}"));
        if !candidate.exists() {
            return Ok(candidate);
        }
    }

    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        "Could not find available filename after 999 attempts",
    ))
}

/// Coordinates unique destination reservations across parallel Rayon threads
/// to prevent TOCTOU overwrites (including case-insensitive collisions on Windows/macOS).
pub struct DestinationAllocator {
    reserved: Mutex<HashSet<String>>,
}

impl Default for DestinationAllocator {
    fn default() -> Self {
        Self::new()
    }
}

impl DestinationAllocator {
    pub fn new() -> Self {
        Self {
            reserved: Mutex::new(HashSet::new()),
        }
    }

    fn key(path: &Path) -> String {
        let raw = path.to_string_lossy();
        if cfg!(any(target_os = "windows", target_os = "macos")) {
            raw.to_lowercase()
        } else {
            raw.into_owned()
        }
    }

    pub fn reserve(&self, target_path: &Path) -> io::Result<PathBuf> {
        let mut reserved = self.reserved.lock().unwrap();
        let initial_key = Self::key(target_path);
        if !target_path.exists() && !reserved.contains(&initial_key) {
            reserved.insert(initial_key);
            return Ok(target_path.to_path_buf());
        }

        let parent = target_path.parent().unwrap_or_else(|| Path::new("."));
        let stem = target_path
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("file");
        let ext = target_path
            .extension()
            .and_then(|e| e.to_str())
            .map(|e| format!(".{e}"))
            .unwrap_or_default();

        for i in 1..1000 {
            let candidate = parent.join(format!("{stem}_{i}{ext}"));
            let k = Self::key(&candidate);
            if !candidate.exists() && !reserved.contains(&k) {
                reserved.insert(k);
                return Ok(candidate);
            }
        }

        Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "Could not find available filename after 999 attempts",
        ))
    }
}

pub struct LazyDirManager {
    created_dirs: Arc<Mutex<HashMap<PathBuf, bool>>>,
}

impl Default for LazyDirManager {
    fn default() -> Self {
        Self::new()
    }
}

impl LazyDirManager {
    pub fn new() -> Self {
        Self {
            created_dirs: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    /// Only creates directory if not already created in this session
    pub fn ensure_dir_exists(&self, path: &Path) -> io::Result<()> {
        let mut cache = self.created_dirs.lock().unwrap();

        if cache.contains_key(path) {
            return Ok(());
        }

        if !path.exists() {
            fs::create_dir_all(path)?;
        }

        cache.insert(path.to_path_buf(), true);
        Ok(())
    }

    /// True if the path has already been created/verified in this session
    pub fn is_known(&self, path: &Path) -> bool {
        self.created_dirs.lock().unwrap().contains_key(path)
    }
}

pub struct SafeLogger {
    log_entries: Arc<Mutex<Vec<LogEntry>>>,
}

#[derive(Debug, Clone)]
pub struct LogEntry {
    pub level: LogLevel,
    pub message: String,
    #[allow(dead_code)]
    pub details: Option<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum LogLevel {
    Info,
    Success,
    #[allow(dead_code)]
    Warning,
    Error,
}

impl Default for SafeLogger {
    fn default() -> Self {
        Self::new()
    }
}

impl SafeLogger {
    pub fn new() -> Self {
        Self {
            log_entries: Arc::new(Mutex::new(Vec::new())),
        }
    }

    pub fn log(&self, level: LogLevel, message: String, details: Option<String>) {
        if let Ok(mut entries) = self.log_entries.lock() {
            entries.push(LogEntry {
                level,
                message,
                details,
            });
        }
    }

    pub fn get_logs(&self) -> Vec<LogEntry> {
        self.log_entries
            .lock()
            .map(|e| e.clone())
            .unwrap_or_default()
    }
}

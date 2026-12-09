//! Persistent localhost IPC clients for Artemis Helper HTTP (`18888`),
//! InputDaemon TCP (`18889`), and fast non-blocking UI wait conditions.

use std::collections::BTreeMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use crate::adb_wire::{adb_forward_create, adb_forward_remove, adb_list_forwards, adb_shell};
use crate::json::{obj, parse_json, Json};
use crate::xml_ui::{parse_hierarchy_xml, ParsedHierarchy};

pub const HELPER_PORT: u16 = 18888;
pub const INPUT_DAEMON_PORT: u16 = 18889;
pub const FAST_DUMP_PORT: u16 = 18890;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DeviceProfile {
    pub serial: String,
    pub fingerprint: String,
    pub sdk_level: u32,
    pub is_root: bool,
    pub has_uinput: bool,
    pub is_redroid: bool,
    pub has_artemis: bool,
    pub has_input_daemon: bool,
    pub display_ids: Vec<i32>,
    pub ime_package: Option<String>,
    pub screen_size: [i32; 2],
    pub set_text_quirks: BTreeMap<String, bool>,
    pub probed_at: i64,
}

pub fn compute_set_text_quirks(sdk_level: u32) -> BTreeMap<String, bool> {
    let mut quirks = BTreeMap::new();
    quirks.insert(
        "set_text_unsupported".to_string(),
        sdk_level > 0 && sdk_level < 21,
    );
    quirks.insert(
        "needs_focus_before_set_text".to_string(),
        sdk_level > 0 && sdk_level < 24,
    );
    quirks.insert("prefer_clipboard_for_multiline".to_string(), true);
    quirks
}

impl DeviceProfile {
    pub fn to_json(&self) -> Json {
        let mut quirks_map = BTreeMap::new();
        for (k, v) in &self.set_text_quirks {
            quirks_map.insert(k.clone(), Json::Bool(*v));
        }
        obj(vec![
            ("serial", Json::Str(self.serial.clone())),
            ("fingerprint", Json::Str(self.fingerprint.clone())),
            ("sdk_level", Json::Int(self.sdk_level as i64)),
            ("is_root", Json::Bool(self.is_root)),
            ("has_uinput", Json::Bool(self.has_uinput)),
            ("is_redroid", Json::Bool(self.is_redroid)),
            ("has_artemis", Json::Bool(self.has_artemis)),
            ("has_input_daemon", Json::Bool(self.has_input_daemon)),
            (
                "display_ids",
                Json::Arr(
                    self.display_ids
                        .iter()
                        .map(|&id| Json::Int(id as i64))
                        .collect(),
                ),
            ),
            (
                "ime_package",
                self.ime_package
                    .as_ref()
                    .map(|s| Json::Str(s.clone()))
                    .unwrap_or(Json::Null),
            ),
            (
                "screen_size",
                Json::Arr(vec![
                    Json::Int(self.screen_size[0] as i64),
                    Json::Int(self.screen_size[1] as i64),
                ]),
            ),
            ("set_text_quirks", Json::Obj(quirks_map)),
            ("probed_at", Json::Int(self.probed_at)),
        ])
    }

    pub fn from_json(v: &Json) -> Option<Self> {
        let serial = v.get_str("serial")?.trim().to_string();
        if serial.is_empty() {
            return None;
        }
        let fingerprint = v.get_str("fingerprint").unwrap_or("").to_string();
        let sdk_level = v.get_i64("sdk_level").unwrap_or(0).max(0) as u32;
        let is_root = v.get_bool("is_root").unwrap_or(false);
        let has_uinput = v.get_bool("has_uinput").unwrap_or(false);
        let is_redroid = v.get_bool("is_redroid").unwrap_or(false);
        let has_artemis = v.get_bool("has_artemis").unwrap_or(false);
        let has_input_daemon = v.get_bool("has_input_daemon").unwrap_or(false);
        let mut display_ids: Vec<i32> = v
            .get("display_ids")
            .and_then(Json::as_arr)
            .map(|arr| {
                arr.iter()
                    .filter_map(Json::as_i64)
                    .map(|n| n as i32)
                    .collect()
            })
            .unwrap_or_default();
        if display_ids.is_empty() {
            display_ids.push(0);
        }
        let ime_package = v
            .get_str("ime_package")
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string());
        let screen_arr = v.get("screen_size").and_then(Json::as_arr);
        let sw = screen_arr
            .and_then(|a| a.first())
            .and_then(Json::as_i64)
            .unwrap_or(1080) as i32;
        let sh = screen_arr
            .and_then(|a| a.get(1))
            .and_then(Json::as_i64)
            .unwrap_or(2400) as i32;
        let screen_size = if sw > 0 && sh > 0 {
            [sw, sh]
        } else {
            [1080, 2400]
        };
        let mut set_text_quirks = match v.get("set_text_quirks") {
            Some(Json::Obj(m)) => {
                let mut out = BTreeMap::new();
                for (k, val) in m {
                    if let Some(b) = val.as_bool() {
                        out.insert(k.clone(), b);
                    }
                }
                out
            }
            _ => BTreeMap::new(),
        };
        if set_text_quirks.is_empty() {
            set_text_quirks = compute_set_text_quirks(sdk_level);
        }
        let probed_at = v.get_i64("probed_at").unwrap_or(0);
        Some(Self {
            serial,
            fingerprint,
            sdk_level,
            is_root,
            has_uinput,
            is_redroid,
            has_artemis,
            has_input_daemon,
            display_ids,
            ime_package,
            screen_size,
            set_text_quirks,
            probed_at,
        })
    }
}

pub fn sanitize_serial(serial: &str) -> String {
    let mut out = String::with_capacity(serial.len());
    for ch in serial.trim().chars() {
        if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') {
            out.push(ch);
        } else {
            out.push('_');
        }
    }
    if out.is_empty() || out == "." || out == ".." {
        "default".to_string()
    } else {
        out
    }
}

pub fn profile_cache_dir() -> PathBuf {
    if let Ok(custom) = std::env::var("AGENTDROID_PROFILES_DIR") {
        let trimmed = custom.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    let home = std::env::var("HOME").unwrap_or_else(|_| ".".to_string());
    PathBuf::from(home).join(".cache/agentdroid/profiles")
}

pub fn load_profile_from_dir(dir: &Path, serial: &str) -> Option<DeviceProfile> {
    let path = dir.join(format!("{}.json", sanitize_serial(serial)));
    let raw = std::fs::read_to_string(path).ok()?;
    let json = parse_json(&raw).ok()?;
    let prof = DeviceProfile::from_json(&json)?;
    if prof.serial == serial {
        Some(prof)
    } else {
        None
    }
}

static PROFILE_TMP_SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

pub fn save_profile_to_dir(dir: &Path, profile: &DeviceProfile) -> Result<(), String> {
    std::fs::create_dir_all(dir).map_err(|e| format!("create profiles dir: {e}"))?;
    let safe = sanitize_serial(&profile.serial);
    let path = dir.join(format!("{safe}.json"));
    let seq = PROFILE_TMP_SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp = dir.join(format!(".{safe}.{}.{seq}.{nanos}.tmp", std::process::id()));
    if let Err(e) = std::fs::write(&tmp, profile.to_json().to_json_string()) {
        let _ = std::fs::remove_file(&tmp);
        return Err(format!("write profile cache: {e}"));
    }
    std::fs::rename(&tmp, &path).map_err(|e| {
        let _ = std::fs::remove_file(&tmp);
        format!("rename profile cache: {e}")
    })
}

pub fn b64_encode(input: &[u8]) -> String {
    const TBL: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
        let triple = (b0 << 16) | (b1 << 8) | b2;
        out.push(TBL[((triple >> 18) & 0x3F) as usize] as char);
        out.push(TBL[((triple >> 12) & 0x3F) as usize] as char);
        out.push(if chunk.len() > 1 {
            TBL[((triple >> 6) & 0x3F) as usize] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            TBL[(triple & 0x3F) as usize] as char
        } else {
            '='
        });
    }
    out
}

pub fn load_or_create_token(explicit: Option<&str>) -> String {
    load_or_create_token_for(None, explicit)
}

pub fn load_or_create_token_for(serial: Option<&str>, explicit: Option<&str>) -> String {
    if let Some(t) = explicit {
        let trimmed = t.trim();
        if !trimmed.is_empty() {
            return trimmed.to_string();
        }
    }
    if let Ok(t) = std::env::var("AGENTDROID_HELPER_TOKEN") {
        let trimmed = t.trim();
        if trimmed.len() >= 32 {
            return trimmed.to_string();
        }
    }
    let home = std::env::var("HOME").unwrap_or_default();
    let tmp = std::env::temp_dir();
    let fname = match serial.map(str::trim).filter(|s| !s.is_empty()) {
        Some(s) => format!("{}.token", sanitize_serial(s)),
        None => "session.token".to_string(),
    };
    let candidates = [
        tmp.join("agentdroid/helper-token").join(&fname),
        std::path::PathBuf::from(&home)
            .join(".cache/agentdroid/helper-token")
            .join(&fname),
        tmp.join("artemis/helper-token").join(&fname),
        std::path::PathBuf::from(&home)
            .join(".cache/artemis/helper-token")
            .join(&fname),
    ];
    for p in &candidates {
        if let Ok(content) = std::fs::read_to_string(p) {
            let trimmed = content.trim();
            if trimmed.len() >= 32 {
                return trimmed.to_string();
            }
        }
    }
    String::new()
}

fn decode_chunked(raw: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    let mut pos = 0usize;
    while pos < raw.len() {
        let Some(rel_end) = raw[pos..].windows(2).position(|w| w == b"\r\n") else {
            break;
        };
        let len_str = String::from_utf8_lossy(&raw[pos..pos + rel_end]);
        let hex = len_str.split(';').next().unwrap_or("").trim();
        let Ok(sz) = usize::from_str_radix(hex, 16) else {
            break;
        };
        pos += rel_end + 2;
        if sz == 0 || pos + sz > raw.len() {
            break;
        }
        out.extend_from_slice(&raw[pos..pos + sz]);
        pos += sz + 2;
    }
    out
}

pub fn http_request(
    port: u16,
    method: &str,
    path: &str,
    token: &str,
    body_json: Option<&str>,
    timeout_ms: u64,
) -> Result<(u16, String), String> {
    let addr: SocketAddr = format!("127.0.0.1:{port}")
        .parse()
        .map_err(|e| format!("{e}"))?;
    let timeout = Duration::from_millis(timeout_ms.max(200));
    let mut stream =
        TcpStream::connect_timeout(&addr, timeout).map_err(|e| format!("connect {addr}: {e}"))?;
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));
    let _ = stream.set_nodelay(true);

    let mut req = format!(
        "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Artemis-Token: {token}\r\nAccept: application/json\r\nConnection: close\r\n"
    );
    if let Some(body) = body_json {
        req.push_str(&format!(
            "Content-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
            body.len(),
            body
        ));
    } else {
        req.push_str("\r\n");
    }
    stream
        .write_all(req.as_bytes())
        .map_err(|e| format!("http write: {e}"))?;

    let mut raw = Vec::with_capacity(8192);
    stream
        .read_to_end(&mut raw)
        .map_err(|e| format!("http read: {e}"))?;

    let Some(hdr_end) = raw.windows(4).position(|w| w == b"\r\n\r\n") else {
        return Err("Invalid HTTP response".into());
    };
    let hdr_str = String::from_utf8_lossy(&raw[..hdr_end]);
    let status = hdr_str
        .lines()
        .next()
        .and_then(|l| l.split_whitespace().nth(1))
        .and_then(|s| s.parse::<u16>().ok())
        .unwrap_or(0);
    let body_raw = &raw[hdr_end + 4..];
    let body = if hdr_str
        .to_ascii_lowercase()
        .contains("transfer-encoding: chunked")
    {
        String::from_utf8_lossy(&decode_chunked(body_raw)).into_owned()
    } else {
        String::from_utf8_lossy(body_raw).into_owned()
    };
    Ok((status, body))
}

#[derive(Default)]
pub struct SessionState {
    pub forwards: BTreeMap<(String, u16), u16>,
    pub input_socks: BTreeMap<String, BufReader<TcpStream>>,
    pub last_sparse_fallback: BTreeMap<String, Instant>,
    pub last_ui_sig: BTreeMap<String, String>,
    pub profiles: BTreeMap<String, DeviceProfile>,
    pub artemis_events_supported: BTreeMap<String, bool>,
}

fn should_use_cached_profile(live_fp: Option<&str>, cached_fp: &str) -> bool {
    live_fp.map(str::trim) == Some(cached_fp)
}

impl SessionState {
    fn is_port_in_use_by_other(&self, serial: &str, remote_port: u16, local_port: u16) -> bool {
        self.forwards
            .iter()
            .any(|((s, r), &loc)| loc == local_port && (s != serial || *r != remote_port))
    }

    pub fn resolve_forward(&mut self, serial: &str, remote_port: u16) -> Result<u16, String> {
        let key = (serial.to_string(), remote_port);
        if let Some(&p) = self.forwards.get(&key) {
            return Ok(p);
        }
        if let Ok(list) = adb_list_forwards(serial, 2500) {
            for (loc, rem) in list {
                if loc == rem || self.is_port_in_use_by_other(serial, rem, loc) {
                    continue;
                }
                self.forwards
                    .entry((serial.to_string(), rem))
                    .or_insert(loc);
            }
            if let Some(&p) = self.forwards.get(&key) {
                return Ok(p);
            }
        }
        let loc = adb_forward_create(serial, remote_port, 5000)?;
        self.forwards.insert(key, loc);
        Ok(loc)
    }

    pub fn resolve_forward_fresh(&mut self, serial: &str, remote_port: u16) -> Result<u16, String> {
        self.resolve_forward_fresh_with(
            serial,
            remote_port,
            &mut adb_list_forwards,
            &mut adb_forward_remove,
            &mut adb_forward_create,
        )
    }

    pub(crate) fn resolve_forward_fresh_with<L, R, C>(
        &mut self,
        serial: &str,
        remote_port: u16,
        list_fn: &mut L,
        remove_fn: &mut R,
        create_fn: &mut C,
    ) -> Result<u16, String>
    where
        L: FnMut(&str, u64) -> Result<Vec<(u16, u16)>, String>,
        R: FnMut(&str, u16, u64) -> Result<(), String>,
        C: FnMut(&str, u16, u64) -> Result<u16, String>,
    {
        let tracked = self.forwards.remove(&(serial.to_string(), remote_port));
        let tracked_removed = tracked
            .map(|loc| remove_fn(serial, loc, 400).is_ok())
            .unwrap_or(false);
        if remote_port == INPUT_DAEMON_PORT {
            self.input_socks.remove(serial);
        }
        if let Ok(list) = list_fn(serial, 1500) {
            for (loc, rem) in list {
                if Some(loc) == tracked && tracked_removed {
                    continue;
                }
                if rem == remote_port
                    && loc != rem
                    && !self.is_port_in_use_by_other(serial, rem, loc)
                {
                    let _ = remove_fn(serial, loc, 400);
                }
            }
        }
        let loc = create_fn(serial, remote_port, 5000)?;
        self.forwards.insert((serial.to_string(), remote_port), loc);
        Ok(loc)
    }

    pub fn invalidate_forward(&mut self, serial: &str, remote_port: u16) {
        if let Some(loc) = self.forwards.remove(&(serial.to_string(), remote_port)) {
            let _ = adb_forward_remove(serial, loc, 400);
        }
        if remote_port == INPUT_DAEMON_PORT {
            self.input_socks.remove(serial);
        }
    }

    pub fn set_profile(&mut self, serial: &str, profile: DeviceProfile) {
        self.profiles.insert(serial.to_string(), profile);
    }

    pub fn get_or_load_profile(&mut self, serial: &str) -> Option<&DeviceProfile> {
        if !self.profiles.contains_key(serial) {
            let dir = profile_cache_dir();
            if let Some(prof) = load_profile_from_dir(&dir, serial) {
                self.profiles.insert(serial.to_string(), prof);
            }
        }
        self.profiles.get(serial)
    }

    pub fn probe_profile(
        &mut self,
        serial: &str,
        token: &str,
        refresh: bool,
    ) -> Result<DeviceProfile, String> {
        let dir = profile_cache_dir();
        self.probe_profile_with_shell(serial, token, refresh, &dir, &mut |s, cmd, ms| {
            adb_shell(s, cmd, ms)
        })
    }

    pub(crate) fn probe_profile_with_shell<F>(
        &mut self,
        serial: &str,
        token: &str,
        refresh: bool,
        dir: &Path,
        shell_fn: &mut F,
    ) -> Result<DeviceProfile, String>
    where
        F: FnMut(&str, &str, u64) -> Result<String, String>,
    {
        if !refresh {
            if let Some(cached) = self
                .profiles
                .get(serial)
                .cloned()
                .or_else(|| load_profile_from_dir(dir, serial))
            {
                let live_fp = shell_fn(serial, "getprop ro.build.fingerprint", 2500).ok();
                if should_use_cached_profile(live_fp.as_deref(), &cached.fingerprint) {
                    self.profiles.insert(serial.to_string(), cached.clone());
                    return Ok(cached);
                }
            }
        }

        let probe_cmd = concat!(
            "printf '__FP__=%s\\n' \"$(getprop ro.build.fingerprint 2>/dev/null)\"; ",
            "printf '__SDK__=%s\\n' \"$(getprop ro.build.version.sdk 2>/dev/null)\"; ",
            "printf '__UID__=%s\\n' \"$(id -u 2>/dev/null)\"; ",
            "printf '__HW__=%s\\n' \"$(getprop ro.hardware 2>/dev/null)\"; ",
            "printf '__PROD__=%s\\n' \"$(getprop ro.product.name 2>/dev/null)\"; ",
            "printf '__CHARS__=%s\\n' \"$(getprop ro.build.characteristics 2>/dev/null)\"; ",
            "printf '__UINPUT__=%s\\n' \"$([ -e /dev/uinput ] && echo 1 || echo 0)\"; ",
            "printf '__ARTEMIS_PKG__=%s\\n' \"$(pm path com.artemis.helper 2>/dev/null | head -n 1)\"; ",
            "printf '__ACC_SVCS__=%s\\n' \"$(settings get secure enabled_accessibility_services 2>/dev/null)\"; ",
            "printf '__ACC_ON__=%s\\n' \"$(settings get secure accessibility_enabled 2>/dev/null)\"; ",
            "printf '__IME__=%s\\n' \"$(settings get secure default_input_method 2>/dev/null)\"; ",
            "printf '__WMSIZE__=%s\\n' \"$(wm size 2>/dev/null | tr '\\n' ';')\"; ",
            "printf '__DISPLAYS__=%s\\n' \"$(dumpsys display 2>/dev/null | grep -E 'DisplayDeviceInfo|mDisplayId=' | head -n 20 | tr '\\n' ';')\"; ",
            "printf '__INP_PID__=%s\\n' \"$(ps -A -o ARGS 2>/dev/null | grep -c 'com.agentdroid.InputDaemon' || true)\""
        );
        let raw = shell_fn(serial, probe_cmd, 5000)?;
        let mut kv: BTreeMap<String, String> = BTreeMap::new();
        for line in raw.lines() {
            if let Some((k, v)) = line.split_once('=') {
                kv.insert(k.trim().to_string(), v.trim().to_string());
            }
        }
        let fingerprint = kv.get("__FP__").cloned().unwrap_or_default();
        let sdk_level = kv
            .get("__SDK__")
            .and_then(|s| s.parse::<u32>().ok())
            .unwrap_or(0);
        let is_root = kv.get("__UID__").map(|s| s == "0").unwrap_or(false);
        let has_uinput = kv.get("__UINPUT__").map(|s| s == "1").unwrap_or(false);
        let is_redroid = [
            fingerprint.as_str(),
            kv.get("__HW__").map(String::as_str).unwrap_or(""),
            kv.get("__PROD__").map(String::as_str).unwrap_or(""),
            kv.get("__CHARS__").map(String::as_str).unwrap_or(""),
        ]
        .iter()
        .any(|s| s.to_ascii_lowercase().contains("redroid"));

        let artemis_pkg = kv.get("__ARTEMIS_PKG__").map(String::as_str).unwrap_or("");
        let acc_svcs = kv.get("__ACC_SVCS__").map(String::as_str).unwrap_or("");
        let acc_on = kv.get("__ACC_ON__").map(String::as_str).unwrap_or("");
        let mut has_artemis = artemis_pkg.contains("package:")
            && acc_svcs.contains("com.artemis.helper/.ArtemisAccessibilityService")
            && acc_on == "1";
        if !has_artemis && self.ping_helper(serial, token, 800).is_some() {
            has_artemis = true;
        }

        let inp_count = kv
            .get("__INP_PID__")
            .and_then(|s| s.parse::<i64>().ok())
            .unwrap_or(0);
        let mut has_input_daemon = inp_count > 0;
        if !has_input_daemon && self.input_daemon_exec(serial, token, "ping", 800).is_ok() {
            has_input_daemon = true;
        }

        let ime_package = kv
            .get("__IME__")
            .map(String::as_str)
            .filter(|s| !s.is_empty() && *s != "null" && *s != "None")
            .and_then(|s| s.split('/').next())
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty());

        let screen_size = parse_wm_size(kv.get("__WMSIZE__").map(String::as_str).unwrap_or(""));
        let display_ids =
            parse_display_ids(kv.get("__DISPLAYS__").map(String::as_str).unwrap_or(""));
        let probed_at = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs() as i64)
            .unwrap_or(0);

        let profile = DeviceProfile {
            serial: serial.to_string(),
            fingerprint,
            sdk_level,
            is_root,
            has_uinput,
            is_redroid,
            has_artemis,
            has_input_daemon,
            display_ids,
            ime_package,
            screen_size,
            set_text_quirks: compute_set_text_quirks(sdk_level),
            probed_at,
        };
        let _ = save_profile_to_dir(dir, &profile);
        self.profiles.insert(serial.to_string(), profile.clone());
        Ok(profile)
    }

    pub fn ping_helper(&mut self, serial: &str, token: &str, timeout_ms: u64) -> Option<Json> {
        let port = self.resolve_forward(serial, HELPER_PORT).ok()?;
        match http_request(port, "GET", "/ping", token, None, timeout_ms) {
            Ok((200, body)) => match parse_json(&body) {
                Ok(v) if v.get_bool("success") == Some(true) => Some(v),
                _ => None,
            },
            _ => {
                self.invalidate_forward(serial, HELPER_PORT);
                None
            }
        }
    }

    pub fn helper_action(
        &mut self,
        serial: &str,
        token: &str,
        body_json: &str,
        timeout_ms: u64,
    ) -> Result<Json, String> {
        let port = self.resolve_forward(serial, HELPER_PORT)?;
        let (status, resp) =
            match http_request(port, "POST", "/action", token, Some(body_json), timeout_ms) {
                Ok(pair) => pair,
                Err(e) => {
                    self.invalidate_forward(serial, HELPER_PORT);
                    return Err(e);
                }
            };
        if status >= 400 {
            return Err(format!("HTTP {status}: {resp}"));
        }
        parse_json(&resp)
    }

    pub fn input_daemon_exec(
        &mut self,
        serial: &str,
        token: &str,
        cmd_line: &str,
        timeout_ms: u64,
    ) -> Result<String, String> {
        let port = self.resolve_forward(serial, INPUT_DAEMON_PORT)?;
        if !self.input_socks.contains_key(serial) {
            let addr: SocketAddr = format!("127.0.0.1:{port}")
                .parse()
                .map_err(|e| format!("{e}"))?;
            let sock = match TcpStream::connect_timeout(&addr, Duration::from_millis(1500)) {
                Ok(s) => s,
                Err(e) => {
                    self.invalidate_forward(serial, INPUT_DAEMON_PORT);
                    return Err(format!("input connect: {e}"));
                }
            };
            let _ = sock.set_nodelay(true);
            self.input_socks
                .insert(serial.to_string(), BufReader::new(sock));
        }

        let Some(reader) = self.input_socks.get_mut(serial) else {
            return Err("missing socket".into());
        };
        let dur = Duration::from_millis(timeout_ms.max(500));
        let _ = reader.get_ref().set_read_timeout(Some(dur));
        let _ = reader.get_ref().set_write_timeout(Some(dur));
        let payload = format!("{token}\t{cmd_line}\n");
        if let Err(e) = reader.get_mut().write_all(payload.as_bytes()) {
            self.invalidate_forward(serial, INPUT_DAEMON_PORT);
            return Err(format!("input write: {e}"));
        }
        let mut resp = String::new();
        match reader.read_line(&mut resp) {
            Ok(0) => {
                self.invalidate_forward(serial, INPUT_DAEMON_PORT);
                Err("input daemon EOF".into())
            }
            Ok(_) => {
                let trimmed = resp.trim().to_string();
                if trimmed.starts_with("OK") {
                    Ok(trimmed)
                } else {
                    Err(trimmed)
                }
            }
            Err(e) => {
                self.invalidate_forward(serial, INPUT_DAEMON_PORT);
                Err(format!("input read: {e}"))
            }
        }
    }

    pub fn dump_ui(
        &mut self,
        serial: &str,
        token: &str,
        max_elements: usize,
        include_ime: bool,
        allow_sparse_fallback: bool,
        include_systemui: bool,
    ) -> Result<Json, String> {
        let mut fg: Option<Json> = None;
        let mut xml_str = String::new();
        let mut backend = "helper";

        if let Some(ping) = self.ping_helper(serial, token, 1500) {
            let pkg = ping.get_str("package").unwrap_or("").to_string();
            let act_raw = ping.get_str("activity").unwrap_or("").to_string();
            if !pkg.is_empty() && !pkg.eq_ignore_ascii_case("null") {
                let act_opt = if act_raw.is_empty() || act_raw.eq_ignore_ascii_case("null") {
                    None
                } else {
                    Some(act_raw)
                };
                let is_overlay = pkg.to_ascii_lowercase().contains("inputmethod")
                    || pkg == "com.android.systemui"
                    || matches!(
                        act_opt.as_deref(),
                        Some("android.view.View" | "android.inputmethodservice.SoftInputWindow")
                    );
                if !is_overlay {
                    let comp = act_opt
                        .as_ref()
                        .map(|a| Json::Str(format!("{pkg}/{a}")))
                        .unwrap_or(Json::Null);
                    fg = Some(obj(vec![
                        ("package", Json::Str(pkg)),
                        ("activity", act_opt.map(Json::Str).unwrap_or(Json::Null)),
                        ("component", comp),
                    ]));
                }
            }
            if let Ok(port) = self.resolve_forward(serial, HELPER_PORT) {
                match http_request(port, "GET", "/hierarchy.xml", token, None, 2000) {
                    Ok((200, body)) => {
                        xml_str = body;
                    }
                    Ok(_) => {}
                    Err(_) => {
                        self.invalidate_forward(serial, HELPER_PORT);
                    }
                }
            }
        }

        if fg.is_none() {
            fg = Some(resolve_fg_via_adb(serial));
        }

        if xml_str.is_empty() || (!xml_str.contains("<hierarchy") && !xml_str.contains("<displays"))
        {
            if !allow_sparse_fallback {
                let disp = self
                    .profiles
                    .get(serial)
                    .map(|p| p.screen_size)
                    .filter(|s| s[0] > 0 && s[1] > 0)
                    .unwrap_or([1080, 2400]);
                return Ok(obj(vec![
                    ("backend", Json::Str("helper".into())),
                    ("foreground", fg.unwrap_or(Json::Null)),
                    (
                        "display_size",
                        Json::Arr(vec![Json::Int(disp[0] as i64), Json::Int(disp[1] as i64)]),
                    ),
                    ("element_count", Json::Int(0)),
                    ("elements", Json::Arr(vec![])),
                    ("formatted_text", Json::Str(String::new())),
                ]));
            }
            if let Some(fast_xml) = self.fast_dump_xml(serial, token) {
                backend = "fast_dump";
                xml_str = fast_xml;
            } else {
                backend = "uiautomator";
                xml_str = bounded_uiautomator_dump(serial);
            }
        }

        let mut parsed = match parse_hierarchy_xml(&xml_str, max_elements, include_ime) {
            Ok(p) => p,
            Err(e) => {
                return Ok(obj(vec![
                    ("backend", Json::Str(backend.into())),
                    ("foreground", fg.unwrap_or(Json::Null)),
                    ("element_count", Json::Int(0)),
                    ("elements", Json::Arr(vec![])),
                    ("parse_error", Json::Str(e)),
                ]));
            }
        };

        // Bounded multi-window recovery when persistent helper dump shows systemui + <=2 app stubs
        // OR when a WebView is present on screen and helper may lack descendant child text.
        let has_webview = parsed.elements.iter().any(|e| e.class_short == "WebView");
        let need_rich_dump = (parsed.has_systemui && parsed.non_sysui_count <= 2) || has_webview;
        let now = Instant::now();
        let cooled = self
            .last_sparse_fallback
            .get(serial)
            .map(|t| {
                now.duration_since(*t)
                    >= Duration::from_millis(if has_webview { 100 } else { 1500 })
            })
            .unwrap_or(true);
        if (allow_sparse_fallback || has_webview) && backend == "helper" && need_rich_dump {
            if let Some(fast_xml) = self.fast_dump_xml(serial, token) {
                if let Ok(fast_parsed) = parse_hierarchy_xml(&fast_xml, max_elements, include_ime) {
                    if fast_parsed.non_sysui_count > parsed.non_sysui_count
                        || (has_webview && fast_parsed.elements.len() >= parsed.elements.len())
                    {
                        backend = "fast_dump";
                        parsed = fast_parsed;
                    }
                }
            } else if allow_sparse_fallback && cooled && parsed.non_sysui_count <= 2 {
                self.last_sparse_fallback.insert(serial.to_string(), now);
                let uia_xml = bounded_uiautomator_dump(serial);
                if let Ok(uia_parsed) = parse_hierarchy_xml(&uia_xml, max_elements, include_ime) {
                    if uia_parsed.non_sysui_count > parsed.non_sysui_count {
                        backend = "uiautomator";
                        parsed = uia_parsed;
                    }
                }
            }
        }

        if !include_systemui {
            let fg_pkg = fg.as_ref().and_then(|f| f.get_str("package")).unwrap_or("");
            if fg_pkg != "com.android.systemui" && parsed.elements.iter().any(|e| !e.systemui) {
                parsed.elements.retain(|e| !e.systemui);
                for (i, el) in parsed.elements.iter_mut().enumerate() {
                    el.id = i + 1;
                }
                parsed.formatted_text = parsed
                    .elements
                    .iter()
                    .map(|e| e.format_line())
                    .collect::<Vec<_>>()
                    .join("\n");
            }
        }

        let mut sig = String::new();
        for el in &parsed.elements {
            sig.push_str(&el.label);
            sig.push('\n');
            if let Some(ref ft) = el.full_text {
                sig.push_str(ft);
                sig.push('\n');
            }
            if let Some(ref d) = el.desc {
                sig.push_str(d);
                sig.push('\n');
            }
            if let Some(ref r) = el.resource_id {
                sig.push_str(r);
                sig.push('\n');
            }
        }
        self.last_ui_sig
            .insert(serial.to_string(), sig.to_ascii_lowercase());

        Ok(parsed_to_json(backend, fg.unwrap_or(Json::Null), &parsed))
    }

    pub fn fast_dump_xml(&mut self, serial: &str, token: &str) -> Option<String> {
        let port = self.resolve_forward(serial, FAST_DUMP_PORT).ok()?;
        let addr: SocketAddr = format!("127.0.0.1:{port}").parse().ok()?;
        let stream = TcpStream::connect_timeout(&addr, Duration::from_millis(800)).ok()?;
        let _ = stream.set_read_timeout(Some(Duration::from_millis(2500)));
        let _ = stream.set_write_timeout(Some(Duration::from_millis(1000)));
        let _ = stream.set_nodelay(true);
        let mut reader = BufReader::new(stream);
        let payload = format!("{token}\tdump\n");
        if reader.get_mut().write_all(payload.as_bytes()).is_err() {
            self.invalidate_forward(serial, FAST_DUMP_PORT);
            return None;
        }
        let mut hdr = String::new();
        if reader.read_line(&mut hdr).ok()? == 0 {
            self.invalidate_forward(serial, FAST_DUMP_PORT);
            return None;
        }
        let trimmed = hdr.trim();
        let len_str = trimmed.strip_prefix("OK ")?;
        let byte_len: usize = len_str.trim().parse().ok()?;
        if byte_len == 0 || byte_len > 8 * 1024 * 1024 {
            return None;
        }
        let mut buf = vec![0u8; byte_len];
        reader.read_exact(&mut buf).ok()?;
        let xml = String::from_utf8_lossy(&buf).into_owned();
        if xml.contains("<hierarchy") || xml.contains("<displays") {
            Some(xml)
        } else {
            None
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn wait_condition(
        &mut self,
        serial: &str,
        token: &str,
        mode: &str,
        patterns: &[String],
        timeout_sec: f64,
        include_ime: bool,
        prev_sig_opt: Option<&str>,
    ) -> Result<Json, String> {
        if mode == "settle" {
            return self.wait_settle(serial, token, 200, timeout_sec, include_ime);
        }
        let started = Instant::now();
        let deadline = started + Duration::from_secs_f64(timeout_sec.max(0.2));
        let needles: Vec<String> = patterns
            .iter()
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| !s.is_empty())
            .collect();
        let mut prev_sig: Option<String> = None;
        let mut initial_sig: Option<String> = if mode == "change" {
            prev_sig_opt
                .map(|s| s.to_ascii_lowercase())
                .or_else(|| self.last_ui_sig.get(serial).cloned())
        } else {
            None
        };
        let mut poll_ms = 50u64;

        loop {
            let elapsed = started.elapsed().as_secs_f64();
            let ui_json = self.dump_ui(serial, token, 100, include_ime, elapsed >= 1.5, false)?;
            let elements = ui_json
                .get("elements")
                .and_then(Json::as_arr)
                .unwrap_or(&[]);
            let mut blob = String::new();
            for el in elements {
                if let Some(l) = el.get_str("label") {
                    blob.push_str(l);
                    blob.push('\n');
                }
                if let Some(ft) = el.get_str("full_text") {
                    blob.push_str(ft);
                    blob.push('\n');
                }
                if let Some(d) = el.get_str("desc") {
                    blob.push_str(d);
                    blob.push('\n');
                }
                if let Some(r) = el.get_str("resource_id") {
                    blob.push_str(r);
                    blob.push('\n');
                }
            }
            let blob_low = blob.to_ascii_lowercase();

            match mode {
                "change" => {
                    let sig = blob_low.clone();
                    if let Some(ref init) = initial_sig {
                        if &sig != init {
                            return Ok(obj(vec![
                                ("success", Json::Bool(true)),
                                (
                                    "elapsed_sec",
                                    Json::Float(
                                        (started.elapsed().as_secs_f64() * 100.0).round() / 100.0,
                                    ),
                                ),
                                ("ui", ui_json),
                            ]));
                        }
                    } else if !elements.is_empty() {
                        initial_sig = Some(sig);
                    }
                }
                "gone" => {
                    let any_present = needles.iter().any(|n| blob_low.contains(n));
                    if !any_present && !elements.is_empty() {
                        return Ok(obj(vec![
                            ("success", Json::Bool(true)),
                            (
                                "elapsed_sec",
                                Json::Float(
                                    (started.elapsed().as_secs_f64() * 100.0).round() / 100.0,
                                ),
                            ),
                            ("ui", ui_json),
                        ]));
                    }
                }
                "stable" => {
                    if !elements.is_empty() {
                        let sig = blob.clone();
                        if prev_sig.as_deref() == Some(sig.as_str()) {
                            return Ok(obj(vec![
                                ("success", Json::Bool(true)),
                                (
                                    "elapsed_sec",
                                    Json::Float(
                                        (started.elapsed().as_secs_f64() * 100.0).round() / 100.0,
                                    ),
                                ),
                                ("ui", ui_json),
                            ]));
                        }
                        prev_sig = Some(sig);
                    }
                }
                "all" => {
                    if needles.iter().all(|n| blob_low.contains(n)) {
                        return Ok(obj(vec![
                            ("success", Json::Bool(true)),
                            (
                                "elapsed_sec",
                                Json::Float(
                                    (started.elapsed().as_secs_f64() * 100.0).round() / 100.0,
                                ),
                            ),
                            ("ui", ui_json),
                        ]));
                    }
                }
                _ => {
                    // "any" (also default for single pattern)
                    for (idx, n) in needles.iter().enumerate() {
                        if blob_low.contains(n) {
                            return Ok(obj(vec![
                                ("success", Json::Bool(true)),
                                ("matched", Json::Str(patterns[idx].clone())),
                                (
                                    "elapsed_sec",
                                    Json::Float(
                                        (started.elapsed().as_secs_f64() * 100.0).round() / 100.0,
                                    ),
                                ),
                                ("ui", ui_json),
                            ]));
                        }
                    }
                }
            }

            if Instant::now() >= deadline {
                return Ok(obj(vec![
                    ("success", Json::Bool(false)),
                    (
                        "elapsed_sec",
                        Json::Float((started.elapsed().as_secs_f64() * 100.0).round() / 100.0),
                    ),
                    ("ui", ui_json),
                ]));
            }
            std::thread::sleep(Duration::from_millis(poll_ms));
            poll_ms = (poll_ms + 25).min(150);
        }
    }

    pub fn wait_settle(
        &mut self,
        serial: &str,
        token: &str,
        idle_ms: u64,
        timeout_sec: f64,
        include_ime: bool,
    ) -> Result<Json, String> {
        let idle_clamped = idle_ms.clamp(1, 10_000);
        let timeout_clamped = timeout_sec.max(0.05);
        let timeout_ms = (timeout_clamped * 1000.0).round() as u64;
        let started = Instant::now();
        let deadline = started + Duration::from_secs_f64(timeout_clamped);

        // Tier 1: Artemis /events (cached capability check to avoid repeated 404 roundtrips)
        if self.artemis_events_supported.get(serial) != Some(&false) {
            if let Some(res) =
                self.try_wait_settle_artemis(serial, token, idle_clamped, deadline, started)
            {
                return Ok(res);
            }
        }

        // Tier 2: FastDump OnAccessibilityEventListener wait_settle
        if let Some(res) =
            self.try_wait_settle_fast_dump(serial, token, idle_clamped, timeout_ms, started)
        {
            return Ok(res);
        }

        // Tier 3: Adaptive stable_poll fallback
        let mut prev_sig: Option<String> = None;
        let mut stable_since: Option<Instant> = None;
        let mut event_count: i64 = 0;
        let mut poll_ms = 40u64;

        loop {
            let ui_json = self.dump_ui(serial, token, 100, include_ime, false, false)?;
            let sig = ui_json
                .get_str("formatted_text")
                .map(|s| s.to_string())
                .unwrap_or_default();

            let now = Instant::now();
            if prev_sig.as_deref() == Some(sig.as_str()) {
                if let Some(since) = stable_since {
                    if now.duration_since(since) >= Duration::from_millis(idle_clamped) {
                        return Ok(wait_settle_json(
                            true,
                            started.elapsed().as_secs_f64(),
                            idle_clamped,
                            event_count,
                            "stable_poll",
                        ));
                    }
                }
            } else {
                if prev_sig.is_some() {
                    event_count += 1;
                }
                prev_sig = Some(sig);
                stable_since = Some(now);
            }

            if now >= deadline {
                return Ok(wait_settle_json(
                    false,
                    started.elapsed().as_secs_f64(),
                    idle_clamped,
                    event_count,
                    "stable_poll",
                ));
            }
            let rem_deadline = deadline.saturating_duration_since(now);
            let rem_idle = stable_since
                .map(|s| Duration::from_millis(idle_clamped).saturating_sub(now.duration_since(s)))
                .unwrap_or(Duration::from_millis(idle_clamped));
            let sleep_dur = Duration::from_millis(poll_ms)
                .min(rem_deadline)
                .min(rem_idle.max(Duration::from_millis(10)));
            std::thread::sleep(sleep_dur);
            poll_ms = match poll_ms {
                0..=40 => 80,
                _ => 120,
            };
        }
    }

    fn try_wait_settle_artemis(
        &mut self,
        serial: &str,
        token: &str,
        idle_ms: u64,
        deadline: Instant,
        started: Instant,
    ) -> Option<Json> {
        let port = self.resolve_forward(serial, HELPER_PORT).ok()?;
        let mut initial_count: Option<i64> = None;
        let mut last_change = Instant::now();
        let mut last_seen_pair: Option<(Option<i64>, Option<i64>)> = None;

        loop {
            let resp = http_request(port, "GET", "/events", token, None, 800);
            let (status, body) = match resp {
                Ok(pair) => pair,
                Err(_) => {
                    self.invalidate_forward(serial, HELPER_PORT);
                    return None;
                }
            };
            if status == 404 || status == 405 || status == 501 {
                self.artemis_events_supported
                    .insert(serial.to_string(), false);
                return None;
            }
            if status != 200 {
                return None;
            }
            let Ok(v) = parse_json(&body) else {
                self.artemis_events_supported
                    .insert(serial.to_string(), false);
                return None;
            };
            let ev_ms = v.get_i64("last_event_ms");
            let ev_cnt = v.get_i64("event_count");
            if ev_ms.is_none() && ev_cnt.is_none() {
                self.artemis_events_supported
                    .insert(serial.to_string(), false);
                return None;
            }
            self.artemis_events_supported
                .insert(serial.to_string(), true);

            if let Some(cnt) = ev_cnt {
                if initial_count.is_none() {
                    initial_count = Some(cnt);
                }
            }

            if let Some(quiet_ms) = v.get_i64("quiet_ms") {
                if quiet_ms >= idle_ms as i64 {
                    let delta = ev_cnt
                        .zip(initial_count)
                        .map(|(cur, init)| (cur - init).max(0))
                        .unwrap_or(0);
                    return Some(wait_settle_json(
                        true,
                        started.elapsed().as_secs_f64(),
                        idle_ms,
                        delta,
                        "artemis_events",
                    ));
                }
            } else {
                let cur_pair = (ev_ms, ev_cnt);
                let changed = last_seen_pair != Some(cur_pair);
                if changed {
                    last_seen_pair = Some(cur_pair);
                    last_change = Instant::now();
                }
                if last_change.elapsed() >= Duration::from_millis(idle_ms) {
                    let delta = ev_cnt
                        .zip(initial_count)
                        .map(|(cur, init)| (cur - init).max(0))
                        .unwrap_or(0);
                    return Some(wait_settle_json(
                        true,
                        started.elapsed().as_secs_f64(),
                        idle_ms,
                        delta,
                        "artemis_events",
                    ));
                }
            }

            let now = Instant::now();
            if now >= deadline {
                let delta = ev_cnt
                    .zip(initial_count)
                    .map(|(cur, init)| (cur - init).max(0))
                    .unwrap_or(0);
                return Some(wait_settle_json(
                    false,
                    started.elapsed().as_secs_f64(),
                    idle_ms,
                    delta,
                    "artemis_events",
                ));
            }
            let sleep_dur = Duration::from_millis(40).min(deadline.saturating_duration_since(now));
            std::thread::sleep(sleep_dur);
        }
    }

    fn try_wait_settle_fast_dump(
        &mut self,
        serial: &str,
        token: &str,
        idle_ms: u64,
        timeout_ms: u64,
        started: Instant,
    ) -> Option<Json> {
        let port = self.resolve_forward(serial, FAST_DUMP_PORT).ok()?;
        let addr: SocketAddr = format!("127.0.0.1:{port}").parse().ok()?;
        let stream = match TcpStream::connect_timeout(&addr, Duration::from_millis(800)) {
            Ok(s) => s,
            Err(_) => {
                self.invalidate_forward(serial, FAST_DUMP_PORT);
                return None;
            }
        };
        let read_to = Duration::from_millis((timeout_ms + 1500).max(2000));
        let _ = stream.set_read_timeout(Some(read_to));
        let _ = stream.set_write_timeout(Some(Duration::from_millis(1000)));
        let _ = stream.set_nodelay(true);

        let mut reader = BufReader::new(stream);
        let payload = format!("{token}\twait_settle\t{idle_ms}\t{timeout_ms}\n");
        if reader.get_mut().write_all(payload.as_bytes()).is_err() {
            self.invalidate_forward(serial, FAST_DUMP_PORT);
            return None;
        }
        let mut line = String::new();
        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => {
                self.invalidate_forward(serial, FAST_DUMP_PORT);
                return None;
            }
            Ok(_) => {}
        }
        let trimmed = line.trim();
        let rest = trimmed.strip_prefix("OK ")?;
        let parts: Vec<&str> = rest.split_whitespace().collect();
        if parts.is_empty() {
            return None;
        }
        let settled = parts[0] == "1";
        let elapsed_sec = parts
            .get(1)
            .and_then(|s| s.parse::<f64>().ok())
            .map(|ms| ms / 1000.0)
            .unwrap_or_else(|| started.elapsed().as_secs_f64());
        let event_count = parts
            .get(2)
            .and_then(|s| s.parse::<i64>().ok())
            .unwrap_or(0);
        Some(wait_settle_json(
            settled,
            elapsed_sec,
            idle_ms,
            event_count,
            "fast_dump_events",
        ))
    }
}

fn wait_settle_json(
    settled: bool,
    elapsed_sec: f64,
    idle_ms: u64,
    event_count: i64,
    backend: &str,
) -> Json {
    obj(vec![
        ("success", Json::Bool(settled)),
        ("settled", Json::Bool(settled)),
        (
            "elapsed_sec",
            Json::Float((elapsed_sec * 1000.0).round() / 1000.0),
        ),
        ("idle_ms", Json::Int(idle_ms as i64)),
        ("event_count", Json::Int(event_count)),
        ("backend", Json::Str(backend.to_string())),
    ])
}

fn parse_wm_size(raw: &str) -> [i32; 2] {
    let mut best = [1080i32, 2400i32];
    for seg in raw.split(';') {
        let nums = seg
            .split(|c: char| !c.is_ascii_digit())
            .filter(|s| !s.is_empty());
        let mut vals: Vec<i32> = Vec::new();
        for s in nums {
            if let Ok(n) = s.parse::<i32>() {
                vals.push(n);
            }
        }
        if vals.len() >= 2 {
            let w = vals[vals.len() - 2];
            let h = vals[vals.len() - 1];
            if w > 0 && h > 0 {
                best = [w, h];
            }
        }
    }
    best
}

fn parse_display_ids(raw: &str) -> Vec<i32> {
    let mut ids: Vec<i32> = Vec::new();
    let needle = "mDisplayId=";
    let mut rest = raw;
    while let Some(pos) = rest.find(needle) {
        let after = &rest[pos + needle.len()..];
        let digits: String = after.chars().take_while(|c| c.is_ascii_digit()).collect();
        if let Ok(id) = digits.parse::<i32>() {
            if !ids.contains(&id) {
                ids.push(id);
            }
        }
        rest = after;
    }
    if ids.is_empty() {
        ids.push(0);
    }
    ids
}

fn parsed_to_json(backend: &str, fg: Json, parsed: &ParsedHierarchy) -> Json {
    let els: Vec<Json> = parsed.elements.iter().map(|e| e.to_json()).collect();
    obj(vec![
        ("backend", Json::Str(backend.into())),
        ("foreground", fg),
        (
            "display_size",
            Json::Arr(vec![
                Json::Int(parsed.display_size[0] as i64),
                Json::Int(parsed.display_size[1] as i64),
            ]),
        ),
        ("element_count", Json::Int(els.len() as i64)),
        ("elements", Json::Arr(els)),
        ("formatted_text", Json::Str(parsed.formatted_text.clone())),
        ("non_sysui_count", Json::Int(parsed.non_sysui_count as i64)),
        ("has_systemui", Json::Bool(parsed.has_systemui)),
        (
            "hidden_behind_modal",
            Json::Int(parsed.hidden_behind_modal as i64),
        ),
    ])
}

fn resolve_fg_via_adb(serial: &str) -> Json {
    let out = adb_shell(
        serial,
        "dumpsys window displays | grep -E 'mCurrentFocus|mFocusedApp'",
        2500,
    )
    .unwrap_or_default();
    for tok in out.split_whitespace() {
        let clean = tok.trim_matches(|c| c == '}' || c == '{' || c == ',');
        if let Some((pkg, act)) = clean.split_once('/') {
            if !pkg.is_empty() && !act.is_empty() && pkg.contains('.') && !pkg.contains(':') {
                return obj(vec![
                    ("package", Json::Str(pkg.to_string())),
                    ("activity", Json::Str(act.to_string())),
                    ("component", Json::Str(format!("{pkg}/{act}"))),
                ]);
            }
        }
    }
    obj(vec![
        ("package", Json::Null),
        ("activity", Json::Null),
        ("component", Json::Null),
    ])
}

fn bounded_uiautomator_dump(serial: &str) -> String {
    adb_shell(
        serial,
        "rm -f /sdcard/agentdroid_ui.xml; timeout 4 uiautomator dump /sdcard/agentdroid_ui.xml >/dev/null 2>&1 || true; cat /sdcard/agentdroid_ui.xml 2>/dev/null || true",
        5500,
    )
    .unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn base64_works() {
        assert_eq!(b64_encode(b""), "");
        assert_eq!(b64_encode(b"f"), "Zg==");
        assert_eq!(b64_encode(b"fo"), "Zm8=");
        assert_eq!(b64_encode(b"foo"), "Zm9v");
        assert_eq!(b64_encode(b"hello world"), "aGVsbG8gd29ybGQ=");
        assert_eq!(b64_encode(b"a\nb"), "YQpi");
    }

    #[test]
    fn decode_chunked_handles_multiple_chunks_and_extensions() {
        let body = b"5;ext=1\r\nhello\r\n6\r\n world\r\n0\r\n\r\n";
        assert_eq!(decode_chunked(body), b"hello world");
    }

    #[test]
    fn load_or_create_token_prefers_explicit() {
        assert_eq!(
            load_or_create_token(Some("  abcdef012345  ")),
            "abcdef012345"
        );
    }

    #[test]
    fn per_serial_forwards_and_input_socks_isolated() {
        use std::net::TcpListener;
        use std::thread;

        let l1 = TcpListener::bind("127.0.0.1:0").unwrap();
        let p1 = l1.local_addr().unwrap().port();
        let l2 = TcpListener::bind("127.0.0.1:0").unwrap();
        let p2 = l2.local_addr().unwrap().port();

        let t1 = thread::spawn(move || {
            if let Ok((s, _)) = l1.accept() {
                let mut reader = BufReader::new(s);
                let mut line = String::new();
                let _ = reader.read_line(&mut line);
                let _ = reader.get_mut().write_all(b"OK dev1\n");
            }
        });
        let t2 = thread::spawn(move || {
            if let Ok((s, _)) = l2.accept() {
                let mut reader = BufReader::new(s);
                let mut line = String::new();
                let _ = reader.read_line(&mut line);
                let _ = reader.get_mut().write_all(b"OK dev2\n");
            }
        });

        let mut state = SessionState::default();
        state
            .forwards
            .insert(("dev-1".to_string(), INPUT_DAEMON_PORT), p1);
        state
            .forwards
            .insert(("dev-2".to_string(), INPUT_DAEMON_PORT), p2);

        assert_eq!(
            state
                .input_daemon_exec("dev-1", "tok1", "ping", 1000)
                .unwrap(),
            "OK dev1"
        );
        assert_eq!(
            state
                .input_daemon_exec("dev-2", "tok2", "ping", 1000)
                .unwrap(),
            "OK dev2"
        );

        state.invalidate_forward("dev-1", INPUT_DAEMON_PORT);
        assert!(!state
            .forwards
            .contains_key(&("dev-1".to_string(), INPUT_DAEMON_PORT)));
        assert!(!state.input_socks.contains_key("dev-1"));
        assert_eq!(
            state
                .forwards
                .get(&("dev-2".to_string(), INPUT_DAEMON_PORT)),
            Some(&p2)
        );
        assert!(state.input_socks.contains_key("dev-2"));

        let _ = t1.join();
        let _ = t2.join();
    }

    #[test]
    fn wait_settle_fast_dump_events_settled_and_timeout() {
        use std::net::TcpListener;
        use std::thread;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let t = thread::spawn(move || {
            for idx in 0..2 {
                if let Ok((s, _)) = listener.accept() {
                    let mut reader = BufReader::new(s);
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    assert!(line.starts_with("tok\twait_settle\t150\t"));
                    if idx == 0 {
                        reader.get_mut().write_all(b"OK 1 152 3\n").unwrap();
                    } else {
                        reader.get_mut().write_all(b"OK 0 500 9\n").unwrap();
                    }
                }
            }
        });

        let mut state = SessionState::default();
        state
            .artemis_events_supported
            .insert("dev-fd".to_string(), false);
        state
            .forwards
            .insert(("dev-fd".to_string(), FAST_DUMP_PORT), port);

        let r1 = state.wait_settle("dev-fd", "tok", 150, 2.0, false).unwrap();
        assert_eq!(r1.get_bool("settled"), Some(true));
        assert_eq!(r1.get_bool("success"), Some(true));
        assert_eq!(r1.get_i64("event_count"), Some(3));
        assert_eq!(r1.get_str("backend"), Some("fast_dump_events"));

        let r2 = state.wait_settle("dev-fd", "tok", 150, 0.5, false).unwrap();
        assert_eq!(r2.get_bool("settled"), Some(false));
        assert_eq!(r2.get_bool("success"), Some(false));
        assert_eq!(r2.get_i64("event_count"), Some(9));
        assert_eq!(r2.get_str("backend"), Some("fast_dump_events"));

        let _ = t.join();
    }

    #[test]
    fn wait_settle_artemis_events_tier_and_404_caching() {
        use std::net::TcpListener;
        use std::thread;

        // 1. Artemis /events returns 200 with quiet_ms >= idle_ms
        let l_ok = TcpListener::bind("127.0.0.1:0").unwrap();
        let p_ok = l_ok.local_addr().unwrap().port();
        let t_ok = thread::spawn(move || {
            if let Ok((mut s, _)) = l_ok.accept() {
                let mut buf = [0u8; 512];
                let _ = s.read(&mut buf);
                let body = r#"{"last_event_ms":1000,"event_count":4,"quiet_ms":210}"#;
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                s.write_all(resp.as_bytes()).unwrap();
            }
        });

        let mut state = SessionState::default();
        state
            .forwards
            .insert(("dev-art".to_string(), HELPER_PORT), p_ok);
        let res = state
            .wait_settle("dev-art", "tok", 200, 1.0, false)
            .unwrap();
        assert_eq!(res.get_bool("settled"), Some(true));
        assert_eq!(res.get_str("backend"), Some("artemis_events"));
        assert_eq!(state.artemis_events_supported.get("dev-art"), Some(&true));
        let _ = t_ok.join();

        // 2. Artemis /events returns 404 -> cached false, falls through to FastDump
        let l_404 = TcpListener::bind("127.0.0.1:0").unwrap();
        let p_404 = l_404.local_addr().unwrap().port();
        let t_404 = thread::spawn(move || {
            if let Ok((mut s, _)) = l_404.accept() {
                let mut buf = [0u8; 512];
                let _ = s.read(&mut buf);
                s.write_all(
                    b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                )
                .unwrap();
            }
        });
        let l_fd = TcpListener::bind("127.0.0.1:0").unwrap();
        let p_fd = l_fd.local_addr().unwrap().port();
        let t_fd = thread::spawn(move || {
            if let Ok((s, _)) = l_fd.accept() {
                let mut reader = BufReader::new(s);
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                reader.get_mut().write_all(b"OK 1 160 1\n").unwrap();
            }
        });

        state
            .forwards
            .insert(("dev-404".to_string(), HELPER_PORT), p_404);
        state
            .forwards
            .insert(("dev-404".to_string(), FAST_DUMP_PORT), p_fd);
        let res2 = state
            .wait_settle("dev-404", "tok", 150, 1.0, false)
            .unwrap();
        assert_eq!(res2.get_bool("settled"), Some(true));
        assert_eq!(res2.get_str("backend"), Some("fast_dump_events"));
        assert_eq!(state.artemis_events_supported.get("dev-404"), Some(&false));
        let _ = t_404.join();
        let _ = t_fd.join();

        // 3. Artemis /events without quiet_ms tracks (last_event_ms, event_count) tuple changes
        let l_cnt = TcpListener::bind("127.0.0.1:0").unwrap();
        let p_cnt = l_cnt.local_addr().unwrap().port();
        let stop_cnt = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let stop_cnt_clone = stop_cnt.clone();
        let t_cnt = thread::spawn(move || {
            let _ = l_cnt.set_nonblocking(true);
            let mut req_idx = 0usize;
            while !stop_cnt_clone.load(std::sync::atomic::Ordering::Relaxed) {
                match l_cnt.accept() {
                    Ok((mut s, _)) => {
                        let _ = s.set_nonblocking(false);
                        let mut buf = [0u8; 512];
                        let _ = s.read(&mut buf);
                        let cnt = if req_idx == 0 { 1 } else { 2 };
                        req_idx += 1;
                        let body = format!(r#"{{"event_count":{cnt}}}"#);
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        let _ = s.write_all(resp.as_bytes());
                    }
                    Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(5));
                    }
                    Err(_) => break,
                }
            }
        });
        state
            .forwards
            .insert(("dev-cnt".to_string(), HELPER_PORT), p_cnt);
        let res3 = state.wait_settle("dev-cnt", "tok", 80, 1.0, false).unwrap();
        stop_cnt.store(true, std::sync::atomic::Ordering::Relaxed);
        let _ = t_cnt.join();
        assert_eq!(res3.get_bool("settled"), Some(true));
        assert_eq!(res3.get_str("backend"), Some("artemis_events"));
        assert_eq!(res3.get_i64("event_count"), Some(1));
    }

    #[test]
    fn wait_settle_falls_back_to_stable_poll() {
        use std::net::TcpListener;
        use std::thread;

        let l_http = TcpListener::bind("127.0.0.1:0").unwrap();
        let p_http = l_http.local_addr().unwrap().port();
        let stop_flag = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let stop_clone = stop_flag.clone();

        let t_http = thread::spawn(move || {
            let _ = l_http.set_nonblocking(true);
            while !stop_clone.load(std::sync::atomic::Ordering::Relaxed) {
                match l_http.accept() {
                    Ok((mut s, _)) => {
                        let _ = s.set_nonblocking(false);
                        let mut buf = [0u8; 1024];
                        let n = s.read(&mut buf).unwrap_or(0);
                        let req = String::from_utf8_lossy(&buf[..n]);
                        let (status, body) = if req.starts_with("GET /ping") {
                            (
                                "200 OK",
                                r#"{"success":true,"authenticated":true,"package":"org.demo","activity":".Main"}"#,
                            )
                        } else if req.starts_with("GET /hierarchy.xml") {
                            (
                                "200 OK",
                                r#"<hierarchy><node package="org.demo" class="android.widget.Button" text="OK" clickable="true" bounds="[10,20][110,120]" /></hierarchy>"#,
                            )
                        } else {
                            ("404 Not Found", "")
                        };
                        let resp = format!(
                            "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                            body.len()
                        );
                        let _ = s.write_all(resp.as_bytes());
                    }
                    Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(5));
                    }
                    Err(_) => break,
                }
            }
        });

        let mut state = SessionState::default();
        state
            .artemis_events_supported
            .insert("dev-poll".to_string(), false);
        state
            .forwards
            .insert(("dev-poll".to_string(), HELPER_PORT), p_http);

        let res = state
            .wait_settle("dev-poll", "tok", 80, 1.0, false)
            .unwrap();
        stop_flag.store(true, std::sync::atomic::Ordering::Relaxed);
        let _ = t_http.join();

        assert_eq!(res.get_bool("settled"), Some(true));
        assert_eq!(res.get_bool("success"), Some(true));
        assert_eq!(res.get_str("backend"), Some("stable_poll"));
    }

    #[test]
    fn device_profile_json_roundtrip_and_dir_cache() {
        let mut quirks = BTreeMap::new();
        quirks.insert("set_text_unsupported".to_string(), false);
        quirks.insert("needs_focus_before_set_text".to_string(), false);
        let prof = DeviceProfile {
            serial: "127.0.0.1:5555".to_string(),
            fingerprint: "redroid/redroid11/11/abc".to_string(),
            sdk_level: 30,
            is_root: true,
            has_uinput: true,
            is_redroid: true,
            has_artemis: true,
            has_input_daemon: true,
            display_ids: vec![0, 2],
            ime_package: Some("com.android.inputmethod.latin".to_string()),
            screen_size: [1080, 2400],
            set_text_quirks: quirks,
            probed_at: 1700000000,
        };

        let parsed = DeviceProfile::from_json(&prof.to_json()).unwrap();
        assert_eq!(parsed, prof);

        let dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("target")
            .join(format!("test_profiles_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        save_profile_to_dir(&dir, &prof).unwrap();
        let loaded = load_profile_from_dir(&dir, "127.0.0.1:5555").unwrap();
        assert_eq!(loaded, prof);
        assert!(load_profile_from_dir(&dir, "other:5555").is_none());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn probe_profile_does_not_treat_empty_or_failed_live_fp_as_cache_hit() {
        // 1. Unit checks for should_use_cached_profile
        assert!(!should_use_cached_profile(None, "google/panther/14"));
        assert!(!should_use_cached_profile(None, ""));
        assert!(!should_use_cached_profile(Some(""), "google/panther/14"));
        assert!(!should_use_cached_profile(
            Some("  \n"),
            "google/panther/14"
        ));
        assert!(!should_use_cached_profile(
            Some("google/other/14"),
            "google/panther/14"
        ));
        assert!(should_use_cached_profile(
            Some(" google/panther/14 \n"),
            "google/panther/14"
        ));
        assert!(should_use_cached_profile(Some(""), ""));

        // 2. Integration checks via SessionState::probe_profile_with_shell (no global env mutation)
        let dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("target")
            .join(format!("test_probe_fp_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        let cached_prof = DeviceProfile {
            serial: "dev-fp-test".to_string(),
            fingerprint: "google/panther/14:cached".to_string(),
            sdk_level: 34,
            is_root: false,
            has_uinput: false,
            is_redroid: false,
            has_artemis: true,
            has_input_daemon: true,
            display_ids: vec![0],
            ime_package: None,
            screen_size: [1080, 2400],
            set_text_quirks: compute_set_text_quirks(34),
            probed_at: 1700000000,
        };
        save_profile_to_dir(&dir, &cached_prof).unwrap();

        let mut seen_cmds: Vec<String> = Vec::new();
        let mut state = SessionState::default();

        // Case A: Failed adb_shell (Err) for live_fp + failed re-probe -> must NOT return cached profile
        let err_res = state.probe_profile_with_shell(
            "dev-fp-test",
            "tok",
            false,
            &dir,
            &mut |_s, cmd, _ms| {
                seen_cmds.push(cmd.to_string());
                Err("adb disconnected".to_string())
            },
        );
        assert!(err_res.is_err());
        assert_eq!(seen_cmds.len(), 2);

        // Case B: Empty live_fp ("") must NOT hit non-empty cached fingerprint, triggering full probe
        seen_cmds.clear();
        let p1 = state
            .probe_profile_with_shell("dev-fp-test", "tok", false, &dir, &mut |_s, cmd, _ms| {
                seen_cmds.push(cmd.to_string());
                if cmd.contains("getprop ro.build.fingerprint") && !cmd.contains("__FP__=") {
                    Ok(String::new())
                } else {
                    Ok("__FP__=google/panther/15:fresh\n__SDK__=35\n__UID__=2000\n__HW__=tensor\n__PROD__=panther\n__CHARS__=nosdcard\n__UINPUT__=0\n__ARTEMIS_PKG__=package:/a.apk\n__ACC_SVCS__=com.artemis.helper/.ArtemisAccessibilityService\n__ACC_ON__=1\n__IME__=null\n__WMSIZE__=Physical size: 1080x2400\n__DISPLAYS__=mDisplayId=0\n__INP_PID__=1\n".to_string())
                }
            })
            .unwrap();
        assert_eq!(p1.fingerprint, "google/panther/15:fresh");
        assert_eq!(p1.sdk_level, 35);
        assert_eq!(seen_cmds.len(), 2);

        // Case C: Matching live_fp hits cache without running a second full probe
        seen_cmds.clear();
        let p2 = state
            .probe_profile_with_shell("dev-fp-test", "tok", false, &dir, &mut |_s, cmd, _ms| {
                seen_cmds.push(cmd.to_string());
                Ok("google/panther/15:fresh\n".to_string())
            })
            .unwrap();
        assert_eq!(p2.fingerprint, "google/panther/15:fresh");
        assert_eq!(p2.sdk_level, 35);
        assert_eq!(seen_cmds.len(), 1);
        assert!(seen_cmds[0].contains("getprop ro.build.fingerprint"));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn resolve_forward_fresh_removes_tracked_and_untracked_forwards_preserving_others() {
        let mut state = SessionState::default();
        state
            .forwards
            .insert(("dual-dev".to_string(), HELPER_PORT), 46001);
        state
            .forwards
            .insert(("dual-dev".to_string(), INPUT_DAEMON_PORT), 46002);
        state
            .forwards
            .insert(("other-dev".to_string(), HELPER_PORT), 46003);

        let adb_table = std::cell::RefCell::new(vec![
            ("dual-dev".to_string(), 46000, HELPER_PORT), // untracked stale for same (serial, remote)
            ("dual-dev".to_string(), 46001, HELPER_PORT), // tracked stale for same (serial, remote)
            ("dual-dev".to_string(), 46002, INPUT_DAEMON_PORT), // different remote port on same serial
            ("dual-dev".to_string(), HELPER_PORT, HELPER_PORT), // static loc == rem
            ("dual-dev".to_string(), 46003, HELPER_PORT), // port owned by other-dev in state.forwards
            ("other-dev".to_string(), 46003, HELPER_PORT), // other serial
        ]);
        let events = std::cell::RefCell::new(Vec::<String>::new());

        let new_port = state
            .resolve_forward_fresh_with(
                "dual-dev",
                HELPER_PORT,
                &mut |serial, _ms| {
                    events.borrow_mut().push(format!("list:{serial}"));
                    Ok(adb_table
                        .borrow()
                        .iter()
                        .filter(|(s, _, _)| s == serial)
                        .map(|(_, loc, rem)| (*loc, *rem))
                        .collect())
                },
                &mut |serial, loc, _ms| {
                    events.borrow_mut().push(format!("remove:{serial}:{loc}"));
                    adb_table
                        .borrow_mut()
                        .retain(|(s, l, _)| !(s == serial && *l == loc));
                    Ok(())
                },
                &mut |serial, rem, _ms| {
                    events.borrow_mut().push(format!("create:{serial}:{rem}"));
                    adb_table
                        .borrow_mut()
                        .push((serial.to_string(), 46010, rem));
                    Ok(46010)
                },
            )
            .unwrap();

        assert_eq!(new_port, 46010);
        assert_eq!(
            state.forwards.get(&("dual-dev".to_string(), HELPER_PORT)),
            Some(&46010)
        );
        assert_eq!(
            state
                .forwards
                .get(&("dual-dev".to_string(), INPUT_DAEMON_PORT)),
            Some(&46002)
        );
        assert_eq!(
            state.forwards.get(&("other-dev".to_string(), HELPER_PORT)),
            Some(&46003)
        );
        assert_eq!(
            events.into_inner(),
            vec![
                "remove:dual-dev:46001".to_string(),
                "list:dual-dev".to_string(),
                "remove:dual-dev:46000".to_string(),
                "create:dual-dev:18888".to_string(),
            ]
        );
        let final_table = adb_table.into_inner();
        assert!(!final_table
            .iter()
            .any(|(s, l, _)| s == "dual-dev" && (*l == 46000 || *l == 46001)));
        assert!(final_table
            .iter()
            .any(|(s, l, r)| s == "dual-dev" && *l == 46002 && *r == INPUT_DAEMON_PORT));
        assert!(final_table
            .iter()
            .any(|(s, l, r)| s == "other-dev" && *l == 46003 && *r == HELPER_PORT));
    }

    #[test]
    fn save_profile_to_dir_concurrent_writes_are_race_free() {
        use std::sync::{Arc, Barrier, Mutex};
        use std::thread;

        let dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("target")
            .join(format!("test_profiles_concurrent_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        let seed = DeviceProfile {
            serial: "race:5555".to_string(),
            fingerprint: "fp/seed/1".to_string(),
            sdk_level: 34,
            is_root: false,
            has_uinput: false,
            is_redroid: false,
            has_artemis: true,
            has_input_daemon: true,
            display_ids: vec![0],
            ime_package: None,
            screen_size: [1080, 2400],
            set_text_quirks: compute_set_text_quirks(34),
            probed_at: 1,
        };
        save_profile_to_dir(&dir, &seed).unwrap();

        let n_writers = 6usize;
        let n_readers = 2usize;
        let barrier = Arc::new(Barrier::new(n_writers + n_readers));
        let errors = Arc::new(Mutex::new(Vec::<String>::new()));
        let mut handles = Vec::new();

        for w in 0..n_writers {
            let b = barrier.clone();
            let d = dir.clone();
            let errs = errors.clone();
            handles.push(thread::spawn(move || {
                b.wait();
                for iter in 0..25 {
                    let prof = DeviceProfile {
                        serial: "race:5555".to_string(),
                        fingerprint: format!("fp/writer/{w}/{iter}"),
                        sdk_level: 30 + ((w + iter) as u32 % 5),
                        is_root: false,
                        has_uinput: false,
                        is_redroid: false,
                        has_artemis: true,
                        has_input_daemon: true,
                        display_ids: vec![0],
                        ime_package: None,
                        screen_size: [1080, 2400],
                        set_text_quirks: compute_set_text_quirks(34),
                        probed_at: (w * 100 + iter) as i64,
                    };
                    if let Err(e) = save_profile_to_dir(&d, &prof) {
                        errs.lock().unwrap().push(format!("writer {w}: {e}"));
                    }
                }
            }));
        }

        let target = dir.join("race_5555.json");
        for r in 0..n_readers {
            let b = barrier.clone();
            let t = target.clone();
            let errs = errors.clone();
            handles.push(thread::spawn(move || {
                b.wait();
                for _ in 0..40 {
                    match std::fs::read_to_string(&t) {
                        Ok(raw) => match parse_json(&raw) {
                            Ok(j) => {
                                if DeviceProfile::from_json(&j).is_none() {
                                    errs.lock()
                                        .unwrap()
                                        .push(format!("reader {r}: invalid profile JSON"));
                                }
                            }
                            Err(e) => errs
                                .lock()
                                .unwrap()
                                .push(format!("reader {r}: parse error: {e}")),
                        },
                        Err(e) => errs
                            .lock()
                            .unwrap()
                            .push(format!("reader {r}: read error: {e}")),
                    }
                }
            }));
        }

        for h in handles {
            h.join().unwrap();
        }
        assert!(
            errors.lock().unwrap().is_empty(),
            "unexpected errors: {:?}",
            errors.lock().unwrap()
        );
        let leftovers: Vec<_> = std::fs::read_dir(&dir)
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().ends_with(".tmp"))
            .collect();
        assert!(leftovers.is_empty(), "leftover tmp files: {leftovers:?}");
        let loaded = load_profile_from_dir(&dir, "race:5555").unwrap();
        assert_eq!(loaded.serial, "race:5555");
        let _ = std::fs::remove_dir_all(&dir);
    }
}

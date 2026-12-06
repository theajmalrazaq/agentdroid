//! Direct TCP SmartSocket client for the ADB server (`127.0.0.1:5037`) and adbd CNXN pre-probe.

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::time::Duration;

fn adb_server_addr() -> String {
    let port = std::env::var("ANDROID_ADB_SERVER_PORT")
        .or_else(|_| std::env::var("ADB_SERVER_PORT"))
        .ok()
        .and_then(|s| s.trim().parse::<u16>().ok())
        .unwrap_or(5037);
    format!("127.0.0.1:{port}")
}

fn connect_with_timeout(addr_str: &str, timeout: Duration) -> Result<TcpStream, String> {
    let addrs: Vec<SocketAddr> = addr_str
        .to_socket_addrs()
        .map_err(|e| format!("resolve {addr_str}: {e}"))?
        .collect();
    let mut last_err = String::from("no addresses");
    for addr in addrs {
        match TcpStream::connect_timeout(&addr, timeout) {
            Ok(stream) => {
                let _ = stream.set_read_timeout(Some(timeout));
                let _ = stream.set_write_timeout(Some(timeout));
                let _ = stream.set_nodelay(true);
                return Ok(stream);
            }
            Err(e) => last_err = e.to_string(),
        }
    }
    Err(last_err)
}

fn send_adb_packet(stream: &mut TcpStream, cmd: &str) -> Result<(), String> {
    let pkt = format!("{:04x}{}", cmd.len(), cmd);
    stream
        .write_all(pkt.as_bytes())
        .map_err(|e| format!("adb write: {e}"))
}

fn read_exact_str(stream: &mut TcpStream, len: usize) -> Result<String, String> {
    let mut buf = vec![0u8; len];
    stream
        .read_exact(&mut buf)
        .map_err(|e| format!("adb read: {e}"))?;
    Ok(String::from_utf8_lossy(&buf).into_owned())
}

fn read_status(stream: &mut TcpStream) -> Result<(), String> {
    let status = read_exact_str(stream, 4)?;
    if status == "OKAY" {
        return Ok(());
    }
    if status == "FAIL" {
        let len_hex = read_exact_str(stream, 4)?;
        let len = usize::from_str_radix(&len_hex, 16).unwrap_or(0);
        let msg = if len > 0 {
            read_exact_str(stream, len)?
        } else {
            String::new()
        };
        return Err(format!("ADB FAIL: {msg}"));
    }
    Err(format!("Unexpected ADB status: {status}"))
}

fn read_len_payload(stream: &mut TcpStream) -> Result<String, String> {
    let len_hex = read_exact_str(stream, 4)?;
    let len = usize::from_str_radix(&len_hex, 16)
        .map_err(|e| format!("Invalid ADB length '{len_hex}': {e}"))?;
    if len == 0 {
        return Ok(String::new());
    }
    read_exact_str(stream, len)
}

fn server_query(cmd: &str, timeout: Duration) -> Result<String, String> {
    let mut s = connect_with_timeout(&adb_server_addr(), timeout)?;
    send_adb_packet(&mut s, cmd)?;
    read_status(&mut s)?;
    read_len_payload(&mut s)
}

/// Fast non-blocking TCP pre-probe speaking ADB's 24-byte `CNXN` handshake.
pub fn probe_adbd_tcp(host: &str, port: u16, timeout_ms: u64) -> bool {
    let timeout = Duration::from_millis(timeout_ms.max(50));
    let clean_host = host.trim_matches(|c| c == '[' || c == ']');
    let addr = format!("{clean_host}:{port}");
    let Ok(mut sock) = connect_with_timeout(&addr, timeout) else {
        return false;
    };
    let payload = b"host::\0";
    let checksum: u32 = payload.iter().map(|&b| b as u32).sum();
    let mut pkt = Vec::with_capacity(24 + payload.len());
    for word in [
        0x4E58_4E43u32, // "CNXN"
        0x0100_0001u32,
        256 * 1024u32,
        payload.len() as u32,
        checksum,
        0x4E58_4E43u32 ^ 0xFFFF_FFFFu32,
    ] {
        pkt.extend_from_slice(&word.to_le_bytes());
    }
    pkt.extend_from_slice(payload);
    if sock.write_all(&pkt).is_err() {
        return false;
    }
    let mut resp = [0u8; 24];
    match sock.read(&mut resp) {
        Ok(n) if n >= 4 => &resp[..4] == b"CNXN" || &resp[..4] == b"AUTH",
        _ => false,
    }
}

pub fn adb_devices(timeout_ms: u64) -> Result<String, String> {
    server_query("host:devices", Duration::from_millis(timeout_ms.max(500)))
}

pub fn adb_first_device(timeout_ms: u64) -> Option<String> {
    let out = adb_devices(timeout_ms).ok()?;
    for line in out.lines() {
        let mut parts = line.split_whitespace();
        if let (Some(serial), Some(state)) = (parts.next(), parts.next()) {
            if state == "device" {
                return Some(serial.to_string());
            }
        }
    }
    None
}

pub fn adb_get_state(serial: &str, timeout_ms: u64) -> Result<String, String> {
    server_query(
        &format!("host-serial:{serial}:get-state"),
        Duration::from_millis(timeout_ms.max(500)),
    )
}

pub fn adb_shell(serial: &str, command: &str, timeout_ms: u64) -> Result<String, String> {
    let timeout = Duration::from_millis(timeout_ms.max(500));
    let mut s = connect_with_timeout(&adb_server_addr(), timeout)?;
    send_adb_packet(&mut s, &format!("host:transport:{serial}"))?;
    read_status(&mut s)?;
    send_adb_packet(&mut s, &format!("shell:{command}"))?;
    read_status(&mut s)?;
    let mut buf = Vec::with_capacity(4096);
    s.read_to_end(&mut buf)
        .map_err(|e| format!("adb shell read_to_end: {e}"))?;
    Ok(String::from_utf8_lossy(&buf).trim().to_string())
}

pub fn parse_list_forwards(raw: &str, serial: &str) -> Vec<(u16, u16)> {
    let mut pairs = Vec::new();
    for line in raw.lines() {
        let parts: Vec<&str> = line.split_whitespace().collect();
        if parts.len() == 3 && parts[0] == serial {
            if let (Some(loc), Some(rem)) = (
                parts[1]
                    .strip_prefix("tcp:")
                    .and_then(|s| s.parse::<u16>().ok()),
                parts[2]
                    .strip_prefix("tcp:")
                    .and_then(|s| s.parse::<u16>().ok()),
            ) {
                if loc > 0 && rem > 0 {
                    pairs.push((loc, rem));
                }
            }
        }
    }
    pairs
}

pub fn adb_list_forwards(serial: &str, timeout_ms: u64) -> Result<Vec<(u16, u16)>, String> {
    let raw = server_query(
        &format!("host-serial:{serial}:list-forward"),
        Duration::from_millis(timeout_ms.max(500)),
    )?;
    Ok(parse_list_forwards(&raw, serial))
}

pub fn adb_forward_create_at(
    server_addr: &str,
    serial: &str,
    remote_port: u16,
    timeout_ms: u64,
) -> Result<u16, String> {
    let timeout = Duration::from_millis(timeout_ms.max(500));
    let mut s = connect_with_timeout(server_addr, timeout)?;
    send_adb_packet(
        &mut s,
        &format!("host-serial:{serial}:forward:tcp:0;tcp:{remote_port}"),
    )?;
    read_status(&mut s)?;
    read_status(&mut s)?;
    let port_str = read_len_payload(&mut s)?;
    port_str
        .trim()
        .parse::<u16>()
        .map_err(|e| format!("Invalid forwarded port '{port_str}': {e}"))
}

pub fn adb_forward_create(serial: &str, remote_port: u16, timeout_ms: u64) -> Result<u16, String> {
    adb_forward_create_at(&adb_server_addr(), serial, remote_port, timeout_ms)
}

pub fn adb_forward_remove_at(
    server_addr: &str,
    serial: &str,
    local_port: u16,
    timeout_ms: u64,
) -> Result<(), String> {
    let timeout = Duration::from_millis(timeout_ms.max(200));
    let mut s = connect_with_timeout(server_addr, timeout)?;
    send_adb_packet(
        &mut s,
        &format!("host-serial:{serial}:killforward:tcp:{local_port}"),
    )?;
    read_status(&mut s)?;
    let _ = read_status(&mut s);
    Ok(())
}

pub fn adb_forward_remove(serial: &str, local_port: u16, timeout_ms: u64) -> Result<(), String> {
    adb_forward_remove_at(&adb_server_addr(), serial, local_port, timeout_ms)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::thread;

    #[test]
    fn probe_adbd_tcp_detects_cnxn_auth_and_eof() {
        // Immediate EOF listener -> false
        let eof_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let eof_port = eof_listener.local_addr().unwrap().port();
        let t1 = thread::spawn(move || {
            let _ = eof_listener.accept();
        });
        assert!(!probe_adbd_tcp("127.0.0.1", eof_port, 300));
        let _ = t1.join();

        // CNXN reply -> true
        let cnxn_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let cnxn_port = cnxn_listener.local_addr().unwrap().port();
        let t2 = thread::spawn(move || {
            if let Ok((mut s, _)) = cnxn_listener.accept() {
                let mut buf = [0u8; 64];
                let _ = s.read(&mut buf);
                let mut reply = [0u8; 24];
                reply[..4].copy_from_slice(b"CNXN");
                let _ = s.write_all(&reply);
            }
        });
        assert!(probe_adbd_tcp("127.0.0.1", cnxn_port, 500));
        let _ = t2.join();

        // AUTH reply -> true
        let auth_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let auth_port = auth_listener.local_addr().unwrap().port();
        let t3 = thread::spawn(move || {
            if let Ok((mut s, _)) = auth_listener.accept() {
                let mut buf = [0u8; 64];
                let _ = s.read(&mut buf);
                let mut reply = [0u8; 24];
                reply[..4].copy_from_slice(b"AUTH");
                let _ = s.write_all(&reply);
            }
        });
        assert!(probe_adbd_tcp("127.0.0.1", auth_port, 500));
        let _ = t3.join();
    }

    #[test]
    fn parse_list_forwards_isolates_by_serial() {
        let raw = "\
emulator-5554 tcp:40001 tcp:18888
emulator-5554 tcp:40002 tcp:18889
localhost:5555 tcp:40003 tcp:18888
localhost:5555 localabstract:x tcp:18890
emulator-5554 tcp:0 tcp:18890
";
        assert_eq!(
            parse_list_forwards(raw, "emulator-5554"),
            vec![(40001, 18888), (40002, 18889)]
        );
        assert_eq!(
            parse_list_forwards(raw, "localhost:5555"),
            vec![(40003, 18888)]
        );
        assert!(parse_list_forwards(raw, "other:5555").is_empty());
    }

    #[test]
    fn adb_forward_create_and_remove_tcp0_mock_server() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let t = thread::spawn(move || {
            for idx in 0..2 {
                if let Ok((mut s, _)) = listener.accept() {
                    let mut len_buf = [0u8; 4];
                    s.read_exact(&mut len_buf).unwrap();
                    let len =
                        usize::from_str_radix(std::str::from_utf8(&len_buf).unwrap(), 16).unwrap();
                    let mut cmd = vec![0u8; len];
                    s.read_exact(&mut cmd).unwrap();
                    let cmd_str = String::from_utf8(cmd).unwrap();
                    if idx == 0 {
                        assert_eq!(cmd_str, "host-serial:dev-a:forward:tcp:0;tcp:18888");
                        s.write_all(b"OKAYOKAY000541234").unwrap();
                    } else {
                        assert_eq!(cmd_str, "host-serial:dev-a:killforward:tcp:41234");
                        s.write_all(b"OKAYOKAY").unwrap();
                    }
                }
            }
        });

        let addr = format!("127.0.0.1:{port}");
        let allocated = adb_forward_create_at(&addr, "dev-a", 18888, 1000).unwrap();
        assert_eq!(allocated, 41234);
        adb_forward_remove_at(&addr, "dev-a", 41234, 1000).unwrap();
        let _ = t.join();
    }
}

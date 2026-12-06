#!/usr/bin/env python3
"""Build a self-contained non-blocking Android UI dump DEX (`agentdroid-fast-dump.dex`).

Runs persistently via `app_process` (`CLASSPATH=/system/framework/uiautomator.jar:...`)
using `UiAutomation.connect(FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES=1)` and
`AccessibilityNodeInfoDumper.dumpWindowsToFile(...)` WITHOUT `waitForIdle()`, eliminating
the 3-20s `adb shell uiautomator dump` stall while keeping ArtemisAccessibilityService active.

Protocol (UTF-8 newline-delimited over loopback 127.0.0.1:18890):
    <token>\\tping                            -> OK pong\\n
    <token>\\tdump                            -> OK <byte_len>\\n<raw_xml_bytes>
    <token>\\twait_settle[\\tidle_ms][\\ttimeout_ms]
                                            -> OK <0|1> <elapsed_ms> <event_count>\\n
"""

from __future__ import annotations

from pathlib import Path
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build_input_daemon_dex import Asm, MethodDef, compile_dex  # noqa: E402

OUT_DEX = REPO_ROOT / "packages" / "agentdroid-fast-dump" / "agentdroid-fast-dump.dex"


def build_fast_dump_dex() -> bytes:
    CLS = "Lcom/agentdroid/FastDump;"
    OBJ = "Ljava/lang/Object;"
    STR = "Ljava/lang/String;"
    HT = "Landroid/os/HandlerThread;"
    LOOP = "Landroid/os/Looper;"
    UAC = "Landroid/app/UiAutomationConnection;"
    IUAC = "Landroid/app/IUiAutomationConnection;"
    UA = "Landroid/app/UiAutomation;"
    AEL = "Landroid/app/UiAutomation$OnAccessibilityEventListener;"
    AE = "Landroid/view/accessibility/AccessibilityEvent;"
    ASI = "Landroid/accessibilityservice/AccessibilityServiceInfo;"
    DMG = "Landroid/hardware/display/DisplayManagerGlobal;"
    SA = "Landroid/util/SparseArray;"
    DUMPER = "Lcom/android/uiautomator/core/AccessibilityNodeInfoDumper;"
    FILE = "Ljava/io/File;"
    FR = "Ljava/io/FileReader;"
    FIS = "Ljava/io/FileInputStream;"
    IS = "Ljava/io/InputStream;"
    OS = "Ljava/io/OutputStream;"
    ISR = "Ljava/io/InputStreamReader;"
    BR = "Ljava/io/BufferedReader;"
    SOCK = "Ljava/net/Socket;"
    SSOCK = "Ljava/net/ServerSocket;"
    INET = "Ljava/net/InetAddress;"
    SYS = "Ljava/lang/System;"
    SYSCLK = "Landroid/os/SystemClock;"
    THRD = "Ljava/lang/Thread;"
    RUN = "Ljava/lang/Runnable;"
    PS = "Ljava/io/PrintStream;"
    SB = "Ljava/lang/StringBuilder;"
    ALONG = "Ljava/util/concurrent/atomic/AtomicLong;"
    AINT = "Ljava/util/concurrent/atomic/AtomicInteger;"
    RLOCK = "Ljava/util/concurrent/locks/ReentrantLock;"

    fields = [
        ("sToken", STR, 0x000A),
        ("sUiAuto", UA, 0x0008),
        ("sDmg", DMG, 0x0008),
        ("sOutFile", FILE, 0x0008),
        ("sLastEventMs", ALONG, 0x000A),
        ("sEventCount", AINT, 0x000A),
        ("sDumpLock", RLOCK, 0x000A),
        ("sock", SOCK, 0x0012),
    ]

    # 1. <init>(Socket s)
    def emit_init(a: Asm) -> None:
        # regs=2, ins=2 (v0=this, v1=s), outs=1
        a.invoke_direct([0], OBJ, "<init>", "V", [])
        a.iput_obj(1, 0, CLS, "sock", SOCK)
        a.ret_void()

    # 2. run() -> handleClient(this.sock)
    def emit_run(a: Asm) -> None:
        # regs=2, ins=1 (v1=this), outs=1
        a.iget_obj(0, 1, CLS, "sock", SOCK)
        a.invoke_static([0], CLS, "handleClient", "V", [SOCK])
        a.ret_void()

    # 3. onAccessibilityEvent(AccessibilityEvent ev)
    def emit_on_acc_event(a: Asm) -> None:
        # regs=5, ins=2 (v3=this, v4=ev), outs=3
        a.if_eqz(4, "done")
        a.invoke_virtual([4], AE, "getEventType", "I", [])
        a.move_res(0)
        a.const16(1, 2048)  # TYPE_WINDOW_CONTENT_CHANGED
        a.if_eq(0, 1, "record")
        a.const16(1, 32)  # TYPE_WINDOW_STATE_CHANGED
        a.if_eq(0, 1, "record")
        a.goto("done")

        a.label("record")
        a.invoke_static([], SYSCLK, "uptimeMillis", "J", [])
        a.move_res_wide(0)
        a.sget_obj(2, CLS, "sLastEventMs", ALONG)
        a.invoke_virtual([2, 0, 1], ALONG, "set", "V", ["J"])
        a.sget_obj(2, CLS, "sEventCount", AINT)
        a.invoke_virtual([2], AINT, "incrementAndGet", "I", [])

        a.label("done")
        a.ret_void()

    # 4. waitSettle(long idleMs, long timeoutMs) -> String
    def emit_wait_settle(a: Asm) -> None:
        # regs=19, ins=4 (v15:16=idleMs, v17:18=timeoutMs), outs=4
        # Clamp idleMs >= 1 and timeoutMs >= 1
        a.const_wide16(0, 1)
        a.cmp_long(14, 15, 0)
        a.if_gez(14, "idle_ok")
        a.move_wide16(15, 0)
        a.label("idle_ok")
        a.cmp_long(14, 17, 0)
        a.if_gez(14, "to_ok")
        a.move_wide16(17, 0)
        a.label("to_ok")

        # startMs = SystemClock.uptimeMillis(), deadline = startMs + timeoutMs
        a.invoke_static([], SYSCLK, "uptimeMillis", "J", [])
        a.move_res_wide(4)  # v4:5 = startMs
        a.add_long(6, 4, 17)  # v6:7 = deadline

        # startCount = sEventCount.get(), settled = 0
        a.sget_obj(2, CLS, "sEventCount", AINT)
        a.invoke_virtual([2], AINT, "get", "I", [])
        a.move_res(8)
        a.const4(9, 0)

        a.label("loop")
        a.invoke_static([], SYSCLK, "uptimeMillis", "J", [])
        a.move_res_wide(10)  # v10:11 = now
        a.sget_obj(2, CLS, "sLastEventMs", ALONG)
        a.invoke_virtual([2], ALONG, "get", "J", [])
        a.move_res_wide(0)  # v0:1 = lastEv
        a.cmp_long(14, 0, 4)
        a.if_gez(14, "ref_ok")
        a.move_wide(0, 4)  # ref = max(lastEv, startMs)
        a.label("ref_ok")
        a.sub_long(0, 10, 0)  # v0:1 = quiet = now - ref
        a.const_wide16(2, 0)
        a.cmp_long(14, 0, 2)
        a.if_gez(14, "quiet_ok")
        a.move_wide(0, 2)
        a.label("quiet_ok")

        a.cmp_long(14, 0, 15)
        a.if_ltz(14, "not_yet")
        a.const4(9, 1)
        a.goto("done")

        a.label("not_yet")
        a.sub_long(12, 6, 10)  # v12:13 = rem = deadline - now
        a.const_wide16(2, 0)
        a.cmp_long(14, 12, 2)
        a.if_lez(14, "done")
        a.sub_long(0, 15, 0)  # v0:1 = need = idleMs - quiet
        a.cmp_long(14, 0, 12)
        a.if_lez(14, "use_need")
        a.move_wide(0, 12)  # sleepMs = rem
        a.label("use_need")
        a.const_wide16(2, 1)
        a.cmp_long(14, 0, 2)
        a.if_gez(14, "sleep_ok")
        a.move_wide(0, 2)
        a.label("sleep_ok")
        a.invoke_static([0, 1], THRD, "sleep", "V", ["J"])
        a.goto("loop")

        a.label("done")
        a.invoke_static([], SYSCLK, "uptimeMillis", "J", [])
        a.move_res_wide(10)
        a.sub_long(10, 10, 4)  # v10:11 = elapsedMs
        a.sget_obj(2, CLS, "sEventCount", AINT)
        a.invoke_virtual([2], AINT, "get", "I", [])
        a.move_res(14)
        a.int_to_long(0, 14)
        a.int_to_long(2, 8)
        a.sub_long(0, 0, 2)  # v0:1 = deltaCount

        a.new_inst(2, SB)
        a.invoke_direct([2], SB, "<init>", "V", [])
        a.const_str(3, "OK ")
        a.invoke_virtual([2, 3], SB, "append", SB, [STR])
        a.invoke_virtual([2, 9], SB, "append", SB, ["I"])
        a.const_str(3, " ")
        a.invoke_virtual([2, 3], SB, "append", SB, [STR])
        a.invoke_virtual([2, 10, 11], SB, "append", SB, ["J"])
        a.const_str(3, " ")
        a.invoke_virtual([2, 3], SB, "append", SB, [STR])
        a.invoke_virtual([2, 0, 1], SB, "append", SB, ["J"])
        a.const_str(3, "\n")
        a.invoke_virtual([2, 3], SB, "append", SB, [STR])
        a.invoke_virtual([2], SB, "toString", STR, [])
        a.move_res_obj(2)
        a.ret_obj(2)

    # 5. handleClient(Socket sock)
    def emit_handle_client(a: Asm) -> None:
        # ins=1 (v15=sock), regs=16, outs=4
        # v14=br, v13=os, v12=line, v11=parts, v10=cmd
        a.label("try_setup_start")
        a.const4(0, 1)
        a.invoke_virtual([15, 0], SOCK, "setTcpNoDelay", "V", ["Z"])
        a.invoke_virtual([15], SOCK, "getInputStream", IS, [])
        a.move_res_obj(0)
        a.new_inst(1, ISR)
        a.const_str(2, "UTF-8")
        a.invoke_direct([1, 0, 2], ISR, "<init>", "V", [IS, STR])
        a.new_inst(14, BR)
        a.invoke_direct([14, 1], BR, "<init>", "V", ["Ljava/io/Reader;"])
        a.invoke_virtual([15], SOCK, "getOutputStream", OS, [])
        a.move_res_obj(13)

        a.label("read_loop")
        a.invoke_virtual([14], BR, "readLine", STR, [])
        a.move_res_obj(12)
        a.label("try_setup_end")
        a.if_eqz(12, "close_sock")

        a.label("try_start")
        a.const_str(0, "\t")
        a.const4(1, -1)
        a.invoke_virtual([12, 0, 1], STR, "split", f"[{STR}", [STR, "I"])
        a.move_res_obj(11)
        a.array_len(0, 11)
        a.const4(1, 2)
        a.if_lt(0, 1, "auth_fail")
        a.sget_obj(0, CLS, "sToken", STR)
        a.const4(1, 0)
        a.aget_obj(1, 11, 1)
        a.invoke_virtual([0, 1], STR, "equals", "Z", [OBJ])
        a.move_res(0)
        a.if_nez(0, "auth_ok")

        a.label("auth_fail")
        a.const_str(0, "ERR auth\n")
        a.goto("write_str")

        a.label("auth_ok")
        a.const4(0, 1)
        a.aget_obj(10, 11, 0)

        a.const_str(0, "ping")
        a.invoke_virtual([0, 10], STR, "equals", "Z", [OBJ])
        a.move_res(0)
        a.if_eqz(0, "not_ping")
        a.const_str(0, "OK pong\n")
        a.goto("write_str")

        a.label("not_ping")
        a.const_str(0, "wait_settle")
        a.invoke_virtual([0, 10], STR, "equals", "Z", [OBJ])
        a.move_res(0)
        a.if_eqz(0, "not_wait_settle")
        a.const16(0, 200)
        a.int_to_long(0, 0)
        a.const16(2, 5000)
        a.int_to_long(2, 2)
        a.array_len(4, 11)
        a.const4(5, 3)
        a.if_lt(4, 5, "ws_call")
        a.const4(5, 2)
        a.aget_obj(5, 11, 5)
        a.invoke_static([5], "Ljava/lang/Long;", "parseLong", "J", [STR])
        a.move_res_wide(0)
        a.const4(5, 4)
        a.if_lt(4, 5, "ws_call")
        a.const4(5, 3)
        a.aget_obj(5, 11, 5)
        a.invoke_static([5], "Ljava/lang/Long;", "parseLong", "J", [STR])
        a.move_res_wide(2)
        a.label("ws_call")
        a.invoke_static([0, 1, 2, 3], CLS, "waitSettle", STR, ["J", "J"])
        a.move_res_obj(0)
        a.goto("write_str")

        a.label("not_wait_settle")
        a.const_str(0, "dump")
        a.invoke_virtual([0, 10], STR, "equals", "Z", [OBJ])
        a.move_res(0)
        a.if_eqz(0, "unknown_cmd")

        a.sget_obj(0, CLS, "sDumpLock", RLOCK)
        a.invoke_virtual([0], RLOCK, "lock", "V", [])

        # sUiAuto.getWindowsOnAllDisplays() -> AccessibilityNodeInfoDumper.dumpWindowsToFile
        a.sget_obj(0, CLS, "sUiAuto", UA)
        a.invoke_virtual([0], UA, "getWindowsOnAllDisplays", SA, [])
        a.move_res_obj(0)
        a.sget_obj(1, CLS, "sOutFile", FILE)
        a.sget_obj(2, CLS, "sDmg", DMG)
        a.invoke_static([0, 1, 2], DUMPER, "dumpWindowsToFile", "V", [SA, FILE, DMG])

        # Write "OK <len>\n"
        a.sget_obj(0, CLS, "sOutFile", FILE)
        a.invoke_virtual([0], FILE, "length", "J", [])
        a.move_res_wide(2)  # v2:3 = length
        a.new_inst(4, SB)
        a.invoke_direct([4], SB, "<init>", "V", [])
        a.const_str(5, "OK ")
        a.invoke_virtual([4, 5], SB, "append", SB, [STR])
        a.invoke_virtual([4, 2, 3], SB, "append", SB, ["J"])
        a.const_str(5, "\n")
        a.invoke_virtual([4, 5], SB, "append", SB, [STR])
        a.invoke_virtual([4], SB, "toString", STR, [])
        a.move_res_obj(4)
        a.const_str(5, "UTF-8")
        a.invoke_virtual([4, 5], STR, "getBytes", "[B", [STR])
        a.move_res_obj(4)
        a.invoke_virtual([13, 4], OS, "write", "V", ["[B"])

        # Stream file bytes in 8192-byte buffer
        a.new_inst(4, FIS)
        a.invoke_direct([4, 0], FIS, "<init>", "V", [FILE])  # v4 = FileInputStream
        a.const16(5, 8192)
        a.new_array(6, 5, "[B")  # v6 = byte[8192]
        a.label("copy_loop")
        a.invoke_virtual([4, 6], FIS, "read", "I", ["[B"])
        a.move_res(7)
        a.if_ltz(7, "copy_done")
        a.const4(8, 0)
        a.invoke_virtual([13, 6, 8, 7], OS, "write", "V", ["[B", "I", "I"])
        a.goto("copy_loop")

        a.label("copy_done")
        a.invoke_virtual([4], FIS, "close", "V", [])
        a.invoke_virtual([13], OS, "flush", "V", [])
        a.sget_obj(0, CLS, "sDumpLock", RLOCK)
        a.invoke_virtual([0], RLOCK, "unlock", "V", [])
        a.goto("read_loop")

        a.label("unknown_cmd")
        a.const_str(0, "ERR unknown_cmd\n")

        a.label("write_str")
        a.const_str(1, "UTF-8")
        a.invoke_virtual([0, 1], STR, "getBytes", "[B", [STR])
        a.move_res_obj(0)
        a.invoke_virtual([13, 0], OS, "write", "V", ["[B"])
        a.invoke_virtual([13], OS, "flush", "V", [])

        a.label("try_end")
        a.goto("read_loop")

        a.label("catch_any")
        a.move_exc(0)
        a.sget_obj(1, CLS, "sDumpLock", RLOCK)
        a.invoke_virtual([1], RLOCK, "isHeldByCurrentThread", "Z", [])
        a.move_res(2)
        a.if_eqz(2, "no_unlock")
        a.invoke_virtual([1], RLOCK, "unlock", "V", [])
        a.label("no_unlock")
        a.new_inst(1, SB)
        a.invoke_direct([1], SB, "<init>", "V", [])
        a.const_str(2, "ERR ")
        a.invoke_virtual([1, 2], SB, "append", SB, [STR])
        a.invoke_virtual([0], "Ljava/lang/Throwable;", "toString", STR, [])
        a.move_res_obj(0)
        a.invoke_virtual([1, 0], SB, "append", SB, [STR])
        a.const_str(2, "\n")
        a.invoke_virtual([1, 2], SB, "append", SB, [STR])
        a.invoke_virtual([1], SB, "toString", STR, [])
        a.move_res_obj(0)
        a.const_str(1, "UTF-8")
        a.invoke_virtual([0, 1], STR, "getBytes", "[B", [STR])
        a.move_res_obj(0)
        a.label("err_w_start")
        a.invoke_virtual([13, 0], OS, "write", "V", ["[B"])
        a.invoke_virtual([13], OS, "flush", "V", [])
        a.label("err_w_end")
        a.goto("read_loop")

        a.label("catch_outer")
        a.move_exc(0)
        a.label("close_sock")
        a.label("cls_start")
        a.invoke_virtual([15], SOCK, "close", "V", [])
        a.label("cls_end")
        a.ret_void()
        a.label("catch_cls")
        a.move_exc(0)
        a.ret_void()

        a.try_catch("try_setup_start", "try_setup_end", [(None, "catch_outer")])
        a.try_catch("try_start", "try_end", [(None, "catch_any")])
        a.try_catch("err_w_start", "err_w_end", [(None, "catch_outer")])
        a.try_catch("cls_start", "cls_end", [(None, "catch_cls")])

    # 6. main(String[] args)
    def emit_main(a: Asm) -> None:
        # ins=1 (v8=args), regs=9, outs=4
        a.const4(5, 0)
        a.aget_obj(0, 8, 5)
        a.invoke_static([0], "Ljava/lang/Integer;", "parseInt", "I", [STR])
        a.move_res(0)  # v0 = port

        a.const4(5, 1)
        a.aget_obj(1, 8, 5)  # v1 = tokenPath

        # Read token
        a.new_inst(2, FR)
        a.invoke_direct([2, 1], FR, "<init>", "V", [STR])
        a.new_inst(3, BR)
        a.invoke_direct([3, 2], BR, "<init>", "V", ["Ljava/io/Reader;"])
        a.invoke_virtual([3], BR, "readLine", STR, [])
        a.move_res_obj(4)
        a.invoke_virtual([3], BR, "close", "V", [])
        a.invoke_virtual([4], STR, "trim", STR, [])
        a.move_res_obj(4)
        a.sput_obj(4, CLS, "sToken", STR)

        # Initialize event timestamps, counter, and dump lock before UiAutomation.connect(1)
        a.invoke_static([], SYSCLK, "uptimeMillis", "J", [])
        a.move_res_wide(4)
        a.new_inst(6, ALONG)
        a.invoke_direct([6, 4, 5], ALONG, "<init>", "V", ["J"])
        a.sput_obj(6, CLS, "sLastEventMs", ALONG)
        a.new_inst(6, AINT)
        a.const4(7, 0)
        a.invoke_direct([6, 7], AINT, "<init>", "V", ["I"])
        a.sput_obj(6, CLS, "sEventCount", AINT)
        a.new_inst(6, RLOCK)
        a.invoke_direct([6], RLOCK, "<init>", "V", [])
        a.sput_obj(6, CLS, "sDumpLock", RLOCK)

        # HandlerThread + UiAutomation.connect(1 = FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES)
        a.new_inst(2, HT)
        a.const_str(3, "agentdroid-fastdump")
        a.invoke_direct([2, 3], HT, "<init>", "V", [STR])
        a.invoke_virtual([2], HT, "start", "V", [])
        a.invoke_virtual([2], HT, "getLooper", LOOP, [])
        a.move_res_obj(3)  # v3 = Looper
        a.new_inst(4, UAC)
        a.invoke_direct([4], UAC, "<init>", "V", [])  # v4 = UiAutomationConnection
        a.new_inst(5, UA)
        a.invoke_direct([5, 3, 4], UA, "<init>", "V", [LOOP, IUAC])
        a.const4(6, 1)
        a.invoke_virtual([5, 6], UA, "connect", "V", ["I"])
        a.invoke_virtual([5], UA, "getServiceInfo", ASI, [])
        a.move_res_obj(6)
        a.if_eqz(6, "skip_flags")
        a.iget(7, 6, ASI, "flags", "I")
        a.or_int_lit8(7, 7, 64)
        a.iput(7, 6, ASI, "flags", "I")
        a.const4(7, -1)
        a.iput(7, 6, ASI, "eventTypes", "I")
        a.invoke_virtual([5, 6], UA, "setServiceInfo", "V", [ASI])
        a.label("skip_flags")
        a.const4(6, 0)
        a.new_inst(4, CLS)
        a.invoke_direct([4, 6], CLS, "<init>", "V", [SOCK])
        a.invoke_virtual([5, 4], UA, "setOnAccessibilityEventListener", "V", [AEL])
        a.sput_obj(5, CLS, "sUiAuto", UA)

        a.invoke_static([], DMG, "getInstance", DMG, [])
        a.move_res_obj(4)
        a.sput_obj(4, CLS, "sDmg", DMG)

        a.new_inst(4, FILE)
        a.const_str(5, "/data/local/tmp/.agentdroid_fast_ui.xml")
        a.invoke_direct([4, 5], FILE, "<init>", "V", [STR])
        a.sput_obj(4, CLS, "sOutFile", FILE)

        # ServerSocket(port, 50, InetAddress.getByName("127.0.0.1"))
        a.const_str(4, "127.0.0.1")
        a.invoke_static([4], INET, "getByName", INET, [STR])
        a.move_res_obj(4)
        a.new_inst(2, SSOCK)
        a.const16(5, 50)
        a.invoke_direct([2, 0, 5, 4], SSOCK, "<init>", "V", ["I", "I", INET])

        a.sget_obj(4, SYS, "out", PS)
        a.const_str(5, "READY")
        a.invoke_virtual([4, 5], PS, "println", "V", [STR])

        a.label("accept_loop")
        a.invoke_virtual([2], SSOCK, "accept", SOCK, [])
        a.move_res_obj(3)
        a.new_inst(4, CLS)
        a.invoke_direct([4, 3], CLS, "<init>", "V", [SOCK])
        a.new_inst(5, THRD)
        a.invoke_direct([5, 4], THRD, "<init>", "V", [RUN])
        a.invoke_virtual([5], THRD, "start", "V", [])
        a.goto("accept_loop")

    methods = [
        MethodDef(CLS, "<init>", "V", [SOCK], 0x10001, 2, 2, 1, False, emit_init),
        MethodDef(CLS, "handleClient", "V", [SOCK], 0x000A, 16, 1, 4, False, emit_handle_client),
        MethodDef(CLS, "main", "V", [f"[{STR}"], 0x0009, 9, 1, 4, False, emit_main),
        MethodDef(CLS, "waitSettle", STR, ["J", "J"], 0x000A, 19, 4, 4, False, emit_wait_settle),
        MethodDef(CLS, "onAccessibilityEvent", "V", [AE], 0x0001, 5, 2, 3, True, emit_on_acc_event),
        MethodDef(CLS, "run", "V", [], 0x0001, 2, 1, 1, True, emit_run),
    ]

    return compile_dex(CLS, OBJ, [AEL, RUN], fields, methods)


def main() -> None:
    dex_bytes = build_fast_dump_dex()
    OUT_DEX.parent.mkdir(parents=True, exist_ok=True)
    OUT_DEX.write_bytes(dex_bytes)
    print(f"Wrote {OUT_DEX} ({len(dex_bytes)} bytes)")


if __name__ == "__main__":
    main()

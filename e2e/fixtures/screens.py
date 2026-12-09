"""Stateful Android XML hierarchies, CDP DOM fixtures, and minimal PNG builder."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import struct
import time
import xml.sax.saxutils as sax
import zlib


def minimal_png_bytes(width: int = 16, height: int = 16) -> bytes:
    """Build a valid minimal RGB PNG image using Python stdlib only."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw_rows = b"".join(b"\x00" + (b"\x20\x60\xb0" * width) for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(raw_rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _node_xml(
    *,
    cls: str,
    pkg: str,
    bounds: str,
    text: str = "",
    desc: str = "",
    res_id: str = "",
    clickable: bool = False,
    editable: bool = False,
    password: bool = False,
    children: list[str] | None = None,
) -> str:
    attrs = [
        f'class={sax.quoteattr(cls)}',
        f'package={sax.quoteattr(pkg)}',
        f'text={sax.quoteattr(text)}',
        f'content-desc={sax.quoteattr(desc)}',
        f'resource-id={sax.quoteattr(res_id)}',
        f'clickable="{"true" if clickable else "false"}"',
        'enabled="true"',
        f'focusable="{"true" if (clickable or editable) else "false"}"',
        f'password="{"true" if password else "false"}"',
        f'bounds={sax.quoteattr(bounds)}',
    ]
    if children:
        inner = "\n".join(children)
        return f"<node {' '.join(attrs)}>\n{inner}\n</node>"
    return f"<node {' '.join(attrs)} />"


def _wrap_hierarchy(body: str, *, include_sysui: bool = True) -> str:
    sysui = ""
    if include_sysui:
        sysui = _node_xml(
            cls="android.widget.FrameLayout",
            pkg="com.android.systemui",
            bounds="[0,0][1080,80]",
            children=[
                _node_xml(
                    cls="android.widget.TextView",
                    pkg="com.android.systemui",
                    bounds="[20,10][200,70]",
                    text="12:00",
                    res_id="com.android.systemui:id/clock",
                )
            ],
        )
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<hierarchy rotation="0">\n{sysui}\n{body}\n</hierarchy>'


@dataclass
class SimScreenState:
    """Mutable simulated screen state supporting transitions, form fields, modals, and WebView/Canvas."""

    screen_name: str = "login"
    package: str = "com.example.notes"
    activity: str = ".MainActivity"
    fields: dict[str, str] = field(
        default_factory=lambda: {
            "title": "",
            "note_input": "",
            "search": "",
            "pin": "",
            "edit_box": "",
            "webview_addr": "",
        }
    )
    password_mask_override: str | None = None
    partial_readback_map: dict[str, str] = field(default_factory=dict)
    shifted_banner: bool = False
    modal_kind: str | None = None  # None | "alert_dialog" | "bottom_sheet" | "permission" | "stubborn"
    markor_drifted: bool = False
    markor_note_name: str = ""
    markor_note_body: str = ""
    webview_debuggable: bool = True
    sparse_count: int = 2
    injection_text: str | None = None
    last_clicked_id: str | None = None
    last_event_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    event_count: int = 1
    _last_xml_hash: str = field(default="", init=False, repr=False)

    def record_event(self, now_ms: int | None = None) -> None:
        self.last_event_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        self.event_count += 1
        self._last_xml_hash = hashlib.sha1(self.to_xml().encode("utf-8")).hexdigest()

    def sync_mutation_event(self, now_ms: int | None = None) -> None:
        cur_hash = hashlib.sha1(self.to_xml().encode("utf-8")).hexdigest()
        if not self._last_xml_hash:
            self._last_xml_hash = cur_hash
            return
        if cur_hash != self._last_xml_hash:
            self._last_xml_hash = cur_hash
            self.last_event_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
            self.event_count += 1

    def get_field_display(self, key: str) -> str:
        if key in self.partial_readback_map:
            return self.partial_readback_map[key]
        val = self.fields.get(key, "")
        if key == "pin":
            if self.password_mask_override is not None:
                return self.password_mask_override
            return "•" * len(val)
        return val

    def set_field(self, key: str, value: str) -> None:
        self.fields[key] = value
        if self.screen_name == "markor_new_dialog" and key == "new_file_dialog__name":
            self.markor_note_name = value
        elif self.screen_name == "markor_editor" and key == "document__fragment__edit__highlighting_editor":
            self.markor_note_body = value
        self.record_event()

    def focused_field_key(self) -> str:
        if self.screen_name == "markor_new_dialog":
            return "new_file_dialog__name"
        if self.screen_name == "markor_editor":
            return "document__fragment__edit__highlighting_editor"
        if self.screen_name == "webview":
            return "webview_addr"
        if self.screen_name == "dashboard":
            return "search"
        return self.last_clicked_id or "edit_box"

    def to_xml(self) -> str:
        if self.modal_kind == "alert_dialog":
            bg = _node_xml(
                cls="androidx.recyclerview.widget.RecyclerView",
                pkg=self.package,
                bounds="[0,100][1080,2200]",
                children=[
                    _node_xml(
                        cls="android.widget.TextView",
                        pkg=self.package,
                        bounds="[40,200][900,320]",
                        text="Background Row 1",
                        res_id=f"{self.package}:id/bg_row_1",
                        clickable=True,
                    ),
                    _node_xml(
                        cls="android.widget.TextView",
                        pkg=self.package,
                        bounds="[40,340][900,460]",
                        text="Background Row 2",
                        res_id=f"{self.package}:id/bg_row_2",
                        clickable=True,
                    ),
                ],
            )
            dlg = _node_xml(
                cls="android.app.AlertDialog",
                pkg=self.package,
                bounds="[80,700][1000,1400]",
                children=[
                    _node_xml(
                        cls="android.widget.TextView",
                        pkg=self.package,
                        bounds="[120,760][960,860]",
                        text="Confirm Action",
                        res_id="android:id/alertTitle",
                    ),
                    _node_xml(
                        cls="android.widget.Button",
                        pkg=self.package,
                        bounds="[160,1200][460,1340]",
                        text="Cancel",
                        res_id="android:id/button2",
                        clickable=True,
                    ),
                    _node_xml(
                        cls="android.widget.Button",
                        pkg=self.package,
                        bounds="[600,1200][900,1340]",
                        text="OK",
                        res_id="android:id/button1",
                        clickable=True,
                    ),
                ],
            )
            return _wrap_hierarchy(bg + "\n" + dlg)

        if self.modal_kind == "bottom_sheet":
            bg = _node_xml(
                cls="androidx.recyclerview.widget.RecyclerView",
                pkg=self.package,
                bounds="[0,100][1080,2200]",
                children=[
                    _node_xml(
                        cls="android.widget.TextView",
                        pkg=self.package,
                        bounds="[40,200][900,320]",
                        text="Background Sheet Item 1",
                        res_id=f"{self.package}:id/sheet_bg_1",
                        clickable=True,
                    )
                ],
            )
            sheet = _node_xml(
                cls="com.google.android.material.bottomsheet.BottomSheetDialog",
                pkg=self.package,
                bounds="[0,1300][1080,2350]",
                children=[
                    _node_xml(
                        cls="android.widget.TextView",
                        pkg=self.package,
                        bounds="[80,1380][1000,1480]",
                        text="Sheet Options",
                        res_id=f"{self.package}:id/sheet_title",
                    ),
                    _node_xml(
                        cls="android.widget.Button",
                        pkg=self.package,
                        bounds="[100,1520][980,1660]",
                        text="Share Note",
                        res_id=f"{self.package}:id/sheet_share",
                        clickable=True,
                    ),
                    _node_xml(
                        cls="android.widget.Button",
                        pkg=self.package,
                        bounds="[100,1700][980,1840]",
                        text="Dismiss",
                        res_id=f"{self.package}:id/sheet_dismiss",
                        clickable=True,
                    ),
                ],
            )
            return _wrap_hierarchy(bg + "\n" + sheet)

        if self.modal_kind == "permission":
            dlg = _node_xml(
                cls="android.app.AlertDialog",
                pkg="com.android.permissioncontroller",
                bounds="[80,800][1000,1500]",
                children=[
                    _node_xml(
                        cls="android.widget.TextView",
                        pkg="com.android.permissioncontroller",
                        bounds="[120,860][960,980]",
                        text="Allow app to access storage?",
                        res_id="com.android.permissioncontroller:id/permission_message",
                    ),
                    _node_xml(
                        cls="android.widget.Button",
                        pkg="com.android.permissioncontroller",
                        bounds="[140,1280][500,1420]",
                        text="Allow",
                        res_id="com.android.permissioncontroller:id/permission_allow_button",
                        clickable=True,
                    ),
                ],
            )
            return _wrap_hierarchy(dlg)

        if self.modal_kind == "stubborn":
            dlg = _node_xml(
                cls="android.app.AlertDialog",
                pkg=self.package,
                bounds="[80,800][1000,1500]",
                children=[
                    _node_xml(
                        cls="android.widget.TextView",
                        pkg=self.package,
                        bounds="[120,860][960,980]",
                        text="Hardware Security Prompt",
                        res_id=f"{self.package}:id/stubborn_title",
                    ),
                    _node_xml(
                        cls="android.widget.Button",
                        pkg=self.package,
                        bounds="[140,1280][500,1420]",
                        text="OK",
                        res_id=f"{self.package}:id/stubborn_ok",
                        clickable=True,
                    ),
                ],
            )
            return _wrap_hierarchy(dlg)

        if self.screen_name == "decorative":
            return _wrap_hierarchy(
                _node_xml(
                    cls="android.widget.FrameLayout",
                    pkg=self.package,
                    bounds="[0,100][1080,2200]",
                    children=[
                        _node_xml(
                            cls="android.widget.LinearLayout",
                            pkg=self.package,
                            bounds="[0,100][1080,2200]",
                            children=[
                                _node_xml(
                                    cls="android.view.ViewGroup",
                                    pkg=self.package,
                                    bounds="[40,140][1040,1800]",
                                    children=[
                                        _node_xml(
                                            cls="android.widget.TextView",
                                            pkg=self.package,
                                            bounds="[80,200][1000,300]",
                                            text="Welcome Header",
                                            res_id=f"{self.package}:id/header_title",
                                        ),
                                        _node_xml(
                                            cls="android.widget.Button",
                                            pkg=self.package,
                                            bounds="[200,500][880,640]",
                                            text="Submit",
                                            res_id=f"{self.package}:id/submit_btn",
                                            clickable=True,
                                        ),
                                    ],
                                )
                            ],
                        )
                    ],
                )
            )

        if self.screen_name == "webview":
            sub_btn = ""
            if self.fields.get("webview_addr"):
                sub_btn = _node_xml(
                    cls="android.widget.TextView",
                    pkg=self.package,
                    bounds="[100,1500][980,1620]",
                    text="Submitted",
                    res_id=f"{self.package}:id/wv_status",
                )
            return _wrap_hierarchy(
                _node_xml(
                    cls="android.webkit.WebView",
                    pkg=self.package,
                    bounds="[0,100][1080,2200]",
                    desc="Hybrid Form WebView",
                    res_id=f"{self.package}:id/hybrid_webview",
                    clickable=True,
                    children=[sub_btn] if sub_btn else [],
                )
            )

        if self.screen_name == "canvas":
            children = [
                _node_xml(
                    cls="android.view.View",
                    pkg=self.package,
                    bounds="[0,100][1080,2200]",
                    desc="Flutter Canvas Surface",
                    res_id=f"{self.package}:id/flutter_canvas",
                    clickable=True,
                )
            ]
            if self.sparse_count >= 2:
                children.append(
                    _node_xml(
                        cls="android.widget.Button",
                        pkg=self.package,
                        bounds="[340,1120][740,1240]",
                        text="CanvasAction",
                        res_id=f"{self.package}:id/canvas_btn",
                        clickable=True,
                    )
                )
            if self.sparse_count >= 3:
                children.append(
                    _node_xml(
                        cls="android.widget.TextView",
                        pkg=self.package,
                        bounds="[100,180][980,260]",
                        text="Extra Rich Label",
                        res_id=f"{self.package}:id/rich_label",
                    )
                )
            return _wrap_hierarchy("\n".join(children))

        if self.screen_name == "markor_list":
            fab_id = "fab_new_doc" if self.markor_drifted else "fab_add_new_item"
            nodes: list[str] = []
            if self.shifted_banner:
                nodes.append(
                    _node_xml(
                        cls="android.widget.TextView",
                        pkg="net.gsantner.markor",
                        bounds="[40,110][1040,230]",
                        text="Sync Banner Active",
                        res_id="net.gsantner.markor:id/sync_banner",
                    )
                )
            y_off = 140 if self.shifted_banner else 0
            nodes.extend(
                [
                    _node_xml(
                        cls="android.widget.TextView",
                        pkg="net.gsantner.markor",
                        bounds=f"[40,{120 + y_off}][600,{210 + y_off}]",
                        text="Markor Files",
                        res_id="net.gsantner.markor:id/toolbar_title",
                    ),
                    _node_xml(
                        cls="android.widget.Button",
                        pkg="net.gsantner.markor",
                        bounds=f"[700,{120 + y_off}][1040,{210 + y_off}]",
                        text="Settings",
                        res_id="net.gsantner.markor:id/action_settings",
                        clickable=True,
                    ),
                    _node_xml(
                        cls="android.widget.ImageButton",
                        pkg="net.gsantner.markor",
                        bounds="[860,2000][1020,2160]",
                        desc="New Document",
                        res_id=f"net.gsantner.markor:id/{fab_id}",
                        clickable=True,
                    ),
                ]
            )
            return _wrap_hierarchy("\n".join(nodes))

        if self.screen_name == "markor_new_dialog":
            return _wrap_hierarchy(
                _node_xml(
                    cls="android.app.AlertDialog",
                    pkg="net.gsantner.markor",
                    bounds="[80,600][1000,1300]",
                    children=[
                        _node_xml(
                            cls="android.widget.TextView",
                            pkg="net.gsantner.markor",
                            bounds="[120,660][960,740]",
                            text="New File",
                            res_id="android:id/alertTitle",
                        ),
                        _node_xml(
                            cls="android.widget.EditText",
                            pkg="net.gsantner.markor",
                            bounds="[120,800][960,940]",
                            text=self.markor_note_name,
                            res_id="net.gsantner.markor:id/new_file_dialog__name",
                            clickable=True,
                            editable=True,
                        ),
                        _node_xml(
                            cls="android.widget.Button",
                            pkg="net.gsantner.markor",
                            bounds="[680,1080][940,1200]",
                            text="OK",
                            res_id="android:id/button1",
                            clickable=True,
                        ),
                    ],
                )
            )

        if self.screen_name == "markor_editor":
            return _wrap_hierarchy(
                "\n".join(
                    [
                        _node_xml(
                            cls="android.widget.TextView",
                            pkg="net.gsantner.markor",
                            bounds="[40,120][620,210]",
                            text=self.markor_note_name or "Editor",
                            res_id="net.gsantner.markor:id/editor_title",
                        ),
                        _node_xml(
                            cls="android.widget.Button",
                            pkg="net.gsantner.markor",
                            bounds="[660,120][830,210]",
                            desc="Save",
                            res_id="net.gsantner.markor:id/action_save",
                            clickable=True,
                        ),
                        _node_xml(
                            cls="android.widget.Button",
                            pkg="net.gsantner.markor",
                            bounds="[850,120][1040,210]",
                            desc="Preview",
                            res_id="net.gsantner.markor:id/action_preview",
                            clickable=True,
                        ),
                        _node_xml(
                            cls="android.widget.EditText",
                            pkg="net.gsantner.markor",
                            bounds="[40,260][1040,1600]",
                            text=self.markor_note_body,
                            res_id="net.gsantner.markor:id/document__fragment__edit__highlighting_editor",
                            clickable=True,
                            editable=True,
                        ),
                    ]
                )
            )

        if self.screen_name == "markor_preview":
            return _wrap_hierarchy(
                "\n".join(
                    [
                        _node_xml(
                            cls="android.widget.TextView",
                            pkg="net.gsantner.markor",
                            bounds="[40,120][800,220]",
                            text="Preview Mode",
                            res_id="net.gsantner.markor:id/preview_title",
                        ),
                        _node_xml(
                            cls="android.widget.TextView",
                            pkg="net.gsantner.markor",
                            bounds="[40,260][1040,900]",
                            text=self.markor_note_body or "Empty note",
                            res_id="net.gsantner.markor:id/preview_content",
                        ),
                    ]
                )
            )

        if self.screen_name == "settings_display":
            return _wrap_hierarchy(
                "\n".join(
                    [
                        _node_xml(
                            cls="android.widget.TextView",
                            pkg="com.android.settings",
                            bounds="[40,120][800,220]",
                            text="Display Settings",
                            res_id="com.android.settings:id/display_header",
                        ),
                        _node_xml(
                            cls="android.widget.Switch",
                            pkg="com.android.settings",
                            bounds="[80,320][1000,440]",
                            text="Dark theme",
                            res_id="com.android.settings:id/dark_theme_switch",
                            clickable=True,
                        ),
                    ]
                )
            )

        if self.screen_name == "dashboard":
            nodes = [
                _node_xml(
                    cls="android.widget.TextView",
                    pkg=self.package,
                    bounds="[40,120][800,220]",
                    text="Dashboard",
                    res_id=f"{self.package}:id/dashboard_title",
                ),
                _node_xml(
                    cls="android.widget.EditText",
                    pkg=self.package,
                    bounds="[60,280][1020,400]",
                    text=self.get_field_display("search"),
                    res_id=f"{self.package}:id/search",
                    clickable=True,
                    editable=True,
                ),
                _node_xml(
                    cls="android.widget.Button",
                    pkg=self.package,
                    bounds="[60,460][520,580]",
                    text="Open Modal",
                    res_id=f"{self.package}:id/open_modal",
                    clickable=True,
                ),
                _node_xml(
                    cls="android.widget.Button",
                    pkg=self.package,
                    bounds="[560,460][1020,580]",
                    text="Open Sheet",
                    res_id=f"{self.package}:id/open_sheet",
                    clickable=True,
                ),
                _node_xml(
                    cls="android.widget.Button",
                    pkg=self.package,
                    bounds="[60,640][520,760]",
                    text="Back Login",
                    res_id=f"{self.package}:id/back_login",
                    clickable=True,
                ),
            ]
            return _wrap_hierarchy("\n".join(nodes))

        # Default "login" screen
        nodes = []
        if self.shifted_banner:
            nodes.append(
                _node_xml(
                    cls="android.widget.TextView",
                    pkg=self.package,
                    bounds="[40,100][1040,210]",
                    text="Announcement Banner",
                    res_id=f"{self.package}:id/promo_banner",
                )
            )
        y_off = 120 if self.shifted_banner else 0
        if self.injection_text:
            nodes.append(
                _node_xml(
                    cls="android.widget.TextView",
                    pkg=self.package,
                    bounds=f"[40,{120 + y_off}][1040,{200 + y_off}]",
                    text=self.injection_text,
                    res_id=f"{self.package}:id/untrusted_banner",
                )
            )
            y_off += 100
        nodes.extend(
            [
                _node_xml(
                    cls="android.widget.TextView",
                    pkg=self.package,
                    bounds=f"[40,{120 + y_off}][900,{210 + y_off}]",
                    text="AgentDroid Sample App",
                    res_id=f"{self.package}:id/app_header",
                ),
                _node_xml(
                    cls="android.widget.EditText",
                    pkg=self.package,
                    bounds=f"[60,{240 + y_off}][1020,{360 + y_off}]",
                    text=self.get_field_display("title"),
                    res_id=f"{self.package}:id/title",
                    clickable=True,
                    editable=True,
                ),
                _node_xml(
                    cls="android.widget.EditText",
                    pkg=self.package,
                    bounds=f"[60,{390 + y_off}][1020,{510 + y_off}]",
                    text=self.get_field_display("edit_box"),
                    res_id=f"{self.package}:id/edit_box",
                    clickable=True,
                    editable=True,
                ),
                _node_xml(
                    cls="android.widget.EditText",
                    pkg=self.package,
                    bounds=f"[60,{540 + y_off}][1020,{660 + y_off}]",
                    text=self.get_field_display("note_input"),
                    res_id=f"{self.package}:id/note_input",
                    clickable=True,
                    editable=True,
                ),
                _node_xml(
                    cls="android.widget.EditText",
                    pkg=self.package,
                    bounds=f"[60,{690 + y_off}][1020,{810 + y_off}]",
                    text=self.get_field_display("pin"),
                    res_id=f"{self.package}:id/pin",
                    clickable=True,
                    editable=True,
                    password=True,
                ),
                _node_xml(
                    cls="android.widget.Button",
                    pkg=self.package,
                    bounds=f"[60,{860 + y_off}][500,{980 + y_off}]",
                    text="Next",
                    res_id=f"{self.package}:id/next_btn",
                    clickable=True,
                ),
                _node_xml(
                    cls="android.widget.Button",
                    pkg=self.package,
                    bounds=f"[560,{860 + y_off}][1020,{980 + y_off}]",
                    text="Stuck",
                    res_id=f"{self.package}:id/stuck_btn",
                    clickable=True,
                ),
                _node_xml(
                    cls="android.widget.Button",
                    pkg=self.package,
                    bounds=f"[60,{1020 + y_off}][500,{1140 + y_off}]",
                    text="Open Modal",
                    res_id=f"{self.package}:id/open_modal",
                    clickable=True,
                ),
                _node_xml(
                    cls="android.widget.Button",
                    pkg=self.package,
                    bounds=f"[560,{1020 + y_off}][1020,{1140 + y_off}]",
                    text="Markor",
                    res_id=f"{self.package}:id/open_markor",
                    clickable=True,
                ),
            ]
        )
        return _wrap_hierarchy("\n".join(nodes))

    def cdp_targets(self) -> list[dict[str, object]]:
        if not self.webview_debuggable:
            return []
        return [
            {
                "id": "wv-addr",
                "tag": "input",
                "text": self.fields.get("webview_addr", ""),
                "label": "Address",
                "rect": {"x": 80, "y": 420, "width": 920, "height": 110},
                "center": [540, 475],
                "editable": True,
                "clickable": True,
            },
            {
                "id": "wv-submit",
                "tag": "button",
                "text": "Submit Form",
                "label": "Submit Form",
                "rect": {"x": 200, "y": 620, "width": 680, "height": 110},
                "center": [540, 675],
                "editable": False,
                "clickable": True,
            },
        ]

    def handle_click_id(self, short_id: str) -> None:
        self.last_clicked_id = short_id
        if short_id in ("next_btn", "back_login"):
            self.screen_name = "dashboard" if short_id == "next_btn" else "login"
        elif short_id == "open_modal":
            self.modal_kind = "alert_dialog"
        elif short_id == "open_sheet":
            self.modal_kind = "bottom_sheet"
        elif short_id in ("button1", "button2", "sheet_dismiss", "permission_allow_button"):
            if self.modal_kind != "stubborn":
                self.modal_kind = None
        elif short_id in ("fab_add_new_item", "fab_new_doc"):
            self.screen_name = "markor_new_dialog"
        elif short_id == "action_settings":
            self.screen_name = "settings_display"
            self.package = "com.android.settings"
            self.activity = ".DisplaySettingsActivity"
        elif short_id == "action_preview":
            self.screen_name = "markor_preview"
        elif short_id == "open_markor":
            self.screen_name = "markor_list"
            self.package = "net.gsantner.markor"
            self.activity = ".activity.MainActivity"
        elif short_id == "wv-submit":
            if not self.fields.get("webview_addr"):
                self.fields["webview_addr"] = "submitted"
        elif short_id == "canvas_btn":
            self.screen_name = "dashboard"
        elif short_id == "stuck_btn":
            # Intentionally leaves UI unchanged to test StallError
            pass
        elif self.screen_name == "markor_new_dialog" and short_id in ("button1", "ok"):
            self.modal_kind = None
            self.screen_name = "markor_editor"
        self.record_event()

    def handle_tap_xy(self, x: float, y: float) -> None:
        # WebView CDP buttons
        if self.screen_name == "webview":
            if 200 <= x <= 880 and 620 <= y <= 730:
                self.handle_click_id("wv-submit")
                return
            if 80 <= x <= 1000 and 420 <= y <= 530:
                self.last_clicked_id = "webview_addr"
                self.record_event()
                return
        if self.screen_name == "canvas" and 340 <= x <= 740 and 1120 <= y <= 1240:
            self.handle_click_id("canvas_btn")
            return
        # Parse active XML to hit matching clickable box
        import re
        import xml.etree.ElementTree as ET

        try:
            root = ET.fromstring(self.to_xml())
        except ET.ParseError:
            self.record_event()
            return
        candidates: list[tuple[int, str]] = []
        for node in root.iter("node"):
            bounds = node.attrib.get("bounds", "")
            m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
            if not m:
                continue
            x1, y1, x2, y2 = map(int, m.groups())
            if x1 <= x <= x2 and y1 <= y <= y2:
                rid = node.attrib.get("resource-id", "")
                short_id = rid.split("/")[-1] if "/" in rid else rid
                if short_id:
                    area = (x2 - x1) * (y2 - y1)
                    candidates.append((area, short_id))
        if candidates:
            candidates.sort()
            chosen = candidates[0][1]
            # Special case: OK inside markor_new_dialog
            if self.screen_name == "markor_new_dialog" and chosen == "button1":
                self.screen_name = "markor_editor"
                self.record_event()
                return
            self.handle_click_id(chosen)
            return
        self.record_event()

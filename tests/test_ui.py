"""
GTK tests for the main window and preferences, with a fake S3 service.

Skipped automatically when no display is available.
"""

import os
import subprocess
import sys
import threading
import time

import pytest

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

if not Gtk.init_check():
    pytest.skip("no display available", allow_module_level=True)
Adw.init()

import ui.preferences as preferences_module  # noqa: E402
import ui.window as window_module  # noqa: E402
from models.settings import SettingsManager  # noqa: E402
from config import DEFAULT_FOLDERS  # noqa: E402
from tests.factories import make_file  # noqa: E402

APP_MAIN = os.path.join(os.path.dirname(__file__), "..", "usr", "share", "isovault", "main.py")


def wait_until(condition, timeout=5.0):
    """Run the GTK main loop until condition() is true."""
    deadline = time.monotonic() + timeout
    context = GLib.MainContext.default()
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for condition")
        context.iteration(False)
        time.sleep(0.005)


class FakeS3:
    instances = []

    def __init__(self, s3_config, base_url="", folders=DEFAULT_FOLDERS):
        self.config = s3_config
        self.bucket_name = s3_config.get("bucket_name", "")
        self.endpoint_url = s3_config.get("endpoint_url", "")
        self.base_url = base_url
        self.folders = tuple(folders)
        self.files = [make_file("Gnome/a.iso"), make_file("b.iso")]
        self.uploaded = []
        self.deleted = []
        self.list_calls = []
        self.fail_uploads = set()
        self.fail_deletes = set()
        self.list_error = None
        FakeS3.instances.append(self)

    def list_files(self, folder=None, include_index=False):
        self.list_calls.append((folder, include_index))
        if self.list_error:
            raise self.list_error
        return [f for f in self.files if folder is None or f["folder"] == folder]

    def upload_file(self, path, folder, progress_callback=None):
        if os.path.basename(path) in self.fail_uploads:
            raise RuntimeError("upload refused")
        for percent in (50, 100):
            progress_callback(percent)
        self.uploaded.append((os.path.basename(path), folder))

    def delete_file(self, key):
        if key in self.fail_deletes:
            raise RuntimeError("delete refused")
        self.deleted.append(key)

    def download_file(self, key, path, progress_callback=None):
        with open(path, "w") as f:
            f.write(key)
        progress_callback(100)

    def get_public_url(self, key):
        return f"{self.base_url}/{key}"


@pytest.fixture
def settings(tmp_path):
    manager = SettingsManager(str(tmp_path / "isovault.conf"))
    manager.set_profile_value("access_key", "AK")
    manager.set_profile_value("secret_key", "SK")
    manager.save_settings()
    return manager


@pytest.fixture
def published(monkeypatch):
    calls = []
    monkeypatch.setattr(window_module, "publish_indexes", lambda service, generator: calls.append(service) or [])
    return calls


@pytest.fixture
def window(monkeypatch, settings, published):
    FakeS3.instances = []
    monkeypatch.setattr(window_module, "S3Service", FakeS3)
    monkeypatch.setattr(window_module, "SettingsManager", lambda: settings)

    win = window_module.ISOVaultWindow()
    win.toasts = []
    monkeypatch.setattr(win, "show_toast", win.toasts.append)
    wait_until(lambda: win.file_list.total_count == 2)
    yield win
    win.destroy()


def idle(win):
    wait_until(lambda: not win._busy)


class TestStartup:
    def test_loads_files(self, window):
        assert window.count_label.get_text() == "2 files"
        assert window.nav_rows["files"].badge.get_text() == "2"
        assert window.upload_button.get_sensitive()
        assert window.page_stack.get_visible_child_name() == "files"
        assert len(FakeS3.instances) == 1

    def test_without_credentials(self, monkeypatch, tmp_path, published):
        monkeypatch.setattr(window_module, "S3Service", FakeS3)
        monkeypatch.setattr(window_module, "SettingsManager", lambda: SettingsManager(str(tmp_path / "x.conf")))
        FakeS3.instances = []

        win = window_module.ISOVaultWindow()
        try:
            assert win.s3_service is None
            assert FakeS3.instances == []
            assert not win.upload_button.get_sensitive()
            assert win.page_stack.get_visible_child_name() == "setup"
            assert not win.lookup_action("force-index").get_enabled()
        finally:
            win.destroy()

    def test_folder_filter(self, window):
        calls_before = len(window.s3_service.list_calls)
        window.folder_dropdown.set_selected(DEFAULT_FOLDERS.index("Gnome") + 1)
        assert window.file_list.visible_count == 1
        assert window.count_label.get_text() == "1 of 2 files"
        assert len(window.s3_service.list_calls) == calls_before  # filtered locally, no new request

    def test_search(self, window):
        window.search_entry.set_text("b.is")
        window.search_entry.emit("search-changed")
        assert [window.file_list.sort_model.get_item(0).name] == ["b.iso"]
        assert window.file_list.visible_count == 1

        window.search_entry.set_text("nothing-like-this")
        window.search_entry.emit("search-changed")
        assert window.file_list.stack.get_visible_child_name() == "empty"
        assert window.file_list.empty_page.get_title() == "No results"

    def test_refresh_error_is_reported(self, window):
        window.s3_service.list_error = RuntimeError("offline")
        window.refresh_files()
        wait_until(lambda: window.toasts)
        assert "offline" in window.toasts[-1]


class TestOperations:
    def _files(self, tmp_path, *names):
        paths = []
        for name in names:
            path = tmp_path / name
            path.write_bytes(b"\0" * 10)
            paths.append(str(path))
        return paths

    def test_batch_upload_continues_after_failure(self, window, tmp_path, published):
        window.s3_service.fail_uploads = {"bad.iso"}
        window._upload_files(self._files(tmp_path, "a.iso", "bad.iso", "c.iso"), "XFCE")
        idle(window)

        assert window.s3_service.uploaded == [("a.iso", "XFCE"), ("c.iso", "XFCE")]
        assert window.toasts[-1].startswith("Upload complete: 2 successful, 1 failed: ")
        assert "upload refused" in window.toasts[-1]  # the reason reaches the summary
        assert published == [window.s3_service]  # auto update index
        assert not window.progress_manager.is_visible

    def test_failed_single_upload_does_not_publish(self, window, tmp_path, published):
        window.s3_service.fail_uploads = {"bad.iso"}
        window._upload_files(self._files(tmp_path, "bad.iso"), "XFCE")
        idle(window)

        assert "upload refused" in window.toasts[-1]
        assert published == []

    def test_profile_switched_mid_upload_skips_follow_up(self, window, tmp_path, published):
        """Guards: regression: the index of the new profile was published after an upload to the old one."""
        release = threading.Event()
        old_service = window.s3_service
        old_service.upload_file = lambda path, folder, report=None: release.wait()
        window._upload_files(self._files(tmp_path, "a.iso"), "XFCE")
        window.s3_service = FakeS3({})  # the profile changed while the upload ran
        release.set()
        idle(window)

        assert published == []

    def test_same_bucket_follow_up_still_runs(self, window, tmp_path, published):
        """Guards: regression: rotating the key of the same bucket mid-upload skipped the index update."""
        release = threading.Event()
        window.s3_service.upload_file = lambda path, folder, report=None: release.wait()
        window._upload_files(self._files(tmp_path, "a.iso"), "XFCE")
        replacement = FakeS3({"bucket_name": window.s3_service.bucket_name, "endpoint_url": window.s3_service.endpoint_url})
        window.s3_service = replacement
        release.set()
        idle(window)

        assert published == [replacement]

    def test_same_bucket_name_on_another_endpoint_skips_follow_up(self, window, tmp_path, published):
        """Guards: regression: a profile with an equal bucket name on another account got the follow-up."""
        release = threading.Event()
        window.s3_service.upload_file = lambda path, folder, report=None: release.wait()
        window._upload_files(self._files(tmp_path, "a.iso"), "XFCE")
        window.s3_service = FakeS3({"bucket_name": window.s3_service.bucket_name, "endpoint_url": "https://other"})
        release.set()
        idle(window)

        assert published == []

    def test_progress_follows_bytes_not_file_count(self, window, tmp_path, monkeypatch):
        """Guards: regression: a tiny checksum next to a huge image filled half of the bar."""
        small, big = tmp_path / "a.md5", tmp_path / "b.iso"
        small.write_bytes(b"\0" * 10)
        big.write_bytes(b"\0" * 990)
        seen = []
        monkeypatch.setattr(window, "_set_progress", seen.append)

        window._upload_files([str(small), str(big)], "XFCE")
        idle(window)

        # FakeS3 reports 50% then 100% per file: the 10-byte file is 1% of the whole
        assert seen == [pytest.approx(0.5), pytest.approx(1.0), pytest.approx(50.5), pytest.approx(100.0)]

    def test_vanished_file_does_not_abort_the_batch(self, window, tmp_path):
        """Guards: regression: a file removed before the upload started raised on the main loop and nothing ran."""
        kept = self._files(tmp_path, "kept.iso")[0]
        window._upload_files([str(tmp_path / "gone.iso"), kept], "XFCE")
        idle(window)

        assert ("kept.iso", "XFCE") in window.s3_service.uploaded

    def test_only_one_operation_at_a_time(self, window):
        release = threading.Event()
        window._start_operation("upload", "busy", "busy", release.wait, lambda _r: None, "error")
        assert window._busy
        assert not window.upload_button.get_sensitive()

        window._start_operation("upload", "second", "second", lambda: None, lambda _r: None, "error")
        assert window.toasts[-1] == "Another operation is in progress"

        release.set()
        idle(window)
        assert window.upload_button.get_sensitive()
        assert window.transfers_page.active_count == 0  # closed even though on_done didn't

    def test_operation_error_is_shown(self, window):
        def boom():
            raise RuntimeError("kaput")

        window._start_operation("upload", "x", "x", boom, lambda _r: None, "It failed")
        idle(window)
        assert window.toasts[-1] == "It failed: kaput"
        assert window.transfers_page.active_count == 0

    def test_manual_index_update_reports_success(self, window, published):
        window.activate_action("win.force-index", None)
        idle(window)
        assert window.toasts[-1] == "Index files updated!"

    def test_stale_refresh_is_ignored(self, window):
        """A slow, older listing that finishes last must not replace the newer one."""
        service = window.s3_service
        release, stale_returned = threading.Event(), threading.Event()
        original = service.list_files
        calls = []

        def first_call_slow(folder=None, include_index=False):
            calls.append(folder)
            if len(calls) == 1:
                release.wait()
                stale_returned.set()
                return [make_file("stale.iso")]
            return original(folder, include_index)

        service.list_files = first_call_slow
        window.refresh_files()  # older request, blocks in its worker
        window.refresh_files()  # newer request, returns at once
        wait_until(lambda: len(calls) == 2 and not window.refresh_spinner.get_visible())

        release.set()  # now the older one finishes
        wait_until(stale_returned.is_set)
        time.sleep(0.05)
        wait_until(lambda: not GLib.MainContext.default().pending())

        names = [item.name for item in window.file_list.all_files()]
        assert names == ["a.iso", "b.iso"]
        assert window.count_label.get_text() == "2 files"


def row_check_boxes(win):
    """Check buttons of the visible rows, top to bottom."""
    found, stack = [], [win.file_list.list_view]
    while stack:
        widget = stack.pop(0)
        if isinstance(widget, Gtk.CheckButton):
            found.append(widget)
        child = widget.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return found


def file_names(win):
    return [item.name for item in win.file_list.get_selected_files()]


class TestSelection:
    def test_nothing_selected_at_start(self, window):
        assert window.file_list.selected_count == 0
        assert not window.bottom_revealer.get_reveal_child()
        assert not window.delete_button.get_sensitive()
        assert not window.file_list.header_check.get_active()

    def test_select_all_and_none(self, window):
        window.activate_action("win.select-all", None)
        assert file_names(window) == ["a.iso", "b.iso"]
        assert window.bottom_revealer.get_reveal_child()
        assert window.selection_label.get_text() == "2 files selected"
        assert window.selection_size.get_text() == "2.0 KB"
        assert window.delete_button.get_sensitive()
        assert window.file_list.header_check.get_active()

        window.activate_action("win.select-none", None)
        assert window.file_list.selected_count == 0
        assert not window.bottom_revealer.get_reveal_child()

    def test_header_check_box(self, window):
        header = window.file_list.header_check
        window.file_list.selection_model.select_item(0, True)
        assert header.get_inconsistent() and not header.get_active()

        header.set_active(True)  # click: select everything
        assert window.file_list.selected_count == 2
        assert not header.get_inconsistent()

        header.set_active(False)
        assert window.file_list.selected_count == 0

    def test_sort_by_column(self, window):
        def order():
            return [window.file_list.sort_model.get_item(i).name for i in range(window.file_list.visible_count)]

        window.file_list.sort_buttons["name"].emit("clicked")
        assert order() == ["a.iso", "b.iso"]
        window.file_list.sort_buttons["name"].emit("clicked")
        assert order() == ["b.iso", "a.iso"]
        window.file_list.sort_buttons["folder"].emit("clicked")
        assert order() == ["a.iso", "b.iso"]  # Gnome < Root

    def test_grid_cards_are_square(self, window):
        from ui.file_browser import SquareBin

        window.set_default_size(1100, 720)
        window.present()
        window.view_toggle.set_active_name("grid")
        wait_until(lambda: any(isinstance(w, SquareBin) and w.get_width() > 0 for w in _walk(window.file_list.grid_view)))
        sizes = {(w.get_width(), w.get_height()) for w in _walk(window.file_list.grid_view) if isinstance(w, SquareBin) and w.get_width()}
        assert sizes and all(width == height for width, height in sizes)

    def test_grid_view_keeps_selection(self, window):
        window.file_list.selection_model.select_item(1, True)
        window.view_toggle.set_active_name("grid")
        assert window.file_list.stack.get_visible_child_name() == "grid"
        assert file_names(window) == ["b.iso"]

    def test_check_boxes_follow_and_drive_selection(self, window):
        window.present()
        wait_until(lambda: len(row_check_boxes(window)) == 2)
        checks = dict(zip(["a.iso", "b.iso"], row_check_boxes(window)))  # rows are in list order

        checks["a.iso"].set_active(True)
        checks["b.iso"].set_active(True)  # adds to the selection instead of replacing it
        assert file_names(window) == ["a.iso", "b.iso"]

        checks["a.iso"].set_active(False)
        assert file_names(window) == ["b.iso"]

        window.file_list.select_all()
        assert all(check.get_active() for check in checks.values())
        window.file_list.unselect_all()
        assert not any(check.get_active() for check in checks.values())

    def test_selection_survives_refresh(self, window):
        window.file_list.selection_model.select_item(1, True)
        assert file_names(window) == ["b.iso"]

        window.s3_service.files.insert(0, make_file("XFCE/new.iso"))
        window.refresh_files()
        wait_until(lambda: window.file_list.total_count == 3)

        assert file_names(window) == ["b.iso"]


def visible_names(win):
    model = win.file_list.sort_model
    return [model.get_item(i).name for i in range(model.get_n_items())]


class TestRootFolder:
    def _show_root(self, window):
        window.folder_dropdown.set_selected(DEFAULT_FOLDERS.index("Root") + 1)

    def test_root_lists_folders_then_its_files(self, window):
        self._show_root(window)
        assert visible_names(window) == ["Cinnamon", "Gnome", "KDE", "XFCE", "b.iso"]
        gnome = window.file_list.sort_model.get_item(1)
        assert (gnome.is_folder, gnome.file_count, gnome.size) == (True, 1, 1024)
        from ui.file_browser import display_name

        assert display_name(gnome) == "Gnome · 1 file"
        assert display_name(window.file_list.sort_model.get_item(2)) == "KDE · empty"
        assert window.count_label.get_text() == "2 files"  # the root holds the whole bucket

    def test_folder_entries_are_not_files(self, window):
        self._show_root(window)
        assert window.file_list.total_count == 2
        assert window.file_list.visible_count == 1
        assert [item.name for item in window.file_list.all_files()] == ["a.iso", "b.iso"]

        window.file_list.select_all()
        assert file_names(window) == ["b.iso"]
        window.file_list.selection_model.select_all()  # Ctrl+A selects every row...
        assert file_names(window) == ["b.iso"]  # ...but only files can be acted on

    def test_delete_never_touches_folder_entries(self, window, settings):
        settings.set("ui", "confirm_deletions", False)
        self._show_root(window)
        window.file_list.selection_model.select_all()
        window.on_delete_clicked()
        idle(window)
        assert window.s3_service.deleted == ["b.iso"]

    def test_opening_a_folder(self, window):
        self._show_root(window)
        window.file_list.list_view.emit("activate", 1)  # double click on "Gnome"
        assert window.get_selected_folder() == "Gnome"
        assert visible_names(window) == ["a.iso"]

    def test_open_button_and_grid(self, window):
        window.present()
        self._show_root(window)
        wait_until(lambda: any(isinstance(w, Gtk.Button) and w.get_visible() and w.has_css_class("row-menu-button")
                               for w in _walk(window.file_list.list_view)))
        button = next(w for w in _walk(window.file_list.list_view)
                      if isinstance(w, Gtk.Button) and w.get_visible() and w.has_css_class("row-menu-button"))
        button.emit("clicked")
        assert window.get_selected_folder() in DEFAULT_FOLDERS

        self._show_root(window)
        window.view_toggle.set_active_name("grid")
        wait_until(lambda: any(isinstance(w, Gtk.Label) and w.get_text().startswith("Gnome · ")
                               for w in _walk(window.file_list.grid_view)))

    def test_folder_outside_the_profile(self, window):
        window.s3_service.files.append(make_file("Extra/e.iso"))
        window.refresh_files()
        wait_until(lambda: window.file_list.total_count == 3)
        self._show_root(window)
        assert "Extra" in visible_names(window)

        window.open_folder("Extra")
        assert visible_names(window) == ["e.iso"]
        assert window.get_selected_folder() == "Extra"

        window.folder_dropdown.set_selected(window._folders.index("Root") + 1)  # back to the root
        assert "Extra" in visible_names(window)


class TestBatchActions:
    def test_delete_several_without_confirmation(self, window, settings, published):
        settings.set("ui", "confirm_deletions", False)
        window.file_list.select_all()

        window.on_delete_clicked()
        idle(window)

        assert window.s3_service.deleted == ["Gnome/a.iso", "b.iso"]
        assert window.toasts[-1] == "Successfully deleted all 2 files!"
        assert published == [window.s3_service]  # index updated once

    def test_delete_asks_once_for_all_files(self, window, monkeypatch):
        asked = []
        monkeypatch.setattr(window.dialogs, "confirm_delete", lambda items, callback: asked.append(items))
        window.file_list.select_all()

        window.on_delete_clicked()

        assert [[item.name for item in items] for items in asked] == [["a.iso", "b.iso"]]
        assert window.s3_service.deleted == []

    def test_delete_partial_failure(self, window, settings, published):
        settings.set("ui", "confirm_deletions", False)
        window.s3_service.fail_deletes = {"b.iso"}
        window.file_list.select_all()

        window.on_delete_clicked()
        idle(window)

        assert window.s3_service.deleted == ["Gnome/a.iso"]
        assert window.toasts[-1].startswith("Delete complete: 1 successful, 1 failed: ")
        assert published == [window.s3_service]

    def test_copy_several_links(self, window, monkeypatch):
        copied = []
        monkeypatch.setattr(window, "get_clipboard", lambda: type("Clip", (), {"set": lambda _self, text: copied.append(text)})())
        window.s3_service.base_url = "https://cdn"
        window.file_list.select_all()

        window.on_copy_link_clicked()

        assert copied == ["https://cdn/Gnome/a.iso\nhttps://cdn/b.iso"]
        assert window.toasts[-1] == "2 links copied"

    def test_download_several_into_folder(self, window, monkeypatch, tmp_path):
        (tmp_path / "b.iso").write_text("keep me")
        monkeypatch.setattr(window.dialogs, "choose_download_folder", lambda callback: callback(str(tmp_path)))
        window.file_list.select_all()

        window.on_download_clicked()
        idle(window)

        assert (tmp_path / "a.iso").read_text() == "Gnome/a.iso"
        assert (tmp_path / "b.iso").read_text() == "keep me"  # never overwritten
        assert window.toasts[-1].startswith("Download complete: 1 successful, 1 failed: ")

    def test_download_single_uses_save_dialog(self, window, monkeypatch, tmp_path):
        target = tmp_path / "chosen.iso"
        target.write_text("old")  # the save dialog already confirmed overwriting
        monkeypatch.setattr(window.dialogs, "choose_download_path", lambda name, callback: callback(str(target)))
        window.file_list.selection_model.select_item(0, True)

        window.on_download_clicked()
        idle(window)

        assert target.read_text() == "Gnome/a.iso"
        assert window.toasts[-1] == "Successfully downloaded a.iso"


class TestSettings:
    def test_s3_change_recreates_service(self, window, settings):
        old = window.s3_service
        settings.set_profile_value("bucket_name", "other")
        window._on_settings_changed(s3_changed=True)
        wait_until(lambda: window.s3_service is not old)
        assert window.s3_service.config["bucket_name"] == "other"

    def test_base_url_change_updates_service(self, window, settings):
        service = window.s3_service
        settings.set_profile_value("base_url", "https://new.example/")
        window._on_settings_changed(s3_changed=False)
        assert window.s3_service is service
        assert service.base_url == "https://new.example"

    def test_close_saves_window_size(self, window, settings):
        window.set_default_size(900, 640)
        window._on_close_request(window)
        reloaded = SettingsManager(settings.config_file)
        assert reloaded.get_window_size() == (900, 640)


class TestSettingsPage:
    def test_opened_inside_the_window(self, window):
        window.activate_action("win.preferences", None)
        assert window.page_stack.get_visible_child_name() == "settings"
        assert window.nav_list.get_selected_row() is window.nav_rows["settings"]

    def test_leaving_the_page_applies_edits(self, window, settings):
        window.show_page("settings")
        window.settings_page.profile_rows["base_url"].set_text("https://mirror.example/")
        assert window.s3_service.base_url != "https://mirror.example"

        window.nav_list.emit("row-activated", window.nav_rows["files"])

        assert settings.profile["base_url"] == "https://mirror.example/"
        assert window.s3_service.base_url == "https://mirror.example"

    def test_closing_the_window_applies_edits(self, window, settings):
        window.settings_page.profile_rows["region_name"].set_text("eu-2")
        window._on_close_request(window)
        assert SettingsManager(settings.config_file).profile["region_name"] == "eu-2"

    def test_compact_hides_modified_column(self, window):
        window.present()
        wait_until(lambda: len(row_check_boxes(window)) == 2)
        window.file_list.set_compact(True)
        assert not window.file_list.sort_buttons["modified"].get_visible()
        assert all(not row.widgets[4].get_visible() for row in window.file_list._row_widgets)
        window.file_list.set_compact(False)
        assert all(row.widgets[4].get_visible() for row in window.file_list._row_widgets)


class TestPageStyle:
    def test_setting_selects_the_generator(self, window, settings, monkeypatch):
        from services.html_generator import BigLinuxHTMLGenerator

        used = []
        monkeypatch.setattr(window_module, "publish_indexes", lambda service, generator: used.append(generator) or [])
        window.settings_page.page_style_row.set_selected(1)
        assert SettingsManager(settings.config_file).profile["page_style"] == "biglinux"

        window.activate_action("win.force-index", None)
        idle(window)
        assert isinstance(used[0], BigLinuxHTMLGenerator)

    def test_upload_dialog_offers_kde(self, tmp_path):
        from ui.upload_dialog import UploadDialog

        path = tmp_path / "plasma.iso"
        path.write_bytes(b"\0")
        dialog = UploadDialog([str(path)], [], lambda _folder: None, "KDE")
        assert "KDE" in dialog.folder_buttons
        assert dialog.selected_folder == "KDE"


class TestProfiles:
    def test_header_shows_active_profile(self, window):
        assert window.profile_label.get_text() == "BigCommunity"
        assert window.profile_action.get_state().get_string() == "bigcommunity"
        names = [window.profile_menu.get_item_link(0, "section").get_item_attribute_value(i, "label", None).get_string()
                 for i in range(window.profile_menu.get_item_link(0, "section").get_n_items())]
        assert names == ["BigCommunity", "BigLinux"]

    def test_switch_to_profile_without_credentials(self, window):
        window.activate_action("win.profile", GLib.Variant("s", "biglinux"))

        assert window.settings_manager.active_profile_id == "biglinux"
        assert window.profile_label.get_text() == "BigLinux"
        assert window.s3_service is None
        assert window.page_stack.get_visible_child_name() == "setup"
        assert window.file_list.total_count == 0
        assert window._folders == ["Root"]
        assert window.settings_page.profile_rows["base_url"].get_text() == "https://iso.biglinux.com.br"

    def test_switch_connects_to_the_other_bucket(self, window, settings):
        settings.profiles["biglinux"].update(access_key="BL", secret_key="S", bucket_name="bl-bucket")
        window.switch_profile("biglinux")
        wait_until(lambda: window.s3_service is not None and window.file_list.total_count == 2)
        assert window.s3_service.config["bucket_name"] == "bl-bucket"
        assert window.s3_service.base_url == "https://iso.biglinux.com.br"

        window.switch_profile("bigcommunity")
        assert window.s3_service.config["bucket_name"] == "iso-comm"

    def test_pending_edits_stay_with_their_profile(self, window, settings):
        window.settings_page.profile_rows["base_url"].set_text("https://edited.example")
        window.switch_profile("biglinux")
        assert settings.profiles["bigcommunity"]["base_url"] == "https://edited.example"
        assert settings.profiles["biglinux"]["base_url"] == "https://iso.biglinux.com.br"

    def test_create_and_delete_profile(self, window, settings):
        profile_id = window.settings_page.create_profile("Mirror")
        assert settings.active_profile_id == profile_id == "mirror"
        assert window.profile_label.get_text() == "Mirror"
        assert window.settings_page.delete_button.get_sensitive()

        window.settings_page.delete_active_profile()
        assert "mirror" not in settings.profiles
        assert window.profile_label.get_text() == settings.profile["name"]
        assert window.settings_page.profile_rows["name"].get_text() == settings.profile["name"]

    def test_folders_follow_the_profile(self, window, settings, monkeypatch):
        window.settings_page.profile_rows["folders"].set_text("XFCE, Root")
        window.settings_page.commit()
        assert window._folders == ["XFCE", "Root"]
        assert window.s3_service.folders == ("XFCE", "Root")

        offered = []
        monkeypatch.setattr(window.dialogs, "choose_upload_folder", lambda *args: offered.append(args[4]))
        path = settings.config_file + ".iso"
        open(path, "wb").write(b"\0")
        window._on_files_chosen([path], None)
        assert offered == [["XFCE", "Root"]]

    def test_publish_uses_profile_style_and_folders(self, window, settings, monkeypatch):
        used = []
        monkeypatch.setattr(window_module, "publish_indexes", lambda service, generator: used.append(generator) or [])
        settings.set_profile_value("folders", "KDE,Root")
        settings.set_profile_value("page_style", "biglinux")
        window.activate_action("win.force-index", None)
        idle(window)
        assert type(used[0]).__name__ == "BigLinuxHTMLGenerator"
        assert used[0].folders == ["Root", "KDE"]


class TestMissingBucket:
    def test_setup_page_says_what_is_missing(self, window, settings):
        window.switch_profile("biglinux")  # no keys yet
        assert window.setup_page.get_title() == "Connect to your storage"

        settings.profiles["biglinux"].update(access_key="A", secret_key="S", bucket_name="")
        window.settings_page.load_profile()  # the fields are the source of pending edits
        window.switch_profile("biglinux")
        assert window.page_stack.get_visible_child_name() == "setup"
        assert window.setup_page.get_title() == "Choose the bucket"
        assert "Find Buckets" in window.toasts[-1]

    def test_open_settings_goes_to_profile_tab(self, window):
        window.switch_profile("biglinux")
        window.settings_page.view_stack.set_visible_child_name("general")
        button = window.setup_page.get_child()
        button.emit("clicked")
        assert window.page_stack.get_visible_child_name() == "settings"
        assert window.settings_page.view_stack.get_visible_child_name() == "profile"

    def _page(self, settings, monkeypatch, buckets=(), error=None):
        page = preferences_module.SettingsPage(settings, lambda _changed: None, lambda _id: None)
        shown = []
        monkeypatch.setattr(page, "_show_message", lambda heading, body, error=False: shown.append(heading))
        monkeypatch.setattr(page, "_choose_bucket", lambda names: shown.append(list(names)))

        def fake_list(config):
            if error:
                raise RuntimeError(error)
            return list(buckets)

        monkeypatch.setattr(preferences_module, "list_buckets", fake_list)
        return page, shown

    def test_find_buckets_offers_the_list(self, settings, monkeypatch):
        page, shown = self._page(settings, monkeypatch, buckets=["isos-s3", "repo-s3"])
        page.find_buckets_button.emit("clicked")
        wait_until(lambda: shown)
        assert shown == [["isos-s3", "repo-s3"]]
        assert page.find_buckets_button.get_sensitive()

    def test_find_buckets_explains_an_empty_list(self, settings, monkeypatch):
        page, shown = self._page(settings, monkeypatch)
        page.find_buckets_button.emit("clicked")
        wait_until(lambda: shown)
        assert shown == ["No bucket found"]

    def test_find_buckets_needs_keys(self, tmp_path, monkeypatch):
        empty = SettingsManager(str(tmp_path / "empty.conf"))
        page, shown = self._page(empty, monkeypatch, buckets=["x"])
        page.find_buckets_button.emit("clicked")
        assert shown == ["Find Buckets"]


class TestBehaviorSettings:
    def test_switches_save_immediately(self, settings):
        dialog = preferences_module.SettingsPage(settings, lambda _changed: None, lambda _id: None)
        dialog.behavior_rows[("ui", "confirm_deletions")].set_active(False)
        assert SettingsManager(settings.config_file).get("ui", "confirm_deletions") is False

    def test_reset_restores_switches(self, settings):
        dialog = preferences_module.SettingsPage(settings, lambda _changed: None, lambda _id: None)
        row = dialog.behavior_rows[("general", "auto_refresh")]
        row.set_active(False)
        dialog._on_reset_response(None, "reset")
        assert row.get_active() is True


class TestUploadDialog:
    def _dialog(self, tmp_path, initial=None, invalid=()):
        from ui.upload_dialog import UploadDialog

        paths = []
        for name, size in (("a.iso", 2048), ("a.iso.md5", 70)):
            (tmp_path / name).write_bytes(b"\0" * size)
            paths.append(str(tmp_path / name))
        chosen = []
        return UploadDialog(paths, list(invalid), chosen.append, initial), chosen

    def test_preselects_last_folder(self, tmp_path):
        dialog, _chosen = self._dialog(tmp_path, initial="XFCE")
        assert dialog.selected_folder == "XFCE"
        assert dialog.upload_button.get_label() == "Upload to XFCE"

    def test_unknown_initial_folder_falls_back(self, tmp_path):
        dialog, _chosen = self._dialog(tmp_path, initial="gone")
        assert dialog.selected_folder == DEFAULT_FOLDERS[0]

    def test_folders_are_exclusive(self, tmp_path):
        dialog, _chosen = self._dialog(tmp_path, initial="XFCE")
        dialog.folder_buttons["Root"].set_active(True)
        assert [f for f, b in dialog.folder_buttons.items() if b.get_active()] == ["Root"]
        assert dialog.upload_button.get_label() == "Upload to Root"

    def test_upload_returns_chosen_folder(self, tmp_path):
        dialog, chosen = self._dialog(tmp_path, initial="Gnome")
        dialog.folder_buttons["Cinnamon"].set_active(True)
        dialog.upload_button.emit("clicked")
        assert chosen == ["Cinnamon"]

    def test_cancel_uploads_nothing(self, tmp_path):
        dialog, chosen = self._dialog(tmp_path)
        dialog.close()
        assert chosen == []

    def test_window_remembers_folder(self, window, tmp_path, settings, monkeypatch):
        path = tmp_path / "new.iso"
        path.write_bytes(b"\0")
        shown = []
        monkeypatch.setattr(window.dialogs, "choose_upload_folder", lambda valid, invalid, cb, initial, folders: shown.append((initial, cb)))

        window._on_files_chosen([str(path)], str(tmp_path))
        initial, upload = shown[0]
        assert initial == ""
        upload("XFCE")
        idle(window)

        assert settings.get("general", "last_upload_folder") == "XFCE"
        assert window.s3_service.uploaded == [("new.iso", "XFCE")]
        window._on_files_chosen([str(path)], str(tmp_path))
        assert shown[1][0] == "XFCE"


class TestRowMenu:
    def test_row_delete_acts_only_on_that_file(self, window, settings):
        settings.set("ui", "confirm_deletions", False)
        window.file_list.select_all()  # the row menu ignores the selection

        window.activate_action("win.file-delete", GLib.Variant("s", "b.iso"))
        idle(window)

        assert window.s3_service.deleted == ["b.iso"]

    def test_row_copy_link(self, window, monkeypatch):
        copied = []
        monkeypatch.setattr(window, "get_clipboard", lambda: type("Clip", (), {"set": lambda _self, text: copied.append(text)})())
        window.s3_service.base_url = "https://cdn"
        window.activate_action("win.file-copy-link", GLib.Variant("s", "Gnome/a.iso"))
        assert copied == ["https://cdn/Gnome/a.iso"]

    def test_save_to_downloads(self, window, monkeypatch, tmp_path):
        monkeypatch.setattr(window_module.GLib, "get_user_special_dir", lambda _kind: str(tmp_path))
        window.file_list.select_all()
        window.activate_action("win.download-to-downloads", None)
        idle(window)
        assert sorted(p.name for p in tmp_path.glob("*.iso")) == ["a.iso", "b.iso"]


class TestPages:
    def test_transfers_are_logged(self, window, tmp_path):
        path = tmp_path / "new.iso"
        path.write_bytes(b"\0")
        window._upload_files([str(path)], "XFCE")
        assert window.transfers_page.active_count == 1
        assert window.nav_rows["transfers"].badge.get_visible()
        idle(window)

        assert window.transfers_page.count == 2  # the upload and the automatic index update
        wait_until(lambda: window.transfers_page.active_count == 0)
        assert not window.nav_rows["transfers"].badge.get_visible()

    def test_navigation(self, window):
        window.nav_list.emit("row-activated", window.nav_rows["statistics"])
        assert window.page_stack.get_visible_child_name() == "statistics"
        assert window.nav_list.get_selected_row() is window.nav_rows["statistics"]

    def test_no_duplicate_entries(self, window, monkeypatch):
        """Settings lives in the sidebar and About in the menu, each only once."""
        assert set(window.nav_rows) == {"files", "transfers", "settings", "statistics"}

        opened = []
        monkeypatch.setattr(window.dialogs, "show_about", lambda: opened.append("about"))
        window.activate_action("win.about", None)
        assert opened == ["about"]

        window.activate_action("win.preferences", None)  # Ctrl+, still opens the settings page
        assert window.page_stack.get_visible_child_name() == "settings"

    def test_statistics_and_storage(self, window):
        window.s3_service.files = [
            make_file("Gnome/a.iso", size=3 * 1024**3),
            make_file("Gnome/a.iso.md5", size=70),
            make_file("XFCE/x.iso", size=1024**3),
        ]
        window.refresh_files()
        wait_until(lambda: window.file_list.total_count == 3)

        labels = [w.get_label() for w in _walk(window.statistics_page) if isinstance(w, Gtk.Label)]
        assert "2" in labels and "1" in labels  # ISOs, checksums
        titles = [w.get_title() for w in _walk(window.statistics_page) if isinstance(w, Adw.ActionRow)]
        assert "x.iso" in titles  # listed as missing a checksum
        assert "a.iso" not in titles
        assert window.storage_card.summary.get_text() == "4.0 GB in 3 files"


class TestDeleteDialog:
    def _dialog(self, *keys):
        from models import FileItem
        from ui.delete_dialog import DeleteDialog

        items = [FileItem.from_dict(make_file(key, size=1024**3)) for key in keys]
        confirmed = []
        return DeleteDialog(items, lambda: confirmed.append(True)), confirmed

    def test_labels_for_several_files(self):
        dialog, _confirmed = self._dialog("Gnome/a.iso", "Gnome/a.iso.md5", "b.iso")
        assert dialog.get_title() == "Delete Files"
        assert dialog.delete_button.get_label() == "Delete 3 files"

    def test_labels_for_one_file(self):
        dialog, _confirmed = self._dialog("b.iso")
        assert dialog.get_title() == "Delete File"
        assert dialog.delete_button.get_label() == "Delete 1 file"

    def test_lists_name_folder_and_size(self):
        dialog, _confirmed = self._dialog("XFCE/x.iso")
        rows = [w for w in _walk(dialog.get_child()) if isinstance(w, Adw.ActionRow)]
        assert [(r.get_title(), r.get_subtitle()) for r in rows] == [("x.iso", "XFCE · 1.0 GB")]

    def test_enter_does_not_delete(self):
        dialog, _confirmed = self._dialog("b.iso")
        assert dialog.get_default_widget() is dialog.cancel_button

    def test_confirm_and_cancel(self):
        dialog, confirmed = self._dialog("b.iso")
        dialog.cancel_button.emit("clicked")
        assert confirmed == []

        dialog, confirmed = self._dialog("b.iso")
        dialog.delete_button.emit("clicked")
        assert confirmed == [True]


def _walk(widget):
    stack = [widget]
    while stack:
        current = stack.pop(0)
        yield current
        child = current.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()


class TestPreferences:
    def test_text_fields_apply_on_close(self, settings):
        changes = []
        dialog = preferences_module.SettingsPage(settings, changes.append, lambda _id: None)
        dialog.profile_rows["bucket_name"].set_text("  new-bucket ")
        dialog.profile_rows["base_url"].set_text("https://example.org")

        assert settings.profile["bucket_name"] != "new-bucket"  # nothing saved while typing
        dialog.commit()

        assert changes == [True]
        assert SettingsManager(settings.config_file).profile["bucket_name"] == "new-bucket"
        assert settings.profile["base_url"] == "https://example.org"

    def test_close_without_changes_is_silent(self, settings):
        changes = []
        dialog = preferences_module.SettingsPage(settings, changes.append, lambda _id: None)
        dialog.commit()
        assert changes == []

    def test_connection_test_uses_typed_values(self, settings, monkeypatch):
        seen = []

        class Probe:
            def __init__(self, config):
                seen.append(config)

            def check_connection(self):
                raise RuntimeError("denied")

        monkeypatch.setattr(preferences_module, "S3Service", Probe)
        results = []
        dialog = preferences_module.SettingsPage(settings, lambda _changed: None, lambda _id: None)
        monkeypatch.setattr(dialog, "_show_test_result", lambda ok, msg: results.append((ok, msg)))
        dialog.profile_rows["access_key"].set_text("TYPED")

        dialog._on_test_connection(dialog.test_button)
        wait_until(lambda: results)

        assert seen[0]["access_key"] == "TYPED"
        assert settings.profile["access_key"] == "AK"  # not saved by the test
        assert results[0][0] is False and "denied" in results[0][1]


def test_version_option():
    result = subprocess.run(
        [sys.executable, APP_MAIN, "--version"], capture_output=True, text=True, timeout=30, check=True
    )
    assert result.stdout.strip() == "ISOVault 1.0.0"

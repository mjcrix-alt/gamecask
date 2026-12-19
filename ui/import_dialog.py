"""Dialog for adding games that were installed in Bottles before GameCask."""

from __future__ import annotations

import threading
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from core.importer import ImportCandidate, SkippedItem
from core.pipeline import GamePipeline
from ui.messages import show_error


class ImportDialog(Adw.Dialog):
    def __init__(
        self,
        pipeline: GamePipeline,
        on_changed: Callable[[], None],
        on_working: Callable[[bool], None],
    ) -> None:
        super().__init__(title="Import From Bottles", content_width=600, content_height=620)
        self.pipeline = pipeline
        self.on_changed = on_changed
        self.on_working = on_working
        self._rows: list[tuple[Adw.SwitchRow, ImportCandidate]] = []

        self.import_btn = Gtk.Button(label="Import", sensitive=False)
        self.import_btn.add_css_class("suggested-action")
        self.import_btn.connect("clicked", self._on_import)
        header = Adw.HeaderBar()
        header.pack_end(self.import_btn)
        self.view = Adw.ToolbarView()
        self.view.add_top_bar(header)
        self.set_child(self.view)

        self._show_spinner("Looking for games…")
        threading.Thread(target=self._scan, daemon=True).start()

    def _show_spinner(self, text: str) -> None:
        self.status = Adw.StatusPage(title=text, child=Adw.Spinner(width_request=48, height_request=48))
        self.view.set_content(self.status)

    def _scan(self) -> None:
        try:
            found, skipped = self.pipeline.find_importable_games()
            GLib.idle_add(self._show_results, found, skipped)
        except Exception as exc:
            GLib.idle_add(self._show_message, "Could Not Look for Games", str(exc))

    def _show_message(self, title: str, text: str) -> None:
        self.view.set_content(
            Adw.StatusPage(
                title=title,
                description=GLib.markup_escape_text(text),
                icon_name="applications-games-symbolic",
            )
        )

    def _show_results(self, found: list[ImportCandidate], skipped: list[SkippedItem]) -> None:
        page = Adw.PreferencesPage()
        games = Adw.PreferencesGroup(title="Games Found" if found else "No New Games Found")
        for cand in found:
            detail = (
                "Already in Steam"
                if cand.shortcut is not None
                else "Will be added to Steam, which restarts if it is open"
            )
            row = Adw.SwitchRow(
                title=GLib.markup_escape_text(cand.title),
                subtitle=GLib.markup_escape_text(f"Bottle: {cand.bottle_name} • {detail}"),
                active=True,
            )
            row.connect("notify::active", self._update_button)
            games.add(row)
            self._rows.append((row, cand))
        page.add(games)

        self.replace_switch = Adw.SwitchRow(
            title="Start these games through Bottles",
            subtitle="Replaces the Steam shortcuts you made and copies those games' saves into their Bottles. "
            "Steam's copy of the saves is kept, and Steam restarts if it is open.",
        )
        if any(cand.shortcut is not None for cand in found):
            options = Adw.PreferencesGroup(title="Your Steam Shortcuts")
            options.add(self.replace_switch)
            page.add(options)

        if skipped:
            left_out = Adw.PreferencesGroup(title="Left Out")
            for item in skipped:
                left_out.add(
                    Adw.ActionRow(
                        title=GLib.markup_escape_text(item.name),
                        subtitle=GLib.markup_escape_text(item.reason),
                    )
                )
            page.add(left_out)
        self.view.set_content(page)
        self._update_button()

    def _update_button(self, *_args: object) -> None:
        self.import_btn.set_sensitive(any(row.get_active() for row, _ in self._rows))

    def _on_import(self, *_args: object) -> None:
        chosen = [cand for row, cand in self._rows if row.get_active()]
        replace = self.replace_switch.get_active()
        self.import_btn.set_sensitive(False)
        self.set_can_close(False)
        self.on_working(True)
        self._show_spinner("Importing…")

        def worker() -> None:
            try:
                _, errors = self.pipeline.import_games(
                    chosen,
                    lambda text: GLib.idle_add(self.status.set_title, GLib.markup_escape_text(text)),
                    replace_own_shortcuts=replace,
                )
            except Exception as exc:
                errors = [str(exc)]
            GLib.idle_add(self._finish, errors)

        threading.Thread(target=worker, daemon=True).start()

    def _finish(self, errors: list[str]) -> None:
        parent = self.get_root()
        self.on_working(False)
        self.on_changed()
        self.set_can_close(True)
        self.close()
        if errors and parent is not None:
            show_error(parent, "Import Finished With Problems", "\n\n".join(errors))
